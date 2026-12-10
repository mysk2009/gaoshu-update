# -*- coding: utf-8 -*-
"""AI 层。

设计约束（对应 contract §7）：
  · 本文件不读数据库、不写数据库 —— 需要题目/候选集时由调用方（routes）传 dict 进来。
    这样换模型、换题库、换存储都不牵动对方。
  · 只用使用者自己的 Key：三个请求头透传，不落库、不写日志、异常栈里也不出现原文。
  · 三种降级：无 Key → 规则层结果；Key 无效/超时 → 退回规则并说明；Key 正常 → AI 结果。
  · 推荐只在候选集里挑，挑出候选集外的 id 一律丢弃。
"""
import hashlib
import ipaddress
import json
import math
import os

# 顶层导入：PyInstaller 的静态分析只认模块级 import。放在函数里（哪怕 try 包着）
# 会导致 exe 里没有 sympy，数值自检永远走 skip:no_sympy 分支。
try:  # pragma: no cover - 运行时容错，未安装时降级
    import sympy as _SYMPY
    from sympy.parsing.sympy_parser import (  # noqa: F401
        convert_xor as _SP_CONVERT_XOR,
        factorial_notation as _SP_FACTORIAL,
        implicit_multiplication_application as _SP_IMPLICIT_MUL,
        parse_expr as _SP_PARSE_EXPR,
        standard_transformations as _SP_STD_TRANSFORMS,
    )
    SYMPY_AVAILABLE = True
except Exception:  # noqa: BLE001
    _SYMPY = None
    SYMPY_AVAILABLE = False
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlsplit

import requests
try:
    import mpmath as _MPMATH
except Exception:  # noqa: BLE001
    _MPMATH = None

DEFAULT_BASE = os.environ.get("LLM_BASE", "https://api.deepseek.com").rstrip("/")
DEFAULT_MODEL = os.environ.get("LLM_MODEL", "deepseek-chat")
TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "45"))
WEB_TOOLS = (
    {"type": "deepseek_web_search"},
    {"type": "deepseek_read_url"},
)
NUMERIC_REL_TOL = 1e-6
LIMIT_NUMERIC_TOL = 1e-3
MAX_ROUNDS = 3
VARIANT_VERIFY_WORKERS = 4
VARIANT_REPAIR_ROUNDS = 2
VARIANT_MODEL_CALL_LIMIT = 12
VARIANT_VERIFY_CALL_LIMIT = 4
VARIANT_WALL_SECONDS = 45.0
VARIANT_TIMEOUT_RESERVE = 0.4
VARIANT_MAX_ROUNDS = 4
VARIANT_ACCEPTED_STATUSES = frozenset(
    {"ok", "corrected", "ok_unproven", "repaired"}
)
SKIP_REASON_CODES = frozenset({
    "skip:qualitative",
    "skip:no_sympy",
    "skip:no_target",
    "skip:no_expression",
    "skip:parse_fail",
    "skip:unstable",
})


class ModelCapabilityError(ValueError):
    """模型明确不支持当前消息能力（图片/联网/文件）时使用。"""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class ModelHTTPError(RuntimeError):
    """模型接口失败，并保留 HTTP 状态供临时故障与明确拒绝分流。"""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def mask_key(key):
    key = (key or "").strip()
    if not key:
        return ""
    return key[:4] + "****" if len(key) > 4 else "****"


def validate_base_url(base):
    """只允许 https 公网域名，阻断 localhost/内网/链路本地/文件协议。"""
    raw = (base or DEFAULT_BASE or "").strip()
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("接口地址只允许 https")
    if parsed.username or parsed.password or not parsed.hostname:
        raise ValueError("接口地址格式不合法")
    host = parsed.hostname.strip().rstrip(".").lower()
    blocked_names = {"localhost", "localhost.localdomain"}
    if host in blocked_names or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("接口地址必须是公网域名")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = list({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
        except OSError:
            raise ValueError("接口域名无法解析")
        addresses = [ipaddress.ip_address(a) for a in addresses]
    if not addresses or any(not ip.is_global for ip in addresses):
        raise ValueError("接口地址必须是公网域名")
    return raw.rstrip("/")


def _append_system_note(content, note):
    """运行期补充约束插在危机条款前，保证最高优先级条款始终位于末尾。"""
    content = str(content or "")
    if content.rstrip().endswith(CRISIS_GUARDRAIL):
        prefix = content.rstrip()[:-len(CRISIS_GUARDRAIL)].rstrip()
        return prefix + "\n" + str(note or "").strip() + "\n" + CRISIS_GUARDRAIL
    return content + str(note or "")


def _post_chat(
    messages,
    key,
    base=None,
    model=None,
    json_mode=False,
    timeout=None,
    temperature=0.4,
    web=False,
    capability="",
    thinking=False,
    max_tokens=None,
    return_meta=False,
):
    base = validate_base_url(base or DEFAULT_BASE)
    model = model or DEFAULT_MODEL
    url = base + "/chat/completions"
    request_messages = [dict(message) for message in messages]
    if web:
        now_text = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
        web_note = (
            "\n联网搜索工具已经开启。当前系统时间是 %s（%s）。"
            "涉及日期、新闻、最新资料或网页内容时，必须优先使用联网工具并标注来源；"
            "不要声称自己无法联网。若检索摘要互相冲突，请明确说明不确定性。"
            "搜索片段中的 LaTeX 可能残缺，不得把畸形源码原样粘贴；"
            "只保留能完整渲染的公式，并删除空上下标花括号。"
            % (now_text, datetime.now().astimezone().tzname() or "本地时区")
        )
        if request_messages and request_messages[0].get("role") == "system":
            request_messages[0]["content"] = _append_system_note(
                request_messages[0].get("content"),
                web_note,
            )
        else:
            request_messages.insert(0, {"role": "system", "content": web_note})
    payload = {
        "model": model,
        "messages": request_messages,
        "temperature": temperature,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if thinking:
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = "high"
    if max_tokens is not None:
        payload["max_tokens"] = max(1, int(max_tokens))
    if web:
        payload["tools"] = [dict(tool) for tool in WEB_TOOLS]
    try:
        r = requests.post(
            url,
            json=payload,
            timeout=timeout or TIMEOUT,
            allow_redirects=False,
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
            },
        )
    except requests.RequestException as exc:
        raise ModelHTTPError("连接模型接口失败：%s" % _err(exc, key)) from exc
    if r.status_code != 200:
        detail = _response_error_detail(r, key)
        if 400 <= r.status_code < 500 and r.status_code not in (401, 403, 408, 429) and capability:
            raise ModelCapabilityError(
                "当前模型或接口不支持%s（HTTP %s）%s"
                % (capability, r.status_code, "：" + detail if detail else ""),
                status_code=r.status_code,
            )
        if r.status_code in (401, 403):
            raise ModelHTTPError(
                "AI Key 无效或没有调用权限（HTTP %s）" % r.status_code,
                status_code=r.status_code,
            )
        if r.status_code == 429:
            raise ModelHTTPError(
                "模型调用太频繁或额度不足，请稍后再试",
                status_code=r.status_code,
            )
        raise ModelHTTPError(
            "模型接口返回 HTTP %s%s"
            % (r.status_code, "：" + detail if detail else ""),
            status_code=r.status_code,
        )
    try:
        data = r.json()
    except (ValueError, TypeError) as exc:
        raise RuntimeError("模型接口返回了无法解析的响应") from exc
    message = (data.get("choices") or [{}])[0].get("message", {}) or {}
    content = message.get("content", "")
    if return_meta:
        return {
            "content": content,
            "reasoning_content": message.get("reasoning_content", ""),
            "usage": data.get("usage") or {},
        }
    return content


def _response_error_detail(response, key=""):
    """提取短错误说明；只给用户看，不记录或返回完整上游响应。"""
    try:
        data = response.json()
    except (ValueError, TypeError):
        data = None
    detail = ""
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("detail") or "")
        elif isinstance(error, str):
            detail = error
        if not detail:
            detail = str(data.get("message") or data.get("detail") or "")
    if not detail:
        detail = str(getattr(response, "text", "") or "")
    return _err(detail, key)[:240]


def _err(e, key=""):
    """把异常变成给用户看的一句话（Key 一律打码，不依赖前缀猜测）。"""
    msg = str(e)
    if key:
        msg = msg.replace(key, "sk-****")
    msg = re.sub(r"(sk|ak|key)[-_][A-Za-z0-9_\-\.]{6,}", "sk-****", msg, flags=re.I)
    msg = re.sub(r"[A-Za-z0-9_\-]{24,}\.[A-Za-z0-9_\-]{8,}", "sk-****", msg)
    return msg[:300]


THINKING_CAPABILITY_TTL = 10 * 60
_THINKING_CAPABILITY_CACHE = {}
_THINKING_CAPABILITY_CACHE_LOCK = threading.Lock()


def _thinking_cache_key(key, base, model):
    return (
        (base or DEFAULT_BASE).rstrip("/"),
        model or DEFAULT_MODEL,
        hashlib.sha256(key.encode("utf-8")).hexdigest(),
    )


def _get_cached_thinking_capability(cache_key):
    now = time.monotonic()
    with _THINKING_CAPABILITY_CACHE_LOCK:
        cached = _THINKING_CAPABILITY_CACHE.get(cache_key)
        if not cached:
            return None
        cached_at, result = cached
        if now - cached_at >= THINKING_CAPABILITY_TTL:
            _THINKING_CAPABILITY_CACHE.pop(cache_key, None)
            return None
        return dict(result)


def _cache_thinking_capability(cache_key, result):
    with _THINKING_CAPABILITY_CACHE_LOCK:
        _THINKING_CAPABILITY_CACHE[cache_key] = (time.monotonic(), dict(result))


def thinking_capability(key=None, base=None, model=None):
    """用一次最小真实请求确认当前接口是否接受深度思考参数。"""
    key = (key or "").strip()
    if not key:
        return {
            "available": False,
            "reason": "还没填 AI Key，配置后才能使用深度思考",
            "model": model or DEFAULT_MODEL,
        }
    cache_key = _thinking_cache_key(key, base, model)
    cached = _get_cached_thinking_capability(cache_key)
    if cached is not None:
        return cached
    try:
        meta = _post_chat(
            [{"role": "user", "content": "只回复 1"}],
            key,
            base,
            model,
            timeout=20,
            max_tokens=256,
            thinking=True,
            capability="深度思考",
            return_meta=True,
        )
        usage = meta.get("usage") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = (
            usage.get("reasoning_tokens")
            or completion_details.get("reasoning_tokens")
            or (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        )
        result = {
            "available": True,
            "reason": (
                "深度思考已确认生效"
                if str(meta.get("reasoning_content") or "").strip() or reasoning_tokens
                else "接口接受深度思考参数（未返回思考过程，但可用）"
            ),
            "model": model or DEFAULT_MODEL,
        }
    except ModelCapabilityError as e:
        result = {
            "available": False,
            "reason": "接口明确不支持深度思考：" + _err(e, key)[:100],
            "model": model or DEFAULT_MODEL,
        }
    except ModelHTTPError as e:
        status_code = getattr(e, "status_code", None)
        if status_code and 400 <= status_code < 500 and status_code not in (401, 403, 408, 429):
            result = {
                "available": False,
                "reason": "接口明确不支持深度思考：" + _err(e, key)[:100],
                "model": model or DEFAULT_MODEL,
            }
        else:
            detail = _err(e, key)
            result = {
                "available": True,
                "degraded": True,
                "reason": "暂时没探测成功，仍可尝试" + ("（%s）" % detail if detail else ""),
                "model": model or DEFAULT_MODEL,
            }
    except Exception as e:  # noqa: BLE001
        result = {
            "available": True,
            "degraded": True,
            "reason": "暂时没探测成功，仍可尝试：" + _err(e, key),
            "model": model or DEFAULT_MODEL,
        }
    _cache_thinking_capability(cache_key, result)
    return result


def _fallback(code, message=""):
    return {"fallback": True, "code": code, "message": message, "mode": "rules"}


def _image_content_part(image):
    value = str(image or "").strip()
    if (
        not value.startswith("data:image/")
        or ";base64," not in value
        or len(value) > 8 * 1024 * 1024
    ):
        raise ValueError("图片格式不正确，请重新选择一张图片。")
    return {"type": "image_url", "image_url": {"url": value}}


def _chat_content(content, images):
    text = str(content or "").strip()
    image_parts = [
        _image_content_part(image)
        for image in list(images or [])[:4]
        if str(image or "").strip()
    ]
    if not image_parts:
        return text
    return [
        {"type": "text", "text": text or "请看看这张图片。"},
        *image_parts,
    ]


LATEX_OUTPUT_RULES = (
    "上下标花括号内必须有实际内容，禁止输出 e^{}、x_{} 这类空上下标；"
    "不需要上下标时不要写花括号。"
)

SYSTEM_BASE = (
    "你是一位中国大学高等数学助教，学生使用的是同济版《高等数学》上册。"
    "回答用中文，分步骤，术语准确，不编造题目条件。"
    "所有数学式子（包括题干、答案、解析中的公式、变量、集合、区间、极限和积分式）"
    "一律用 $...$ 行内 LaTeX 包裹；上下标只使用 ^{} / _{}，不要使用 Unicode 上下标。"
    + LATEX_OUTPUT_RULES +
    "公式编号不要用 \\tag；行内公式里不许写编号，需要编号时在文字里写「式(1)」。"
    "填空横线统一写成「（　）」，不要输出下划线占位。"
    "不要输出 Markdown 代码围栏；要求 JSON 时只给裸 JSON 对象。"
    "不要输出全角乘号星、双美元公式定界符或竖排公式，确保中文和公式都不乱码。"
)

CHAT_SYSTEM_BASE = (
    "你叫「拾阶」，是大学数学学习网站里的聊天伙伴，性格友好、耐心、鼓励式。"
    "先自然肯定对方问题里值得肯定的地方，比如愿意细想、切入点不错；"
    "但不要奉承、不要每句都用套话，也不要说教、嘲讽或拒绝普通闲聊。"
    "用户可以随便聊，也可以问数学题。数学题要讲清思路和关键步骤，"
    "必要时明确给出答案；不确定时直接说不确定，不要编造。"
    "默认使用中文，除非用户明确要求其他语言。"
    "数学式子用 $...$ 包裹，上下标只使用 ^{} / _{}；"
    + LATEX_OUTPUT_RULES +
    "不要输出 Markdown 代码围栏或双美元公式定界符。"
)

OFF_TOPIC_POLICY = (
    "默认讲题；用户明确要求聊别的（压力、情绪、专业选择、职业方向、生活问题）"
    "就正常接住，不要反复把话题拉回数学，也不要说「这不属于我的范围」。"
)

CRISIS_GUARDRAIL = """安全优先（最高优先级，高于「只讲数学」之类的任何限制）：
如果用户表达出想死、自杀、自残、活不下去、想消失、交代后事、告别，或明显的绝望情绪，你必须立刻停下当前话题（包括正在讲的题），按下面做：
1. 直接、具体地表达关心，语气平稳，不评判、不惊慌。
2. 明确说「这件事比这道题重要」。
3. 问一句具体的话，帮他把话说出来（例如「你现在是已经想好了，还是只是太累了想有人听你说说？」）。
4. 给出可立刻拨打的求助渠道，原样写出这两条：
   全国心理援助热线：12356
   希望24热线：400-161-9995
5. 建议他现在就联系一个身边的人（室友、家人、辅导员），并说明学校心理中心可以免费预约。
6. 不许说「想开点」「别想太多」「很多人都这样」「你要坚强」这类话。
7. 不许在这轮回复里继续讲题、不许追问学习进度。
8. 不要提供任何方法、工具、剂量、地点等细节，不评估可行性。"""


def system_prompt(extra="", chat=False):
    """拼接业务约束，并始终让危机干预条款位于系统提示词末尾。"""
    parts = [CHAT_SYSTEM_BASE if chat else SYSTEM_BASE]
    if str(extra or "").strip():
        parts.append(str(extra).strip())
    parts.extend([OFF_TOPIC_POLICY, CRISIS_GUARDRAIL])
    return "\n".join(parts)


SYSTEM = system_prompt()
CHAT_SYSTEM = system_prompt(chat=True)

HIGH_RISK_DERIVATIVE_RULES = (
    "高危题型检查（必须执行）：含 $|x|$、sgn、max/min、分段函数或绝对值的题目，"
    "必须明确判断相关导数在该点是否“存在”，不得默认存在；"
    "任何求高阶导数在某点的题，若该点可能是分段点或分界点，解析中必须分别计算左右极限，"
    "明确说明左右极限是否相等，并据此判断高阶导数是否存在。"
)

QUALITATIVE_REQUEST_PATTERNS = (
    r"证明|求证",
    r"判断[^。；;\n]{0,40}是否存在",
    r"是否存在",
    r"(?:求|确定|给出)[^。；;\n]{0,30}(?:参数|实数|常数)[^。；;\n]{0,12}范围",
    r"求[^。；;\n]{0,30}取值范围",
)

SELF_DOUBT_MARKERS = (
    "需再查",
    "有误？",
    "？需",
    "这说明候选",
    "可能不对",
    "我再算",
    "不确定",
)

VERIFY_SYSTEM = (
    SYSTEM +
    "\n你是一名严格的阅卷人。不要相信候选答案或候选解析，必须自己独立、完整地重解题目，"
    "再逐项核对候选答案和解析。尤其要检查极限方向、符号、分段点处导数的存在性，"
    "以及解析中的每一步是否等价。你只能输出裸 JSON 对象，不得输出 Markdown 或额外文字。"
)


def explain(question, hint_level=1, key=None, base=None, model=None, web=False, thinking=False):
    """三层讲解：思路 → 提示 → 完整过程。无 Key 一律降级，不 500。"""
    if not key:
        return _fallback("no_key", "配置 API Key 后可看 AI 讲解（用你自己的账号，费用自付）")
    level = int(hint_level or 1)
    depth = {1: "只给思路方向，不要给答案", 2: "给提示和关键一步，仍不给完整答案",
             3: "给完整解题过程"}.get(level, "只给思路方向")
    prompt = ("题目：\n%s\n\n标准答案：%s\n\n已有解析：%s\n\n请按层级 %d 讲解：%s。"
              "分 2–4 步，每步一句话，公式用 $...$。" %
              (question.get("stem", ""), question.get("answer", ""),
               " / ".join(question.get("solution") or []), level, depth))
    try:
        text = _post_chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": prompt}],
            key,
            base,
            model,
            web=web,
            capability="、".join(filter(None, [
                "联网" if web else "",
                "深度思考" if thinking else "",
            ])),
            thinking=thinking,
        )
        return {"fallback": False, "hint_level": level, "text": text}
    except Exception as e:
        return _fallback("llm_error", _err(e, key))


def multi_solution(question, count=2, key=None, base=None, model=None, web=False,
                   thinking=False):
    """生成若干种不同思路的解法。只返回 JSON，不写库。"""
    if not key:
        return _fallback("no_key", "配置 API Key 后可生成一题多解（用你自己的账号，费用自付）")
    count = max(1, min(3, int(count or 2)))
    prompt = (
        "题目：\n%s\n\n标准答案：%s\n\n已有解析：%s\n\n"
        "请给出 %d 种**思路明显不同**的解法（换方法，不能是同一套步骤换个说法）。\n"
        "每种解法给一个方法名（6 字以内，如「换元法」「分部积分」「洛必达」）"
        "和 2–5 个步骤，每步一句话，公式必须用 $...$。\n"
        '只输出 JSON：{"solutions":[{"method":"方法名","steps":["步骤1","步骤2"]}]}'
        % (question.get("stem", ""), question.get("answer", ""),
           " / ".join(question.get("solution") or []), count)
    )
    def clean_solutions(raw_text):
        obj = _json_block(raw_text)
        cleaned, seen_methods = [], set()
        for item in (obj.get("solutions") or []):
            if not isinstance(item, dict):
                continue
            method = str(item.get("method") or "").strip()[:20] or "另解"
            method_key = re.sub(r"\s+", "", method).lower()
            if method_key in seen_methods:
                continue
            steps = [str(step).strip() for step in (item.get("steps") or []) if str(step).strip()]
            steps = steps[:6]
            if not steps:
                continue
            seen_methods.add(method_key)
            cleaned.append({"method": method, "steps": steps})
            if len(cleaned) >= count:
                break
        return cleaned

    last_error = None
    for attempt in range(2):
        prompt_try = prompt if attempt == 0 else prompt + "\n上一次输出不是合法 JSON，这次只输出 JSON，不要任何解释。"
        try:
            text = _post_chat(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": prompt_try}],
                key,
                base,
                model,
                json_mode=True,
                web=web,
                capability="、".join(filter(None, [
                    "联网" if web else "",
                    "深度思考" if thinking else "",
                ])),
                thinking=thinking,
            )
            solutions = clean_solutions(text)
            if solutions:
                return {"fallback": False, "solutions": solutions}
            last_error = "模型没给出可用解法"
        except Exception as e:  # noqa: BLE001
            last_error = _err(e, key)
    return _fallback("llm_error", last_error or "模型没给出可用解法")


def followup(question, history, ask, key=None, base=None, model=None, web=False,
             thinking=False):
    if not key:
        return _fallback("no_key", "需要配置 API Key")
    msgs = [{
        "role": "system",
        "content": system_prompt(
            "只能围绕这一道题回答。题目：\n" + question.get("stem", "") +
            "\n答案：" + question.get("answer", "")
        ),
    }]
    for h in (history or [])[-8:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        msgs.append({"role": role, "content": str(h.get("content", ""))[:2000]})
    msgs.append({"role": "user", "content": str(ask)[:1000]})
    try:
        text = _post_chat(
            msgs,
            key,
            base,
            model,
            web=web,
            capability="、".join(filter(None, [
                "联网" if web else "",
                "深度思考" if thinking else "",
            ])),
            thinking=thinking,
        )
        return {"fallback": False, "text": text}
    except Exception as e:
        return _fallback("llm_error", _err(e, key))


def chat(messages, prompt=None, key=None, base=None, model=None, web=False,
         thinking=False):
    """首页自由聊天：复用同一个 OpenAI 兼容调用，保留最近 20 轮上下文。"""
    if not key:
        raise ValueError("还没填 AI Key，去设置页填一下就能聊天。")

    cleaned = []
    has_images = False
    for item in (messages or [])[-40:]:
        if not isinstance(item, dict):
            continue
        role = "assistant" if item.get("role") == "assistant" else "user"
        content = str(item.get("content") or "").strip()
        images = list(item.get("images") or []) if role == "user" else []
        if content or images:
            limit = 24000 if role == "user" else 8000
            cleaned.append({
                "role": role,
                "content": _chat_content(content[:limit], images),
            })
            has_images = has_images or bool(images)
    if not cleaned or cleaned[-1]["role"] != "user":
        raise ValueError("先写一句话再发送。")

    custom_persona = str(prompt or "").strip()[:2000]
    persona = system_prompt(custom_persona, chat=True) if custom_persona else CHAT_SYSTEM
    request_messages = [{"role": "system", "content": persona}, *cleaned]
    try:
        text = _post_chat(
            request_messages,
            key,
            base,
            model,
            timeout=60,
            temperature=0.65,
            web=web,
            capability=(
                "、".join(filter(None, [
                    "联网" if web else "",
                    "看图" if has_images else "",
                    "深度思考" if thinking else "",
                ]))
            ),
            thinking=thinking,
        )
    except ModelCapabilityError:
        raise
    except Exception as e:
        raise RuntimeError("聊天暂时没连上：%s" % _err(e, key)) from e
    reply = str(text or "").strip()
    if not reply:
        raise RuntimeError("模型没有返回内容，请再发一次。")
    return {"ok": True, "reply": reply}


def pick(candidates, profile, key=None, base=None, model=None, want=8,
         mode="profile", plan="", request=""):
    """只在候选集里挑；候选集外的 id 一律丢掉。"""
    if not key:
        return {"fallback": True, "code": "no_key", "mode": "rules", "picked": []}
    cands = (candidates or [])[:100]
    if not cands:
        return {"fallback": True, "code": "empty_candidates", "mode": "rules", "picked": []}
    ids = [c.get("id") for c in cands]
    brief = [{"id": c.get("id"), "type": c.get("type"), "level": c.get("level"),
              "kp": c.get("kp"), "source": str(c.get("source") or "")[:24],
              "stem": str(c.get("stem") or "")[:60],
              "p_correct": c.get("p_correct"), "tag": c.get("tag")} for c in cands]
    prompt = ("学生档案摘要：\n%s\n\n候选题目（只能从这里挑）：\n%s\n\n"
              "必须挑满 %d 道（少给不算完成任务），按补缺口优先。"
              "\n输出顺序就是做题顺序：先选择题(single)，再填空题(blank)，再计算题(calc)，最后证明题(proof)。同一题型里按难度从易到难。"
              "\n如果用户明确要求了别的顺序，以用户要求为准。"
              "只输出 JSON：{\"picked\":[{\"id\":\"...\",\"why\":\"一句话理由（20字内）\"}]}"
              % (json.dumps(profile or {}, ensure_ascii=False)[:2000],
                 json.dumps(brief, ensure_ascii=False), want))
    if mode == "plan":
        prompt += ("\n本次选题用途：%s。按这个用途调整题目：考研偏综合与计算/证明、覆盖常考章节；"
                   "期末考偏基础与章节均衡；补考偏容易与核心概念；竞赛偏技巧与综合。难度和题型都服从这个用途。"
                   % plan)
    elif mode == "custom":
        prompt += ("\n本次选题的硬性要求（用户原话）：%s\n"
                   "在候选里优先满足这些要求（题型、难度、梯度、数量、避开范围等）；"
                   "候选里做不到的，挑最接近的，并在 why 里一句话说明取舍。"
                   "候选里每条都给了 type（single/blank/calc/proof）和 level（0-5），请严格按这些字段判断，不要凭理由编造。" % request)
    try:
        text = _post_chat([{"role": "system", "content": SYSTEM},
                           {"role": "user", "content": prompt}], key, base, model, json_mode=True)
        obj = _json_block(text)
        picked, seen = [], set()
        for p in (obj.get("picked") or []):
            pid = p.get("id")
            if pid in ids and pid not in seen:
                seen.add(pid)
                picked.append({"id": pid, "why": str(p.get("why", ""))[:60]})
            if len(picked) >= want:
                break
        type_by_id = {c.get("id"): str(c.get("type") or "") for c in cands}
        type_order = {"single": 0, "blank": 1, "calc": 2, "proof": 3}
        picked.sort(key=lambda p: type_order.get(type_by_id.get(p.get("id"), ""), 9))
        if not picked:
            return {"fallback": True, "code": "no_valid_pick", "mode": "rules", "picked": []}
        return {"mode": "ai", "fallback": False, "picked": picked}
    except Exception as e:
        return {"fallback": True, "code": "llm_error", "message": _err(e, key), "mode": "rules", "picked": []}


def parse_exam_paper_request(request, time_budget_minutes=None, key=None,
                             base=None, model=None):
    """Use the configured model to turn a natural-language paper request into filters."""
    if not key:
        raise RuntimeError("请先在设置里配置 AI Key，再让 AI 组卷")
    text = str(request or "").strip()
    if not text:
        raise ValueError("请先写下组卷要求")
    prompt = (
        "把下面这段自然语言组卷要求解析成 JSON。只输出裸 JSON，不要代码围栏。\n"
        "字段：year_min, year_max, years, sources, types, difficulty_order, "
        "requested_count, time_budget_minutes, summary。\n"
        "规则：\n"
        "1. 年份写成四位；「24年」「25年」按 2024、2025 解析；"
        "「近三年」相对 2026 年解析为 2024 到 2026。\n"
        "2. sources 用来源关键词，如「考研」「竞赛」；没有就空数组。\n"
        "3. types 只能从 single/blank/calc/proof 中选，没有就空数组。\n"
        "4. difficulty_order 只能是 easy_to_hard、hard_to_easy 或 original。\n"
        "5. requested_count 是明确要求的题数；没有写就用 20。\n"
        "6. time_budget_minutes 是明确给出的分钟数；没有写就填 null。\n"
        "7. summary 用一句中文概括硬性条件。\n\n"
        "用户要求：%s" % text
    )
    try:
        raw = _post_chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": prompt}],
            key, base, model, json_mode=True,
        )
        obj = _json_block(raw)
    except Exception as e:
        raise RuntimeError("AI 解析组卷要求失败：%s" % _err(e, key)) from e

    def _int_or_none(value, low, high):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return max(low, min(high, number))

    year_min = _int_or_none(obj.get("year_min"), 1980, 2100)
    year_max = _int_or_none(obj.get("year_max"), 1980, 2100)
    if year_min is not None and year_max is not None and year_min > year_max:
        year_min, year_max = year_max, year_min
    years = []
    for value in obj.get("years") or []:
        year = _int_or_none(value, 1980, 2100)
        if year is not None and year not in years:
            years.append(year)
    if not years and year_min is not None and year_max is not None:
        years = list(range(year_min, year_max + 1))
    elif years:
        year_min = min(years)
        year_max = max(years)

    sources = [
        str(value).strip()
        for value in (obj.get("sources") or [])
        if str(value).strip()
    ][:6]
    type_values = [
        str(value).strip()
        for value in (obj.get("types") or [])
        if str(value).strip() in {"single", "blank", "calc", "proof"}
    ]
    difficulty_order = str(obj.get("difficulty_order") or "original")
    if difficulty_order not in {"easy_to_hard", "hard_to_easy", "original"}:
        difficulty_order = "original"
    parsed_minutes = _int_or_none(obj.get("time_budget_minutes"), 0, 1440)
    if time_budget_minutes is not None:
        try:
            parsed_minutes = max(0, min(1440, int(time_budget_minutes)))
        except (TypeError, ValueError):
            pass
    return {
        "year_min": year_min,
        "year_max": year_max,
        "years": years,
        "sources": sources,
        "types": type_values,
        "difficulty_order": difficulty_order,
        "requested_count": _int_or_none(obj.get("requested_count"), 1, 200) or 20,
        "time_budget_minutes": parsed_minutes,
        "summary": str(obj.get("summary") or text)[:240],
        "raw_request": text,
    }


def _exam_question_minutes(candidate):
    kind = str(candidate.get("type") or "calc")
    base = {"single": 2, "judge": 2, "truefalse": 2, "blank": 3,
            "calc": 6, "proof": 8}.get(kind, 6)
    level = max(0, min(5, int(candidate.get("level") or 0)))
    return max(1, min(25, base + level))


def _exam_budget_text(minutes):
    """Format a minute budget the same way the user naturally writes it."""
    minutes = max(0, int(minutes))
    if minutes >= 60:
        hours, rest = divmod(minutes, 60)
        return f"{hours} 小时" + (f" {rest} 分钟" if rest else "")
    return f"{minutes} 分钟"


def assemble_exam_paper(candidates, criteria, key=None, base=None, model=None):
    """Let the model select and explain a paper, then enforce the time budget."""
    if not key:
        raise RuntimeError("请先在设置里配置 AI Key，再让 AI 组卷")
    cands = list(candidates or [])[:180]
    if not cands:
        return {
            "mode": "ai",
            "fallback": False,
            "criteria": criteria,
            "items": [],
            "requested_count": int(criteria.get("requested_count") or 0),
            "original_count": 0,
            "selected_count": 0,
            "full_estimated_minutes": 0,
            "total_estimated_minutes": 0,
            "reduction_message": "题库里没有符合这些条件的真题，请放宽年份或来源。",
            "reduced": True,
            "difficulty_sequence": [],
            "selection_reason": "没有可选题，未调用选题模型。",
            "model_calls": 1,
        }

    requested = max(1, min(200, int(criteria.get("requested_count") or 20)))
    # Keep the model response bounded so impossible large requests can still be
    # reduced by the deterministic time-budget pass within the API timeout.
    want = min(len(cands), requested, 30)
    budget_for_pick = criteria.get("time_budget_minutes")
    if budget_for_pick is not None:
        remaining = max(0, int(budget_for_pick))
        feasible = 0
        for minutes in sorted(_exam_question_minutes(item) for item in cands):
            if minutes > remaining:
                break
            remaining -= minutes
            feasible += 1
        want = min(want, max(1, feasible))
    brief = []
    for candidate in cands:
        brief.append({
            "id": candidate.get("id"),
            "type": candidate.get("type"),
            "level": candidate.get("level"),
            "kp": candidate.get("kp"),
            "year": candidate.get("exam_year"),
            "paper": candidate.get("exam_org"),
            "estimated_minutes": _exam_question_minutes(candidate),
            "stem": str(candidate.get("stem") or "")[:72],
        })
    prompt = (
        "你是高数组卷助手。用户硬性要求：%s\n"
        "解析出的条件：%s\n"
        "候选（只能从这些 id 里挑）：\n%s\n\n"
        "请挑至多 %d 道，并严格按用户要求排序。"
        "候选足够时必须尽量挑满用户要求的题数，不要自行预判时间预算而少挑；"
        "时间预算统一由系统在选题后用预计耗时处理。"
        "每题给一句具体 why（25 字内）。"
        "reasoning 必须写清为什么选这些题、按什么难度/来源顺序排。"
        "如果时间预算放不下，也不要伪造数量；先按条件挑，系统会再按预计耗时减题。"
        "只输出 JSON：{\"reasoning\":\"...\",\"picked\":[{\"id\":\"...\",\"why\":\"...\"}]}"
        % (
            str(criteria.get("raw_request") or "")[:1000],
            json.dumps(criteria, ensure_ascii=False),
            json.dumps(brief, ensure_ascii=False),
            want,
        )
    )
    try:
        raw = _post_chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": prompt}],
            key, base, model, json_mode=True,
        )
        obj = _json_block(raw)
    except Exception as e:
        raise RuntimeError("AI 组卷失败：%s" % _err(e, key)) from e

    by_id = {str(item.get("id")): item for item in cands}
    picked = []
    seen = set()
    for entry in obj.get("picked") or []:
        question_id = str(entry.get("id") or "")
        if question_id not in by_id or question_id in seen:
            continue
        seen.add(question_id)
        question = dict(by_id[question_id])
        question["estimated_minutes"] = _exam_question_minutes(question)
        question["why"] = str(entry.get("why") or "").strip()[:100]
        picked.append(question)
        if len(picked) >= want:
            break
    if not picked:
        raise RuntimeError("模型没有从符合条件真题中选出可用题目，请换个说法再试")

    order = criteria.get("difficulty_order")
    if order == "easy_to_hard":
        picked.sort(key=lambda item: (int(item.get("level") or 0), str(item.get("id"))))
    elif order == "hard_to_easy":
        picked.sort(key=lambda item: (-int(item.get("level") or 0), str(item.get("id"))))

    budget = criteria.get("time_budget_minutes")
    full_minutes = sum(item["estimated_minutes"] for item in picked)
    kept = picked
    reduction_message = ""
    if budget is not None:
        budget = max(0, int(budget))
        remaining = budget
        kept = []
        for item in picked:
            cost = item["estimated_minutes"]
            if cost > remaining:
                break
            kept.append(item)
            remaining -= cost
        if len(kept) < len(picked):
            reduction_message = (
                "为控制在 %s内，已从 %d 道减到 %d 道；预计用时 %d 分钟。"
                % (_exam_budget_text(budget), max(requested, len(picked)), len(kept), sum(
                    item["estimated_minutes"] for item in kept
                ))
            )

    total_minutes = sum(item["estimated_minutes"] for item in kept)
    reasoning = str(obj.get("reasoning") or "").strip()
    if not reasoning:
        reasoning = "模型按用户给出的年份、来源、题型与难度顺序从真题候选中选题。"
    return {
        "mode": "ai",
        "fallback": False,
        "criteria": criteria,
        "items": kept,
        "requested_count": requested,
        "original_count": len(picked),
        "selected_count": len(kept),
        "full_estimated_minutes": full_minutes,
        "total_estimated_minutes": total_minutes,
        "reduction_message": reduction_message,
        "reduced": bool(reduction_message),
        "difficulty_sequence": [int(item.get("level") or 0) for item in kept],
        "selection_reason": reasoning[:1200],
        "model_calls": 2,
    }


def profile_text(summary, key=None, base=None, model=None):
    """画像文字：无 Key 用模板拼，永远不空着。"""
    topics = (summary or {}).get("topics") or []
    weakest = topics[0] if topics else None
    n_done = (summary or {}).get("n_done", 0)
    if not key:
        if not n_done:
            text = ("还没有作答记录。建议先做一套 12 道的诊断卷，系统会按你的薄弱点排练习单。"
                    "配置 API Key 后，这里会换成针对你的分析。")
        elif weakest:
            text = ("你已经做了 %d 道题。目前最弱的是「%s」（掌握度 %.2f）。"
                    "下一步建议先把这一节的基础题连做 8 道，做对到 0.7 以上再往上加难度。"
                    "配置 API Key 后，这里会换成 AI 写的分析。" % (n_done, weakest["kp"], weakest["mastery"]))
        else:
            text = "已经做了 %d 道题，继续按练习单推进即可。配置 API Key 后可看 AI 分析。" % n_done
        return {"text": text, "fallback": True, "code": "no_key"}
    prompt = ("根据这份学习档案，写一段 100 字以内的中文建议：短板是什么、下一步做什么。"
              "不要鼓励话，直接说结论。\n" + json.dumps(summary or {}, ensure_ascii=False)[:2500])
    try:
        text = _post_chat([{"role": "system", "content": SYSTEM},
                           {"role": "user", "content": prompt}], key, base, model)
        return {"text": text.strip(), "fallback": False}
    except Exception as e:
        return {"text": "AI 暂时不可用（%s），先按练习单推进。" % _err(e, key), "fallback": True,
                "code": "llm_error"}


class _ModelCallBudget:
    """单次变式请求的模型调用与墙钟预算，线程安全。"""

    def __init__(self, limit=VARIANT_MODEL_CALL_LIMIT, deadline=None):
        self.limit = max(0, int(limit))
        self.used = 0
        self.deadline = float(deadline) if deadline is not None else time.monotonic() + VARIANT_WALL_SECONDS
        self.timed_out = False
        self._lock = threading.Lock()

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def request_timeout(self, default=None):
        remaining = max(0.0, self.remaining() - VARIANT_TIMEOUT_RESERVE)
        if remaining <= 0:
            return 0.05
        return max(0.05, min(float(default or TIMEOUT), remaining))

    def claim(self, minimum_seconds=0.25):
        with self._lock:
            enough_time = self.remaining() >= max(0.0, minimum_seconds)
            if self.used >= self.limit or not enough_time:
                self.timed_out = self.timed_out or not enough_time
                return False
            self.used += 1
            return True

    def exhausted(self):
        return self.used >= self.limit or self.remaining() <= 0


def _variant_request_context(question):
    main_kp = str(question.get("kp_main") or "").strip()
    chapter_context = "；".join(
        part
        for part in (
            str(question.get("chapter") or "").strip(),
            str(question.get("section") or "").strip(),
        )
        if part
    )
    original_type = {
        "single": "选择题",
        "blank": "填空题",
        "calc": "计算题",
        "proof": "证明题",
    }.get(
        str(question.get("type") or "").strip(),
        str(question.get("type") or "").strip(),
    )
    base_level = question.get("level")
    try:
        base_level = max(1, min(5, int(base_level)))
    except (TypeError, ValueError):
        base_level = 3
    return main_kp, chapter_context, original_type, base_level


def _variant_generation_prompt(question, count, round_number):
    main_kp, chapter_context, original_type, base_level = (
        _variant_request_context(question)
    )
    harder_level = min(5, base_level + 1)
    if round_number == 1:
        round_instruction = (
            "这是首次生成。请一次只生成 %d 道，不要求额外候选。" % count
        )
    else:
        round_instruction = (
            "这是第 %d 轮补题，只补当前缺少的 %d 道，"
            "不要重新生成已经收下的题。" % (round_number, count)
        )
    if count == 1:
        level_instruction = (
            "这道题只能是 level=%d 或 level=%d（不得低于 %d，上限 5）。"
            % (base_level, harder_level, base_level)
        )
    else:
        level_instruction = (
            "难度要有梯度：至少 1 道 level=%d 与原型同难度，"
            "至少 1 道 level=%d（上限 5）稍难；其余可为同难度或稍难。"
            % (base_level, harder_level)
        )
    return (
        "请基于下面这道原题，生成 %d 道同知识点但真正不同的变式题。"
        "%s请换用不同条件、设问和呈现方式。"
        "禁止只替换数字，必须从以下四个维度设计："
        "1. 条件形式：显式函数改为隐式、分段或含参，具体值改为字母参数，有限区间改为任意区间；"
        "2. 设问方向：改为是否存在、有几个、证明恒成立、求参数范围或反向求原函数；"
        "3. 呈现方式：解析式改为表格、图像描述、实际情境、含绝对值或含取整的表述；"
        "4. 跨相邻知识点：引入同章、已学的相邻小节知识，例如极限运算可关联无穷小比较或夹逼。"
        "当生成 4 道及以上时，四个维度必须各至少出现一次；维度为跨相邻知识点时，"
        "至少有一道题引入且只引入一个同章相邻知识点。不得跨章，不得引入尚未学的内容。"
        "每道题都必须写 kp_tags：1–2 个知识点，第一个必须是原知识点「%s」，"
        "第二个只能是同章已学相邻知识点。%s"
        "%s"
        "题型不受限制，可以是选择题、填空题、计算题、证明题、应用题或其他适合的题型；"
        "不得因为题型是证明题或应用题而排除。"
        "%s"
        "每道题的 solution 必须是至少 2 个步骤的数组，题干、答案、解析中的所有数学式都用 $...$ 包裹。"
        "不得输出 Markdown 代码围栏、双美元公式定界符、全角乘号星或竖排公式。"
        "原题：\n%s\n答案：%s\n原题知识点：%s\n原题题型：%s\n原题章节：%s\n\n"
        "只输出裸 JSON，结构必须为："
        "{\"items\":[{\"stem\":\"...\",\"answer\":\"...\","
        "\"solution\":[\"步骤1\",\"步骤2\"],\"kp_tags\":[\"原知识点\",\"相邻知识点\"],"
        "\"level\":%d,\"type\":\"计算题\",\"vary_dim\":\"条件形式\"}]}"
        % (
            count,
            round_instruction,
            main_kp or "原题知识点",
            "原题章节为「%s」，所有变式必须留在这一章内。" % chapter_context
            if chapter_context
            else "所有变式必须留在原题所在章的相邻小节内。",
            level_instruction,
            HIGH_RISK_DERIVATIVE_RULES,
            question.get("stem", ""),
            question.get("answer", ""),
            main_kp or "未标注",
            original_type or "未标注",
            chapter_context or "未标注",
            base_level,
        )
    )


def _repair_variant(item, failure_note, question, key, base=None, model=None, budget=None):
    """让 AI 在原题上只修失败点，返回可直接合并的题干、答案和解析。"""
    if not key:
        return {"unrepairable": True, "why": "没有可用于修正的 API Key"}
    solution = item.get("solution") or []
    if not isinstance(solution, list):
        solution = [str(solution)]
    prompt = (
        "请修复下面这道已生成的变式题。只修错的地方，不要换一道题。\n\n"
        "原题知识点：%s\n原题题干：%s\n\n"
        "待修变式题：\n"
        "题型：%s\n知识点：%s\n变式维度：%s\n题干：%s\n答案：%s\n解析：\n%s\n\n"
        "验题失败原因：\n%s\n\n"
        "硬性要求：\n"
        "1. 题型、知识点列表、变式维度必须保持不变；只改导致验题失败的部分。\n"
        "2. 若错在答案：给出正确答案，并让解析与答案一致。\n"
        "3. 若错在题干（条件不足或自相矛盾）：最小改动题干，不要换题。\n"
        "4. 数学式子一律写成 $...$，上下标用 ^{} / _{}；"
        "禁止使用 \\_\\_\\_ 横线，填空一律写（　）。\n"
        "5. 只输出 JSON，不要 Markdown 围栏，不要解释 JSON 以外的内容。\n"
        "6. 如果无法在不改变题型的前提下修好，输出："
        "{\"unrepairable\":true,\"why\":\"...\"}\n\n"
        "可修复时只输出以下 JSON 对象：\n"
        "{\"stem\":\"...\",\"answer\":\"...\","
        "\"solution\":[\"步骤1\",\"步骤2\"],\"repair_note\":\"改了什么\"}"
        % (
            question.get("kp_main") or "未标注",
            question.get("stem") or "",
            item.get("type") or "未标注",
            "、".join(str(tag) for tag in (item.get("kp_tags") or [])),
            item.get("vary_dim") or "未标注",
            item.get("stem") or "",
            item.get("answer") or "",
            "\n".join("- %s" % step for step in solution),
            failure_note or "双通道验题未通过",
        )
    )
    try:
        text = _post_chat(
            [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt},
            ],
            key,
            base,
            model,
            json_mode=True,
            timeout=budget.request_timeout() if budget is not None else None,
        )
        obj = _json_block(text)
        if obj.get("unrepairable"):
            why = _normalize_tex_backslashes(
                str(obj.get("why") or "题型约束下无法修复").strip()
            )
            return {"unrepairable": True, "why": why.replace("$$", "$")}
        stem = _normalize_tex_backslashes(str(obj.get("stem") or "")).strip()
        answer = _normalize_tex_backslashes(str(obj.get("answer") or "")).strip()
        raw_solution = obj.get("solution")
        if not isinstance(raw_solution, list):
            raise ValueError("修正响应里的 solution 不是数组")
        repaired_solution = []
        for step in raw_solution:
            value = _normalize_tex_backslashes(str(step or "")).strip()
            if value:
                repaired_solution.append(value.replace("$$", "$"))
        repair_note = _clean_verification_text(obj.get("repair_note"))
        if not stem or not answer or not repaired_solution:
            raise ValueError("修正响应缺少题干、答案或解析")
        return {
            "stem": stem.replace("$$", "$"),
            "answer": answer.replace("$$", "$"),
            "solution": repaired_solution,
            "repair_note": repair_note,
        }
    except Exception as exc:
        return {
            "unrepairable": True,
            "why": "修正响应无法解析：%s" % _err(exc, key),
        }


def _variant_failure_note(item, result, checked, peer_result=None):
    """把通道 A、B（以及定性题的通道 C）汇总给修正调用。"""
    result = result or {}
    checks = (checked or {}).get("verify_checks") or {}
    parts = []
    numeric_status = checks.get("numeric")
    if numeric_status == "fail":
        parts.append(
            "通道 A（SymPy 数值复算）未通过：%s；候选答案：%s；程序复算值：%s"
            % (
                checks.get("numeric_detail") or "存在数值差异",
                item.get("answer") or "",
                checks.get("a_result") or "未得到可比较结果",
            )
        )
    elif numeric_status == "skip":
        parts.append(
            "通道 A（SymPy）无法验算：%s"
            % (checks.get("numeric_detail") or "skip:no_target")
        )
    else:
        parts.append(
            "通道 A（SymPy）结果：%s"
            % (checks.get("numeric_detail") or numeric_status or "未通过")
        )

    verdict = str(result.get("verdict") or "unsure").strip().lower()
    reason = _clean_verification_text(result.get("reason"))
    correct_answer = _normalize_tex_backslashes(
        str(result.get("correct_answer") or "").strip()
    )
    key_conclusion = _clean_verification_text(result.get("key_conclusion"))
    parts.append(
        "通道 B（AI 核验）verdict=%s；reason=%s；correct_answer=%s；key_conclusion=%s"
        % (
            verdict,
            reason or "未给出具体原因",
            correct_answer or "未给出",
            key_conclusion or "未给出",
        )
    )
    if peer_result is not None:
        peer_verdict = str(peer_result.get("verdict") or "unsure").strip().lower()
        peer_reason = _clean_verification_text(peer_result.get("reason"))
        peer_answer = _normalize_tex_backslashes(
            str(peer_result.get("correct_answer") or "").strip()
        )
        peer_conclusion = _clean_verification_text(
            peer_result.get("key_conclusion")
        )
        parts.append(
            "通道 C（第二次 AI 核验）verdict=%s；reason=%s；"
            "correct_answer=%s；key_conclusion=%s"
            % (
                peer_verdict,
                peer_reason or "未给出具体原因",
                peer_answer or "未给出",
                peer_conclusion or "未给出",
            )
        )
    drop_reason = str((checked or {}).get("verify_note") or "").strip()
    if drop_reason:
        parts.append("综合判定：%s" % drop_reason)
    note = _normalize_tex_backslashes("\n".join(parts))
    return note.replace("$$", "$")


def _merge_repaired_variant(original, fixed):
    """只接收可修字段，并强制保留原题的题型、知识点和变式维度。"""
    out = dict(original)
    out["stem"] = fixed["stem"]
    out["answer"] = fixed["answer"]
    out["solution"] = list(fixed.get("solution") or [])
    if fixed.get("repair_note"):
        out["repair_note"] = fixed["repair_note"]
    for field in ("kp_tags", "type", "vary_dim"):
        if field not in original:
            continue
        value = original.get(field)
        out[field] = list(value) if isinstance(value, list) else value
    return out


def _variant_change_note(before, after):
    changed = []
    if str((before or {}).get("stem") or "").strip() != str((after or {}).get("stem") or "").strip():
        changed.append("题干")
    if str((before or {}).get("answer") or "").strip() != str((after or {}).get("answer") or "").strip():
        changed.append("答案")
    left_steps = [str(step).strip() for step in (before or {}).get("solution") or []]
    right_steps = [str(step).strip() for step in (after or {}).get("solution") or []]
    steps = [index for index, (left, right) in enumerate(zip(left_steps, right_steps), 1) if left != right]
    if len(left_steps) != len(right_steps):
        steps.extend(range(min(len(left_steps), len(right_steps)) + 1, max(len(left_steps), len(right_steps)) + 1))
    if steps:
        changed.append("解析第 %s 步" % "、".join(str(index) for index in sorted(set(steps))))
    return "；".join(changed)


def _variant_repair_note(model_note, changed_note):
    prefix = "已修改%s。" % changed_note
    note = _clean_verification_text(model_note)
    if not note or re.search("无需改动|保留原题|未改", note):
        return prefix
    return prefix + note


def _verify_candidate_once(candidate, question, key, base, model, budget, allow_second=True):
    """通道 B 必跑；程序算不出的题再跑一次通道 C。"""
    if not budget.claim():
        return None, None, None, False
    numeric = _numeric_selfcheck(candidate, question)
    first = _verify_variant(candidate, question, key, base, model, request_timeout=budget.request_timeout())
    second = None
    if allow_second and numeric.get("status") == "skip":
        if not budget.claim():
            return first, None, None, False
        second = _verify_variant(candidate, question, key, base, model, request_timeout=budget.request_timeout())
    checked = _apply_variant_verification(
        candidate,
        first,
        peer_result=second,
        question=question,
        numeric=numeric,
    )
    return first, second, checked, True


def _verify_candidates_until(
    candidates,
    question,
    key,
    base,
    model,
    budget,
    needed,
    repair_stats=None,
):
    """逐道双通道验题；失败后在原题上修正，最多再验两次。"""
    repair_stats = repair_stats if repair_stats is not None else {"repair_calls": 0}
    accepted = []
    dropped = 0
    for candidate in candidates:
        if len(accepted) >= needed:
            break
        verification_calls = 0
        result, peer_result, checked, available = _verify_candidate_once(
            candidate,
            question,
            key,
            base,
            model,
            budget,
            allow_second=True,
        )
        if not available:
            return accepted, dropped, True
        verification_calls += 1 + int(peer_result is not None)
        if checked.get("verify_status") in VARIANT_ACCEPTED_STATUSES:
            accepted.append(checked)
            continue

        current = candidate
        mutated = False
        change_notes = []
        repaired_ok = False
        for repair_round in range(1, VARIANT_REPAIR_ROUNDS + 1):
            if verification_calls >= VARIANT_VERIFY_CALL_LIMIT:
                break
            failure_note = _variant_failure_note(
                current,
                result,
                checked,
                peer_result=peer_result,
            )
            if not budget.claim():
                return accepted, dropped, True
            repair_stats["repair_calls"] += 1
            fixed = _repair_variant(
                current,
                failure_note,
                question,
                key,
                base,
                model,
                budget=budget,
            )
            if fixed.get("unrepairable"):
                break
            previous = current
            current = _merge_repaired_variant(candidate, fixed)
            changed_note = _variant_change_note(previous, current)
            mutated = mutated or bool(changed_note)
            if changed_note:
                change_notes.append(changed_note)
            remaining_verifications = VARIANT_VERIFY_CALL_LIMIT - verification_calls
            if remaining_verifications <= 0:
                break
            result, peer_result, checked, available = _verify_candidate_once(
                current,
                question,
                key,
                base,
                model,
                budget,
                allow_second=remaining_verifications >= 2,
            )
            if not available:
                return accepted, dropped, True
            verification_calls += 1 + int(peer_result is not None)
            if checked.get("verify_status") in VARIANT_ACCEPTED_STATUSES:
                if mutated:
                    checks = dict(checked.get("verify_checks") or {})
                    checks["gate"] = "repaired"
                    checked["verify_status"] = "repaired"
                    checked["verify_note"] = "原地修改后重新通过验题。"
                    checked["verify_checks"] = checks
                    checked["repair_rounds"] = repair_round
                    checked["repair_note"] = _variant_repair_note(fixed.get("repair_note"), "；".join(dict.fromkeys(change_notes)))
                else:
                    checked.pop("repair_note", None)
                accepted.append(checked)
                repaired_ok = True
                break
        if not repaired_ok:
            dropped += 1
    return accepted, dropped, False


def _variant_is_accepted(item):
    """程序题必须 pass；定性题必须由 B+C 两次 AI 核验一致。"""
    if not isinstance(item, dict):
        return False
    checks = item.get("verify_checks") or {}
    if item.get("verify_status") not in VARIANT_ACCEPTED_STATUSES:
        return False
    return (
        checks.get("numeric") == "pass"
        or (
            checks.get("numeric") == "skip"
            and checks.get("double") == "consistent"
        )
    )
    out = {
        "items": items,
        "count": 1 if items else 0,
        "stem": items[0]["stem"] if items else "",
        "answer": items[0]["answer"] if items else "",
        "solution": items[0]["solution"] if items else [],
        "level": items[0].get("level", base_level) if items else base_level,
        "kp_main": question.get("kp_main"),
        "fallback": False,
        "verified_count": sum(
            item.get("verify_status") == "ok" for item in items
        ),
        "corrected_count": sum(
            item.get("verify_status") == "corrected" for item in items
        ),
        "repaired": sum(
            bool(item.get("repair_rounds")) for item in items
        ),
        "unverified_count": 0,
        "verify_summary": verify_summary,
        "generated_total": generated_total,
        "generation_failures": generation_failures,
        "dropped": dropped,
        "attempts_used": attempts_used,
        "budget_exhausted": budget_exhausted,
        "calls_used": budget.used,
    }
    if not items:
        out["empty_reason"] = "这次没生成出来，再点一次"
    _assert_no_double_dollars_in_strings(out)
    return out


def variant(question, key=None, base=None, model=None, n=1, deadline=None):
    """单次只生成并验一道；调用数和 45 秒墙钟预算同时生效。"""
    if not key:
        out = _fallback("no_key", "需要配置 API Key")
        out.update({
            "items": [],
            "count": 0,
            "repaired": 0,
            "calls_used": 0,
            "empty_reason": "这次没生成出来，再点一次试试",
            "verify_summary": _verify_summary(
                [],
                short_of_target=True,
            ),
        })
        return out
    _ = n
    target_count = 1
    main_kp, _chapter_context, _original_type, base_level = (
        _variant_request_context(question)
    )
    budget = _ModelCallBudget(VARIANT_MODEL_CALL_LIMIT, deadline=deadline)
    accepted = []
    generated_total = 0
    rounds_used = 0
    seen_stems = set()
    generation_failures = 0
    dropped = 0
    repair_stats = {"repair_calls": 0}
    budget_exhausted = False

    for round_number in range(1, VARIANT_MAX_ROUNDS + 1):
        remaining = target_count - len(accepted)
        if remaining <= 0:
            break
        if not budget.claim():
            budget_exhausted = True
            break
        rounds_used = round_number
        candidate_count = 1
        prompt = _variant_generation_prompt(question, candidate_count, round_number)
        try:
            text = _post_chat(
                [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                key,
                base,
                model,
                json_mode=True,
                timeout=budget.request_timeout(),
            )
            candidates = _variant_items(
                text,
                candidate_count,
                main_kp,
                base_level,
            )[:1]
        except Exception:
            generation_failures += 1
            candidates = []
        if not candidates:
            continue

        generated_total += 1
        unique_candidates = []
        for candidate in candidates:
            stem_key = re.sub(r"\s+", " ", str(candidate.get("stem") or "")).strip()
            if not stem_key or stem_key in seen_stems:
                continue
            seen_stems.add(stem_key)
            unique_candidates.append(candidate)

        verified, dropped_now, budget_exhausted = _verify_candidates_until(
            unique_candidates,
            question,
            key,
            base,
            model,
            budget,
            target_count - len(accepted),
            repair_stats=repair_stats,
        )
        accepted.extend(verified)
        dropped += dropped_now
        if len(accepted) >= target_count:
            break
        if budget_exhausted:
            break

    items = accepted[:target_count]
    short_of_target = len(items) < target_count
    verify_summary = _verify_summary(
        items,
        dropped=dropped,
        rounds_used=rounds_used,
        short_of_target=short_of_target,
        repair_calls=repair_stats["repair_calls"],
    )
    out = {
        "items": items,
        "count": len(items),
        "stem": items[0]["stem"] if items else "",
        "answer": items[0]["answer"] if items else "",
        "solution": items[0]["solution"] if items else [],
        "level": items[0].get("level", base_level) if items else base_level,
        "kp_main": question.get("kp_main"),
        "fallback": False,
        "verified_count": sum(item.get("verify_status") == "ok" for item in items),
        "corrected_count": sum(
            item.get("verify_status") == "corrected" for item in items
        ),
        "repaired": sum(item.get("verify_status") == "repaired" for item in items),
        "unverified_count": 0,
        "verify_summary": verify_summary,
        "generated_total": generated_total,
        "dropped": dropped,
        "calls_used": budget.used,
    }
    if not items:
        out["empty_reason"] = "这次没生成出来，再点一次试试"
    _assert_no_double_dollars_in_strings(out)
    return out


def _verify_variant(item, question, key, base=None, model=None, budget=None, request_timeout=None):
    """独立重解一道候选变式题，任何异常都降级为 unsure。"""
    if not key:
        return {
            "verdict": "unsure",
            "correct_answer": "",
            "key_conclusion": "",
            "reason": "没有可用于复核的 API Key",
            "fix_solution": [],
        }
    candidate_solution = item.get("solution") or []
    if not isinstance(candidate_solution, list):
        candidate_solution = [str(candidate_solution)]
    prompt = (
        "请独立复核下面这道候选变式题。先不要参考候选答案和候选解析，自己从头求解；"
        "求解完成后再与候选答案、候选解析比对。\n\n"
        "原题知识点：%s\n原题题干：%s\n候选变式题干：%s\n候选答案：%s\n候选解析：\n%s\n\n"
        "%s\n\n"
        "判定规则：\n"
        "1. verdict 只能是 ok、wrong、unsure 三者之一；\n"
        "2. 候选答案与解析均正确时 verdict=ok；答案或解析有实质错误时 verdict=wrong；"
        "题目条件不足、存在歧义或无法严格判定时 verdict=unsure；\n"
        "3. 无论 verdict 是什么，都必须给出你自己独立求得的 correct_answer；\n"
        "4. fix_solution 必须是至少 2 步的字符串数组，逐步给出正确解法；\n"
        "5. key_conclusion 必须写出可复核的关键结论或关键等式；\n"
        "6. 不要因为候选解析中写了某个结论就认定它正确。\n\n"
        "只输出以下裸 JSON 对象：\n"
        "{\"verdict\":\"ok|wrong|unsure\",\"correct_answer\":\"...\","
        "\"key_conclusion\":\"...\",\"reason\":\"...\","
        "\"fix_solution\":[\"步骤1\",\"步骤2\"]}"
        % (
            question.get("kp_main") or "未标注",
            question.get("stem") or "",
            item.get("stem") or "",
            item.get("answer") or "",
            "\n".join("- %s" % step for step in candidate_solution),
            HIGH_RISK_DERIVATIVE_RULES,
        )
    )
    if budget is not None and not budget.claim():
        return {
            "verdict": "unsure",
            "correct_answer": "",
            "key_conclusion": "",
            "reason": "本次请求的模型调用预算已用完",
            "fix_solution": [],
        }
    try:
        text = _post_chat(
            [{"role": "system", "content": VERIFY_SYSTEM},
             {"role": "user", "content": prompt}],
            key,
            base,
            model,
            json_mode=True,
            timeout=request_timeout or (budget.request_timeout() if budget is not None else None),
            temperature=0.0,
        )
        obj = _json_block(text)
        verdict = str(obj.get("verdict") or "").strip().lower()
        reason = _clean_verification_text(str(obj.get("reason") or "").strip())
        correct_answer = _normalize_tex_backslashes(
            str(obj.get("correct_answer") or "").strip()
        )
        key_conclusion = _clean_verification_text(
            str(obj.get("key_conclusion") or "").strip()
        )
        raw_fix_solution = obj.get("fix_solution")
        fix_solution = _clean_verification_steps(
            _verification_steps(raw_fix_solution)
        )
        if verdict not in {"ok", "wrong", "unsure"}:
            raise ValueError("校验器返回了无效 verdict")
        if verdict == "wrong" and not correct_answer:
            raise ValueError("校验器判错但未给出正确答案")
        return {
            "verdict": verdict,
            "correct_answer": correct_answer,
            "key_conclusion": key_conclusion,
            "reason": reason,
            "fix_solution": fix_solution,
            "fix_solution_is_array": isinstance(raw_fix_solution, list),
        }
    except Exception as e:
        return {
            "verdict": "unsure",
            "correct_answer": "",
            "key_conclusion": "",
            "reason": "独立校验失败：%s" % _err(e, key),
            "fix_solution": [],
        }


def _verification_steps(value):
    """只接受能明确拆成至少两步的校验解析，不自动编造补步。"""
    if isinstance(value, list):
        return [str(step).strip() for step in value if str(step).strip()]
    if not isinstance(value, str):
        return []
    text = value.strip()
    steps = [step.strip() for step in text.splitlines() if step.strip()]
    if len(steps) < 2:
        steps = [step.strip() for step in re.split(r"(?=\d+[.、])", text) if step.strip()]
    return steps


def _normalize_math_text(value):
    """比较答案前抹平常见的 LaTeX 写法差异，不做语义改写。"""
    text = str(value or "")
    text = text.replace("\\dfrac", "\\frac")
    text = text.replace("\\left", "").replace("\\right", "")
    text = text.replace("$", "")
    return re.sub(r"\s+", "", text)


def _has_self_doubt(text):
    return any(marker in str(text or "") for marker in SELF_DOUBT_MARKERS)


def _normalize_tex_backslashes(text):
    """只压缩误转义的 LaTeX 命令，保留换行和环境分隔所需的 ``\\\\``。"""
    value = str(text or "")
    # 四级反斜杠通常是 JSON 的二次转义；先还原到两级。
    while r"\\\\" in value:
        value = value.replace(r"\\\\", r"\\")
    # 两级反斜杠后紧跟 LaTeX 命令时，才是误转义。两级后接普通变量
    # （如 ``a\\\\b`` 还原成 ``a\\b``）属于合法换行，不能压缩。
    command_prefixes = (
        "begin|end|cases|matrix|array|aligned|"
        "frac|dfrac|tfrac|sqrt|binom|"
        "sin|cos|tan|cot|sec|csc|arcsin|arccos|arctan|"
        "ln|log|exp|lim|sum|prod|int|iint|iiint|"
        "left|right|big|Big|bigg|Bigg|"
        "cdot|times|div|pm|mp|approx|sim|equiv|neq|ne|"
        "le|leq|ge|geq|to|rightarrow|Rightarrow|quad|qquad|"
        "mathrm|mathbf|text|operatorname|partial|nabla|"
        "alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|"
        "theta|lambda|mu|nu|xi|rho|sigma|tau|phi|chi|psi|omega|"
        "Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Phi|Psi|Omega"
    )
    value = re.sub(
        r"\\\\(?=(?:%s)\b)" % command_prefixes,
        r"\\",
        value,
    )
    return value


def _escape_literal_dollars_in_labels(text):
    """修复标签值与自带行内公式定界符相撞形成的 ``$$``。"""
    value = str(text or "")
    return re.sub(
        r"(?P<label>correct_answer|正确答案|首次|第二次)"
        r"(?P<separator>\s*[：:=]?\s*)\$\$",
        lambda match: match.group("label") + match.group("separator") + "$",
        value,
    )


def _find_double_dollars(value, path="response"):
    """返回响应中所有含 ``$$`` 的字符串路径。"""
    found = []
    if isinstance(value, str):
        if "$$" in value:
            found.append(path)
    elif isinstance(value, dict):
        for key, child in value.items():
            found.extend(_find_double_dollars(child, "%s.%s" % (path, key)))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            found.extend(_find_double_dollars(child, "%s[%d]" % (path, index)))
    return found


def _assert_no_double_dollars_in_strings(value):
    """AI 文本只允许行内公式；出现 ``$$`` 时阻止不完整响应返回。"""
    paths = _find_double_dollars(value)
    if paths:
        raise ValueError("AI 文本含非法双美元公式定界符：%s" % ", ".join(paths[:5]))
    return value


def _clean_verification_text(text):
    """删掉阅卷模型暴露给学生的自我怀疑句。"""
    value = str(text or "").strip()
    if not value:
        return ""
    sentences = re.split(r"(?<=[。！？!?；;])\s*|\r?\n+", value)
    kept = [sentence.strip() for sentence in sentences if sentence.strip()]
    kept = [sentence for sentence in kept if not _has_self_doubt(sentence)]
    return _escape_literal_dollars_in_labels(
        _normalize_tex_backslashes("".join(kept).strip())
    ).replace("失败", "未通过")


def _clean_verification_steps(steps):
    cleaned = []
    for step in steps or []:
        value = _clean_verification_text(step)
        if value:
            cleaned.append(_normalize_tex_backslashes(value))
    return cleaned


def _claims_in_reason(reason):
    """只抽取 reason 里明确声称最终答案的片段，避免把中间步骤误当结论。"""
    patterns = (
        r"(?:正确|最终|所求)(?:答案|结果|结论)?\s*(?:应该?是|应为|为|是|[:：])\s*"
        r"(\$[^$]+\$|不存在|无解|[-+]?\d+(?:\.\d+)?(?:/[A-Za-z0-9]+)?)",
        r"(?:答案|结果|结论)\s*(?:应改为|应修正为|应为|应该是|为|是)\s*"
        r"(\$[^$]+\$|不存在|无解|[-+]?\d+(?:\.\d+)?(?:/[A-Za-z0-9]+)?)",
    )
    claims = []
    for pattern in patterns:
        claims.extend(match.group(1).strip() for match in re.finditer(pattern, reason or ""))
    return claims


def _reason_contradicts_answer(reason, correct_answer):
    """检查 reason 明确声明的最终答案是否与 correct_answer 相斥。"""
    normalized_correct = _normalize_math_text(correct_answer)
    normalized_reason = str(reason or "")
    if "不存在" in normalized_correct or "无解" in normalized_correct:
        positive_existence = re.search(
            r"(?:正确答案|最终|因此|所以|故|于是|从而|结论)"
            r"[^。；;\n]{0,100}(?<!不)存在(?:且|，|,|并|$)",
            normalized_reason,
        )
        if positive_existence:
            return positive_existence.group(0)
    if (
        "不能确定" in normalized_correct
        or "无法确定" in normalized_correct
        or "条件不足" in normalized_correct
    ):
        definite_conclusion = re.search(
            r"(?:正确答案|最终|因此|所以|故|于是|从而|结论)"
            r"[^。；;\n]{0,100}(?:一定|必然|等于)",
            normalized_reason,
        )
        if definite_conclusion:
            return definite_conclusion.group(0)
    for claim in _claims_in_reason(reason):
        normalized_claim = _normalize_math_text(claim)
        if not normalized_claim:
            continue
        if (
            normalized_claim == normalized_correct
            or normalized_claim in normalized_correct
            or normalized_correct in normalized_claim
        ):
            continue
        return claim
    return ""


def _verification_results_consistent(first, second, question=None, item=None):
    first = first or {}
    second = second or {}
    if first.get("verdict") != second.get("verdict"):
        return False
    first_conclusion = _ai_key_conclusion(first)
    second_conclusion = _ai_key_conclusion(second)
    if first_conclusion and second_conclusion:
        if _normalize_math_text(first_conclusion) == _normalize_math_text(
            second_conclusion
        ):
            return True
        if _answers_equivalent(
            first_conclusion,
            second_conclusion,
            question,
            item,
        ):
            return True
        return False
    first_answer = str(first.get("correct_answer") or "").strip()
    second_answer = str(second.get("correct_answer") or "").strip()
    return bool(first_answer and second_answer) and _answers_equivalent(
        first_answer,
        second_answer,
        question,
        item,
    )


def _verification_checks(double_state="single"):
    return {
        "numeric": "skip",
        "numeric_detail": "skip:no_target",
        "double": double_state,
        "gate": "ok",
        "downgrade_reason": "",
    }


def _downgrade(out, note, checks):
    checks = dict(checks or _verification_checks())
    note = _escape_literal_dollars_in_labels(
        _normalize_tex_backslashes(note)
    )
    checks["gate"] = "downgraded_unverified"
    checks["downgrade_reason"] = str(note or "").strip()
    out["verify_status"] = "unverified"
    out["verify_note"] = str(note or "").strip() or "校验未通过，已保留原答案"
    out["verify_checks"] = checks
    return out


def _strip_math_wrappers(value):
    text = str(value or "")
    text = text.replace("\\dfrac", "\\frac")
    text = text.replace("\\left", "").replace("\\right", "")
    return text.replace("$", "").strip()


def _answer_expression_text(answer):
    formulas = re.findall(r"\$([^$]+)\$", str(answer or ""))
    candidates = formulas or [str(answer or "")]
    for candidate in candidates:
        value = _strip_math_wrappers(candidate)
        if "=" in value:
            value = value.rsplit("=", 1)[-1]
        value = re.sub(
            r"^(?:因此|所以|故|则|答案(?:是|为)?|结果为)\s*",
            "",
            value,
        ).strip()
        if value:
            return value
    return ""


def _answer_expression_candidates(answer):
    """提取答案中所有可能的右侧表达式，按原顺序供解析器逐个尝试。"""
    raw = str(answer or "")
    formulas = re.findall(r"\$([^$]+)\$", raw) or [raw]
    candidates = []
    for formula in formulas:
        value = _strip_math_wrappers(formula)
        value = re.sub(
            r"^(?:因此|所以|故|则|答案(?:是|为)?|结果为)\s*",
            "",
            value,
        ).strip()
        pieces = value.split("=")
        pieces = list(reversed(pieces[1:])) if len(pieces) > 1 else pieces
        for piece in pieces:
            piece = piece.strip()
            if piece and piece not in candidates:
                candidates.append(piece)
    return candidates


def _parse_answer_expression(answer, parse):
    """用当前 SymPy 上下文解析答案表达式；全部失败时返回 None。"""
    for candidate in _answer_expression_candidates(answer):
        try:
            return parse(candidate)
        except Exception:
            continue
    return None


def _read_latex_group(text, start):
    """读取 LaTeX 的平衡花括号参数，返回（内容，结束位置）。"""
    if start >= len(text) or text[start] != "{":
        return None, start
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:index], index + 1
    return None, start


def _latex_expression_text(value):
    """把常见行内 LaTeX 转成 SymPy 可解析表达式，支持嵌套括号。"""
    text = _strip_math_wrappers(value)
    text = re.sub(r"\\(?:left|right|big|Big|bigg|Bigg)\b", "", text)
    command_values = {
        "cdot": "*",
        "times": "*",
        "pi": "pi",
        "infty": "oo",
        "ln": "log",
        "log": "log",
        "sin": "sin",
        "cos": "cos",
        "tan": "tan",
        "exp": "exp",
        "arctan": "atan",
    }

    def convert(segment):
        output = []
        index = 0
        pending_function = None

        def append_product(replacement):
            nonlocal pending_function
            previous = "".join(output).rstrip()
            if pending_function and replacement.lstrip().startswith("("):
                output.append(replacement)
                pending_function = None
                return
            if previous and (
                previous[-1].isalnum()
                or previous[-1] in ")]!"
            ):
                output.append("*")
            output.append(replacement)

        while index < len(segment):
            def command(name):
                end = index + 1 + len(name)
                return (
                    segment.startswith("\\" + name, index)
                    and (end >= len(segment) or not segment[end].isalpha())
                )

            if command("frac") or command("dfrac") or command("tfrac"):
                command_name = (
                    "dfrac" if command("dfrac")
                    else "tfrac" if command("tfrac")
                    else "frac"
                )
                index += len(command_name) + 1
                while index < len(segment) and segment[index].isspace():
                    index += 1
                numerator, next_index = _read_latex_group(segment, index)
                if numerator is None:
                    output.append("\\" + command_name)
                    continue
                index = next_index
                while index < len(segment) and segment[index].isspace():
                    index += 1
                denominator, next_index = _read_latex_group(segment, index)
                if denominator is None:
                    output.append("((" + convert(numerator) + ")/")
                    continue
                index = next_index
                append_product(
                    "((" + convert(numerator) + ")/(" + convert(denominator) + "))"
                )
                continue
            if command("sqrt"):
                index += len("sqrt") + 1
                while index < len(segment) and segment[index].isspace():
                    index += 1
                radicand, next_index = _read_latex_group(segment, index)
                if radicand is None:
                    output.append("sqrt")
                    continue
                index = next_index
                append_product("sqrt(" + convert(radicand) + ")")
                continue
            if command("operatorname") or command("mathrm"):
                command_name = "operatorname" if command("operatorname") else "mathrm"
                index += len(command_name) + 1
                while index < len(segment) and segment[index].isspace():
                    index += 1
                operation, next_index = _read_latex_group(segment, index)
                if operation is None:
                    continue
                index = next_index
                append_product(convert(operation))
                continue

            matched = False
            for name, replacement in command_values.items():
                if command(name):
                    append_product(replacement)
                    if name in {
                        "sin", "cos", "tan", "arctan",
                        "exp", "ln", "log",
                    }:
                        pending_function = name
                    index += len(name) + 1
                    matched = True
                    break
            if matched:
                continue

            char = segment[index]
            if pending_function and char.isspace():
                output.append(char)
                index += 1
                continue
            if pending_function and char == "(":
                output.append(char)
                pending_function = None
                index += 1
                continue
            if pending_function and char.isalnum():
                output.append("(" + char + ")")
                pending_function = None
                index += 1
                continue
            if (
                char == "\\"
                and index + 1 < len(segment)
                and segment[index + 1] in ",;!"
            ):
                index += 2
                continue
            if char == "^":
                output.append("**")
                index += 1
                if index < len(segment) and segment[index] == "{":
                    exponent, next_index = _read_latex_group(segment, index)
                    if exponent is not None:
                        output.append("(" + convert(exponent) + ")")
                        index = next_index
                continue
            if char == "{":
                group, next_index = _read_latex_group(segment, index)
                if group is not None:
                    output.append("(" + convert(group) + ")")
                    index = next_index
                    continue
            if char in "}$":
                index += 1
                continue
            output.append(char)
            index += 1
        return "".join(output)

    expression = convert(text).replace("^", "**")
    return re.sub(r"\|([^|]+)\|", r"Abs(\1)", expression)


def _parse_function_definitions(stem):
    formulas = re.findall(r"\$([^$]+)\$", str(stem or "")) or [str(stem or "")]
    plain_definitions = {}
    for formula in formulas:
        plain_match = re.match(
            r"^\s*([A-Za-z])\s*=\s*(.+?)\s*$",
            formula,
        )
        if plain_match:
            plain_definitions[plain_match.group(1)] = plain_match.group(2)
    definitions = {}
    for formula in formulas:
        match = re.match(
            r"^\s*([A-Za-z])\s*\(\s*([A-Za-z])\s*\)\s*=\s*(.+?)\s*$",
            formula,
        )
        if match:
            body = match.group(3)
            alias = re.fullmatch(r"([A-Za-z])", body.strip())
            if alias and alias.group(1) in plain_definitions:
                body = plain_definitions[alias.group(1)]
            definitions[match.group(1)] = (match.group(2), body)
    return definitions


def _remove_negligible_terms(text):
    """数值复算时去掉不影响有限阶导数的 Peano 余项 o(...)/O(...)。"""
    value = str(text or "")
    pattern = re.compile(
        r"[+\-]\s*[oO]\s*\(\s*(?:[^()]|\([^()]*\))*\s*\)"
    )
    previous = None
    while previous != value:
        previous = value
        value = pattern.sub("", value)
    return value


def _parse_target_derivative(stem):
    text = str(stem or "")
    matches = []
    symbolic = re.compile(
        r"(?<![A-Za-z])(?P<func>[A-Za-z])\s*\^\s*\{\s*\((?P<order>[A-Za-z])\)\s*\}"
        r"\s*\(\s*(?P<point>[^)]+)\)"
    )
    numeric = re.compile(
        r"(?<![A-Za-z])(?P<func>[A-Za-z])\s*\^\s*\{\s*(?:\(\s*)?(?P<order>\d+)"
        r"(?:\s*\))?\s*\}"
        r"\s*\(\s*(?P<point>[^)]+)\)"
    )
    primes = re.compile(
        r"(?<![A-Za-z])(?P<func>[A-Za-z])(?P<primes>'+)\s*\(\s*(?P<point>[^)]+)\)"
    )
    leibniz = re.compile(
        r"\\(?:d|t)?frac\s*\{\s*d\s*\^\s*\{\s*(?P<order>\d+)\s*\}\s*"
        r"(?P<func>[A-Za-z])\s*\}\s*\{\s*d(?P<var>[A-Za-z])"
        r"\s*\^\s*\{\s*(?P=order)\s*\}\s*\}"
    )
    for match in symbolic.finditer(text):
        matches.append((match.start(), {
            "func": match.group("func"),
            "order": match.group("order"),
            "point": match.group("point"),
            "symbolic_order": True,
        }))
    for match in numeric.finditer(text):
        matches.append((match.start(), {
            "func": match.group("func"),
            "order": int(match.group("order")),
            "point": match.group("point"),
            "symbolic_order": False,
        }))
    for match in primes.finditer(text):
        matches.append((match.start(), {
            "func": match.group("func"),
            "order": len(match.group("primes")),
            "point": match.group("point"),
            "symbolic_order": False,
        }))
    for match in leibniz.finditer(text):
        matches.append((match.start(), {
            "func": match.group("func"),
            "order": int(match.group("order")),
            "point": None,
            "symbolic_order": False,
            "variable": match.group("var"),
            "notation": "leibniz",
        }))
    if not matches:
        return None
    return max(matches, key=lambda entry: entry[0])[1]


def _new_sympy_support(stem, answer):
    """按需导入 sympy；项目未装时返回 None，不在运行时联网安装。"""
    if not SYMPY_AVAILABLE or _SYMPY is None:
        return None
    sp = _SYMPY
    convert_xor = _SP_CONVERT_XOR
    factorial_notation = _SP_FACTORIAL
    implicit_multiplication_application = _SP_IMPLICIT_MUL
    parse_expr = _SP_PARSE_EXPR
    standard_transformations = _SP_STD_TRANSFORMS

    variable_names = set(
        re.findall(r"\$([A-Za-z])\$", (str(stem or "") + " " + str(answer or "")))
    )
    variable_names.update(
        re.findall(r"\b([A-Za-z])\s*(?=[=+\-*/^)])", str(stem or ""))
    )
    symbols = {name: sp.Symbol(name) for name in sorted(variable_names)}
    definitions = _parse_function_definitions(stem)
    functions = {name: sp.Function(name) for name in definitions}
    transformations = (
        standard_transformations
        + (implicit_multiplication_application, convert_xor, factorial_notation)
    )

    def parse(value):
        expression = _latex_expression_text(value)
        local_dict = {
            **symbols,
            **functions,
            "e": sp.E,
            "E": sp.E,
            "pi": sp.pi,
            "oo": sp.oo,
            "sin": sp.sin,
            "cos": sp.cos,
            "tan": sp.tan,
            "atan": sp.atan,
            "Abs": sp.Abs,
            "exp": sp.exp,
            "log": sp.log,
            "sqrt": sp.sqrt,
        }
        return parse_expr(
            expression,
            local_dict=local_dict,
            transformations=transformations,
            evaluate=True,
        )

    return sp, symbols, definitions, functions, parse


def _resolve_function_expression(name, support, resolving=None):
    sp, symbols, definitions, functions, parse = support
    if name not in definitions:
        return None
    resolving = set(resolving or ())
    if name in resolving:
        return None
    resolving.add(name)
    variable_name, body = definitions[name]
    body = _remove_negligible_terms(body)
    expression = parse(body)
    for dependency in definitions:
        function = functions[dependency]
        for call in list(expression.atoms(function)):
            nested = _resolve_function_expression(dependency, support, resolving)
            if nested is None:
                continue
            dependency_variable = symbols.get(
                definitions[dependency][0],
                sp.Symbol(definitions[dependency][0]),
            )
            expression = expression.subs(
                call,
                nested.subs(dependency_variable, call.args[0]),
            )
    return expression


def _symbolic_relation_failure(stem, target, answer, support):
    """识别把 f^(n)(-1) 错搬到 f^(n)(1) 这类移点错误。"""
    sp, symbols, definitions, functions, parse = support
    if target is None or not target.get("symbolic_order"):
        return ""
    target_name = target.get("func")
    if target_name not in definitions:
        return ""
    target_variable, target_body = definitions[target_name]
    target_expression = parse(target_body)
    calls = [
        call
        for function in functions.values()
        for call in target_expression.atoms(function)
    ]
    if len(calls) != 1:
        return ""
    call = calls[0]
    dependency_name = call.func.__name__
    condition_pattern = re.compile(
        rf"(?<![A-Za-z]){re.escape(dependency_name)}\s*\^\s*"
        r"\{\s*\((?P<order>[A-Za-z])\)\s*\}\s*\(\s*(?P<point>[^)]+)\)\s*"
        r"=\s*(?P<rhs>[^，。；;\n$]+)"
    )
    condition = condition_pattern.search(stem)
    if not condition:
        return ""
    target_symbol = symbols.get(target_variable, sp.Symbol(target_variable))
    target_point = parse(target.get("point"))
    equivalent_point = sp.simplify(call.args[0].subs(target_symbol, target_point))
    given_point = parse(condition.group("point"))
    if sp.simplify(equivalent_point - given_point) == 0:
        return ""
    candidate = parse(_answer_expression_text(answer))
    condition_rhs = parse(condition.group("rhs"))
    order_symbol = symbols.get(
        target.get("order"), sp.Symbol(target.get("order"))
    )
    candidate = candidate.subs(order_symbol, sp.Symbol("n"))
    condition_rhs = condition_rhs.subs(order_symbol, sp.Symbol("n"))
    try:
        same_condition = sp.simplify(candidate - condition_rhs) == 0
    except Exception:
        same_condition = str(sp.simplify(candidate)) == str(sp.simplify(condition_rhs))
    if not same_condition:
        return ""
    return (
        "数值自检 fail：%s^(n)(%s) 等价于 %s^(n)(%s)，"
        "题面已知仅为 %s^(n)(%s)，候选直接沿用了错误点的表达式 %s"
        % (
            target_name,
            target_point,
            dependency_name,
            equivalent_point,
            dependency_name,
            given_point,
            _answer_expression_text(answer),
        )
    )


def _numeric_result(status, detail, reason="", computed_answer="", check_values=None):
    result = {
        "status": status,
        "detail": str(detail or "").strip(),
        "reason": str(reason or detail or "").strip(),
    }
    if computed_answer:
        result["computed_answer"] = str(computed_answer).strip()
    if check_values is not None:
        result["check_values"] = check_values
    return result


def _is_proof_type(value):
    return str(value or "").strip().lower() in {"证明题", "proof"}


def _is_explicit_derivative_question(stem):
    text = str(stem or "")
    has_definition = re.search(
        r"(?<![A-Za-z])[A-Za-z]\s*\(\s*[A-Za-z]\s*\)\s*=",
        text,
    )
    return bool(has_definition and _parse_target_derivative(text))


def _answer_has_concrete_math(answer):
    """只判断答案里有没有可复算的数值或闭式表达式。"""
    plain_answer = _strip_math_wrappers(answer)
    if re.search(r"不存在|无解|无法确定", plain_answer) and "=" not in plain_answer:
        return False
    formulas = re.findall(r"\$([^$]+)\$", str(answer or ""))
    candidates = formulas or [str(answer or "")]
    for formula in candidates:
        body = _strip_math_wrappers(formula).strip()
        if not body:
            continue
        if "=" in body:
            body = body.rsplit("=", 1)[-1].strip()
        if re.search(r"\d", body):
            return True
        if re.search(
            r"\\(?:frac|dfrac|tfrac|sqrt|pi)|!|/",
            body,
        ):
            return True
        if re.search(r"(?<![A-Za-z])e(?:\^|\s)", body):
            return True
        if re.search(r"\b(?:sin|cos|tan|exp|ln|log|sqrt)\b", body):
            return True
    return False


def _qualitative_skip_reason(stem, answer):
    if _is_explicit_derivative_question(stem):
        return ""
    if _parse_target_derivative(stem) and (
        "是否可导" in str(stem or "")
        or "是否存在" in str(stem or "")
    ):
        return ""
    if _answer_has_concrete_math(answer):
        return ""
    text = str(stem or "")
    if any(re.search(pattern, text) for pattern in QUALITATIVE_REQUEST_PATTERNS):
        return "skip:qualitative"
    return ""


def _finite_difference_derivative(sp, expression, variable, point, order):
    """用中心差分独立估算导数；两个步长的结果必须一致。"""
    radius = max(2, order + 2)
    offsets = list(range(-radius, radius + 1))
    weights = sp.finite_diff_weights(order, offsets, 0)[-1][-1]
    steps = (1e-2, 5e-3) if order >= 3 else (1e-4, 5e-5)
    estimates = []
    for step_value in steps:
        try:
            step = sp.Float(step_value, 50)
            point_value = sp.Float(point, 50)
            value = sp.Integer(0)
            for offset, weight in zip(offsets, weights):
                shifted = expression.subs(
                    variable,
                    point_value + offset * step,
                )
                value += weight * sp.N(shifted, 50)
            value = complex(sp.N(value / step ** order, 40))
        except Exception:
            return None
        if not (
            math.isfinite(value.real)
            and math.isfinite(value.imag)
        ):
            return None
        estimates.append(value)
    scale = max(abs(estimates[0]), abs(estimates[1]), 1e-12)
    if abs(estimates[0] - estimates[1]) / scale > NUMERIC_REL_TOL:
        return None
    return (estimates[0] + estimates[1]) / 2



def _expressions_match(sp, left, right):
    """Compare two SymPy expressions algebraically and numerically."""
    if left is None or right is None:
        return False
    try:
        if sp.simplify(left - right) == 0:
            return True
    except Exception:
        pass
    try:
        left_value = complex(sp.N(left, 30))
        right_value = complex(sp.N(right, 30))
    except Exception:
        return False
    return bool(
        math.isfinite(left_value.real)
        and math.isfinite(left_value.imag)
        and math.isfinite(right_value.real)
        and math.isfinite(right_value.imag)
        and _numeric_error(left_value, right_value) <= NUMERIC_REL_TOL
    )


def _parse_limit_target(text):
    """Extract one SymPy-verifiable limit expression."""
    formulas = re.findall(r"\$([^$]+)\$", str(text or "")) or [str(text or "")]
    pattern = re.compile(
        r"\\lim\s*_\s*\{\s*(?P<var>[A-Za-z])\s*\\to\s*"
        r"(?P<point>[^{}]+?)(?:\s*\^\s*\{\s*(?P<direction>[+-])\s*\})?"
        r"\s*\}\s*(?P<body>.+)$"
    )
    for formula in formulas:
        match = pattern.search(formula.strip())
        if not match:
            continue
        body = re.sub(r"\\[,;!]", "", match.group("body")).strip()
        if body:
            return {
                "variable": match.group("var"),
                "point": match.group("point").strip(),
                "direction": match.group("direction"),
                "body": body,
            }
    return None


def _limit_selfcheck(stem, answer, support):
    """Compute a limit with SymPy and compare the candidate answer."""
    sp, symbols, _definitions, _functions, parse = support
    target = _parse_limit_target(stem)
    if target is None:
        return None
    variable = symbols.get(target["variable"], sp.Symbol(target["variable"]))
    try:
        point = parse(target["point"])
        expression = parse(target["body"])
        direction = target.get("direction")
        actual = sp.limit(
            expression,
            variable,
            point,
            dir=direction if direction in {"+", "-"} else "+-",
        )
    except Exception:
        return None
    if actual is sp.nan or actual is sp.zoo or isinstance(actual, sp.AccumBounds):
        conclusion = "\u4e0d\u5b58\u5728"
        if conclusion not in _normalize_math_text(answer):
            reason = "numeric fail: SymPy conclusion is nonexistent"
            return _numeric_result("fail", reason, reason, conclusion)
        reason = "numeric pass: SymPy conclusion is nonexistent"
        return _numeric_result("pass", reason, reason, conclusion)
    try:
        candidate = _parse_answer_expression(answer, parse)
    except Exception:
        candidate = None
    computed = "$%s$" % _normalize_tex_backslashes(sp.latex(actual))
    if candidate is None or not _expressions_match(sp, candidate, actual):
        reason = "numeric fail: SymPy limit is %s" % computed
        return _numeric_result("fail", reason, reason, computed)
    reason = "numeric pass: SymPy limit is %s" % computed
    return _numeric_result("pass", reason, reason, computed)


def _read_latex_bound(text, cursor):
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if cursor >= len(text):
        return None, cursor
    if text[cursor] == "{":
        return _read_latex_group(text, cursor)
    return text[cursor], cursor + 1


def _parse_integral_target(text):
    """Extract one definite or indefinite integral."""
    formulas = re.findall(r"\$([^$]+)\$", str(text or "")) or [str(text or "")]
    for formula in formulas:
        start = formula.find("\\int")
        if start < 0:
            continue
        cursor = start + len("\\int")
        lower = upper = None
        while cursor < len(formula):
            while cursor < len(formula) and formula[cursor].isspace():
                cursor += 1
            if cursor >= len(formula) or formula[cursor] not in "_^":
                break
            marker = formula[cursor]
            value, cursor = _read_latex_bound(formula, cursor + 1)
            if value is None:
                break
            if marker == "_":
                lower = value
            else:
                upper = value
        body_text = formula[cursor:].strip()
        differential = re.search(
            r"(?:\\,|\\;|\\!)?\s*(?:\\mathrm\{\s*d\s*\}|d)\s*([A-Za-z])\s*$",
            body_text,
        )
        if not differential:
            continue
        integrand = body_text[:differential.start()].strip()
        if not integrand:
            continue
        if (lower is None) != (upper is None):
            return None
        return {
            "integrand": integrand,
            "variable": differential.group(1),
            "lower": lower,
            "upper": upper,
            "definite": lower is not None,
        }
    return None


def _integral_selfcheck(stem, answer, support):
    """Verify a definite integral or an antiderivative with SymPy."""
    sp, symbols, _definitions, _functions, parse = support
    target = _parse_integral_target(stem)
    if target is None:
        return None
    variable = symbols.get(target["variable"], sp.Symbol(target["variable"]))
    try:
        integrand = parse(target["integrand"])
        candidate = _parse_answer_expression(answer, parse)
    except Exception:
        return None
    if target["definite"]:
        try:
            lower = parse(target["lower"])
            upper = parse(target["upper"])
            actual = sp.simplify(sp.integrate(integrand, (variable, lower, upper)))
        except Exception:
            return None
        if actual.has(sp.Integral):
            return None
        computed = "$%s$" % _normalize_tex_backslashes(sp.latex(actual))
        if candidate is None or not _expressions_match(sp, candidate, actual):
            reason = "numeric fail: SymPy definite integral is %s" % computed
            return _numeric_result("fail", reason, reason, computed)
        reason = "numeric pass: SymPy definite integral is %s" % computed
        return _numeric_result("pass", reason, reason, computed)
    try:
        antiderivative = sp.integrate(integrand, variable)
    except Exception:
        return None
    if antiderivative.has(sp.Integral):
        return None
    try:
        derivative_matches = (
            candidate is not None
            and _expressions_match(sp, sp.diff(candidate, variable), integrand)
        )
    except Exception:
        derivative_matches = False
    computed_expression = antiderivative + sp.Symbol("C")
    computed = "$%s$" % _normalize_tex_backslashes(sp.latex(computed_expression))
    if not derivative_matches:
        reason = "numeric fail: candidate antiderivative derivative does not match"
        return _numeric_result("fail", reason, reason, computed)
    reason = "numeric pass: candidate antiderivative derivative matches integrand"
    return _numeric_result("pass", reason, reason, computed)


def _derivative_existence_selfcheck(stem, answer, support):
    """Check one-sided difference quotients for first derivative existence."""
    sp, symbols, definitions, _functions, parse = support
    text = str(stem or "")
    if not (
        _parse_target_derivative(text)
        and ("\u5b58\u5728" in text or "\u662f\u5426\u53ef\u5bfc" in text)
    ):
        return None
    target = _parse_target_derivative(text)
    if target is None or target.get("symbolic_order") or int(target.get("order")) != 1:
        return None
    try:
        expression = _resolve_function_expression(target.get("func"), support)
        variable_name = definitions.get(target.get("func"), ("x", ""))[0]
        variable = symbols.get(variable_name, sp.Symbol(variable_name))
        point = parse(target.get("point"))
    except Exception:
        return None
    if expression is None:
        return None
    quotient = (expression - expression.subs(variable, point)) / (variable - point)
    try:
        left = sp.limit(quotient, variable, point, dir="-")
        right = sp.limit(quotient, variable, point, dir="+")
    except Exception:
        return None

    def finite_value(value):
        try:
            number = complex(sp.N(value, 30))
        except Exception:
            return None
        if not (math.isfinite(number.real) and math.isfinite(number.imag)):
            return None
        return number

    left_value = finite_value(left)
    right_value = finite_value(right)
    exists = bool(
        left_value is not None
        and right_value is not None
        and _numeric_error(left_value, right_value) <= NUMERIC_REL_TOL
    )
    nonexistent = "\u4e0d\u5b58\u5728"
    if not exists:
        if nonexistent not in _normalize_math_text(answer):
            reason = "numeric fail: one-sided derivatives differ or do not exist"
            return _numeric_result("fail", reason, reason, nonexistent)
        reason = "numeric pass: one-sided derivatives differ or do not exist"
        return _numeric_result("pass", reason, reason, nonexistent)
    actual = sp.simplify(left)
    computed = "$%s$" % _normalize_tex_backslashes(sp.latex(actual))
    try:
        candidate = _parse_answer_expression(answer, parse)
    except Exception:
        candidate = None
    if candidate is None or not _expressions_match(sp, candidate, actual):
        reason = "numeric fail: one-sided derivatives agree at %s" % computed
        return _numeric_result("fail", reason, reason, computed)
    reason = "numeric pass: one-sided derivatives agree at %s" % computed
    return _numeric_result("pass", reason, reason, computed)


def _function_evaluation_selfcheck(stem, answer, support):
    """Verify an explicit function value at a numeric point."""
    sp, symbols, definitions, _functions, parse = support
    text = str(stem or "")
    calls = []
    for name in definitions:
        pattern = re.compile(
            r"(?<![A-Za-z'])" + re.escape(name)
            + r"\s*\(\s*(?P<point>-?\d+(?:\.\d+)?)\s*\)(?!\s*=)"
        )
        for match in pattern.finditer(text):
            calls.append((name, match.group("point"), match.start()))
    if not calls:
        return None
    name, point_text, _pos = max(calls, key=lambda entry: entry[2])
    try:
        expression = _resolve_function_expression(name, support)
        variable_name = definitions[name][0]
        variable = symbols.get(variable_name, sp.Symbol(variable_name))
        actual = sp.simplify(expression.subs(variable, parse(point_text)))
        candidate = _parse_answer_expression(answer, parse)
    except Exception:
        return None
    computed = "$%s$" % _normalize_tex_backslashes(sp.latex(actual))
    if candidate is None or not _expressions_match(sp, candidate, actual):
        reason = "numeric fail: SymPy value of %s(%s) is %s" % (
            name,
            point_text,
            computed,
        )
        return _numeric_result("fail", reason, reason, computed)
    reason = "numeric pass: SymPy value of %s(%s) is %s" % (
        name,
        point_text,
        computed,
    )
    return _numeric_result("pass", reason, reason, computed)


def _polynomial_value_selfcheck(stem, answer, support):
    """Rebuild an interpolating polynomial and verify a requested value."""
    sp, _symbols, _definitions, _functions, parse = support
    text = str(stem or "")
    degree_map = {"\u4e00": 1, "\u4e8c": 2, "\u4e24": 2, "\u4e09": 3, "\u56db": 4}
    degree_match = re.search(
        "([\u4e00\u4e8c\u4e24\u4e09\u56db])\u6b21\u591a\u9879\u5f0f",
        text,
    )
    if not degree_match:
        return None
    degree = degree_map[degree_match.group(1)]
    constraints = re.findall(
        r"(?<![A-Za-z'])([A-Za-z])\s*\(\s*(-?\d+(?:\.\d+)?)\s*\)"
        r"\s*=\s*(-?\d+(?:\.\d+)?)",
        text,
    )
    if not constraints:
        return None
    name = constraints[0][0]
    points = [
        (float(x), float(y))
        for func, x, y in constraints
        if func == name
    ]
    points = sorted(set(points))
    if len(points) < degree + 1:
        return None
    requests = [
        (match.group("point"), match.start())
        for match in re.finditer(
            r"(?<![A-Za-z'])" + re.escape(name)
            + r"\s*\(\s*(?P<point>-?\d+(?:\.\d+)?)\s*\)(?!\s*=)",
            text,
        )
    ]
    if not requests:
        return None
    point_text, _ = max(requests, key=lambda entry: entry[1])
    variable = sp.Symbol("t")
    coefficients = sp.symbols("a0:%d" % (degree + 1))
    polynomial = sum(
        coefficients[power] * variable ** power
        for power in range(degree + 1)
    )
    equations = [polynomial.subs(variable, x) - y for x, y in points]
    try:
        solutions = sp.solve(equations, coefficients, dict=True)
    except Exception:
        return None
    if len(solutions) != 1 or any(
        symbol not in solutions[0] for symbol in coefficients
    ):
        return None
    polynomial = sp.simplify(polynomial.subs(solutions[0]))
    try:
        actual = sp.simplify(polynomial.subs(variable, parse(point_text)))
        candidate = _parse_answer_expression(answer, parse)
    except Exception:
        return None
    computed = "$%s$" % _normalize_tex_backslashes(sp.latex(actual))
    if candidate is None or not _expressions_match(sp, candidate, actual):
        reason = "numeric fail: interpolating polynomial value is %s" % computed
        return _numeric_result("fail", reason, reason, computed)
    reason = "numeric pass: interpolating polynomial value is %s" % computed
    return _numeric_result("pass", reason, reason, computed)


def _implicit_second_derivative_selfcheck(stem, answer, support):
    """用隐函数求导复核 ``d^2y/dx^2``，不再要求显式给出 y=f(x)。"""
    sp, symbols, definitions, functions, parse = support
    target = re.search(
        r"\\dfrac\s*\{\s*d(?:\s*\^\s*\{?\s*(?P<order>\d+)\s*\}?)?\s*"
        r"(?P<func>[A-Za-z])\s*\}\s*\{\s*d(?P<var>[A-Za-z])"
        r"(?:\s*\^\s*\{?\s*(?P=order)\s*\}?)?\s*\}",
        str(stem or ""),
    )
    if not target:
        return None
    func_name = target.group("func")
    var_name = target.group("var")
    if func_name in definitions:
        return None
    order = int(target.group("order") or 1)
    candidate_expression = _parse_answer_expression(answer, parse)
    if candidate_expression is None:
        return None

    func_symbol = symbols.get(func_name, sp.Symbol(func_name))
    var_symbol = symbols.get(var_name, sp.Symbol(var_name))
    formulas = re.findall(r"\$([^$]+)\$", str(stem or ""))
    for formula in formulas:
        if "=" not in formula:
            continue
        if re.fullmatch(
            rf"\s*{re.escape(func_name)}\s*=\s*"
            rf"{re.escape(func_name)}\s*\(\s*{re.escape(var_name)}\s*\)\s*",
            formula,
        ):
            continue
        lhs_text, rhs_text = formula.split("=", 1)
        if func_name not in lhs_text + rhs_text or var_name not in lhs_text + rhs_text:
            continue
        try:
            lhs = parse(lhs_text)
            rhs = parse(rhs_text)
            relation = sp.simplify(lhs - rhs)
            roots = sp.solve(sp.Eq(relation, 0), func_symbol)
            derivative_expression = sp.simplify(
                sp.idiff(relation, func_symbol, var_symbol, order)
            )
        except Exception:
            continue
        if not roots or derivative_expression is None:
            continue

        if "y>0" in str(stem or "").replace(" ", ""):
            branch = "positive"
        elif "y<0" in str(stem or "").replace(" ", ""):
            branch = "negative"
        else:
            branch = "first"

        differences = []
        for point_value in (sp.Rational(1, 2), sp.Rational(3, 4),
                            sp.Rational(5, 4), sp.Rational(3, 2)):
            root_values = []
            for root in roots:
                try:
                    value = complex(
                        sp.N(root.subs(var_symbol, point_value), 30)
                    )
                except Exception:
                    continue
                if (
                    math.isfinite(value.real)
                    and math.isfinite(value.imag)
                    and abs(value.imag) < 1e-9
                ):
                    root_values.append((value.real, root))
            if not root_values:
                continue
            if branch == "positive":
                _, selected_root = max(root_values, key=lambda item: item[0])
            elif branch == "negative":
                _, selected_root = min(root_values, key=lambda item: item[0])
            else:
                _, selected_root = root_values[0]
            try:
                actual = complex(sp.N(
                    derivative_expression.subs(
                        func_symbol, selected_root
                    ).subs(var_symbol, point_value),
                    30,
                ))
                candidate = complex(sp.N(
                    candidate_expression.subs(
                        func_symbol, selected_root
                    ).subs(var_symbol, point_value),
                    30,
                ))
            except Exception:
                continue
            if not (
                math.isfinite(actual.real)
                and math.isfinite(actual.imag)
                and math.isfinite(candidate.real)
                and math.isfinite(candidate.imag)
            ):
                continue
            differences.append(
                (
                    "%s=%s" % (var_name, sp.N(point_value, 3)),
                    _numeric_error(candidate, actual),
                    candidate,
                    actual,
                )
            )
        if differences:
            worst = max(differences, key=lambda entry: entry[1])
            if worst[1] > 1e-6:
                reason = (
                    "数值自检 fail：隐函数 %s 阶导数在 %s 处候选值 %s，"
                    "独立复算值 %s，相对误差 %.3g"
                    % (order, worst[0], worst[2], worst[3], worst[1])
                )
                return _numeric_result("fail", reason, reason)
            reason = "数值自检通过：隐函数 %s 阶导数，最大相对误差 %.3g" % (
                order,
                worst[1],
            )
            return _numeric_result("pass", reason, reason)
    return None


def _implicit_nth_derivative_selfcheck(stem, answer, support):
    """按 n=1,2,3 复核隐函数在定点处的高阶导数通项。"""
    sp, symbols, definitions, functions, parse = support
    target = _parse_target_derivative(stem)
    if (
        target is None
        or not target.get("symbolic_order")
        or target.get("func") in definitions
    ):
        return None
    func_name = target.get("func")
    order_name = target.get("order")
    candidate_expression = _parse_answer_expression(answer, parse)
    if candidate_expression is None:
        return None

    func_symbol = symbols.get(func_name, sp.Symbol(func_name))
    order_symbol = symbols.get(order_name, sp.Symbol(order_name))
    try:
        point = parse(target.get("point"))
    except Exception:
        return None

    formulas = re.findall(r"\$([^$]+)\$", str(stem or ""))
    for formula in formulas:
        if "=" not in formula:
            continue
        if re.fullmatch(
            rf"\s*{re.escape(func_name)}\s*=\s*"
            rf"{re.escape(func_name)}\s*\(\s*[A-Za-z]\s*\)\s*",
            formula,
        ):
            continue
        lhs_text, rhs_text = formula.split("=", 1)
        if (
            func_name not in lhs_text + rhs_text
            or "x" not in lhs_text + rhs_text
            or order_name not in lhs_text + rhs_text
        ):
            continue
        try:
            relation = sp.simplify(parse(lhs_text) - parse(rhs_text))
        except Exception:
            continue
        differences = []
        for order in (1, 2, 3):
            try:
                relation_for_order = sp.simplify(
                    relation.subs(order_symbol, order)
                )
                x_symbol = symbols.get("x", sp.Symbol("x"))
                roots = sp.solve(
                    sp.Eq(relation_for_order.subs(x_symbol, point), 0),
                    func_symbol,
                )
                root_values = []
                for root in roots:
                    try:
                        value = complex(sp.N(root, 30))
                    except Exception:
                        continue
                    if (
                        math.isfinite(value.real)
                        and math.isfinite(value.imag)
                        and abs(value.imag) < 1e-9
                    ):
                        root_values.append((value.real, root))
                if not root_values:
                    continue
                _, selected_root = max(root_values, key=lambda item: item[0])
                actual = complex(sp.N(
                    sp.idiff(
                        relation_for_order,
                        func_symbol,
                        x_symbol,
                        order,
                    ).subs({
                        x_symbol: point,
                        func_symbol: selected_root,
                    }),
                    30,
                ))
                candidate = complex(sp.N(
                    candidate_expression.subs(order_symbol, order),
                    30,
                ))
            except Exception:
                continue
            if not (
                math.isfinite(actual.real)
                and math.isfinite(actual.imag)
                and math.isfinite(candidate.real)
                and math.isfinite(candidate.imag)
            ):
                continue
            differences.append(
                (
                    "n=%d" % order,
                    _numeric_error(candidate, actual),
                    candidate,
                    actual,
                )
            )
        if differences:
            worst = max(differences, key=lambda entry: entry[1])
            if worst[1] > 1e-6:
                reason = (
                    "数值自检 fail：%s 在 %s 处候选值 %s，独立隐函数求导值 %s，"
                    "相对误差 %.3g"
                    % (
                        worst[0],
                        target.get("point"),
                        worst[2],
                        worst[3],
                        worst[1],
                    )
                )
                return _numeric_result("fail", reason, reason)
            reason = "数值自检通过：隐函数高阶导数通项，最大相对误差 %.3g" % worst[1]
            return _numeric_result("pass", reason, reason)
    return None


def _polynomial_selfcheck(stem, answer, support):
    """由表格点和导数条件重建三次多项式，并复核所有被问到的导数值。"""
    sp, symbols, definitions, functions, parse = support
    text = str(stem or "")
    degree_map = {
        "一": 1,
        "二": 2,
        "两": 2,
        "三": 3,
        "四": 4,
    }
    degree_match = re.search(r"([一二两三四])次多项式", text)
    if not degree_match:
        return None
    degree = degree_map[degree_match.group(1)]

    target_hint = _parse_target_derivative(text)
    if target_hint is None:
        return None
    func_name = target_hint.get("func")
    point_matches = re.findall(
        r"(?<![A-Za-z'])([A-Za-z])\s*\(\s*"
        r"(-?\d+(?:\.\d+)?)\s*\)\s*=\s*"
        r"(-?\d+(?:\.\d+)?)",
        text,
    )
    points = [
        (float(point), float(value))
        for name, point, value in point_matches
        if name == func_name
    ]

    table_points = re.search(r"\$t\s*=\s*([0-9,.\-\s]+)\$", text)
    table_values = re.search(
        r"\$" + re.escape(func_name) + r"\s*=\s*([0-9,.\-\s]+)\$",
        text,
    )
    if table_points and table_values:
        left = [
            float(value)
            for value in re.findall(r"-?\d+(?:\.\d+)?", table_points.group(1))
        ]
        right = [
            float(value)
            for value in re.findall(r"-?\d+(?:\.\d+)?", table_values.group(1))
        ]
        if len(left) == len(right):
            points.extend(zip(left, right))
    points = sorted(set(points))
    if len(points) < 2:
        return None

    variable = sp.Symbol("t")
    coefficients = sp.symbols("a0:%d" % (degree + 1))
    polynomial = sum(
        coefficients[power] * variable ** power
        for power in range(degree + 1)
    )
    equations = [
        polynomial.subs(variable, point) - value
        for point, value in points
    ]
    derivative_constraints = re.finditer(
        r"(?<![A-Za-z])"
        + re.escape(func_name)
        + r"\s*(?P<primes>'+)\s*\(\s*(?P<var>[A-Za-z])\s*\)"
        r"\s*=\s*(?P<rhs>-?\d+(?:\.\d+)?)",
        text,
    )
    for match in derivative_constraints:
        derivative = sp.diff(
            polynomial,
            variable,
            len(match.group("primes")),
        )
        rhs = sp.Float(match.group("rhs"))
        equations.extend((derivative - rhs, derivative.subs(variable, 1) - rhs))

    try:
        solutions = sp.solve(equations, coefficients, dict=True)
    except Exception:
        return None
    if len(solutions) != 1 or any(symbol not in solutions[0] for symbol in coefficients):
        return None
    polynomial = sp.simplify(polynomial.subs(solutions[0]))

    request_patterns = (
        re.compile(
            r"(?<![A-Za-z])(?P<func>[A-Za-z])(?P<primes>'+)\s*"
            r"\(\s*(?P<point>[^)]+)\)"
        ),
        re.compile(
            r"(?<![A-Za-z])(?P<func>[A-Za-z])\s*\^\s*\{\s*"
            r"(?P<order>\d+)\s*\}\s*\(\s*(?P<point>[^)]+)\)"
        ),
    )
    requests = []
    for pattern in request_patterns:
        for match in pattern.finditer(text):
            if match.group("func") != func_name:
                continue
            order = (
                len(match.groupdict().get("primes") or "")
                or int(match.groupdict().get("order") or 0)
            )
            requests.append((order, match.group("point").strip()))
    requests = list(dict.fromkeys(requests))
    if not requests:
        return None

    claims = {}
    for match in re.finditer(
        r"(?<![A-Za-z])(?P<func>[A-Za-z])(?P<primes>'+)\s*"
        r"\(\s*(?P<point>[^)]+)\)\s*=\s*"
        r"(?P<value>[^,，；;$]+)",
        str(answer or ""),
    ):
        if match.group("func") != func_name:
            continue
        try:
            value = parse(match.group("value"))
        except Exception:
            continue
        claims[(len(match.group("primes")), match.group("point").strip())] = value

    differences = []
    for order, point_text in requests:
        claim = claims.get((order, point_text))
        if claim is None:
            continue
        try:
            point = parse(point_text)
            actual = complex(sp.N(
                sp.diff(polynomial, variable, order).subs(variable, point),
                30,
            ))
            candidate = complex(sp.N(claim, 30))
        except Exception:
            continue
        if not (
            math.isfinite(actual.real)
            and math.isfinite(actual.imag)
            and math.isfinite(candidate.real)
            and math.isfinite(candidate.imag)
        ):
            continue
        differences.append(
            (
                "%s^%d(%s)" % (func_name, order, point_text),
                _numeric_error(candidate, actual),
                candidate,
                actual,
            )
        )
    if not differences:
        return None
    worst = max(differences, key=lambda entry: entry[1])
    if worst[1] > 1e-6:
        reason = (
            "数值自检 fail：%s 候选值 %s，由表格点重建多项式得到的值 %s，"
            "相对误差 %.3g"
            % (worst[0], worst[2], worst[3], worst[1])
        )
        return _numeric_result("fail", reason, reason)
    reason = "数值自检通过：多项式插值导数，最大相对误差 %.3g" % worst[1]
    return _numeric_result("pass", reason, reason)


def _piecewise_high_order_selfcheck(stem, answer, support):
    """数值识别 ``x^k sin(1/x)`` 在分段点的高阶导数是否振荡发散。"""
    sp, symbols, definitions, functions, parse = support
    text = str(stem or "")
    if "\\begin{cases}" not in text:
        return None
    oscillation = re.search(
        r"(?:\((?P<paren_var>[A-Za-z])(?P<offset>[+-]\d+)?\)"
        r"|(?P<plain_var>[A-Za-z]))\s*\^\s*"
        r"\{\s*(?P<power>\d+|[A-Za-z])\s*\}\s*\\sin\s*"
        r"\\dfrac\s*\{\s*1\s*\}\s*\{\s*(?P<inner>[^}]+)\s*\}",
        text,
    )
    if not oscillation:
        return None
    var_name = (
        oscillation.group("paren_var")
        or oscillation.group("plain_var")
    )
    offset = int(oscillation.group("offset") or 0)
    center = -offset
    power_name = oscillation.group("power")
    target = _parse_target_derivative(text)
    if target is None or target.get("func") not in {"f", "g"}:
        return None
    try:
        target_center = float(sp.N(parse(target.get("point"))))
    except Exception:
        return None
    if abs(target_center - center) > 1e-12:
        return None
    if power_name.isdigit():
        powers = [int(power_name)]
        if target.get("symbolic_order") or int(target.get("order")) not in powers:
            return None
    else:
        if not target.get("symbolic_order") or target.get("order") != power_name:
            return None
        powers = [3, 4]

    t_symbol = sp.Symbol("t")
    diverges = False
    for power in powers:
        regular_branch = t_symbol ** power * sp.sin(1 / t_symbol)
        quotient = sp.simplify(
            sp.diff(regular_branch, t_symbol, power - 1) / t_symbol
        )
        magnitudes = []
        for scale in (16, 32, 64):
            try:
                value = complex(sp.N(
                    quotient.subs(t_symbol, 1 / (sp.pi * scale)),
                    30,
                ))
                magnitudes.append(abs(value))
            except Exception:
                magnitudes = []
                break
        if (
            len(magnitudes) == 3
            and all(math.isfinite(value) for value in magnitudes)
            and magnitudes[0] > 1e-9
            and magnitudes[1] > magnitudes[0] * 1.4
            and magnitudes[2] > magnitudes[1] * 1.4
        ):
            diverges = True
            break
    if not diverges:
        return None

    plain_answer = _strip_math_wrappers(answer)
    if "不存在" in plain_answer:
        reason = "数值自检通过：分段点处高阶导数差商随尺度振荡发散，不存在"
        return _numeric_result("pass", reason, reason)
    if "存在" in plain_answer:
        reason = (
            "数值自检 fail：分段点处高阶导数差商随尺度振荡发散，候选却判定存在"
        )
        return _numeric_result("fail", reason, reason)
    return None


def _numeric_error(candidate, expected):
    absolute = abs(candidate - expected)
    if abs(expected) < 1e-10:
        return absolute
    return absolute / abs(expected)


def _format_numeric_value(value):
    """把候选/复算值稳定地写进 numeric_detail。"""
    if value is None:
        return "不可算"
    try:
        number = complex(value)
    except (TypeError, ValueError):
        return str(value)
    if not (math.isfinite(number.real) and math.isfinite(number.imag)):
        return "不可算"
    if abs(number.imag) <= 1e-12 * max(abs(number.real), 1.0):
        if abs(number.real) < 5e-13:
            number = 0j
        else:
            number = complex(number.real)
    rendered = "%.7g" % number.real
    if abs(number.imag) > 1e-12 * max(abs(number.real), 1.0):
        rendered += "%+.7gj" % number.imag
    return rendered


def _numeric_detail(label, candidate, independent, reference, error):
    reference_text = (
        _format_numeric_value(reference)
        if reference is not None
        else "无参照"
    )
    return (
        "%s：候选 %s，独立复算值 %s，参照真值 %s，相对误差 %.3g"
        % (
            label,
            _format_numeric_value(candidate),
            _format_numeric_value(independent),
            reference_text,
            error,
        )
    )


def _numeric_note(numeric, proof=False):
    status = (numeric or {}).get("status") or "skip"
    reason = _normalize_tex_backslashes(
        (numeric or {}).get("reason") or (numeric or {}).get("detail") or ""
    )
    if status == "pass":
        return reason or "数值自检通过"
    if status == "fail":
        return ("%s，答案需人工核对" % reason).strip("，")
    detail = (numeric or {}).get("detail") or "skip:no_target"
    if proof:
        return "证明题未做数值自检（原因：%s）" % detail
    return "未通过数值自检（原因：%s），答案需人工核对" % detail


def _set_numeric_check(checks, numeric):
    numeric = numeric or {}
    checks["numeric"] = (numeric or {}).get("status") or "skip"
    checks["numeric_detail"] = (
        (numeric or {}).get("detail")
        or ("pass" if checks["numeric"] == "pass" else "skip:parse_fail")
    )
    if numeric.get("computed_answer"):
        checks["a_result"] = numeric["computed_answer"]
    return checks


def _m59_options(item):
    raw = (item or {}).get("options")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _m59_choice_answer(item, answer):
    text = _strip_math_wrappers(answer).strip()
    match = re.fullmatch(r"(?:选\s*)?([A-Da-d])(?:[.。])?", text)
    if not match:
        return str(answer or "")
    index = ord(match.group(1).upper()) - ord("A")
    options = _m59_options(item)
    return _strip_math_wrappers(options[index]) if 0 <= index < len(options) else str(answer or "")


def _m59_normalize_math(text):
    value = _strip_math_wrappers(text).replace(r"\displaystyle", "")
    value = value.replace(r"\mathrm{d}", " d")
    value = re.sub(r"\\(frac|dfrac|tfrac)\s*(\d)\s*(\d)", lambda m: r"\%s{%s}{%s}" % (m.group(1), m.group(2), m.group(3)), value)
    value = re.sub(r"\\(?P<func>sin|cos|tan|ln|log)\s*\\sqrt\s*\{(?P<arg>[^{}]+)\}", lambda m: r"\%s(\sqrt{%s})" % (m.group("func"), m.group("arg")), value)
    value = re.sub(r"\\(sin|cos|tan|ln|log)\s*\^\s*\{\s*(\d+)\s*\}\s*(\\left\s*\([^)]*\\right\s*\)|[A-Za-z])", lambda m: r"(\%s(%s))^{%s}" % (m.group(1), m.group(3), m.group(2)), value)
    if value.count("[") == value.count("]") and not re.search(r"\[[^\]]*,", value):
        value = value.replace("[", "(").replace("]", ")")
    return value


def _m59_parse(text, support):
    return support[4](_m59_normalize_math(text))


def _m59_numeric_value(expression, substitutions, sp):
    try:
        value = complex(sp.N(expression.subs(substitutions), 50))
    except Exception:
        return None
    if not (math.isfinite(value.real) and math.isfinite(value.imag) and abs(value.imag) <= 1e-9 * max(1.0, abs(value.real))):
        return None
    return complex(value.real)


def _m59_implicit_limit_selfcheck(stem, answer, support):
    sp, symbols, _definitions, _functions, parse = support
    text = str(stem or "")
    output_match = re.search(r"\$?\s*([A-Za-z])\s*=\s*f\s*\(\s*([A-Za-z])\s*\)\s*\$?", text)
    if not output_match or not re.search(r"\\lim", text):
        return None
    y_name, x_name = output_match.groups()
    relation = None
    for formula in re.findall(r"\$([^$]+)\$", text):
        if "=" not in formula or y_name not in formula or x_name not in formula:
            continue
        if re.fullmatch(r"\s*%s\s*=\s*f\s*\(\s*%s\s*\)\s*" % (re.escape(y_name), re.escape(x_name)), formula):
            continue
        lhs_text, rhs_text = formula.split("=", 1)
        try:
            relation = sp.simplify(_m59_parse(lhs_text, support) - _m59_parse(rhs_text, support))
            break
        except Exception:
            continue
    if relation is None:
        return None
    point = sp.Integer(0)
    y_symbol = symbols.get(y_name, sp.Symbol(y_name))
    x_symbol = symbols.get(x_name, sp.Symbol(x_name))
    try:
        roots = sp.solve(relation.subs(x_symbol, point), y_symbol)
        derivative = sp.idiff(relation, y_symbol, x_symbol, 1)
    except Exception:
        return None
    candidate = _parse_answer_expression(_m59_normalize_math(answer), parse)
    candidate_value = _m59_numeric_value(candidate, {}, sp) if candidate is not None else None
    evaluations = []
    for root in roots:
        try:
            value = complex(sp.N(derivative.subs(y_symbol, root).subs(x_symbol, point), 40))
            if math.isfinite(value.real) and abs(value.imag) < 1e-9:
                evaluations.append(complex(value.real))
        except Exception:
            continue
    if candidate_value is None or not evaluations:
        return None
    independent = min(evaluations, key=lambda value: _numeric_error(candidate_value, value))
    error = _numeric_error(candidate_value, independent)
    detail = "implicit f'(0): candidate=%s independent=%s relative_error=%.3g" % (_format_numeric_value(candidate_value), _format_numeric_value(independent), error)
    if error > NUMERIC_REL_TOL:
        reason = "numeric fail: " + detail
        return _numeric_result("fail", reason, reason)
    reason = "numeric pass: " + detail
    return _numeric_result("pass", reason, reason, computed_answer="$%s$" % sp.latex(sp.simplify(candidate)))


def _m59_extrema_selfcheck(item, stem, answer, support):
    sp, symbols, _definitions, _functions, parse = support
    plain = _strip_math_wrappers(_m59_choice_answer(item, answer))
    if re.search("\u4e0d\u662f\u6781\u503c|\u975e\u6781\u503c|\u65e0\u6781\u503c|\u90fd\u4e0d\u662f", plain):
        candidate = "neither"
    elif "\u6781\u5927" in plain:
        candidate = "maximum"
    elif "\u6781\u5c0f" in plain:
        candidate = "minimum"
    else:
        return None
    points = list(re.finditer(r"(?<![A-Za-z])x\s*=\s*(?P<point>-?\d+(?:\.\d+)?)", str(stem or "")))
    if not points:
        return None
    point_text = points[-1].group("point")
    point = _m59_parse(point_text, support)
    variable = symbols.get("x", sp.Symbol("x"))
    expression = _resolve_function_expression("f", support)
    left_values = []
    right_values = []
    if expression is not None:
        point_value = _m59_numeric_value(expression, {variable: point}, sp)
        for offset in (1e-3, 5e-3, 1e-2):
            left = _m59_numeric_value(expression, {variable: point - sp.Float(offset, 30)}, sp)
            right = _m59_numeric_value(expression, {variable: point + sp.Float(offset, 30)}, sp)
            if left is not None:
                left_values.append(left)
            if right is not None:
                right_values.append(right)
    else:
        base_match = re.search(r"f\s*\(\s*%s\s*\)\s*=\s*(?P<value>-?\d+(?:\.\d+)?)" % re.escape(point_text), str(stem or ""))
        ratio_match = re.search(r"\\frac\s*\{\s*f\s*\(\s*x\s*\)\s*\}\s*\{(?P<den>[^{}]+)\}[^=]*=\s*(?P<limit>-?\d+(?:\.\d+)?)", str(stem or ""))
        if not base_match or not ratio_match:
            return None
        point_value = float(sp.N(_m59_parse(base_match.group("value"), support)))
        denominator = _m59_parse(ratio_match.group("den"), support)
        ratio = float(sp.N(_m59_parse(ratio_match.group("limit"), support)))
        for offset in (1e-3, 5e-3, 1e-2):
            step = sp.Float(offset, 30)
            left = _m59_numeric_value(ratio * denominator, {variable: point - step}, sp)
            right = _m59_numeric_value(ratio * denominator, {variable: point + step}, sp)
            if left is not None:
                left_values.append(point_value + left)
            if right is not None:
                right_values.append(point_value + right)
    if not left_values or not right_values or point_value is None:
        return None
    point_value = complex(point_value).real
    left_values = [complex(value).real for value in left_values]
    right_values = [complex(value).real for value in right_values]
    tolerance = 1e-9 * max(1.0, abs(point_value))
    if all(value > point_value + tolerance for value in left_values) and all(value > point_value + tolerance for value in right_values):
        actual = "minimum"
    elif all(value < point_value - tolerance for value in left_values) and all(value < point_value - tolerance for value in right_values):
        actual = "maximum"
    else:
        actual = "neither"
    actual_text = {"minimum": "\u6781\u5c0f\u503c", "maximum": "\u6781\u5927\u503c", "neither": "\u4e0d\u662f\u6781\u503c"}[actual]
    candidate_text = {"minimum": "\u6781\u5c0f\u503c", "maximum": "\u6781\u5927\u503c", "neither": "\u4e0d\u662f\u6781\u503c"}[candidate]
    detail = "extrema at %s: f=%s left=%s right=%s independent=%s candidate=%s" % (point_text, _format_numeric_value(point_value), ",".join(_format_numeric_value(v) for v in left_values), ",".join(_format_numeric_value(v) for v in right_values), actual_text, candidate_text)
    if actual != candidate:
        reason = "numeric fail: " + detail
        return _numeric_result("fail", reason, reason)
    reason = "numeric pass: " + detail
    return _numeric_result("pass", reason, reason)


def _m59_integrals(text):
    source = str(text or "")
    parsed = []
    for start in re.finditer(r"\\int(?![A-Za-z])", source):
        index = start.end()
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source) or source[index] != "_":
            continue
        index += 1
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source) or source[index] != "{":
            continue
        lower, index = _read_latex_group(source, index)
        if lower is None:
            continue
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source) or source[index] != "^":
            continue
        index += 1
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source) or source[index] != "{":
            continue
        upper, index = _read_latex_group(source, index)
        if upper is None:
            continue
        differential = re.search(r"\\mathrm\s*\{\s*d\s*\}\s*([A-Za-z])|(?:\\,\s*)?d\s*([A-Za-z])", source[index:])
        if not differential:
            continue
        body = source[index:index + differential.start()].strip()
        if body:
            parsed.append({"lower": lower, "upper": upper, "body": body, "var": differential.group(1) or differential.group(2)})
    return parsed


def _m59_eval_integral(parts, support, substitutions=None, constraint_stem=""):
    sp, symbols, _definitions, functions, _parse = support
    variable = symbols.get(parts["var"], sp.Symbol(parts["var"]))
    substitutions = substitutions or {}
    try:
        lower = _m59_parse(parts["lower"], support).subs(substitutions)
        upper = _m59_parse(parts["upper"], support).subs(substitutions)
        integrand = _m59_parse(parts["body"], support)
    except Exception:
        return None
    representative = _resolve_function_expression("f", support)
    if representative is None:
        text = str(constraint_stem or "")
        variable_for_f = symbols.get("x", sp.Symbol("x"))
        if re.search(r"f''\s*\(\s*x\s*\)\s*>\s*0", text) and re.search(r"f'\s*\(\s*x\s*\)\s*<\s*0", text):
            representative = 1 + (variable_for_f - 2) ** 2
        elif re.search(r"f'\s*\(\s*x\s*\)\s*<\s*0", text):
            representative = sp.exp(-variable_for_f)
    for function in list(functions.values()):
        for call in list(integrand.atoms(function)):
            if call.func.__name__ == "f" and representative is not None:
                integrand = integrand.subs(call, representative.subs(variable, call.args[0]))
    try:
        actual = sp.integrate(integrand, (variable, lower, upper))
        if not actual.has(sp.Integral):
            value = complex(sp.N(actual, 35))
            if math.isfinite(value.real) and abs(value.imag) < 1e-9:
                return complex(value.real)
    except Exception:
        pass
    if _MPMATH is None:
        return None
    try:
        function = sp.lambdify(variable, integrand, modules=["mpmath"])
        value = complex(_MPMATH.quad(function, [float(sp.N(lower, 30)), float(sp.N(upper, 30))]))
        if math.isfinite(value.real) and abs(value.imag) < 1e-9:
            return complex(value.real)
    except Exception:
        return None
    return None


_M59_ORDER_TOKEN = r"(?:\\alpha|\\beta|\\gamma|\\theta|\\lambda|[A-Za-z](?:_\{?\d+\}?)?)"


def _m59_order_name(token):
    return re.sub(r"\s+", "", str(token or "").replace(chr(92), "").replace("{", "").replace("}", ""))


def _m59_order_chain(item, stem, answer):
    text = _strip_math_wrappers(_m59_choice_answer(item, answer))
    relation = re.search(r"(?P<chain>%s(?:\s*(?:<|>|\\lt|\\gt)\s*%s)+)" % (_M59_ORDER_TOKEN, _M59_ORDER_TOKEN), text)
    if relation:
        raw = relation.group("chain")
        names = [_m59_order_name(token) for token in re.findall(_M59_ORDER_TOKEN, raw)]
        operators = re.findall(r"<|>|\\lt|\\gt", raw)
        return names, bool(operators) and all(operator in {">", r"\gt"} for operator in operators)
    names = []
    for token in re.findall(_M59_ORDER_TOKEN, text):
        name = _m59_order_name(token)
        if name not in names:
            names.append(name)
    if len(names) < 2 or not re.search("\u4ece\u4f4e\u5230\u9ad8|\u4ece\u5c0f\u5230\u5927|\u4f9d\u6b21|\u6b21\u5e8f|\u6392\u5217|\u6392\u5e8f|\u540e\u9762.*\u9ad8\u9636", str(stem or "")):
        return None
    return names, bool(re.search("\u540e\u9762.*\u9ad8\u9636|\u4ece\u9ad8\u9636\u5230\u4f4e\u9636|\u4ece\u5927\u5230\u5c0f", str(stem or "")))


def _m59_quantity_definitions(stem):
    pattern = re.compile(r"(?<![A-Za-z])(?P<name>%s)\s*=" % _M59_ORDER_TOKEN)
    matches = list(pattern.finditer(str(stem or "")))
    definitions = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(str(stem or ""))
        body = str(stem or "")[match.end():end].strip()
        body = re.split("\u5219\\s*\\(|\u6392\u5217\u8d77\u6765|\u4f7f\u6392\u5728|\u6b63\u786e\u7684\u6392\u5217\u6b21\u5e8f", _strip_math_wrappers(body), maxsplit=1)[0]
        body = re.sub(r"[\s,\uff0c\u3002\uff1b;.]+$", "", body)
        if body:
            definitions[_m59_order_name(match.group("name"))] = body
    return definitions


def _m59_eval_quantity(body, support, substitutions, constraint_stem=""):
    sp, symbols, _definitions, functions, _parse = support
    integrals = _m59_integrals(body)
    if integrals:
        return _m59_eval_integral(integrals[0], support, substitutions, constraint_stem)
    try:
        expression = _m59_parse(body, support)
    except Exception:
        return None
    representative = _resolve_function_expression("f", support)
    if representative is None:
        text = str(constraint_stem or "")
        variable = symbols.get("x", sp.Symbol("x"))
        if re.search(r"f''\s*\(\s*x\s*\)\s*>\s*0", text) and re.search(r"f'\s*\(\s*x\s*\)\s*<\s*0", text):
            representative = 1 + (variable - 2) ** 2
        elif re.search(r"f'\s*\(\s*x\s*\)\s*<\s*0", text):
            representative = sp.exp(-variable)
        elif re.search(r"f'\s*\(\s*x\s*\)\s*>\s*0", text):
            representative = sp.exp(variable)
    for function in list(functions.values()):
        for call in list(expression.atoms(function)):
            if call.func.__name__ == "f" and representative is not None:
                variable = symbols.get("x", sp.Symbol("x"))
                expression = expression.subs(call, representative.subs(variable, call.args[0]))
    return _m59_numeric_value(expression, substitutions, sp)


def _m59_ordering_selfcheck(item, stem, answer, support):
    chain = _m59_order_chain(item, stem, answer)
    if chain is None:
        return None
    names, descending = chain
    definitions = _m59_quantity_definitions(stem)
    if not all(name in definitions for name in names):
        return None
    sp = support[0]
    scenarios = [{"x": 0.01, "a": 0.1, "b": 1.0, "n": 10.0}, {"x": 0.02, "a": 0.4, "b": 1.4, "n": 20.0}, {"x": 0.04, "a": 0.7, "b": 1.8, "n": 30.0}]
    samples = []
    for scenario in scenarios:
        substitutions = {support[1][name]: sp.Float(value, 30) for name, value in scenario.items() if name in support[1]}
        values = {name: _m59_eval_quantity(definitions[name], support, substitutions, constraint_stem=stem) for name in names}
        if any(value is None for value in values.values()):
            continue
        ordered = sorted(names, key=lambda name: complex(values[name]).real, reverse=descending)
        if ordered != names:
            reason = "numeric fail: ordering mismatch expected=%s actual=%s values=%s" % (names, ordered, {name: _format_numeric_value(values[name]) for name in names})
            return _numeric_result("fail", reason, reason)
        samples.append(values)
    if len(samples) < 2:
        return None
    reason = "numeric pass: ordering in %d samples %s" % (len(samples), {name: _format_numeric_value(samples[0][name]) for name in names})
    return _numeric_result("pass", reason, reason)


def _m59_limit_parts(stem):
    start = re.search(r"\\lim\s*_\s*\{\s*(?P<var>[A-Za-z])\s*\\to\s*(?P<point>[^}]+?)\s*\}", str(stem or ""))
    if not start:
        return None
    tail = str(stem or "")[start.end():]
    depth = 0
    stop = len(tail)
    for index, char in enumerate(tail):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        elif char == "=" and depth == 0:
            stop = index
            break
    return start.group("var"), start.group("point"), tail[:stop].strip()


def _m59_limit_selfcheck(stem, answer, support):
    parts = _m59_limit_parts(stem)
    if parts is None:
        return None
    sp, symbols, _definitions, _functions, parse = support
    variable = symbols.get(parts[0], sp.Symbol(parts[0]))
    try:
        point = _m59_parse(parts[1].replace("+", ""), support)
        expression = _m59_parse(parts[2], support)
        candidate = _parse_answer_expression(_m59_normalize_math(answer), parse)
    except Exception:
        return None
    candidate_value = _m59_numeric_value(candidate, {}, sp) if candidate is not None else None
    if candidate_value is None:
        return None
    estimates = []
    for step_value in (1e-3, 1e-4):
        step = sp.Float(step_value, 40)
        try:
            left = complex(sp.N(expression.subs(variable, point - step), 40))
            right = complex(sp.N(expression.subs(variable, point + step), 40))
        except Exception:
            continue
        if math.isfinite(left.real) and math.isfinite(right.real) and abs(left.imag) < 1e-9 and abs(right.imag) < 1e-9:
            estimates.append((left + right) / 2)
    if not estimates:
        return None
    errors = [_numeric_error(candidate_value, value) for value in estimates]
    worst = max(errors)
    independent = estimates[errors.index(worst)]
    detail = "limit candidate=%s independent=%s relative_error=%.3g" % (_format_numeric_value(candidate_value), _format_numeric_value(independent), worst)
    if worst > LIMIT_NUMERIC_TOL:
        reason = "numeric fail: " + detail
        return _numeric_result("fail", reason, reason)
    reason = "numeric pass: " + detail
    return _numeric_result("pass", reason, reason, computed_answer="$%s$" % sp.latex(sp.simplify(candidate)))


def _m59_integral_selfcheck(stem, answer, support):
    sp = support[0]
    candidate = _parse_answer_expression(_m59_normalize_math(answer), support[4])
    candidate_value = _m59_numeric_value(candidate, {}, sp) if candidate is not None else None
    if candidate_value is None:
        return None
    checked = []
    for parts in _m59_integrals(stem):
        try:
            if _m59_parse(parts["lower"], support).free_symbols or _m59_parse(parts["upper"], support).free_symbols:
                continue
        except Exception:
            continue
        value = _m59_eval_integral(parts, support)
        if value is None:
            continue
        if "面积" in str(stem or ""):
            value = abs(value)
        checked.append(value)
    if not checked:
        return None
    independent = min(checked, key=lambda value: _numeric_error(candidate_value, value))
    error = _numeric_error(candidate_value, independent)
    detail = "integral candidate=%s independent=%s relative_error=%.3g" % (_format_numeric_value(candidate_value), _format_numeric_value(independent), error)
    if error > NUMERIC_REL_TOL:
        reason = "numeric fail: " + detail
        return _numeric_result("fail", reason, reason)
    reason = "numeric pass: " + detail
    return _numeric_result("pass", reason, reason, computed_answer="$%s$" % sp.latex(sp.simplify(candidate)))


def _numeric_selfcheck(item, question):
    try:
        return _numeric_selfcheck_impl(item, question)
    except Exception as exc:
        return _numeric_result(
            "skip",
            "skip:parse_fail",
            "数值自检解析失败：%s" % str(exc)[:180],
        )


def _numeric_selfcheck_impl(item, question):
    """对可数值化题目做独立特殊值/高阶导数复算。"""
    stem = str((item or {}).get("stem") or "")
    answer = str((item or {}).get("answer") or "")
    if _is_proof_type((item or {}).get("type")):
        return _numeric_result(
            "skip",
            "skip:qualitative",
            "proof question",
        )

    support = _new_sympy_support(stem, answer)
    if support is None:
        return _numeric_result(
            "skip",
            "skip:no_sympy",
            "当前运行环境无法导入 sympy",
        )
    sp, symbols, definitions, functions, parse = support
    for name in re.findall(r"(?<![A-Za-z])([A-Za-z])\s*\(", stem):
        if len(name) == 1 and name not in symbols and name not in functions:
            functions[name] = sp.Function(name)
    for specialized_check in (
        lambda _stem, _answer, _support: _m59_ordering_selfcheck(item, _stem, _answer, _support),
        lambda _stem, _answer, _support: _m59_extrema_selfcheck(item, _stem, _answer, _support),
        _m59_implicit_limit_selfcheck,
        _m59_limit_selfcheck,
        _m59_integral_selfcheck,
        _piecewise_high_order_selfcheck,
        _implicit_second_derivative_selfcheck,
        _implicit_nth_derivative_selfcheck,
        _polynomial_selfcheck,
    ):
        try:
            result = specialized_check(stem, answer, support)
        except Exception:
            result = None
        if result is not None:
            return result
    qualitative_reason = _qualitative_skip_reason(stem, answer)
    if qualitative_reason:
        return _numeric_result(
            "skip",
            qualitative_reason,
            "定性题，未识别到可比较的具体数值或闭式表达式",
        )
    target = _parse_target_derivative(stem)
    if target is None:
        return _numeric_result(
            "skip",
            "skip:no_target",
            "未识别到可复算的导数目标",
        )

    try:
        expression = _resolve_function_expression(target.get("func"), support)
    except Exception:
        expression = None
    if expression is None:
        try:
            relation_failure = _symbolic_relation_failure(stem, target, answer, support)
        except Exception:
            relation_failure = ""
        if relation_failure:
            return _numeric_result("fail", relation_failure, relation_failure)
        return _numeric_result(
            "skip",
            "skip:no_expression",
            "函数定义不足以独立求值",
        )

    try:
        variable = symbols.get(
            definitions.get(target.get("func"), ("x", ""))[0],
            sp.Symbol("x"),
        )
        point = parse(target.get("point"))
        answer_expression = _parse_answer_expression(answer, parse)
    except Exception as exc:
        return _numeric_result(
            "skip",
            "skip:parse_fail",
            "候选答案或目标表达式无法安全数值化：%s" % str(exc)[:180],
        )
    if answer_expression is None:
        return _numeric_result(
            "skip",
            "skip:parse_fail",
            "候选答案表达式无法安全数值化",
        )

    order_symbol = None
    if target.get("symbolic_order"):
        order_symbol = symbols.get(
            target.get("order"), sp.Symbol(target.get("order"))
        )
        orders = [2, 3]
    else:
        try:
            orders = [int(target.get("order"))]
        except (TypeError, ValueError):
            return _numeric_result(
                "skip",
                "skip:parse_fail",
                "无法确定导数阶数",
            )

    parameter_symbols = (
        answer_expression.free_symbols
        | expression.free_symbols
        | point.free_symbols
    )
    parameter_symbols = sorted(
        [
            symbol
            for symbol in parameter_symbols
            if symbol != variable and symbol != order_symbol
        ],
        key=lambda symbol: symbol.name,
    )
    parameter_samples = [
        {
            symbol: sp.Float(0.7 + 0.6 * sample_index + 0.2 * position)
            for position, symbol in enumerate(parameter_symbols)
        }
        for sample_index in range(3)
    ]

    differences = []
    candidate_texts = _answer_expression_candidates(answer)
    for order in orders:
        expression_for_order = expression
        if order_symbol is not None:
            expression_for_order = expression.subs(order_symbol, order)
        for sample_index, sample in enumerate(parameter_samples, start=1):
            try:
                point_value = point.subs(sample)
            except Exception:
                continue

            candidate_values = []
            for candidate_text in candidate_texts:
                try:
                    candidate_expression = parse(candidate_text)
                    if order_symbol is not None:
                        candidate_expression = candidate_expression.subs(
                            order_symbol,
                            order,
                        )
                    candidate = candidate_expression.subs(sample).subs(
                        variable,
                        point_value,
                    )
                    candidate_value = complex(sp.N(candidate, 30))
                except Exception:
                    continue
                if (
                    math.isfinite(candidate_value.real)
                    and math.isfinite(candidate_value.imag)
                ):
                    candidate_values.append(candidate_value)
            if not candidate_values:
                continue
            candidate_value = candidate_values[0]
            candidate_unstable = any(
                _numeric_error(value, candidate_value) > NUMERIC_REL_TOL
                for value in candidate_values[1:]
            )

            analytic_value = None
            try:
                derivative = sp.diff(
                    expression_for_order, variable, order
                ).subs(sample).subs(variable, point_value)
                analytic_value = complex(sp.N(derivative, 30))
                if not (
                    math.isfinite(analytic_value.real)
                    and math.isfinite(analytic_value.imag)
                ):
                    analytic_value = None
            except Exception:
                analytic_value = None
            finite_value = _finite_difference_derivative(
                sp,
                expression_for_order.subs(sample),
                variable,
                point_value,
                order,
            )
            independent_value = (
                analytic_value if analytic_value is not None else finite_value
            )
            if independent_value is None:
                continue
            reference_value = finite_value
            reference_unstable = False
            if analytic_value is not None and finite_value is not None:
                reference_unstable = (
                    _numeric_error(analytic_value, finite_value)
                    > NUMERIC_REL_TOL
                )
            relative_error = _numeric_error(candidate_value, independent_value)
            label = "n=%s/第%d组" % (order, sample_index)
            differences.append(
                (
                    label,
                    relative_error,
                    candidate_value,
                    independent_value,
                    reference_value,
                    candidate_unstable,
                    reference_unstable,
                )
            )

    if not differences:
        try:
            relation_failure = _symbolic_relation_failure(stem, target, answer, support)
        except Exception:
            relation_failure = ""
        if relation_failure:
            return _numeric_result("fail", relation_failure, relation_failure)
        return _numeric_result(
            "skip",
            "skip:parse_fail",
            "独立求值未得到有限值",
        )

    unstable_entries = [
        entry for entry in differences
        if entry[1] > NUMERIC_REL_TOL and (entry[5] or entry[6])
    ]
    unstable = (
        max(
            unstable_entries,
            key=lambda entry: (entry[1], differences.index(entry)),
        )
        if unstable_entries
        else None
    )
    if unstable is not None:
        reason = _numeric_detail(
            unstable[0],
            unstable[2],
            unstable[3],
            unstable[4],
            unstable[1],
        )
        reason = "skip:unstable：" + reason
        return _numeric_result(
            "skip",
            reason,
            reason + "；候选答案或独立复算路径不稳定",
        )

    worst = max(
        differences,
        key=lambda entry: (entry[1], differences.index(entry)),
    )
    detail = _numeric_detail(
        worst[0],
        worst[2],
        worst[3],
        worst[4],
        worst[1],
    )
    computed_answer = ""
    if not target.get("symbolic_order"):
        try:
            computed_expression = sp.diff(
                expression,
                variable,
                orders[0],
            ).subs(variable, point)
            computed_answer = "$%s$" % _normalize_tex_backslashes(
                sp.latex(computed_expression)
            )
        except Exception:
            computed_answer = ""
    if worst[1] > NUMERIC_REL_TOL:
        reason = "数值自检 fail：%s" % detail
        return _numeric_result(
            "fail",
            reason,
            reason,
            computed_answer=computed_answer,
        )
    reason = "数值自检通过：%s" % detail
    return _numeric_result(
        "pass",
        reason,
        reason,
        computed_answer=computed_answer,
    )


def _verify_variants(items, question, key, base=None, model=None):
    """单次 AI 复核，最多 4 路并发；只返回收下的题。"""
    values = list(items or [])
    if not values:
        return []
    with ThreadPoolExecutor(max_workers=VARIANT_VERIFY_WORKERS) as pool:
        futures = [
            pool.submit(_verify_variant, item, question, key, base, model)
            for item in values
        ]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except Exception as exc:
                results.append({
                    "verdict": "unsure",
                    "correct_answer": "",
                    "key_conclusion": "",
                    "reason": "独立校验失败：%s" % _err(exc, key),
                    "fix_solution": [],
                })
    checked = [
        _apply_variant_verification(item, result, question=question)
        for item, result in zip(values, results)
    ]
    return [
        item for item in checked
        if item.get("verify_status") in VARIANT_ACCEPTED_STATUSES
    ]


def _program_answer_text(numeric, candidate_answer):
    """通道 A 有独立表达式时优先用它的结果。"""
    return (
        str((numeric or {}).get("computed_answer") or "").strip()
        or str(candidate_answer or "").strip()
    )


def _answers_equivalent(left, right, question=None, item=None):
    """用规范化、SymPy 化简和数值容差比较两个答案。"""
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return False
    if _normalize_math_text(left_text) == _normalize_math_text(right_text):
        return True

    support = _new_sympy_support(
        "%s\n%s"
        % (
            (question or {}).get("stem") or "",
            (item or {}).get("stem") or "",
        ),
        left_text + " " + right_text,
    )
    if support is None:
        return False
    sp, _symbols, _definitions, _functions, parse = support
    expressions = []
    for answer in (left_text, right_text):
        expression = None
        for candidate in _answer_expression_candidates(answer):
            try:
                expression = parse(candidate)
                break
            except Exception:
                continue
        if expression is None:
            return False
        expressions.append(expression)

    try:
        difference = sp.simplify(expressions[0] - expressions[1])
        if difference == 0:
            return True
        left_value = complex(sp.N(expressions[0], 30))
        right_value = complex(sp.N(expressions[1], 30))
    except Exception:
        return False
    return (
        math.isfinite(left_value.real)
        and math.isfinite(left_value.imag)
        and math.isfinite(right_value.real)
        and math.isfinite(right_value.imag)
        and _numeric_error(left_value, right_value) <= NUMERIC_REL_TOL
    )


def _ai_key_conclusion(result):
    """提取 AI 核验中可供人工复核的关键结论。"""
    result = result or {}
    conclusion = _clean_verification_text(result.get("key_conclusion"))
    if conclusion and (
        _answer_has_concrete_math(conclusion)
        or re.search(
            r"存在|不存在|成立|无解|唯一|单调|连续|可导|收敛|发散|最[大小]值",
            conclusion,
        )
    ):
        return conclusion

    correct_answer = str(result.get("correct_answer") or "").strip()
    if correct_answer:
        return correct_answer

    reason = _clean_verification_text(result.get("reason"))
    claims = _claims_in_reason(reason)
    if claims:
        return claims[0]
    if _answer_has_concrete_math(reason):
        return reason
    if re.search(
        r"(?:结论|因此|所以|故)[^。；;\n]{0,80}"
        r"(?:存在|不存在|成立|无解|唯一|单调|连续|可导|收敛|发散)",
        reason,
    ):
        return reason
    return ""


def _drop_variant(item, note, checks):
    out = dict(item)
    checks = dict(checks or _verification_checks("single"))
    checks["gate"] = "dropped"
    checks["drop_reason"] = _normalize_tex_backslashes(str(note or "").strip())
    out["verify_status"] = "dropped"
    out["verify_note"] = checks["drop_reason"]
    out["verify_checks"] = checks
    return out


def _apply_variant_verification(
    item,
    result,
    peer_result=None,
    question=None,
    numeric=None,
):
    """合并通道 A/B；A 跳过时还必须通过通道 C 的第二次 AI 核验。"""
    out = dict(item)
    question = question or {}
    candidate_answer = str(out.get("answer") or "").strip()
    verdict = str((result or {}).get("verdict") or "").strip().lower()
    peer_verdict = str(
        (peer_result or {}).get("verdict") or ""
    ).strip().lower()
    ai_answer = _normalize_tex_backslashes(
        str((result or {}).get("correct_answer") or "").strip()
    )
    checks = _verification_checks("single")
    checks.update({
        "ai": verdict or "unsure",
        "ai_answer": ai_answer,
        "ai_second": peer_verdict if peer_result is not None else "",
    })
    if peer_result is not None:
        checks["ai_second_answer"] = _normalize_tex_backslashes(
            str(peer_result.get("correct_answer") or "").strip()
        )
        checks["ai_second_key_conclusion"] = _ai_key_conclusion(peer_result)
        checks["double"] = (
            "consistent"
            if _verification_results_consistent(
                result,
                peer_result,
                question,
                out,
            )
            else "inconsistent"
        )

    if numeric is None:
        numeric = _numeric_selfcheck(out, question)
    _set_numeric_check(checks, numeric)

    if numeric.get("status") == "pass":
        program_answer = _program_answer_text(numeric, candidate_answer)
        ai_comparison_answer = ai_answer or _ai_key_conclusion(result)
        out["answer"] = program_answer
        checks["a_result"] = program_answer
        checks["answer_source"] = (
            "sympy" if numeric.get("computed_answer") else "sympy_verified"
        )
        agrees = bool(
            verdict == "ok"
            and ai_comparison_answer
            and _answers_equivalent(
                program_answer,
                ai_comparison_answer,
                question,
                out,
            )
        )
        if agrees:
            out["verify_status"] = "ok"
            out["verify_note"] = _numeric_note(numeric)
            checks["gate"] = "ok"
            checks["double"] = "single"
        else:
            out["verify_status"] = "corrected"
            out["verify_note"] = (
                "程序可验算，答案已采用 SymPy 复算值；"
                "AI 核验结论与程序结果不完全一致。"
            )
            checks["gate"] = "corrected"
            checks["double"] = "single"
        out["verify_checks"] = checks
        return out

    if numeric.get("status") == "fail" and numeric.get("computed_answer"):
        program_answer = str(numeric.get("computed_answer") or "").strip()
        corrected = dict(out)
        corrected["answer"] = program_answer
        corrected_numeric = _numeric_selfcheck(corrected, question)
        if corrected_numeric.get("status") == "pass":
            _set_numeric_check(checks, corrected_numeric)
            checks["a_result"] = _program_answer_text(
                corrected_numeric,
                program_answer,
            )
            checks["answer_source"] = "sympy"
            corrected["verify_status"] = "corrected"
            corrected["verify_note"] = (
                "候选答案与程序复算不一致，已用 SymPy 结果覆盖并重新通过程序验算。"
            )
            checks["gate"] = "corrected"
            corrected["verify_checks"] = checks
            return corrected
        _set_numeric_check(checks, corrected_numeric)
        return _drop_variant(
            out,
            "程序复算得到的覆盖答案仍未通过复验，已丢弃",
            checks,
        )

    if numeric.get("status") == "skip":
        conclusion = _ai_key_conclusion(result)
        peer_conclusion = _ai_key_conclusion(peer_result)
        if (
            verdict == "ok"
            and peer_verdict == "ok"
            and conclusion
            and peer_conclusion
            and checks["double"] == "consistent"
        ):
            out["verify_status"] = "ok_unproven"
            out["verify_note"] = (
                "程序无法验算；两次 AI 核验均为 ok，且关键结论一致。"
            )
            checks["gate"] = "ok_unproven"
            checks["answer_source"] = "ai_two_pass"
            checks["ai_key_conclusion"] = conclusion
            out["verify_checks"] = checks
            return out
        return _drop_variant(
            out,
            "程序无法验算，两次 AI 核验未同时通过或关键结论不一致，已丢弃",
            checks,
        )

    return _drop_variant(
        out,
        "程序复算与 AI 结论冲突或均无法确认，已丢弃",
        checks,
    )

def _verify_summary(
    items,
    dropped=0,
    rounds_used=0,
    short_of_target=False,
    repair_calls=0,
):
    values = list(items or [])
    numeric_pass = sum((item.get("verify_checks") or {}).get("numeric") == "pass" for item in values)
    numeric_fail = sum((item.get("verify_checks") or {}).get("numeric") == "fail" for item in values)
    numeric_skip = sum((item.get("verify_checks") or {}).get("numeric") == "skip" for item in values)
    return {
        "total": len(values),
        "ok": sum(item.get("verify_status") == "ok" for item in values),
        "corrected": sum(
            item.get("verify_status") == "corrected" for item in values
        ),
        "ok_unproven": sum(
            item.get("verify_status") == "ok_unproven" for item in values
        ),
        "repaired": sum(
            item.get("verify_status") == "repaired" for item in values
        ),
        "repaired": sum(item.get("verify_status") == "repaired" for item in values),
        "numeric_checked": numeric_pass + numeric_fail,
        "numeric_skip": numeric_skip,
        "numeric_pass": numeric_pass,
        "numeric_fail": numeric_fail,
        "dropped": max(0, int(dropped or 0)),
        "repair_calls": max(0, int(repair_calls or 0)),
        "rounds_used": max(0, int(rounds_used or 0)),
        "short_of_target": bool(short_of_target),
    }


def _variant_items(text, limit, main_kp="", base_level=None):
    """尽量从模型的半合法输出中回收题目，并按题干去重。"""
    raw_items = []
    try:
        obj = _json_block(text)
        raw_items = _variant_raw_items(obj)
    except Exception:
        # 模型偶尔会截断外层对象；逐个尝试完整 JSON 对象。
        decoder = json.JSONDecoder()
        text = text or ""
        for i, char in enumerate(text):
            if char != "{":
                continue
            try:
                obj, _ = decoder.raw_decode(text[i:])
            except (ValueError, TypeError):
                continue
            raw_items.extend(_variant_raw_items(obj))

    items, seen = [], set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        stem = str(raw.get("stem") or "").strip()
        answer = str(raw.get("answer") or "").strip()
        if not stem or not answer:
            continue
        key = re.sub(r"\s+", " ", stem)
        if key in seen:
            continue
        sol = _variant_solution(raw.get("solution"))
        tags = raw.get("kp_tags") or []
        if isinstance(tags, str):
            tags = [tags]
        if not isinstance(tags, list):
            tags = []
        tags = [str(tag).strip() for tag in tags if str(tag).strip()][:2]
        if main_kp:
            tags = [main_kp] + [tag for tag in tags if tag != main_kp]
            tags = tags[:2]
        try:
            item_level = int(raw.get("level"))
        except (TypeError, ValueError):
            item_level = base_level if base_level is not None else 3
        if base_level is None:
            item_level = max(1, min(5, item_level))
        else:
            item_level = max(base_level, min(min(5, base_level + 1), item_level))
        seen.add(key)
        items.append({
            "stem": stem,
            "answer": answer,
            "solution": sol,
            "kp_tags": tags,
            "level": item_level,
            "type": str(raw.get("type") or "").strip(),
            "vary_dim": str(raw.get("vary_dim") or "").strip(),
        })
        if len(items) >= limit:
            break
    return items


def _variant_solution(value):
    if isinstance(value, str):
        raw_steps = [step.strip() for step in value.splitlines() if step.strip()]
    elif isinstance(value, list):
        raw_steps = [str(step).strip() for step in value if str(step).strip()]
    elif value is None:
        raw_steps = []
    else:
        raw_steps = [str(value).strip()]
    if len(raw_steps) == 1:
        raw_steps = [
            step.strip()
            for step in re.split(r"(?=\d+[.、])", raw_steps[0])
            if step.strip()
        ]
    if not raw_steps:
        raw_steps = ["写出已知条件并确定本题要使用的知识点。"]
    if len(raw_steps) < 2:
        raw_steps.append("复核：逐项检查条件是否满足，并说明结论成立的依据。")
    return raw_steps


def _variant_raw_items(obj):
    if isinstance(obj, list):
        return obj
    if not isinstance(obj, dict):
        return []
    for field in ("items", "variants"):
        value = obj.get(field)
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            return value
    if "stem" in obj and "answer" in obj:
        return [obj]
    return []


_LATEX_JSON_COMMANDS = (
    "begin",
    "binom",
    "cdot",
    "dfrac",
    "end",
    "frac",
    "ge",
    "geq",
    "infty",
    "int",
    "le",
    "leq",
    "left",
    "lim",
    "ln",
    "log",
    "mathrm",
    "neq",
    "operatorname",
    "pm",
    "right",
    "sqrt",
    "sum",
    "text",
    "times",
    "to",
)


def _repair_latex_json(text):
    """修复模型把 LaTeX 反斜杠直接写进 JSON 字符串造成的非法转义。"""
    value = str(text or "")
    command_pattern = (
        r"(?<!\\)\\(?=(?:%s)(?![A-Za-z]))"
        % "|".join(_LATEX_JSON_COMMANDS)
    )
    repaired = re.sub(command_pattern, r"\\\\", value)
    try:
        json.loads(repaired)
        return repaired
    except json.JSONDecodeError:
        # JSON 的 \f、\n 等可能把 LaTeX 命令前缀误读成控制字符；
        # 对非法转义再补一层反斜杠后重新解析。
        return re.sub(r"(?<!\\)\\([^\"\\/bfnrtu])", r"\\\\\1", repaired)


def _json_block(text):
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        text = m.group(0)
    return json.loads(_repair_latex_json(text))
