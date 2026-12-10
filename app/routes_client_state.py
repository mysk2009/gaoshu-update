# -*- coding: utf-8 -*-
"""Per-user frontend state backup for the local single-user desktop app."""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app import auth, db, paths


router = APIRouter()
STATE_FILE = "client_state.json"
STATE_FIELDS = ("user", "sync_settings", "cloud_board")


class ClientStateIn(BaseModel):
    user: Any = None
    sync_settings: Any = None
    cloud_board: Any = None


def _state_path() -> str:
    return os.path.join(paths.state_dir(), STATE_FILE)


def _empty_state() -> dict[str, Any]:
    return {field: None for field in STATE_FIELDS}


def _require_same_origin(request: Request) -> None:
    """The state contains a login token; never expose it to another website."""
    origin = str(request.headers.get("origin") or "").rstrip("/")
    expected = str(request.base_url).rstrip("/")
    if origin and origin != expected:
        raise HTTPException(403, "只能从本机题库页面读写登录状态")


def _last_user_fallback() -> dict[str, Any] | None:
    saved = auth.load_last_user()
    token = str((saved or {}).get("token") or "").strip()
    info = auth.user_by_token(token) if token else None
    user = db.get_user(info["user_id"]) if info else None
    if not user:
        if saved:
            auth.clear_last_user()
        return None
    restored = {
        "user_id": user["id"],
        "nickname": user["nickname"],
        "role": user.get("role") or info["role"],
        "token": token,
        "class_code": user.get("class_code"),
    }
    auth.save_last_user(restored)
    return restored


@router.get("/api/client_state")
def get_client_state(request: Request) -> dict[str, Any]:
    _require_same_origin(request)
    path = _state_path()
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    result = {field: payload.get(field) for field in STATE_FIELDS}
    if not result["user"]:
        result["user"] = _last_user_fallback()
    return result


@router.post("/api/client_state")
def save_client_state(body: ClientStateIn, request: Request) -> dict[str, Any]:
    _require_same_origin(request)
    target_dir = paths.state_dir()
    path = os.path.join(target_dir, STATE_FILE)
    payload = body.model_dump()
    # Keep the replacement atomic so a crash cannot leave a half-written file.
    fd, temp_path = tempfile.mkstemp(prefix="client_state.", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
    return {"ok": True}
