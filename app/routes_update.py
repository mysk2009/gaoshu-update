# -*- coding: utf-8 -*-
"""Application update API."""
import threading

from fastapi import APIRouter

import remote_update

from app.version import RUNTIME_MARKER

router = APIRouter()
STATUS_RESPONSE_TIMEOUT_SECONDS = 2.0


def _status_snapshot_with_timeout():
    result = {}
    finished = threading.Event()

    def read_status():
        try:
            result["status"] = remote_update.get_status()
        except Exception as exc:
            result["error"] = exc
        finally:
            finished.set()

    reader = threading.Thread(
        target=read_status,
        name="gaoshu-update-status",
        daemon=True,
    )
    try:
        reader.start()
    except Exception:
        return remote_update.degraded_status(
            "unknown", "暂时无法读取更新状态，请稍后重试"
        )
    if not finished.wait(STATUS_RESPONSE_TIMEOUT_SECONDS):
        return remote_update.degraded_status(
            "busy", "更新状态读取超时，请稍后重试"
        )
    if "error" in result:
        return remote_update.degraded_status(
            "unknown", "暂时无法读取更新状态，请稍后重试"
        )
    status = result.get("status")
    if not isinstance(status, dict):
        return remote_update.degraded_status(
            "unknown", "暂时无法读取更新状态，请稍后重试"
        )
    return status


@router.get("/api/app/update")
def app_update_status():
    status = dict(_status_snapshot_with_timeout())
    status["runtimeMarker"] = RUNTIME_MARKER
    return status


@router.post("/api/app/update/check")
def app_update_check():
    return remote_update.check_for_updates(auto_apply=False)


@router.post("/api/app/update/apply")
def app_update_apply():
    return remote_update.check_for_updates(auto_apply=True)
