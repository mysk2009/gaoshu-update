# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from typing import Any, Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from app import auth, db, import_csv, mathnorm, routes_admin


router = APIRouter()
_log = logging.getLogger("uvicorn.error")

# 拍照/截图导入走扫描件转录这条路
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")


class ImportCommitIn(BaseModel):
    file: str = ""
    token: str = ""
    questions: list[dict[str, Any]] = Field(default_factory=list)
    items: list[dict[str, Any]] = Field(default_factory=list)


class DeleteIn(BaseModel):
    qids: list[str] = Field(default_factory=list)


class UndoBatchIn(BaseModel):
    batch_id: str


def _login_user(authorization: Optional[str]) -> int:
    uid = auth.user_id_from(authorization)
    if uid is None:
        raise HTTPException(401, "请先登录")
    return auth.require_self(authorization, uid)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _solution_steps(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(step or "").strip() for step in value if str(step or "").strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            return [str(step or "").strip() for step in parsed if str(step or "").strip()]
        return [
            line.strip()
            for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if line.strip()
        ]
    return []


def _level(value: Any) -> int | str:
    if value is None or value == "":
        return ""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return ""


def _question_type(value: Any, stem: str, options: list[Any]) -> str:
    raw = re.sub(r"\s+", "", _text(value)).casefold()
    aliases = {
        "single_choice": "single", "single": "single", "choice": "single",
        "mcq": "single", "选择": "single", "单选题": "single", "选择题": "single",
        "fill_blank": "blank", "fill": "blank", "blank": "blank",
        "填空": "blank", "填空题": "blank",
        "calculation": "calc", "calc": "calc", "compute": "calc",
        "计算": "calc", "计算题": "calc", "解答": "calc",
        "proof": "proof", "prove": "proof", "证明": "proof", "证明题": "proof",
    }
    if raw in aliases:
        return aliases[raw]
    if options:
        return "single"
    if re.search(r"(?:\bprove\b|证明|求证)", stem, re.I):
        return "proof"
    return "calc"


def _normalize_question(item: dict[str, Any], file_name: str) -> tuple[dict[str, Any], list[str]]:
    stem = _text(item.get("stem")) or _text(item.get("题干")) or _text(item.get("question"))
    answer = _text(item.get("answer")) or _text(item.get("答案"))
    missing = []
    if not stem:
        missing.append("stem")
    # 证明题本来就没有单独的答案文本（题干里就是"证明..."），
    # 不能因为答案为空就把整道题判为不可入库。
    if missing:
        return {}, missing

    kp_main = (
        _text(item.get("kp_main"))
        or _text(item.get("kp"))
        or _text(item.get("知识点"))
    )
    options = _json_list(item.get("options"))
    return {
        "stem": stem,
        "answer": answer,
        "options": options,
        "solution": _solution_steps(item.get("solution")),
        "kp_main": kp_main or None,
        "kp_rel": _json_list(item.get("kp_rel")),
        "level": _level(
            item.get("level")
            if "level" in item
            else item.get("difficulty", item.get("难度"))
        ),
        "type": _question_type(
            item.get("type") or item.get("题型"),
            stem,
            options,
        ),
        "source": _text(item.get("source")) or file_name,
        "proof_state": _text(item.get("proof_state")) or "rendered",
        "images": _json_list(item.get("images")),
        "stats": item.get("stats") if isinstance(item.get("stats"), dict) else {},
    }, []


def _insert_student_question(
    connection,
    qid: str,
    item: dict[str, Any],
    user_id: int,
) -> None:
    stamp = db.now_str()
    stats = dict(item.get("stats") or {})
    stats.setdefault("attempts", 0)
    stats.setdefault("correct_rate", None)
    stats.setdefault("level_fit", None)
    connection.execute(
        "INSERT INTO questions("
        "id,stem,options,answer,solution,kp_main,kp_rel,level,level_fit,"
        "type,source,origin,origin_user,proof_state,created_at,updated_at,stats,images"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            qid,
            item["stem"],
            json.dumps(item["options"], ensure_ascii=False),
            item["answer"],
            json.dumps(item["solution"], ensure_ascii=False),
            item["kp_main"],
            json.dumps(item["kp_rel"], ensure_ascii=False),
            item["level"],
            None,
            item["type"],
            item["source"],
            "student",
            user_id,
            item["proof_state"],
            stamp,
            stamp,
            json.dumps(stats, ensure_ascii=False),
            json.dumps(item["images"], ensure_ascii=False),
        ),
    )


@router.get("/api/mybank/questions")
def mybank_questions(authorization: Optional[str] = Header(None)):
    uid = _login_user(authorization)
    with db.conn() as connection:
        rows = connection.execute(
            "SELECT * FROM questions "
            "WHERE origin='student' AND origin_user=? AND deleted_at IS NULL "
            "ORDER BY created_at DESC, id DESC",
            (uid,),
        ).fetchall()
    return {
        "ok": True,
        "items": [db.row_to_question(row, with_solution=True) for row in rows],
    }


@router.post("/api/mybank/import/preview")
def mybank_import_preview(
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    token = authorization[7:].strip()
    user = auth.user_by_token(token)
    if not user or user.get("role") != "student":
        raise HTTPException(403, "只有学生可以预览自己的题")

    suffix = os.path.splitext(file.filename or "")[1].lower()
    preview_args = {
        "file": file,
        "x_admin_token": auth.admin_token(),
        "authorization": None,
        "x_llm_key": x_llm_key,
        "x_llm_base": x_llm_base,
        "x_llm_model": x_llm_model,
    }
    if suffix == ".pdf":
        report = routes_admin.admin_import_pdf_preview(**preview_args)
    elif suffix in IMAGE_SUFFIXES:
        # 拍照/截图走扫描件转录：OCR 出文字，再用模型理成题目
        report = routes_admin.admin_import_scan_preview(**preview_args)
    else:
        report = routes_admin.admin_import_preview(**preview_args)

    for index, item in enumerate(report.get("items") or [], start=1):
        missing = []
        if not _text(item.get("stem")):
            missing.append("stem")
        # 证明题没有单独答案文本，不能因此判成待补充/警告
        item["preview_id"] = "preview-%04d" % index
        item["missing"] = missing
        item["needs_completion"] = bool(missing)
        item["qid"] = ""
    return report


@router.get("/api/mybank/import/preview/{token}")
def mybank_get_import_preview(
    token: str,
    authorization: Optional[str] = Header(None),
):
    _login_user(authorization)
    auth_token = authorization[7:].strip()
    user = auth.user_by_token(auth_token)
    if not user or user.get("role") != "student":
        raise HTTPException(403, "只有学生可以读取自己的导入预览")
    value = routes_admin._load_preview(token)
    if value is None:
        routes_admin._raise_preview_unavailable(token)
    return routes_admin._preview_response(value)


@router.post("/api/mybank/import/preview/{token}/reload")
def mybank_reload_import_preview(
    token: str,
    authorization: Optional[str] = Header(None),
):
    _login_user(authorization)
    auth_token = authorization[7:].strip()
    user = auth.user_by_token(auth_token)
    if not user or user.get("role") != "student":
        raise HTTPException(403, "只有学生可以读取自己的导入预览")
    return routes_admin._preview_response(routes_admin._reload_preview(token))


@router.put("/api/mybank/import/preview/{token}")
def mybank_update_import_preview(
    token: str,
    body: routes_admin.ImportPreviewSnapshotIn,
    authorization: Optional[str] = Header(None),
):
    _login_user(authorization)
    auth_token = authorization[7:].strip()
    user = auth.user_by_token(auth_token)
    if not user or user.get("role") != "student":
        raise HTTPException(403, "只有学生可以保存自己的导入预览")
    if routes_admin._load_preview(token) is None:
        routes_admin._raise_preview_unavailable(token)
    changed = db.update_import_preview_items(
        token,
        body.items,
        need_new_count=body.need_new_count,
    )
    value = routes_admin._load_preview(token) if changed else None
    if value is None:
        routes_admin._raise_preview_unavailable(token)
    return routes_admin._preview_response(value)


@router.post("/api/mybank/solution/gen")
def mybank_solution_gen(
    body: routes_admin.SolutionGenIn,
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    """学生给自己导的题补解析，和老师导入题库时用的是同一套生成。"""
    _login_user(authorization)
    return routes_admin.admin_solution_gen(
        body=body,
        x_admin_token=_admin_stub(),
        authorization=None,
        x_llm_key=x_llm_key,
        x_llm_base=x_llm_base,
        x_llm_model=x_llm_model,
    )


@router.post("/api/mybank/answer/fill")
def mybank_answer_fill(
    body: routes_admin.AnswerFillIn,
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    """学生给自己导入的题补答案，与教师导入共用批量求解能力。"""
    _login_user(authorization)
    return routes_admin.admin_answer_fill(
        body=body,
        x_admin_token=_admin_stub(),
        authorization=None,
        x_llm_key=x_llm_key,
        x_llm_base=x_llm_base,
        x_llm_model=x_llm_model,
    )


@router.post("/api/mybank/import/commit")
def mybank_import_commit(
    body: ImportCommitIn,
    authorization: Optional[str] = Header(None),
):
    uid = _login_user(authorization)
    source_items = body.questions if body.questions else body.items
    batch_id = uuid.uuid4().hex
    short_id = batch_id[-8:]
    imported = []
    skipped = []
    failed = []
    rejects = []
    warnings = []
    qids = []
    remaining_token = ""
    remaining_items = []
    preview_state = (
        routes_admin._load_preview(body.token) if body.token else None
    )
    if body.token and preview_state is None:
        routes_admin._raise_preview_unavailable(body.token)

    with db.conn() as connection:
        allowed_kps = set(db.load_kps())
        for index, raw_item in enumerate(source_items, start=1):
            if not isinstance(raw_item, dict):
                reason = "这一项不是题目对象"
                _log.warning("学生导入第 %d 条跳过：%s", index, reason)
                rejects.append({
                    "index": index,
                    "line": index,
                    "reason": routes_admin._row_reason(index, reason),
                })
                continue
            raw_line = raw_item.get("line", index)
            line = routes_admin._line_value(raw_line)
            raw_level = (
                raw_item.get("level")
                if "level" in raw_item
                else raw_item.get("difficulty", raw_item.get("难度"))
            )
            if raw_level not in (None, ""):
                try:
                    level_number = float(raw_level)
                except (TypeError, ValueError):
                    level_number = None
                if (
                    level_number is None
                    or not level_number.is_integer()
                    or not 0 <= level_number <= 5
                ):
                    rejects.append({
                        "index": index,
                        "line": line,
                        "reason": routes_admin._row_reason(
                            line, "难度必须是 0–5 整数"
                        ),
                    })
                    continue
            item, missing = _normalize_question(raw_item, body.file)
            if missing:
                reason = "题干为空" if "stem" in missing else "题目缺少必填字段"
                _log.warning("学生导入第 %d 条跳过：%s", index, reason)
                rejects.append({
                    "index": index,
                    "line": line,
                    "missing": missing,
                    "reason": routes_admin._row_reason(line, reason),
                })
                continue
            try:
                item, math_report = mathnorm.normalize_question(
                    item,
                    validate=True,
                )
            except Exception as exc:
                reason = "%s: %s" % (type(exc).__name__, exc)
                _log.warning("学生导入第 %d 条规范化失败：%s", index, reason)
                failed.append({
                    "index": index,
                    "line": line,
                    "reason": routes_admin._row_reason(
                        line, "规范化失败：%s" % reason,
                    ),
                })
                continue
            problem = routes_admin._question_commit_error(
                item,
                allowed_kps,
                math_report=math_report,
            )
            if problem:
                _log.warning("学生导入第 %d 条被拦：%s", index, problem)
                rejects.append({
                    "index": index,
                    "line": line,
                    "reason": routes_admin._row_reason(line, problem),
                })
                continue
            original = math_report.get("original") or {}
            solution_formula_reason = import_csv.solution_formula_pending_note(
                original.get("solution", item.get("solution")),
                math_report,
            )
            if solution_formula_reason:
                warnings.append({
                    "index": index,
                    "line": line,
                    "reason": routes_admin._row_reason(
                        line, solution_formula_reason,
                    ),
                })
            qid = "STU-%s-%02d" % (short_id, len(qids) + 1)
            try:
                _insert_student_question(connection, qid, item, uid)
            except Exception as exc:
                reason = "%s: %s" % (type(exc).__name__, exc)
                _log.warning("学生导入第 %d 条写库失败：%s", index, reason)
                failed.append({
                    "index": index,
                    "line": line,
                    "reason": routes_admin._row_reason(
                        line, "写库失败：%s" % reason
                    ),
                })
                continue
            qids.append(qid)
            imported.append(
                {
                    "qid": qid,
                    "origin": "student",
                    "origin_user": uid,
                }
            )

        if qids:
            connection.execute(
                "INSERT INTO import_batches(id,actor,file,qids,created_at) "
                "VALUES(?,?,?,?,?)",
                (
                    batch_id,
                    "student:%s" % uid,
                    body.file,
                    json.dumps(qids, ensure_ascii=False),
                    db.now_str(),
                ),
            )
        if qids and preview_state is not None:
            handled_lines = [
                item.get("line", index)
                for index, item in enumerate(source_items, start=1)
                if isinstance(item, dict)
            ]
            remaining_token, remaining_items = (
                routes_admin._rotate_preview_after_commit(
                    preview_state,
                    handled_lines,
                    connection=connection,
                )
            )

    failed_count = len(rejects) + len(skipped) + len(failed)
    return {
        "ok": len(imported),
        "queued": len(imported),
        "batch_id": batch_id,
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "warnings": warnings,
        "rejects": rejects,
        "reason": (
            ""
            if imported
            else "没有入库任何题目，逐行原因见 rejects / skipped / failed"
        ),
        "failed_count": failed_count,
        "rejected": len(rejects),
        "remaining_token": remaining_token,
        "remaining_items": remaining_items,
    }


@router.post("/api/mybank/delete")
def mybank_delete(
    body: DeleteIn,
    authorization: Optional[str] = Header(None),
):
    uid = _login_user(authorization)
    removed = 0
    forbidden = []
    failed = []
    for qid in body.qids:
        try:
            result = db.delete_my_question(qid, uid)
        except Exception:
            failed.append(qid)
            continue
        if result["ok"]:
            removed += 1
        elif result["reason"] == "forbidden":
            forbidden.append(qid)
        else:
            failed.append(qid)
    return {"ok": removed, "forbidden": forbidden, "failed": failed}


@router.post("/api/mybank/undo_batch")
def mybank_undo_batch(
    body: UndoBatchIn,
    authorization: Optional[str] = Header(None),
):
    uid = _login_user(authorization)
    batch_id = body.batch_id.strip()
    with db.conn() as connection:
        row = connection.execute(
            "SELECT actor,qids FROM import_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "导入批次不存在")
    if row["actor"] != "student:%s" % uid:
        raise HTTPException(403, "只能撤销自己的导入批次")
    try:
        qids = json.loads(row["qids"] or "[]")
    except (TypeError, ValueError):
        qids = []
    if not isinstance(qids, list):
        qids = []

    removed = 0
    forbidden = []
    failed = []
    for qid in qids:
        try:
            result = db.delete_my_question(str(qid), uid)
        except Exception:
            failed.append(qid)
            continue
        if result["ok"]:
            removed += 1
        elif result["reason"] == "forbidden":
            forbidden.append(qid)
        else:
            failed.append(qid)

    if not failed:
        with db.conn() as connection:
            connection.execute(
                "DELETE FROM import_batches WHERE id=? AND actor=?",
                (batch_id, "student:%s" % uid),
            )
    return {
        "ok": removed,
        "forbidden": forbidden,
        "failed": failed,
    }


# ===== 学生导入与老师导入共用同一套界面 =====
# 下面这些是把老师端已有的实现按「已登录的学生」开放出来：界面完全一样，
# 区别只在学生入库的题写成本机 origin=student，不上云、不进班级。

def _admin_stub() -> Optional[str]:
    """内部调用老师端实现时用的本机管理员口令，只在服务端传递。"""
    return auth.admin_token()


@router.post("/api/mybank/import/pdf/preview")
def mybank_import_pdf_preview(
    file: UploadFile = File(...),
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    return routes_admin.admin_import_pdf_preview(
        file=file, x_admin_token=_admin_stub(), authorization=None,
        x_llm_key=x_llm_key, x_llm_base=x_llm_base, x_llm_model=x_llm_model,
    )


@router.post("/api/mybank/import/scan/preview")
def mybank_import_scan_preview(
    file: UploadFile = File(...),
    pages: Optional[str] = Form(None),
    limit: int = Form(0),
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    kwargs = dict(
        file=file, x_admin_token=_admin_stub(), authorization=None,
        x_llm_key=x_llm_key, x_llm_base=x_llm_base, x_llm_model=x_llm_model,
    )
    if pages is not None:
        kwargs["pages"] = pages
    if limit:
        kwargs["limit"] = limit
    return routes_admin.admin_import_scan_preview(**kwargs)


@router.get("/api/mybank/import/scan/status")
def mybank_import_scan_status(
    job: str = Query(...),
    authorization: str = Header(None),
):
    _login_user(authorization)
    return routes_admin.admin_import_scan_status(
        job=job, x_admin_token=_admin_stub(), authorization=None,
    )


@router.post("/api/mybank/latex/fix")
def mybank_latex_fix(
    body: routes_admin.LatexFixIn,
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    return routes_admin.admin_latex_fix(
        body=body, x_admin_token=_admin_stub(), authorization=None,
        x_llm_key=x_llm_key, x_llm_base=x_llm_base, x_llm_model=x_llm_model,
    )


@router.post("/api/mybank/autolevel")
def mybank_autolevel(
    body: routes_admin.AutolevelIn,
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    return routes_admin.admin_autolevel(
        body=body, x_admin_token=_admin_stub(), authorization=None,
        x_llm_key=x_llm_key, x_llm_base=x_llm_base, x_llm_model=x_llm_model,
    )


@router.post("/api/mybank/autokp")
def mybank_autokp(
    body: routes_admin.AutokpIn,
    authorization: str = Header(None),
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
):
    _login_user(authorization)
    return routes_admin.admin_autokp(
        body=body, x_admin_token=_admin_stub(), authorization=None,
        x_llm_key=x_llm_key, x_llm_base=x_llm_base, x_llm_model=x_llm_model,
    )
