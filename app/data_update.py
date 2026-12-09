# -*- coding: utf-8 -*-
"""Idempotent OTA data migrations bundled with application updates."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime

from app.paths import DATA_DIR, RES_DIR


UPDATE_FILENAME = "update_20261209.json"
UPDATE_SETTING_KEY = "data_update_20261209_applied"
QUESTION_FIELDS = (
    "id",
    "stem",
    "options",
    "answer",
    "solution",
    "kp_main",
    "level",
    "type",
    "source",
    "exam_year",
    "exam_type",
    "exam_org",
    "images",
)


def _dedupe(paths):
    seen = set()
    for path in paths:
        absolute = os.path.abspath(path)
        key = os.path.normcase(absolute)
        if key in seen:
            continue
        seen.add(key)
        yield absolute


def update_file_candidates():
    """Return install-local and bundled locations for the data payload."""
    app_dir = os.path.dirname(os.path.abspath(__file__))
    runtime_root = os.path.dirname(app_dir)
    install_root = os.path.dirname(runtime_root)
    return tuple(
        _dedupe(
            (
                os.path.join(app_dir, "_data_updates", UPDATE_FILENAME),
                os.path.join(runtime_root, "data", UPDATE_FILENAME),
                os.path.join(install_root, "data", UPDATE_FILENAME),
                os.path.join(RES_DIR, "data", UPDATE_FILENAME),
                os.path.join(DATA_DIR, UPDATE_FILENAME),
            )
        )
    )


def resolve_update_file(json_path=None):
    if json_path:
        path = os.path.abspath(json_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        return path
    for path in update_file_candidates():
        if os.path.isfile(path):
            return path
    return None


def _json_column(value, field):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValueError("%s 不是有效 JSON 数组" % field) from exc
        if not isinstance(parsed, list):
            raise ValueError("%s 必须是 JSON 数组" % field)
        value = parsed
    if value is None:
        value = []
    if not isinstance(value, (list, tuple)):
        raise ValueError("%s 必须是数组" % field)
    return json.dumps(value, ensure_ascii=False)


def _images_column(value, qid):
    """Normalize payload images to the database's legacy comma-separated form."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        items = value
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
        except ValueError:
            items = raw.split(",")
        else:
            if not isinstance(parsed, list):
                raise ValueError("%s.images 必须使用文件名数组" % qid)
            items = parsed
    return ",".join(
        str(item).strip()
        for item in items
        if str(item).strip()
    )


def _validate_questions(questions):
    if not isinstance(questions, list):
        raise ValueError("questions 必须是数组")
    seen = set()
    normalized = []
    for index, source in enumerate(questions):
        if not isinstance(source, dict):
            raise ValueError("questions[%d] 不是对象" % index)
        missing = [
            field for field in QUESTION_FIELDS
            if field not in source
        ]
        if missing:
            raise ValueError(
                "questions[%d] 缺少字段：%s" % (index, ", ".join(missing))
            )
        item = dict(source)
        qid = str(item.get("id") or "").strip()
        if not qid:
            raise ValueError("questions[%d].id 为空" % index)
        if qid in seen:
            raise ValueError("questions 包含重复 id：%s" % qid)
        seen.add(qid)
        item["id"] = qid
        if not str(item.get("stem") or "").strip():
            raise ValueError("%s.stem 为空" % qid)
        try:
            item["level"] = int(item["level"])
        except (TypeError, ValueError) as exc:
            raise ValueError("%s.level 不是整数" % qid) from exc
        item["options"] = _json_column(item["options"], qid + ".options")
        item["solution"] = _json_column(item["solution"], qid + ".solution")
        item["images"] = _images_column(item["images"], qid)
        normalized.append(item)
    return normalized


def _validate_exam_meta(exam_meta):
    if not isinstance(exam_meta, dict):
        raise ValueError("exam_meta 必须是对象")
    normalized = {}
    for raw_qid, source in exam_meta.items():
        qid = str(raw_qid or "").strip()
        if not qid or not isinstance(source, dict):
            raise ValueError("exam_meta 条目格式错误：%r" % raw_qid)
        year = source.get("exam_year")
        if year is None or str(year).strip() == "":
            continue
        try:
            year = int(year)
        except (TypeError, ValueError) as exc:
            raise ValueError("exam_meta[%s].exam_year 不是整数" % qid) from exc
        normalized[qid] = {
            "exam_year": year,
            "exam_type": source.get("exam_type"),
            "exam_org": source.get("exam_org"),
        }
    return normalized


def _load_payload(path):
    with open(path, "rb") as handle:
        raw = handle.read()
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError("数据迁移文件不是有效 UTF-8 JSON：%s" % exc) from exc
    if not isinstance(payload, dict):
        raise ValueError("数据迁移文件根节点必须是对象")
    questions = _validate_questions(payload.get("questions"))
    exam_meta = _validate_exam_meta(payload.get("exam_meta"))
    return questions, exam_meta, hashlib.sha256(raw).hexdigest()


def apply_data_update(db_path, json_path=None, force=False):
    """Merge one OTA payload without overwriting any existing question data.

    Questions are inserted by id with ``INSERT OR IGNORE``. Exam metadata is
    written only while the row's ``exam_year`` is empty. The settings marker
    is the payload SHA-256, so a normal repeat launch only reads one key.
    """
    path = resolve_update_file(json_path)
    if path is None:
        return {
            "ok": True,
            "present": False,
            "skipped": True,
            "path": "",
        }

    questions, exam_meta, payload_sha256 = _load_payload(path)
    connection = sqlite3.connect(
        os.fspath(db_path),
        timeout=15,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=15000")
        row = connection.execute(
            "SELECT v FROM settings WHERE k=?",
            (UPDATE_SETTING_KEY,),
        ).fetchone()
        if row is not None and str(row["v"]) == payload_sha256 and not force:
            return {
                "ok": True,
                "present": True,
                "skipped": True,
                "reason": "marker",
                "path": path,
                "payload_sha256": payload_sha256,
                "inserted_questions": 0,
                "skipped_questions": len(questions),
                "updated_exam_meta": 0,
            }

        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                "k TEXT PRIMARY KEY, v TEXT)"
            )
            marker = connection.execute(
                "SELECT v FROM settings WHERE k=?",
                (UPDATE_SETTING_KEY,),
            ).fetchone()
            if marker is not None and str(marker["v"]) == payload_sha256 and not force:
                connection.execute("ROLLBACK")
                return {
                    "ok": True,
                    "present": True,
                    "skipped": True,
                    "reason": "marker",
                    "path": path,
                    "payload_sha256": payload_sha256,
                    "inserted_questions": 0,
                    "skipped_questions": len(questions),
                    "updated_exam_meta": 0,
                }

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
            inserted = 0
            for item in questions:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO questions("
                    "id,stem,options,answer,solution,kp_main,kp_rel,level,"
                    "type,source,exam_year,exam_type,exam_org,images,"
                    "proof_state,created_at,updated_at"
                    ") VALUES(?,?,?,?,?,?,'[]',?,?,?,?,?,?,?,'rendered',?,?)",
                    (
                        item["id"],
                        item["stem"],
                        item["options"],
                        item["answer"],
                        item["solution"],
                        item["kp_main"],
                        item["level"],
                        item["type"],
                        item["source"],
                        item["exam_year"],
                        item["exam_type"],
                        item["exam_org"],
                        item["images"],
                        now,
                        now,
                    ),
                )
                inserted += max(cursor.rowcount, 0)

            updated_exam_meta = 0
            for qid, meta in exam_meta.items():
                cursor = connection.execute(
                    "UPDATE questions SET exam_year=?,exam_type=?,exam_org=? "
                    "WHERE id=? AND (exam_year IS NULL "
                    "OR TRIM(CAST(exam_year AS TEXT))='')",
                    (
                        meta["exam_year"],
                        meta["exam_type"],
                        meta["exam_org"],
                        qid,
                    ),
                )
                updated_exam_meta += max(cursor.rowcount, 0)

            connection.execute(
                "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                (UPDATE_SETTING_KEY, payload_sha256),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()

    return {
        "ok": True,
        "present": True,
        "skipped": False,
        "path": path,
        "payload_sha256": payload_sha256,
        "inserted_questions": inserted,
        "skipped_questions": len(questions) - inserted,
        "updated_exam_meta": updated_exam_meta,
        "exam_meta_total": len(exam_meta),
    }
