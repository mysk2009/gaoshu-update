# -*- coding: utf-8 -*-
"""扫描版 PDF 的逐页视觉转录。

这里只处理“没有文字层”的 PDF，不读取用户姓名、班级或答题记录。模型 Key
由调用方在内存中传入，本模块不读取配置文件，也不把 Key 写入缓存或日志。
"""
import base64
import copy
import io
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from difflib import SequenceMatcher

import pymupdf
import requests
from PIL import Image

from app import ai, autolevel, db, import_csv, mathnorm
from app.kp_alias import normalize_kp


DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
MAX_PAGES_PER_JOB = 1000
CHUNK_SIZE = 30
TEXT_SAMPLE_PAGES = 10
TEXT_LAYER_MIN_CHARS = 200
TEXT_LAYER_SAMPLE_CHARS = 2000
TEXT_LAYER_MAX_BAD_RATIO = 0.02
PAGE_TIMEOUT_SECONDS = 300
FIRST_MAX_TOKENS = 16384
TRANSCRIBE_MAX_TOKENS = 65536
TRANSCRIBE_TOKEN_LIMITS = (
    FIRST_MAX_TOKENS,
    32768,
    TRANSCRIBE_MAX_TOKENS,
)
MAX_SPLIT_DEPTH = 3
SPLIT_OVERLAP_RATIO = 0.12
MIN_SPLIT_HEIGHT = 160
TRUNCATED_PAGE_ERROR = "单块输出被截断（finish_reason=length）"
RENDER_ZOOM = 3.0
SCAN_CACHE_VERSION = 7
MATH_REPAIR_MAX_TOKENS = 4096
MATH_REPAIR_TIMEOUT_SECONDS = 45
VERIFY_MAX_TOKENS = 16384
VERIFY_TIMEOUT_SECONDS = 90
MISSING_FIELD_RETRY_MAX_TOKENS = 32768
MISSING_FIELD_RETRY_TIMEOUT_SECONDS = 90
AI_FILL_BATCH_SIZE = 8
AI_FILL_WORKERS = 3

# Only a standalone printed answer block may populate ``answer``. Labels such
# as 解/Solution/Analysis introduce working, not an answer block.
_ANSWER_LABEL_RE = re.compile(
    r"(?im)^[ \t]*(?:【答案】|【答】|(?:答案|答|Answer)\s*[:：])"
    r"[ \t]*(.+?)[ \t]*$"
)

_log = logging.getLogger("uvicorn.error")


class ScanCancelled(RuntimeError):
    """Raised when the in-memory scan job has been cancelled."""


class ScanPageError(RuntimeError):
    """A single page transcription failed and can be retried on resume."""

    def __init__(self, message, request_count=1):
        super().__init__(message)
        self.request_count = max(1, int(request_count or 1))


class ScanPageTruncated(ScanPageError):
    """An image block produced incomplete output and must be split."""

    def __init__(self, message, request_count=1, max_tokens=None):
        super().__init__(message, request_count=request_count)
        self.max_tokens = (
            int(max_tokens) if max_tokens is not None else None
        )


class ScanPageSplitError(ScanPageError):
    """A dense block still failed after all allowed split layers."""


PROMPT = r"""逐题转录图片中页面上已经印出的全部内容，只输出下列 JSON 对象：
{"questions":[{"number":"题号","stem":"题干","options":{"A":"选项内容"},"answer":"最终答案","solution":"页面上的解法/解答原文","kp_main":"页面标注的知识点","level":2,"note":"其他备注"}]}

必须遵守：
1. 分数一律使用 \frac{分子}{分母}，例如 \frac{\pi}{2}；禁止使用 dfrac 和 tfrac
   这两种 display/text 分式命令。
2. 运算符必须照页面原样转录：页面上印了什么就写什么，有减号写 -，有加号写 +，什么都没有才是隐式乘法（因子直接并排）。严禁自己补加或删除任何运算符。
3. 区分「减号」和「分数自身的横线」：
   - 分数是上下两层，它中间那条横线**不是**减号，不要转成 -
   - 减号是独立字符，与前后表达式在同一基线上、左右有明显的水平间距
   - 实在分不清时：**按页面上看到的形状原样给出最接近的写法**，并在这个题的 note 字段写「此处运算符需人工核对」；预览页会把 note 显示出来，由人工确认
4. 不要因为"并排看起来像乘法"就把可见的减号删掉，也不要因为"像减号"就凭空补一个。
4. 题干或解答是“中文叙述 + 数学符号”时，中文必须放在 $ 外，公式才放在 $ 内。
   例如写“设 $f(x)$ 在 $[0,1]$ 上连续”，不要写成“$设 f(x) 在 [0,1] 上连续$”。
   只有纯公式（例如 $\lim_{x\to0}\frac{\sin x}{x}$）才把整条公式放在一对 $...$ 里。
5. 上下标必须使用 ^{} 和 _{}，多字符必须加花括号：$e^2$、$e^{2x}$。
   分式必须写 \frac{a}{b}，禁止写成 a/b 或 a b；根式必须写 \sqrt{x}，禁止写成 √x。
6. 看不清的符号不要猜。遇到 OCR 拍平、污损、被装订线切断等无法确认的位置，
   该符号写 ?，例如 $\frac{?}{a}$、$e^{?}$。宁可有问号，不许写错。
7. 分段函数必须使用 \begin{cases}，每行用 \\ 分隔，每行结尾加 & 对齐。例如：
   $\begin{cases}|\sin x|,&|x|<\frac{\pi}{3},\\0,&|x|\ge\frac{\pi}{3}.\end{cases}$
8. 矩阵和行列式必须使用 \begin{pmatrix}、\begin{vmatrix} 或 \begin{bmatrix}，
   不得用空格、换行或纯文本排版。
9. 积分号必须带上下限或明确表示不定积分：$\int_0^1$、$\int$、$\iint_D$；
   禁止把积分写成“∫1 e”这类连写。
10. 圆周率一律写 \pi，不得写 pi 或 π。
11. 页眉、页码、书名、章节标题和章节号（例如「第1章」「13」
   「12 高等数学一题多解 300 例」）一律不转录，不能作为题干、答案、解析或备注。
12. answer 字段规则（严格）：
    - 只有当页面上独立印出答案块时（形如「答案：」「【答】」「【答案】」开头，
      或与题干明确分离的一行）才填入该答案。
    - 解析/解/证明过程里出现的任何中间结论、最后一句话，都不许填进 answer。
    - 页面没有独立答案块时，answer 必须留空字符串 ""，不许猜、不许摘抄解析。
13. solution 字段按步骤换行保留页面原文；一题多解保留「【解法1】」「【解法2】」
    等标号，并把每一解写在同一条 solution 字符串中。不得补写、改写或省略。
14. kp_main 和 level 只填页面明确印出的知识点与 0–5 难度；没有就分别留空字符串和 null。
    不得为了凑字段自行分类。所有中文都留在 $...$ 外。
只转录页面可见内容，不补题、不改写、不猜测缺失内容。

补充要求（与前文冲突时以本段为准）：
对于每一道题：
1. 如果页面上有配套的答案或解析，照抄，不要改写。
2. 如果页面上没有答案，你必须自己把这道题解出来，把最终答案写进 answer 字段。
3. 无论页面有没有解析，都要给 solution 字段写出可用步骤：先写用到的方法/定理，再写关键推导步骤，最后落到结论。
4. 数学公式必须用 $...$ 包裹，不许省略推导步骤，不许写"略"。
不得把姓名、学号、班级、得分、说明、共几题几分、建议用时等整页卷头写进任何一题的 stem 或 solution。"""

PROMPT_VERIFY = r"""下面是从这张图转录出的结果。请对照图片逐条核对，只输出**有错误的地方**：
{"fixes":[{"number":"题号","field":"stem|answer|solution","rewritten":"完整的新字段内容","why":"哪里看错了"}]}
没有错误就输出 {"fixes":[]}。
1. rewritten 必须给出该字段替换后的**完整内容**，不得只写错误的一小截。
   除需要修正的位置外，其余内容必须从「当前转录结果」原样复制，包括 $、花括号和空格；
   不许自己改写、不许省略空格或花括号。宁可整段复制，也不要只写公式的一小截。
2. 只返回确实需要修改的字段；rewritten 与原字段完全相同时不要返回。
3. 不得删改与该错误无关的文字、公式、选项或解答步骤。
重点核对：运算符（+ - × ÷）、上下标、分式与根式的边界、括号配对、隐含乘号。
answer 只能依据图片中独立印出的答案块校正；图片没有独立答案块时必须为空，
不得从 solution 提取答案或摘抄解析。"""

PROMPT_FIX = r"""你在校正扫描件转录中的可疑数学片段。只修正输入 fragments 里列出的片段，
其余内容一律保持原样。只输出下列 JSON 对象：
{"fixes":[{"original":"原片段逐字内容","corrected":"修正后的完整数学片段"}]}

必须遵守：
1. original 必须逐字复制输入片段，不能改写或省略。
2. corrected 必须是完整片段，保留首尾 $；只修正列出的片段，不合并或拆分其他内容。
3. 分数一律用 \frac，禁止 \dfrac、\tfrac；上下标用 ^{} / _{}。
4. 无法确认的符号写 ?，不要猜。
5. 中文不能放进 $...$；无法安全修正时返回 {"fixes":[]}。"""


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


def _text_layer_quality(text: str) -> tuple[bool, float]:
    """Return (usable, bad_ratio). 不可用时应当走 OCR。"""
    sample = str(text or "")
    if len(sample.strip()) < TEXT_LAYER_MIN_CHARS:
        return False, 1.0
    bad = sum(1 for ch in sample if ch == "\ufffd")
    bad += sum(1 for ch in sample if "\ue000" <= ch <= "\uf8ff")
    ratio = bad / max(1, len(sample))
    return ratio <= TEXT_LAYER_MAX_BAD_RATIO, ratio


def has_text_layer(path):
    """Sample up to ten pages; use OCR when text is too short or garbled."""
    try:
        with pymupdf.open(path) as pdf:
            indexes = _sample_indexes(pdf.page_count)
            sample = "".join(
                (pdf[index].get_text("text") or "")[:TEXT_LAYER_SAMPLE_CHARS]
                for index in indexes
            )
    except Exception as exc:  # noqa: BLE001
        raise ValueError("PDF 文件无法读取，请确认文件完整") from exc
    usable, bad_ratio = _text_layer_quality(sample)
    if not usable:
        _log.info(
            "[scan] text layer judged unusable bad_ratio=%.4f -> using OCR",
            bad_ratio,
        )
    return usable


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
    model_used = normalize_vision_model(model)
    if model_used == "deepseek-v4-flash-vision-exp":
        _log.debug("[scan] retired vision model normalized to %s", DEFAULT_MODEL)
        model_used = DEFAULT_MODEL
    payload = {
        "model": model_used,
        "messages": [
            {"role": "system", "content": "只做图像文字与公式转录，只输出 JSON。"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + encoded,
                            "detail": "original",
                        },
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
_COVER_META_LINE_RE = re.compile(
    r"(?:姓名|学号|班级|得分)\s*[:：]"
    r"|^\s*(?:说明|考试说明|注意事项)\s*[:：]"
    r"|共\s*\d+\s*(?:题|道)"
    r"|满分\s*\d+(?:\.\d+)?\s*分"
    r"|建议用时",
    re.I,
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


def _strip_cover_metadata(value):
    """Drop cover/student metadata lines before they reach stem or solution."""
    lines = str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = [line for line in lines if not _COVER_META_LINE_RE.search(line)]
    return "\n".join(kept).strip()


_MATH_FRAGMENT_RE = re.compile(
    r"(?<!\\)\$(?!\$)(?:\\.|[^$])+?(?<!\\)\$(?!\$)",
    re.DOTALL,
)
_SUSPICIOUS_MATH_RULES = (
    (re.compile(r"aa"), "aa 连写"),
    (re.compile(r"(?<![A-Za-z0-9])1[A-Za-z]"), "数字与字母粘连"),
    (re.compile(r"(?<![A-Za-z])e\s+2(?![0-9])"), "e 与指数分离"),
    (re.compile(r"∫\s*1"), "积分号后粘连数字"),
    (re.compile(r"\\(?:d|t)frac(?![A-Za-z])"), "display/text 分式"),
)


def _math_fragments(value):
    return [
        match.group(0)
        for match in _MATH_FRAGMENT_RE.finditer(str(value or ""))
    ]


def _suspicious_math_labels(fragment):
    body = str(fragment or "")[1:-1]
    return [
        label
        for pattern, label in _SUSPICIOUS_MATH_RULES
        if pattern.search(body)
    ]


def suspicious_math_reason(value):
    """Return a compact reason when a math fragment looks OCR-collapsed."""
    findings = []
    for fragment in _math_fragments(value):
        labels = _suspicious_math_labels(fragment)
        if labels:
            findings.append("%s（%s）" % (fragment[:120], "、".join(labels)))
    return "；".join(findings)


def _question_math_fragments(questions):
    fragments = []
    seen = set()

    def collect(value):
        if isinstance(value, str):
            for fragment in _math_fragments(value):
                if fragment not in seen and _suspicious_math_labels(fragment):
                    seen.add(fragment)
                    fragments.append(fragment)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    collect(questions)
    return fragments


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


def _valid_fixed_math_fragment(value):
    value = str(value or "").strip()
    if len(value) < 3 or not value.startswith("$") or not value.endswith("$"):
        return False
    body = value[1:-1]
    if "$" in body or _CHINESE_RE.search(body):
        return False
    if re.search(r"\\(?:d|t)frac(?![A-Za-z])", body):
        return False
    return bool(body.strip())


def _apply_math_fixes(questions, fixes):
    allowed = set(_question_math_fragments(questions))
    replacements = {}
    for item in fixes:
        if not isinstance(item, dict):
            continue
        original = str(item.get("original") or "")
        corrected = str(item.get("corrected") or "").strip()
        if (
            original in allowed
            and original != corrected
            and _valid_fixed_math_fragment(corrected)
        ):
            replacements[original] = corrected
    if not replacements:
        return questions

    def rewrite(value):
        if isinstance(value, str):
            for original, corrected in replacements.items():
                value = value.replace(original, corrected)
            return value
        if isinstance(value, dict):
            return {key: rewrite(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if isinstance(value, tuple):
            return tuple(rewrite(item) for item in value)
        return value

    repaired = rewrite(copy.deepcopy(questions))
    _log.info(
        "[scan] math repair fragments=%d applied=%d",
        len(allowed),
        len(replacements),
    )
    return repaired


def _repair_suspicious_math(questions, image_bytes, key, base, model):
    """Try one lightweight fragment-only repair; never discard the page."""
    fragments = _question_math_fragments(questions)
    if not fragments:
        return questions, 0
    prompt = (
        PROMPT_FIX
        + "\n\nfragments="
        + json.dumps(fragments, ensure_ascii=False)
    )
    try:
        text, _reasoning_tokens, _finish_reason = _post_vision(
            image_bytes,
            key,
            base,
            model,
            MATH_REPAIR_MAX_TOKENS,
            MATH_REPAIR_TIMEOUT_SECONDS,
            prompt=prompt,
        )
        payload = _json_payload(text)
        fixes = payload.get("fixes") if isinstance(payload, dict) else None
        if not isinstance(fixes, list):
            return questions, 1
        return _apply_math_fixes(questions, fixes), 1
    except Exception as exc:  # noqa: BLE001 - a failed repair keeps the page
        _log.warning(
            "[scan] math repair failed; keeping original page: %s",
            str(exc)[:160],
        )
        return questions, 1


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


def _extract_prefixed_answer(*texts):
    """Recover only a standalone answer block printed after an answer label."""
    for text in texts:
        source = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        for match in _ANSWER_LABEL_RE.finditer(source):
            body = match.group(1).strip(" ：:；;。")
            if body:
                return body
    return ""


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
    solution_text = str(solution or "").strip()
    raw_note = str(item.get("note") or item.get("reason") or "").strip()
    answer = str(item.get("answer") or "").strip()
    if not answer:
        answer = _extract_prefixed_answer(solution_text)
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
    normalized = {
        "number": str(item.get("number") or "").strip(),
        "stem": _strip_cover_metadata(normalize_scanned_latex(stem)),
        "options": clean_options,
        "answer": _strip_cover_metadata(
            normalize_scanned_latex(
                answer,
                strip_headers=False,
            )
        ),
        "solution": _strip_cover_metadata(
            normalize_scanned_latex(
                solution_text,
                strip_headers=False,
            )
        ),
        "kp_raw": raw_kp,
        "level": level,
        "level_raw": "" if raw_level is None else str(raw_level),
        "note": note,
    }
    for field in ("answer_source", "solution_source"):
        source = str(item.get(field) or "").strip()
        if source:
            normalized[field] = source
    if item.get("needs_review"):
        normalized["needs_review"] = True
    return normalized


def _empty_split_info():
    return {
        "split_count": 0,
        "leaf_blocks": 1,
        "max_depth": 0,
        "token_limit": 0,
    }


def _merge_split_info(children, parent_depth, token_limit=None):
    return {
        "split_count": 1 + sum(int(item.get("split_count") or 0) for item in children),
        "leaf_blocks": sum(max(1, int(item.get("leaf_blocks") or 1)) for item in children),
        "max_depth": max(
            [int(parent_depth)]
            + [int(item.get("max_depth") or 0) for item in children]
        ),
        "token_limit": max(
            [int(token_limit or 0)]
            + [int(item.get("token_limit") or 0) for item in children]
        ),
    }


def _split_image_vertically(image_bytes):
    """Split a rendered page into two overlapping top/bottom PNG blocks."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            width, height = source.size
            if width < 1 or height < MIN_SPLIT_HEIGHT:
                raise ScanPageError(
                    "页面图像太矮，无法继续纵向拆块（%dx%d）" % (width, height)
                )
            midpoint = height // 2
            overlap = max(24, int(height * SPLIT_OVERLAP_RATIO))
            top_end = min(height, midpoint + overlap // 2)
            bottom_start = max(0, midpoint - overlap // 2)
            if top_end - bottom_start < overlap // 2:
                raise ScanPageError("页面纵向拆块的重叠区域无效")

            blocks = []
            for box in ((0, 0, width, top_end), (0, bottom_start, width, height)):
                output = io.BytesIO()
                source.crop(box).convert("RGB").save(output, format="PNG")
                blocks.append(output.getvalue())
            return blocks
    except ScanPageError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize image failures
        raise ScanPageError("页面纵向切块失败：%s" % str(exc)[:160]) from exc


def _merge_fragment_text(left, right, prefer_union=False):
    """Merge one field transcribed from two overlapping page blocks."""
    first = str(left or "").strip()
    second = str(right or "").strip()
    if not first:
        return second
    if not second:
        return first
    if first == second or second in first:
        return first
    if first in second:
        return second

    max_overlap = min(len(first), len(second), 240)
    for length in range(max_overlap, 7, -1):
        if first[-length:].strip() == second[:length].strip():
            return first + second[length:]

    similarity = SequenceMatcher(None, first, second).ratio()
    if similarity >= 0.90:
        return first if len(first) >= len(second) else second
    if prefer_union:
        prefix = 0
        while (
            prefix < len(first)
            and prefix < len(second)
            and first[prefix] == second[prefix]
        ):
            prefix += 1
        suffix = 0
        while (
            suffix < len(first) - prefix
            and suffix < len(second) - prefix
            and first[-suffix - 1] == second[-suffix - 1]
        ):
            suffix += 1
        insert_end = len(second) - suffix if suffix else len(second)
        inserted = second[prefix:insert_end].strip()
        if inserted:
            return first + "\n" + inserted + (second[insert_end:] if suffix else "")

    if similarity >= 0.62:
        return first if len(first) >= len(second) else second
    return first + "\n" + second


def _merge_question_fragments(current, incoming):
    """Combine the same printed question number seen in adjacent blocks."""
    merged = copy.deepcopy(current)
    for field in ("stem", "answer", "solution"):
        merged[field] = _merge_fragment_text(
            current.get(field),
            incoming.get(field),
            prefer_union=field in ("stem", "solution"),
        )

    options = dict(current.get("options") or {})
    for label, value in (incoming.get("options") or {}).items():
        options[label] = _merge_fragment_text(
            options.get(label),
            value,
            prefer_union=True,
        )
    merged["options"] = options

    notes = [
        note
        for note in (current.get("note"), incoming.get("note"))
        if str(note or "").strip()
    ]
    merged["note"] = "；".join(dict.fromkeys(str(note).strip() for note in notes))
    for field in ("kp_raw", "level_raw"):
        current_value = str(current.get(field) or "").strip()
        incoming_value = str(incoming.get(field) or "").strip()
        merged[field] = (
            current_value
            if len(current_value) >= len(incoming_value)
            else incoming_value
        )
    if current.get("level") is None:
        merged["level"] = incoming.get("level")
    return merged


def _split_question_key(question):
    keys = _question_number_keys((question or {}).get("number"))
    if not keys:
        return ""
    return sorted(keys, key=lambda item: (len(item), item))[0]


def _merge_chunk_questions(chunks):
    """Merge adjacent split blocks while preserving top-to-bottom order."""
    merged = []
    previous_numbers = {}
    for chunk_index, questions in enumerate(chunks):
        current_numbers = {}
        for raw in questions or []:
            question = copy.deepcopy(raw)
            key = _split_question_key(question)
            target = previous_numbers.get(key) if chunk_index and key else None
            if target is None:
                merged.append(question)
                target = len(merged) - 1
            else:
                merged[target] = _merge_question_fragments(merged[target], question)
            if key:
                current_numbers[key] = target
        previous_numbers = current_numbers
    return merged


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


def _question_formula_count(questions):
    count = 0
    for question in questions or []:
        if not isinstance(question, dict):
            continue
        values = [
            question.get("stem"),
            question.get("answer"),
            question.get("solution"),
        ]
        options = question.get("options")
        if isinstance(options, dict):
            values.extend(options.values())
        for value in values:
            count += len(_math_fragments(value))
    return count


def _formula_validation_error_count(questions):
    """Count invalid stem/answer/solution fields with the existing validator."""
    texts = []
    for question in questions or []:
        if not isinstance(question, dict):
            continue
        for field in ("stem", "answer", "solution"):
            value = question.get(field)
            if isinstance(value, (list, tuple)):
                value = "\n".join(str(step or "") for step in value)
            texts.append(str(value or ""))
    return len(mathnorm.validate_katex_texts(texts, deep=True))


def _question_number_keys(value):
    text = re.sub(r"\s+", "", str(value or "")).strip("。．.、:：;；")
    if not text:
        return set()
    keys = {text}
    bare = text.strip("()（）")
    if bare:
        keys.add(bare)
    return keys


def _missing_answer_fields(question):
    missing = []
    if not str((question or {}).get("answer") or "").strip():
        missing.append("answer")
    if not str((question or {}).get("solution") or "").strip():
        missing.append("solution")
    return missing


def _finalize_review_flags(questions):
    for question in questions or []:
        if not isinstance(question, dict):
            continue
        if _missing_answer_fields(question):
            question["needs_review"] = True
        else:
            question.pop("needs_review", None)
    return questions


def _retry_missing_answer_fields(questions, image_bytes, key, base, model, deadline):
    """Give one page block a single second chance to fill answer/solution."""
    pending = [
        question
        for question in (questions or [])
        if isinstance(question, dict) and _missing_answer_fields(question)
    ]
    if not pending:
        return questions, 0

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return _finalize_review_flags(questions), 0

    retry_numbers = [
        {
            "number": question.get("number"),
            "missing": _missing_answer_fields(question),
        }
        for question in pending
    ]
    prompt = (
        PROMPT
        + "\n\n这是同一页的第二次补全机会。下面这些题仍缺字段："
        + json.dumps(retry_numbers, ensure_ascii=False)
        + "\n请重新对照整页，只输出这些题号对应的 JSON；已有题干、选项、知识点和"
        "非空字段不要改写，只补齐缺失的 answer 或 solution。"
    )
    try:
        text, _reasoning_tokens, finish_reason = _post_vision(
            image_bytes,
            key,
            base,
            model,
            MISSING_FIELD_RETRY_MAX_TOKENS,
            min(MISSING_FIELD_RETRY_TIMEOUT_SECONDS, remaining),
            prompt=prompt,
        )
        payload = _json_payload(text)
        raw_questions = payload.get("questions") if isinstance(payload, dict) else payload
        if not isinstance(raw_questions, list):
            raise ScanPageError("补全结果里没有 questions 数组")
        original_by_number = {}
        for question in questions or []:
            for number_key in _question_number_keys(question.get("number")):
                original_by_number.setdefault(number_key, question)
        retry_questions = []
        for item in raw_questions:
            if not isinstance(item, dict):
                continue
            candidate = dict(item)
            original = next(
                (
                    original_by_number[number_key]
                    for number_key in _question_number_keys(candidate.get("number"))
                    if number_key in original_by_number
                ),
                None,
            )
            if not str(candidate.get("stem") or "").strip() and original is not None:
                # Retry responses only need answer/solution; reuse the first-pass
                # stem so the normalizer can validate and return the row.
                candidate["stem"] = original.get("stem") or ""
            normalized = _normalize_question(candidate)
            if normalized is not None:
                retry_questions.append(normalized)
        by_number = {}
        for question in retry_questions:
            for number_key in _question_number_keys(question.get("number")):
                by_number.setdefault(number_key, question)

        for question in pending:
            replacement = next(
                (
                    by_number[number_key]
                    for number_key in _question_number_keys(question.get("number"))
                    if number_key in by_number
                ),
                None,
            )
            if replacement is None:
                continue
            if not str(question.get("answer") or "").strip():
                question["answer"] = str(replacement.get("answer") or "").strip()
            if not str(question.get("solution") or "").strip():
                question["solution"] = str(replacement.get("solution") or "").strip()
        _log.info(
            "[scan] missing-field retry finish=%s requested=%d",
            finish_reason or "unknown",
            len(pending),
        )
    except Exception as exc:  # noqa: BLE001 - keep the first transcription
        _log.warning(
            "[scan] missing-field retry failed; keeping review flags: %s",
            str(exc)[:160],
        )
    return _finalize_review_flags(questions), 1


def _normalize_for_match_with_spans(text):
    """Normalize LaTeX for matching and map normalized chars to source spans."""
    value = str(text or "")
    output = []
    spans = []
    index = 0

    def emit(chars, start, end):
        for char in chars:
            output.append(char)
            spans.append((start, end))

    while index < len(value):
        char = value[index]
        if char.isspace():
            index += 1
            continue
        if value.startswith(("\\,", "\\;", "\\!", "\\ "), index):
            index += 2
            continue

        command = next(
            (
                token
                for token in ("\\dfrac", "\\tfrac", "\\frac")
                if value.startswith(token, index)
            ),
            None,
        )
        if command:
            end = index + len(command)
            emit("\\frac", index, end)
            index = end
            continue
        if value.startswith("\\cdot", index):
            emit("*", index, index + 5)
            index += 5
            continue
        if value.startswith("\\times", index):
            emit("*", index, index + 6)
            index += 6
            continue

        if (
            value.startswith("\\left", index)
            or value.startswith("\\right", index)
        ):
            command_length = 5 if value.startswith("\\left", index) else 6
            delimiter_index = index + command_length
            while (
                delimiter_index < len(value)
                and value[delimiter_index].isspace()
            ):
                delimiter_index += 1
            if (
                delimiter_index < len(value)
                and value[delimiter_index] in "()[]{}|.\\"
            ):
                delimiter = value[delimiter_index]
                delimiter_end = delimiter_index + 1
                if delimiter == "\\" and delimiter_end < len(value):
                    delimiter = value[delimiter_end]
                    delimiter_end += 1
                if delimiter != ".":
                    emit(delimiter, index, delimiter_end)
                index = delimiter_end
                continue

        if char in "^_":
            script_match = re.match(
                r"([\^_])\{\s*([^{}\s])\s*\}",
                value[index:],
            )
            if script_match:
                emit(char, index, index + 1)
                script_start = index + script_match.start(2)
                emit(
                    script_match.group(2),
                    script_start,
                    index + script_match.end(),
                )
                index += script_match.end()
                continue

        if char == "（":
            char = "("
        elif char == "）":
            char = ")"
        elif char == "×":
            char = "*"
        emit(char, index, index + 1)
        index += 1

    return "".join(output), spans


def _normalize_for_match(text):
    """Return a whitespace-insensitive, brace-insensitive matching form."""
    return _normalize_for_match_with_spans(text)[0]


def _replace_verify_formula_fragment(current, before, after):
    """Replace one matching ``$...$`` body after normalizing both bodies."""
    before_fragments = _math_fragments(before)
    if len(before_fragments) != 1:
        return None
    before_body = before_fragments[0][1:-1]
    normalized_before = _normalize_for_match(before_body)
    if not normalized_before:
        return None
    after_fragments = _math_fragments(after)
    replacement = (
        after_fragments[0][1:-1]
        if len(after_fragments) == 1
        else after
    )

    for current_match in _MATH_FRAGMENT_RE.finditer(current):
        body_start = current_match.start() + 1
        body = current_match.group(0)[1:-1]
        normalized_body, body_spans = _normalize_for_match_with_spans(body)
        position = normalized_body.find(normalized_before)
        if position < 0:
            continue
        span_start = body_spans[position][0]
        span_end = body_spans[position + len(normalized_before) - 1][1]
        start = body_start + span_start
        end = body_start + span_end
        return current[:start] + replacement + current[end:]
    return None


def _replace_verify_fragment(current, before, after):
    """Replace by exact text, normalized text, then a matching math fragment."""
    position = current.find(before)
    if position >= 0:
        return (
            current[:position] + after + current[position + len(before):],
            "exact",
        )

    normalized_before = _normalize_for_match(before)
    normalized_current, current_spans = _normalize_for_match_with_spans(current)
    if normalized_before:
        position = normalized_current.find(normalized_before)
        if position >= 0:
            start = current_spans[position][0]
            end = current_spans[position + len(normalized_before) - 1][1]
            return current[:start] + after + current[end:], "normalized"

    repaired = _replace_verify_formula_fragment(current, before, after)
    if repaired is not None:
        return repaired, "formula"
    return None, ""


def _apply_verify_fixes(questions, fixes):
    """Apply whole-field or recovered fragment fixes with formula validation."""
    if not isinstance(fixes, list) or not fixes:
        return questions, 0, 0, False

    original = copy.deepcopy(questions)
    working = copy.deepcopy(questions)
    by_number = {}
    for index, question in enumerate(working):
        if not isinstance(question, dict):
            continue
        for key in _question_number_keys(question.get("number")):
            by_number.setdefault(key, index)

    applied = 0
    unmatched = 0
    seen = set()
    for item in fixes:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or "").strip()
        if field not in {"stem", "answer", "solution"}:
            continue
        number = item.get("number")
        question_index = next(
            (
                by_number[key]
                for key in _question_number_keys(number)
                if key in by_number
            ),
            None,
        )
        if question_index is None:
            before = str(
                item.get("find")
                or item.get("before")
                or item.get("rewritten")
                or ""
            )
            unmatched += 1
            _log.info(
                "[scan] verify fix not matched number=%s field=%s before=%s",
                number,
                field,
                before[:80],
            )
            continue

        rewritten = item.get("rewritten")
        if "rewritten" in item:
            before = str(rewritten or "")
            after = rewritten if isinstance(rewritten, str) else str(rewritten or "")
        else:
            before = str(item.get("find") or item.get("before") or "")
            after = str(item.get("replace") or item.get("after") or "")
        fix_key = (question_index, field, before, after)
        if fix_key in seen:
            continue
        seen.add(fix_key)
        current = working[question_index].get(field)
        if not isinstance(current, str):
            unmatched += 1
            _log.info(
                "[scan] verify fix not matched number=%s field=%s before=%s",
                number,
                field,
                before[:80],
            )
            continue

        if "rewritten" in item:
            if not isinstance(rewritten, str):
                unmatched += 1
                _log.info(
                    "[scan] verify fix not matched number=%s field=%s before=%s",
                    number,
                    field,
                    before[:80],
                )
                continue
            if rewritten == current:
                continue
            working[question_index][field] = rewritten
            _log.info(
                "[scan] verify fix matched number=%s field=%s mode=rewritten",
                number,
                field,
            )
            applied += 1
            continue

        if not before or before == after:
            continue
        replacement, mode = _replace_verify_fragment(current, before, after)
        if replacement is None:
            unmatched += 1
            _log.info(
                "[scan] verify fix not matched number=%s field=%s before=%s",
                number,
                field,
                before[:80],
            )
            continue
        working[question_index][field] = replacement
        _log.info(
            "[scan] verify fix matched number=%s field=%s mode=%s",
            number,
            field,
            mode,
        )
        applied += 1

    if not applied:
        return questions, 0, unmatched, False
    try:
        before_errors = _formula_validation_error_count(original)
        after_errors = _formula_validation_error_count(working)
    except Exception as exc:  # noqa: BLE001 - unsafe fixes must be discarded
        _log.warning(
            "[scan] verify validation failed; keeping original page: %s",
            str(exc)[:160],
        )
        return questions, 0, unmatched, True
    if after_errors > before_errors:
        _log.warning(
            "[scan] verify fixes rejected validation_errors=%d->%d applied=%d",
            before_errors,
            after_errors,
            applied,
        )
        return questions, 0, unmatched, False
    return working, applied, unmatched, False


def _verify_transcription(questions, image_bytes, key, base, model, deadline):
    """Run one image-backed verification; a failed verification keeps the page."""
    counters = {
        "verify_calls": 0,
        "verify_fixes": 0,
        "verify_failed": 0,
        "verify_unmatched": 0,
    }
    if _question_formula_count(questions) < 1:
        return questions, counters, 0

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        counters["verify_failed"] = 1
        _log.warning("[scan] verify skipped because page timeout was exhausted")
        return questions, counters, 0

    counters["verify_calls"] = 1
    try:
        prompt = (
            PROMPT_VERIFY
            + "\n\n识别结果="
            + json.dumps(questions, ensure_ascii=False)
        )
        text, _reasoning_tokens, _finish_reason = _post_vision(
            image_bytes,
            key,
            base,
            model,
            VERIFY_MAX_TOKENS,
            min(VERIFY_TIMEOUT_SECONDS, remaining),
            prompt=prompt,
        )
        payload = _json_payload(text)
        fixes = payload.get("fixes") if isinstance(payload, dict) else None
        if not isinstance(fixes, list):
            raise ScanPageError("复核结果里没有 fixes 数组")
        corrected, applied, unmatched, validation_failed = _apply_verify_fixes(
            questions,
            fixes,
        )
    except Exception as exc:  # noqa: BLE001 - verification must not lose the page
        counters["verify_failed"] = 1
        _log.warning(
            "[scan] verify failed reason=%s finish=%s chars=%d err=%s",
            getattr(exc, "reason", "-"), locals().get("_finish_reason", "-"),
            len(locals().get("text") or ""),
            str(exc)[:160],
        )
        return questions, counters, 1

    counters["verify_fixes"] = applied
    counters["verify_failed"] = 1 if validation_failed else 0
    counters["verify_unmatched"] = unmatched
    _log.info(
        "[scan] verify result fixes=%d unmatched=%d failed=%d",
        applied,
        unmatched,
        int(validation_failed),
    )
    return corrected, counters, 1


def _transcribe_page_impl(image_bytes, key, base, model):
    """Transcribe one image block; truncation is raised for adaptive splitting."""
    if not key:
        raise ScanPageError("未配置 AI Key")
    deadline = time.monotonic() + PAGE_TIMEOUT_SECONDS
    request_count = 0
    reasoning_seen = []

    def finish(questions):
        completed_questions, retry_requests = _retry_missing_answer_fields(
            questions,
            image_bytes,
            key,
            base,
            model,
            deadline,
        )
        verified, verify_stats, verify_requests = _verify_transcription(
            completed_questions,
            image_bytes,
            key,
            base,
            model,
            deadline,
        )
        verified = _finalize_review_flags(verified)
        return verified, request_count + retry_requests + verify_requests, verify_stats

    for attempt_index, max_tokens in enumerate(
        TRANSCRIBE_TOKEN_LIMITS,
        start=1,
    ):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScanPageError(
                "单块转录超过 %d 秒" % PAGE_TIMEOUT_SECONDS,
                request_count=request_count,
            )
        try:
            request_count += 1
            text, reasoning_tokens, finish_reason = _post_vision(
                image_bytes,
                key,
                base,
                model,
                max_tokens,
                remaining,
                prompt=PROMPT,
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
        _log.info(
            "[scan] vision response finish_reason=%s max_tokens=%d",
            finish_reason or "unknown",
            max_tokens,
        )
        if truncated:
            if attempt_index < len(TRANSCRIBE_TOKEN_LIMITS):
                _log.warning(
                    "[scan] vision response truncated; retrying with "
                    "increased max_tokens=%d->%d finish_reason=%s",
                    TRANSCRIBE_TOKEN_LIMITS[attempt_index - 1],
                    TRANSCRIBE_TOKEN_LIMITS[attempt_index],
                    finish_reason or "unknown",
                )
                continue
            reasoning = (
                "未知"
                if reasoning_tokens is None
                else str(reasoning_tokens)
            )
            raise ScanPageTruncated(
                "单块在模型输出上限 %d tokens 下仍被截断"
                "（finish_reason=%s，其中推理已用 %s tokens）；"
                "该块内容确实超过单次输出上限，需要继续拆块，不是 PDF 损坏"
                % (max_tokens, finish_reason or "unknown", reasoning),
                request_count=request_count,
                max_tokens=max_tokens,
            )
        if text.strip():
            try:
                payload = _json_payload(text)
            except ScanPageError as exc:
                exc.request_count = request_count
                raise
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
            return finish(questions)
        if attempt_index < len(TRANSCRIBE_TOKEN_LIMITS):
            _log.warning(
                "[scan] vision content empty; retrying with increased "
                "max_tokens=%d->%d finish_reason=%s",
                TRANSCRIBE_TOKEN_LIMITS[attempt_index - 1],
                TRANSCRIBE_TOKEN_LIMITS[attempt_index],
                finish_reason or "unknown",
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


def _merge_verify_stats(items):
    stats = {
        "verify_calls": 0,
        "verify_fixes": 0,
        "verify_failed": 0,
        "verify_unmatched": 0,
    }
    for item in items:
        for key in stats:
            stats[key] += int((item or {}).get(key) or 0)
    return stats


def _transcribe_adaptive_image(
    image_bytes,
    key,
    base,
    model,
    depth=0,
    position="整页",
):
    """Transcribe an image, recursively splitting truncated blocks."""
    try:
        questions, request_count, verify_stats = _transcribe_page_impl(
            image_bytes,
            key,
            base,
            model,
        )
        return questions, request_count, verify_stats, _empty_split_info()
    except ScanPageTruncated as exc:
        used_requests = max(1, int(getattr(exc, "request_count", 1) or 1))
        token_limit = int(
            getattr(exc, "max_tokens", None) or TRANSCRIBE_MAX_TOKENS
        )
        if depth >= MAX_SPLIT_DEPTH:
            raise ScanPageSplitError(
                "%s切到第 %d 层仍无法完整识别：每块都已把输出预算提高到"
                "模型上限 %d tokens，仍被截断；说明该区域内容确实过长，"
                "不是 PDF 损坏"
                % (position, depth, token_limit),
                request_count=used_requests,
            ) from exc

        blocks = _split_image_vertically(image_bytes)
        child_depth = depth + 1
        child_labels = ("上部", "下部")
        chunks = []
        child_stats = []
        child_split_info = []
        for label, block in zip(child_labels, blocks):
            child_position = label if depth == 0 else "%s→%s" % (position, label)
            try:
                questions, requests_used, verify_stats, split_info = (
                    _transcribe_adaptive_image(
                        block,
                        key,
                        base,
                        model,
                        depth=child_depth,
                        position=child_position,
                    )
                )
            except ScanPageError as child_exc:
                used_requests += max(
                    1,
                    int(getattr(child_exc, "request_count", 1) or 1),
                )
                if isinstance(child_exc, ScanPageSplitError):
                    child_exc.request_count = used_requests
                    raise
                raise ScanPageError(
                    "%s在第 %d 层仍无法完整识别：%s"
                    % (child_position, child_depth, child_exc),
                    request_count=used_requests,
                ) from child_exc
            used_requests += int(requests_used or 0)
            chunks.append(questions)
            child_stats.append(verify_stats)
            child_split_info.append(split_info)

        split_info = _merge_split_info(
            child_split_info,
            child_depth,
            token_limit=token_limit,
        )
        split_info["split_count"] = 1 + sum(
            int(item.get("split_count") or 0) for item in child_split_info
        )
        return (
            _merge_chunk_questions(chunks),
            used_requests,
            _merge_verify_stats(child_stats),
            split_info,
        )


def _transcribe_and_repair_page(image_bytes, key, base, model):
    questions, request_count, verify_stats, split_info = _transcribe_adaptive_image(
        image_bytes,
        key,
        base,
        model,
    )
    questions, repair_requests = _repair_suspicious_math(
        questions, image_bytes, key, base, model
    )
    return questions, request_count + repair_requests, verify_stats, split_info


def transcribe_page(image_bytes, key, base, model):
    """Transcribe one page, splitting dense blocks before math repair."""
    questions, _request_count, _verify_stats, _split_info = (
        _transcribe_and_repair_page(
            image_bytes,
            key,
            base,
            model,
        )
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


def _fill_cached_missing_questions(questions, key, base, model):
    """Fill old scan-cache gaps with the same AI solver used by PDF import."""
    pending = [
        (index, question)
        for index, question in enumerate(questions or [])
        if question.get("_cache_hit") and _missing_answer_fields(question)
    ]
    stats = {
        "requested": len(pending),
        "filled": 0,
        "failed": 0,
        "batches": 0,
    }
    if not pending:
        _finalize_review_flags(questions)
        return stats
    if not key:
        for _index, question in pending:
            question["needs_review"] = True
        stats["failed"] = len(pending)
        return stats

    for start in range(0, len(pending), AI_FILL_BATCH_SIZE):
        batch = pending[start:start + AI_FILL_BATCH_SIZE]
        ai_items = [
            {
                "line": index + 1,
                "type": _question_type(
                    question.get("stem"),
                    question.get("options") or {},
                ),
                "stem": "\n".join(
                    [
                        str(question.get("stem") or "").strip(),
                        *[
                            "%s. %s" % (label, value)
                            for label, value in (
                                question.get("options") or {}
                            ).items()
                            if str(value or "").strip()
                        ],
                    ]
                ).strip(),
                "answer": question.get("answer") or "",
                "solution": question.get("solution") or "",
            }
            for index, question in batch
        ]
        stats["batches"] += 1
        try:
            result = autolevel.generate_solutions(
                ai_items,
                key,
                base,
                model,
                max_workers=AI_FILL_WORKERS,
            )
            by_line = {
                str(item.get("line")): item
                for item in result.get("results") or []
                if isinstance(item, dict)
            }
        except Exception as exc:  # noqa: BLE001 - import must finish
            _log.warning(
                "[scan] cached-question AI fill failed: %s",
                str(exc)[:160],
            )
            by_line = {}

        for index, question in batch:
            generated = by_line.get(str(index + 1)) or {}
            if (
                not str(question.get("answer") or "").strip()
                and generated.get("ok")
                and str(generated.get("answer") or "").strip()
            ):
                question["answer"] = str(generated.get("answer") or "").strip()
                question["answer_source"] = "ai"
                stats["filled"] += 1
            if (
                not str(question.get("solution") or "").strip()
                and generated.get("ok")
                and generated.get("solution")
            ):
                steps = [
                    str(step).strip()
                    for step in generated.get("solution") or []
                    if str(step).strip()
                ]
                if steps:
                    question["solution"] = "\n".join(steps)
                    question["solution_source"] = "ai"
                    stats["filled"] += 1
            if (
                not str(question.get("answer") or "").strip()
                and re.search(r"证明|求证", str(question.get("stem") or ""))
            ):
                conclusions = re.findall(
                    r"(?:故|因此|所以|从而|综上所述)\s*[，,:：]?\s*"
                    r"([^。；;\n]{1,240})",
                    str(question.get("solution") or ""),
                )
                for conclusion in reversed(conclusions):
                    answer = conclusion.strip()
                    if answer and not re.search(
                        r"无法确定|不能确定|需补|缺少",
                        answer,
                    ):
                        question["answer"] = answer
                        question["answer_source"] = "ai"
                        stats["filled"] += 1
                        break
            if _missing_answer_fields(question):
                question["needs_review"] = True
                stats["failed"] += 1
            else:
                question.pop("needs_review", None)
    return stats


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
    model_used = normalize_vision_model(model)
    cache_dir = os.path.abspath(cache_dir or os.path.join(db.DATA_DIR, "_scan_cache"))
    pdf_hash = _file_sha1(path)
    os.makedirs(os.path.join(cache_dir, pdf_hash[:12]), exist_ok=True)

    lock = threading.Lock()
    completed = 0
    cache_hits = 0
    model_requests = 0
    verify_calls = 0
    verify_fixes = 0
    verify_failed = 0
    verify_unmatched = 0
    successful_pages = 0
    raw_questions = []
    failures = []
    empty_pages = []
    split_pages = []
    stats = {
        "model_used": model_used,
        "cache_hits": 0,
        "model_requests": 0,
        "verify_calls": 0,
        "verify_fixes": 0,
        "verify_failed": 0,
        "verify_unmatched": 0,
        "failed_pages": [],
        "empty_pages": [],
        "split_pages": [],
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
            cached = [
                dict(question, _cache_hit=True)
                for question in cached
                if isinstance(question, dict)
            ]
            return page_no, cached, None, True, 0, {}, {}
        if cancelled():
            raise ScanCancelled()
        with pymupdf.open(path) as pdf:
            image = render_page(pdf, page_no - 1)
        try:
            _log.info(
                "[scan] model request start pdf=%s page=%d",
                pdf_hash[:12], page_no,
            )
            (
                questions,
                requests_used,
                verify_stats,
                split_info,
            ) = _transcribe_and_repair_page(
                image,
                key,
                base,
                model_used,
            )
        except ScanPageError as exc:
            return (
                page_no,
                [],
                str(exc),
                False,
                max(1, int(getattr(exc, "request_count", 1) or 1)),
                {},
                {},
            )
        try:
            _write_cache(cache_path, page_no, questions)
        except OSError as exc:
            _log.warning(
                "[scan] cache write failed pdf=%s page=%d error=%s",
                pdf_hash[:12], page_no, exc,
            )
        return (
            page_no,
            questions,
            None,
            False,
            requests_used,
            verify_stats,
            split_info,
        )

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
                        (
                            _,
                            questions,
                            error,
                            cache_hit,
                            request_count,
                            page_verify_stats,
                            page_split_info,
                        ) = future.result()
                    except ScanCancelled:
                        stopped = True
                        continue
                    except Exception as exc:  # noqa: BLE001 - isolate one page
                        (
                            questions,
                            error,
                            cache_hit,
                            request_count,
                            page_verify_stats,
                            page_split_info,
                        ) = [], str(exc), False, 0, {}, {}
                    with lock:
                        completed += 1
                        if cache_hit:
                            cache_hits += 1
                        model_requests += request_count
                        verify_calls += int(page_verify_stats.get("verify_calls") or 0)
                        verify_fixes += int(page_verify_stats.get("verify_fixes") or 0)
                        verify_failed += int(page_verify_stats.get("verify_failed") or 0)
                        verify_unmatched += int(
                            page_verify_stats.get("verify_unmatched") or 0
                        )
                        if error:
                            failures.append({"page": page_no, "error": error})
                        else:
                            successful_pages += 1
                            if not questions:
                                empty_pages.append(page_no)
                            if int((page_split_info or {}).get("split_count") or 0):
                                split_pages.append({
                                    "page": page_no,
                                    "split_count": int(
                                        page_split_info.get("split_count") or 0
                                    ),
                                    "leaf_blocks": int(
                                        page_split_info.get("leaf_blocks") or 2
                                    ),
                                    "max_depth": int(
                                        page_split_info.get("max_depth") or 1
                                    ),
                                    "token_limit": int(
                                        page_split_info.get("token_limit")
                                        or TRANSCRIBE_MAX_TOKENS
                                    ),
                                })
                            raw_questions.extend(
                                dict(question, _page=page_no, _page_order=index)
                                for index, question in enumerate(questions)
                            )
                        questions_so_far = len(_dedup_questions(raw_questions))
                        empty_pages_so_far = sorted(empty_pages)
                        failed_pages_so_far = sorted(
                            failures, key=lambda item: item["page"]
                        )
                        split_pages_so_far = sorted(
                            split_pages, key=lambda item: item["page"]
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
                                verify_calls,
                                verify_fixes,
                                verify_failed,
                                verify_unmatched,
                                split_pages_so_far,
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

    stats["model_used"] = model_used
    stats["cache_hits"] = cache_hits
    stats["model_requests"] = model_requests
    stats["verify_calls"] = verify_calls
    stats["verify_fixes"] = verify_fixes
    stats["verify_failed"] = verify_failed
    stats["verify_unmatched"] = verify_unmatched
    stats["failed_pages"] = sorted(failures, key=lambda item: item["page"])
    stats["empty_pages"] = sorted(empty_pages)
    stats["split_pages"] = sorted(split_pages, key=lambda item: item["page"])
    stats["successful_pages"] = successful_pages
    _log.info(
        "[scan] verify stats calls=%d fixes=%d failed=%d unmatched=%d",
        verify_calls,
        verify_fixes,
        verify_failed,
        verify_unmatched,
    )
    if cancelled() or stopped:
        raise ScanCancelled("任务已取消")
    ordered = sorted(
        raw_questions,
        key=lambda question: (
            int(question.get("_page") or 0),
            int(question.get("_page_order") or 0),
        ),
    )
    questions = _dedup_questions(ordered)
    ai_fill_stats = _fill_cached_missing_questions(
        questions,
        key,
        base,
        model_used,
    )
    return {
        "questions": questions,
        "failed_pages": stats["failed_pages"],
        "page_errors": stats["failed_pages"],
        "empty_pages": stats["empty_pages"],
        "split_pages": stats["split_pages"],
        "split_notices": split_page_notices(stats["split_pages"]),
        "successful_pages": stats["successful_pages"],
        "cache_hits": cache_hits,
        "model_requests": model_requests,
        "verify_calls": stats["verify_calls"],
        "verify_fixes": stats["verify_fixes"],
        "verify_failed": stats["verify_failed"],
        "verify_unmatched": stats["verify_unmatched"],
        "model_used": stats["model_used"],
        "pdf_hash": pdf_hash,
        "ai_fill": ai_fill_stats,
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
    """给扫描件转录出来的题打标记：来源是扫描件 + 公式风险。

    标记写进 stats，随题目一起入库；审核队列据此拦住"公式没核对就通过"。
    本地规则修格式在这之前已经跑过（normalize_scanned_latex），这里只判残留风险。

    入参形状必须原样返回：
    - dict（行号 → 题，build_preview 产出的 _questions）→ 返回同结构的 dict。
      直接 for 会拿到 int 键再 dict(int) 报 'int' object is not iterable；
      而返回 list 会丢行号，下游按行号找回题目时就报「预览中找不到该行」。
    - list / None → 返回 list。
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
            entries.append({
                "line": line_no,
                "question": None,
                "reason": "题干为空",
                "notes": ["题干为空"],
                "fields": {},
            })
            continue
        options_map = raw.get("options") if isinstance(raw.get("options"), dict) else {}
        options = [
            str(options_map[label]).strip()
            for label in "ABCDEF"
            if options_map.get(label) not in (None, "")
        ]
        answer = str(raw.get("answer") or "").strip()
        solution_text = str(raw.get("solution") or "").strip()
        if not answer:
            answer = _extract_prefixed_answer(solution_text)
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
        for field in ("answer_source", "solution_source"):
            value = str(raw.get(field) or "").strip()
            if value:
                question[field] = value
        if raw.get("needs_review"):
            question["needs_review"] = True
        question, math_report = mathnorm.normalize_question(question)
        question["_math_normalization"] = math_report
        question["_import_original"] = math_report["original"]

        notes = []
        if raw.get("note"):
            notes.append(str(raw.get("note")).strip())
        if kp_invalid:
            notes.append("知识点「%s」待人工补充或新增" % kp_raw)
        if level_missing and raw.get("level_raw"):
            notes.append("难度「%s」不是 0–5，待人工确认" % raw.get("level_raw"))
        # 证明题的结论就在题干和解析里，没有独立答案文本是正常情况，
        # 不应把整道题长期标成「扫描件未识别到答案」。
        if not answer and qtype != "proof":
            notes.append("未识别到答案，可用 AI 补")
        if not solution:
            notes.append("未识别到解析，可用 AI 补")
        if question.get("needs_review"):
            notes.append("答案或解析仍为空，待人工核对")
        if not math_report.get("ok", True):
            math_error = next(
                (
                    str(result.get("error") or "")
                    for result in (math_report.get("fields") or {}).values()
                    if not result.get("ok", True)
                ),
                "",
            )
            notes.append(
                "公式仍无法排版：%s" % (math_error or "请展开题目检查")
            )
        entries.append({
            "line": line_no,
            "question": question,
            "reason": "；".join(note for note in notes if note),
            "notes": [note for note in notes if note],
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
    report["split_pages"] = list(result.get("split_pages") or [])
    report["split_notices"] = list(result.get("split_notices") or [])
    report["cache_hits"] = int(result.get("cache_hits") or 0)
    report["model_requests"] = int(result.get("model_requests") or 0)
    report["verify_calls"] = int(result.get("verify_calls") or 0)
    report["verify_fixes"] = int(result.get("verify_fixes") or 0)
    report["verify_failed"] = int(result.get("verify_failed") or 0)
    report["verify_unmatched"] = int(result.get("verify_unmatched") or 0)
    report["model_used"] = str(result.get("model_used") or "")
    report["ai_fill"] = dict(result.get("ai_fill") or {})
    for item in report.get("items") or []:
        item["kp_suggest"] = ""
        item["kp_suggest_reason"] = ""
        item["need_new"] = False
    return report
