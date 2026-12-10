# -*- coding: utf-8 -*-
"""导出路由：POST /api/export/pdf 返回 PDF 二进制。"""
from typing import Optional

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app import auth, db, export

router = APIRouter()


class ExportIn(BaseModel):
    ids: list[str] = Field(default_factory=list)
    mode: str = "paper"
    per_page: int = 4
    blank_lines: int = 6
    levels: Optional[list[int]] = None
    title: Optional[str] = None
    student: Optional[str] = ""
    user_id: Optional[int] = None


@router.post("/api/export/pdf")
def export_pdf(body: ExportIn, authorization: Optional[str] = Header(None)):
    # 匿名导出仍可用；但只要请求带了登录态，就必须先证明它还活着。
    if authorization:
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "登录已失效，请重新登录")
        info = auth.user_by_token(authorization[7:].strip())
        if not info:
            raise HTTPException(401, "登录已失效，请重新登录")
        if body.user_id is not None and str(body.user_id) != str(info["user_id"]):
            raise HTTPException(403, "只能导出自己的档案信息")
    if body.mode not in ("paper", "answer", "both"):
        raise HTTPException(400, "mode 只能是 paper / answer / both")
    if body.levels:
        bad = [x for x in body.levels if not (isinstance(x, int) and 0 <= x <= 5)]
        if bad:
            raise HTTPException(400, "难度只有 0–5 这六档，收到的是 %s" % bad)
    if not (1 <= int(body.per_page) <= 12):
        raise HTTPException(400, "每页题数只能是 1–12")
    if not (0 <= int(body.blank_lines) <= 20):
        raise HTTPException(400, "留白行数只能是 0–20")
    ids = [i for i in (body.ids or []) if i]
    if not ids:
        raise HTTPException(400, "没有选题目")
    if len(ids) > 100:
        raise HTTPException(400, "一次最多导出 100 道题")
    qs = []
    for qid in ids:
        q = db.get_visible_question(qid)
        if q:
            qs.append(q)
    if not qs:
        raise HTTPException(404, "选中的题目都不存在或已下架")
    student = body.student or ""
    if not student and body.user_id:
        u = db.get_user(body.user_id)
        student = (u or {}).get("nickname") or ""
    try:
        pdf = export.build_pdf(qs, mode=body.mode, per_page=body.per_page,
                               blank_lines=body.blank_lines, levels=body.levels,
                               title=body.title, student=student)
    except Exception as e:
        raise HTTPException(500, "生成 PDF 失败：%s" % e)
    name = "练习卷.pdf" if body.mode == "paper" else ("答案卷.pdf" if body.mode == "answer" else "题卷+答案.pdf")
    from urllib.parse import quote
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition":
                             "attachment; filename=paper.pdf; filename*=UTF-8''%s" % quote(name)})
