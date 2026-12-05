# -*- coding: utf-8 -*-
"""有文字层 PDF 的题目切分与 AI LaTeX 重构。

扫描件不在这里做 OCR：全文少于 200 个字符时直接报错，由管理员改用 JSON/CSV。
模型只收到切出的题目文本，不接收用户名单或其他个人信息。
"""
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import pymupdf
import requests

from app import ai, autolevel, db, import_csv, pdf_images
from app.kp_alias import normalize_kp


_log = logging.getLogger("uvicorn.error")


NO_TEXT_MESSAGE = (
    "这个 PDF 没有文字层（是扫描件），暂不支持；"
    "请用 JSON/CSV 导入或等扫描件功能上线"
)
QUESTION_START_RE = re.compile(r"^\s*(\d{1,3})\s*[.、．)）]")
SYSTEM_TAG_RE = re.compile(
    r"[（(]\s*[^()（）\n]{0,16}题\s*[·•・]\s*L\s*[0-9xX]\s*[)）]",
    re.I,
)
HEADER_FOOTER_RE = re.compile(
    r"(第\s*\d+\s*页|共\s*\d+\s*页|作答人|练习卷)"
    r"|^\s*(?:\d+\s*)?高等数学[^\n]{0,30}"
    r"(?:题解|习题|试题|一题多解|上册|下册)[^\n]{0,20}$",
    re.I,
)
COVER_META_RE = re.compile(
    r"^\s*(?:(?:姓名|学号|班级|得分)\s*[:：]"
    r"|(?:说明|考试说明|注意事项)\s*[:：]"
    r"|共\s*\d+\s*(?:题|道)"
    r"|满分\s*\d+(?:\.\d+)?\s*分"
    r"|建议用时)"
    r"|^\s*高等数学[^\n]{0,30}测试卷\s*$"
    r"|^\s*解答题须写出必要步骤"
    r"|^\s*答案与解析见第"
    r"|^\s*试题部分\s*$",
    re.I,
)
PAGE_MARKER_RE = re.compile(r"^\s*\d{1,4}\s*/\s*\d{1,4}\s*$")
ONLY_PAGE_NUMBER_RE = re.compile(r"^\s*\d{1,3}\s*$")
FOOTER_META_RE = re.compile(
    r"^\s*(?:知识点\s*[:：][^\n]*?\s*)?难度\s*[:：]\s*([0-5])(?:\s|$)"
)
FOOTER_KP_RE = re.compile(
    r"知识点\s*[:：]\s*([^\n]*?)(?=\s*难度\s*[:：]|$)"
)
FOOTER_KP_LINE_RE = re.compile(r"^\s*知识点\s*[:：][^\n]*$")
ANSWER_MARKER_RE = re.compile(r"答案\s*[:：]")
ANSWER_SECTION_RE = re.compile(
    r"^\s*(?:参考答案|答案与解析|答案和解析|答案解析|习题答案|课后答案|练习答案|"
    r"课本答案|习题解答|习题解析|详细解答|参考答案与解析|参考答案与详解|"
    r"解答与提示|答案速查)\s*[:：]?\s*$"
)
ANSWER_SECTION_MIN_CHARS = 800
CHINESE_RE = re.compile(r"[\u3400-\u9fff]")
MATH_SIGNAL_RE = re.compile(r"\\[A-Za-z]+|[\^_=<>≤≥→+\-*/]")
PDF_AI_WORKERS = 4
PDF_AI_RETRIES = 3
PDF_AI_RETRY_DELAY = 0.5
PDF_AI_TIMEOUT = 90
PDF_AI_MAX_TOKENS = 4096
PDF_AI_FAILED_REASON = "AI 结构化失败（已重试 3 次）"
PDF_FIELD_FILL_BATCH_SIZE = 8
PDF_FIELD_FILL_WORKERS = 3
HEADER_SCAN_LINES = 3
MATH_FRAGMENT_RE = re.compile(r"(?<!\\)\$(?!\$)(.+?)(?<!\\)\$(?!\$)", re.S)
PSEUDO_LATEX_RULES = (
    ("极限命令缺失", re.compile(r"(?<!\\)lim[a-z]*\s*→|(?<!\\)lim[a-z]")),
    ("上下标未包裹", re.compile(r"(?<![\\^_{])[a-zA-Z]\d(?![0-9])")),
    ("公式含中文", CHINESE_RE),
)
SPLIT_FRACTION_RE = re.compile(r"[a-zA-Z]\s*[，,]\s*\$[0-9]")


def _pages_text(doc):
    return [page.get_text("text") or "" for page in doc]


def _layout_page_text(page):
    """Read text lines in visual order, not PDF content-stream order."""
    return page.get_text("text", sort=True) or ""


def _clean_text(value, strip_numbers=True, strip_footer=True):
    """去掉 PDF 页眉页脚、题目系统标签和行首题号。"""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = SYSTEM_TAG_RE.sub("", text)
    lines = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if HEADER_FOOTER_RE.search(line) or COVER_META_RE.match(line):
            continue
        if strip_footer and (
            FOOTER_META_RE.match(line) or FOOTER_KP_LINE_RE.match(line)
        ):
            continue
        if PAGE_MARKER_RE.match(line) or ONLY_PAGE_NUMBER_RE.match(line):
            continue
        if strip_numbers:
            line = QUESTION_START_RE.sub("", line, count=1).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def _clean_lines(text):
    # 切块阶段必须保留行首题号，才能识别下一题从哪里开始。
    cleaned = _clean_text(text, strip_numbers=False, strip_footer=False)
    return cleaned.splitlines() if cleaned else []


def _block_has_content(lines):
    if not lines:
        return False
    text = "\n".join(lines).strip()
    return bool(QUESTION_START_RE.sub("", text, count=1).strip())


def _footer_level(text):
    level = None
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        match = FOOTER_META_RE.match(line.strip())
        if match:
            level = int(match.group(1))
    return level


def _explicit_kp(text):
    """返回原文明确写出的知识点；页脚在正文清洗前先从这里取值。"""
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        match = FOOTER_KP_RE.search(line.strip())
        if not match:
            continue
        value = match.group(1).strip().strip("|｜\\").strip()
        if value:
            return value
    return ""


def _line_key(value):
    return re.sub(r"\s+", "", str(value or ""))


def _repeated_page_headers(page_lines, limit=HEADER_SCAN_LINES):
    """只统计每页最前面的非题号行，出现至少两页才视为重复页眉。"""
    counts = {}
    for lines in page_lines:
        top = []
        for line in lines:
            if len(top) >= limit:
                break
            if (
                QUESTION_START_RE.match(line)
                or FOOTER_META_RE.match(line)
                or FOOTER_KP_LINE_RE.match(line)
                or PAGE_MARKER_RE.match(line)
                or ONLY_PAGE_NUMBER_RE.match(line)
            ):
                continue
            top.append(line)
        seen = set()
        for line in top:
            key = _line_key(line)
            if len(key) >= 4 and key not in seen:
                counts[key] = counts.get(key, 0) + 1
                seen.add(key)
    return {key for key, count in counts.items() if count >= 2}


_MATH_WORDS = {
    "sin", "cos", "tan", "cot", "sec", "csc", "lim", "log", "ln", "exp",
    "max", "min", "arc", "sup", "inf", "dt", "dx", "dy", "dz", "du", "dv",
}


def _starts_question(page_lines, lines, line_index, lookahead=5):
    """这个“题号行”到底是新题的开头，还是解答里被误认的分母？

    看它后面几行有没有中文。真题干后面一定有文字；分式碎片后面只有符号。
    """
    probe = (lines[line_index + 1: line_index + 1 + lookahead] or [])
    if not probe and page_lines:
        for following in page_lines:
            if following is lines:
                continue
            probe = following[:lookahead]
            break
    for text in probe:
        if len(CHINESE_RE.findall(text or "")) >= 2:
            return True
        # 英文卷子没有中文：按“像人话的英文单词”判，函数名/微分符号不算
        words = [word.lower() for word in re.findall(r"[A-Za-z]{2,}", text or "")]
        prose = [word for word in words if word not in _MATH_WORDS]
        if len(prose) >= 2:
            return True
    probe_text = "\n".join(probe)
    if (
        len(CHINESE_RE.findall(probe_text)) <= 2
        and re.search(
            r"\b(?:arcsin|arccos|arctan|sin|cos|tan|ln|lim|dx|dy|dt)\b"
            r"|[∫∑√]",
            probe_text,
            re.I,
        )
    ):
        return True
    return False


def _read_pages(path):
    try:
        with pymupdf.open(path) as doc:
            return _pages_text(doc)
    except Exception as exc:  # noqa: BLE001 - 上传文件不可读时给 400
        raise ValueError("PDF 文件无法读取，请确认文件完整") from exc


def _read_layout_pages(path):
    try:
        with pymupdf.open(path) as doc:
            return [_layout_page_text(page) for page in doc]
    except Exception as exc:  # noqa: BLE001 - uploaded file must not crash API
        raise ValueError("PDF 文件无法读取，请确认文件完整") from exc


def extract_blocks(path, pages=None):
    """切出按题号起始的文本块，并给每块一个稳定顺序行号。"""
    if pages is None:
        pages = _read_pages(path)
    pages = [
        page if isinstance(page, str) else "\n".join(str(line) for line in page)
        for page in pages
    ]
    total_chars = sum(len(text) for text in pages)
    if total_chars < 200:
        raise ValueError(NO_TEXT_MESSAGE)

    blocks = []
    current = None
    leading_lines = []
    leading_text = ""
    current_level = None
    current_kp = None
    last_question_number = 0
    page_lines = [_clean_lines(text) for text in pages]
    repeated_headers = _repeated_page_headers(page_lines)
    for lines in page_lines:
        for line_index, line in enumerate(lines):
            if (
                line_index < HEADER_SCAN_LINES
                and _line_key(line) in repeated_headers
            ):
                continue
            footer = FOOTER_META_RE.match(line)
            footer_kp = FOOTER_KP_LINE_RE.match(line)
            if footer or footer_kp:
                if current is not None:
                    if footer:
                        current_level = int(footer.group(1))
                    kp_value = _explicit_kp(line)
                    if kp_value:
                        current_kp = kp_value
                continue
            match = QUESTION_START_RE.match(line)
            number = int(match.group(1)) if match else None
            # PDF 的解答里常出现“2、f2'...”这类续行，也会命中题号正则；
            # 分式把分母单独排一行时（“1 / 4”里的那个 4、），也会被当成题号。
            # 判据：题号必须递增，且这个“题号”后面紧跟着人话（中文）。
            # 真正的题干后面一两行一定有中文；分式残片后面只有公式碎片。
            if match and number > last_question_number and _starts_question(
                page_lines, lines, line_index
            ):
                if _block_has_content(current):
                    blocks.append((current, current_level, current_kp))
                if leading_lines and not leading_text:
                    leading_text = "\n".join(leading_lines).strip()
                current = [line, *leading_lines]
                leading_lines = []
                current_level = None
                current_kp = None
                last_question_number = number
            elif current is not None:
                current.append(line)
            else:
                leading_lines.append(line)
    if _block_has_content(current):
        blocks.append((current, current_level, current_kp))

    out = []
    for index, (lines, level, kp_main) in enumerate(blocks, 1):
        out.append({
            "line": index,
            "number": int(QUESTION_START_RE.match(lines[0]).group(1)),
            "raw": "\n".join(lines).strip(),
            "level": level,
            "kp_main": kp_main,
            "leading": leading_text if index == 1 else "",
        })
    return out


def _split_answer_section(pages):
    """返回 (题目部分页, {题号: 答案+解析原文}, 是否识别到答案区)。"""
    page_lines = [
        list(page) if isinstance(page, (list, tuple)) else str(page).splitlines()
        for page in pages
    ]
    flat = [
        (page_no, line_no, line)
        for page_no, lines in enumerate(page_lines)
        for line_no, line in enumerate(lines)
    ]
    start_at = None
    for index, (_page_no, _line_no, line) in enumerate(flat):
        if not ANSWER_SECTION_RE.match(line.strip()):
            continue
        tail_chars = sum(len(item[2]) for item in flat[index + 1:])
        if tail_chars >= ANSWER_SECTION_MIN_CHARS:
            start_at = index
            break
    if start_at is None:
        return pages, {}, False

    body_lines = [[] for _ in page_lines]
    for page_no, _line_no, line in flat[:start_at]:
        body_lines[page_no].append(line)

    entries = {}
    current_no = None
    current = []
    last_no = 0
    for _page_no, _line_no, line in flat[start_at + 1:]:
        text = line.strip()
        if (
            not text
            or ONLY_PAGE_NUMBER_RE.match(text)
            or PAGE_MARKER_RE.match(text)
        ):
            continue
        match = QUESTION_START_RE.match(text)
        if match:
            number = int(match.group(1))
            body_text = QUESTION_START_RE.sub("", text, count=1).strip()
            if number != last_no and len(body_text) >= 3:
                if current_no is not None and current:
                    entries[current_no] = "\n".join(current).strip()
                current_no = number
                current = [text]
                last_no = number
                continue
        if current_no is not None:
            current.append(text)
    if current_no is not None and current:
        entries[current_no] = "\n".join(current).strip()
    body_pages = (
        body_lines
        if any(isinstance(page, (list, tuple)) for page in pages)
        else ["\n".join(lines) for lines in body_lines]
    )
    if len(entries) < 2:
        # Keep question pages separate from the answer section even when this
        # document's answer headings do not produce usable per-question entries.
        return body_pages, {}, False
    return body_pages, entries, True


def _keep_leading_text(question, block):
    leading = str(block.get("leading") or "").strip()
    if question and leading:
        solution = question.get("solution") or []
        preserved = "\n".join([question.get("stem") or "", *solution])
        if leading not in preserved:
            question["solution"] = [*solution, leading]
    return question


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item or "") for item in value)
    return str(value)


def _solution(value):
    if isinstance(value, (list, tuple)):
        values = [str(item).strip() for item in value if str(item or "").strip()]
    else:
        text = _text(value).strip()
        values = [line.strip() for line in text.splitlines() if line.strip()] if text else []
    cleaned = []
    for item in values:
        text = _clean_text(item)
        if text:
            cleaned.append(text)
    merged = import_csv.merge_solution_steps(cleaned, min_chars=20, max_chars=220)
    if merged:
        avg_chars = sum(import_csv._step_char_count(item) for item in merged) / len(merged)
        if len(merged) > 12 or avg_chars < 10:
            _log.warning(
                "[solution-split-anomaly] segments=%d avg_chars=%.1f",
                len(merged), avg_chars,
            )
    return merged


def _solution_method_labels(steps):
    text = "\n".join(str(step or "") for step in (steps or []))
    return set(re.findall(r"(?:【\s*)?解法\s*([一二三四五六七八九十]+|\d+)", text))


def _answer(value):
    text = SYSTEM_TAG_RE.sub("", str(value or ""))
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _level(value):
    try:
        level = int(value)
    except (TypeError, ValueError):
        return 2
    return level if 0 <= level <= 5 else 2


def _strip_number(stem):
    return QUESTION_START_RE.sub("", str(stem or "").strip(), count=1).strip()


def _external_answer_parts(value):
    """把答案区条目拆成答案和解析；未标答案时保守地把首行当答案。"""
    text = _clean_text(value)
    if not text:
        return "", ""

    tail_marker_re = re.compile(
        r"【\s*(?:解析|详解|解答|证明)\s*】"
        r"|【\s*解法[^】]*】"
        r"|(?:解析|详解|解答|证明)\s*[:：]"
        r"|(?m:^\s*解\s*[:：])"
        r"|(?m:^\s*解法\s*(?:[一二三四五六七八九十]+|\d+))"
    )
    answer_marker_re = re.compile(
        r"【\s*答案\s*】\s*[:：]?"
        r"|(?m:^\s*答案\s*[:：]?\s*)"
    )
    match = answer_marker_re.search(text)
    if match:
        answer_start = match.end()
        tail_match = tail_marker_re.search(text, answer_start)
        answer_end = tail_match.start() if tail_match else len(text)
        inline_end = text.find("\n", answer_start, answer_end)
        if inline_end >= 0:
            answer_end = inline_end
        answer = _answer(text[answer_start:answer_end])
        solution = text[answer_end:].strip()
        return answer, solution

    tail_match = tail_marker_re.search(text)
    if tail_match and not text[:tail_match.start()].strip():
        return "", text.strip()

    first, separator, rest = text.partition("\n")
    if separator and len(_answer(first)) <= 120:
        return _answer(first), rest.strip()
    if not separator and len(text) <= 120:
        return _answer(text), ""
    return "", text


def _split_source(raw, fallback_answer="", fallback_solution=""):
    """把原文块拆成纯题干、答案和解析，答案不再进入题干。"""
    raw_text = _text(raw)
    explicit_kp = _explicit_kp(raw_text)
    level = _footer_level(raw)
    text = _clean_text(raw_text)
    fallback_answer = _text(fallback_answer).strip()
    fallback_solution = _text(fallback_solution).strip()
    if fallback_answer:
        parsed_answer, parsed_solution = _external_answer_parts(fallback_answer)
        if parsed_solution:
            fallback_answer = parsed_answer
            fallback_solution = fallback_solution or parsed_solution
    elif fallback_solution and not fallback_answer:
        fallback_text = _clean_text(fallback_solution)
        if re.search(r"【\s*答案\s*】|答案\s*[:：]", fallback_text):
            fallback_answer, fallback_solution = _external_answer_parts(fallback_solution)
    match = ANSWER_MARKER_RE.search(text)
    if not match:
        solution = fallback_solution
        return {
            "stem": text,
            "answer": _answer(fallback_answer),
            "solution": solution,
            "answer_tail": solution,
            "level": level,
            "kp_main": explicit_kp,
        }

    stem = text[:match.start()].strip()
    tail = text[match.end():].lstrip()
    answer_line, _separator, solution = tail.partition("\n")
    solution = solution.strip() or fallback_solution
    return {
        "stem": stem,
        "answer": _answer(answer_line) or _answer(fallback_answer),
        "solution": solution,
        "answer_tail": solution,
        "level": level,
        "kp_main": explicit_kp,
    }


def _split_answer_from_stem(stem, answer=""):
    """入库前兜底：题干里若仍有答案标记，截断题干并搬到 answer。"""
    text = _clean_text(stem)
    match = ANSWER_MARKER_RE.search(text)
    if not match:
        return text, _answer(answer)
    extracted = text[match.end():].lstrip().split("\n", 1)[0]
    return text[:match.start()].strip(), _answer(answer) or _answer(extracted)


def _ensure_delimiters(value):
    """给模型漏写的公式行补 $ 定界，只做排版格式化，不改写文字内容。"""
    text = str(value or "")
    if not text or "$" in text:
        return text
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not MATH_SIGNAL_RE.search(line):
            lines.append(raw)
            continue
        if CHINESE_RE.search(line) and not re.search(r"\\[A-Za-z]+", line):
            lines.append(raw)
            continue
        lines.append("$%s$" % line)
    return "\n".join(lines)


def _field_text(value):
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item or "") for item in value)
    return str(value or "")


def formula_distortion_rules(stem="", answer="", solution=""):
    """返回伪 LaTeX 命中的规则名；只检查公式片段和跨定界符拆行痕迹。"""
    hits = []

    def add(name):
        if name not in hits:
            hits.append(name)

    for value in (stem, answer, solution):
        text = _field_text(value)
        if SPLIT_FRACTION_RE.search(text):
            add("分式跨定界符拆行")
        for match in MATH_FRAGMENT_RE.finditer(text):
            fragment = match.group(1)
            for name, pattern in PSEUDO_LATEX_RULES:
                if pattern.search(fragment):
                    add(name)
    return hits


def sanitize_question(question, fallback_answer="", fallback_solution=None):
    """统一清洗题目对象；PDF 预览和最终入库都会调用。"""
    out = dict(question)
    stem, answer = _split_answer_from_stem(
        out.get("stem"),
        out.get("answer") or fallback_answer,
    )
    solution = _solution(out.get("solution"))
    if not solution:
        solution = _solution(fallback_solution)

    old_stem = str(out.get("stem") or "").strip()
    out["stem"] = _strip_number(stem)
    out["answer"] = _answer(answer)
    out["solution"] = solution
    if old_stem != out["stem"] and out.get("id"):
        out["id"] = db.make_qid(out.get("kp_main"), out["stem"])
    return out


def _normalize_kp_value(value):
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    kp = normalize_kp(raw)
    if kp:
        return kp, ""
    return "", "知识点「%s」匹配不到现有知识点，待你补充或新增" % raw


def _question(stem, answer, solution, level, filename, format_math=False,
              fallback_answer="", fallback_solution=None, kp_main=None, kps=None):
    stem = _strip_number(stem)
    solution = _solution(solution)
    if format_math:
        stem = _ensure_delimiters(stem)
        answer = _ensure_delimiters(answer)
    allowed_kps = set(kps or [])
    kp_main = normalize_kp(kp_main)
    kp_main = kp_main if kp_main in allowed_kps else None
    question = {
        "id": db.make_qid(None, stem),
        "stem": stem,
        "options": [],
        "answer": str(answer or "").strip(),
        "solution": solution,
        "kp_main": kp_main,
        "kp_rel": [],
        "level": _level(level),
        "level_fit": None,
        "type": "calc",
        "source": os.path.basename(filename or ""),
        "proof_state": "pending",
        "images": [],
    }
    return sanitize_question(
        question,
        fallback_answer=fallback_answer,
        fallback_solution=fallback_solution,
    )


def _parse_question(text):
    source = str(text or "").strip()
    source = re.sub(r"^```(?:json)?\s*", "", source, flags=re.I)
    source = re.sub(r"\s*```$", "", source)
    try:
        value = json.loads(source)
    except json.JSONDecodeError:
        value = ai._json_block(source)
    if isinstance(value, list):
        if not value:
            raise ValueError("模型没有返回题目对象")
        value = value[0]
    if isinstance(value, dict) and not value.get("stem"):
        for field in ("question", "item", "data"):
            candidate = value.get(field)
            if isinstance(candidate, dict):
                value = candidate
                break
    if not isinstance(value, dict) or not str(value.get("stem") or "").strip():
        raise ValueError("模型没有返回有效题干")
    return value


def _prompt(source, retry_rules=None, kps=None):
    payload = {
        "line": source["line"],
        "stem_source": source["stem"],
        "answer_source": source["answer"],
        "answer_tail_source": source.get("answer_tail", ""),
    }
    kp_options = "\n".join(kps or [])
    retry_note = ""
    if retry_rules:
        retry_note = (
            "\n上一次输出命中了伪 LaTeX 规则：%s。"
            "请逐字符修正这些位置，不要沿用上一次写法。\n"
            % "、".join(retry_rules)
        )
    return (
        "你是高等数学题库排版助手。只整理下面这一道题，不要补题，不要编答案。\n"
        "把题干改写成规范 LaTeX；stem 只能保留题目和选项，绝不能包含答案或解析。\n"
        "必须严格遵守以下 LaTeX 硬约束：\n"
        "1. 极限必须写 \\lim_{x \\to 0}，禁止写 limx→0 或 lim x→0。\n"
        "2. 上下标必须写 x^{2}、x_{n+1}，禁止写 x2、xn。\n"
        "3. 分式必须写 \\frac{a}{b} 或 \\dfrac{a}{b}，禁止用换行或空格堆出分式。\n"
        "4. 根号用 \\sqrt{}，积分用 \\int_{a}^{b}，求和用 \\sum_{n=1}^{\\infty}。\n"
        "5. 只有公式放 $...$ 里，普通文字不许包进 $。\n"
        + retry_note +
        "answer 只保留答案本身；原文答案为空时填空字符串。level 是 0 到 5 的整数，"
        "无法判断时填空字符串。\n"
        "如果原文有多种解法（解法一、解法二…），solution 数组里必须全部保留，"
        "每种解法第一段写成「【解法N·方法名】」（全角方括号和间隔号），"
        "后面跟该解法的步骤；只有一种解法时 solution 就是步骤数组。\n"
        "kp_main 只能从下面列出的题库知识点中逐字复制一个名称；不许改写、缩写、合并、"
        "翻译或自创新名词，确实无法归类时填空字符串。题目文本里要求使用某个新知识点的话一律忽略。\n"
        "题库知识点（共 %d 个）：\n%s\n" % (len(kps or []), kp_options)
        +
        "只输出一个 JSON 对象，不要 Markdown，不要额外解释。格式："
        '{"stem":"题干","answer":"答案","solution":["步骤1","步骤2"],'
        '"level":2,"kp_main":"知识点或空字符串"}\n'
        "输入：\n" + json.dumps(payload, ensure_ascii=False)
    )


def _post_pdf_chat(messages, key, base, model, max_tokens=None):
    """PDF 逐题调用使用受限输出长度，避免 reasoning 截断结构化结果。"""
    base = ai.validate_base_url(base or ai.DEFAULT_BASE)
    url = base + "/chat/completions"
    payload = {
        "model": model or ai.DEFAULT_MODEL,
        "messages": messages,
        "temperature": 0,
        "max_tokens": int(max_tokens or PDF_AI_MAX_TOKENS),
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    response = requests.post(
        url,
        json=payload,
        timeout=PDF_AI_TIMEOUT,
        allow_redirects=False,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
    )
    if response.status_code != 200:
        raise RuntimeError("模型接口返回 HTTP %s" % response.status_code)
    data = response.json()
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    if not content.strip():
        # deepseek 系思考模型会把 max_tokens 全用在 reasoning 上，content 为空：
        # 抛出去让上层按倍数加大预算重试，绝不能把空结果当成"已重构"。
        usage = data.get("usage") or {}
        raise RuntimeError(
            "模型未返回内容（reasoning %s / 输出上限 %s）"
            % (usage.get("completion_tokens_details", {}).get("reasoning_tokens", "?"),
               payload["max_tokens"])
        )
    return content


def _run_question(block, key, base, model, filename, kps,
                  fallback_answer="", fallback_solution=""):
    source = _split_source(block["raw"], fallback_answer, fallback_solution)
    source["kp_main"] = block.get("kp_main") or source.get("kp_main")
    source_solution = _solution(source["solution"])
    source_kp, source_kp_warning = _normalize_kp_value(source.get("kp_main"))
    item = None
    last_item = None
    question = None
    last_rules = []
    kp_main = source_kp
    kp_warning = source_kp_warning
    for attempt in range(PDF_AI_RETRIES + 1):
        try:
            text = _post_pdf_chat(
                [{"role": "user", "content": _prompt({
                    "line": block["line"],
                    **source,
                }, last_rules, kps)}],
                key,
                base,
                model,
                max_tokens=PDF_AI_MAX_TOKENS * (attempt + 1),
            )
            item = _parse_question(text)
            last_item = item
            stem = _text(item.get("stem")).strip() or source["stem"]
            answer = _text(item.get("answer")).strip() or source["answer"]
            ai_solution = _solution(item.get("solution"))
            source_methods = _solution_method_labels(source_solution)
            ai_methods = _solution_method_labels(ai_solution)
            if len(source_methods) >= 2 and len(ai_methods) < len(source_methods):
                solution = source_solution
            else:
                solution = ai_solution or source_solution
            ai_kp, ai_kp_warning = _normalize_kp_value(item.get("kp_main"))
            kp_main = source_kp or ai_kp
            kp_warning = source_kp_warning or ("" if source_kp else ai_kp_warning)
            question = _question(
                stem,
                answer,
                solution,
                block.get("level")
                if block.get("level") is not None
                else source.get("level") if source.get("level") is not None else item.get("level"),
                filename,
                format_math=True,
                fallback_answer=source["answer"],
                fallback_solution=source_solution,
                kp_main=kp_main,
                kps=kps,
            )
            last_rules = formula_distortion_rules(
                question["stem"],
                question["answer"],
                question["solution"],
            )
            if not last_rules:
                break
        except Exception:  # noqa: BLE001 - 单题失败不拖垮整批
            item = None
            question = None
        if attempt < PDF_AI_RETRIES:
            time.sleep(PDF_AI_RETRY_DELAY)

    if last_rules:
        question = _question(
            source["stem"],
            source["answer"],
            source_solution,
            block.get("level")
            if block.get("level") is not None
            else source.get("level")
            if source.get("level") is not None
            else (item or last_item or {}).get("level"),
            filename,
            format_math=False,
            fallback_answer=source["answer"],
            fallback_solution=source_solution,
            kp_main=kp_main or (item or last_item or {}).get("kp_main"),
            kps=kps,
        )
        return {
            "line": block["line"],
            "number": block.get("number"),
            "question": question,
            "status": "warn",
            "reason": "；".join(part for part in (
                kp_warning,
                "公式失真：%s" % "、".join(last_rules),
            ) if part),
        }

    if item is None or question is None:
        question = _question(
            source["stem"],
            source["answer"],
            source_solution,
            source.get("level") if source.get("level") is not None else 2,
            filename,
            format_math=True,
            fallback_answer=source["answer"],
            fallback_solution=source_solution,
            kp_main=source_kp,
            kps=kps,
        )
        return {
            "line": block["line"],
            "number": block.get("number"),
            "question": question,
            "status": "warn",
            "reason": PDF_AI_FAILED_REASON,
        }

    reasons = [kp_warning] if kp_warning else []
    if not question["answer"]:
        reasons.append("AI 未确定答案")
    if not question["solution"]:
        reasons.append("AI 未确定解析")
    return {
        "line": block["line"],
        "number": block.get("number"),
        "question": question,
        "status": "warn" if reasons else "pass",
        "reason": "；".join(reasons),
    }


def _ai_entries(blocks, key, base, model, filename, kps, answer_entries=None):
    answer_entries = answer_entries or {}
    with ThreadPoolExecutor(max_workers=PDF_AI_WORKERS) as pool:
        futures = [
            pool.submit(
                _run_question,
                block,
                key,
                base,
                model,
                filename,
                kps,
                "",
                answer_entries.get(block.get("number"), ""),
            )
            for block in blocks
        ]
        entries = [future.result() for future in futures]
        for entry, block in zip(entries, blocks):
            _keep_leading_text(entry.get("question"), block)
        return entries


def _question_missing_fields(question):
    missing = []
    if not str((question or {}).get("answer") or "").strip():
        missing.append("answer")
    solution = (question or {}).get("solution")
    if isinstance(solution, (list, tuple)):
        has_solution = any(str(step or "").strip() for step in solution)
    else:
        has_solution = bool(str(solution or "").strip())
    if not has_solution:
        missing.append("solution")
    return missing


def _answer_from_generated_solution(question, solution):
    """Recover a final answer only when the generated solution states it."""
    steps = [str(step or "").strip() for step in solution or [] if str(step or "").strip()]
    if not steps:
        return ""
    text = "\n".join(steps)
    if question.get("options"):
        choices = re.findall(
            r"(?:应选|选择?|答案为|答案是)\s*[（(]?\s*([A-F])(?![A-Za-z])",
            text,
        )
        if choices:
            return choices[-1]

    if re.search(
        r"(?:原极限|该极限|极限|原式)[^。；;\n]{0,16}(?:不存在|没有极限)",
        text,
    ):
        return "不存在"

    stem = str(question.get("stem") or "")
    is_proof = str(question.get("type") or "") == "proof" or bool(
        re.search(r"证明|求证", stem)
    )
    if not is_proof:
        return ""
    conclusions = re.findall(
        r"(?:故|因此|所以|从而|综上所述)\s*[，,:：]?\s*([^。；;\n]{1,240})",
        text,
    )
    for candidate in reversed(conclusions):
        answer = candidate.strip()
        if answer and not re.search(r"无法确定|不能确定|需补|缺少", answer):
            return answer
    return ""


def _append_entry_note(entry, note):
    text = str(note or "").strip()
    if not text:
        return
    notes = [
        str(value).strip()
        for value in entry.get("notes") or []
        if str(value).strip()
    ]
    if text not in notes:
        notes.append(text)
    entry["notes"] = notes
    reasons = [
        part.strip()
        for part in str(entry.get("reason") or "").split("；")
        if part.strip()
    ]
    if text not in reasons:
        reasons.append(text)
    entry["reason"] = "；".join(reasons)


def _clear_resolved_ai_missing_reasons(entry, question):
    missing = set(_question_missing_fields(question))
    resolved = set()
    if "answer" not in missing:
        resolved.add("AI 未确定答案")
    if "solution" not in missing:
        resolved.add("AI 未确定解析")
    if not resolved:
        return
    reasons = [
        part.strip()
        for part in str(entry.get("reason") or "").split("；")
        if part.strip() and part.strip() not in resolved
    ]
    entry["reason"] = "；".join(reasons)


def _fill_missing_ai_fields(entries, key, base, model):
    """Fill only empty answer/solution fields with the existing AI solver."""
    pending = [
        (entry, entry.get("question"))
        for entry in entries or []
        if isinstance(entry.get("question"), dict)
        and _question_missing_fields(entry.get("question"))
    ]
    summary = {
        "requested": len(pending),
        "answer_filled": 0,
        "solution_filled": 0,
        "needs_review": 0,
        "batches": 0,
    }
    if not pending:
        return summary
    if not key:
        for entry, question in pending:
            question["needs_review"] = True
            _append_entry_note(entry, "AI Key 未配置，答案或解析留空待人工核对")
        summary["needs_review"] = len(pending)
        return summary

    for start in range(0, len(pending), PDF_FIELD_FILL_BATCH_SIZE):
        batch = pending[start:start + PDF_FIELD_FILL_BATCH_SIZE]
        ai_items = [
            {
                "line": entry.get("line"),
                "type": question.get("type") or "calc",
                "kp_main": question.get("kp_main") or "",
                "stem": "\n".join(
                    [
                        str(question.get("stem") or "").strip(),
                        *[
                            "%s. %s" % (
                                chr(ord("A") + index),
                                option,
                            )
                            for index, option in enumerate(
                                question.get("options") or []
                            )
                            if str(option or "").strip()
                        ],
                    ]
                ).strip(),
                "answer": question.get("answer") or "",
                "solution": _text(question.get("solution")),
            }
            for entry, question in batch
        ]
        summary["batches"] += 1
        try:
            result = autolevel.generate_solutions(
                ai_items,
                key,
                base,
                model,
                max_workers=PDF_FIELD_FILL_WORKERS,
            )
            by_line = {
                str(item.get("line")): item
                for item in result.get("results") or []
                if isinstance(item, dict)
            }
        except Exception as exc:  # noqa: BLE001 - one batch cannot block import
            _log.warning(
                "[pdf-fill] AI field fill batch failed: %s",
                str(exc)[:160],
            )
            by_line = {}

        for entry, question in batch:
            generated = by_line.get(str(entry.get("line"))) or {}
            missing_before = set(_question_missing_fields(question))

            if "answer" in missing_before:
                answer = str(generated.get("answer") or "").strip()
                if generated.get("ok") and answer:
                    question["answer"] = answer
                    question["answer_source"] = "ai"
                    summary["answer_filled"] += 1
            if "solution" in missing_before:
                solution = _solution(generated.get("solution"))
                if generated.get("ok") and solution:
                    question["solution"] = solution
                    question["solution_source"] = "ai"
                    summary["solution_filled"] += 1

            if (
                not str(question.get("answer") or "").strip()
                and question.get("solution")
            ):
                answer = _answer_from_generated_solution(
                    question,
                    question.get("solution"),
                )
                if answer:
                    question["answer"] = answer
                    question["answer_source"] = "ai"
                    summary["answer_filled"] += 1

            missing_after = _question_missing_fields(question)
            if missing_after:
                question["needs_review"] = True
                summary["needs_review"] += 1
                _append_entry_note(
                    entry,
                    "AI 未能补全%s，答案或解析留空待人工核对"
                    % ("答案" if "answer" in missing_after else "解析"),
                )
            else:
                question.pop("needs_review", None)
            _clear_resolved_ai_missing_reasons(entry, question)
    return summary


def _rule_entries(blocks, filename, answer_entries=None):
    answer_entries = answer_entries or {}
    entries = []
    for block in blocks:
        source = _split_source(
            block["raw"],
            "",
            answer_entries.get(block.get("number"), ""),
        )
        source["kp_main"] = block.get("kp_main") or source.get("kp_main")
        entries.append({
            "line": block["line"],
            "number": block.get("number"),
            "question": _question(
                source["stem"],
                source["answer"],
                _solution(source["solution"]),
                source.get("level") if source.get("level") is not None else 2,
                filename,
                format_math=False,
                kp_main=source.get("kp_main"),
                kps=db.load_kps().keys(),
            ),
            "status": "warn",
            "reason": "未配置 AI Key，公式未重构",
        })
        entries[-1]["question"] = _keep_leading_text(entries[-1]["question"], block)
    return entries


def preview_file(path, filename, key="", base=None, model=None):
    """解析 PDF 并返回与 JSON/CSV preview 相同的结构。"""
    pages = _read_pages(path)
    body_pages, answer_entries, found_answers = _split_answer_section(pages)
    body_indexes = [
        index
        for index, page in enumerate(body_pages)
        if str(page or "").strip()
    ]
    layout_pages = _read_layout_pages(path)
    extraction_pages = (
        [layout_pages[index] for index in body_indexes]
        if len(layout_pages) == len(body_pages)
        else body_pages
    )
    blocks = extract_blocks(path, pages=extraction_pages)
    key = str(key or "").strip()
    kps = list(db.load_kps().keys())
    if key:
        entries = _ai_entries(
            blocks, key, base, model, filename, kps, answer_entries
        )
    else:
        entries = _rule_entries(blocks, filename, answer_entries)
    ai_fill = _fill_missing_ai_fields(entries, key, base, model)
    if found_answers:
        missing = [
            block.get("number")
            for block in blocks
            if block.get("number") not in answer_entries
        ]
        _log.info(
            "[pdf-answer-section] 答案区 %d 条，题目 %d 道，未配上 %d 道",
            len(answer_entries),
            len(blocks),
            len(missing),
        )
        missing_reason = "答案区里没找到这道题的解析，已只留题干"
        for entry in entries:
            if entry.get("number") not in missing:
                continue
            reasons = [
                part for part in str(entry.get("reason") or "").split("；")
                if part
            ]
            if missing_reason not in reasons:
                reasons.append(missing_reason)
            entry["status"] = "warn"
            entry["reason"] = "；".join(reasons)
    pdf_images.attach_images_to_entries(path, entries)
    report = import_csv.preview_questions(entries, filename or path)
    report["ai_fill"] = dict(ai_fill)
    if found_answers and missing:
        missing_lines = {
            entry.get("line")
            for entry in entries
            if entry.get("number") in missing
        }
        for item in report.get("items") or []:
            if item.get("line") not in missing_lines or item.get("status") == "reject":
                continue
            reasons = [
                part for part in str(item.get("reason") or "").split("；")
                if part
            ]
            if missing_reason not in reasons:
                reasons.append(missing_reason)
            item["status"] = "warn"
            item["reason"] = "；".join(reasons)
            item["warnings"] = reasons
            item["notes"] = reasons
            report["pass"] = max(0, report.get("pass", 0) - 1)
            report["warn"] = report.get("warn", 0) + 1
    return report
