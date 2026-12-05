# -*- coding: utf-8 -*-
"""每日排行榜快照接口。"""
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query

from app import auth, db


router = APIRouter()


@router.get("/api/leaderboard")
def get_leaderboard(
    limit: int = Query(20, ge=1, le=100),
    user_id: Optional[int] = Query(None, ge=1),
    scope: str = Query("global"),
    class_code: str = Query(""),
):
    try:
        return db.leaderboard(
            limit=limit,
            user_id=user_id,
            scope=scope,
            class_code=class_code,
        )
    except db.LeaderboardCloudError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/admin/leaderboard/rebuild")
def rebuild_leaderboard(
    date: Optional[str] = Query(None),
    x_admin_token: Optional[str] = Header(None),
):
    auth.require_admin(x_admin_token)
    try:
        result = db.rebuild_leaderboard(date)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except db.DatabaseBusyError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {
        "ok": True,
        "snapshot_date": result["snapshot_date"],
        "rows": result["rows"],
        "elapsed_ms": result["elapsed_ms"],
    }
