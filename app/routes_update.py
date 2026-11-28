# -*- coding: utf-8 -*-
"""Application update API."""
from fastapi import APIRouter

import remote_update

from app.version import RUNTIME_MARKER

router = APIRouter()


@router.get("/api/app/update")
def app_update_status():
    status = remote_update.get_status()
    status["runtimeMarker"] = RUNTIME_MARKER
    return status


@router.post("/api/app/update/check")
def app_update_check():
    return remote_update.check_for_updates(auto_apply=False)


@router.post("/api/app/update/apply")
def app_update_apply():
    return remote_update.check_for_updates(auto_apply=True)
