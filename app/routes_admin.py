# -*- coding: utf-8 -*-
"""运营端（录题队友用）+ 改题/下架。学生界面看不到这些路径。"""
import csv
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from datetime import datetime
from typing import Optional, Union

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel

from app import (
    auth,
    autolevel,
    db,
    formula_delimiter_repair,
    import_csv,
    import_zip,
    mathnorm,
    pdf_import,
    scan_import,
)

router = APIRouter()
_log = logging.getLogger("uvicorn.error")


def require_admin_or_teacher(x_admin_token, authorization):
    if auth.is_admin(x_admin_token):
        return {"role": "admin", "actor": "admin", "user_id": None}
    if not x_admin_token and not authorization:
        raise HTTPException(401, "请先登录")
    if authorization:
        return auth.require_teacher(authorization)
    raise HTTPException(403, "管理员口令或教师账号不正确")


UPLOAD_DIR = os.path.join(db.DATA_DIR, "_upload")
IMPORT_SUFFIXES = (".csv", ".tsv", ".xlsx", ".xlsm", ".json", ".jsonl", ".ndjson",
                   ".txt", ".md", ".zip")
PREVIEW_TTL_SECONDS = db.IMPORT_PREVIEW_RETENTION_SECONDS
PREVIEW_EXPIRED_MESSAGE = (
    "预览已过期，记录仍在，可点击「重新加载预览」继续，无需重新拖入文件。"
)
PREVIEW_MISSING_MESSAGE = "这次预览的记录已被清理，请重新导入文件。"
PREVIEW_USED_MESSAGE = "这次预览已经成功入库，不能重复入库。"
SCAN_JOB_TTL_SECONDS = 60 * 60
SCAN_FALLBACK_PAGE_SECONDS = 45.0
SCAN_ETA_MIN_RATIO = 0.8
SCAN_ETA_MAX_RATIO = 1.3
_scan_jobs = {}
_scan_jobs_lock = threading.RLock()


def _save_upload(file, allowed=IMPORT_SUFFIXES):
    suffix = os.path.splitext(file.filename or "upload.csv")[1].lower() or ".csv"
    if suffix not in allowed:
        names = " / ".join(item.lstrip(".").upper() for item in allowed)
        raise HTTPException(400, "只认 %s 文件" % names)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=suffix, dir=UPLOAD_DIR)
    os.close(fd)
    try:
        with open(path, "wb") as f:
            shutil.copyfileobj(file.file, f)
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path, suffix


def _remove_upload(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _raise_import_internal_error(action, exc):
    _log.exception("导入%s失败", action)
    raise HTTPException(
        500,
        "%s失败，请稍后重试；若反复出现，请联系维护人员" % action,
    ) from exc


def _llm_headers(x_llm_key, x_llm_base, x_llm_model):
    return (
        (x_llm_key or "").strip(),
        (x_llm_base or "").strip() or None,
        (x_llm_model or "").strip() or None,
    )


def _raise_llm_failure(result):
    status = autolevel._http_failure_status(result.get("results") or [])
    if status is not None:
        raise HTTPException(status, autolevel.http_failure_detail(status))


def _preview_question(questions, line):
    value = questions.get(line)
    if value is None:
        value = questions.get(str(line))
    if value is None and str(line).isdigit():
        value = questions.get(int(line))
    return value


def _cache_preview(questions, actor, filename, report=None):
    token = secrets.token_urlsafe(24)
    db.prune_import_previews()
    report = report or {}
    db.create_import_preview(
        token,
        actor,
        filename,
        questions,
        items=report.get("items") or [],
        kps=report.get("kps") or [],
        need_new_count=report.get("need_new_count") or 0,
        sheets_read=report.get("sheets_read") or [],
        sheets_skipped=report.get("sheets_skipped") or [],
    )
    return token


def _preview_unavailable_detail(value, now=None):
    if value is None:
        return {
            "code": "preview_missing",
            "recoverable": False,
            "message": PREVIEW_MISSING_MESSAGE,
        }
    if value["used_at"] is not None:
        return {
            "code": "preview_used",
            "recoverable": False,
            "message": PREVIEW_USED_MESSAGE,
        }
    current = float(now if now is not None else time.time())
    if value["created_at"] < current - PREVIEW_TTL_SECONDS:
        return {
            "code": "preview_expired",
            "recoverable": True,
            "message": PREVIEW_EXPIRED_MESSAGE,
        }
    return None


def _raise_preview_unavailable(token):
    detail = _preview_unavailable_detail(db.get_import_preview(token))
    status_code = {
        "preview_missing": 404,
        "preview_used": 409,
        "preview_expired": 410,
    }.get((detail or {}).get("code"), 404)
    raise HTTPException(status_code, detail)


def _load_preview(token):
    value = db.get_import_preview(token)
    if _preview_unavailable_detail(value) is not None:
        return None
    return value


def _reload_preview(token):
    value = db.get_import_preview(token)
    detail = _preview_unavailable_detail(value)
    if detail is not None and detail["code"] != "preview_expired":
        _raise_preview_unavailable(token)
    if db.refresh_import_preview(token) <= 0:
        _raise_preview_unavailable(token)
    value = db.get_import_preview(token)
    if value is None or value["used_at"] is not None:
        _raise_preview_unavailable(token)
    return value


def _legacy_preview_items(questions):
    items = []
    for line, question in questions.items():
        if not isinstance(question, dict):
            continue
        try:
            line_value = int(line)
        except (TypeError, ValueError):
            line_value = line
        items.append({
            "line": line_value,
            "status": "pass",
            "qid": question.get("id") or "",
            "stem": question.get("stem") or "",
            "answer": question.get("answer") or "",
            "kp_main": question.get("kp_main") or "",
            "level": question.get("level"),
            "type": question.get("type") or "",
            "reason": "",
            "options": list(question.get("options") or []),
            "solution": list(question.get("solution") or []),
            "images": list(question.get("images") or []),
        })
    return sorted(items, key=lambda item: (
        item["line"] if isinstance(item["line"], int) else 10 ** 12,
        str(item["line"]),
    ))


def _preview_image_names(items):
    imported = []
    missing = []
    rejected = []
    for item in items:
        images = item.get("images_found")
        if images is None:
            images = item.get("images")
        if isinstance(images, (list, tuple)):
            imported.extend(str(value) for value in images if str(value or "").strip())
        elif str(images or "").strip():
            imported.extend(
                part.strip()
                for part in str(images).split(",")
                if part.strip()
            )
        missing.extend(item.get("images_missing") or [])
        rejected.extend(item.get("images_rejected") or [])
    return {
        "images_imported": len(list(dict.fromkeys(imported))),
        "images_missing": list(dict.fromkeys(str(value) for value in missing)),
        "images_rejected": list(dict.fromkeys(str(value) for value in rejected)),
    }


def _annotate_preview_images(items):
    for item in items:
        images = item.get("images")
        if isinstance(images, (list, tuple)):
            count = len([value for value in images if str(value or "").strip()])
        elif str(images or "").strip():
            count = len([part for part in str(images).split(",") if part.strip()])
        else:
            count = 0
        item["images_count"] = count
        item.setdefault("images_found", list(images) if isinstance(images, (list, tuple)) else [])
        item.setdefault("images_missing", [])
        item.setdefault("images_rejected", [])


def _apply_image_report(report, image_report):
    items = report.get("items") or []
    _annotate_preview_images(items)
    for item in items:
        image_meta = (image_report.get("line_images") or {}).get(str(item.get("line")))
        if not image_meta:
            continue
        item["images_found"] = list(image_meta.get("images") or item.get("images") or [])
        item["images_count"] = int(image_meta.get("images_count") or 0)
        item["images_missing"] = list(image_meta.get("images_missing") or [])
        item["images_rejected"] = list(image_meta.get("images_rejected") or [])
    report.update({
        "images_imported": int(image_report.get("images_imported") or 0),
        "images_missing": list(image_report.get("images_missing") or []),
        "images_rejected": list(image_report.get("images_rejected") or []),
    })
    return report


def _ensure_image_report(report):
    items = report.get("items") or []
    _annotate_preview_images(items)
    summary = _preview_image_names(items)
    report.setdefault("images_imported", summary["images_imported"])
    report.setdefault("images_missing", summary["images_missing"])
    report.setdefault("images_rejected", summary["images_rejected"])
    return report


def _preview_response(value):
    items = _normalize_nested_formula_statuses(
        value.get("items") or _legacy_preview_items(value["questions"])
    )
    _annotate_preview_images(items)
    image_report = _preview_image_names(items)
    return {
        "token": value["token"],
        "file": value["filename"],
        "created_at": value["created_at"],
        "items": items,
        "kps": value.get("kps") or [],
        "need_new_count": int(value.get("need_new_count") or 0),
        "sheets_read": list(value.get("sheets_read") or []),
        "sheets_skipped": list(value.get("sheets_skipped") or []),
        **image_report,
    }


def _take_preview(token):
    value = _load_preview(token)
    if value is None:
        _raise_preview_unavailable(token)
    return {
        "questions": value["questions"],
        "items": value.get("items") or [],
        "actor": value["actor"],
        "file": value["filename"],
    }


def _preview_line_key(value):
    text = str(value).strip()
    try:
        number = float(text)
    except (TypeError, ValueError):
        return text
    return str(int(number)) if number.is_integer() else text


def _rotate_preview_after_commit(preview, handled_lines, connection):
    handled = {_preview_line_key(line) for line in handled_lines}
    questions = preview.get("questions") or {}
    items = preview.get("items") or _legacy_preview_items(questions)
    remaining_questions = {
        line: question
        for line, question in questions.items()
        if _preview_line_key(line) not in handled
    }
    remaining_items = [
        item
        for item in items
        if _preview_line_key(item.get("line")) not in handled
    ]
    if not remaining_questions and not remaining_items:
        db.mark_import_preview_used(
            preview["token"],
            used_at=time.time(),
            connection=connection,
        )
        return "", []

    remaining_token = secrets.token_urlsafe(24)
    db.create_import_preview(
        remaining_token,
        preview["actor"],
        preview["filename"],
        remaining_questions,
        items=remaining_items,
        kps=preview.get("kps") or [],
        need_new_count=sum(
            1
            for item in remaining_items
            if item.get("status") != "reject" and item.get("need_new")
        ),
        sheets_read=preview.get("sheets_read") or [],
        sheets_skipped=preview.get("sheets_skipped") or [],
        connection=connection,
    )
    db.mark_import_preview_used(
        preview["token"],
        used_at=time.time(),
        connection=connection,
    )
    return remaining_token, remaining_items


def _prune_scan_jobs(now=None):
    now = now or time.monotonic()
    with _scan_jobs_lock:
        for job_id, job in list(_scan_jobs.items()):
            finished = job.get("finished_monotonic")
            if finished is not None and now - finished > SCAN_JOB_TTL_SECONDS:
                _scan_jobs.pop(job_id, None)


def _scan_eta(job):
    done = max(0, int(job.get("pages_done", job.get("done") or 0) or 0))
    total = max(done, int(job.get("pages_total", job.get("total") or done) or done))
    per_page_seconds = []
    for raw in job.get("per_page_seconds") or []:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            per_page_seconds.append(value)

    measured = done >= 2 and len(per_page_seconds) >= 2
    if measured:
        avg = sum(per_page_seconds) / len(per_page_seconds)
    else:
        avg = SCAN_FALLBACK_PAGE_SECONDS
    remaining_seconds = avg * max(0, total - done)
    return {
        "pages_done": done,
        "pages_total": total,
        "per_page_seconds": [round(value, 1) for value in per_page_seconds],
        "estimate_source": "measured" if measured else "fallback",
        "avg_page_seconds": round(avg, 1),
        "remaining_seconds": round(remaining_seconds, 1),
        "remaining_min_seconds": round(
            remaining_seconds * SCAN_ETA_MIN_RATIO, 1
        ),
        "remaining_max_seconds": round(
            remaining_seconds * SCAN_ETA_MAX_RATIO, 1
        ),
    }


def _scan_snapshot(job):
    now = time.monotonic()
    started = float(job.get("started_monotonic") or now)
    finished = job.get("finished_monotonic")
    elapsed_end = float(finished) if finished is not None else now
    elapsed_seconds = max(0, round(elapsed_end - started))
    eta = _scan_eta(job)
    pages_done = eta["pages_done"]
    return {
        "state": job.get("state") or "failed",
        "done": int(job.get("done") or 0),
        "total": int(job.get("total") or 0),
        **eta,
        "questions": int(job.get("questions") or 0),
        "error": str(job.get("error") or ""),
        "token": str(job.get("token") or ""),
        "model_used": str(job.get("model_used") or ""),
        "report": job.get("report"),
        "created_at": job.get("created_at") or "",
        "elapsed_seconds": elapsed_seconds,
        "actual_elapsed_seconds": elapsed_seconds,
        "actual_avg_page_seconds": (
            round(elapsed_seconds / pages_done, 1) if pages_done else 0
        ),
        "failed_pages": list(job.get("failed_pages") or []),
        "page_errors": list(
            job.get("page_errors") or job.get("failed_pages") or []
        ),
        "empty_pages": list(job.get("empty_pages") or []),
        "split_pages": list(job.get("split_pages") or []),
        "split_notices": list(job.get("split_notices") or []),
        "verify_calls": int(job.get("verify_calls") or 0),
        "verify_fixes": int(job.get("verify_fixes") or 0),
        "verify_failed": int(job.get("verify_failed") or 0),
        "verify_unmatched": int(job.get("verify_unmatched") or 0),
    }


def _run_scan_job(job_id, path, filename, actor, key, base, model, pages):
    job = None
    with _scan_jobs_lock:
        job = _scan_jobs.get(job_id)
    try:
        if job is None:
            return

        def progress(
            done,
            total,
            questions,
            empty_pages=None,
            page_errors=None,
            verify_calls=0,
            verify_fixes=0,
            verify_failed=0,
            verify_unmatched=0,
            split_pages=None,
        ):
            now = time.monotonic()
            with _scan_jobs_lock:
                current = _scan_jobs.get(job_id)
                if current is None or current.get("state") != "running":
                    return
                next_done = int(done)
                previous_done = int(
                    current.get("pages_done", current.get("done") or 0) or 0
                )
                if next_done > previous_done:
                    last_completed = float(
                        current.get("last_page_completed_monotonic")
                        or current.get("started_monotonic")
                        or now
                    )
                    page_count = next_done - previous_done
                    page_seconds = max(0.1, now - last_completed) / page_count
                    current.setdefault("per_page_seconds", []).extend(
                        [round(page_seconds, 1)] * page_count
                    )
                    current["last_page_completed_monotonic"] = now
                current["done"] = next_done
                current["total"] = int(total)
                current["pages_done"] = next_done
                current["pages_total"] = int(total)
                current["questions"] = int(questions)
                current["empty_pages"] = list(empty_pages or [])
                current["page_errors"] = list(page_errors or [])
                current["split_pages"] = list(split_pages or [])
                current["split_notices"] = scan_import.split_page_notices(
                    split_pages or []
                )
                current["verify_calls"] = int(verify_calls or 0)
                current["verify_fixes"] = int(verify_fixes or 0)
                current["verify_failed"] = int(verify_failed or 0)
                current["verify_unmatched"] = int(verify_unmatched or 0)

        result = scan_import.transcribe_pdf(
            path,
            key,
            base,
            model,
            pages=pages,
            concurrency=1,
            cancel_event=job["cancel_event"],
            progress_cb=progress,
        )
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is None or current.get("state") == "cancelled":
                return
        failed = list(
            result.get("page_errors") or result.get("failed_pages") or []
        )
        empty_pages = list(result.get("empty_pages") or [])
        split_pages = list(result.get("split_pages") or [])
        split_notices = list(
            result.get("split_notices")
            or scan_import.split_page_notices(split_pages)
        )
        successful_pages = int(result.get("successful_pages") or 0)
        reasons = "；".join(
            "第 %s 页：%s" % (item.get("page"), item.get("error"))
            for item in failed[:5]
        )
        if failed and successful_pages == 0:
            with _scan_jobs_lock:
                current = _scan_jobs.get(job_id)
                if current is None or current.get("state") == "cancelled":
                    return
                current.update({
                    "state": "failed",
                    "done": len(pages),
                    "total": len(pages),
                    "pages_done": int(current.get("pages_done") or len(pages)),
                    "pages_total": len(pages),
                    "questions": len(result.get("questions") or []),
                    "error": reasons or "有页面转录失败",
                    "failed_pages": failed,
                    "page_errors": failed,
                    "empty_pages": empty_pages,
                    "split_pages": split_pages,
                    "split_notices": split_notices,
                    "verify_calls": int(result.get("verify_calls") or 0),
                    "verify_fixes": int(result.get("verify_fixes") or 0),
                    "verify_failed": int(result.get("verify_failed") or 0),
                    "verify_unmatched": int(
                        result.get("verify_unmatched") or 0
                    ),
                    "model_used": str(result.get("model_used") or model),
                    "finished_monotonic": time.monotonic(),
                })
            return

        report = scan_import.build_preview(result, filename)
        questions = scan_import.mark_scanned(report.pop("_questions"))
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is None or current.get("state") == "cancelled":
                return
        token = _cache_preview(questions, actor, filename, report=report)
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is None or current.get("state") == "cancelled":
                return
            current.update({
                "state": "partial" if failed else "done",
                "done": len(pages),
                "total": len(pages),
                "pages_done": len(pages),
                "pages_total": len(pages),
                "questions": len(questions),
                "error": reasons if failed else "",
                "token": token,
                "report": report,
                "failed_pages": failed,
                "page_errors": failed,
                "empty_pages": empty_pages,
                "split_pages": split_pages,
                "split_notices": split_notices,
                "verify_calls": int(result.get("verify_calls") or 0),
                "verify_fixes": int(result.get("verify_fixes") or 0),
                "verify_failed": int(result.get("verify_failed") or 0),
                "verify_unmatched": int(result.get("verify_unmatched") or 0),
                "model_used": str(result.get("model_used") or model),
                "finished_monotonic": time.monotonic(),
            })
    except scan_import.ScanCancelled:
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is not None and current.get("state") == "running":
                current.update({
                    "state": "cancelled",
                    "error": "任务已取消",
                })
    except Exception as exc:  # noqa: BLE001 - background jobs report failure
        _log.exception("[scan] job failed job=%s", job_id)
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is not None and current.get("state") == "running":
                current.update({
                    "state": "failed",
                    "error": str(exc)[:300],
                })
    finally:
        _remove_upload(path)
        with _scan_jobs_lock:
            current = _scan_jobs.get(job_id)
            if current is not None and current.get("finished_monotonic") is None:
                current["finished_monotonic"] = time.monotonic()


def _join_preview_reason(*parts):
    return "；".join(
        str(part or "").strip("；; ")
        for part in parts
        if str(part or "").strip("；; ")
    )


def _add_preview_note(item, note):
    text = str(note or "").strip("；; ")
    if not text:
        return
    notes = item.get("notes")
    if not isinstance(notes, list):
        notes = [str(notes)] if notes else []
    if text not in notes:
        notes.append(text)
    item["notes"] = notes
    item["reason"] = _join_preview_reason(item.get("reason"), text)


def _normalize_nested_formula_statuses(items):
    """Restore stem-only blocking after preview snapshots or AI edits."""
    normalized = []
    for raw_item in items or []:
        if not isinstance(raw_item, dict):
            continue
        item = dict(raw_item)
        original = item.get("check_texts")
        original = original if isinstance(original, dict) else {}
        structural_reason = (
            "题干为空"
            if not str(item.get("stem") or "").strip()
            else ""
        )
        for stem in (
            () if structural_reason else (item.get("stem"), original.get("stem"))
        ):
            if not str(stem or "").strip():
                continue
            reason = import_csv.stem_formula_blocking_reason(stem)
            if reason:
                structural_reason = reason
                break
        if not structural_reason:
            normalized.append(item)
            continue

        existing_reason = str(item.get("reason") or "").strip("；; ")
        reason = (
            structural_reason
            if not existing_reason or structural_reason in existing_reason
            else _join_preview_reason(existing_reason, structural_reason)
        )
        notes = item.get("notes")
        if not isinstance(notes, list):
            notes = [str(notes)] if notes else []
        if structural_reason not in notes:
            notes.append(structural_reason)
        item.update({
            "status": "reject",
            "base_status": "reject",
            "reason": reason,
            "base_reason": reason,
            "source_reason": item.get("source_reason") or reason,
            "notes": notes,
            "math_normalization_ok": False,
            "math_normalization_error": structural_reason,
        })
        normalized.append(item)
    return normalized


def _formula_reason(item):
    """保留公式问题原因，替换知识点原因时不误删它们。"""
    pieces = [
        part.strip()
        for part in re.split(r"[；;]", str(item.get("reason") or ""))
        if part.strip()
    ]
    return "；".join(
        part for part in pieces
        if not part.startswith("知识点「")
        and not part.startswith("知识点由 AI 标注")
        and not part.startswith("未匹配，建议新增")
        and not part.startswith("未配置 AI Key")
        and not part.startswith("AI 标注失败")
    )


def _ai_kp_reason(result):
    basis = re.sub(r"\s+", " ", str(result.get("reason") or "")).strip()
    prefix = "知识点由 AI 标注："
    return (prefix + basis)[:30].rstrip(" ，,；;。")


def _attach_kp_suggestions(report, key, base, model):
    """预览时自动给缺失知识点逐题并发标注，并写回暂存题目。"""
    kps = list(db.load_kps().keys())
    kp_set = set(kps)
    report["kps"] = kps
    questions = report.get("_questions") or {}
    candidates = []
    for item in report.get("items") or []:
        question = _preview_question(questions, item["line"])
        existing = str((question or {}).get("kp_main") or "")
        item["kp_suggest"] = existing if existing in kp_set else ""
        item["kp_suggest_reason"] = ""
        item["need_new"] = False
        if not existing and question:
            candidates.append({
                "line": item["line"],
                "stem": question.get("stem") or "",
                "answer": question.get("answer") or "",
                "solution": question.get("solution") or "",
            })
    if not candidates:
        report["need_new_count"] = 0
        return report

    if not key:
        candidate_lines = {candidate["line"] for candidate in candidates}
        for item in report.get("items") or []:
            if item["line"] not in candidate_lines:
                continue
            formula_reason = _formula_reason(item)
            _add_preview_note(item, "未配置 AI Key，知识点待打标")
            if formula_reason:
                _add_preview_note(item, formula_reason)
        report["pass"] = sum(
            1 for item in report.get("items") or [] if item.get("status") == "pass"
        )
        report["warn"] = sum(
            1 for item in report.get("items") or [] if item.get("status") == "warn"
        )
        report["need_new_count"] = 0
        return report

    by_line = {
        str(result.get("line")): result
        for result in autolevel.tag_kp_items(
            candidates,
            key,
            base,
            model,
            kps=kps,
            retries=0,
            timeout=30,
            workers=8,
        ).get("results") or []
        if result.get("line") is not None
    }
    for item in report.get("items") or []:
        result = by_line.get(str(item["line"]))
        if not result:
            continue
        question = _preview_question(questions, item["line"])
        formula_reason = _formula_reason(item)
        if result.get("need_new"):
            item["need_new"] = True
            item["kp_suggest"] = ""
            detail = str(result.get("reason") or result.get("suggest") or "").strip()
            item["kp_suggest_reason"] = detail
            suggestion = str(result.get("suggest") or "").strip()
            if suggestion.startswith("建议新增："):
                suggestion = suggestion.split("：", 1)[1].strip()
            reason = (
                "未匹配，建议新增：%s" % suggestion
                if suggestion
                else "未匹配，建议新增：待补充"
            )
            _add_preview_note(item, reason[:30])
            if formula_reason:
                _add_preview_note(item, formula_reason)
            continue
        suggested = result.get("kp_main")
        if suggested in kp_set:
            item["kp_main"] = suggested
            item["kp_suggest"] = suggested
            item["kp_suggest_reason"] = str(result.get("reason") or "")
            item["need_new"] = False
            _add_preview_note(item, _ai_kp_reason(result))
            if formula_reason:
                _add_preview_note(item, formula_reason)
            if question is not None:
                question["kp_main"] = suggested
            continue
        detail = str(result.get("reason") or "").strip()
        item["kp_suggest"] = ""
        item["kp_suggest_reason"] = detail
        _add_preview_note(
            item,
            ("AI 标注失败：%s" % (detail or "未返回合法知识点"))[:80],
        )
        if formula_reason:
            _add_preview_note(item, formula_reason)
    report["pass"] = sum(
        1 for item in report.get("items") or [] if item.get("status") == "pass"
    )
    report["warn"] = sum(
        1 for item in report.get("items") or [] if item.get("status") == "warn"
    )
    report["need_new_count"] = sum(
        1 for item in report.get("items") or [] if item.get("need_new")
    )
    return report


# ------------------------------------------------------------------ 导入
@router.post("/api/admin/import")
async def admin_import(file: UploadFile = File(...), x_admin_token: Optional[str] = Header(None),
                       authorization: Optional[str] = Header(None)):
    require_admin_or_teacher(x_admin_token, authorization)
    path, suffix = _save_upload(file)
    try:
        if suffix == ".zip":
            with import_zip.prepare_zip_import(path) as prepared:
                rep = import_csv.import_rows(
                    prepared.rows,
                    filename=file.filename or "",
                )
                _apply_image_report(rep, {
                    "images_imported": prepared.images_imported,
                    "images_missing": prepared.images_missing,
                    "images_rejected": prepared.images_rejected,
                    "line_images": prepared.line_images,
                })
        else:
            rep = import_csv.import_file(path)
            _ensure_image_report(rep)
        rep["filename"] = file.filename
        return rep
    except db.DatabaseBusyError as e:
        raise HTTPException(503, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except HTTPException:
        raise
    except Exception as exc:
        _raise_import_internal_error("导入题库", exc)
    finally:
        _remove_upload(path)


@router.post("/api/admin/import/preview")
def admin_import_preview(file: UploadFile = File(...),
                         x_admin_token: Optional[str] = Header(None),
                         authorization: Optional[str] = Header(None),
                         x_llm_key: Optional[str] = Header(None),
                         x_llm_base: Optional[str] = Header(None),
                         x_llm_model: Optional[str] = Header(None)):
    who = require_admin_or_teacher(x_admin_token, authorization)
    path, suffix = _save_upload(file)
    try:
        key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
        if suffix == ".zip":
            with import_zip.prepare_zip_import(path) as prepared:
                report = import_csv.preview_rows(
                    prepared.rows,
                    file.filename or "",
                )
                _apply_image_report(report, {
                    "images_imported": prepared.images_imported,
                    "images_missing": prepared.images_missing,
                    "images_rejected": prepared.images_rejected,
                    "line_images": prepared.line_images,
                })
                report["file"] = file.filename or report.get("file") or ""
        else:
            report = import_csv.preview_file(path)
            _ensure_image_report(report)
        _attach_kp_suggestions(report, key, base, model)
        questions = report.pop("_questions")
        report["token"] = _cache_preview(
            questions,
            who["actor"],
            file.filename or "",
            report=report,
        )
        return report
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except HTTPException:
        raise
    except Exception as exc:
        _raise_import_internal_error("生成导入预览", exc)
    finally:
        _remove_upload(path)


@router.post("/api/admin/import/pdf/preview")
def admin_import_pdf_preview(
    file: UploadFile = File(...),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    who = require_admin_or_teacher(x_admin_token, authorization)
    path, _suffix = _save_upload(file, allowed=(".pdf",))
    try:
        if not scan_import.has_text_layer(path):
            raise HTTPException(
                409,
                detail={
                    "code": "scan_pdf",
                    "message": "这是扫描件（没有文字层），请确认后逐页 AI 转录",
                    "pages": scan_import.page_count(path),
                },
            )
        key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
        report = pdf_import.preview_file(
            path, file.filename or "", key=key, base=base, model=model
        )
        _attach_kp_suggestions(report, key, base, model)
        questions = report.pop("_questions")
        report["token"] = _cache_preview(
            questions,
            who["actor"],
            file.filename or "",
            report=report,
        )
        return report
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except HTTPException:
        raise
    except Exception as exc:
        _raise_import_internal_error("生成 PDF 预览", exc)
    finally:
        _remove_upload(path)


@router.get("/api/admin/import/preview/{token}")
def admin_get_import_preview(
    token: str,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    value = _load_preview(token)
    if value is None:
        _raise_preview_unavailable(token)
    return _preview_response(value)


@router.post("/api/admin/import/preview/{token}/reload")
def admin_reload_import_preview(
    token: str,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    return _preview_response(_reload_preview(token))


class ImportPreviewSnapshotIn(BaseModel):
    items: list[dict]
    need_new_count: int = 0


@router.put("/api/admin/import/preview/{token}")
def admin_update_import_preview(
    token: str,
    body: ImportPreviewSnapshotIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    if _load_preview(token) is None:
        _raise_preview_unavailable(token)
    items = _normalize_nested_formula_statuses(body.items)
    changed = db.update_import_preview_items(
        token,
        items,
        need_new_count=sum(
            1
            for item in items
            if item.get("status") != "reject" and item.get("need_new")
        ),
    )
    value = _load_preview(token) if changed else None
    if value is None:
        _raise_preview_unavailable(token)
    return _preview_response(value)


@router.post("/api/admin/import/scan/preview")
def admin_import_scan_preview(
    file: UploadFile = File(...),
    pages: Optional[str] = Form(None),
    limit: int = Form(scan_import.MAX_PAGES_PER_JOB),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    who = require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先填写 AI Key 再做扫描件转录")
    path, _suffix = _save_upload(file, allowed=(".pdf",))
    try:
        if scan_import.has_text_layer(path):
            raise ValueError("这个 PDF 有文字层，请直接用普通 PDF 预览")
        total_pages = scan_import.page_count(path)
        selected = scan_import.parse_page_spec(
            pages or "1-10",
            total_pages,
            limit=limit,
        )
        job_id = secrets.token_urlsafe(18)
        created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        model_used = scan_import.normalize_vision_model(model)
        started_monotonic = time.monotonic()
        job = {
            "id": job_id,
            "state": "running",
            "done": 0,
            "total": len(selected),
            "pages_done": 0,
            "pages_total": len(selected),
            "per_page_seconds": [],
            "questions": 0,
            "created_at": created_at,
            "started_monotonic": started_monotonic,
            "last_page_completed_monotonic": started_monotonic,
            "finished_monotonic": None,
            "cancel_event": threading.Event(),
            "error": "",
            "token": "",
            "model_used": model_used,
            "report": None,
            "failed_pages": [],
            "page_errors": [],
            "empty_pages": [],
            "split_pages": [],
            "split_notices": [],
            "verify_calls": 0,
            "verify_fixes": 0,
            "verify_failed": 0,
            "verify_unmatched": 0,
        }
        _prune_scan_jobs()
        with _scan_jobs_lock:
            _scan_jobs[job_id] = job
        thread = threading.Thread(
            target=_run_scan_job,
            args=(
                job_id,
                path,
                file.filename or "",
                who["actor"],
                key,
                base or scan_import.DEFAULT_BASE,
                model_used,
                selected,
            ),
            name="scan-import-%s" % job_id[:8],
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            with _scan_jobs_lock:
                _scan_jobs.pop(job_id, None)
            raise
        return {
            "job": job_id,
            "pages": len(selected),
            "chunks": math.ceil(len(selected) / scan_import.CHUNK_SIZE),
            "model_used": model_used,
            "estimate_seconds": int(len(selected) * SCAN_FALLBACK_PAGE_SECONDS),
            "estimate_cost": "≈¥%.2f" % (len(selected) * 0.02),
        }
    except ValueError as exc:
        _remove_upload(path)
        raise HTTPException(400, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _remove_upload(path)
        _raise_import_internal_error("启动扫描转录", exc)


@router.get("/api/admin/import/scan/status")
def admin_import_scan_status(
    job: str = Query(...),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    _prune_scan_jobs()
    with _scan_jobs_lock:
        current = _scan_jobs.get(job)
        if current is None:
            raise HTTPException(404, "扫描任务不存在或已过期")
        snapshot = _scan_snapshot(current)
    return snapshot


@router.delete("/api/admin/import/scan/job")
def admin_import_scan_cancel(
    job: str = Query(...),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    with _scan_jobs_lock:
        current = _scan_jobs.get(job)
        if current is None:
            raise HTTPException(404, "扫描任务不存在或已过期")
        if current.get("state") in ("done", "partial"):
            raise HTTPException(409, "任务已经完成，不能取消")
        if current.get("state") in ("failed", "cancelled"):
            return {"ok": True, "state": current.get("state")}
        current["cancel_event"].set()
        current["state"] = "cancelled"
        current["error"] = "任务已取消"
        current["finished_monotonic"] = time.monotonic()
    return {"ok": True, "state": "cancelled"}


class AdminTokenRotateIn(BaseModel):
    old_token: str
    new_token: str


@router.post("/api/admin/token/rotate")
def rotate_admin_token(
    body: AdminTokenRotateIn,
    x_admin_token: Optional[str] = Header(None),
):
    if not auth.is_admin(x_admin_token) or not auth.is_admin(body.old_token):
        raise HTTPException(403, "旧口令不对")
    return auth.rotate_admin_token(body.new_token)


@router.get("/api/admin/teacher-token/status")
def teacher_token_status(
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    auth.require_admin(x_admin_token, authorization)
    return {"configured": bool(auth.teacher_admin_token())}


@router.post("/api/admin/teacher-token/rotate")
def teacher_token_rotate(
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    auth.require_admin(x_admin_token, authorization)
    return auth.rotate_teacher_admin_token()


@router.post("/api/admin/teacher-token/clear")
def teacher_token_clear(
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    auth.require_admin(x_admin_token, authorization)
    return auth.clear_teacher_admin_token()


class ImportCommitIn(BaseModel):
    token: str
    lines: Optional[list[Union[int, str]]] = None
    overrides: Optional[dict[str, dict]] = None


class RowCommitError(ValueError):
    """一道题自身的校验错误，只应拦下当前行。"""


def _line_value(line):
    try:
        return int(line)
    except (TypeError, ValueError):
        return str(line)


def _line_sort_key(line):
    value = _line_value(line)
    return (0, value) if isinstance(value, int) else (1, value)


def _row_reason(line, reason):
    return "第 %s 行：%s" % (line, str(reason or "未说明原因").strip())


def _question_original(question, math_report=None):
    original = (math_report or {}).get("original")
    if isinstance(original, dict):
        return original
    original = question.get("_import_original")
    if isinstance(original, dict):
        return original
    stats = question.get("stats")
    if isinstance(stats, dict) and isinstance(stats.get("import_original"), dict):
        return stats["import_original"]
    return {}


def _question_stem_blocking_reason(question, math_report=None):
    """Return errors that make a row unusable; non-stem fields never block."""
    original = _question_original(question, math_report)
    stem = question.get("stem")
    if not str(stem or "").strip():
        return "题干为空"
    for candidate in (stem, original.get("stem")):
        if not str(candidate or "").strip():
            continue
        reason = import_csv.stem_formula_blocking_reason(candidate)
        if reason:
            return reason
        garbled = _preview_garbled_stem_reason(candidate)
        if garbled:
            return garbled
    return import_csv.math_validation_reason(
        math_report,
        only_fields=("stem",),
    )


def _apply_overrides(question, override, line):
    if override is None:
        return
    if not isinstance(override, dict):
        raise RowCommitError("overrides 必须是对象")
    for field, label in (("stem", "题干"),):
        if field not in override:
            continue
        value = override.get(field)
        if not isinstance(value, str) or not value.strip():
            raise RowCommitError("%s不能为空" % label)
        stem_reason = import_csv.stem_formula_blocking_reason(value)
        if stem_reason:
            raise RowCommitError(stem_reason)
        question[field] = value.strip()
    if "answer" in override:
        value = override.get("answer")
        if not isinstance(value, str):
            raise RowCommitError("答案必须是文本")
        question["answer"] = value.strip()
    if "level" in override:
        try:
            level = int(override["level"])
        except (TypeError, ValueError) as exc:
            raise RowCommitError("难度必须是 0–5 整数") from exc
        if not 0 <= level <= 5:
            raise RowCommitError("难度必须是 0–5 整数")
        question["level"] = level
    if "kp_main" in override:
        raw_kp = override.get("kp_main")
        kp_main = raw_kp if isinstance(raw_kp, str) else None
        if raw_kp not in (None, "") and (
            not isinstance(raw_kp, str) or kp_main not in db.load_kps()
        ):
            raise RowCommitError("知识点不在枚举内")
        question["kp_main"] = kp_main
    if "solution" in override:
        raw_solution = override.get("solution")
        if not isinstance(raw_solution, list):
            raise RowCommitError("解析必须是步骤数组")
        steps = []
        for index, raw_step in enumerate(raw_solution, 1):
            if not isinstance(raw_step, str) or not raw_step.strip():
                raise RowCommitError("解析的第 %d 步不能为空" % index)
            step = raw_step.strip()
            if "略" in step:
                raise RowCommitError("解析的第 %d 步含「略」" % index)
            steps.append(step)
        question["solution"] = steps


def _question_commit_error(question, allowed_kps=None, math_report=None):
    """返回一道规范化题目的阻断原因；空字符串表示可以入库。"""
    stem_reason = _question_stem_blocking_reason(question, math_report)
    if stem_reason:
        return stem_reason

    answer = question.get("answer")
    if answer not in (None, "") and not isinstance(answer, str):
        return "答案必须是文本"

    raw_solution = question.get("solution")
    if raw_solution is None:
        raw_solution = []
    if not isinstance(raw_solution, list):
        return "解析必须是步骤数组"
    steps = []
    for index, raw_step in enumerate(raw_solution, 1):
        if not isinstance(raw_step, str):
            return "解析的第 %d 步必须是文本" % index
        if raw_step.strip():
            steps.append(raw_step.strip())
    question["solution"] = steps
    solution_reason = import_csv.solution_completeness_reason(steps)
    if solution_reason:
        return solution_reason

    level = question.get("level")
    if level not in (None, ""):
        try:
            number = float(level)
        except (TypeError, ValueError):
            return "难度必须是 0–5 整数"
        if not number.is_integer() or not 0 <= number <= 5:
            return "难度必须是 0–5 整数"

    raw_kp = question.get("kp_main")
    if raw_kp not in (None, ""):
        if not isinstance(raw_kp, str):
            return "知识点不在枚举内"
        if allowed_kps is None:
            allowed_kps = set(db.load_kps())
        if raw_kp not in allowed_kps:
            return "知识点不在枚举内"
    return ""


def _preview_item_map(items):
    return {
        str(_line_value(item.get("line"))): item
        for item in (items or [])
        if isinstance(item, dict) and item.get("line") is not None
    }


def _resolve_ai_input_items(token, values):
    """Resolve AI input by preview line, filling omitted text from report items."""
    preview = _load_preview(token) if token else None
    if token and preview is None:
        _raise_preview_unavailable(token)
    item_map = _preview_item_map((preview or {}).get("items"))
    resolved = []
    for raw in values:
        value = dict(raw)
        line = _line_value(value.get("line"))
        saved = item_map.get(str(line))
        if saved:
            for field in ("stem", "answer", "solution", "kp_main", "type"):
                value[field] = saved.get(field, "")
            latex_field = str(value.get("field") or "")
            if latex_field in {"stem", "answer", "solution"}:
                saved_text = saved.get(latex_field)
                if isinstance(saved_text, (list, tuple)):
                    saved_text = "\n".join(str(step or "") for step in saved_text)
                value["text"] = str(saved_text or "")
            value["level"] = saved.get("level")
        value["line"] = line
        resolved.append(value)
    return preview, resolved


def _preview_garbled_stem_reason(stem):
    checker = getattr(import_csv, "_garbled_stem_reason", None)
    if callable(checker):
        return str(checker(stem) or "")
    text = str(stem or "")
    bad = text.count("\ufffd")
    if bad >= 3 or bad / max(1, len(text)) > 0.05:
        return "题干含乱码字符（OCR 失败），建议重新识别"
    return ""


def _preview_validation_state(item):
    """Rebuild one preview row through the normal import validator."""
    solution = item.get("solution")
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(step or "") for step in solution)
    row = {
        "stem": str(item.get("stem") or ""),
        "answer": str(item.get("answer") or ""),
        "solution": str(solution or ""),
        "kp_main": str(item.get("kp_main") or ""),
        "level": item.get("level"),
        "type": str(item.get("type") or ""),
        "options": "；".join(
            str(option or "") for option in (item.get("options") or [])
        ),
        "source": str(item.get("source") or ""),
        "images": "|".join(
            str(image or "") for image in (item.get("images") or [])
        ),
    }
    question, reject_reason, warning = import_csv.validate(
        row,
        item.get("line"),
        math_validate=True,
    )
    if question is None:
        return None, str(reject_reason or "题目校验未通过")

    math_report = question.get("_math_normalization") or {}
    stem = question.get("stem") or ""
    answer = question.get("answer") or ""
    steps = question.get("solution") or []
    blocking = _question_stem_blocking_reason(question, math_report)
    if blocking:
        return None, blocking

    original = _question_original(question, math_report)
    answer_formula_reason = import_csv.formula_warning(
        answer=original.get("answer") or answer,
    )
    solution_formula_reason = import_csv.solution_formula_pending_note(
        original.get("solution", steps),
        math_report,
    )
    warnings = import_csv.math_validation_warnings(math_report)
    result_reason = _join_preview_reason(
        warning,
        answer_formula_reason,
        solution_formula_reason,
        *warnings,
    )
    return question, result_reason


def _sync_ai_preview(token, mode, results):
    """Apply AI results to preview items, revalidate, and refresh questions."""
    if not token:
        return []
    preview = _load_preview(token)
    if preview is None:
        _raise_preview_unavailable(token)
    items = preview.get("items") or []
    questions = preview.get("questions") or {}
    item_map = _preview_item_map(items)
    touched = set()
    allowed_kps = set(db.load_kps())

    for result in results or []:
        if not isinstance(result, dict):
            continue
        line = _line_value(result.get("line"))
        item = item_map.get(str(line))
        if item is None:
            continue

        if mode == "solution" and result.get("ok") and result.get("solution"):
            item["solution"] = [
                str(step).strip()
                for step in result.get("solution") or []
                if str(step).strip()
            ]
            generated_answer = str(result.get("answer") or "").strip()
            if generated_answer and not str(item.get("answer") or "").strip():
                item["answer"] = generated_answer
        elif mode == "answer" and result.get("answer"):
            if result.get("status") == "filled" or result.get("ok"):
                item["answer"] = str(result.get("answer") or "").strip()
        elif mode == "latex" and result.get("ok"):
            field = str(result.get("field") or "")
            text = result.get("text")
            if field in {"stem", "answer", "solution"} and isinstance(text, str):
                item[field] = (
                    import_csv.split_solution_text(text)
                    if field == "solution"
                    else text
                )
        elif mode == "level":
            try:
                level = int(result.get("level"))
            except (TypeError, ValueError):
                level = None
            if level in range(6):
                item["level"] = level
        elif mode == "kp":
            kp_main = str(result.get("kp_main") or "").strip()
            if kp_main in allowed_kps:
                item["kp_main"] = kp_main
        else:
            continue
        touched.add(str(line))

    synced_items = []
    for line_key in touched:
        item = item_map[line_key]
        question, reason = _preview_validation_state(item)
        status = "pass" if question is not None else "reject"
        if question is not None:
            questions[line_key] = question
            item["qid"] = question.get("id") or ""
            item["stem"] = question.get("stem") or ""
            item["answer"] = question.get("answer") or ""
            item["solution"] = list(question.get("solution") or [])
            item["kp_main"] = question.get("kp_main") or ""
            item["level"] = (
                None if question.get("_level_was_missing") else question.get("level")
            )
        else:
            questions.pop(line_key, None)
            item["qid"] = ""
        item["status"] = status
        item["reason"] = reason
        item["base_status"] = status
        item["base_reason"] = reason
        item["source_reason"] = reason
        item["notes"] = [
            part.strip()
            for part in re.split(r"[；;]", reason)
            if part.strip()
        ]
        item["formula_unwrapped"] = any(
            import_csv.has_unwrapped_math(value)
            for value in (
                item.get("stem"),
                item.get("answer"),
                item.get("solution"),
            )
        )
        item["math_normalization_ok"] = status == "pass"
        item["math_normalization_error"] = "" if status == "pass" else reason
        synced_items.append(item)

    if touched:
        need_new_count = sum(
            1 for item in items
            if item.get("status") != "reject" and item.get("need_new")
        )
        db.update_import_preview_items(
            token,
            items,
            need_new_count=need_new_count,
            questions=questions,
        )
    return synced_items


@router.post("/api/admin/import/commit")
def admin_import_commit(body: ImportCommitIn,
                        x_admin_token: Optional[str] = Header(None),
                        authorization: Optional[str] = Header(None)):
    who = require_admin_or_teacher(x_admin_token, authorization)
    preview = _load_preview(body.token)
    if preview is None:
        _raise_preview_unavailable(body.token)
    questions = preview["questions"]
    question_map = {str(line): question for line, question in questions.items()}
    pass_lines = sorted(question_map, key=_line_sort_key)
    requested = {str(line) for line in body.lines} if body.lines else None
    selected_count = len(requested) if requested is not None else len(pass_lines)
    batch_id = "imp_%s_%s" % (
        datetime.now().strftime("%Y%m%d%H%M%S%f"),
        secrets.token_hex(4),
    )
    remaining_token = ""
    remaining_items = []
    created_qids = []
    skipped_reasons = {}
    rejects = []
    skipped = []
    commit_warnings = []
    failed = []
    write_failure = None
    try:
        db.init_db()
        allowed_kps = set(db.load_kps())
        commit_questions = []
        for line in pass_lines:
            if requested is not None and line not in requested:
                continue
            display_line = _line_value(line)
            try:
                question = dict(question_map[line])
                if str(preview.get("file") or preview.get("filename") or "").lower().endswith(".pdf"):
                    question = pdf_import.sanitize_question(question)
                _apply_overrides(
                    question,
                    (body.overrides or {}).get(str(line)),
                    display_line,
                )
                # 即使前端漏传 overrides，也保证最终落库的是规范化后的文本。
                question.pop("_math_normalization", None)
                commit_questions.append((line, question))
            except RowCommitError as exc:
                reason = _row_reason(display_line, exc)
                _log.warning("老师导入第 %s 行被拦：%s", display_line, exc)
                rejects.append({"line": display_line, "reason": reason})
            except Exception as exc:
                if write_failure is None:
                    write_failure = exc
                reason = _row_reason(
                    display_line,
                    "预处理失败：%s: %s" % (type(exc).__name__, str(exc)[:180]),
                )
                _log.warning("老师导入第 %s 行失败：%s", line, reason)
                failed.append({"line": display_line, "reason": reason})

        normalized_questions = mathnorm.normalize_questions_bulk(
            (question for _line, question in commit_questions),
            validate=True,
        )
        with db.conn() as c:
            for (line, _source_question), (
                question,
                math_report,
            ) in zip(commit_questions, normalized_questions):
                display_line = _line_value(line)
                try:
                    for warning in import_csv.math_validation_warnings(math_report):
                        commit_warnings.append({
                            "line": display_line,
                            "reason": _row_reason(display_line, warning),
                        })
                    original = math_report.get("original") or {}
                    solution_formula_reason = (
                        import_csv.solution_formula_pending_note(
                            original.get("solution", question.get("solution")),
                            math_report,
                        )
                    )
                    if solution_formula_reason:
                        commit_warnings.append({
                            "line": display_line,
                            "reason": _row_reason(
                                display_line,
                                solution_formula_reason,
                            ),
                        })
                    question.setdefault("_import_original", math_report["original"])
                    problem = _question_commit_error(
                        question,
                        allowed_kps,
                        math_report=math_report,
                    )
                    if problem:
                        raise RowCommitError(problem)
                    question = import_csv.prepare_for_db(question)
                    question["proof_state"] = "pending"
                    created, hit_id = db.upsert_question(
                        question,
                        connection=c,
                        with_hit=True,
                    )
                except RowCommitError as exc:
                    reason = _row_reason(display_line, exc)
                    _log.warning("老师导入第 %s 行被拦：%s", display_line, exc)
                    rejects.append({"line": display_line, "reason": reason})
                    continue
                except Exception as exc:
                    if write_failure is None:
                        write_failure = exc
                    reason = _row_reason(
                        display_line,
                        "写库失败：%s: %s" % (type(exc).__name__, str(exc)[:180]),
                    )
                    _log.warning("老师导入第 %s 行失败：%s", line, reason)
                    failed.append({"line": display_line, "reason": reason})
                    continue
                if created:
                    created_qids.append(question["id"])
                else:
                    duplicate_reason = "题干与知识点已存在（与 %s 重复）" % (
                        hit_id or "未知题号"
                    )
                    reason = "题干与知识点已存在"
                    _log.info("老师导入第 %s 行跳过：%s", line, reason)
                    skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
                    skipped.append({
                        "line": display_line,
                        "reason": _row_reason(display_line, duplicate_reason),
                    })
            if requested is not None:
                preview_items = _preview_item_map(preview.get("items"))
                missing_lines = []
                for line in requested - set(pass_lines):
                    display_line = _line_value(line)
                    item = preview_items.get(str(display_line))
                    if item is not None and item.get("status") == "reject":
                        reason = _row_reason(
                            display_line,
                            item.get("reason") or "仍未通过导入校验",
                        )
                        rejects.append({"line": display_line, "reason": reason})
                    else:
                        missing_lines.append(display_line)
                missing = len(missing_lines)
                if missing:
                    reason = "预览中找不到该行"
                    _log.warning("老师导入有 %d 个勾选行在预览中不存在", missing)
                    skipped_reasons[reason] = missing
                    skipped.extend({
                        "line": line,
                        "reason": _row_reason(line, reason),
                    } for line in sorted(
                        missing_lines,
                        key=_line_sort_key,
                    ))
            if created_qids:
                db.create_import_batch(
                    batch_id, who["actor"], preview.get("file") or preview.get("filename") or "", created_qids, connection=c
                )
                remaining_token, remaining_items = _rotate_preview_after_commit(
                    preview,
                    requested if requested is not None else pass_lines,
                    connection=c,
                )
    except db.DatabaseBusyError as exc:
        detail = "入库失败：%s: %s" % (type(exc).__name__, str(exc)[:120])
        raise HTTPException(400, detail) from exc
    except HTTPException:
        raise
    except Exception as exc:
        detail = "入库失败：%s: %s" % (type(exc).__name__, str(exc)[:120])
        raise HTTPException(400, detail) from exc
    if not created_qids:
        if write_failure is not None:
            detail = "本批所有题都未入库；首个写库错误：%s: %s" % (
                type(write_failure).__name__,
                str(write_failure)[:120],
            )
        else:
            detail = "本批所有题都未入库，逐行原因见 rejects / skipped / failed"
        raise HTTPException(
            400,
            detail={
                "message": detail,
                "ok": 0,
                "queued": 0,
                "skipped": skipped,
                "failed": failed,
                "rejected": len(rejects),
                "rejects": rejects,
                "warnings": commit_warnings,
                "skipped_reasons": skipped_reasons,
            },
        )
    return {
        "ok": len(created_qids),
        "queued": len(created_qids),
        "skipped": skipped,
        "failed": failed,
        "failed_count": len(rejects) + len(skipped) + len(failed),
        "rejected": len(rejects),
        "rejects": rejects,
        "warnings": commit_warnings,
        "skipped_reasons": skipped_reasons,
        "batch_id": batch_id,
        "remaining_token": remaining_token,
        "remaining_items": remaining_items,
    }


class AutolevelItemIn(BaseModel):
    line: Union[int, str]
    stem: str = ""
    answer: str = ""
    solution: str = ""


class AutolevelIn(BaseModel):
    items: list[AutolevelItemIn] = []
    token: str = ""


class AutokpItemIn(BaseModel):
    line: Union[int, str]
    stem: str = ""
    answer: str = ""
    solution: str = ""


class AutokpIn(BaseModel):
    items: list[AutokpItemIn] = []
    token: str = ""


class FormatOneIn(BaseModel):
    stem: str = ""
    answer: str = ""
    solution: list[str] = []


@router.post("/api/admin/format/one")
def admin_format_one(
    body: FormatOneIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    original = body.model_dump()
    normalized, report = mathnorm.normalize_question(original)
    changes = []
    for field in ("stem", "answer", "solution"):
        before = original.get(field)
        after = normalized.get(field)
        if field == "solution":
            before = "\n".join(before or [])
            after = "\n".join(after or [])
        if str(before or "") != str(after or ""):
            changes.append({
                "field": field,
                "before": str(before or ""),
                "after": str(after or ""),
            })
    errors = {
        field: result.get("error")
        for field, result in (report.get("fields") or {}).items()
        if not result.get("ok") and result.get("error")
    }
    return {
        "stem": normalized.get("stem") or "",
        "answer": normalized.get("answer") or "",
        "solution": normalized.get("solution") or [],
        "changes": changes,
        "errors": errors,
    }


class SolutionGenItemIn(BaseModel):
    line: Union[int, str]
    stem: str = ""
    answer: str = ""
    kp_main: str = ""
    type: str = ""


class SolutionGenIn(BaseModel):
    items: list[SolutionGenItemIn] = []
    token: str = ""


class AnswerFillItemIn(BaseModel):
    line: Union[int, str]
    stem: str = ""
    solution: str = ""
    answer: str = ""
    type: str = ""


class AnswerFillIn(BaseModel):
    items: list[AnswerFillItemIn] = []
    token: str = ""


class LatexFixItemIn(BaseModel):
    line: Union[int, str]
    field: str
    text: str
    error: str = ""


class LatexFixIn(BaseModel):
    items: list[LatexFixItemIn] = []
    token: str = ""


@router.post("/api/admin/autokp")
def admin_autokp(
    body: AutokpIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先在设置里填 AI Key")
    if len(body.items) > 20:
        raise HTTPException(400, "一次最多标 20 题")
    kps = list(db.load_kps().keys())
    _preview, items = _resolve_ai_input_items(
        body.token,
        [item.model_dump() for item in body.items],
    )
    result = autolevel.tag_kp_items(
        items, key, base, model, kps=kps
    )
    _raise_llm_failure(result)
    result["preview_items"] = _sync_ai_preview(
        body.token,
        "kp",
        result.get("results") or [],
    )
    return result


@router.post("/api/admin/solution/gen")
def admin_solution_gen(
    body: SolutionGenIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先在设置里填 AI Key")
    if len(body.items) > 20:
        raise HTTPException(400, "一次最多 20 道，请分批")
    _preview, items = _resolve_ai_input_items(
        body.token,
        [item.model_dump() for item in body.items],
    )
    result = autolevel.generate_solutions(items, key, base, model)
    result["preview_items"] = _sync_ai_preview(
        body.token,
        "solution",
        result.get("results") or [],
    )
    return result


@router.post("/api/admin/answer/fill")
def admin_answer_fill(
    body: AnswerFillIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先在设置里填 AI Key")
    if len(body.items) > 20:
        raise HTTPException(400, "一次最多 20 道，请分批")
    _preview, items = _resolve_ai_input_items(
        body.token,
        [item.model_dump() for item in body.items],
    )
    result = autolevel.fill_missing_answers(
        items, key, base, model
    )
    _raise_llm_failure(result)
    result["preview_items"] = _sync_ai_preview(
        body.token,
        "answer",
        result.get("results") or [],
    )
    return result


@router.post("/api/admin/latex/fix")
def admin_latex_fix(
    body: LatexFixIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先在设置里填 AI Key")
    if len(body.items) > 20:
        raise HTTPException(400, "一次最多 20 条，请分批")
    invalid = next(
        (item for item in body.items if item.field not in {"stem", "answer", "solution"}),
        None,
    )
    if invalid is not None:
        raise HTTPException(400, "第 %s 行的 field 只能是 stem / answer / solution" % invalid.line)
    fix_rule = (
        "只修 LaTeX 语法与包裹，不改题意、答案、数值、条件或中文内容。"
        "必须把圆周率的 pi 改为 \\pi，把被 $ 切断的双阶乘改为连续的 !!，"
        "分数使用 \\dfrac，例如 \\dfrac{\\pi}{2}。"
    )
    _preview, items = _resolve_ai_input_items(
        body.token,
        [item.model_dump() for item in body.items],
    )
    first_pass_items = [
        {
            **item,
            "error": "%s\n原始校验信息：\n%s" % (
                fix_rule,
                item.get("error") or "（未提供）",
            ),
        }
        for item in items
    ]
    first = autolevel.fix_latex_items(first_pass_items, key, base, model)
    first_results = list(first.get("results") or [])
    retry_items = []
    for original, result in zip(items, first_results):
        fixed = str(result.get("text") or "")
        needs_retry = (
            not result.get("ok")
            or not result.get("changed")
            or fixed.strip() == str(original.get("text") or "").strip()
        )
        if not needs_retry:
            continue
        retry_items.append({
            **original,
            "error": (
                "第二轮强化修复：第一轮未成功。再次检查并严格只做 LaTeX 语法修复，"
                "不得改题意。重点检查：圆周率 pi 必须是 \\pi；双阶乘 !! 必须连续，"
                "不能拆成 $...$ 两段；分数用 \\dfrac，如 \\dfrac{\\pi}{2}。"
                "第一轮原因：%s\n原始校验信息：\n%s"
                % (
                    result.get("reason") or "模型返回 changed=false 或无有效结果",
                    original.get("error") or "（未提供）",
                )
            ),
        })

    if not retry_items:
        return {
            "results": first_results,
            "preview_items": _sync_ai_preview(
                body.token,
                "latex",
                first_results,
            ),
        }

    retry = autolevel.fix_latex_items(retry_items, key, base, model)
    retry_by_key = {
        (result.get("line"), result.get("field")): result
        for result in (retry.get("results") or [])
    }
    merged = []
    for original, first_result in zip(items, first_results):
        retry_result = retry_by_key.get((original.get("line"), original.get("field")))
        if retry_result is None:
            merged.append(first_result)
            continue
        fixed = str(retry_result.get("text") or "")
        changed = bool(
            retry_result.get("changed")
            or (
                retry_result.get("ok")
                and fixed.strip()
                and fixed.strip() != str(original.get("text") or "").strip()
            )
        )
        merged.append({
            **retry_result,
            "changed": changed,
            "retry_attempted": True,
            "first_reason": str(first_result.get("reason") or ""),
            "reason": (
                str(retry_result.get("reason") or "")
                or (
                    "第二轮仍返回 changed=false（模型认为内容本身有错，"
                    "按规则不允许改）"
                    if retry_result.get("ok") and not changed
                    else ""
                )
            ),
        })
    return {
        "results": merged,
        "preview_items": _sync_ai_preview(body.token, "latex", merged),
    }


@router.post("/api/admin/autolevel")
def admin_autolevel(
    body: AutolevelIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    require_admin_or_teacher(x_admin_token, authorization)
    key, base, model = _llm_headers(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        raise HTTPException(400, "先在设置里填 AI Key")
    if len(body.items) > 20:
        raise HTTPException(400, "一次最多标 20 道")
    _preview, items = _resolve_ai_input_items(
        body.token,
        [item.model_dump() for item in body.items],
    )
    result = autolevel.tag_items(
        items, key, base, model
    )
    _raise_llm_failure(result)
    result["preview_items"] = _sync_ai_preview(
        body.token,
        "level",
        result.get("results") or [],
    )
    return result


class ImportUndoIn(BaseModel):
    batch_id: str


@router.post("/api/admin/import/undo")
def admin_import_undo(body: ImportUndoIn,
                      x_admin_token: Optional[str] = Header(None),
                      authorization: Optional[str] = Header(None)):
    require_admin_or_teacher(x_admin_token, authorization)
    db.init_db()
    return {"removed": db.undo_import_batch(body.batch_id)}


def _flat_field(value, separator):
    if isinstance(value, (list, tuple)):
        return separator.join(str(item or "") for item in value)
    return "" if value is None else str(value)


def _stored_import_originals():
    """Read import-time originals from persisted question metadata."""
    with db.conn() as c:
        rows = c.execute("SELECT id, stats FROM questions").fetchall()
    originals = {}
    for row in rows:
        try:
            stats = json.loads(row["stats"] or "{}")
        except (TypeError, ValueError):
            continue
        original = stats.get("import_original") if isinstance(stats, dict) else None
        if isinstance(original, dict):
            originals[row["id"]] = original
    return originals


@router.get("/api/admin/export")
def admin_export(fmt: str = Query("json"),
                 x_admin_token: Optional[str] = Header(None),
                 authorization: Optional[str] = Header(None)):
    auth.require_admin(x_admin_token, authorization)
    fmt = (fmt or "json").strip().lower()
    if fmt not in ("json", "csv"):
        raise HTTPException(400, "fmt 只能是 json 或 csv")
    stamp = datetime.now().strftime("%Y%m%d")
    questions = db.export_questions()
    originals = _stored_import_originals()
    if fmt == "json":
        payload = {
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "count": len(questions),
            "questions": [
                {
                    **question,
                    **(
                        {"original_texts": originals[question["id"]]}
                        if question["id"] in originals
                        else {}
                    ),
                }
                for question in questions
            ],
        }
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition":
                    'attachment; filename="questions_%s.json"' % stamp,
            },
        )

    output = io.StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(["题号", "题干", "答案", "解析", "知识点", "难度", "题型",
                     "出处", "选项", "图片", "原题干", "原答案", "原解析"])
    for q in questions:
        original = originals.get(q.get("id")) or {}
        writer.writerow([
            q.get("id") or "", q.get("stem") or "", q.get("answer") or "",
            _flat_field(q.get("solution"), "\n"), q.get("kp_main") or "",
            q.get("level") if q.get("level") is not None else "",
            q.get("type") or "", q.get("source") or "",
            _flat_field(q.get("options"), ";"),
            _flat_field(q.get("images"), "|"),
            original.get("stem") or "",
            original.get("answer") or "",
            _flat_field(original.get("solution"), "\n"),
        ])
    return Response(
        content=output.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                'attachment; filename="questions_%s.csv"' % stamp,
        },
    )


# ------------------------------------------------------------------ 审核
@router.get("/api/admin/queue")
def queue(x_admin_token: Optional[str] = Header(None),
          authorization: Optional[str] = Header(None)):
    require_admin_or_teacher(x_admin_token, authorization)
    return {
        "items": db.pending_queue(),
        "reports": db.queue_reports(),
        "counts": db.practice_counts(),
    }


@router.get("/api/admin/rejected")
def rejected_questions(x_admin_token: Optional[str] = Header(None),
                       authorization: Optional[str] = Header(None)):
    require_admin_or_teacher(x_admin_token, authorization)
    return {
        "items": db.rejected_questions(),
        "counts": db.practice_counts(),
    }


class FormulaDelimiterRepairIn(BaseModel):
    ids: list[str] = []
    expected: dict[str, str] = {}


def _formula_repair_source(ids):
    wanted = {str(qid) for qid in (ids or []) if str(qid).strip()}
    items = db.rejected_questions()
    if wanted:
        items = [item for item in items if str(item.get("id")) in wanted]
    return items


@router.post("/api/admin/formula-delimiters/preview")
def preview_formula_delimiter_repairs(
    body: FormulaDelimiterRepairIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Read-only preview. Nothing is written until the confirm endpoint."""
    require_admin_or_teacher(x_admin_token, authorization)
    if len(body.ids) > 500:
        raise HTTPException(400, "一次最多预检 500 道题")
    sources = _formula_repair_source(body.ids)
    previews = [formula_delimiter_repair.inspect_question(item) for item in sources]
    summary = formula_delimiter_repair.summarize(previews)
    for item in previews:
        item.pop("question", None)
    return {
        "ok": True,
        **summary,
        "items": previews,
        "counts": db.practice_counts(),
    }


@router.post("/api/admin/formula-delimiters/repair")
def repair_formula_delimiters(
    body: FormulaDelimiterRepairIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """Recompute the preview, then atomically save confirmed repairs."""
    who = require_admin_or_teacher(x_admin_token, authorization)
    if not body.ids:
        raise HTTPException(400, "先选择要修复的已退回题目")
    if len(body.ids) > 500:
        raise HTTPException(400, "一次最多修复 500 道题")
    sources = _formula_repair_source(body.ids)
    latest = {
        str(item.get("id")): str(item.get("updated_at") or "")
        for item in sources
    }
    stale = [
        qid for qid, expected in body.expected.items()
        if latest.get(str(qid)) != str(expected)
    ]
    if stale:
        raise HTTPException(
            409,
            "题目在预览后发生了变化，请重新预检：%s" % "、".join(stale[:20]),
        )

    previews = [
        formula_delimiter_repair.inspect_question(item)
        for item in sources
    ]
    updates = []
    for preview in previews:
        repaired = preview.get("question") or {}
        changed_fields = {
            change["field"] for change in preview.get("changes") or []
        }
        patch = {
            field: repaired.get(field)
            for field in changed_fields
        }
        patch["proof_state"] = preview["proof_state_after"]
        updates.append({
            "id": preview["id"],
            "patch": patch,
            "reason": (
                "批量修正公式定界符；"
                + ("KaTeX 可渲染" if preview["renderable"] else preview["reason"])
            ),
        })

    saved = db.apply_formula_delimiter_repairs(
        updates,
        actor=who["actor"],
        role=who["role"],
    )
    summary = formula_delimiter_repair.summarize(previews)
    for item in previews:
        item.pop("question", None)
    return {
        "ok": True,
        "saved_count": len(saved),
        **summary,
        "items": previews,
        "counts": db.practice_counts(),
    }


@router.get("/api/admin/deleted")
def deleted_questions(x_admin_token: Optional[str] = Header(None),
                      authorization: Optional[str] = Header(None)):
    # 老师删掉的题要能在运营页的删除列表里找回来，所以这里放行老师。
    auth.require_editor(authorization, x_admin_token)
    return {"items": db.deleted_questions()}


class ReviewIn(BaseModel):
    question_id: str
    action: str
    note: Optional[str] = ""


@router.post("/api/admin/review")
def review(body: ReviewIn, x_admin_token: Optional[str] = Header(None),
           authorization: Optional[str] = Header(None)):
    who = require_admin_or_teacher(x_admin_token, authorization)
    if body.action not in ("pass", "fix", "reject", "pending"):
        raise HTTPException(400, "action 只能是 pass / fix / reject / pending")
    q = db.get_question(body.question_id)
    if not q:
        raise HTTPException(404, "题目不存在")
    if body.action == "pass":
        structural_reason = import_csv.mixed_formula_delimiter_warning(
            q.get("stem"),
            q.get("answer"),
            q.get("solution"),
            q.get("options"),
        )
        if structural_reason:
            raise HTTPException(400, structural_reason)
    if body.action == "pass" and not (q.get("kp_main") or "").strip():
        raise HTTPException(400, "这道题还没有知识点，先补上再通过（没有知识点的题不能给学生看）")
    if body.action == "fix" and not (body.note or "").strip():
        raise HTTPException(400, "「改一改」要写明要改什么")
    if body.action == "pass":
        flags = db.question_flags(body.question_id)
        if flags.get("scan") and flags.get("formula_risk") and not flags.get("formula_checked"):
            raise HTTPException(
                409,
                "这是扫描件转录的题，公式需要人工核对：先改好题干/解析，"
                "再点「公式已核对」，然后才能通过",
            )
    state = {"pass": "rendered", "fix": "proofed", "reject": "rejected",
             "pending": "pending"}[body.action]
    db.set_proof_state(body.question_id, state, actor=who["actor"], role=who["role"],
                       note=(body.note or "").strip())
    message = {
        "pass": "已通过，已从审核队列移出",
        "fix": "已标记为要改，仍在待审队列",
        "reject": "已退回，已从队列移出，可在「已退回」中恢复",
        "pending": "已恢复待审",
    }[body.action]
    return {
        "ok": True,
        "proof_state": state,
        "message": message,
    }


class FormulaCheckedIn(BaseModel):
    question_id: str
    checked: bool = True


@router.post("/api/admin/formula_checked")
def formula_checked(body: FormulaCheckedIn,
                    x_admin_token: Optional[str] = Header(None),
                    authorization: str = Header(None)):
    """人工核对完公式后放行：之后这道题才能被「通过」。"""
    require_admin_or_teacher(x_admin_token, authorization)
    if not db.get_question(body.question_id):
        raise HTTPException(404, "题目不存在")
    db.set_question_flag(body.question_id, "formula_checked", bool(body.checked))
    return {"ok": True, "formula_checked": bool(body.checked)}


@router.post("/api/admin/reports/{rid}/handled")
def report_handled(rid: int, x_admin_token: Optional[str] = Header(None),
                   authorization: Optional[str] = Header(None)):
    require_admin_or_teacher(x_admin_token, authorization)
    db.handle_report(rid)
    return {"ok": True}


# ------------------------------------------------------------------ 改题
IMG_PAT = re.compile(r"!\[[^\]]*\]\(|<img\b|data:image|base64,", re.I)


def _check_stem(stem):
    if not (stem or "").strip():
        raise HTTPException(400, "题干不能为空")
    if IMG_PAT.search(stem):
        raise HTTPException(400, "题干里不许出现图片（截图/base64/<img>）")


class PatchIn(BaseModel):
    stem: Optional[str] = None
    answer: Optional[str] = None
    solution: Optional[list[str]] = None
    kp_main: Optional[str] = None
    kp_rel: Optional[list[str]] = None
    level: Optional[int] = None
    source: Optional[str] = None
    type: Optional[str] = None


@router.patch("/api/questions/{qid}")
def patch_question(qid: str, body: PatchIn, authorization: Optional[str] = Header(None),
                   x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    patch = body.model_dump(exclude_unset=True)
    patch = {k: v for k, v in patch.items() if v is not None or k == "kp_main"}
    if "stem" in patch:
        _check_stem(patch["stem"])
    if "type" in patch and patch["type"] not in db.KINDS:
        raise HTTPException(400, "题型只能是 single / blank / calc / proof")
    if "solution" in patch:
        if any(str(x).strip() in ("略", "同上") for x in patch["solution"]) or not patch["solution"]:
            raise HTTPException(400, "解析至少一步，且不许写「略」「同上」")
    if "kp_rel" in patch and any(r not in db.load_kps() for r in patch["kp_rel"]):
        raise HTTPException(400, "kp_rel 里有不在枚举内的知识点")
    if "kp_main" in patch and patch["kp_main"] is not None and patch["kp_main"] not in db.load_kps():
        raise HTTPException(400, "知识点不在枚举内")
    if "level" in patch and not (0 <= int(patch["level"]) <= 5):
        raise HTTPException(400, "难度只有 0–5 六档")
    out = db.update_question(qid, patch, actor=who["actor"], role=who["role"])
    if out is None:
        raise HTTPException(404, "题目不存在")
    out["message"] = "已更新，学生那头立刻生效；本次改动已记录"
    return out


class OfflineIn(BaseModel):
    reason: Optional[str] = ""


@router.post("/api/questions/{qid}/offline")
def offline(qid: str, body: OfflineIn = None, authorization: Optional[str] = Header(None),
            x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    if not db.get_question(qid):
        raise HTTPException(404, "题目不存在")
    db.offline_question(qid, (body.reason or "") if body else "",
                        actor=who["actor"], role=who["role"])
    return {"ok": True, "message": "已下架：学生看不到，随时能恢复"}


@router.post("/api/questions/{qid}/restore")
def restore(qid: str, authorization: Optional[str] = Header(None),
            x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    if not db.get_question(qid):
        raise HTTPException(404, "题目不存在")
    if not db.restore_question(qid, actor=who["actor"], role=who["role"]):
        raise HTTPException(400, "题目还没有知识点，不能恢复为学生可见")
    return {"ok": True, "message": "已恢复"}


@router.post("/api/questions/{qid}/delete")
def soft_delete(qid: str, authorization: Optional[str] = Header(None),
                x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    q = db.soft_delete_question(qid, actor=who["actor"], role=who["role"])
    if not q:
        raise HTTPException(404, "题目不存在")
    return {"ok": True, "question": q, "message": "已删除：学生看不到，可在运营页恢复"}


@router.post("/api/questions/{qid}/undelete")
def undelete(qid: str, authorization: Optional[str] = Header(None),
             x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    q = db.undelete_question(qid, actor=who["actor"], role=who["role"])
    if not q:
        raise HTTPException(404, "题目不存在")
    return {"ok": True, "question": q, "message": "已恢复"}


@router.delete("/api/questions/{qid}")
def hard_delete(qid: str, hard: Optional[str] = Query(None),
                authorization: Optional[str] = Header(None),
                x_admin_token: Optional[str] = Header(None)):
    # 老师账号（已登录）也能彻底删除：退回的题删不掉，队列会一直堆着。
    # 学生账号不放行 —— 学生删自己的题走 /api/mybank/delete。
    who = require_admin_or_teacher(x_admin_token, authorization)
    if who.get("role") == "student":
        raise HTTPException(403, "学生请在自己的题库里删除导入的题")
    # 接受 1 / true / yes / on，其余一律 400
    if (hard or "").strip().lower() not in ("1", "true", "yes", "on"):
        raise HTTPException(400, "彻底删除必须带 hard=1（或 hard=true）")
    if not db.hard_delete_question(qid, actor=str(who.get("actor") or who.get("role") or "admin")):
        raise HTTPException(404, "题目不存在")
    return {"ok": True, "message": "已彻底删除，相关作答、折叠和练习理由已清理"}


@router.get("/api/questions/{qid}/edit_log")
def edit_log(qid: str, authorization: Optional[str] = Header(None),
             x_admin_token: Optional[str] = Header(None)):
    auth.require_editor(authorization, x_admin_token)
    return {"items": db.edit_logs(qid)}


class RollbackIn(BaseModel):
    log_id: int


@router.post("/api/questions/{qid}/rollback")
def rollback(qid: str, body: RollbackIn, authorization: Optional[str] = Header(None),
             x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    logs = {l["id"]: l for l in db.edit_logs(qid)}
    if body.log_id not in logs:
        raise HTTPException(404, "没有这条改动记录")
    old = logs[body.log_id]["old_value"] or {}
    out = db.update_question(qid, old, actor=who["actor"], role=who["role"])
    return {"ok": True, "question": out, "message": "已回滚到改动前"}


class NewQuestionIn(BaseModel):
    stem: str
    answer: str
    solution: list[str] = []
    kp_main: Optional[str] = None
    level: int = 2
    type: Optional[str] = None
    source: Optional[str] = None
    options: list[str] = []


@router.post("/api/questions")
def create_question(body: NewQuestionIn, authorization: Optional[str] = Header(None),
                    x_admin_token: Optional[str] = Header(None)):
    auth.require_editor(authorization, x_admin_token)
    if not body.stem.strip() or not body.answer.strip():
        raise HTTPException(400, "题干和答案都必须填")
    if body.kp_main and body.kp_main not in db.load_kps():
        raise HTTPException(400, "知识点不在枚举内")
    _check_stem(body.stem)
    if body.type and body.type not in db.KINDS:
        raise HTTPException(400, "题型只能是 single / blank / calc / proof")
    if not (0 <= int(body.level) <= 5):
        raise HTTPException(400, "难度只有 0–5 六档")
    qtype = body.type or ("single" if body.options else "calc")
    options = [str(x).strip() for x in (body.options or []) if str(x).strip()]
    if qtype == "single" and len(options) < 2:
        raise HTTPException(400, "单选题至少要有两个选项")
    steps = [x.strip() for x in (body.solution or []) if x and x.strip()]
    if any(x in ("略", "同上") for x in steps):
        raise HTTPException(400, "解析里不许写「略」「同上」")
    if not steps:
        raise HTTPException(400, "解析至少要写一步（不许留空或占位）")
    qid, created = db.insert_question({
        "stem": body.stem.strip(), "answer": body.answer.strip(),
        "solution": steps,
        "kp_main": body.kp_main, "level": int(body.level),
        "type": qtype,
        "source": body.source, "options": options,
        # 没有知识点就不进学生可见库，落 pending 等打标
        "proof_state": "rendered" if (body.kp_main or "").strip() else "pending",
    })
    if not created:
        raise HTTPException(409, "题干重复，没有写入（同一道题只存一份）")
    return {"id": qid, "proof_state": "rendered" if body.kp_main else "pending"}


# ------------------------------------------------------------------ 批量
class BulkIn(BaseModel):
    ids: list[str]
    kp_main: Optional[str] = None
    level: Optional[int] = None
    source: Optional[str] = None


@router.post("/api/admin/bulk_update")
def bulk_update(body: BulkIn, x_admin_token: Optional[str] = Header(None),
                authorization: Optional[str] = Header(None)):
    who = auth.require_admin(x_admin_token, authorization)
    if body.kp_main and body.kp_main not in db.load_kps():
        raise HTTPException(400, "知识点不在枚举内")
    if len(body.ids) > 100:
        raise HTTPException(400, "一次最多批量改 100 道")
    if body.level is not None and not (0 <= int(body.level) <= 5):
        raise HTTPException(400, "难度只有 0–5 六档")
    patch = {k: v for k, v in body.model_dump(exclude={"ids"}).items() if v is not None}
    n = 0
    old_values = {}
    for qid in body.ids:
        q = db.get_question(qid)
        if not q:
            continue
        old_values[qid] = {k: q.get(k) for k in patch}
        if db.update_question(qid, patch, actor=who["actor"], role=who["role"], log=False):
            n += 1
    if n:
        import json as _json
        with db.conn() as c:
            c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                      " VALUES(?,?,?,?,?,?,?)",
                      ("batch(%d)" % n, str(who["actor"]), who["role"],
                       _json.dumps(list(patch.keys()), ensure_ascii=False),
                       _json.dumps(old_values, ensure_ascii=False),
                       _json.dumps(patch, ensure_ascii=False), db.now_str()))
    return {"ok": True, "updated": n}


class AutotagIn(BaseModel):
    ids: Optional[list[str]] = None
    limit: int = 50
    rounds: int = 2


@router.post("/api/admin/autotag")
def autotag(body: AutotagIn, x_admin_token: Optional[str] = Header(None),
            authorization: Optional[str] = Header(None),
            x_llm_key: Optional[str] = Header(None),
            x_llm_base: Optional[str] = Header(None),
            x_llm_model: Optional[str] = Header(None)):
    """双轮共识打标：优先使用设置页请求头，环境变量只作缺省。"""
    require_admin_or_teacher(x_admin_token, authorization)
    from app import ai
    header_key, header_base, header_model = _llm_headers(
        x_llm_key, x_llm_base, x_llm_model
    )
    key = header_key or (os.environ.get("TAG_KEY") or "").strip()
    base = (
        header_base
        or (os.environ.get("TAG_BASE") or "").strip()
        or ai.DEFAULT_BASE
    )
    model = (
        header_model
        or (os.environ.get("TAG_MODEL") or "").strip()
        or ai.DEFAULT_MODEL
    )
    if not (base and model and key):
        return {"fallback": True, "code": "no_tag_key",
                "message": "没有可用的 AI Key。请到「设置」→「AI 用的 Key」填写 API Key"
                           "并保存；也可以点「可视化编辑」手动改题干、答案、解析、知识点和难度。",
                "items": []}
    kps = list(db.load_kps().keys())
    limit = max(1, min(200, int(body.limit)))
    ids = body.ids
    if not ids:
        with db.conn() as c:
            ids = [r[0] for r in c.execute(
                "SELECT id FROM questions WHERE kp_main IS NULL AND deleted_at IS NULL LIMIT ?", (limit,))]
    items = []
    for qid in ids[:limit]:
        q = db.get_question(qid)
        if not q:
            continue
        prompt = ("把这道高数题归到一个知识点，并给难度 0–5。知识点只能从这些里选：%s\n"
                  "题目：%s\n只输出 JSON：{\"kp\":\"...\",\"level\":0,\"confidence\":0.0,\"reason\":\"...\"}"
                  % ("、".join(kps), q["stem"][:800]))
        rounds = []
        for _ in range(2):   # 契约：双轮共识，固定两轮
            try:
                text = ai._post_chat([{"role": "user", "content": prompt}], key, base, model, json_mode=True)
                rounds.append(ai._json_block(text))
            except Exception as e:
                rounds.append({"error": ai._err(e)})
        first = rounds[0] if len(rounds) > 0 and isinstance(rounds[0], dict) else {}
        second = rounds[1] if len(rounds) > 1 and isinstance(rounds[1], dict) else {}
        first_valid = first.get("kp") in kps
        second_valid = second.get("kp") in kps
        confidence_values = []
        confidence_ok = True
        for raw in (first, second):
            try:
                value = float(raw.get("confidence"))
                if not (0.0 <= value <= 1.0):
                    raise ValueError("out_of_range")
                confidence_values.append(value)
            except (TypeError, ValueError):
                confidence_ok = False
        invalid = not (first_valid and second_valid and confidence_ok)
        items.append({
            "id": qid,
            "kp_suggest": (first.get("kp") or "") if first_valid else "",
            "kp_second": (second.get("kp") or "") if second_valid else "",
            "agree": bool(not invalid and first.get("kp") == second.get("kp")),
            "level_suggest": first.get("level"),
            "confidence": round(min(confidence_values), 2) if confidence_ok else None,
            "reason": str(first.get("reason") or "")[:120],
            "invalid": invalid,
            "raw_kp": first.get("kp") or "",
            "raw_kp_second": second.get("kp") or "",
        })
    return {"fallback": False, "items": items}


class BulkPassIn(BaseModel):
    items: list[dict] = []


@router.post("/api/admin/bulk_pass")
def bulk_pass(body: BulkPassIn, x_admin_token: Optional[str] = Header(None),
              authorization: Optional[str] = Header(None)):
    """只批量采用两轮一致且 confidence>=0.8 的建议，其余跳过。"""
    who = require_admin_or_teacher(x_admin_token, authorization)
    kps = db.load_kps()
    applied, skipped = [], []
    for item in body.items[:200]:
        qid = str(item.get("id") or "").strip()
        kp = item.get("kp_suggest")
        second = item.get("kp_second")
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            confidence = None
        reason = ""
        if item.get("invalid"):
            reason = "建议已被标为 invalid"
        elif item.get("agree") is not True or not kp or kp != second:
            reason = "两轮结果不一致"
        elif kp not in kps:
            reason = "知识点不在枚举内"
        elif confidence is None or confidence < 0.8:
            reason = "把握度低于 0.8"
        elif not db.get_question(qid):
            reason = "题目不存在"
        if reason:
            skipped.append({"id": qid, "reason": reason})
            continue
        patch = {"kp_main": kp}
        try:
            level = int(item.get("level_suggest"))
            if 0 <= level <= 5:
                patch["level"] = level
        except (TypeError, ValueError):
            pass
        db.update_question(qid, patch, actor=who["actor"], role=who["role"])
        db.set_proof_state(qid, "rendered", actor=who["actor"], role=who["role"],
                           note="AI 双轮一致且把握度 >= 0.8，批量通过")
        applied.append(qid)
    return {"ok": True, "applied": applied, "skipped": skipped,
            "applied_count": len(applied), "skipped_count": len(skipped)}
