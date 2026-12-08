# -*- coding: utf-8 -*-
"""AI 路由：全部需要使用者自己的 Key（三个请求头），无 Key 一律降级不报错。"""
import io
import json
import re
import zipfile
from datetime import datetime
from typing import Optional
from xml.etree import ElementTree

from fastapi import APIRouter, File, Header, HTTPException, UploadFile
from pydantic import BaseModel

from app import ai, auth, db, recommend
from app.routes_cloud_admin import (
    REVIEW_ERROR_LABELS,
    _load_review,
    _review_owned_class,
)

router = APIRouter()


def _key(x_llm_key, x_llm_base, x_llm_model):
    return (x_llm_key or "").strip(), (x_llm_base or "").strip() or None, (x_llm_model or "").strip() or None


class ExplainIn(BaseModel):
    question_id: str
    hint_level: int = 1
    web: bool = False
    thinking: bool = False


@router.post("/api/ai/explain")
def ai_explain(body: ExplainIn, x_llm_key: Optional[str] = Header(None),
               x_llm_base: Optional[str] = Header(None), x_llm_model: Optional[str] = Header(None)):
    q = db.get_visible_question(body.question_id)
    if not q:
        raise HTTPException(404, "题目不存在")
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    return ai.explain(
        q,
        body.hint_level,
        key,
        base,
        model,
        web=body.web,
        thinking=body.thinking,
    )


class MultiSolutionIn(BaseModel):
    question_id: str
    count: int = 2
    web: bool = False
    thinking: bool = False


@router.post("/api/ai/multi_solution")
def ai_multi_solution(body: MultiSolutionIn, x_llm_key: Optional[str] = Header(None),
                      x_llm_base: Optional[str] = Header(None),
                      x_llm_model: Optional[str] = Header(None)):
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    q = db.get_question(body.question_id)
    if not q:
        raise HTTPException(404, "题目不存在")
    return ai.multi_solution(
        q,
        count=body.count,
        key=key,
        base=base,
        model=model,
        web=body.web,
        thinking=body.thinking,
    )


class SaveMultiSolutionIn(BaseModel):
    question_id: str
    solutions: list = []


@router.post("/api/ai/save_multi_solution")
def ai_save_multi_solution(body: SaveMultiSolutionIn,
                           authorization: Optional[str] = Header(None),
                           x_admin_token: Optional[str] = Header(None)):
    who = auth.require_editor(authorization, x_admin_token)
    q = db.get_question(body.question_id)
    if not q:
        raise HTTPException(404, "题目不存在")
    existing = list(q.get("solution") or [])
    used_methods = set()
    max_no = 1
    for line in existing:
        m = re.match(r"^【解法(\d+)·(.+?)】$", str(line).strip())
        if m:
            max_no = max(max_no, int(m.group(1)))
            used_methods.add(m.group(2))
    added = []
    next_no = max_no + 1
    skipped = []
    for item in body.solutions or []:
        method = str((item or {}).get("method") or "").strip()[:20] or "另解"
        steps = [str(s).strip() for s in ((item or {}).get("steps") or []) if str(s).strip()]
        if not steps:
            continue
        if method in used_methods:
            skipped.append(method)
            continue
        used_methods.add(method)
        added.append("【解法%d·%s】" % (next_no, method))
        next_no += 1
        added.extend(steps)
    if not added:
        if skipped:
            return {
                "ok": True,
                "solution_steps": len(existing),
                "skipped_methods": skipped,
                "out": q,
            }
        raise HTTPException(400, "没有可保存的解法")
    out = db.update_question(body.question_id, {"solution": existing + added},
                             actor=who["actor"], role=who["role"])
    return {
        "ok": True,
        "solution_steps": len(existing) + len(added),
        "skipped_methods": skipped,
        "out": out,
    }


class Msg(BaseModel):
    role: str
    content: str


class FollowIn(BaseModel):
    question_id: str
    history: list[Msg] = []
    question: str = ""
    web: bool = False
    thinking: bool = False


class ChatMsg(BaseModel):
    role: str
    content: str
    images: list[str] = []


class ChatIn(BaseModel):
    messages: list[ChatMsg] = []
    prompt: Optional[str] = None
    web: bool = False
    thinking: bool = False


DOCUMENT_TEXT_LIMIT = 20000
DOCUMENT_UPLOAD_LIMIT = 25 * 1024 * 1024


def _document_text(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def _pdf_text(data):
    try:
        import pymupdf
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "当前版本缺少 PDF 文本提取组件") from exc
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise HTTPException(400, "PDF 文件无法读取或已经损坏") from exc
    parts = []
    try:
        for page in document:
            parts.append(page.get_text("text") or "")
            if sum(len(part) for part in parts) >= DOCUMENT_TEXT_LIMIT * 2:
                break
    finally:
        document.close()
    return "\n".join(parts)


def _docx_text(data):
    """不新增依赖，从 DOCX 的 OOXML 中读取正文文本。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            xml_data = package.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile, OSError) as exc:
        raise HTTPException(
            400,
            "暂不支持这个 docx 文件（无法读取正文文本）",
        ) from exc
    try:
        root = ElementTree.fromstring(xml_data)
    except ElementTree.ParseError as exc:
        raise HTTPException(
            400,
            "暂不支持这个 docx 文件（正文格式无法解析）",
        ) from exc
    paragraphs = []
    for paragraph in root.iter():
        if not str(paragraph.tag).endswith("}p"):
            continue
        chunks = []
        for node in paragraph.iter():
            tag = str(node.tag)
            if tag.endswith("}t") and node.text:
                chunks.append(node.text)
            elif tag.endswith("}tab"):
                chunks.append("\t")
            elif tag.endswith("}br"):
                chunks.append("\n")
        line = "".join(chunks).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def _text_file(data):
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(400, "文本文件编码无法识别，请转成 UTF-8 后再试")


@router.post("/api/ai/extract_document")
async def ai_extract_document(file: UploadFile = File(...)):
    """在内存中提取文档文字；文件不写入本机磁盘。"""
    filename = str(file.filename or "").strip()
    suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if suffix not in {".pdf", ".docx", ".txt", ".md"}:
        raise HTTPException(400, "只支持 PDF、DOCX、TXT 和 Markdown 文档")
    data = await file.read(DOCUMENT_UPLOAD_LIMIT + 1)
    await file.close()
    if len(data) > DOCUMENT_UPLOAD_LIMIT:
        raise HTTPException(400, "文档超过 25 MB，请先拆分后再上传")
    if not data:
        raise HTTPException(400, "文档是空的")
    if suffix == ".pdf":
        text = _pdf_text(data)
    elif suffix == ".docx":
        text = _docx_text(data)
    else:
        text = _text_file(data)
    text = _document_text(text)
    if not text:
        if suffix == ".pdf":
            raise HTTPException(
                400,
                "这个 PDF 没有可提取的文字。扫描版 PDF 请把页面截图作为图片发送。",
            )
        raise HTTPException(400, "没有从文档里读到文字")
    original_chars = len(text)
    return {
        "ok": True,
        "name": filename,
        "text": text[:DOCUMENT_TEXT_LIMIT],
        "chars": min(original_chars, DOCUMENT_TEXT_LIMIT),
        "original_chars": original_chars,
        "truncated": original_chars > DOCUMENT_TEXT_LIMIT,
    }


@router.post("/api/ai/chat")
def ai_chat(body: ChatIn, x_llm_key: Optional[str] = Header(None),
            x_llm_base: Optional[str] = Header(None),
            x_llm_model: Optional[str] = Header(None)):
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    try:
        return ai.chat(
            [message.model_dump() for message in body.messages],
            prompt=body.prompt,
            key=key,
            base=base,
            model=model,
            web=body.web,
            thinking=body.thinking,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.post("/api/ai/followup")
def ai_followup(body: FollowIn, x_llm_key: Optional[str] = Header(None),
                x_llm_base: Optional[str] = Header(None), x_llm_model: Optional[str] = Header(None)):
    q = db.get_visible_question(body.question_id)
    if not q:
        raise HTTPException(404, "题目不存在")
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    hist = [m.model_dump() for m in body.history]
    return ai.followup(
        q,
        hist,
        body.question,
        key,
        base,
        model,
        web=body.web,
        thinking=body.thinking,
    )


class RecommendIn(BaseModel):
    candidates: list = []
    profile_summary: dict = {}
    want: int = 8
    mode: str = "profile"
    plan: str = ""
    request: str = ""


@router.post("/api/ai/recommend")
def ai_recommend(body: RecommendIn, x_llm_key: Optional[str] = Header(None),
                 x_llm_base: Optional[str] = Header(None), x_llm_model: Optional[str] = Header(None)):
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    # 让 AI 挑满学生要的道数（最多 30）；规则只在 AI 没挑够时兜底，不再是「AI 挑 8 道 + 规则补一堆」
    want = max(1, min(30, int(body.want or 8)))
    out = ai.pick(body.candidates, body.profile_summary, key, base, model, want=want,
                  mode=body.mode, plan=body.plan, request=body.request)
    # 双保险：AI 挑出来的必须真的在候选集里
    ids = {c.get("id") for c in body.candidates}
    out["picked"] = [p for p in out.get("picked", []) if p.get("id") in ids]
    return out


class ExamPaperIn(BaseModel):
    request: str
    time_budget_minutes: Optional[int] = None


@router.post("/api/ai/exam-paper")
def ai_exam_paper(body: ExamPaperIn, x_llm_key: Optional[str] = Header(None),
                  x_llm_base: Optional[str] = Header(None),
                  x_llm_model: Optional[str] = Header(None)):
    """Parse a natural-language request with AI, then let AI select the actual paper."""
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    try:
        criteria = ai.parse_exam_paper_request(
            body.request,
            body.time_budget_minutes,
            key,
            base,
            model,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc

    candidates = db.exam_candidates(
        years=criteria.get("years"),
        sources=criteria.get("sources"),
        types=criteria.get("types"),
        limit=300,
    )
    try:
        return ai.assemble_exam_paper(
            candidates,
            criteria,
            key,
            base,
            model,
        )
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


class ProfileIn(BaseModel):
    user_id: Optional[int] = None
    profile_summary: Optional[dict] = None


@router.post("/api/ai/profile_text")
def ai_profile_text(body: ProfileIn, x_llm_key: Optional[str] = Header(None),
                    x_llm_base: Optional[str] = Header(None), x_llm_model: Optional[str] = Header(None),
                    authorization: Optional[str] = Header(None)):
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    if body.user_id is None:
        # 匿名请求不得借 profile_summary 夹带或读取任何个人数据。
        summary = {}
    else:
        auth.require_self(authorization, body.user_id)
        summary = recommend.profile_summary(body.user_id)
    return ai.profile_text(summary, key, base, model)


class VariantIn(BaseModel):
    qid: Optional[str] = None
    question_id: Optional[str] = None
    n: Optional[int] = None


def _is_teacher_request(authorization):
    try:
        auth.require_teacher(authorization)
        return True
    except HTTPException:
        return False


def _variant_response_for_identity(result, is_teacher):
    _ = is_teacher
    out = dict(result or {})
    out.setdefault("items", [])
    out.setdefault("count", 0)
    out.setdefault("stem", "")
    out.setdefault("answer", "")
    out.setdefault("solution", [])
    out.setdefault("level", None)
    out.setdefault("kp_main", None)
    out.setdefault("fallback", False)
    out.setdefault("generated_total", 0)
    out.setdefault("dropped", 0)
    out.setdefault("repaired", 0)
    out.setdefault("calls_used", 0)
    items = [
        item
        for item in (out.get("items") or [])
        if isinstance(item, dict)
        and item.get("verify_status") in {
            "ok",
            "corrected",
            "ok_unproven",
            "repaired",
        }
        and (
            (item.get("verify_checks") or {}).get("numeric") == "pass"
            or (
                (item.get("verify_checks") or {}).get("numeric") == "skip"
                and (item.get("verify_checks") or {}).get("double") == "consistent"
            )
        )
    ]
    out["items"] = items
    out["count"] = len(items)
    out["filtered_out"] = 0
    out["verified_count"] = sum(
        item.get("verify_status") == "ok" for item in items
    )
    out["corrected_count"] = sum(
        item.get("verify_status") == "corrected" for item in items
    )
    out["ok_unproven_count"] = sum(
        item.get("verify_status") == "ok_unproven" for item in items
    )
    out["repaired"] = sum(
        item.get("verify_status") == "repaired" for item in items
    )
    out["unverified_count"] = 0
    summary = dict(out.get("verify_summary") or {})
    summary.update({
        "total": len(items),
        "ok": out["verified_count"],
        "corrected": out["corrected_count"],
        "repaired": out["repaired"],
        "dropped": max(
            int(out.get("dropped") or 0),
            int(summary.get("dropped") or 0),
        ),
        "repair_calls": max(0, int(summary.get("repair_calls") or 0)),
        "rounds_used": max(0, int(summary.get("rounds_used") or 0)),
        "short_of_target": bool(summary.get("short_of_target")),
    })
    out["verify_summary"] = summary
    out["calls_used"] = max(0, int(out.get("calls_used") or 0))
    if items:
        first = items[0]
        out["stem"] = first.get("stem", "")
        out["answer"] = first.get("answer", "")
        out["solution"] = first.get("solution", [])
        out["level"] = first.get("level", out.get("level"))
    elif not out.get("fallback"):
        out["stem"] = ""
        out["answer"] = ""
        out["solution"] = []
        out["empty_reason"] = out.get("empty_reason") or (
            "这次没有生成出同时通过程序验算与 AI 核验的题，请再点一次试试"
        )
    return out


class PingIn(BaseModel):
    key: Optional[str] = None
    base: Optional[str] = None
    model: Optional[str] = None


@router.post("/api/ai/thinking_capability")
def ai_thinking_capability(x_llm_key: Optional[str] = Header(None),
                           x_llm_base: Optional[str] = Header(None),
                           x_llm_model: Optional[str] = Header(None)):
    """前端开关加载前做最小真实探测，不支持时可直接置灰。"""
    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    return ai.thinking_capability(key, base, model)


@router.post("/api/ai/ping")
def ai_ping(body: PingIn, x_llm_key: Optional[str] = Header(None),
            x_llm_base: Optional[str] = Header(None), x_llm_model: Optional[str] = Header(None)):
    """测试连接：真发一次最小请求，不许假装成功。"""
    key = (x_llm_key or "").strip()   # 契约 §5.3：Key 只走请求头，不承认请求体
    base = (body.base or x_llm_base or "").strip() or None
    model = (body.model or x_llm_model or "").strip() or None
    if not key:
        return {"ok": False, "message": "还没填 Key"}
    try:
        text = ai._post_chat([{"role": "user", "content": "回复 OK 两个字母即可"}],
                             key, base, model, timeout=20)
        return {"ok": True, "message": "连接正常，模型回了：%s" % (text or "")[:40]}
    except Exception as e:
        return {"ok": False, "message": ai._err(e)}


class ReviewAnalysisIn(BaseModel):
    class_code: str
    force: int = 0
    web: bool = False
    thinking: bool = False


def _analysis_time():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_rate(value):
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _rate_text(value):
    return f"{_safe_rate(value) * 100:.1f}%"


def _safe_int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _type_text(value):
    raw = str(value or "").strip()
    return {
        "single": "选择题",
        "blank": "填空题",
        "calc": "计算题",
        "proof": "证明题",
    }.get(raw, raw or "未标注")


def _review_question_progress(item):
    wrong = _safe_int(item.get("wrong_devices"))
    devices = _safe_int(item.get("devices"))
    return f"错误率 {_rate_text(item.get('wrong_rate'))}（{wrong}/{devices} 人错）"


def _review_error_summary(items):
    counts = {}
    for item in items:
        values = item.get("error_types")
        if not isinstance(values, dict):
            continue
        for name, count in values.items():
            try:
                counts[str(name)] = counts.get(str(name), 0) + int(count or 0)
            except (TypeError, ValueError):
                continue
    ordered = sorted(counts.items(), key=lambda entry: entry[1], reverse=True)
    return "、".join(
        f"{REVIEW_ERROR_LABELS.get(name, name)} {count} 人"
        for name, count in ordered
    )


def _enrich_review_list(review_list):
    enriched = []
    try:
        kp_meta = db.load_kps()
    except Exception:
        kp_meta = {}
    for raw in review_list or []:
        if not isinstance(raw, dict) or not raw.get("qid"):
            continue
        item = dict(raw)
        qid = str(item["qid"])
        item["qid"] = qid
        question = {}
        try:
            question = db.get_question(qid) or {}
        except Exception:
            question = {}
        item["kp_main"] = str(question.get("kp_main") or "")
        item["level"] = question.get("level")
        item["type"] = str(question.get("type") or "")
        meta = kp_meta.get(item["kp_main"]) if isinstance(kp_meta, dict) else {}
        item["chapter"] = str(
            question.get("chapter")
            or (meta.get("chapter") if isinstance(meta, dict) else "")
            or ""
        )
        enriched.append(item)
    return enriched


def _review_payload(source, fetched_at, note=""):
    return {
        "ok": True,
        "source": source,
        "fetched_at": fetched_at,
        "summary": "",
        "common_questions": [],
        "weak_points": [],
        "plan": [],
        "advice": [],
        "note": note,
    }


def _rule_review_analysis(items, fetched_at, note):
    ordered = sorted(
        items,
        key=lambda item: (
            _safe_rate(item.get("wrong_rate")),
            _safe_int(item.get("wrong_devices")),
        ),
        reverse=True,
    )
    priority = ordered[:5]
    plan = []
    common_questions = []
    for index, item in enumerate(priority, start=1):
        why = item.get("reason") or _review_question_progress(item)
        entry = {"order": index, "qid": item["qid"], "why": str(why)}
        plan.append(entry)
        common_questions.append({"qid": item["qid"], "why": str(why)})

    grouped = {}
    for item in priority:
        kp = str(item.get("kp_main") or "").strip()
        if kp:
            grouped.setdefault(kp, []).append(item)

    weak_points = []
    for kp, rows in sorted(
        grouped.items(),
        key=lambda entry: (
            len(entry[1]),
            sum(_safe_rate(item.get("wrong_rate")) for item in entry[1]),
        ),
        reverse=True,
    ):
        evidence = [
            f"{len(rows)} 道题",
            f"合计 {sum(_safe_int(item.get('wrong_devices')) for item in rows)} 人次错",
        ]
        if len(rows) >= 2:
            evidence.append(f"同一知识点集中错 {len(rows)} 道")
        error_summary = _review_error_summary(rows)
        if error_summary:
            evidence.append(f"错因分布：{error_summary}")
        weak_points.append({"kp": kp, "evidence": "，".join(evidence)})

    if grouped:
        top_kps = "、".join(list(grouped)[:2])
        summary = f"这批题主要集中在「{top_kps}」，先处理错误率最高的 {len(priority)} 道题。"
    else:
        summary = f"这批题有 {len(priority)} 道错误率偏高，建议按错误率顺序集中讲评。"
    return {
        **_review_payload("rule", fetched_at, note),
        "summary": summary,
        "common_questions": common_questions,
        "weak_points": weak_points,
        "plan": plan,
        "advice": ["先讲全错的题", "留 10 分钟让错的人重做"],
    }


def _review_prompt(items):
    brief = [
        {
            "qid": item["qid"],
            "wrong_devices": item.get("wrong_devices"),
            "devices": item.get("devices"),
            "wrong_rate": item.get("wrong_rate"),
            "class_wrong_rate_text": _rate_text(item.get("wrong_rate")),
            "avg_use_sec": item.get("avg_use_sec"),
            "error_types": item.get("error_types") or {},
            "error_distribution": _review_error_summary([item]),
            "reason": item.get("reason") or "",
            "kp_main": item.get("kp_main") or "",
            "level": item.get("level"),
            "type": _type_text(item.get("type")),
            "chapter": item.get("chapter") or "",
        }
        for item in items
    ]
    return (
        "你是教研组同事。只分析下面这一批错题的共性、共性弱点和讲评策略，"
        "不要逐题讲解解析。必须先诊断再给方案：summary、common_questions.why、"
        "weak_points.evidence 和 plan.why 都要引用给定数据中的具体人数、错误率、"
        "平均用时或错因分布，例如「3 人错、2 人卡在计算」，禁止空泛表述。"
        "可以结合同章已学知识点联想可能的薄弱环节或前置知识，但必须明确这是基于数据的推断，"
        "不得编造没有给出的学情。只输出一个裸 JSON 对象，不要 Markdown 代码块或额外文字。\n"
        "JSON 格式必须为：\n"
        '{"summary":"一句话结论（这批错题的共性是什么）",'
        '"common_questions":[{"qid":"GS1-xx-xxxx","why":"这题为什么该讲"}],'
        '"weak_points":[{"kp":"知识点名","evidence":"多少人错、错因分布"}],'
        '"plan":[{"order":1,"qid":"GS1-xx-xxxx","why":"先讲它的理由"}],'
        '"advice":["给老师的可执行建议，2-4 条"]}\n'
        "硬性要求：只能使用给定数据里的题号，禁止编造 qid；输出字段必须且只能是 "
        "summary、common_questions、weak_points、plan、advice；"
        "不要出现学生姓名，只能用统计数字；用中文，语气像教研组同事给建议，不要客套话。\n"
        "给定错题数据：\n"
        + json.dumps(brief, ensure_ascii=False)
    )


def _validated_ai_review(text, items, fetched_at):
    obj = ai._json_block(text)
    if not isinstance(obj, dict):
        raise ValueError("模型输出不是 JSON 对象")
    allowed = {item["qid"] for item in items}

    common_questions = []
    seen_common = set()
    for raw in obj.get("common_questions") or []:
        if not isinstance(raw, dict):
            continue
        qid = str(raw.get("qid") or "")
        if qid not in allowed or qid in seen_common:
            continue
        seen_common.add(qid)
        common_questions.append({"qid": qid, "why": str(raw.get("why") or "")[:300]})

    weak_points = []
    for raw in obj.get("weak_points") or []:
        if not isinstance(raw, dict):
            continue
        kp = str(raw.get("kp") or "").strip()
        if not kp:
            continue
        weak_points.append({
            "kp": kp[:120],
            "evidence": str(raw.get("evidence") or "")[:500],
        })

    plan = []
    seen_plan = set()
    for raw in obj.get("plan") or []:
        if not isinstance(raw, dict):
            continue
        qid = str(raw.get("qid") or "")
        if qid not in allowed or qid in seen_plan:
            continue
        seen_plan.add(qid)
        try:
            order = int(raw.get("order"))
        except (TypeError, ValueError):
            order = len(plan) + 1
        plan.append({"order": order, "qid": qid, "why": str(raw.get("why") or "")[:300]})
    plan.sort(key=lambda entry: (entry["order"], entry["qid"]))

    raw_advice = obj.get("advice") or []
    if isinstance(raw_advice, str):
        raw_advice = [raw_advice]
    advice = [
        str(value).strip()[:300]
        for value in raw_advice
        if str(value).strip()
    ][:4]

    return {
        **_review_payload("ai", fetched_at),
        "summary": str(obj.get("summary") or "").strip()[:500],
        "common_questions": common_questions,
        "weak_points": weak_points,
        "plan": plan,
        "advice": advice,
    }


class ReviewQuestionIn(BaseModel):
    class_code: str
    qid: str
    force: int = 0
    web: bool = False
    thinking: bool = False


class FollowupMsg(BaseModel):
    role: str
    content: str


class ReviewFollowupIn(BaseModel):
    class_code: str
    question: str
    history: list[FollowupMsg] = []
    analysis: Optional[str] = None
    web: bool = False
    thinking: bool = False


def _review_question_stats(item):
    item = item if isinstance(item, dict) else {}
    wrong = _safe_int(item.get("wrong_devices"))
    devices = _safe_int(item.get("devices"))
    raw_rate = item.get("wrong_rate")
    if raw_rate is None and devices:
        raw_rate = wrong / devices
    return {
        "wrong_devices": wrong,
        "devices": devices,
        "wrong_rate": _safe_rate(raw_rate),
        "avg_use_sec": _safe_int(item.get("avg_use_sec")),
        "error_types": item.get("error_types") if isinstance(item.get("error_types"), dict) else {},
    }


def _rule_review_question(qid, item, note):
    stats = _review_question_stats(item)
    rate = f"{stats['wrong_rate'] * 100:.1f}"
    error_summary = _review_error_summary([stats])
    why = (
        [f"错因分布：{error_summary}"]
        if error_summary
        else ["多数人没标错因，建议课上先问一句他们卡在哪"]
    )
    return {
        "ok": True,
        "source": "rule",
        "qid": qid,
        "summary": (
            f"这道题 {stats['wrong_devices']}/{stats['devices']} 人做错，"
            f"错误率 {rate}%，平均用时 {stats['avg_use_sec']} 秒"
        ),
        "why_students_miss": why,
        "how_to_teach": [
            "先让学生复述这道题到底在考什么，以及已知条件有哪些。",
            "围绕这道题的关键步骤逐步讲清判断依据，不要直接报答案。",
            "讲完后让学生合上解析，自己把这道题完整重做一遍。",
        ],
        "pitfalls": ["注意题干条件和适用范围，避免套错公式或漏看限制。"],
        "ask_students": ["你刚才卡在哪一步？是没看出方法，还是算到一半卡住了？"],
        "note": note,
    }


def _validated_review_question(text, qid):
    obj = ai._json_block(text)
    if isinstance(obj, dict) and isinstance(obj.get("data"), dict):
        obj = obj["data"]
    if not isinstance(obj, dict):
        raise ValueError("模型输出不是 JSON 对象")

    def text_value(name):
        value = obj.get(name)
        return value.strip()[:1000] if isinstance(value, str) else ""

    def list_value(name, limit):
        value = obj.get(name)
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        return [
            str(item).strip()[:800]
            for item in value
            if str(item).strip()
        ][:limit]

    return {
        "ok": True,
        "source": "ai",
        "qid": qid,
        "summary": text_value("summary"),
        "why_students_miss": list_value("why_students_miss", 3),
        "how_to_teach": list_value("how_to_teach", 5),
        "pitfalls": list_value("pitfalls", 3),
        "ask_students": list_value("ask_students", 3),
        "note": "",
    }


def _review_question_prompt(question, item):
    stats = _review_question_stats(item)
    source = {
        "qid": question.get("id"),
        "stem": question.get("stem") or "",
        "options": question.get("options") or [],
        "answer": question.get("answer") or "",
        "solution": question.get("solution") or [],
        "kp_main": question.get("kp_main") or "",
        "level": question.get("level"),
        "type": _type_text(question.get("type")),
        "chapter": question.get("chapter") or item.get("chapter") or "",
        "class_stats": {
            **stats,
            "class_wrong_rate_text": _rate_text(stats["wrong_rate"]),
            "error_distribution": _review_error_summary([stats]),
        },
    }
    return (
        "你是教研组同事。请只分析下面这一道题，不要扩散到别的题。"
        "先诊断再给方案，summary 必须引用具体班级数据，例如「3 人错、2 人卡在计算」；"
        "why_students_miss 要结合错误率、错因分布和平均用时，必要时指出可能缺失的同章前置知识。"
        "允许联想这题与同章已学知识点的关系，但只能作为基于数据的推断，"
        "不要复述解析原文。"
        "只能使用题目数据中明确给出的条件，不许编造题目里没有的条件。"
        "how_to_teach 必须给出两种不同讲法：讲法一从定义或原理出发，"
        "讲法二从图像、特例或反例出发；其余条目可用于板书和课堂检查。"
        "所有数学式都用 $...$，不要输出双美元公式定界符、全角乘号星、竖排公式或下划线填空。"
        "用中文，教研口吻，不说客套话。只输出一个裸 JSON 对象，"
        "不要 Markdown 代码块或额外文字。\n"
        "JSON 格式必须为：\n"
        '{"summary":"一句话：考什么、全班卡在哪，并引用具体数据",'
        '"why_students_miss":["结合具体数据说明原因，2-3 条"],'
        '"how_to_teach":["讲法一（从定义/原理）：...","讲法二（从图像/特例）：...",'
        '"课堂检查：..."],'
        '"pitfalls":["易错点/陷阱，1-3 条"],'
        '"ask_students":["课上可以问学生的问题，1-3 条"]}\n'
        "输出字段必须且只能是 summary、why_students_miss、how_to_teach、pitfalls、ask_students。\n"
        "题目与班级统计：\n" + json.dumps(source, ensure_ascii=False)
    )


@router.post("/api/ai/review_question")
def ai_review_question(
    body: ReviewQuestionIn,
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    local_class_code, cloud_code, cloud_secret = _review_owned_class(
        authorization,
        body.class_code,
    )
    qid = body.qid.strip()
    review = _load_review(local_class_code, cloud_code, cloud_secret)
    item = next(
        (
            row
            for row in review.get("review_list") or []
            if isinstance(row, dict) and str(row.get("qid") or "") == qid
        ),
        None,
    )
    if item is None and not body.force:
        raise HTTPException(404, "讲评清单里没有这道题")

    question = db.get_question(qid)
    if not question:
        raise HTTPException(404, "题目不存在")

    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        return _rule_review_question(qid, item, "未填 Key，下面是规则建议")

    try:
        text = ai._post_chat(
            [
                {
                    "role": "system",
                    "content": ai.system_prompt(
                        "你只分析老师指定的这一道题，只输出合法 JSON，"
                        "只使用题目给出的条件，先引用具体数据诊断，再给两种不同讲法。"
                    ),
                },
                {"role": "user", "content": _review_question_prompt(question, item)},
            ],
            key,
            base,
            model,
            json_mode=True,
            web=body.web,
            capability="、".join(filter(None, [
                "联网" if body.web else "",
                "深度思考" if body.thinking else "",
            ])),
            thinking=body.thinking,
        )
    except Exception as exc:
        return _rule_review_question(
            qid,
            item,
            "AI 调用失败，下面是规则建议：" + ai._err(exc, key),
        )

    try:
        return _validated_review_question(text, qid)
    except Exception as exc:
        return _rule_review_question(
            qid,
            item,
            "AI 返回格式无法解析，下面是规则建议：" + ai._err(exc, key),
        )


def _review_followup_failure(note):
    return {
        "ok": True,
        "answer": "未配置 AI Key，无法追问。到设置页填 Key 后再问。",
        "source": "rule",
        "note": note,
    }


@router.post("/api/ai/review_followup")
def ai_review_followup(
    body: ReviewFollowupIn,
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    local_class_code, cloud_code, cloud_secret = _review_owned_class(
        authorization,
        body.class_code,
    )
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "问题不能为空")

    # 把班级错题清单一起交给模型：否则它会说「你没贴题目」，
    # 老师还得自己把题号知识点复制过去，等于没做成产品。
    lesson_context = ""
    try:
        review = _load_review(local_class_code, cloud_code, cloud_secret)
        rows = _enrich_review_list(review.get("review_list"))
        lines = []
        for row in rows[:8]:
            stats = _review_question_stats(row)
            error_summary = _review_error_summary([stats]) or "未标错因"
            line = (
                f"- {row.get('qid')}｜知识点：{row.get('kp_main') or '未标注'}"
                f"｜难度：{row.get('level') or '未标注'}｜题型：{_type_text(row.get('type'))}"
                f"｜班级错误率 {_rate_text(stats['wrong_rate'])}"
                f"（{stats['wrong_devices']}/{stats['devices']} 人错）"
                f"｜平均用时 {stats['avg_use_sec'] or '-'} 秒｜错因：{error_summary}"
            )
            # 前 3 道附题干，否则模型会说「你没给我题干」，追问就答不到点上
            if len(lines) < 3:
                try:
                    stem = str((db.get_question(str(row.get("qid"))) or {}).get("stem") or "")
                except Exception:
                    stem = ""
                if stem:
                    line += f"｜题干（截断）：{stem[:280]}"
            lines.append(line)
        if lines:
            lesson_context = "本班讲评清单（按错误率排序）：\n" + "\n".join(lines)
    except Exception:
        lesson_context = ""

    background = str(body.analysis or "").strip()[:2000]
    messages = [{
        "role": "system",
        "content": ai.system_prompt(
            f"你是帮老师备课的教研助手。当前班级 {local_class_code}。"
            "先引用具体题号、人数、错误率、错因或用时做出诊断，再给可执行方案；"
            "可以联想同章已学知识点和可能缺失的前置知识，但要明确是基于数据的推断。"
            "回答要短、具体、中文、不客套；不知道就说不知道，不要编造题目条件。\n"
            "必须利用 history 保持多轮记忆，但不得重复上一次 assistant 回答的原话；"
            "本轮只补充新信息或针对新问题作答。\n"
            "老师用「这题」但没指明是哪道时，按清单里错误率最高的那道回答，"
            "并在开头一句话说明你按哪道题讲。\n"
            f"{lesson_context}\n"
            f"上一次分析结论：{background}"
        ),
    }]
    for message in body.history[-8:]:
        content = str(message.content or "")[:2000]
        if not content:
            continue
        messages.append({
            "role": "assistant" if message.role == "assistant" else "user",
            "content": content,
        })
    messages.append({"role": "user", "content": question})

    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        return _review_followup_failure("未填 Key")
    try:
        answer = ai._post_chat(
            messages,
            key,
            base,
            model,
            web=body.web,
            capability="、".join(filter(None, [
                "联网" if body.web else "",
                "深度思考" if body.thinking else "",
            ])),
            thinking=body.thinking,
        ).strip()
        if not answer:
            raise RuntimeError("模型返回空内容")
    except Exception as exc:
        return _review_followup_failure("AI 调用失败：" + ai._err(exc, key))
    return {"ok": True, "answer": answer, "source": "ai"}


@router.post("/api/ai/review_analysis")
def ai_review_analysis(
    body: ReviewAnalysisIn,
    x_llm_key: Optional[str] = Header(None),
    x_llm_base: Optional[str] = Header(None),
    x_llm_model: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
):
    local_class_code, cloud_code, cloud_secret = _review_owned_class(
        authorization,
        body.class_code,
    )
    review = _load_review(
        local_class_code,
        cloud_code,
        cloud_secret,
        force=bool(body.force),
    )
    items = _enrich_review_list(review.get("review_list"))
    fetched_at = str(review.get("fetched_at") or _analysis_time())

    if not items:
        text = "这批没有需要集中讲的错题"
        return {
            **_review_payload("empty", fetched_at),
            "summary": text,
            "text": text,
            "items": {"class_code": local_class_code, "review_list": []},
        }

    key, base, model = _key(x_llm_key, x_llm_base, x_llm_model)
    if not key:
        return _rule_review_analysis(items, fetched_at, "未填 Key，下面是规则建议")

    try:
        text = ai._post_chat(
            [
                {
                    "role": "system",
                    "content": ai.system_prompt(
                        "你只做班级错题批量分析。严格使用给定题号，"
                        "先引用人数、错误率、用时和错因做诊断，再给方案；"
                        "允许基于数据推断同章薄弱知识点；只输出合法 JSON，"
                        "不输出学生姓名，不逐题讲解解析。"
                    ),
                },
                {"role": "user", "content": _review_prompt(items)},
            ],
            key,
            base,
            model,
            json_mode=True,
            web=body.web,
            capability="、".join(filter(None, [
                "联网" if body.web else "",
                "深度思考" if body.thinking else "",
            ])),
            thinking=body.thinking,
        )
    except Exception as exc:
        return _rule_review_analysis(
            items,
            fetched_at,
            "AI 调用失败，下面是规则建议：" + ai._err(exc, key),
        )

    try:
        return _validated_ai_review(text, items, fetched_at)
    except Exception:
        return _rule_review_analysis(
            items,
            fetched_at,
            "AI 返回格式无法解析，下面是规则建议",
        )
