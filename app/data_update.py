# -*- coding: utf-8 -*-
"""Idempotent OTA data migrations bundled with application updates."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime

from app.paths import DATA_DIR, RES_DIR


UPDATE_FILENAME_PATTERN = re.compile(r"^update_(\d{8})\.json$")
UPDATE_SETTING_PREFIX = "data_update_"
UPDATE_SETTING_SUFFIX = "_applied"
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


def update_setting_key(update_date):
    return "%s%s%s" % (
        UPDATE_SETTING_PREFIX,
        str(update_date),
        UPDATE_SETTING_SUFFIX,
    )


def _update_roots():
    app_dir = os.path.dirname(os.path.abspath(__file__))
    runtime_root = os.path.dirname(app_dir)
    install_root = os.path.dirname(runtime_root)
    return tuple(
        _dedupe(
            (
                os.path.join(app_dir, "_data_updates"),
                os.path.join(runtime_root, "data"),
                os.path.join(install_root, "data"),
                os.path.join(RES_DIR, "data"),
                DATA_DIR,
            )
        )
    )


def update_file_candidates():
    """Return every OTA payload, ordered by filename date ascending."""
    by_date = {}
    for root in _update_roots():
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            match = UPDATE_FILENAME_PATTERN.match(name)
            if match is None:
                continue
            update_date = match.group(1)
            path = os.path.join(root, name)
            if os.path.isfile(path) and update_date not in by_date:
                by_date[update_date] = os.path.abspath(path)
    return tuple(by_date[update_date] for update_date in sorted(by_date))


def resolve_update_files(json_path=None):
    """Resolve an explicit payload, or all discovered payloads in date order."""
    if json_path:
        path = os.path.abspath(json_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        return (path,)
    return update_file_candidates()


def resolve_update_file(json_path=None):
    """Return the first payload for compatibility with older callers."""
    paths = resolve_update_files(json_path)
    return paths[0] if paths else None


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
        source_keys = set(source)
        compact_keys = {"id", "answer", "solution"}
        is_compact = source_keys <= compact_keys
        if is_compact:
            missing = sorted(compact_keys - source_keys)
            if missing:
                raise ValueError(
                    "questions[%d] 缺少字段：%s"
                    % (index, ", ".join(missing))
                )
            qid = str(source.get("id") or "").strip()
            if not qid:
                raise ValueError("questions[%d].id 为空" % index)
            if qid in seen:
                raise ValueError("questions 包含重复 id：%s" % qid)
            seen.add(qid)
            answer = source.get("answer")
            if answer is None:
                answer = ""
            if not isinstance(answer, str):
                raise ValueError("%s.answer 必须是字符串" % qid)
            normalized.append(
                {
                    "id": qid,
                    "answer": answer,
                    "solution": _json_column(
                        source.get("solution"),
                        qid + ".solution",
                    ),
                    "_compact_patch": True,
                }
            )
            continue
        partial_known = source_keys & set(QUESTION_FIELDS)
        if partial_known and not set(QUESTION_FIELDS).issubset(source_keys):
            excess = sorted(source_keys - set(QUESTION_FIELDS))
            detail = (
                "；额外字段：%s" % ", ".join(excess)
                if excess
                else ""
            )
            raise ValueError(
                "questions[%d] 是半完整对象，只允许完整 question 或仅含 "
                "id/answer/solution 的紧凑更新%s" % (index, detail)
            )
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


def _validate_ext_kp_map(ext_kp_map):
    if ext_kp_map is None:
        return {}
    if not isinstance(ext_kp_map, dict):
        raise ValueError("ext_kp_map 必须是对象")
    normalized = {}
    for raw_old, raw_new in ext_kp_map.items():
        old = str(raw_old or "").strip()
        new = str(raw_new or "").strip()
        if not old or not new:
            raise ValueError("ext_kp_map 的原名和目标名都不能为空")
        normalized[old] = new
    return normalized


def _validate_knowledge_points(knowledge_points):
    if knowledge_points is None:
        return {}
    if not isinstance(knowledge_points, dict):
        raise ValueError("knowledge_points 必须是对象")
    normalized = {}
    for raw_name, raw_meta in knowledge_points.items():
        name = str(raw_name or "").strip()
        if not name or not isinstance(raw_meta, dict):
            raise ValueError("knowledge_points 条目格式错误")
        chapter = str(raw_meta.get("chapter") or "").strip()
        section = str(raw_meta.get("section") or "").strip()
        if not chapter:
            raise ValueError("%s 缺少 chapter" % name)
        try:
            grade = int(raw_meta.get("grade") or 1)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s.grade 不是整数" % name) from exc
        normalized[name] = {
            "chapter": chapter,
            "section": section,
            "grade": grade,
        }
    return normalized


def _knowledge_points_path(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "knowledge_points.json")


def _read_knowledge_points(db_path):
    path = _knowledge_points_path(db_path)
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _knowledge_points_satisfied(db_path, additions):
    if not additions:
        return True
    current = _read_knowledge_points(db_path)
    for name, meta in additions.items():
        if current.get(name) != meta:
            return False
    return True


def _merge_knowledge_points(db_path, additions):
    if not additions:
        return 0
    current = _read_knowledge_points(db_path)
    changed = 0
    for name, meta in additions.items():
        if current.get(name) != meta:
            current[name] = meta
            changed += 1
    if not changed:
        return 0
    path = _knowledge_points_path(db_path)
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(current, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass
    return changed


def _database_updates_pending(connection, ext_kp_map, exam_meta):
    old_names = [old for old, new in ext_kp_map.items() if old != new]
    for start in range(0, len(old_names), 500):
        chunk = old_names[start:start + 500]
        if not chunk:
            continue
        row = connection.execute(
            "SELECT 1 FROM questions WHERE id LIKE 'EXT-%%' AND kp_main IN (%s) "
            "LIMIT 1" % ",".join("?" * len(chunk)),
            chunk,
        ).fetchone()
        if row is not None:
            return True
    qids = list(exam_meta)
    for start in range(0, len(qids), 500):
        chunk = qids[start:start + 500]
        if not chunk:
            continue
        row = connection.execute(
            "SELECT 1 FROM questions WHERE id IN (%s) AND "
            "(exam_year IS NULL OR TRIM(CAST(exam_year AS TEXT))='') LIMIT 1"
            % ",".join("?" * len(chunk)),
            chunk,
        ).fetchone()
        if row is not None:
            return True
    return False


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
    raw_exam_meta = payload.get("exam_meta")
    exam_meta = _validate_exam_meta(
        {} if raw_exam_meta is None else raw_exam_meta
    )
    ext_kp_map = _validate_ext_kp_map(payload.get("ext_kp_map"))
    knowledge_points = _validate_knowledge_points(payload.get("knowledge_points"))
    return (
        questions,
        exam_meta,
        ext_kp_map,
        knowledge_points,
        hashlib.sha256(raw).hexdigest(),
    )


def _apply_one_data_update(db_path, path, force=False):
    """Apply one dated OTA payload and record its own idempotency marker."""
    filename_match = UPDATE_FILENAME_PATTERN.match(os.path.basename(path))
    if filename_match is None:
        raise ValueError(
            "data update filename must match update_YYYYMMDD.json: %s" % path
        )
    update_date = filename_match.group(1)
    setting_key = update_setting_key(update_date)
    questions, exam_meta, ext_kp_map, knowledge_points, payload_sha256 = (
        _load_payload(path)
    )
    connection = sqlite3.connect(
        os.fspath(db_path),
        timeout=15,
        isolation_level=None,
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS settings ("
            "k TEXT PRIMARY KEY, v TEXT)"
        )
        row = connection.execute(
            "SELECT v FROM settings WHERE k=?",
            (setting_key,),
        ).fetchone()
        if row is not None and not force:
            return {
                "ok": True,
                "failed": False,
                "present": True,
                "skipped": True,
                "reason": "marker",
                "date": update_date,
                "setting_key": setting_key,
                "path": path,
                "payload_sha256": payload_sha256,
                "inserted_questions": 0,
                "updated_questions": 0,
                "skipped_questions": len(questions),
                "updated_exam_meta": 0,
                "updated_ext_kp": 0,
                "updated_knowledge_points": 0,
            }

        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                "k TEXT PRIMARY KEY, v TEXT)"
            )
            marker = connection.execute(
                "SELECT v FROM settings WHERE k=?",
                (setting_key,),
            ).fetchone()
            if marker is not None and not force:
                connection.execute("ROLLBACK")
                return {
                    "ok": True,
                    "failed": False,
                    "present": True,
                    "skipped": True,
                    "reason": "marker",
                    "date": update_date,
                    "setting_key": setting_key,
                    "path": path,
                    "payload_sha256": payload_sha256,
                    "inserted_questions": 0,
                    "updated_questions": 0,
                    "skipped_questions": len(questions),
                    "updated_exam_meta": 0,
                    "updated_ext_kp": 0,
                    "updated_knowledge_points": 0,
                }

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
            inserted = 0
            upserted = 0
            for item in questions:
                if item.get("_compact_patch"):
                    cursor = connection.execute(
                        "UPDATE questions SET answer=?, solution=? WHERE id=?",
                        (
                            item["answer"],
                            item["solution"],
                            item["id"],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ValueError(
                            "紧凑更新目标题不存在：%s" % item["id"]
                        )
                    upserted += 1
                    continue
                exists = connection.execute(
                    "SELECT 1 FROM questions WHERE id=? LIMIT 1",
                    (item["id"],),
                ).fetchone()
                cursor = connection.execute(
                    "INSERT INTO questions("
                    "id,stem,options,answer,solution,kp_main,kp_rel,level,"
                    "type,source,exam_year,exam_type,exam_org,images,"
                    "proof_state,created_at,updated_at"
                    ") VALUES(?,?,?,?,?,?,'[]',?,?,?,?,?,?,?,'rendered',?,?) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "updated_at=excluded.updated_at",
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
                if exists is None:
                    inserted += max(cursor.rowcount, 0)
                else:
                    upserted += max(cursor.rowcount, 0)

            updated_exam_meta = 0
            for qid, meta in exam_meta.items():
                cursor = connection.execute(
                    "UPDATE questions SET exam_year=?,exam_type=?,exam_org=? "
                    "WHERE id=?",
                    (
                        meta["exam_year"],
                        meta["exam_type"],
                        meta["exam_org"],
                        qid,
                    ),
                )
                updated_exam_meta += max(cursor.rowcount, 0)

            updated_ext_kp = 0
            for old_name, new_name in ext_kp_map.items():
                if old_name == new_name:
                    continue
                cursor = connection.execute(
                    "UPDATE questions SET kp_main=? "
                    "WHERE id LIKE 'EXT-%' AND kp_main=?",
                    (new_name, old_name),
                )
                updated_ext_kp += max(cursor.rowcount, 0)
            updated_knowledge_points = _merge_knowledge_points(
                db_path,
                knowledge_points,
            )

            connection.execute(
                "INSERT INTO settings(k,v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (setting_key, payload_sha256),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()

    return {
        "ok": True,
        "failed": False,
        "present": True,
        "skipped": False,
        "date": update_date,
        "setting_key": setting_key,
        "path": path,
        "payload_sha256": payload_sha256,
        "inserted_questions": inserted,
        "updated_questions": upserted,
        "skipped_questions": len(questions) - inserted,
        "updated_exam_meta": updated_exam_meta,
        "exam_meta_total": len(exam_meta),
        "updated_ext_kp": updated_ext_kp,
        "ext_kp_total": len(ext_kp_map),
        "updated_knowledge_points": updated_knowledge_points,
        "knowledge_points_total": len(knowledge_points),
    }


def apply_data_update(db_path, json_path=None, force=False):
    """Apply every dated payload in order while isolating per-package failures."""
    paths = resolve_update_files(json_path)
    if not paths:
        return {
            "ok": True,
            "present": False,
            "skipped": True,
            "path": "",
            "paths": [],
            "packages": [],
            "applied_packages": [],
            "skipped_packages": [],
            "failed_packages": [],
        }

    packages = []
    for path in paths:
        filename_match = UPDATE_FILENAME_PATTERN.match(os.path.basename(path))
        update_date = filename_match.group(1)
        print(
            "[data-update] 开始处理 %s" % os.path.basename(path),
            flush=True,
        )
        try:
            result = _apply_one_data_update(db_path, path, force=force)
        except Exception as exc:
            result = {
                "ok": False,
                "failed": True,
                "present": True,
                "skipped": False,
                "reason": "error",
                "date": update_date,
                "setting_key": update_setting_key(update_date),
                "path": path,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "inserted_questions": 0,
                "updated_questions": 0,
                "updated_exam_meta": 0,
                "updated_ext_kp": 0,
                "updated_knowledge_points": 0,
            }
            print(
                "[data-update][ERROR] %s 应用失败，继续处理后续包：%s"
                % (os.path.basename(path), result["error"]),
                flush=True,
            )
        else:
            if result["skipped"]:
                print(
                    "[data-update] %s 已应用，跳过重复合并" % update_date,
                    flush=True,
                )
            else:
                print(
                    "[data-update] %s 应用完成：新增 %d 题，UPSERT %d 题，"
                    "补齐年级 %d 条，映射知识点 %d 条"
                    % (
                        update_date,
                        result["inserted_questions"],
                        result["updated_questions"],
                        result["updated_exam_meta"],
                        result["updated_ext_kp"],
                    ),
                    flush=True,
                )
        packages.append(result)

    failed_packages = [
        item["date"] for item in packages if item.get("failed")
    ]
    applied_packages = [
        item["date"]
        for item in packages
        if not item.get("failed") and not item.get("skipped")
    ]
    skipped_packages = [
        item["date"]
        for item in packages
        if not item.get("failed") and item.get("skipped")
    ]
    return {
        "ok": not failed_packages,
        "present": True,
        "skipped": not applied_packages and not failed_packages,
        "path": packages[-1]["path"],
        "paths": [item["path"] for item in packages],
        "packages": packages,
        "applied_packages": applied_packages,
        "skipped_packages": skipped_packages,
        "failed_packages": failed_packages,
        "inserted_questions": sum(
            item.get("inserted_questions", 0) for item in packages
        ),
        "updated_questions": sum(
            item.get("updated_questions", 0) for item in packages
        ),
        "updated_exam_meta": sum(
            item.get("updated_exam_meta", 0) for item in packages
        ),
        "updated_ext_kp": sum(
            item.get("updated_ext_kp", 0) for item in packages
        ),
        "updated_knowledge_points": sum(
            item.get("updated_knowledge_points", 0) for item in packages
        ),
    }
