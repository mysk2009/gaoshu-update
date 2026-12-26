# -*- coding: utf-8 -*-
"""题库 / 学习 / 档案 / 推荐 / 诊断 路由。"""
import threading
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app import auth, db, recommend, similar

router = APIRouter()
_diagnostic_submit_lock = threading.Lock()


def _public_question(q):
    """把库里的图片文件名转换为浏览器可直接访问的 URL；原字段全部保留。"""
    out = dict(q)
    if "images" in out:
        names = [str(x) for x in (out.get("images") or []) if str(x).strip()]
        out["images"] = ["/images/" + quote(name, safe="") for name in names]
        out["has_image"] = bool(names)
    return out


# ------------------------------------------------------------------ 题库
@router.get("/api/topics")
def get_topics():
    return db.topics()


@router.get("/api/exam-papers")
def get_exam_papers():
    papers = db.exam_papers()
    return {
        "items": papers,
        "total": len(papers),
        "question_total": sum(item["question_count"] for item in papers),
    }


@router.get("/api/exam-papers/questions")
def get_exam_paper_questions(year: int = Query(..., ge=1980, le=2100),
                             paper: str = Query(..., min_length=1)):
    items = db.exam_paper_questions(year, paper)
    if not items:
        raise HTTPException(404, "这套真题不存在或暂无可练题目")
    return {
        "year": year,
        "paper": paper,
        "title": f"{year} 年 · {paper}",
        "count": len(items),
        "items": items,
    }


@router.get("/api/questions")
def get_questions(
    kp: Optional[str] = None,
    chapter: Optional[str] = None,
    section: Optional[str] = None,
    level_min: Optional[int] = None,
    level_max: Optional[int] = None,
    source: Optional[str] = None,
    src: Optional[str] = None,
    type: Optional[str] = None,
    exam_year: Optional[int] = None,
    exam_type: Optional[str] = None,
    exam_org: Optional[str] = None,
    q: Optional[str] = None,
    sort: str = "created_at",
    user_id: Optional[int] = None,
    include_hidden: bool = False,
    page: int = 1,
    size: int = 20,
    authorization: Optional[str] = Header(None),
):
    page = max(1, int(page))
    size = max(1, min(100, int(size)))
    user_id = auth.scope_user(authorization, user_id)
    if sort == "my_wrong" and user_id is None:
        raise HTTPException(400, "按「我做错最多」排序需要先登录")
    if level_min is not None and level_max is not None and level_min > level_max:
        level_min, level_max = level_max, level_min
    items, total = db.list_questions(
        page=page, size=size, sort=sort, user_id=user_id, include_hidden=include_hidden,
        kp=kp, chapter=chapter, section=section,
        level_min=level_min, level_max=level_max, source=source, src=src, type=type,
        exam_year=exam_year, exam_type=exam_type, exam_org=exam_org, q=q)
    # page 超出实际页数时钳到最后一页：否则手改 URL 的 page=99999 会得到一个
    # 页面明明有 63 道题、列表却空白的界面（回显的 page 也会是个假页码）。
    if not items and page > 1 and total > 0:
        last = max(1, (total + size - 1) // size)
        if page > last:
            page = last
            items, total = db.list_questions(
                page=page, size=size, sort=sort, user_id=user_id, include_hidden=include_hidden,
                kp=kp, chapter=chapter, section=section,
                level_min=level_min, level_max=level_max, source=source, src=src,
                type=type, exam_year=exam_year, exam_type=exam_type,
                exam_org=exam_org, q=q)
    return {"items": [_public_question(q) for q in items],
            "total": total, "page": page, "size": size}


@router.get("/api/questions/{qid}")
def get_question(qid: str, user_id: Optional[int] = None,
                 authorization: Optional[str] = Header(None),
                 x_admin_token: Optional[str] = Header(None)):
    # 先不做过可见性过滤取原文：否则非 rendered 的题会在这里 404，
    # 下面「管理员/教师可看」的分支永远走不到（审核员读不到待审题详情）。
    q = db.get_question(qid)
    if not q:
        raise HTTPException(404, "题目不存在")
    if (q.get("deleted_at") or q["proof_state"] != "rendered"
            or not (q.get("kp_main") or "").strip()
            or not db.has_solution_steps(q)):
        # 未审核/已下架：只有管理员或教师能看（审核走 /api/admin/queue）
        try:
            auth.require_editor(authorization, x_admin_token)
        except HTTPException:
            raise HTTPException(404, "题目不存在或未上架")
    uid = auth.scope_user(authorization, user_id)
    out = _public_question(q)
    out["is_favorite"] = db.is_favorite(uid, qid) if uid is not None else False
    return out


@router.get("/api/questions/{qid}/similar")
def get_similar_questions(qid: str, limit: int = Query(0, ge=0, le=500)):
    result = similar.find_similar(qid, limit)
    if result is None:
        raise HTTPException(404, "题目不存在或未上架")
    return result


class HideIn(BaseModel):
    user_id: int


@router.post("/api/questions/{qid}/hide")
def hide(qid: str, body: HideIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    if not db.get_visible_question(qid):
        raise HTTPException(404, "题目不存在")
    changed = db.hide_question(body.user_id, qid)
    return {"hidden": True, "changed": changed,
            "message": "已折叠，可在设置里恢复" if changed else "这道题已经在折叠列表里"}


@router.post("/api/questions/{qid}/unhide")
def unhide(qid: str, body: HideIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    if not db.get_visible_question(qid):
        raise HTTPException(404, "题目不存在")
    changed = db.unhide_question(body.user_id, qid)
    return {"hidden": False, "changed": changed,
            "message": "已恢复显示" if changed else "这道题本来就没有折叠"}


class ReportIn(BaseModel):
    user_id: int
    note: Optional[str] = ""


@router.post("/api/questions/{qid}/report_kp")
def report_kp(qid: str, body: ReportIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    if not db.get_visible_question(qid):
        raise HTTPException(404, "题目不存在或还没上架")
    created = db.add_kp_report(qid, body.user_id, (body.note or "").strip()[:500])
    return {
        "ok": True,
        "duplicate": not created,
        "message": "已收到，会有人复核这道题的知识点" if created else "这道题你已经反馈过了",
    }


# ------------------------------------------------------------------ 学习
class AttemptIn(BaseModel):
    user_id: int
    question_id: str
    result: str
    error_type: Optional[str] = "none"
    seconds: Optional[int] = 0
    viewed_solution: Optional[bool] = False


@router.post("/api/attempts")
def post_attempt(body: AttemptIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    if body.result not in ("right", "wrong"):
        raise HTTPException(400, "result 只能是 right / wrong")
    errs = ("none", "不会", "算错", "看错题", "没时间")
    if (body.error_type or "none") not in errs:
        raise HTTPException(400, "错因只能是：不会 / 算错 / 看错题 / 没时间")
    if body.result == "wrong" and (body.error_type or "none") == "none":
        raise HTTPException(400, "做错了要选一个错因")
    q = db.get_visible_question(body.question_id)   # 未上架/无知识点的题不许作答（学生也看不到）
    if not q:
        raise HTTPException(404, "题目不存在或还没上架")
    secs = int(body.seconds or 0)
    if secs < 0 or secs > 86400:
        raise HTTPException(400, "seconds 必须在 0–86400 之间")
    out = db.add_attempt(body.user_id, body.question_id, body.result,
                         body.error_type or "none", secs, bool(body.viewed_solution))
    return {"ok": True, "mastery": out["mastery"], "kp": out["kp"],
            "attempt_id": out.get("attempt_id")}


class ViewedIn(BaseModel):
    user_id: int


@router.post("/api/attempts/{attempt_id}/viewed")
def mark_viewed(attempt_id: int, body: ViewedIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    if not db.set_attempt_viewed(attempt_id, body.user_id):
        raise HTTPException(404, "作答记录不存在")
    return {"ok": True}


@router.get("/api/me/attempts")
def my_attempts(authorization: Optional[str] = Header(None)):
    user_id = auth.user_id_from(authorization)
    if user_id is None:
        raise HTTPException(401, "请先登录")
    rows = db.attempts_of(user_id, limit=1000000)
    return {
        "items": [
            {
                "attempt_id": str(row["id"]),
                "qid": row["question_id"],
                "correct": 1 if row["result"] == "right" else 0,
                "use_sec": row["seconds"],
                "error_type": row.get("error_type") or "",
                "ts": row["created_at"],
                "source": row["source"],
            }
            for row in rows
        ]
    }


@router.get("/api/profile")
def get_profile(user_id: int = Query(...), authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, user_id)
    if not db.get_user(user_id):
        raise HTTPException(404, "用户不存在")
    p = db.profile(user_id)
    p["hidden"] = db.hidden_questions(user_id)
    p["summary"] = recommend.profile_summary(user_id)
    return p


class PracticeReasonItem(BaseModel):
    question_id: str
    why: str


class PracticeReasonsIn(BaseModel):
    user_id: int
    items: list[PracticeReasonItem] = Field(default_factory=list)


@router.post("/api/practice/reasons")
def post_practice_reasons(body: PracticeReasonsIn, authorization: Optional[str] = Header(None)):
    auth.require_self(authorization, body.user_id)
    items = [{"question_id": x.question_id, "why": x.why} for x in body.items[:50]]
    if any(not db.get_visible_question(x["question_id"]) for x in items):
        raise HTTPException(400, "推荐理由里包含不存在或不可见的题")
    return {"ok": True, "saved": db.save_practice_reasons(body.user_id, items)}


@router.get("/api/recommend")
def get_recommend(user_id: Optional[str] = None, n: int = 8,
                  types: str = "", levels: str = "", source_kw: str = "", order: str = "",
                  authorization: Optional[str] = Header(None)):
    user_id = auth.scope_user(authorization, user_id, strict_claim=True)
    type_list = [t.strip() for t in (types or "").split(",") if t.strip()]
    level_list = [int(x) for x in (levels or "").split(",") if x.strip().isdigit()]
    plan = recommend.practice_plan(user_id, n, types=type_list or None,
                                   levels=level_list or None,
                                   source_kw=(source_kw or "").strip() or None,
                                   order=(order or "").strip())
    return plan


@router.get("/api/diagnostic")
def get_diagnostic(user_id: Optional[str] = None,
                   authorization: Optional[str] = Header(None)):
    user_id = auth.scope_user(authorization, user_id, strict_claim=True)
    qs = recommend.diagnostic_ids(user_id)
    items = []
    for q in qs:
        d = _public_question(q)
        d.pop("solution", None)
        items.append(d)
    out = {"items": items, "available": len(items)}
    if len(items) < 12:
        out["shortfall"] = True
    return out


class DiagItem(BaseModel):
    question_id: str
    result: str   # right / wrong，别的值按错算，但先挡掉


class DiagIn(BaseModel):
    user_id: int
    answers: list[DiagItem] = Field(default_factory=list)


@router.post("/api/diagnostic/submit")
def post_diagnostic(
    body: DiagIn,
    force: bool = Query(False),
    authorization: Optional[str] = Header(None),
    x_admin_token: Optional[str] = Header(None),
):
    auth.require_self(authorization, body.user_id)
    if force and not auth.is_admin(x_admin_token):
        raise HTTPException(403, "只有管理员可以强制重测")
    if not body.answers:
        raise HTTPException(400, "诊断答案不能为空")
    bad = [a.result for a in body.answers if a.result not in ("right", "wrong")]
    if bad:
        raise HTTPException(400, "诊断答案只能是 right / wrong")
    deduped = {}
    duplicate_count = 0
    for answer in body.answers:
        if answer.question_id in deduped:
            duplicate_count += 1
        deduped[answer.question_id] = answer.model_dump()

    ignored = [qid for qid in deduped if not db.get_visible_question(qid)]
    accepted = [answer for qid, answer in deduped.items() if qid not in ignored]
    if not accepted:
        return {
            "topics": [],
            "accepted": 0,
            "duplicates_ignored": duplicate_count,
            "ignored": ignored,
        }

    with _diagnostic_submit_lock:
        if not force and not db.claim_diagnostic_submission(body.user_id):
            raise HTTPException(400, "诊断卷已经做过，如需重测请联系管理员")
        topics = recommend.apply_diagnostic(body.user_id, accepted)
        if force:
            db.mark_diagnostic_submitted(body.user_id)
    return {
        "topics": topics,
        "accepted": len(accepted),
        "duplicates_ignored": duplicate_count,
        "ignored": ignored,
    }
