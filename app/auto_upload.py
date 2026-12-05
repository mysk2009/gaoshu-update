# -*- coding: utf-8 -*-
"""Daily, best-effort upload of the local user's qbank attempts."""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
import time
import uuid
from datetime import datetime
from typing import Any

import requests

from app import paths


DEFAULT_SYNC_ADDRESS = "https://gaoshu-cloud.onrender.com"
STATUS_FILE = "auto_upload.json"
BATCH_SIZE = 5000
DEFAULT_DELAY_SECONDS = 10

logger = logging.getLogger("gaoshu.auto_upload")
_logger_lock = threading.Lock()
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None


def _configure_logger() -> None:
    """Keep automatic upload diagnostics in the existing per-user app.log."""
    if logger.handlers:
        return
    with _logger_lock:
        if logger.handlers:
            return
        logger.setLevel(logging.INFO)
        logger.propagate = False
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        try:
            os.makedirs(paths.state_dir(), exist_ok=True)
            file_handler = logging.FileHandler(
                os.path.join(paths.state_dir(), "app.log"),
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError:
            pass
        if sys.stderr is not None:
            stream_handler = logging.StreamHandler(sys.stderr)
            stream_handler.setFormatter(formatter)
            logger.addHandler(stream_handler)
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())


def _status_path() -> str:
    return os.path.join(paths.state_dir(), STATUS_FILE)


def _now() -> datetime:
    return datetime.now().astimezone()


def _today() -> str:
    return _now().strftime("%Y-%m-%d")


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_json(path: str, payload: dict[str, Any]) -> None:
    target_dir = os.path.dirname(path)
    os.makedirs(target_dir, exist_ok=True)
    temp_path = "%s.%s.%s.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def read_status() -> dict[str, Any]:
    payload = _read_json(_status_path())
    return payload or {"ok": None}


def _write_status(*, ok: bool, count: int, error: str = "") -> dict[str, Any]:
    now = _now()
    payload: dict[str, Any] = {
        "last_date": now.strftime("%Y-%m-%d"),
        "last_at": now.isoformat(timespec="seconds"),
        "ok": bool(ok),
        "count": max(0, int(count or 0)),
    }
    if error:
        payload["error"] = error[:300]
    _write_json(_status_path(), payload)
    return payload


def mark_manual_success(count: int) -> dict[str, Any]:
    """Keep manual submission and automatic submission on the same daily throttle."""
    return _write_status(ok=True, count=max(0, int(count or 0)))


def _client_state() -> dict[str, Any]:
    return _read_json(os.path.join(paths.state_dir(), "client_state.json"))


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _fallback_device_uuid(user_id: int) -> str:
    source = "gaoshu-local:%s:%s" % (os.path.abspath(paths.state_dir()).lower(), user_id)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, source))


def _sync_address(value: Any) -> str:
    address = _clean_text(os.environ.get("GS_AUTO_UPLOAD_BASE") or value or DEFAULT_SYNC_ADDRESS)
    if not address.lower().startswith(("http://", "https://")):
        address = "http://" + address
    return address.rstrip("/")


def _resolve_identity() -> dict[str, Any] | None:
    state = _client_state()
    user = state.get("user")
    if not isinstance(user, dict):
        return None
    try:
        user_id = int(user.get("user_id"))
    except (TypeError, ValueError):
        return None
    nickname = _clean_text(user.get("nickname"))
    if user_id <= 0 or not nickname:
        return None

    settings = state.get("sync_settings")
    if not isinstance(settings, dict):
        settings = {}
    class_code = _clean_text(settings.get("classCode") or settings.get("class_code")).upper()
    secret = _clean_text(settings.get("secret"))
    if not (class_code and secret):
        class_code = ""
        secret = ""
    return {
        "user_id": user_id,
        "nickname": nickname,
        "address": _sync_address(settings.get("address")),
        "class_code": class_code,
        "secret": secret,
        "student_no": _clean_text(settings.get("studentNo") or settings.get("student_no")),
        "real_name": _clean_text(settings.get("realName") or settings.get("real_name")),
        "device_uuid": (
            _clean_text(settings.get("deviceUuid") or settings.get("device_uuid"))
            or _fallback_device_uuid(user_id)
        ),
    }


def _upload_once() -> None:
    _configure_logger()
    current = read_status()
    if current.get("last_date") == _today():
        logger.info("[auto-upload] 今天已传过，跳过")
        return

    identity = _resolve_identity()
    if identity is None:
        logger.info("[auto-upload] 没有可用的本机用户，跳过")
        return
    # Import lazily to avoid a routes_qbank <-> auto_upload module cycle.
    from app.routes_qbank import qbank_upload_attempts

    attempts = qbank_upload_attempts(identity["user_id"])
    count = len(attempts)
    accepted = 0
    try:
        headers = {"Content-Type": "application/json"}
        if identity["class_code"] and identity["secret"]:
            headers["X-Class-Secret"] = identity["secret"]
        session = requests.Session()
        try:
            if not attempts:
                batches = [[]]
            else:
                batches = [
                    attempts[index:index + BATCH_SIZE]
                    for index in range(0, len(attempts), BATCH_SIZE)
                ]
            for batch in batches:
                nickname = (identity.get("nickname") or "").strip()[:12]
                payload = {
                    "class_code": identity["class_code"],
                    "device_uuid": identity["device_uuid"],
                    "nickname": nickname,
                    "app_version": "1.10",
                    "student_no": identity["student_no"],
                    "real_name": identity["real_name"],
                    "attempts": batch,
                }
                response = session.post(
                    identity["address"] + "/api/sync/receive",
                    headers=headers,
                    json=payload,
                    timeout=(10, 120),
                )
                response.raise_for_status()
                data = response.json()
                if isinstance(data, dict):
                    accepted += max(0, int(data.get("accepted") or 0))
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001 - startup upload must stay best-effort
        message = str(exc) or exc.__class__.__name__
        _write_status(ok=False, count=count, error=message)
        logger.exception("[auto-upload] 上传失败：%s", message)
        return

    _write_status(ok=True, count=count)
    logger.info("[auto-upload] 上传 %d 条，成功（云端接受 %d 条）", count, accepted)


def _worker(delay_seconds: float) -> None:
    try:
        time.sleep(max(0.0, float(delay_seconds)))
        _upload_once()
    except Exception as exc:  # noqa: BLE001 - never surface startup failures
        _configure_logger()
        logger.exception("[auto-upload] 后台任务失败：%s", exc)


def _delay_seconds() -> float:
    raw = os.environ.get("GS_AUTO_UPLOAD_DELAY")
    if raw is None:
        return float(DEFAULT_DELAY_SECONDS)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_DELAY_SECONDS)
    if not math.isfinite(value):
        return float(DEFAULT_DELAY_SECONDS)
    return min(15.0, max(8.0, value))


def start_auto_upload_worker() -> bool:
    """Start at most one delayed daemon upload for this process."""
    global _worker_thread
    _configure_logger()
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return False
        _worker_thread = threading.Thread(
            target=_worker,
            args=(_delay_seconds(),),
            name="qbank-auto-upload",
            daemon=True,
        )
        _worker_thread.start()
        return True
