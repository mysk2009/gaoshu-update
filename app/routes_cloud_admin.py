# -*- coding: utf-8 -*-
"""教师从本地开通云端班级、同步名单并维护云端凭据。"""
import json
import os
import re
from datetime import datetime
from io import BytesIO
from typing import Optional
from urllib.parse import quote

import requests
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel

from app import auth, db

router = APIRouter()


@router.post("/api/teacher/cloud_warmup")
def cloud_warmup():
    """打开教师页时先把云端叫醒，省掉冷启动等待。

    云端十几分钟没请求会休眠，第一个请求要等一会儿。老师一开软件就先打一枪，
    等他真的点「进入班级看板」时云端已经醒了。失败不报错，纯 best-effort。
    """
    started = datetime.now()
    try:
        response = requests.get(f"{DEFAULT_CLOUD_BASE}/api/health", timeout=60)
        elapsed = int((datetime.now() - started).total_seconds() * 1000)
        return {"ok": response.status_code == 200, "ms": elapsed}
    except requests.RequestException as exc:
        elapsed = int((datetime.now() - started).total_seconds() * 1000)
        return {"ok": False, "ms": elapsed, "error": str(exc)[:120]}

DEFAULT_CLOUD_BASE = "https://gaoshu-cloud.onrender.com"
CLOUD_TIMEOUT = (15, 90)
REVIEW_TIMEOUT = 45
REVIEW_CACHE_TTL_SECONDS = 10 * 60
ROSTER_BATCH_SIZE = 200
CLASS_CODE_PATTERN = re.compile(r"^[A-Za-z0-9-]{4,20}$")
OCCUPIED_DETAIL = (
    "云端这个班级码的口令不是这个：换成原口令，或换一个班级码"
)
REVIEW_ERROR_LABELS = {
    "concept": "概念错",
    "calc": "计算错",
    "careless": "看错",
    "method": "方法错",
    "none": "未标注",
}
REVIEW_HEADERS = [
    "排名",
    "题号",
    "错人数",
    "做题人数",
    "错误率",
    "平均用时",
    "错因分布",
    "为什么讲它",
]


class CloudSyncIn(BaseModel):
    class_code: str
    secret: Optional[str] = None
    admin_secret: Optional[str] = None
    base: Optional[str] = None
    local_class_code: Optional[str] = None


class CloudDeleteIn(BaseModel):
    class_code: str
    secret: str
    base: Optional[str] = None
    local_class_code: Optional[str] = None


class CloudProbeIn(BaseModel):
    class_code: str
    base: Optional[str] = None


class CloudResetIn(BaseModel):
    class_code: str
    old_secret: Optional[str] = None
    secret: Optional[str] = None
    new_secret: str
    base: Optional[str] = None
    local_class_code: Optional[str] = None


class ReviewArchiveIn(BaseModel):
    class_code: str
    qids: list[str]
    reason: str = ""


def _cloud_base(value):
    return str(value or "").strip().rstrip("/") or DEFAULT_CLOUD_BASE


def _normalized_secret(value) -> str:
    secret = str(value or "").strip()
    if len(secret) < 4:
        raise HTTPException(400, "口令至少 4 位")
    if len(secret) > 32:
        raise HTTPException(400, "口令最多 32 位")
    return secret


def _response_detail(response):
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict) and payload.get("detail"):
        detail = payload["detail"]
        return detail if isinstance(detail, str) else str(detail)
    text = (response.text or "").strip()
    return text[:300] if text else "云端没有返回可读原因"


def _enter_cloud(session, base, class_code, secret, timeout=CLOUD_TIMEOUT):
    response = session.post(
        f"{base}/api/teacher/enter",
        json={"class_code": class_code, "secret": secret},
        timeout=timeout,
    )
    if response.status_code == 401:
        raise HTTPException(409, OCCUPIED_DETAIL)
    if response.status_code != 200:
        raise HTTPException(
            502,
            f"云端拒绝进入班级（{response.status_code}）：{_response_detail(response)}",
        )
    try:
        token = response.json().get("token")
    except Exception as exc:
        raise HTTPException(502, "云端返回格式不对，没能拿到班级凭证") from exc
    if not token:
        raise HTTPException(502, "云端没有返回班级凭证，请稍后再试")
    return str(token)


def _review_cache_path(local_class_code):
    safe_code = re.sub(r"[^A-Za-z0-9_-]", "_", str(local_class_code or ""))
    return os.path.join(db.DATA_DIR, f"review_cache_{safe_code}.json")


def _read_review_cache(local_class_code):
    path = _review_cache_path(local_class_code)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("totals"), dict)
        or not isinstance(payload.get("review_list"), list)
        or not isinstance(payload.get("fetched_at"), str)
    ):
        return None
    return payload


def _write_review_cache(local_class_code, payload):
    path = _review_cache_path(local_class_code)
    temp_path = f"{path}.{os.getpid()}.tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def _review_cache_is_fresh(payload):
    try:
        fetched_at = datetime.fromisoformat(
            str(payload["fetched_at"]).replace("Z", "+00:00")
        )
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.astimezone()
        age_seconds = (
            datetime.now().astimezone() - fetched_at.astimezone()
        ).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return age_seconds <= REVIEW_CACHE_TTL_SECONDS


def _review_owned_class(authorization, local_class_code):
    info = auth.require_teacher(authorization)
    local_class = _owned_local_class(info["user_id"], local_class_code)
    cloud_code = str(local_class.get("cloud_code") or "").strip()
    cloud_secret = str(local_class.get("cloud_secret") or "").strip()
    if not cloud_code or not cloud_secret:
        raise HTTPException(409, "这个班还没有开通云端，请先在教师页同步名单")
    return local_class["code"], cloud_code, cloud_secret


def _fetch_review_from_cloud(cloud_code, cloud_secret):
    session = requests.Session()
    session.trust_env = False
    try:
        token = _enter_cloud(
            session,
            DEFAULT_CLOUD_BASE,
            cloud_code,
            cloud_secret,
            timeout=REVIEW_TIMEOUT,
        )
        response = session.get(
            f"{DEFAULT_CLOUD_BASE}/api/board",
            params={"class_code": cloud_code},
            headers={"Authorization": f"Bearer {token}"},
            timeout=REVIEW_TIMEOUT,
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"云端看板返回 {response.status_code}: {_response_detail(response)}"
            )
        board = response.json()
        if (
            not isinstance(board, dict)
            or not isinstance(board.get("totals"), dict)
            or not isinstance(board.get("review_list"), list)
        ):
            raise ValueError("cloud board payload is invalid")
        return {
            "ok": True,
            "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stale": False,
            "cached": False,
            "totals": board["totals"],
            "review_list": board["review_list"],
            "missing": board.get("missing") if isinstance(board.get("missing"), list) else [],
        }
    finally:
        session.close()


def _load_review(local_class_code, cloud_code, cloud_secret, force=False):
    cached = _read_review_cache(local_class_code)
    if not force and cached and _review_cache_is_fresh(cached):
        return _apply_review_archive(
            {
                **cached,
                "cached": True,
                "stale": False,
            },
            local_class_code,
        )
    try:
        payload = _fetch_review_from_cloud(cloud_code, cloud_secret)
        _write_review_cache(local_class_code, payload)
        return _apply_review_archive(payload, local_class_code)
    except (requests.RequestException, HTTPException, ValueError, RuntimeError):
        if cached:
            return _apply_review_archive(
                {
                    **cached,
                    "cached": True,
                    "stale": True,
                    "error": "云端暂时连不上",
                },
                local_class_code,
            )
        raise HTTPException(
            502,
            "云端暂时连不上，本机也没有缓存，请稍后重试",
        )


def _apply_review_archive(payload, local_class_code):
    hidden = db.hidden_review_qids(local_class_code)
    archived = db.archived_qids(local_class_code)
    review_list = payload.get("review_list") or []
    visible = [
        item
        for item in review_list
        if str(item.get("qid") or "") not in hidden
    ]
    return {
        **payload,
        "review_list": visible,
        "archived_count": len(archived),
        "total_before_archive": len(review_list),
    }


def _review_archive_qids(body, empty_detail="先勾选要归档的题"):
    if len(body.qids) > 200:
        raise HTTPException(400, "一次最多 200 条")
    qids = list(dict.fromkeys(
        str(qid).strip() for qid in body.qids if str(qid).strip()
    ))
    if not qids:
        raise HTTPException(400, empty_detail)
    return qids


def _review_error_types(item):
    values = item.get("error_types") if isinstance(item, dict) else None
    if not isinstance(values, dict) or not values:
        return "未标注"
    entries = sorted(values.items(), key=lambda entry: entry[1], reverse=True)
    return "、".join(
        f"{REVIEW_ERROR_LABELS.get(str(name), str(name))}（{count} 人）"
        for name, count in entries
    )


def _review_rate(value):
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _review_seconds(value):
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value} 秒"


def _review_excel(payload, local_class_code):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "讲评清单"
    sheet.append(REVIEW_HEADERS)
    for item in payload.get("review_list") or []:
        sheet.append([
            item.get("rank"),
            item.get("qid"),
            item.get("wrong_devices"),
            item.get("devices"),
            _review_rate(item.get("wrong_rate")),
            _review_seconds(item.get("avg_use_sec")),
            _review_error_types(item),
            item.get("reason") or "",
        ])

    header_fill = PatternFill("solid", fgColor="EAF1FF")
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="1D4ED8")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    widths = [8, 16, 10, 12, 12, 12, 28, 48]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=cell.column in (7, 8))
    sheet.freeze_panes = "A2"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    filename = f"讲评清单_{local_class_code}_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return buffer, filename


@router.get("/api/teacher/review")
def teacher_review(
    class_code: str,
    force: int = 0,
    authorization: Optional[str] = Header(None),
):
    local_class_code, cloud_code, cloud_secret = _review_owned_class(
        authorization,
        class_code,
    )
    return _load_review(
        local_class_code,
        cloud_code,
        cloud_secret,
        force=bool(force),
    )


@router.get("/api/teacher/review.xlsx")
def teacher_review_xlsx(
    class_code: str,
    authorization: Optional[str] = Header(None),
):
    local_class_code, cloud_code, cloud_secret = _review_owned_class(
        authorization,
        class_code,
    )
    payload = _load_review(local_class_code, cloud_code, cloud_secret)
    buffer, filename = _review_excel(payload, local_class_code)
    encoded = quote(filename, safe="")
    return StreamingResponse(
        buffer,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
        },
    )


@router.post("/api/teacher/review/archive")
def teacher_review_archive(
    body: ReviewArchiveIn,
    authorization: Optional[str] = Header(None),
):
    local_class_code, _, _ = _review_owned_class(
        authorization,
        body.class_code,
    )
    qids = _review_archive_qids(body)
    archived = db.archive_review_items(
        local_class_code,
        qids,
        reason=str(body.reason or "").strip(),
    )
    return {
        "ok": True,
        "archived": archived,
        "archived_count": len(db.archived_qids(local_class_code)),
    }


@router.post("/api/teacher/review/unarchive")
def teacher_review_unarchive(
    body: ReviewArchiveIn,
    authorization: Optional[str] = Header(None),
):
    local_class_code, _, _ = _review_owned_class(
        authorization,
        body.class_code,
    )
    qids = _review_archive_qids(body)
    restored = db.unarchive_review_items(local_class_code, qids)
    return {
        "ok": True,
        "restored": restored,
        "archived_count": len(db.archived_qids(local_class_code)),
    }


@router.post("/api/teacher/review/remove")
def teacher_review_remove(
    body: ReviewArchiveIn,
    authorization: Optional[str] = Header(None),
):
    local_class_code, _, _ = _review_owned_class(
        authorization,
        body.class_code,
    )
    qids = _review_archive_qids(body, "先勾选要彻底删除的题")
    removed = db.remove_review_items(local_class_code, qids)
    return {"ok": True, "removed": removed}


@router.get("/api/teacher/review/archived")
def teacher_review_archived(
    class_code: str,
    authorization: Optional[str] = Header(None),
):
    local_class_code, _, _ = _review_owned_class(authorization, class_code)
    items = db.archived_review_list(local_class_code)
    return {
        "ok": True,
        "items": items,
        "archived_count": len(items),
    }


def _owned_local_class(user_id, local_class_code):
    classes = db.list_classes(user_id)
    local_class = next(
        (item for item in classes if item["code"] == local_class_code),
        None,
    )
    if local_class is None:
        normalized = local_class_code.upper()
        local_class = next(
            (item for item in classes if item["code"] == normalized),
            None,
        )
    if local_class is None:
        raise HTTPException(403, "这不是你名下的班级")
    return local_class


def _find_owned_local_class(user_id, local_class_code):
    """Return an owned local class, or None when the code is not on this machine."""
    if not local_class_code:
        return None
    wanted = str(local_class_code).strip()
    classes = db.list_classes(user_id)
    return next(
        (
            item
            for item in classes
            if item["code"] in (wanted, wanted.upper())
        ),
        None,
    )


@router.post("/api/teacher/cloud_probe")
def cloud_probe(body: CloudProbeIn, authorization: Optional[str] = Header(None)):
    auth.require_teacher(authorization)
    class_code = (body.class_code or "").strip().upper()
    if not CLASS_CODE_PATTERN.fullmatch(class_code):
        raise HTTPException(400, "班级码必须是 4–20 位字母、数字或短横线")
    base = _cloud_base(body.base)
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            f"{base}/api/teacher/probe_class",
            json={"class_code": class_code},
            timeout=CLOUD_TIMEOUT,
        )
        if response.status_code == 400:
            raise HTTPException(400, "班级码不合法")
        if response.status_code != 200:
            raise HTTPException(
                502,
                f"暂时查不到班级（{response.status_code}）：{_response_detail(response)}",
            )
        try:
            payload = response.json()
        except Exception as exc:
            raise HTTPException(502, "班级信息返回格式不对，请稍后再试") from exc
        exists = bool(payload.get("exists"))
        return {
            "ok": True,
            "exists": exists,
            "class_name": payload.get("class_name") if exists else None,
            "roster": max(int(payload.get("roster") or 0), 0) if exists else 0,
        }
    except HTTPException:
        raise
    except requests.Timeout as exc:
        raise HTTPException(504, "查询班级超时，再点一次") from exc
    except requests.RequestException as exc:
        raise HTTPException(
            503,
            "服务器连不上时，请稍后再试或使用本地备用入口",
        ) from exc
    except Exception as exc:
        raise HTTPException(503, "查询班级失败，请稍后再试") from exc
    finally:
        session.close()


@router.post("/api/teacher/cloud_sync")
def cloud_sync(body: CloudSyncIn, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    class_code = (body.class_code or "").strip()
    local_class_code = (body.local_class_code or class_code).strip()
    raw_secret = body.secret if body.secret is not None else body.admin_secret
    secret = _normalized_secret(raw_secret)
    if not CLASS_CODE_PATTERN.fullmatch(class_code):
        raise HTTPException(400, "班级码必须是 4–20 位字母、数字或短横线")

    local_class = _owned_local_class(info["user_id"], local_class_code)
    teacher = db.get_user(info["user_id"]) or {}
    teacher_name = teacher.get("nickname") or str(info["user_id"])
    base = _cloud_base(body.base)
    session = requests.Session()
    session.trust_env = False
    try:
        create = session.post(
            f"{base}/api/teacher/create",
            json={
                "class_code": class_code,
                "secret": secret,
                "class_name": local_class["name"],
                "teacher_name": teacher_name,
            },
            timeout=CLOUD_TIMEOUT,
        )
        if create.status_code == 200:
            created = True
        elif create.status_code in (400, 409):
            created = False
        elif create.status_code == 401:
            raise HTTPException(409, OCCUPIED_DETAIL)
        else:
            raise HTTPException(
                502,
                f"云端拒绝建班（{create.status_code}）：{_response_detail(create)}",
            )

        token = _enter_cloud(session, base, class_code, secret)
        roster = db.roster_rows(local_class["code"])
        imported = 0
        updated = 0
        headers = {"Authorization": f"Bearer {token}"}
        for start in range(0, len(roster), ROSTER_BATCH_SIZE):
            rows = [
                {
                    "student_no": row["student_no"],
                    "real_name": row["real_name"],
                }
                for row in roster[start:start + ROSTER_BATCH_SIZE]
            ]
            response = session.post(
                f"{base}/api/admin/roster",
                json={"class_code": class_code, "rows": rows},
                headers=headers,
                timeout=CLOUD_TIMEOUT,
            )
            if response.status_code != 200:
                raise HTTPException(
                    502,
                    f"云端拒绝同步名单（{response.status_code}）："
                    f"{_response_detail(response)}",
                )
            try:
                result = response.json()
            except Exception as exc:
                raise HTTPException(502, "云端名单返回格式不对，请稍后再试") from exc
            imported += int(result.get("imported") or 0)
            updated += int(result.get("updated") or 0)

        db.set_cloud_credentials(local_class["code"], class_code, secret)
        return {
            "ok": True,
            "cloud_code": class_code,
            "created": created,
            "students": len(roster),
            "imported": imported,
            "updated": updated,
        }
    except HTTPException:
        raise
    except requests.Timeout as exc:
        raise HTTPException(504, "云端响应超时，再点一次") from exc
    except requests.RequestException as exc:
        raise HTTPException(
            503,
            "云端暂时没响应，再点一次试试",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            503,
            "云端暂时没响应，再点一次试试",
        ) from exc
    finally:
        session.close()


@router.post("/api/teacher/cloud_delete")
def cloud_delete(body: CloudDeleteIn, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    class_code = (body.class_code or "").strip().upper()
    secret = _normalized_secret(body.secret)
    local_class = _find_owned_local_class(
        info["user_id"],
        (body.local_class_code or class_code).strip(),
    )
    base = _cloud_base(body.base)
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            f"{base}/api/teacher/delete_class",
            json={"class_code": class_code, "secret": secret},
            timeout=CLOUD_TIMEOUT,
        )
        if response.status_code == 401:
            raise HTTPException(400, "口令不对，删除班级需要班级口令")
        if response.status_code == 404:
            raise HTTPException(404, "云端没有这个班级码")
        if response.status_code != 200:
            raise HTTPException(
                502,
                f"云端拒绝删除班级（{response.status_code}）："
                f"{_response_detail(response)}",
            )
        cloud_result = response.json()
        local_deleted = None
        if local_class:
            db.clear_cloud_credentials(local_class["code"])
            local_deleted = db.delete_class(local_class["code"])
        return {
            **cloud_result,
            "cloud_exists": True,
            "local_deleted": local_deleted,
        }
    except HTTPException:
        raise
    except requests.Timeout as exc:
        raise HTTPException(504, "云端响应超时，再点一次") from exc
    except requests.RequestException as exc:
        raise HTTPException(503, "连不上云端，请稍后再试") from exc
    except Exception as exc:
        raise HTTPException(503, "连不上云端，请稍后再试") from exc
    finally:
        session.close()


@router.post("/api/teacher/cloud_reset_secret")
def cloud_reset_secret(body: CloudResetIn, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    class_code = (body.class_code or "").strip()
    old_secret = _normalized_secret(
        body.old_secret if body.old_secret is not None else body.secret
    )
    new_secret = _normalized_secret(body.new_secret)
    local_class = _owned_local_class(
        info["user_id"],
        (body.local_class_code or class_code).strip(),
    )
    base = _cloud_base(body.base)
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            f"{base}/api/teacher/reset_secret",
            json={
                "class_code": class_code,
                "old_secret": old_secret,
                "new_secret": new_secret,
            },
            timeout=CLOUD_TIMEOUT,
        )
        if response.status_code == 401:
            raise HTTPException(400, "原口令不对")
        if response.status_code == 404:
            raise HTTPException(404, "云端没有这个班级码")
        if response.status_code != 200:
            raise HTTPException(
                502,
                f"云端拒绝重设口令（{response.status_code}）："
                f"{_response_detail(response)}",
            )
        db.set_cloud_secret(local_class["code"], new_secret)
        return {"ok": True, "class_code": class_code}
    except HTTPException:
        raise
    except requests.Timeout as exc:
        raise HTTPException(504, "云端响应超时，再点一次") from exc
    except requests.RequestException as exc:
        raise HTTPException(503, "连不上云端，请稍后再试") from exc
    except Exception as exc:
        raise HTTPException(503, "连不上云端，请稍后再试") from exc
    finally:
        session.close()
