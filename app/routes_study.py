# -*- coding: utf-8 -*-
"""错题本与收藏本接口。"""
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from app import auth, db

router = APIRouter()


class FavoriteIn(BaseModel):
    user_id: int


class BatchBookIn(BaseModel):
    user_id: int
    ids: list[str]


def _page(value, default=1):
    return max(1, int(value or default))


def _size(value, default=20):
    return max(1, min(1000, int(value or default)))


def _validate_batch_ids(body):
    if not body.ids:
        raise HTTPException(422, "ids 不能为空")
    if len(body.ids) > 200:
        raise HTTPException(422, "一次最多处理 200 道题")


@router.get("/api/wrongbook")
def get_wrongbook(
    user_id: int = Query(...),
    page: int = Query(1),
    size: int = Query(20),
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    page_size = _size(size)
    items, total, actual_page = db.list_wrongbook(user_id, _page(page), page_size)
    return {"total": total, "page": actual_page, "size": page_size, "items": items}


@router.post("/api/wrongbook/dismiss")
def dismiss_wrongbook_batch(
    body: BatchBookIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.user_id)
    _validate_batch_ids(body)
    result = db.dismiss_wrongbook_batch(body.user_id, body.ids)
    return {"ok": True, **result}


@router.post("/api/wrongbook/{qid}")
def restore_wrongbook(
    qid: str,
    user_id: int = Query(...),
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    db.restore_wrongbook(user_id, qid)
    return {"ok": True}


@router.delete("/api/wrongbook/{qid}")
def dismiss_wrongbook(
    qid: str,
    user_id: int = Query(...),
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    if not db.dismiss_wrongbook(user_id, qid):
        raise HTTPException(404, "该题不在错题本")
    return {"ok": True}


@router.get("/api/favorites")
def get_favorites(
    user_id: int = Query(...),
    page: int = Query(1),
    size: int = Query(20),
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    items, total = db.list_favorites(user_id, _page(page), _size(size))
    return {"total": total, "page": _page(page), "size": _size(size), "items": items}


@router.post("/api/favorites/add")
def add_favorites_batch(
    body: BatchBookIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.user_id)
    _validate_batch_ids(body)
    result = db.add_favorites_batch(body.user_id, body.ids)
    return {"ok": True, **result}


@router.post("/api/favorites/remove")
def remove_favorites_batch(
    body: BatchBookIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.user_id)
    _validate_batch_ids(body)
    result = db.remove_favorites_batch(body.user_id, body.ids)
    return {"ok": True, **result}


@router.post("/api/favorites/{qid}")
def favorite_question(
    qid: str,
    body: FavoriteIn,
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.user_id)
    if not db.get_visible_question(qid):
        raise HTTPException(404, "题目不存在或还未上架")
    db.add_favorite(body.user_id, qid)
    return {"ok": True, "favorited": True}


@router.delete("/api/favorites/{qid}")
def unfavorite_question(
    qid: str,
    user_id: int = Query(...),
    authorization: Optional[str] = Header(None),
):
    auth.require_self(authorization, user_id)
    db.remove_favorite(user_id, qid)
    return {"ok": True, "favorited": False}
