# -*- coding: utf-8 -*-
"""扫描版 PDF 的逐页视觉转录。

这里只处理“没有文字层”的 PDF，不读取用户姓名、班级或答题记录。模型 Key
由调用方在内存中传入，本模块不读取配置文件，也不把 Key 写入缓存或日志。
"""
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import pymupdf
import requests

from app import ai, db, import_csv, mathnorm
from app.kp_alias import normalize_kp


DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-v4-flash-vision-exp"
MAX_PAGES_PER_JOB = 1000
CHUNK_SIZE = 30
TEXT_SAMPLE_PAGES = 10
TEXT_LAYER_MIN_CHARS = 200
PAGE_TIMEOUT_SECONDS = 150
FIRST_MAX_TOKENS = 4096
EMPTY_RETRY_MAX_TOKENS = (FIRST_MAX_TOKENS, 8192, 12288)
TRANSCRIBE_MAX_TOKENS = EMPTY_RETRY_MAX_TOKENS[-1]
TRUNCATED_PAGE_ERROR = "输出被截断（finish_reason=length，最大 12288 tokens）"
RENDER_ZOOM = 3.0
SCAN_CACHE_VERSION = 4

_log = logging.getLogger("uvicorn.error")


class ScanCancelled(RuntimeError):
    """Raised when the in-memory scan job has been cancelled."""


class ScanPageError(RuntimeError):
    """A single page transcription failed and can be retried on resume."""

    def __init__(self, message, request_count=1):
        super().__init__(message)
        self.request_count = max(1, int(request_count or 1))


PROMPT = """逐题转录图片中页面上已经印出的全部内容，只输出下列 JSON 对象：
{"questions":[{"number":"题号","stem":"题干","options":{"A":"选项内容"},"answer":"最终答案","solution":"页面上的解法/解答原文","kp_main":"页面标注的知识点","level":2,"note":"其他备注"}]}

必须遵守：
1. solution：抽取页面上已有的解法/解答原文，按步骤换行保留；一题多解必须保留
   「【解法1】」「【解法2】」等标号，并把每一解写在同一条 solution 字符串中。
   不得因为篇幅长而留空、省略或自行编写。
2. answer：只放最终结果；不要用 solution 代替 answer。
3. stem：只放题干本身。不得把页眉、页码、书名、章节标题混进 stem，例如
   「第1章 极限与连续」「12 高等数学一题多解 300 例」只能忽略，不能复制到题干。
4. 整道题的公式必须写在同一对 $...$ 里，公式内部绝对禁止插入另一个 $
   定界符，也不得把一条公式拆成多个 $...$ 片段。
5. 圆周率一律写 \\pi，不得写 pi；双阶乘 !! 和单阶乘 ! 必须紧跟在字母或
   括号后，不得被 $ 隔断。例如可写 $n!!$、$n!$，不得写 $n$!!、$n!$!；
   分数使用 \\dfrac，例如 \\dfrac{\\pi}{2}。
6. 页眉、页码、书名、章节号（例如「第1章」「13」「12 高等数学一题多解
   300 例」）一律不转录，不能作为题干、答案、解析或备注。
7. 不确定的符号宁可保留原样，不要臆造 LaTeX 命令。
8. 只转录页面可见文字，不补题、不改写、不猜测缺失内容。
9. kp_main 和 level 只填页面明确印出的知识点与 0–5 难度；没有就分别填空字符串和 null，
   不得为了凑字段自行分类。解析里的中文必须留在 $...$ 外，不得写进 \\text{}。"""
TRUNCATION_RETRY_PROMPT = (
    PROMPT
    + "\n输出必须是一个完整 JSON 对象。题目多时可以压缩重复排版说明，"
      "但每题页面已有的 solution 必须保留，JSON 结构不能断。"
)


def normalize_vision_model(model):
    """Return the user-selected vision model, falling back only when empty."""
    if isinstance(model, str) and model.strip():
        return model.strip()
    return DEFAULT_MODEL


def page_count(path):
    """Return the PDF page count, or raise a user-facing ValueError."""
    try:
        with pymupdf.open(path) as pdf:
            return int(pdf.page_count)
    except Exception as exc:  # noqa: BLE001 - uploaded PDF errors become 400
        raise ValueError("PDF 文件无法读取，请确认文件完整") from exc


def _sample_indexes(total):
    if total <= 0:
        return []
    if total <= TEXT_SAMPLE_PAGES:
        return list(range(total))
    return sorted({
        round(index * (total - 1) / (TEXT_SAMPLE_PAGES - 1))
        for index in range(TEXT_SAMPLE_PAGES)
    })


def has_text_layer(path):
    """Sample up to ten pages; fewer than 200 text characters means scan."""
    try:
        with pymupdf.open(path) as pdf:
            indexes = _sample_indexes(pdf.page_count)
            chars = sum(
                len((pdf[index].get_text("text") or "").strip())
                for index in indexes
            )
    except Exception as exc:  # noqa: BLE001
        raise ValueError("PDF 文件无法读取，请确认文件完整") from exc
    return chars >= TEXT_LAYER_MIN_CHARS


def render_page(pdf, index, zoom=RENDER_ZOOM):
    """Render one zero-based PDF page to PNG bytes."""
    try:
        page = pdf[int(index)]
        matrix = pymupdf.Matrix(float(zoom), float(zoom))
        return page.get_pixmap(matrix=matrix, alpha=False).tobytes("png")
    except Exception as exc:  # noqa: BLE001
        raise ScanPageError("第 %s 页渲染失败：%s" % (int(index) + 1, exc)) from exc


def parse_page_spec(value, total_pages, limit=MAX_PAGES_PER_JOB):
    """Parse ``1-10`` / ``1,5,9-12`` into unique one-based page numbers."""
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit 必须是正整数") from exc
    if limit < 1:
        raise ValueError("limit 必须是正整数")
    limit = min(limit, MAX_PAGES_PER_JOB)
    total_pages = int(total_pages)

    raw = str(value or "").strip()
    if not raw:
        raw = "1-%d" % min(limit, total_pages)
    pieces = [piece for piece in re.split(r"[,，\s]+", raw) if piece]
    if not pieces:
        raise ValueError("页范围不能为空")

    pages = []
    seen = set()
    for piece in pieces:
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", piece)
        if not match:
            raise ValueError("页范围格式不对，只支持 1-10 或 1,5,9-12")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start < 1 or end < start:
            raise ValueError("页范围必须从 1 开始，且结束页不能小于起始页")
        if end > total_pages:
            # 2000 页是明确的单次上限误选；更离谱的页尾则报告文件真实页数。
            if end <= MAX_PAGES_PER_JOB * 2:
                raise ValueError("一次最多 1000 页，请分两次")
            raise ValueError("页范围超过 PDF 总页数（%d 页）" % total_pages)
        for page_no in range(start, end + 1):
            if page_no not in seen:
                seen.add(page_no)
                pages.append(page_no)

    if len(pages) > limit:
        if limit >= MAX_PAGES_PER_JOB:
            raise ValueError("一次最多 1000 页，请分两次")
        raise ValueError("本次最多 %d 页" % limit)
    return pages


def _message_content(data):
    choices = data.get("choices") or [{}]
    message = (choices[0] or {}).get("message") or {}
    content = message.get("content", "")
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content or "")


def _finish_reason(data):
    """Read the first choice's finish reason from an OpenAI-style response."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0] if isinstance(choices[0], dict) else {}
    return str(choice.get("finish_reason") or "")


def _reasoning_tokens(data):
    """Read reasoning usage across compatible OpenAI-style response shapes."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    candidates = [
        usage.get("reasoning_tokens"),
        (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if isinstance(usage.get("completion_tokens_details"), dict) else None,
        (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        if isinstance(usage.get("output_tokens_details"), dict) else None,
    ]
    for value in candidates:
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _post_vision(
    image_bytes, key, base, model, max_tokens, timeout, prompt=PROMPT
):
    url = ai.validate_base_url(base or DEFAULT_BASE) + "/chat/completions"
    encoded = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": model or DEFAULT_MODEL,
        "messages": [
            {
                "role": "system",
                "content": (
                    "只做图像文字与公式转录，只输出 JSON。"
                    "上下标花括号内必须有实际内容，禁止输出 e^{}、x_{} 这类空上下标。"
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + encoded},
                    },
                ],
            },
        ],
        "temperature": 0,
        "max_tokens": int(max_tokens),
        "stream": False,
    }
    response = requests.post(
        url,
        json=payload,
        timeout=max(0.05, float(timeout)),
        allow_redirects=False,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
    )
    if response.status_code != 200:
        raise ScanPageError("视觉模型返回 HTTP %s" % response.status_code)
    try:
        data = response.json()
        return (
            _message_content(data),
            _reasoning_tokens(data),
            _finish_reason(data),
        )
    except (ValueError, TypeError) as exc:
        raise ScanPageError("视觉模型返回了无法解析的响应") from exc


def _balanced_json_object(source):
    """Return the first complete top-level object, ignoring braces in strings."""
    start = source.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(source)):
        char = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    return None


def _strip_trailing_commas(source):
    """Remove commas immediately before ``}`` or ``]`` outside JSON strings."""
    output = []
    in_string = False
    escaped = False
    for index, char in enumerate(source):
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            output.append(char)
            continue
        if char == ",":
            probe = index + 1
            while probe < len(source) and source[probe].isspace():
                probe += 1
            if probe < len(source) and source[probe] in "}]":
                continue
        output.append(char)
    return "".join(output)


_SCAN_HEADER_PATTERNS = (
    re.compile(r"^\s*第\s*\d+\s*章.*$"),
    re.compile(r"^\s*\d+\s+高等数学.*$"),
    re.compile(r"^\s*\d{1,3}\s*$"),
)
_TEXT_COMMAND_RE = re.compile(r"\\text\s*\{([^{}]*)\}")
_CHINESE_RE = re.compile(r"[\u3400-\u9fff]")


def _move_chinese_outside_math(value):
    def replace_math(match):
        body = match.group(1)
        if not any(
            _CHINESE_RE.search(command.group(1))
            for command in _TEXT_COMMAND_RE.finditer(body)
        ):
            return match.group(0)
        parts, math = [], []

        def flush():
            chunk = "".join(math).strip()
            if chunk:
                parts.append("$%s$" % chunk)
            math.clear()

        pos = 0
        for command in _TEXT_COMMAND_RE.finditer(body):
            math.append(body[pos:command.start()])
            content = command.group(1).strip()
            if _CHINESE_RE.search(content):
                flush()
                parts.append(content)
            else:
                math.append(command.group(0))
            pos = command.end()
        math.append(body[pos:])
        flush()
        return "".join(parts)

    return re.sub(r"(?<!\\)\$([^$\n]+?)(?<!\\)\$", replace_math, value)


def normalize_scanned_latex(text, strip_headers=True):
    """Clean deterministic vision-transcription artifacts without a model call.

    This is intentionally conservative: it only fixes the known scanner failures,
    then leaves structural validation to :mod:`app.mathnorm`.
    """
    value = str(text or "")
    if not value:
        return value

    if strip_headers:
        # 页眉/页码只从题干开头删除，避免误伤答案和正常编号。
        lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and any(
            pattern.match(lines[0]) for pattern in _SCAN_HEADER_PATTERNS
        ):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
        value = "\n".join(lines)

    # 被视觉模型用 $ 切碎的阶乘片段。
    value = re.sub(r"\$([A-Za-z0-9]+)!\$!", r"\1!!", value)
    value = re.sub(r"\$([A-Za-z0-9]+)\$!", r"\1!", value)
    value = re.sub(r"\$!\$!", "!!", value)
    value = re.sub(r"(?<=[A-Za-z0-9\)\]\}])\$!!", "!!", value)
    value = re.sub(r"(?<=[A-Za-z0-9\)\]\}])\$!(?!!)", "!", value)

    # 扫描排版偶尔把 \dfrac 写成 \ dfrac；只修命令与反斜杠之间的空白。
    value = re.sub(r"(?<!\\)\\\s+(?=[A-Za-z])", r"\\", value)

    # 视觉模型不应输出展示公式；残留下来的空/多余 $$ 定界符直接清掉。
    value = value.replace("$$", "")
    value = re.sub(r"[ \t]+\n", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value).strip()

    # 只在 $...$ 数学模式内把裸 pi 修成 \pi，并避开已有的 \pi。
    def replace_pi(match):
        body = match.group(2)
        body = re.sub(r"(?<!\\)(?<![A-Za-z])pi(?![A-Za-z])", r"\\pi", body)
        return match.group(1) + body + match.group(1)

    value = re.sub(
        r"(?<!\\)(\$)(.+?)(?<!\\)\1",
        replace_pi,
        value,
        flags=re.DOTALL,
    )
    value = _move_chinese_outside_math(value)
    return value.strip()


def _load_json_candidate(candidate):
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return json.loads(ai._repair_latex_json(candidate))


def _json_payload(text):
    raw = str(text or "")
    source = raw.strip()
    without_fence = re.sub(r"^```(?:json)?\s*", "", source, flags=re.I)
    without_fence = re.sub(r"\s*```$", "", without_fence)

    first = without_fence.find("{")
    last = without_fence.rfind("}")
    outer = (
        without_fence[first:last + 1]
        if first >= 0 and last > first
        else None
    )
    balanced = _balanced_json_object(without_fence)
    candidates = [
        source,
        without_fence,
        outer,
        balanced,
        _strip_trailing_commas(balanced) if balanced is not None else None,
    ]
    tried = set()
    for candidate in candidates:
        if candidate is None or candidate in tried:
            continue
        tried.add(candidate)
        try:
            return _load_json_candidate(candidate)
        except json.JSONDecodeError:
            continue
    raise ScanPageError(
        "模型输出不是合法 JSON；text[:200]=%s" % raw[:200]
    )


def _looks_truncated(text, finish_reason):
    """Return whether a response was cut off rather than merely malformed."""
    if str(finish_reason or "").strip().lower() == "length":
        return True
    raw = str(text or "").strip()
    without_fence = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    without_fence = re.sub(r"\s*```$", "", without_fence)
    if "{" not in without_fence:
        return False
    return _balanced_json_object(without_fence) is None


def _salvage_truncated_payload(text):
    """Recover complete question objects before the final closing brace."""
    raw = str(text or "")
    source = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.I)
    source = re.sub(r"\s*```$", "", source)
    start = source.find("{")
    if start < 0:
        return None

    stack = []
    in_string = False
    escaped = False
    last_close = None
    for index in range(start, len(source)):
        char = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char in "}]":
            if stack:
                stack.pop()
            if char == "}":
                last_close = index + 1

    if last_close is None:
        return None
    prefix = source[start:last_close]
    stack = []
    in_string = False
    escaped = False
    for char in prefix:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char in "}]" and stack:
            stack.pop()
    if in_string:
        return None
    suffix = "".join("}" if char == "{" else "]" for char in reversed(stack))
    try:
        return _load_json_candidate(prefix + suffix)
    except json.JSONDecodeError:
        return None


def _normalize_question(item):
    if not isinstance(item, dict):
        return None
    stem = str(item.get("stem") or "").strip()
    if not stem:
        return None
    options = item.get("options")
    if not isinstance(options, dict):
        options = {}
        raw_options = item.get("options")
        if isinstance(raw_options, list):
            for index, value in enumerate(raw_options[:6]):
                options[chr(ord("A") + index)] = value
    clean_options = {}
    for label in "ABCDEF":
        value = options.get(label, options.get(label.lower()))
        if value not in (None, ""):
            clean_options[label] = str(value).strip()
    solution = item.get("solution")
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(value or "") for value in solution)
    raw_note = str(item.get("note") or item.get("reason") or "").strip()
    raw_kp = item.get("kp_main")
    if raw_kp in (None, ""):
        raw_kp = item.get("knowledge_point") or item.get("knowledge") or item.get("知识点")
    if raw_kp in (None, ""):
        match = re.search(r"知识点\s*[:：]\s*([^；;，,\n]+)", raw_note)
        raw_kp = match.group(1).strip() if match else ""
    raw_kp = re.sub(r"^\s*知识点\s*[:：]\s*", "", str(raw_kp or "")).strip()
    raw_level = item.get("level")
    if raw_level in (None, ""):
        raw_level = item.get("difficulty")
    if raw_level in (None, ""):
        raw_level = item.get("难度")
    if raw_level in (None, ""):
        match = re.search(r"难度\s*[:：]\s*([0-5])", raw_note)
        raw_level = match.group(1) if match else None
    try:
        level = int(raw_level)
        if not 0 <= level <= 5:
            level = None
    except (TypeError, ValueError):
        level = None
    note = re.sub(r"(?:知识点|难度)\s*[:：][^；;\n]+", "", raw_note)
    note = re.sub(r"[；;,\s]+", " ", note).strip()
    return {
        "number": str(item.get("number") or "").strip(),
        "stem": normalize_scanned_latex(stem),
        "options": clean_options,
        "answer": normalize_scanned_latex(
            str(item.get("answer") or "").strip(),
            strip_headers=False,
        ),
        "solution": normalize_scanned_latex(
            str(solution or "").strip(),
            strip_headers=False,
        ),
        "kp_raw": raw_kp,
        "level": level,
        "level_raw": "" if raw_level is None else str(raw_level),
        "note": note,
    }


def _transcribe_page_impl(image_bytes, key, base, model):
    """Return ``(questions, request_count)`` for cache/request accounting."""
    if not key:
        raise ScanPageError("未配置 AI Key")
    deadline = time.monotonic() + PAGE_TIMEOUT_SECONDS
    request_count = 0
    reasoning_seen = []
    best_questions = []
    saw_truncation = False
    saw_empty = False
    for attempt_index, max_tokens in enumerate(EMPTY_RETRY_MAX_TOKENS, 1):
        prompt = PROMPT if attempt_index == 1 else TRUNCATION_RETRY_PROMPT
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScanPageError("单页转录超过 150 秒", request_count=request_count)
        try:
            request_count += 1
            text, reasoning_tokens, finish_reason = _post_vision(
                image_bytes,
                key,
                base,
                model,
                max_tokens,
                remaining,
                prompt=prompt,
            )
        except ScanPageError as exc:
            exc.request_count = request_count
            raise
        except Exception as exc:  # noqa: BLE001 - normalize page failure
            raise ScanPageError(str(exc), request_count=request_count) from exc
        reasoning_seen.append(
            (attempt_index, max_tokens, reasoning_tokens, finish_reason)
        )
        truncated = _looks_truncated(text, finish_reason)
        if truncated:
            saw_truncation = True
        _log.info(
            "[scan] vision response finish_reason=%s max_tokens=%d",
            finish_reason or "unknown",
            max_tokens,
        )
        if text.strip():
            try:
                payload = _json_payload(text)
            except ScanPageError as exc:
                if not truncated:
                    exc.request_count = request_count
                    raise
                salvaged = _salvage_truncated_payload(text)
                if salvaged is not None:
                    raw_questions = (
                        salvaged.get("questions")
                        if isinstance(salvaged, dict)
                        else salvaged
                    )
                    if isinstance(raw_questions, list):
                        questions = [
                            question
                            for question in (
                                _normalize_question(item)
                                for item in raw_questions
                            )
                            if question is not None
                        ]
                        if len(questions) > len(best_questions):
                            best_questions = questions
                continue
            raw_questions = (
                payload.get("questions")
                if isinstance(payload, dict)
                else payload
            )
            if not isinstance(raw_questions, list):
                raise ScanPageError(
                    "模型 JSON 里没有 questions 数组",
                    request_count=request_count,
                )
            questions = [
                question
                for question in (_normalize_question(item) for item in raw_questions)
                if question is not None
            ]
            if str(finish_reason or "").strip().lower() == "length":
                if len(questions) > len(best_questions):
                    best_questions = questions
                continue
            return questions, request_count
        if not truncated:
            saw_empty = True
    if best_questions:
        return best_questions, request_count
    if saw_truncation and not saw_empty:
        raise ScanPageError(
            TRUNCATED_PAGE_ERROR,
            request_count=request_count,
        )
    details = "；".join(
        "第 %d 次 max_tokens=%d finish_reason=%s reasoning_tokens=%s" % (
            attempt_index,
            max_tokens,
            finish_reason or "unknown",
            "未知" if reasoning_tokens is None else reasoning_tokens,
        )
        for (
            attempt_index,
            max_tokens,
            reasoning_tokens,
            finish_reason,
        ) in reasoning_seen
    )
    raise ScanPageError(
        "模型 content 为空（%s）" % details,
        request_count=request_count,
    )


def transcribe_page(image_bytes, key, base, model):
    """Transcribe one page, retrying truncated or empty output at 8k and 12k."""
    questions, _request_count = _transcribe_page_impl(
        image_bytes, key, base, model
    )
    return questions


def _file_sha1(path):
    digest = hashlib.sha1()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_path(cache_dir, pdf_hash, page_no):
    return os.path.join(cache_dir, pdf_hash[:12], "p%d.json" % int(page_no))


def _read_cache(path):
    try:
        with open(path, encoding="utf-8") as source:
            payload = json.load(source)
        if payload.get("version") != SCAN_CACHE_VERSION:
            return None
        questions = payload.get("questions")
        if isinstance(questions, list):
            return [
                question
                for question in (_normalize_question(item) for item in questions)
                if question is not None
            ]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_cache(path, page_no, questions):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "version": SCAN_CACHE_VERSION,
        "page": int(page_no),
        "questions": questions,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    fd, temp_path = tempfile.mkstemp(
        prefix=".p%d-" % int(page_no), suffix=".tmp", dir=os.path.dirname(path)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            json.dump(payload, target, ensure_ascii=False, indent=2)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def _dedup_questions(questions):
    output = []
    seen = set()
    for question in questions:
        number = re.sub(r"\s+", " ", question.get("number") or "").strip()
        stem = re.sub(r"\s+", " ", question.get("stem") or "").strip()
        key = (number, stem)
        if not stem or key in seen:
            continue
        seen.add(key)
        output.append(question)
    return output


def split_page_notices(split_pages):
    """Build user-facing summaries for pages that needed adaptive splitting."""
    notices = []
    for item in split_pages or []:
        page = item.get("page")
        depth = int(item.get("max_depth") or 1)
        blocks = int(item.get("leaf_blocks") or 2)
        token_limit = int(
            item.get("token_limit") or TRANSCRIBE_MAX_TOKENS
        )
        if depth <= 1:
            notices.append(
                "第 %s 页内容超过模型单块输出上限（%d tokens），"
                "已拆成 2 块分别识别（不是 PDF 损坏）"
                % (page, token_limit)
            )
        else:
            notices.append(
                "第 %s 页内容超过模型单块输出上限（%d tokens），"
                "已先拆成 2 块；较密的部分继续拆分，最终按 %d 块识别"
                "（不是 PDF 损坏）" % (page, token_limit, blocks)
            )
    return notices


def transcribe_pdf(
    path,
    key,
    base,
    model,
    pages=None,
    concurrency=4,
    chunk_size=CHUNK_SIZE,
    cache_dir=None,
    cancel_event=None,
    progress_cb=None,
):
    """Transcribe pages in ordered chunks with per-page disk cache."""
    total_pages = page_count(path)
    selected = (
        list(range(1, total_pages + 1))
        if pages is None
        else list(dict.fromkeys(int(page) for page in pages))
    )
    if not selected:
        raise ValueError("没有选择要转录的页面")
    if any(page < 1 or page > total_pages for page in selected):
        raise ValueError("页范围超过 PDF 总页数")
    if len(selected) > MAX_PAGES_PER_JOB:
        raise ValueError("一次最多 1000 页，请分两次")
    workers = max(1, min(4, int(concurrency or 4)))
    chunk_size = max(1, int(chunk_size or CHUNK_SIZE))
    cache_dir = os.path.abspath(cache_dir or os.path.join(db.DATA_DIR, "_scan_cache"))
    pdf_hash = _file_sha1(path)
    os.makedirs(os.path.join(cache_dir, pdf_hash[:12]), exist_ok=True)

    lock = threading.Lock()
    completed = 0
    cache_hits = 0
    model_requests = 0
    successful_pages = 0
    raw_questions = []
    failures = []
    empty_pages = []
    stats = {
        "cache_hits": 0,
        "model_requests": 0,
        "failed_pages": [],
        "empty_pages": [],
        "successful_pages": 0,
    }

    def cancelled():
        return bool(cancel_event is not None and cancel_event.is_set())

    def work(page_no):
        if cancelled():
            raise ScanCancelled()
        cache_path = _cache_path(cache_dir, pdf_hash, page_no)
        cached = _read_cache(cache_path)
        if cached is not None:
            return page_no, cached, None, True, 0
        if cancelled():
            raise ScanCancelled()
        with pymupdf.open(path) as pdf:
            image = render_page(pdf, page_no - 1)
        try:
            _log.info(
                "[scan] model request start pdf=%s page=%d",
                pdf_hash[:12], page_no,
            )
            questions, requests_used = _transcribe_page_impl(
                image, key, base, model
            )
        except ScanPageError as exc:
            return (
                page_no,
                [],
                str(exc),
                False,
                max(1, int(getattr(exc, "request_count", 1) or 1)),
            )
        try:
            _write_cache(cache_path, page_no, questions)
        except OSError as exc:
            _log.warning(
                "[scan] cache write failed pdf=%s page=%d error=%s",
                pdf_hash[:12], page_no, exc,
            )
        return page_no, questions, None, False, requests_used

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan-pdf")
    pending = {}
    stopped = False
    try:
        for chunk_start in range(0, len(selected), chunk_size):
            if cancelled():
                stopped = True
                break
            chunk = selected[chunk_start:chunk_start + chunk_size]
            next_index = 0
            while next_index < len(chunk) and len(pending) < workers:
                page_no = chunk[next_index]
                pending[pool.submit(work, page_no)] = page_no
                next_index += 1

            while pending:
                finished, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
                for future in finished:
                    page_no = pending.pop(future)
                    try:
                        _, questions, error, cache_hit, request_count = future.result()
                    except ScanCancelled:
                        stopped = True
                        continue
                    except Exception as exc:  # noqa: BLE001 - isolate one page
                        questions, error, cache_hit, request_count = [], str(exc), False, 0
                    with lock:
                        completed += 1
                        if cache_hit:
                            cache_hits += 1
                        model_requests += request_count
                        if error:
                            failures.append({"page": page_no, "error": error})
                        else:
                            successful_pages += 1
                            if not questions:
                                empty_pages.append(page_no)
                            raw_questions.extend(
                                dict(question, _page=page_no) for question in questions
                            )
                        questions_so_far = len(_dedup_questions(raw_questions))
                        empty_pages_so_far = sorted(empty_pages)
                        failed_pages_so_far = sorted(
                            failures, key=lambda item: item["page"]
                        )
                    if cache_hit:
                        _log.info(
                            "[scan] cache hit pdf=%s page=%d questions=%d",
                            pdf_hash[:12], page_no, len(questions),
                        )
                    else:
                        _log.info(
                            "[scan] page complete pdf=%s page=%d cache=miss "
                            "requests=%d failed=%s",
                            pdf_hash[:12], page_no, request_count,
                            "yes" if error else "no",
                        )
                    if progress_cb is not None:
                        try:
                            progress_cb(
                                completed,
                                len(selected),
                                questions_so_far,
                                empty_pages_so_far,
                                failed_pages_so_far,
                            )
                        except TypeError:
                            try:
                                progress_cb(completed, len(selected), questions_so_far)
                            except Exception:  # noqa: BLE001 - progress must not break job
                                pass
                        except Exception:  # noqa: BLE001 - progress must not break job
                            pass
                if cancelled():
                    stopped = True
                    break
                while next_index < len(chunk) and len(pending) < workers:
                    page_no = chunk[next_index]
                    pending[pool.submit(work, page_no)] = page_no
                    next_index += 1
            if stopped:
                break
    finally:
        if cancelled() or stopped:
            for future in pending:
                future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)

    stats["cache_hits"] = cache_hits
    stats["model_requests"] = model_requests
    stats["failed_pages"] = sorted(failures, key=lambda item: item["page"])
    stats["empty_pages"] = sorted(empty_pages)
    stats["successful_pages"] = successful_pages
    if cancelled() or stopped:
        raise ScanCancelled("任务已取消")
    ordered = sorted(
        raw_questions,
        key=lambda question: (
            int(question.get("_page") or 0),
            question.get("number") or "",
        ),
    )
    return {
        "questions": _dedup_questions(ordered),
        "failed_pages": stats["failed_pages"],
        "page_errors": stats["failed_pages"],
        "empty_pages": stats["empty_pages"],
        "successful_pages": stats["successful_pages"],
        "cache_hits": cache_hits,
        "model_requests": model_requests,
        "pdf_hash": pdf_hash,
    }


def _question_type(stem, options):
    if options:
        return "single"
    if re.search(r"(?:\bprove\b|证明|求证)", stem, re.I):
        return "proof"
    if re.search(r"(?:_{2,}|＿{2,}|（\s*）|\(\s*\))", stem):
        return "blank"
    return "calc"


def _mark_one(item):
    """给单道题打扫描件标记（stats.scan / formula_risk 等）。"""
    from app import formula_check

    entry = dict(item)
    stats = entry.get("stats")
    if not isinstance(stats, dict):
        stats = {}
    else:
        stats = dict(stats)
    risk = formula_check.question_risk(entry)
    stats["scan"] = True
    stats["formula_risk"] = bool(risk["formula_risk"])
    if risk["marks"]:
        stats["formula_marks"] = risk["marks"][:8]
    if risk["collapsed"]:
        stats["formula_collapsed"] = True
    entry["stats"] = stats
    return entry


def mark_scanned(questions):
    """给扫描件转录出来的题打标记，并保持入参容器形状。

    历史调用约定：
    - dict（行号 -> 题）返回同结构 dict；
    - list / None 返回 list。
    """
    if isinstance(questions, dict):
        return {
            line: _mark_one(item)
            for line, item in questions.items()
            if isinstance(item, dict)
        }
    return [
        _mark_one(item)
        for item in (questions or [])
        if isinstance(item, dict)
    ]


def build_preview(result, filename):
    """Convert transcription output into the existing preview report shape."""
    entries = []
    for line_no, raw in enumerate(result.get("questions") or [], 1):
        stem = str(raw.get("stem") or "").strip()
        if not stem:
            continue
        options_map = raw.get("options") if isinstance(raw.get("options"), dict) else {}
        options = [
            str(options_map[label]).strip()
            for label in "ABCDEF"
            if options_map.get(label) not in (None, "")
        ]
        answer = str(raw.get("answer") or "").strip()
        solution_text = str(raw.get("solution") or "").strip()
        solution = import_csv.split_solution_text(solution_text) if solution_text else []
        kp_raw = str(raw.get("kp_raw") or "").strip()
        kp_main = normalize_kp(kp_raw) or ""
        kp_invalid = bool(kp_raw and not kp_main)
        level = raw.get("level")
        level_missing = level is None
        if not isinstance(level, int) or not 0 <= level <= 5:
            level = 2
        source = os.path.basename(filename or "")
        if kp_invalid:
            source = "；".join(part for part in (source, "原知识点：%s" % kp_raw) if part)
        qtype = _question_type(stem, options)
        question = {
            "id": db.make_qid(None, stem),
            "stem": stem,
            "options": options,
            "answer": answer,
            "solution": solution,
            "kp_main": kp_main or None,
            "kp_rel": [],
            "level": level,
            "level_fit": None,
            "type": qtype,
            "source": source,
            "proof_state": "pending",
            "images": [],
            "_level_was_missing": level_missing,
            "_kp_raw": kp_raw,
            "_kp_invalid": kp_invalid,
        }
        question, math_report = mathnorm.normalize_question(question)
        question["_math_normalization"] = math_report
        question["_import_original"] = math_report["original"]

        reasons = []
        if raw.get("note"):
            reasons.append(str(raw.get("note")).strip())
        if kp_invalid:
            reasons.append("知识点「%s」待人工补充或新增" % kp_raw)
        if level_missing and raw.get("level_raw"):
            reasons.append("难度「%s」不是 0–5，待人工确认" % raw.get("level_raw"))
        if not answer:
            reasons.append("扫描件未识别到答案")
        if not solution:
            reasons.append("扫描件未识别到解析")
        if not math_report.get("ok", True):
            math_error = next(
                (
                    str(result.get("error") or "")
                    for result in (math_report.get("fields") or {}).values()
                    if not result.get("ok", True)
                ),
                "",
            )
            reasons.append(
                "公式仍无法排版：%s" % (math_error or "请展开题目检查")
            )
        entries.append({
            "line": line_no,
            "question": question,
            "status": "warn" if reasons else None,
            "reason": "；".join(reason for reason in reasons if reason),
            "fields": {
                "stem": stem,
                "answer": answer,
                "solution": solution_text,
                "kp_main": kp_raw,
                "level": level,
                "type": qtype,
            },
        })

    report = import_csv.preview_questions(entries, filename)
    report["kps"] = list(db.load_kps().keys())
    report["need_new_count"] = int(report.get("pending_tag") or 0)
    report["failed_pages"] = list(result.get("failed_pages") or [])
    report["page_errors"] = list(
        result.get("page_errors") or result.get("failed_pages") or []
    )
    report["empty_pages"] = list(result.get("empty_pages") or [])
    report["cache_hits"] = int(result.get("cache_hits") or 0)
    report["model_requests"] = int(result.get("model_requests") or 0)
    for item in report.get("items") or []:
        item["kp_suggest"] = ""
        item["kp_suggest_reason"] = ""
        item["need_new"] = False
    return report
