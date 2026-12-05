# -*- coding: utf-8 -*-
"""题库导入：CSV / Excel(.xlsx) / JSON / JSONL / 纯文本(.txt/.md)。

用法：
    python -m app.import_csv 文件路径
    （也可以被 /api/admin/import 直接调用：import_file(path) -> dict）

报告的最后一个 stdout 行必须是 JSON：
    {"total":5,"ok":3,"rejected":1,"skipped":1,"pending":3,"pending_tag":2,
     "pending_solution":1,"rejects":[{"line":3,"reason":"..."}]}

规则：
  · 列名认中文别名，列顺序随意，缺列按空处理
  · 知识点为空 = 接受，但标 pending_tag（不进学生可见库）
  · 知识点不在枚举内 = 接受并清空知识点，标警告等待人工打标
  · 题干出现图片形态（base64 / ![](...) / <img>）= 驳回
  · 解析出现「略」「同上」= 驳回
  · 幂等：同一文件导两次，题数不变
"""
import csv
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import zipfile
import hashlib
from xml.etree import ElementTree as ET

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, mathnorm, paths  # noqa: E402
from app.kp_alias import normalize_kp  # noqa: E402

_log = logging.getLogger("uvicorn.error")

STEM_KEYS = ("stem", "question", "题干", "题目", "问题", "Stem", "STEM")
ID_KEYS = ("id", "题号")
ANSWER_KEYS = ("answer", "答案", "Answer", "正确答案")
SOLUTION_KEYS = ("analysis", "explain", "explanation", "解析", "解答",
                 "solution", "过程", "Solution", "详解")
KP_KEYS = ("section", "knowledge", "kp_main", "知识点", "主知识点", "kp", "大题", "部分")
SOURCE_KEYS = ("出处", "来源", "source", "Source")
LEVEL_KEYS = ("difficulty", "level", "难度", "Level", "难度档")
TYPE_KEYS = ("题型", "type", "Type")
OPT_KEYS = ("选项", "options", "Options")
IMAGE_KEYS = ("图片", "配图", "image", "images", "Image", "Images")

BANNED = {"略", "同上"}
IMG_PAT = re.compile(r"!\[[^\]]*\]\(|<img\b|data:image|base64,", re.I)
MIN_STEP_CHARS = 12
MAX_STEP_CHARS = 220
CONTINUATION_WORDS = (
    "由", "所以", "因此", "从而", "于是", "令", "则", "即", "其中",
    "又", "代入", "通常", "方法", "及", "并", "且", "而", "得", "故", "若",
    "当", "因为",
)
OPTION_SEP_RE = re.compile(r"\s*[;；｜\t]\s*")
OPTION_LABEL_RE = re.compile(r"(?<!\S)([A-Da-d])\s*[.．、:：]\s*")
LATEX_HINT_RE = re.compile(r"\\[A-Za-z]+|(^|[^\\])[\^_]")
STRUCTURAL_KP_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.]|第[一二三四五六七八九十]+部分)"
    r"|(?:选择题|填空题|计算题|证明题|判断题)"
)
UNWRAPPED_MATH_COMMAND_RE = re.compile(r"\\[A-Za-z]+")
UNWRAPPED_MATH_SYMBOL_RE = re.compile(r"[∫√∑∞→≤≥]")
UNWRAPPED_MATH_SCRIPT_RE = re.compile(
    r"[A-Za-z0-9\\)\]}]\s*[\^_]\s*(?=[A-Za-z0-9({\\])"
)


def _split_labeled_part(part):
    """若单个片段仍含 A/B/C/D 行标，按行标继续拆成四个选项。"""
    matches = list(OPTION_LABEL_RE.finditer(part))
    if len(matches) != 4 or "".join(m.group(1).upper() for m in matches) != "ABCD":
        return None
    pieces = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(part)
        pieces.append(part[match.end():end].strip())
    return pieces if all(pieces) else None


def ensure_math_dollars(value):
    """无 $ 但含 LaTeX 命令/上下标的选项，自动补一层行内公式定界。"""
    text = str(value or "").strip()
    if not text or "$" in text:
        return text
    return "$%s$" % text if LATEX_HINT_RE.search(text) else text


def _has_unpaired_dollar(value):
    """判断文本里是否有未配对的公式定界符。"""
    return _formula_dollar_count(value) % 2 == 1


def _formula_dollar_count(value):
    """统计公式定界符数量，忽略转义美元和正文里的金额写法（如 $5）。

    验收明确要求正文里的 ``$5`` 能通过，因此不能简单统计所有 ``$``。
    形如 ``$5$`` 仍视为公式；``$数字`` 只有在上下文明确是正文金额时才忽略。
    """
    text = str(value or "").replace("\\$", "")
    count = 0
    for index, char in enumerate(text):
        if char != "$":
            continue
        tail = text[index:]
        amount = re.match(r"^\$\d+(?:\.\d+)?", tail)
        if amount:
            previous = next((ch for ch in reversed(text[:index]) if not ch.isspace()), "")
            not_formula_end = not previous or not (
                previous in "}^_" or (previous.isascii() and previous.isalpha()) or previous == ")"
            )
            rest = tail[amount.end():].lstrip()
            following = rest[:1]
            amount_context = not following or following in "。；！？，、）" or (
                "\u4e00" <= following <= "\u9fff"
            )
            if not_formula_end and amount_context:
                continue
        count += 1
    return count


def _amount_dollar_end(text, index):
    """Return the end of a plain-text dollar amount, or -1 for a formula."""
    amount = re.match(r"^\$\d+(?:\.\d+)?", text[index:])
    if not amount:
        return -1
    previous = next((ch for ch in reversed(text[:index]) if not ch.isspace()), "")
    not_formula_end = not previous or not (
        previous in "}^_"
        or (previous.isascii() and previous.isalpha())
        or previous == ")"
    )
    rest = text[index + amount.end():].lstrip()
    following = rest[:1]
    amount_context = (
        not following
        or following in "。；！？，、）"
        or "\u4e00" <= following <= "\u9fff"
    )
    return index + amount.end() if not_formula_end and amount_context else -1


def _is_escaped(text, index):
    backslashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 1


def _find_unescaped(text, needle, start):
    cursor = start
    while True:
        found = text.find(needle, cursor)
        if found < 0:
            return -1
        if not _is_escaped(text, found):
            return found
        cursor = found + 1


def _formula_ranges(value):
    """Return inclusive-exclusive spans for $...$ and $$...$$ delimiters."""
    text = str(value or "")
    ranges = []
    cursor = 0
    while cursor < len(text):
        if text[cursor] != "$" or _is_escaped(text, cursor):
            cursor += 1
            continue
        amount_end = _amount_dollar_end(text, cursor)
        if amount_end >= 0:
            cursor = amount_end
            continue
        width = 2 if text[cursor:cursor + 2] == "$$" else 1
        closing = _find_unescaped(text, "$" * width, cursor + width)
        end = len(text) if closing < 0 else closing + width
        ranges.append((cursor, end))
        cursor = end
    return ranges


def _position_inside_formula(position, ranges):
    return any(start < position < end for start, end in ranges)


def _formula_safe_fragments(value):
    """Split explicit separators only while outside formula delimiters."""
    text = str(value or "")
    ranges = _formula_ranges(text)
    fragments = []
    buffer = []
    cursor = 0

    def flush():
        fragment = _clean_solution_step("".join(buffer))
        if fragment:
            fragments.append(fragment)
        buffer.clear()

    def append_text(chunk):
        parts = re.split(r"\n|\\\||\||｜", chunk)
        for index, part in enumerate(parts):
            buffer.append(part)
            if index + 1 < len(parts):
                flush()

    for start, end in ranges:
        if cursor < start:
            append_text(text[cursor:start])
        buffer.append(text[start:end])
        cursor = end
    if cursor < len(text):
        append_text(text[cursor:])
    flush()
    return fragments


_MIXED_FORMULA_DELIMITER_PATTERNS = (
    (re.compile(r"(?<!\\)\\\([\s\S]*?\\\)"), r"\(...\)"),
    (re.compile(r"(?<!\\)\\\[[\s\S]*?\\\]"), r"\[...\]"),
)


def _mixed_formula_delimiters(value):
    """Return escaped delimiter forms nested inside dollar-delimited math."""
    text = str(value or "")
    found = []
    for start, end in _formula_ranges(text):
        width = 2 if text[start:start + 2] == "$$" else 1
        body = text[start + width:end - width]
        for pattern, label in _MIXED_FORMULA_DELIMITER_PATTERNS:
            if pattern.search(body) and label not in found:
                found.append(label)
    return found


def mixed_formula_delimiter_warning(
    stem="",
    answer="",
    solution="",
    options=None,
):
    """Describe dollar math that contains another escaped math delimiter pair."""
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(item or "") for item in solution)
    fields = [("题干", stem), ("答案", answer), ("解析", solution)]
    if isinstance(options, (list, tuple)):
        fields.extend(
            ("选项 %s" % chr(65 + index), value)
            for index, value in enumerate(options)
        )
    elif options not in (None, ""):
        fields.append(("选项", options))

    parts = []
    for label, value in fields:
        delimiters = _mixed_formula_delimiters(value)
        if not delimiters:
            continue
        parts.append(
            "%s里的 $...$ 又套了 %s。两套公式定界符混用会让页面显示乱码；"
            "请只保留外层的 $...$。"
            % (label, "、".join(delimiters))
        )
    return "；".join(parts)


SOLUTION_FORMULA_PENDING_NOTE = "解析公式待修，可用 AI 修公式"


def stem_formula_blocking_reason(stem):
    """Return the only formula errors that make an imported row unusable."""
    text = str(stem or "").strip()
    if not text:
        return "题干为空"
    mixed = mixed_formula_delimiter_warning(stem=text)
    if mixed:
        return mixed
    if _formula_dollar_count(text) % 2:
        return "题干公式 $ 未配对"
    return ""


def formula_warning(stem="", answer="", solution="", options=None):
    """返回公式结构提示；调用方只应根据题干字段决定是否阻断。"""
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(item or "") for item in solution)
    parts = []
    mixed = mixed_formula_delimiter_warning(stem, answer, solution, options)
    if mixed:
        parts.append(mixed)
    for label, value in (("题干", stem), ("答案", answer), ("解析", solution)):
        count = _formula_dollar_count(value)
        if count % 2:
            parts.append("%s公式 $ 未配对（%d 个）" % (label, count))
    return "；".join(parts)


def solution_formula_pending_note(solution="", math_report=None):
    """Return the shared non-blocking note for a malformed solution formula."""
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(step or "") for step in solution)
    if formula_warning(solution=solution):
        return SOLUTION_FORMULA_PENDING_NOTE
    result = ((math_report or {}).get("fields") or {}).get("solution") or {}
    if not result.get("ok", True):
        return SOLUTION_FORMULA_PENDING_NOTE
    if any(
        warning.get("field") == "solution"
        for warning in (math_report or {}).get("warnings") or []
    ):
        return SOLUTION_FORMULA_PENDING_NOTE
    return ""


def math_validation_reason(math_report, only_fields=None):
    """把首个公式校验错误整理成能直接展示给导入用户的人话。"""
    fields = (math_report or {}).get("fields") or {}
    allowed = set(only_fields or ("stem", "answer", "solution"))
    for field in ("stem", "answer", "solution"):
        if field not in allowed:
            continue
        result = fields.get(field) or {}
        if result.get("ok", True):
            continue
        label = {"stem": "题干", "answer": "答案", "solution": "解析"}[field]
        if field == "solution" and result.get("error_step"):
            label += "第 %s 步" % result["error_step"]
        error = str(result.get("error") or "").strip() or "公式无法渲染"
        error = re.sub(r"^KaTeX parse error:\s*", "", error, flags=re.I)
        original = str(result.get("original") or "").strip()
        if field == "solution" and error.startswith("公式 $ 未配对"):
            original = re.sub(r"\s+", " ", original)
            excerpt = original[:60] + ("…" if len(original) > 60 else "")
            return "解析里 $ 未配对（整段共 %d 个 $）——原文：%s" % (
                _formula_dollar_count(original),
                excerpt or "空",
            )
        original = re.sub(r"\s+", " ", original)
        original_excerpt = original[:40] + ("…" if len(original) > 40 else "")
        formula = str(result.get("formula") or "").strip()
        subject = "%s里的公式 %s" % (
            label,
            _formula_display(formula, error),
        ) if formula else label
        return "%s（原文前 40 字：%s）渲染失败：%s" % (
            subject,
            original_excerpt or "空",
            error[:300],
        )
    if only_fields is None:
        return "公式渲染失败（请检查题干、答案和解析）"
    return ""


def _formula_display(formula, error=""):
    """Return a compact dollar-delimited formula excerpt around the error."""
    value = str(formula or "").strip()
    limit = 160
    if len(value) > limit:
        command = re.search(r"\\([A-Za-z]+)", str(error or ""))
        anchor = value.find("\\" + command.group(1)) if command else -1
        if anchor < 0:
            anchor = 0
        start = max(0, anchor - 50)
        end = min(len(value), start + limit)
        value = (
            ("…" if start else "")
            + value[start:end]
            + ("…" if end < len(value) else "")
        )
    if value.startswith("$") and value.endswith("$"):
        return value
    return "$%s$" % value


def math_validation_warnings(math_report):
    """Format non-blocking KaTeX warnings retained after tolerant retries."""
    warnings = []
    fields = (math_report or {}).get("fields") or {}
    for warning in (math_report or {}).get("warnings") or []:
        field = warning.get("field") or ""
        result = fields.get(field) or {}
        label = {"stem": "题干", "answer": "答案", "solution": "解析"}.get(
            field,
            "公式",
        )
        step = warning.get("error_step")
        if field == "solution" and step:
            label += "第 %s 步" % step
        formula = str(warning.get("formula") or "").strip()
        subject = "%s里的公式 %s" % (
            label,
            _formula_display(formula, warning.get("error")),
        ) if formula else label
        original = str(
            warning.get("original") or result.get("original") or ""
        ).strip()
        original = re.sub(r"\s+", " ", original)
        original_excerpt = original[:40] + ("…" if len(original) > 40 else "")
        command = str(warning.get("tolerant_command") or "").strip()
        suffix = "（已宽容放行 \\%s）" % command if command else "（已宽容放行）"
        error = re.sub(
            r"^KaTeX parse error:\s*",
            "",
            str(warning.get("error") or "").strip(),
            flags=re.I,
        )
        warnings.append("%s（原文前 40 字：%s）渲染提醒：%s%s" % (
            subject,
            original_excerpt or "空",
            error[:240],
            suffix,
        ))
    return warnings


def _split_options(raw):
    """按分隔符和 A/B/C/D 行标切分，并补齐缺失的公式定界。"""
    raw = str(raw or "").strip()
    if not raw:
        return []

    parts = [part.strip() for part in OPTION_SEP_RE.split(raw) if part.strip()]
    expanded = []
    for part in parts:
        expanded.extend(_split_labeled_part(part) or [part])

    # 先保留已有但未配对的 $，由 validate() 明确驳回；不能把坏定界
    # 再包一层后误当成合法公式。
    if any(part.count("$") % 2 or part.count("|") % 2 for part in expanded):
        return [raw]

    cleaned = [re.sub(r"^\s*[A-Da-d]\s*[.．、:：]\s*", "", part) for part in expanded]
    return [ensure_math_dollars(part) for part in cleaned]


def _step_char_count(step):
    return len(re.sub(r"\s+", "", str(step)))


def _clean_solution_step(step):
    """去掉步骤首尾空白和分隔后残留的竖线及其转义形式。"""
    text = str(step or "").strip()
    text = re.sub(r"^(?:\\?\||｜)+", "", text).strip()
    text = re.sub(r"(?:\\?\||｜)+$", "", text).strip()
    return text


def _solution_boundaries(steps):
    """Return candidate step boundaries that are outside every formula."""
    text = "".join(str(step) for step in steps or [])
    formula_ranges = _formula_ranges(text)
    candidates = {}

    def add(position, priority):
        left, right = text[:position].rstrip()[-1:], text[position:].lstrip()[:1]
        substantive_right = re.search(r"[\w$\u4e00-\u9fff]", text[position:])
        if not substantive_right:
            return
        if left and right and all("\u4e00" <= char <= "\u9fff" for char in (left, right)):
            return
        if (0 < position < len(text)
                and not _position_inside_formula(position, formula_ranges)
                and not _continuation_start(text[position:])):
            candidates[position] = min(priority, candidates.get(position, 3))

    for match in re.finditer(r"[。；！？]", text):
        add(match.end(), 0)
    for _start, end in formula_ranges:
        remaining = text[end:].lstrip()
        if remaining[:1] not in ("。", "；", "！", "？"):
            add(end, 1)
    for index, char in enumerate(text):
        if char.isspace():
            add(index + 1, 3)
    return text, sorted(candidates.items())


def _continuation_start(value):
    """去掉前导标点后判断是否以连接词开头。"""
    text = re.sub(r"^[\s，,、；;：:]+", "", str(value or ""))
    return next((word for word in CONTINUATION_WORDS if text.startswith(word)), "")


def merge_solution_steps(steps, min_chars=MIN_STEP_CHARS, max_chars=MAX_STEP_CHARS):
    """Split sentences outside formulas; never cut through math delimiters."""
    text, boundaries = _solution_boundaries(steps)
    if not text:
        return []

    hard_boundaries = [position for position, priority in boundaries if priority == 0]
    sentence_ranges = []
    sentence_start = 0
    for sentence_end in hard_boundaries + [len(text)]:
        if sentence_start < sentence_end:
            sentence_ranges.append((sentence_start, sentence_end))
        sentence_start = sentence_end

    chunks = []
    for sentence_start, sentence_end in sentence_ranges:
        cursor = sentence_start
        while cursor < sentence_end:
            remaining = sentence_end - cursor
            if remaining <= max_chars:
                chunks.append(text[cursor:sentence_end])
                break
            window = [
                position for position, _priority in boundaries
                if cursor < position < sentence_end
                and position - cursor <= max(max_chars * 2, 400)
            ]
            if window:
                end = min(window, key=lambda position: (
                    abs(position - cursor - max_chars),
                    position,
                ))
            else:
                later = [
                    position for position, _priority in boundaries
                    if cursor < position < sentence_end
                ]
                end = later[0] if later else sentence_end
            chunks.append(text[cursor:end])
            cursor = end

    while (
        not hard_boundaries
        and len(chunks) > 1
        and len(_clean_solution_step(chunks[-1])) < min_chars
    ):
        chunks[-2:] = [chunks[-2] + chunks[-1]]
    while len(chunks) > 8:
        index = min(range(len(chunks) - 1),
                    key=lambda i: (len(chunks[i]) + len(chunks[i + 1]), i))
        chunks[index:index + 2] = [chunks[index] + chunks[index + 1]]

    cleaned = [_clean_solution_step(chunk) for chunk in chunks]
    coalesced = []
    pending = ""
    for chunk in cleaned:
        if not chunk:
            continue
        pending += chunk
        if _formula_dollar_count(pending) % 2 == 0:
            coalesced.append(pending)
            pending = ""
    if pending:
        if coalesced:
            coalesced[-1] += pending
        else:
            coalesced.append(pending)
    return coalesced


def split_solution_text(solution_raw):
    """Split solution text without ever cutting through a dollar formula."""
    text = (solution_raw or "").replace("\r\n", "\n").replace("\r", "\n")
    return merge_solution_steps(_formula_safe_fragments(text))


def _pick(row, keys):
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return str(row[k]).strip()
    # 大小写/空格容错
    norm = {str(k).strip().lower(): v for k, v in row.items()}
    for k in keys:
        v = norm.get(k.lower())
        if v not in (None, ""):
            return str(v).strip()
    return ""


def is_structural_kp(value):
    """大题标题/题型分区不是知识点，预览时静默忽略。"""
    text = re.sub(r"\s+", "", str(value or ""))
    return bool(text and STRUCTURAL_KP_RE.search(text))


def _pick_kp(row):
    """按别名顺序取第一个非空知识点，跳过 section 等结构标题。"""
    for key in KP_KEYS:
        value = _pick(row, (key,))
        if value and not is_structural_kp(value):
            return value
    return ""


def _outside_math_segments(value):
    """返回所有不在 $...$（含 $$...$$）里的文本片段。"""
    text = str(value or "")
    segments = []
    start = 0
    inside = False
    index = 0
    while index < len(text):
        if text[index] != "$":
            index += 1
            continue
        backslashes = 0
        cursor = index - 1
        while cursor >= 0 and text[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2:
            index += 1
            continue
        if not inside and start < index:
            segments.append(text[start:index])
        width = 2 if text[index:index + 2] == "$$" else 1
        inside = not inside
        index += width
        start = index
    if not inside and start < len(text):
        segments.append(text[start:])
    return segments


def has_unwrapped_math(value):
    """检测美元定界符之外、仍按纯文本书写的数学片段。"""
    for segment in _outside_math_segments(value):
        if (
            UNWRAPPED_MATH_COMMAND_RE.search(segment)
            or UNWRAPPED_MATH_SYMBOL_RE.search(segment)
            or UNWRAPPED_MATH_SCRIPT_RE.search(segment)
        ):
            return True
    return False


def _resolve_and_store_image(value):
    """解析图片路径并复制到可写 data/images，返回可入库的文件名。"""
    raw = str(value or "").strip()
    if not raw:
        return None, None
    candidates = []
    if os.path.isabs(raw):
        candidates.append(raw)
    elif os.sep in raw or "/" in raw or "\\" in raw:
        candidates.append(os.path.join(paths.RES_DIR, raw))
    else:
        candidates.append(os.path.join(paths.IMAGES_DIR, raw))
    source = next((p for p in candidates if os.path.isfile(p)), None)
    name = os.path.basename(raw.replace("\\", os.sep))
    target = os.path.join(paths.IMAGES_DIR, name)
    if source is None and os.path.isfile(target):
        source = target
    if source is None:
        return None, "图片文件不存在：%s" % raw
    try:
        os.makedirs(paths.IMAGES_DIR, exist_ok=True)
        if os.path.abspath(source) != os.path.abspath(target):
            if os.path.exists(target):
                with open(source, "rb") as src, open(target, "rb") as dst:
                    same = hashlib.sha256(src.read()).digest() == hashlib.sha256(dst.read()).digest()
                if not same:
                    return None, "图片文件名冲突：%s（data/images 中已有不同内容）" % name
            else:
                shutil.copy2(source, target)
    except Exception as e:
        return None, "图片复制失败：%s（%s）" % (raw, e)
    return name, None


def parse_images(raw):
    """把图片单元格解析成文件名数组；任一文件不存在则整行驳回。"""
    names = []
    for value in re.split(r"\s*[|｜]\s*", str(raw or "")):
        if not value.strip():
            continue
        name, err = _resolve_and_store_image(value)
        if err:
            return None, err
        if name not in names:
            names.append(name)
    return names, None


def _norm_type(v, options):
    """把中英文题型别名统一成库内四种题型，忽略大小写和空白。"""
    v = re.sub(r"\s+", "", str(v or "")).casefold()
    alias = {
        "single_choice": "single", "single": "single", "choice": "single",
        "mcq": "single", "选择": "single", "单选题": "single", "选择题": "single",
        "fill_blank": "blank", "fill": "blank", "blank": "blank",
        "填空": "blank", "填空题": "blank",
        "calculation": "calc", "calc": "calc", "compute": "calc",
        "计算": "calc", "计算题": "calc", "解答": "calc",
        "proof": "proof", "prove": "proof", "证明": "proof", "证明题": "proof",
    }
    if v in alias:
        return alias[v]
    return "single" if options else "calc"


def _normalize_level(level_raw):
    """解析并四舍五入难度；先校验原始值在 0–5，再换算为整数档。"""
    if level_raw in (None, ""):
        return 2, None
    raw_num = re.sub(r"[^\d.\-]", "", str(level_raw))
    try:
        numeric = float(raw_num)
    except (TypeError, ValueError):
        return None, "难度只收 0–5"
    if not math.isfinite(numeric) or numeric < 0 or numeric > 5:
        return None, "难度只收 0–5"
    return min(5, max(0, int(math.floor(numeric + 0.5)))), None


def _options_text(value):
    """把 JSON 选项对象按 A/B/C/D 顺序压成现有分号分隔格式。"""
    if not isinstance(value, dict):
        return _join_json_field(value, ";")
    normalized = {}
    for key, item in value.items():
        label = str(key).strip().upper()
        normalized[label] = item
    order = [label for label in "ABCD" if label in normalized]
    order.extend(label for label in normalized if label not in order)
    return ";".join(
        _join_json_field(normalized[label], "")
        for label in order
        if normalized[label] not in (None, "")
    )


def validate(row, line_no, math_validate=True):
    """返回 (question_dict, 驳回原因, 警告原因)；前两者互斥。"""
    external_id = _pick(row, ID_KEYS)
    stem = _pick(row, STEM_KEYS)
    answer = _pick(row, ANSWER_KEYS)
    solution_raw = _pick(row, SOLUTION_KEYS)
    raw_kp = _pick_kp(row)
    kp = normalize_kp(raw_kp) or ""
    source = _pick(row, SOURCE_KEYS)
    level_raw = _pick(row, LEVEL_KEYS)
    level_was_missing = level_raw in (None, "")
    type_raw = _pick(row, TYPE_KEYS)
    opt_raw = _pick(row, OPT_KEYS)
    image_raw = _pick(row, IMAGE_KEYS)

    if not stem:
        return None, "题干为空", None
    if IMG_PAT.search(stem):
        return None, "题干里出现了图片形态（截图/base64/<img>），题目只收 LaTeX 文本", None
    warning = ""
    # 证明题通常没有独立的最终答案文本；答案只作展示字段，空字符串可正常入库。
    # 先按行切；未到句末标点的行继续接到下一行，避免源文件一行一个短句时被硬拆。
    steps = split_solution_text(solution_raw)
    banned_hit = [x for x in steps if x in BANNED]
    if banned_hit:
        return None, "解析里出现「%s」，这类占位一律驳回" % banned_hit[0], None
    if raw_kp and not kp:
        warning = "知识点「%s」匹配不到现有知识点，待你补充或新增" % raw_kp
        source = "；".join(
            part for part in (source, "原知识点：%s" % raw_kp) if part
        )
        kp = ""

    level, level_err = _normalize_level(level_raw)
    if level_err:
        return None, level_err, None

    options = []
    if opt_raw:
        options = _split_options(opt_raw)
        for option_index, option in enumerate(options, 1):
            if option.count("$") % 2:
                warning = "；".join(part for part in (
                    warning,
                    "选项 %d 公式待修，可用 AI 修公式" % option_index,
                ) if part)
        pipe_count = sum(option.count("|") for option in options)
        if pipe_count % 2:
            return None, "选项中的 | 未成对（共 %d 个），拒绝入库" % pipe_count, None
    mixed_formula_reason = mixed_formula_delimiter_warning(
        stem,
        answer,
        solution_raw,
        options,
    )
    if mixed_formula_delimiter_warning(stem=stem):
        return None, mixed_formula_reason, None
    if mixed_formula_reason:
        warning = "；".join(part for part in (
            warning,
            mixed_formula_reason,
        ) if part)

    qtype = _norm_type(type_raw, options)
    if str(type_raw or "").strip():
        canonical_types = {
            "single_choice", "single", "choice", "mcq", "选择", "单选题", "选择题",
            "fill_blank", "fill", "blank", "填空", "填空题",
            "calculation", "calc", "compute", "计算", "计算题", "解答",
            "proof", "prove", "证明", "证明题",
        }
        normalized_raw = re.sub(r"\s+", "", str(type_raw)).casefold()
        if normalized_raw not in canonical_types:
            return (None,
                    "题型「%s」暂不支持，目前只收 选择/填空/计算/证明" % str(type_raw).strip(),
                    None)
    if qtype == "single" and not options:
        return None, "选择题要带选项（「选项」列用 ; / ； / ｜ / Tab 分隔）", None

    images, image_err = parse_images(image_raw)
    if image_err:
        return None, image_err, None

    qid = (
        external_id
        if re.fullmatch(r"GS\d-\d{2}-\d{4}", external_id)
        else db.make_qid(kp, stem)
    )
    q = {
        "id": qid,
        "stem": stem,
        "options": options,
        "answer": answer,
        "solution": steps,
        "kp_main": kp or None,
        "kp_rel": [],
        "level": level,
        "level_fit": None,
        "type": qtype,
        "source": source or None,
        # 导入一律进审核队列；带知识点的题也不能绕过人工审核。
        "proof_state": "pending",
        "images": images,
        "_level_was_missing": level_was_missing,
        "_kp_raw": raw_kp,
        "_kp_invalid": bool(raw_kp and not kp),
    }
    q, math_report = mathnorm.normalize_question(q, validate=math_validate)
    q["_math_normalization"] = math_report
    q["_import_original"] = math_report["original"]
    if not math_report["ok"]:
        math_warning = math_validation_reason(math_report)
        warning = "；".join(part for part in (warning, math_warning) if part)
    return q, None, warning or None


def prepare_for_db(question):
    """Move import-only metadata into the persistent stats JSON column."""
    q = dict(question)
    q.pop("_kp_raw", None)
    q.pop("_kp_invalid", None)
    original = q.pop("_import_original", None)
    review_metadata = {}
    for field in ("answer_source", "solution_source", "needs_review"):
        if field in q:
            review_metadata[field] = q.pop(field)
    if original or review_metadata:
        stats = dict(q.get("stats") or {
            "attempts": 0,
            "correct_rate": None,
            "level_fit": None,
        })
        if original:
            stats["import_original"] = original
        stats.update(review_metadata)
        q["stats"] = stats
    return q


# ------------------------------------------------------------------ 各种格式
def _row_has_content(row):
    return any(str(value).strip() for value in row.values() if value is not None)


def read_csv(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    sample = text[:4096]
    delim = ","
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except Exception:
        if text.count("\t") > text.count(","):
            delim = "\t"
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    return [
        (line_no, row)
        for line_no, row in enumerate(reader, 2)
        if _row_has_content(row)
    ]


class _ImportRows(list):
    """Rows plus xlsx-only sheet selection metadata."""

    def __init__(self, rows, sheets_read=None, sheets_skipped=None,
                 sheet_selection_fallback=False):
        super().__init__(rows)
        self.sheets_read = list(sheets_read or [])
        self.sheets_skipped = list(sheets_skipped or [])
        self.sheet_selection_fallback = bool(sheet_selection_fallback)


def _sheet_looks_like_questions(header):
    """Return whether a worksheet header contains a recognized stem column."""
    aliases = {str(alias).strip().casefold() for alias in STEM_KEYS}
    names = {
        str(value).strip().casefold()
        for value in (header or [])
        if str(value).strip()
    }
    return bool(names & aliases)


def _select_xlsx_payloads(payloads):
    """Choose all question sheets, or the first sheet when none qualifies."""
    selected = [
        index for index, (_title, header, _rows) in enumerate(payloads)
        if _sheet_looks_like_questions(header)
    ]
    fallback = not selected
    if fallback and payloads:
        selected = [0]
    selected_set = set(selected)
    sheets_read = []
    sheets_skipped = []
    for index, (title, _header, _rows) in enumerate(payloads):
        if index in selected_set:
            sheets_read.append(title)
        else:
            sheets_skipped.append(title)
            _log.info("跳过工作表 %s：表头没有题干列", title)
    return selected, sheets_read, sheets_skipped, fallback


def _xlsx_rows(path):
    """读取题目工作表，并保留工作表内真实行号。"""
    try:
        import openpyxl  # 有就用，没有也行
        wb = openpyxl.load_workbook(path, data_only=True)
        sheets = list(wb.worksheets)
        payloads = []
        for ws in sheets:
            header = []
            data_rows = []
            for row_no, values in enumerate(ws.iter_rows(values_only=True), 1):
                row_values = ["" if value is None else value for value in values]
                if not any(str(value).strip() for value in row_values):
                    continue
                if not header:
                    header = [str(value).strip() for value in row_values]
                    continue
                data_rows.append((row_no, row_values))
            payloads.append((ws.title, header, data_rows))
        selected, sheets_read, sheets_skipped, fallback = _select_xlsx_payloads(
            payloads
        )
        out = []
        for index in selected:
            title, header, data_rows = payloads[index]
            for row_no, row_values in data_rows:
                row = {
                    header[index]: row_values[index]
                    for index in range(min(len(header), len(row_values)))
                    if header[index]
                }
                out.append((
                    "%s!%d" % (title, row_no) if len(sheets) > 1 else row_no,
                    row,
                ))
        return _ImportRows(
            out,
            sheets_read=sheets_read,
            sheets_skipped=sheets_skipped,
            sheet_selection_fallback=fallback,
        )
    except ImportError:
        pass
    except Exception:
        pass

    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall(ns + "si"):
            shared.append("".join(t.text or "" for t in si.iter(ns + "t")))
    sheet_paths = sorted(
        (name for name in z.namelist()
         if re.match(r"xl/worksheets/sheet\d+\.xml$", name)),
        key=lambda name: int(re.search(r"(\d+)\.xml$", name).group(1)),
    )
    sheet_names = []
    workbook_path = "xl/workbook.xml"
    rels_path = "xl/_rels/workbook.xml.rels"
    if workbook_path in z.namelist() and rels_path in z.namelist():
        rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
        doc_rel_ns = (
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        )
        relationship_targets = {}
        rels_root = ET.fromstring(z.read(rels_path))
        for rel in rels_root.findall(rel_ns + "Relationship"):
            target = str(rel.get("Target") or "").lstrip("/")
            if target and not target.startswith("xl/"):
                target = "xl/" + target
            relationship_targets[rel.get("Id")] = target
        workbook_root = ET.fromstring(z.read(workbook_path))
        for sheet in workbook_root.iter(ns + "sheet"):
            target = relationship_targets.get(sheet.get(doc_rel_ns + "id"))
            if target in sheet_paths:
                sheet_names.append((str(sheet.get("name") or target), target))
    known_paths = {target for _title, target in sheet_names}
    for index, sheet_path in enumerate(sheet_paths, 1):
        if sheet_path not in known_paths:
            sheet_names.append(("Sheet%d" % index, sheet_path))

    payloads = []
    for title, sheet_path in sheet_names:
        root = ET.fromstring(z.read(sheet_path))
        grid = {}
        for row in root.iter(ns + "row"):
            for c in row.findall(ns + "c"):
                match = re.match(r"([A-Z]+)(\d+)", c.get("r") or "")
                if not match:
                    continue
                col = 0
                for ch in match.group(1):
                    col = col * 26 + ord(ch) - 64
                value = c.find(ns + "v")
                t = c.get("t")
                if t == "s" and value is not None:
                    text = shared[int(value.text)] if value.text and int(value.text) < len(shared) else ""
                elif t == "inlineStr":
                    inline = c.find(ns + "is")
                    text = "".join(x.text or "" for x in inline.iter(ns + "t")) if inline is not None else ""
                else:
                    text = value.text if value is not None else ""
                grid[(int(match.group(2)), col)] = text
        occupied = [r for (r, _), value in grid.items() if str(value).strip()]
        if not occupied:
            continue
        header_row, max_row = min(occupied), max(row_no for row_no, _ in grid)
        max_col = max(col for _, col in grid)
        header = [
            str(grid.get((header_row, col), "") or "").strip()
            for col in range(1, max_col + 1)
        ]
        data_rows = []
        for row_no in range(header_row + 1, max_row + 1):
            row_values = [
                grid.get((row_no, col), "")
                for col in range(1, max_col + 1)
            ]
            if any(str(value).strip() for value in row_values):
                data_rows.append((row_no, row_values))
        payloads.append((title, header, data_rows))

    selected, sheets_read, sheets_skipped, fallback = _select_xlsx_payloads(
        payloads
    )
    out = []
    for index in selected:
        title, header, data_rows = payloads[index]
        for row_no, row_values in data_rows:
            row = {
                header[col_index]: row_values[col_index]
                for col_index in range(min(len(header), len(row_values)))
                if header[col_index]
            }
            if _row_has_content(row):
                out.append((
                    "%s!%d" % (title, row_no) if len(sheet_names) > 1 else row_no,
                    row,
                ))
    return _ImportRows(
        out,
        sheets_read=sheets_read,
        sheets_skipped=sheets_skipped,
        sheet_selection_fallback=fallback,
    )


def read_xlsx(path):
    return _xlsx_rows(path)


LABEL_MAP = {
    "答案": ANSWER_KEYS, "解析": SOLUTION_KEYS, "解答": SOLUTION_KEYS,
    "知识点": KP_KEYS, "出处": SOURCE_KEYS, "来源": SOURCE_KEYS,
    "难度": LEVEL_KEYS, "题型": TYPE_KEYS, "选项": OPT_KEYS,
    "图片": IMAGE_KEYS, "配图": IMAGE_KEYS,
}
TAG_RE = re.compile(
    r"^\s*(题干|题目|答案|解析|解答|过程|知识点|出处|来源|难度|题型|选项|图片|配图)"
    r"\s*[:：]\s*(.*)$")


def read_text(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks, cur = [], []
    for line in text.split("\n"):
        if re.match(r"^\s*(---|####\s*)", line):
            if cur:
                blocks.append(cur)
            cur = []
            continue
        cur.append(line)
    if cur:
        blocks.append(cur)

    out = []
    for block in blocks:
        row = {}
        stem_lines, answer_lines, solution_lines = [], [], []
        current_field = None
        for line in block:
            m = TAG_RE.match(line)
            if m:
                key = m.group(1)
                val = m.group(2).strip()
                if key in ("题干", "题目"):
                    current_field = "stem"
                    if val:
                        stem_lines.append(val)
                elif key in ("答案",):
                    current_field = "answer"
                    if val:
                        answer_lines.append(val)
                elif key in ("出处", "来源"):
                    row.setdefault("出处", val)
                    current_field = "ignore"
                elif key in ("解析", "解答", "过程"):
                    current_field = "solution"
                    if val:
                        solution_lines.append(val)
                else:
                    row[key] = val
                    current_field = "ignore"
            else:
                value = line.strip()
                if not value:
                    continue
                if current_field == "solution":
                    solution_lines.append(value)
                elif current_field == "answer":
                    answer_lines.append(value)
                elif current_field in (None, "stem"):
                    current_field = "stem"
                    stem_lines.append(value)
        if answer_lines:
            row["答案"] = " ".join(answer_lines)
        if solution_lines:
            row["解析"] = "\n".join(solution_lines)
        stem = " ".join(stem_lines).strip()
        stem = re.sub(r"^\d+[\.、\)]\s*", "", stem)
        if not stem and not row:
            continue
        row["题干"] = stem
        out.append(row)
    return [(i + 1, r) for i, r in enumerate(out)]


def _join_json_field(value, separator):
    """把 JSON 数组压平成现有 CSV/validate 链路可消费的字符串。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return separator.join("" if item is None else str(item) for item in value)
    if isinstance(value, (dict,)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _flatten_json_row(value):
    if not isinstance(value, dict):
        raise ValueError("JSON 数组里的每一项都必须是对象")
    row = {}
    for key, item in value.items():
        if item is None:
            row[key] = ""
        elif key == "solution":
            row[key] = _join_json_field(item, "\n")
        elif key == "options":
            row[key] = _options_text(item)
        elif key == "images":
            row[key] = _join_json_field(item, "|")
        elif isinstance(item, (list, tuple)):
            row[key] = _join_json_field(item, ";")
        elif isinstance(item, dict):
            row[key] = json.dumps(item, ensure_ascii=False)
        else:
            row[key] = item
    return row


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            payload = json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(
            "JSON 语法错误：第 %d 行第 %d 列，%s" % (e.lineno, e.colno, e.msg)
        ) from e
    except UnicodeDecodeError as e:
        raise ValueError("JSON 文件不是 UTF-8 编码：%s" % e) from e
    except OSError as e:
        raise ValueError("JSON 文件读取失败：%s" % e) from e

    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = next((payload[key] for key in ("questions", "items", "list", "data", "problems")
                      if isinstance(payload.get(key), list)), None)
        if items is None:
            raise ValueError("JSON 顶层对象必须包含 questions / items / list / data / problems 数组")
    else:
        raise ValueError("JSON 顶层必须是数组或包含题目数组的对象")
    return [(index + 1, _flatten_json_row(item))
            for index, item in enumerate(items)]


def read_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line_no, line in enumerate(f, 1):
                text = line.strip()
                if not text or text.startswith("#"):
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError as e:
                    raise ValueError(
                        "JSONL 第 %d 行语法错误：第 %d 列，%s"
                        % (line_no, e.colno, e.msg)
                    ) from e
                rows.append((line_no, _flatten_json_row(item)))
    except UnicodeDecodeError as e:
        raise ValueError("JSONL 文件不是 UTF-8 编码：%s" % e) from e
    except OSError as e:
        raise ValueError("JSONL 文件读取失败：%s" % e) from e
    return rows


def detect_and_read(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".tsv"):
        return read_csv(path)
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(path)
    if ext == ".json":
        return read_json(path)
    if ext in (".jsonl", ".ndjson"):
        return read_jsonl(path)
    if ext in (".txt", ".md"):
        return read_text(path)
    # 猜
    head = open(path, "rb").read(4)
    if head[:2] == b"PK":
        return read_xlsx(path)
    raw = open(path, "rb").read(2048)
    if raw.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"[", b"{"):
        return read_json(path)
    if b"," in raw or b"\t" in raw:
        return read_csv(path)
    return read_text(path)


# ------------------------------------------------------------------ 主流程
def _garbled_stem_reason(stem):
    """Preview-only guard for text layers that produced replacement chars."""
    text = str(stem or "")
    bad = text.count("\ufffd")
    ratio = bad / max(1, len(text))
    if bad >= 3 or ratio > 0.05:
        return "题干含乱码字符（OCR 失败），建议重新识别"
    return ""


def preview_questions(entries, filename):
    """把已校验题目或驳回项整理成统一预览结构，不写题目库。

    entries 是 ``{"line", "question", "reason", "notes", ...}`` 序列：
    - ``question`` 有值时沿用现有 validate 产出的题目对象；
    - ``question`` 为空时表示该行已驳回；
    - 只有题干为空或公式结构/渲染异常才 reject；
    - 缺答案、缺解析、疑似 OCR 拍平、公式未包裹、缺知识点等
      都写入 ``notes``，状态仍为 pass。
    """
    report = {
        # warn 仅为兼容旧前端/历史缓存保留，新预览不会再产生 warn。
        "total": len(entries), "pass": 0, "reject": 0, "warn": 0,
        "pending_tag": 0,
        "items": [], "rejects": [], "file": os.path.basename(filename),
        "_questions": {},
    }
    for entry in entries:
        line_no = entry["line"]
        line_key = line_no if isinstance(line_no, int) else str(line_no)
        q = entry.get("question")
        reason = str(entry.get("reason") or "").strip()
        fields = entry.get("fields") or {}
        stem = str(fields.get("stem") or "")
        answer = str(fields.get("answer") or "")
        solution_raw = str(fields.get("solution") or "")
        kp = str(fields.get("kp_main") or "")
        kp_raw = kp
        kp_invalid = False
        level = fields.get("level", 2)
        type_raw = str(fields.get("type") or "")
        math_report = {}
        original_texts = {}
        notes = []

        def add_note(value):
            for part in re.split(r"[；;]", str(value or "")):
                text = part.strip()
                if text and text not in notes:
                    notes.append(text)

        formula_unwrapped = any(
            has_unwrapped_math(value) for value in (stem, answer, solution_raw)
        )

        if q is None:
            report["reject"] += 1
            reason = reason or "题干为空"
            report["rejects"].append({"line": line_no, "reason": reason})
            status = "reject"
            add_note(reason)
        else:
            stem = str(q.get("stem") or "")
            answer = str(q.get("answer") or "")
            solution_raw = q.get("solution") or ""
            if isinstance(solution_raw, (list, tuple)):
                solution_raw = "\n".join(str(item or "") for item in solution_raw)
            kp = q.get("kp_main") or ""
            kp_raw = str(q.get("_kp_raw") or kp_raw)
            kp_invalid = bool(q.get("_kp_invalid")) or bool(kp_raw and not kp)
            level = None if q.get("_level_was_missing") else q.get("level", level)
            type_raw = q.get("type") or type_raw
            math_report = q.pop("_math_normalization", None) or {}
            original_texts = math_report.get("original") or {
                "stem": stem,
                "answer": answer,
                "solution": solution_raw,
            }
            for note in (
                entry.get("notes")
                if isinstance(entry.get("notes"), (list, tuple))
                else [entry.get("notes")]
            ):
                add_note(note)
            add_note(reason)

            math_warnings = math_validation_warnings(math_report)
            original_stem = original_texts.get("stem") or stem
            original_answer = original_texts.get("answer") or answer
            original_solution = original_texts.get("solution")
            if isinstance(original_solution, (list, tuple)):
                original_solution = "\n".join(
                    str(item or "") for item in original_solution
                )
            stem_formula_reason = ""
            for check_stem in (original_stem, stem):
                if str(check_stem or "").strip():
                    stem_formula_reason = stem_formula_blocking_reason(check_stem)
                    if stem_formula_reason:
                        break
            stem_math_reason = math_validation_reason(
                math_report,
                only_fields=("stem",),
            )
            answer_formula_reason = formula_warning(answer=original_answer)
            answer_math_reason = math_validation_reason(
                math_report,
                only_fields=("answer",),
            )
            solution_formula_reason = solution_formula_pending_note(
                (
                    original_solution
                    if original_solution is not None
                    else solution_raw
                ),
                math_report,
            )
            suspicious_reason = ""
            for check_text in (
                original_texts.get("stem"),
                original_texts.get("answer"),
                original_solution,
                stem,
                answer,
                solution_raw,
            ):
                suspicious_reason = mathnorm.suspicious_math_reason(
                    str(check_text or "")
                )
                if suspicious_reason:
                    break
            for extra_reason in (
                stem_formula_reason,
                stem_math_reason,
                answer_formula_reason,
                answer_math_reason,
                solution_formula_reason,
                suspicious_reason,
            ):
                add_note(extra_reason)
            for math_warning in math_warnings:
                add_note(math_warning)

            formula_unwrapped = any(
                has_unwrapped_math(value)
                for value in (
                    original_texts.get("stem"),
                    original_texts.get("answer"),
                    original_solution,
                    stem,
                    answer,
                    solution_raw,
                )
            )
            if formula_unwrapped:
                add_note("公式未用 $ 包裹（可用 AI 修公式）")

            if not answer.strip():
                add_note("缺答案，可用 AI 补")
            if not solution_raw.strip():
                add_note("缺解析，可用 AI 补")

            garbled_stem_reason = ""
            for check_stem in (original_texts.get("stem"), stem):
                garbled_stem_reason = _garbled_stem_reason(check_stem)
                if garbled_stem_reason:
                    break
            add_note(garbled_stem_reason)

            blocking_formula_reason = stem_formula_reason or stem_math_reason
            if (
                not stem.strip()
                or blocking_formula_reason
                or garbled_stem_reason
            ):
                status = "reject"
                if not stem.strip():
                    add_note("题干为空")
                report["reject"] += 1
                report["rejects"].append({
                    "line": line_no,
                    "reason": "；".join(notes) or reason or "题干为空",
                })
                q = None
            else:
                status = "pass"
                report["pass"] += 1
                if not kp:
                    report["pending_tag"] += 1
                report["_questions"][line_key] = q

        reason = "；".join(notes) if notes else reason

        report["items"].append({
            "line": line_no,
            "status": status,
            "qid": (q or {}).get("id") or "",
            "stem": stem,
            "answer": answer,
            "kp_main": kp,
            "kp_raw": kp_raw,
            "kp_invalid": kp_invalid,
            "level": level,
            "type": type_raw,
            "reason": reason,
            "notes": list(notes),
            "warnings": [
                part.strip()
                for part in reason.split("；")
                if part.strip()
            ],
            "formula_unwrapped": formula_unwrapped,
            "options": list((q or {}).get("options") or []),
            "solution": list((q or {}).get("solution") or []),
            "images": list((q or {}).get("images") or []),
            "images_count": len((q or {}).get("images") or []),
            "answer_source": (q or {}).get("answer_source") or "",
            "solution_source": (q or {}).get("solution_source") or "",
            "needs_review": bool((q or {}).get("needs_review")),
            # 规范化后的正文放在 stem/answer/solution；这里保留原文供对照。
            "check_texts": original_texts,
            "math_normalized": bool(math_report.get("changed")),
            "math_normalization_ok": math_report.get("ok", True),
            "math_normalization_error": next(
                (
                    str(result.get("error") or "")
                    for result in (math_report.get("fields") or {}).values()
                    if not result.get("ok", True)
                ),
                "",
            ),
        })
    return report


NOT_QUESTION_HINT = (
    "这份表里没有找到题干列。导入题目需要包含「题干」，通常还要「答案」「解析」「知识点」「难度」「题型」。"
    "表头可以叫：题干/题目/问题、答案、解析/解答/过程、知识点、难度、题型、出处、选项。"
)


def check_question_table(path):
    """看一眼表头像不像题目表；不像就当场说清楚，而不是逐行驳回几百条。"""
    try:
        rows = detect_and_read(path)
    except ValueError:
        raise
    if not rows:
        raise ValueError("这个文件里没读到任何数据行，请确认不是空表或只有表头。")
    first_line, first_row = rows[0]
    keys = {str(key).strip() for key in (first_row or {}).keys()}
    if any(alias in keys for alias in STEM_KEYS):
        return rows
    if getattr(rows, "sheet_selection_fallback", False):
        return rows
    sample = "、".join(list(keys)[:8]) or "（无法识别表头）"
    raise ValueError(
        NOT_QUESTION_HINT + "当前这份表读到的列是：%s。" % sample
    )


def preview_file(path):
    """解析并逐行校验，不写题目库；供预览接口复用现有 validate 链路。"""
    rows = check_question_table(path)
    return preview_rows(rows, path)


def preview_rows(rows, filename):
    """Validate already-read rows so zip imports can reuse the normal parser."""
    entries = []
    for line_no, row in rows:
        if None in row:
            reason = ("这一行逗号比表头多：含逗号或引号的字段要用英文双引号包起来"
                      "（LaTeX 里的 \\, 也算逗号）")
            entries.append({
                "line": line_no,
                "question": None,
                "reason": reason,
                "fields": {
                    "stem": _pick(row, STEM_KEYS),
                    "answer": _pick(row, ANSWER_KEYS),
                    "solution": _pick(row, SOLUTION_KEYS),
                    "kp_main": _pick_kp(row),
                    "type": _pick(row, TYPE_KEYS),
                },
            })
            continue

        q, reason, warning = validate(row, line_no, math_validate="fast")
        level_raw = str(_pick(row, LEVEL_KEYS) or "")
        try:
            level = int(float(re.sub(r"[^\d.\-]", "", level_raw))) if level_raw else 2
        except (TypeError, ValueError):
            level = level_raw
        entries.append({
            "line": line_no,
            "question": q,
            "reason": warning or reason,
            "status": "reject" if q is None else "pass",
            "fields": {
                "stem": _pick(row, STEM_KEYS),
                "answer": _pick(row, ANSWER_KEYS),
                "solution": _pick(row, SOLUTION_KEYS),
                "kp_main": _pick_kp(row),
                "level": level,
                "type": _pick(row, TYPE_KEYS),
            },
        })
    report = preview_questions(entries, filename)
    report["sheets_read"] = list(getattr(rows, "sheets_read", []) or [])
    report["sheets_skipped"] = list(getattr(rows, "sheets_skipped", []) or [])
    return report


def import_file(path, progress_cb=None):
    db.init_db()
    rows = detect_and_read(path)
    return import_rows(rows, progress_cb=progress_cb, filename=path)


def import_rows(rows, progress_cb=None, filename=""):
    """Import already-read rows through the normal validation/write pipeline."""
    db.init_db()
    report = {"total": len(rows), "ok": 0, "rejected": 0, "skipped": 0,
              "pending": 0, "pending_tag": 0, "pending_solution": 0,
              "rows": len(rows), "rejects": [], "warnings": [],
              "images_imported": 0,
              "skipped_reasons": {},
              "sheets_read": list(getattr(rows, "sheets_read", []) or []),
              "sheets_skipped": list(getattr(rows, "sheets_skipped", []) or []),
              "file": os.path.basename(filename or "")}
    from app.recommend import predict_p  # noqa: F401  (确保包可加载)
    total = len(rows)

    def notify(done):
        if progress_cb is None:
            return
        try:
            progress_cb(done, total)
        except Exception:
            # 进度回调不能反过来打断真实导入。
            pass

    notify(0)
    candidates = []
    for processed, (line_no, row) in enumerate(rows, 1):
        if None in row:
            report["rejected"] += 1
            if len(report["rejects"]) < 50:
                report["rejects"].append({"line": line_no,
                    "reason": "这一行逗号比表头多：含逗号或引号的字段要用英文双引号包起来（LaTeX 里的 \\, 也算逗号）"})
        else:
            q, err, _warning = validate(row, line_no, math_validate="fast")
            if err:
                report["rejected"] += 1
                if len(report["rejects"]) < 50:
                    report["rejects"].append({"line": line_no, "reason": err})
            else:
                candidates.append((processed, line_no, q))

    imported_images = {
        str(name)
        for _processed, _line_no, question in candidates
        for name in (question.get("images") or [])
        if str(name or "").strip()
    }
    report["images_imported"] = len(imported_images)

    # Deep KaTeX checks happen once for the whole file, immediately before
    # database writes. Preview parsing stays on the pure-Python fast path.
    normalized = mathnorm.normalize_questions_bulk(
        (question for _processed, _line_no, question in candidates),
        validate=True,
    )

    with db.conn() as c:
        for (processed, line_no, _original), (q, math_report) in zip(
            candidates,
            normalized,
        ):
            if not math_report.get("ok", True):
                reason = "第 %s 行：%s" % (
                    line_no,
                    math_validation_reason(math_report),
                )
                report["rejected"] += 1
                report["rejects"].append({"line": line_no, "reason": reason})
                continue
            for warning in math_validation_warnings(math_report):
                report["warnings"].append({
                    "line": line_no,
                    "reason": "第 %s 行：%s" % (line_no, warning),
                })
            q["_math_normalization"] = math_report
            q.setdefault("_import_original", math_report["original"])
            try:
                q = prepare_for_db(q)
                created, hit_id = db.upsert_question(
                    q,
                    connection=c,
                    with_hit=True,
                )
            except db.DatabaseBusyError:
                raise
            except Exception as e:
                report["rejected"] += 1
                report["rejects"].append({"line": line_no, "reason": "写库失败：%s" % e})
            else:
                if created:
                    report["ok"] += 1
                    report["pending"] += 1
                    if not q["kp_main"]:
                        report["pending_tag"] += 1
                    if not q.get("solution"):
                        report["pending_solution"] += 1
                else:
                    report["skipped"] += 1
                    reason = "题干与知识点已存在"
                    report["skipped_reasons"][reason] = (
                        report["skipped_reasons"].get(reason, 0) + 1
                    )
                    report["rejected"] += 1
                    if len(report["rejects"]) < 50:
                        report["rejects"].append({
                            "line": line_no,
                            "reason": "%s（与 %s 重复）" % (
                                reason,
                                hit_id or "未知题号",
                            ),
                        })

            if processed % 200 == 0:
                c.commit()
            if processed % 100 == 0:
                notify(processed)
        c.commit()
    if total % 100:
        notify(total)
    return report


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if not argv:
        print("用法：python -m app.import_csv <文件路径>")
        return 2
    path = argv[0]
    if not os.path.exists(path):
        print(json.dumps({"total": 0, "ok": 0, "rejected": 0, "skipped": 0, "pending_tag": 0,
                          "rejects": [{"line": 0, "reason": "文件不存在：%s" % path}]},
                         ensure_ascii=False))
        return 1
    rep = import_file(path)
    print("导入完成：成功 %d，驳回 %d，跳过（已存在）%d，待审核 %d，待打标 %d，缺解析 %d"
          % (rep["ok"], rep["rejected"], rep["skipped"], rep["pending"],
             rep["pending_tag"], rep["pending_solution"]))
    for r in rep["rejects"][:10]:
        print("  第 %s 行：%s" % (r["line"], r["reason"]))
    print(json.dumps(rep, ensure_ascii=False))
    return 0 if rep["rejected"] == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
