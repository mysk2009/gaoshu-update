# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta
from typing import Any, Optional

import requests
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from app import auth, auto_upload, db, paths, qbank_images


router = APIRouter()
QBANK_FIELDS = db.QBANK_PAYLOAD_FIELDS
# 云端数据库位于境外（Neon 新加坡），单请求实测 20–30 秒。
REQUEST_TIMEOUT = 120


def _level_of(question_id):
    """取题目的难度档（0～5）；查不到就返回 None，云端会按 0 算。"""
    try:
        row = db.get_question(str(question_id))
    except Exception:  # noqa: BLE001 - 难度缺失不能影响上传
        return None
    if not row:
        return None
    try:
        level = int(row.get("level"))
    except (TypeError, ValueError):
        return None
    return level if 0 <= level <= 5 else None


def qbank_upload_attempts(user_id, after_attempt_id=0):
    """Prepare local attempts for qbank upload, leaving student questions local."""
    items = []
    level_cache = {}
    try:
        after_attempt_id = max(0, int(after_attempt_id or 0))
    except (TypeError, ValueError):
        after_attempt_id = 0
    with db.conn() as connection:
        rows = connection.execute(
            "SELECT * FROM attempts WHERE user_id=? AND id>? ORDER BY id DESC",
            (user_id, after_attempt_id),
        ).fetchall()
    for raw_row in rows:
        row = dict(raw_row)
        if str(row.get("question_id") or "").startswith("STU-"):
            continue
        qid = row["question_id"]
        if qid not in level_cache:
            level_cache[qid] = _level_of(qid)
        items.append(
            {
                "attempt_id": str(row["id"]),
                "qid": qid,
                "correct": 1 if row["result"] == "right" else 0,
                "use_sec": row["seconds"],
                "error_type": row.get("error_type") or "",
                "ts": row["created_at"],
                "source": row["source"],
                "level": level_cache[qid],
            }
        )
    return items


@router.get("/api/qbank/upload_attempts")
def qbank_upload_attempts_view(authorization: str = Header(None)):
    """要交给老师的作答（不含学生自己导入的题）。

    学生自己导的题只存在本机，老师端没有这些题号，传上去会让讲评清单
    出现不认识的题。档案页仍走 /api/me/attempts 看全部记录。
    """
    user_id = auth.user_id_from(authorization)
    if user_id is None:
        raise HTTPException(401, "请先登录")
    return {"items": qbank_upload_attempts(user_id)}


@router.get("/api/qbank/auto_upload_status")
def qbank_auto_upload_status():
    return auto_upload.read_status()


class ManualAutoUploadIn(BaseModel):
    count: int = 0


@router.post("/api/qbank/auto_upload_manual")
def qbank_auto_upload_manual(
    body: ManualAutoUploadIn,
    authorization: str = Header(None),
):
    user_id = auth.user_id_from(authorization)
    if user_id is None:
        raise HTTPException(401, "请先登录")
    return auto_upload.mark_manual_success(user_id, body.count)


class PublishNowIn(BaseModel):
    cloud_base: str
    class_code: str
    secret: str
    limit: int = 500
    # 只发这几道（「发布到云端」页勾选后用）；不传就是照旧发全部待发布
    qids: Optional[list[str]] = None


class UnpublishIn(BaseModel):
    cloud_base: str
    class_code: str
    secret: str
    qids: list[str]


class ApplyIn(BaseModel):
    changes: list[Any]
    seq: int
    owner_user_id: int


class ApplyGlobalIn(BaseModel):
    changes: list[Any]
    seq: int


class SwitchClassIn(BaseModel):
    class_code: str = ""


class SyncImagesFromCloudIn(BaseModel):
    cloud_base: str
    class_code: str
    secret: str
    names: list[str]
    owner_user_id: int


def _question_hash(question):
    content = {field: question.get(field) for field in QBANK_FIELDS}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def _question_payload(question):
    return {field: question.get(field) for field in QBANK_FIELDS}


def _is_locally_visible(question):
    return not question.get("deleted_at") and question.get("proof_state") != "offline"


_OFFICIAL_CACHE = {"mtime": None, "data": None}


def _load_official():
    """读「官方基础题库指纹」。没有这个文件就返回 None，退回原来的全量判断。

    文件由 tools/make_official_hashes.py 在打包时生成。
    """
    # 跟题库文件放在一起：换了库目录（测试、便携模式）就自动找对应的指纹，
    # 不会错读成别处的题库基线。
    path = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "qbank_official.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _OFFICIAL_CACHE["mtime"] == mtime:
        return _OFFICIAL_CACHE["data"]
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    visible = payload.get("visible")
    if not isinstance(visible, dict):
        return None
    hidden = payload.get("hidden")
    data = {
        "visible": {str(key): str(value) for key, value in visible.items()},
        "hidden": set(hidden) if isinstance(hidden, list) else set(),
    }
    _OFFICIAL_CACHE["mtime"] = mtime
    _OFFICIAL_CACHE["data"] = data
    return data


def _pending_action(official, qid, current_hash, visible, previous):
    """这道题相对「官方基础库」有没有要发的改动，返回 add / update / remove / None。"""
    if official is None:
        # 没有指纹：退回原逻辑（没发布过就算新增）
        if not visible:
            if previous and previous["action"] != "remove":
                return "remove"
            return None
        if previous is None or previous["action"] == "remove":
            return "add"
        if current_hash != previous["content_hash"]:
            return "update"
        return None

    if qid in official["hidden"]:
        # 官方本来就隐藏：放出来算新增；收回去要把之前放出去的那版撤掉
        if visible:
            return "add"
        if previous and previous["action"] != "remove":
            return "remove"
        return None

    base = official["visible"].get(qid)
    if base is None:
        # 官方没有这道题 = 自己导入的
        if visible:
            return "add"
        # 以前推过 add/update，现在本地删了或下架了 → 要推 remove，否则别人的还在
        if previous and previous["action"] != "remove":
            return "remove"
        return None

    if not visible:
        if previous is None or previous["action"] != "remove":
            return "remove"
        return None

    if current_hash != base:
        # 和官方不一致 = 老师改过
        if previous is None or previous["content_hash"] != current_hash:
            return "update"
        return None

    # 和官方一致，但之前发过别的版本 → 要发一次，让学生退回官方版
    if previous and previous["content_hash"] != current_hash:
        return "update"
    return None


def _pending_snapshot(class_code):
    class_code = str(class_code or "").strip().upper()
    questions = db.qbank_question_snapshot()
    state = db.qbank_publish_state(class_code)
    official = _load_official()
    local = {str(question["id"]): question for question in questions}
    pending = []

    for qid in sorted(local):
        question = local[qid]
        previous = state.get(qid)
        current_hash = _question_hash(question)
        visible = _is_locally_visible(question)
        action = _pending_action(official, qid, current_hash, visible, previous)
        if action is None:
            continue
        # 这个班已经发布过完全一样的内容 → 不重复推
        if (
            previous
            and previous["action"] == action
            and previous["content_hash"] == current_hash
        ):
            continue
        pending.append({
            "qid": qid,
            "action": action,
            "content_hash": current_hash,
            "payload": None if action == "remove" else _question_payload(question),
        })

    for qid in sorted(set(state) - set(local)):
        previous = state[qid]
        if previous["action"] == "remove":
            continue
        pending.append({
            "qid": qid,
            "action": "remove",
            "content_hash": previous["content_hash"],
            "payload": None,
        })

    pending.sort(key=lambda item: item["qid"])
    counts = {
        "add": sum(item["action"] == "add" for item in pending),
        "update": sum(item["action"] == "update" for item in pending),
        "remove": sum(item["action"] == "remove" for item in pending),
    }
    counts["total"] = sum(counts.values())
    return pending, counts, questions


def _status_user(authorization, x_admin_token):
    if authorization:
        info = auth.user_by_token(authorization[7:].strip()) if (
            authorization.lower().startswith("bearer ")
        ) else None
        if info:
            return info
        raise HTTPException(401, "登录已失效，请重新登录")
    if auth.is_admin(x_admin_token):
        return {"role": "admin", "user_id": None}
    raise HTTPException(401, "请先登录")


def _remote_post(session, url, **kwargs):
    last_error = None
    for attempt in range(2):
        try:
            response = session.post(url, timeout=REQUEST_TIMEOUT, **kwargs)
            if response.status_code >= 500 and attempt == 0:
                continue
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt == 0:
                continue
    raise last_error


def _enter_cloud(session, cloud_base, class_code, secret):
    response = _remote_post(
        session,
        f"{cloud_base}/api/teacher/enter",
        json={"class_code": class_code, "secret": secret},
    )
    if response.status_code == 401:
        raise HTTPException(401, "班级口令不对，问一下管理员")
    if response.status_code != 200:
        raise HTTPException(502, "云端拒绝了这次发布")
    try:
        token = response.json().get("token")
    except Exception as exc:
        raise HTTPException(502, "云端拒绝了这次发布") from exc
    if not token:
        raise HTTPException(502, "云端拒绝了这次发布")
    return str(token)


def _publish_batch(session, cloud_base, class_code, token, changes):
    response = _remote_post(
        session,
        f"{cloud_base}/api/qbank/publish",
        headers={"Authorization": f"Bearer {token}"},
        json={"class_code": class_code, "changes": changes},
    )
    if response.status_code == 401:
        raise HTTPException(401, "班级口令不对，问一下管理员")
    if response.status_code != 200:
        raise HTTPException(502, "云端拒绝了这次发布")
    try:
        seq_max = int(response.json().get("seq_max") or 0)
    except Exception as exc:
        raise HTTPException(502, "云端拒绝了这次发布") from exc
    return seq_max


def _sorted_changes(changes):
    def seq_key(entry):
        index, change = entry
        value = change.get("seq") if isinstance(change, dict) else None
        if isinstance(value, bool):
            value = None
        try:
            return int(value), index
        except (TypeError, ValueError):
            return 0, index

    return [change for _index, change in sorted(enumerate(changes), key=seq_key)]


@router.get("/api/qbank/pending")
def qbank_pending(
    class_code: Optional[str] = Query(None),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    auth.require_editor(authorization, x_admin_token)
    class_code = str(class_code or "").strip().upper()
    if not class_code:
        raise HTTPException(400, "class_code is required")
    pending, counts, _questions = _pending_snapshot(class_code)
    return {
        "ok": True,
        "class_code": class_code,
        "count": counts["total"],
        "add": counts["add"],
        "update": counts["update"],
        "remove": counts["remove"],
        "counts": counts,
        "items": [
            {"qid": item["qid"], "action": item["action"]}
            for item in pending[:200]
        ],
        "published_total": db.qbank_published_total(class_code),
    }


@router.post("/api/qbank/publish_now")
def qbank_publish_now(
    body: PublishNowIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    auth.require_editor(authorization, x_admin_token)
    cloud_base = (body.cloud_base or "").strip().rstrip("/")
    class_code = (body.class_code or "").strip().upper()
    secret = (body.secret or "").strip()
    if not cloud_base.startswith(("http://", "https://")):
        raise HTTPException(400, "云端地址要以 http:// 或 https:// 开头")
    if not class_code:
        raise HTTPException(400, "先填班级码")
    if not secret:
        raise HTTPException(400, "先填班级口令")
    limit = max(1, min(int(body.limit or 500), 500))

    pending, counts, questions = _pending_snapshot(class_code)
    wanted = {str(q).strip() for q in (body.qids or []) if str(q).strip()}
    if wanted:
        pending = [item for item in pending if item["qid"] in wanted]
        counts = {
            "add": sum(item["action"] == "add" for item in pending),
            "update": sum(item["action"] == "update" for item in pending),
            "remove": sum(item["action"] == "remove" for item in pending),
        }
        counts["total"] = sum(counts.values())
    if not pending:
        return {"ok": True, "published": 0, "message": "没有需要发布的新改动"}

    session = requests.Session()
    session.trust_env = False
    image_result = {
        "available": True,
        "uploaded": 0,
        "failed": [],
        "local_missing": [],
        "message": "",
    }
    try:
        token = _enter_cloud(session, cloud_base, class_code, secret)
        seq_max = 0
        batches = 0
        for start in range(0, len(pending), limit):
            chunk = pending[start:start + limit]
            changes = [
                {
                    "qid": item["qid"],
                    "action": item["action"],
                    "payload": item["payload"],
                }
                for item in chunk
            ]
            seq_max = _publish_batch(
                session,
                cloud_base,
                class_code,
                token,
                changes,
            )
            batches += 1
        try:
            image_result = qbank_images.upload_missing_images(
                session,
                cloud_base,
                pending,
                params={"class_code": class_code},
                headers={"Authorization": f"Bearer {token}"},
            )
        except Exception:
            # 图片是题库记录的附加资产，上传失败不能回滚已经成功的发布。
            image_result["available"] = False
    except HTTPException:
        raise
    except requests.RequestException as exc:
        raise HTTPException(503, "云端暂时连不上，稍后再试") from exc
    except Exception as exc:
        raise HTTPException(502, "云端拒绝了这次发布") from exc
    finally:
        session.close()

    visible_total = sum(_is_locally_visible(question) for question in questions)
    db.qbank_save_publish_state(
        pending,
        visible_total=visible_total,
        class_code=class_code,
    )
    # 发布过就等于本机已经是这个版本：免得老师自己收到「题库有更新」
    db.qbank_mark_published_seq(seq_max)
    return {
        "ok": True,
        "published": len(pending),
        "counts": counts,
        "seq_max": seq_max,
        "batches": batches,
        "image_uploaded": image_result["uploaded"],
        "image_upload_failed": len(image_result["failed"]),
        "image_upload_failures": image_result["failed"],
        "image_local_missing": image_result["local_missing"],
        "image_message": image_result["message"],
    }


class PublishGlobalIn(BaseModel):
    cloud_base: str = ""
    # 云端管理员口令：只在这次请求里用，不写配置、不落盘、不打包
    cloud_admin_token: str = ""
    limit: int = 500


@router.post("/api/qbank/publish_global")
def qbank_publish_global(
    body: PublishGlobalIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: str = Header(None),
):
    """把本机相对官方基础库的全部改动一次推到云端，覆盖所有班级的所有人。

    和按班级发布的区别：不要班级码，走云端的管理员通道（X-Admin-Token），
    写进 global_qbank_change，学生下次同步时按全局改动应用（优先级高于班级改动）。
    权限也只认管理员：老师只能发自己的班，没有全局发布资格。
    """
    auth.require_admin(x_admin_token, authorization)
    cloud_base = (body.cloud_base or "").strip().rstrip("/")
    cloud_admin_token = (body.cloud_admin_token or "").strip()
    if not cloud_base.startswith(("http://", "https://")):
        raise HTTPException(400, "云端地址要以 http:// 或 https:// 开头")
    if not cloud_admin_token:
        raise HTTPException(400, "先填云端管理员口令")
    limit = max(1, min(int(body.limit or 500), 500))

    # class_code 为空 = 没有班级的全局口径，正好是「相对官方基础库的全部差异」
    pending, counts, questions = _pending_snapshot("")
    # 学生自己导的题只属于那台机器，绝不能因为管理员发布就推到所有人头上
    with db.conn() as connection:
        student_ids = {
            str(row["id"])
            for row in connection.execute(
                "SELECT id FROM questions WHERE origin='student'"
            ).fetchall()
        }
    if student_ids:
        pending = [item for item in pending if item["qid"] not in student_ids]
        counts = {
            "add": sum(item["action"] == "add" for item in pending),
            "update": sum(item["action"] == "update" for item in pending),
            "remove": sum(item["action"] == "remove" for item in pending),
        }
        counts["total"] = sum(counts.values())
    if not pending:
        return {"ok": True, "published": 0, "message": "没有需要发布的改动，本机就是官方那版"}

    session = requests.Session()
    session.trust_env = False
    seq_max = 0
    batches = 0
    image_result = {
        "available": True,
        "uploaded": 0,
        "failed": [],
        "local_missing": [],
        "message": "",
    }
    try:
        for start in range(0, len(pending), limit):
            chunk = pending[start:start + limit]
            changes = [
                {
                    "qid": item["qid"],
                    "action": item["action"],
                    "payload": item["payload"],
                }
                for item in chunk
            ]
            response = _remote_post(
                session,
                f"{cloud_base}/api/admin/qbank/publish",
                headers={"X-Admin-Token": cloud_admin_token},
                json={"changes": changes},
            )
            if response.status_code == 401:
                raise HTTPException(401, "云端管理员口令不对")
            if response.status_code != 200:
                raise HTTPException(502, "云端拒绝了这次发布")
            try:
                seq_max = int(response.json().get("seq_max") or 0)
            except Exception as exc:
                raise HTTPException(502, "云端返回格式不对") from exc
            batches += 1
        try:
            image_result = qbank_images.upload_missing_images(
                session,
                cloud_base,
                pending,
                params={},
                headers={"X-Admin-Token": cloud_admin_token},
            )
        except Exception:
            # 图片接口是兼容性增量；旧云端或临时故障不能影响题目发布。
            image_result["available"] = False
    except HTTPException:
        raise
    except requests.RequestException as exc:
        raise HTTPException(503, "云端暂时连不上，稍后再试") from exc
    except Exception as exc:
        raise HTTPException(502, "云端拒绝了这次发布") from exc
    finally:
        session.close()

    visible_total = sum(_is_locally_visible(question) for question in questions)
    db.qbank_save_publish_state(pending, visible_total=visible_total, class_code="")
    db.qbank_mark_published_seq(seq_max)
    return {
        "ok": True,
        "published": len(pending),
        "counts": counts,
        "seq_max": seq_max,
        "batches": batches,
        "scope": "all",
        "image_uploaded": image_result["uploaded"],
        "image_upload_failed": len(image_result["failed"]),
        "image_upload_failures": image_result["failed"],
        "image_local_missing": image_result["local_missing"],
        "image_message": image_result["message"],
    }


@router.get("/api/teacher/recent_imports")
def teacher_recent_imports(
    days: int = Query(30),
    class_code: str = Query(""),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """最近 N 天老师自己导进本机的题（不含出厂就有的官方题）。"""
    auth.require_editor(authorization, x_admin_token)
    official = _load_official()
    official_ids = set()
    if official:
        official_ids |= set(official.get("visible") or {})
        official_ids |= set(official.get("hidden") or [])
    rows = db.qbank_recent_imports(days, official_ids, class_code)
    published = sum(1 for row in rows if row["published"])
    return {
        "ok": True,
        "days": max(1, int(days or 30)),
        "class_code": (class_code or "").strip().upper(),
        "items": rows,
        "counts": {
            "total": len(rows),
            "published": published,
            "unpublished": len(rows) - published,
        },
    }


@router.post("/api/teacher/unpublish_selected")
def teacher_unpublish_selected(
    body: UnpublishIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    """把选中的题从本班云端撤回：学生下次更新就看不到它们了。"""
    auth.require_editor(authorization, x_admin_token)
    cloud_base = (body.cloud_base or "").strip().rstrip("/")
    class_code = (body.class_code or "").strip().upper()
    secret = (body.secret or "").strip()
    if not cloud_base.startswith(("http://", "https://")):
        raise HTTPException(400, "云端地址要以 http:// 或 https:// 开头")
    if not class_code:
        raise HTTPException(400, "先填班级码")
    if not secret:
        raise HTTPException(400, "先填班级口令")
    targets = [str(q).strip() for q in (body.qids or []) if str(q).strip()]
    if not targets:
        raise HTTPException(400, "先勾要退回的题")

    state = db.qbank_publish_state(class_code)
    changes = [
        {"qid": qid, "action": "remove", "payload": None}
        for qid in targets
        if qid in state
    ]
    if not changes:
        db.qbank_forget_publish(class_code, targets)
        return {"ok": True, "unpublished": 0, "message": "这些题本来就没发布过"}

    session = requests.Session()
    session.trust_env = False
    seq_max = 0
    try:
        token = _enter_cloud(session, cloud_base, class_code, secret)
        for start in range(0, len(changes), 500):
            seq_max = _publish_batch(
                session, cloud_base, class_code, token, changes[start:start + 500]
            )
    except HTTPException:
        raise
    except requests.RequestException as exc:
        raise HTTPException(503, "云端暂时连不上，稍后再试") from exc
    except Exception as exc:
        raise HTTPException(502, "云端拒绝了这次退回") from exc
    finally:
        session.close()

    db.qbank_forget_publish(class_code, [item["qid"] for item in changes])
    return {
        "ok": True,
        "unpublished": len(changes),
        "seq_max": seq_max,
        "message": "已退回 %d 道，学生下次更新后看不到它们" % len(changes),
    }


@router.post("/api/qbank/apply")
def qbank_apply(
    body: ApplyIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.owner_user_id)
    result = db.qbank_apply_changes(_sorted_changes(body.changes), body.seq)
    return {
        "ok": True,
        "applied": result["applied"],
        "failed": result["failed"],
        "seq": body.seq,
        "message": f"题库已更新 {result['applied']} 处",
    }


@router.get("/api/qbank/status")
def qbank_status(
    class_code: Optional[str] = Query(None),
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    _status_user(authorization, x_admin_token)
    active_class = db.qbank_active_class()
    class_code = str(class_code or active_class or "").strip().upper()
    try:
        applied_seq = int(db.get_setting("qbank_applied_seq") or 0)
    except (TypeError, ValueError):
        applied_seq = 0
    try:
        published_seq = int(db.get_setting("qbank_published_seq") or 0)
    except (TypeError, ValueError):
        published_seq = 0
    try:
        applied_global_seq = int(
            db.get_setting("qbank_applied_global_seq") or 0
        )
    except (TypeError, ValueError):
        applied_global_seq = 0
    # 老师发布过的版本，对本机来说就是最新，不该再提示「题库有更新」
    applied_seq = max(applied_seq, published_seq)
    _pending, counts, _questions = _pending_snapshot(class_code)
    return {
        "ok": True,
        "class_code": class_code,
        "applied_seq": applied_seq,
        "applied_global_seq": applied_global_seq,
        "published_total": db.qbank_published_total(class_code),
        "pending_counts": counts,
    }


@router.get("/api/qbank/version")
def qbank_version():
    """Lightweight polling endpoint shared by the question-bank pages."""
    return db.qbank_version()


@router.get("/api/qbank/upgrade_status")
def qbank_upgrade_status():
    """Return a startup qbank-upgrade failure so the UI can surface it."""
    return paths.qbank_upgrade_status()


@router.post("/api/qbank/upgrade_retry")
def qbank_upgrade_retry():
    """Retry the packaged qbank upgrade from the first-run UI."""
    changed = paths._upgrade_qbank_if_needed()
    status = paths.qbank_upgrade_status()
    return {
        **status,
        "changed": bool(changed),
        "total": int(db.count_questions(student_view=False)),
    }


@router.post("/api/qbank/apply_global")
def qbank_apply_global(
    body: ApplyGlobalIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    _status_user(authorization, x_admin_token)
    result = db.qbank_apply_global_changes(
        _sorted_changes(body.changes),
        body.seq,
    )
    return {
        "ok": True,
        "applied": result["applied"],
        "failed": result["failed"],
        "applied_global_seq": result["seq"],
    }


@router.post("/api/qbank/images/sync_from_cloud")
def qbank_images_sync_from_cloud(
    body: SyncImagesFromCloudIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.owner_user_id)
    cloud_base = (body.cloud_base or "").strip().rstrip("/")
    class_code = (body.class_code or "").strip().upper()
    secret = (body.secret or "").strip()
    if not cloud_base.startswith(("http://", "https://")):
        raise HTTPException(400, "云端地址要以 http:// 或 https:// 开头")
    if not class_code:
        raise HTTPException(400, "班级码不能为空")
    if not secret:
        raise HTTPException(400, "班级口令不能为空")

    session = requests.Session()
    session.trust_env = False
    try:
        result = qbank_images.download_missing_images(
            session,
            cloud_base,
            body.names,
            params={"class_code": class_code},
            headers={"X-Class-Secret": secret},
        )
    except Exception:
        result = {
            "available": False,
            "downloaded": 0,
            "failed": [],
            "remote_missing": [],
            "message": "",
        }
    finally:
        session.close()

    return {
        "ok": True,
        "available": result["available"],
        "downloaded": result["downloaded"],
        "failed": len(result["failed"]),
        "failed_names": result["failed"],
        "remote_missing": result["remote_missing"],
        "message": result["message"],
    }


@router.post("/api/qbank/switch_class")
def qbank_switch_class(
    body: SwitchClassIn,
    x_admin_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    _status_user(authorization, x_admin_token)
    result = db.qbank_switch_class(body.class_code)
    return {
        "ok": True,
        "switched": result["switched"],
        "restored": result["restored"],
    }


@router.get("/api/qbank/my_reports")
def qbank_my_reports(
    user_id: int,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    with db.conn() as connection:
        rows = connection.execute(
            """
            SELECT question_id, note, created_at
            FROM kp_reports
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 500
            """,
            (user_id,),
        ).fetchall()
    return {
        "ok": True,
        "items": [
            {
                "qid": row["question_id"],
                "note": row["note"] or "",
                "created_at": row["created_at"] or "",
            }
            for row in rows
        ],
    }
