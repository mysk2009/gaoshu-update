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


def formula_warning(stem="", answer="", solution=""):
    """返回公式定界符告警；该告警只影响预览状态，不阻止入库。"""
    if isinstance(solution, (list, tuple)):
        solution = "\n".join(str(item or "") for item in solution)
    parts = []
    for label, value in (("题干", stem), ("答案", answer), ("解析", solution)):
        count = _formula_dollar_count(value)
        if count % 2:
            parts.append("%s公式 $ 未配对（%d 个）" % (label, count))
    return "；".join(parts)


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
    """只返回标点、空白、换行或完整公式之后的候选段界。"""
    text = "".join(str(step) for step in steps or [])
    candidates = {}

    def add(position, priority):
        left, right = text[:position].rstrip()[-1:], text[position:].lstrip()[:1]
        if left and right and all("\u4e00" <= char <= "\u9fff" for char in (left, right)):
            return
        if (0 < position < len(text)
                and _formula_dollar_count(text[:position]) % 2 == 0
                and not _continuation_start(text[position:])):
            candidates[position] = min(priority, candidates.get(position, 3))

    for match in re.finditer(r"(?<!\\)(\${1,2}).+?(?<!\\)\1", text, re.S):
        add(match.end(), 0)
    for match in re.finditer(r"[。；！？，、：]", text):
        add(match.end(), 1)
    for index, char in enumerate(text):
        if char.isspace(): add(index + 1, 3)
    offset = 0
    for step in steps or []:
        offset += len(str(step))
        add(offset, 3)
    return text, sorted(candidates.items())


def _continuation_start(value):
    """去掉前导标点后判断是否以连接词开头。"""
    text = re.sub(r"^[\s，,、；;：:]+", "", str(value or ""))
    return next((word for word in CONTINUATION_WORDS if text.startswith(word)), "")


def merge_solution_steps(steps, min_chars=MIN_STEP_CHARS, max_chars=MAX_STEP_CHARS):
    """按合法候选边界分段；找不到合法断点时延长当前段。"""
    text, boundaries = _solution_boundaries(steps)
    if not text: return []
    chunks, start = [], 0
    while start < len(text):
        preferred = [p for p, priority in boundaries
                     if priority < 2 and start < p <= start + 400]
        window = preferred or [p for p, _priority in boundaries if start < p <= start + 400]
        if window:
            end = min(window, key=lambda p: (abs(p - start - max_chars), p))
        else:
            later = [p for p, _priority in boundaries if p > start]
            end = later[0] if later else len(text)
        chunks.append(text[start:end])
        start = end

    while len(chunks) > 1 and len(chunks[-1]) < min_chars:
        chunks[-2:] = [chunks[-2] + chunks[-1]]
    while len(chunks) > 8:
        index = min(range(len(chunks) - 1),
                    key=lambda i: (len(chunks[i]) + len(chunks[i + 1]), i))
        chunks[index:index + 2] = [chunks[index] + chunks[index + 1]]
    return chunks


def split_solution_text(solution_raw):
    """先按行切，再把不以句末标点结束的行接到下一行。"""
    text = (solution_raw or "").replace("\r\n", "\n").replace("\r", "\n")
    lines, had_pipe_separator = [], False
    for line in text.split("\n"):
        parts = re.split(r"\s*(?:\\\||\||｜)\s*", line)
        had_pipe_separator = had_pipe_separator or len(parts) > 1
        lines.extend(_clean_solution_step(part) for part in parts)
    lines = [line for line in lines if line]
    return lines if had_pipe_separator else merge_solution_steps(lines)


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


def validate(row, line_no):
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
    if not answer:
        return None, "答案为空", None
    # 先按行切；未到句末标点的行继续接到下一行，避免源文件一行一个短句时被硬拆。
    steps = split_solution_text(solution_raw)
    banned_hit = [x for x in steps if x in BANNED]
    if banned_hit:
        return None, "解析里出现「%s」，这类占位一律驳回" % banned_hit[0], None
    warning = ""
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
                return None, "选项里的 $ 未配对，拒绝入库（第 %d 个选项）" % option_index, None
        pipe_count = sum(option.count("|") for option in options)
        if pipe_count % 2:
            return None, "选项中的 | 未成对（共 %d 个），拒绝入库" % pipe_count, None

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
    q, math_report = mathnorm.normalize_question(q)
    q["_math_normalization"] = math_report
    q["_import_original"] = math_report["original"]
    if not math_report["ok"]:
        failed_fields = [
            {"stem": "题干", "answer": "答案", "solution": "解析"}[field]
            for field, result in math_report["fields"].items()
            if not result["ok"]
        ]
        math_warning = "公式仍无法排版：%s" % "、".join(failed_fields)
        warning = "；".join(part for part in (warning, math_warning) if part)
    return q, None, warning or None


def prepare_for_db(question):
    """Move import-only metadata into the persistent stats JSON column."""
    q = dict(question)
    q.pop("_kp_raw", None)
    q.pop("_kp_invalid", None)
    original = q.pop("_import_original", None)
    if original:
        stats = dict(q.get("stats") or {
            "attempts": 0,
            "correct_rate": None,
            "level_fit": None,
        })
        stats["import_original"] = original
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


def _xlsx_rows(path):
    """读取所有工作表，并保留工作表内真实行号。"""
    try:
        import openpyxl  # 有就用，没有也行
        wb = openpyxl.load_workbook(path, data_only=True)
        out, sheets = [], list(wb.worksheets)
        for ws in sheets:
            header = []
            for row_no, values in enumerate(ws.iter_rows(values_only=True), 1):
                row_values = ["" if value is None else value for value in values]
                if not any(str(value).strip() for value in row_values):
                    continue
                if not header:
                    header = [str(value).strip() for value in row_values]
                    continue
                row = {
                    header[index]: row_values[index]
                    for index in range(min(len(header), len(row_values)))
                    if header[index]
                }
                out.append((
                    "%s!%d" % (ws.title, row_no) if len(sheets) > 1 else row_no,
                    row,
                ))
        return out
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
    sheet_names = sorted(
        (name for name in z.namelist()
         if re.match(r"xl/worksheets/sheet\d+\.xml$", name)),
        key=lambda name: int(re.search(r"(\d+)\.xml$", name).group(1)),
    )
    out = []
    for sheet_name in sheet_names:
        root = ET.fromstring(z.read(sheet_name))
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
        number = int(re.search(r"(\d+)\.xml$", sheet_name).group(1))
        for row_no in range(header_row + 1, max_row + 1):
            row = {
                header[col - 1]: grid.get((row_no, col), "")
                for col in range(1, max_col + 1)
                if header[col - 1]
            }
            if _row_has_content(row):
                out.append((
                    "Sheet%d!%d" % (number, row_no) if len(sheet_names) > 1 else row_no,
                    row,
                ))
    return out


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
def preview_questions(entries, filename):
    """把已校验题目或驳回项整理成统一预览结构，不写题目库。

    entries 是 ``{"line", "question", "reason", "status", ...}`` 序列：
    - ``question`` 有值时沿用现有 validate 产出的题目对象；
    - ``question`` 为空时表示该行已驳回；
    - ``status="warn"`` 的题目仍会放进 ``_questions``，提交时可正常入库。
    """
    report = {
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
        formula_unwrapped = any(
            has_unwrapped_math(value) for value in (stem, answer, solution_raw)
        )

        if q is None:
            report["reject"] += 1
            report["rejects"].append({"line": line_no, "reason": reason})
            status = "reject"
        else:
            stem = q["stem"]
            answer = q["answer"]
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
            formula_reason = formula_warning(stem, answer, solution_raw)
            if formula_reason:
                reason = "；".join(part for part in (reason, formula_reason) if part)
            formula_unwrapped = any(
                has_unwrapped_math(value) for value in (stem, answer, solution_raw)
            )
            if formula_unwrapped:
                unwrapped_reason = "公式未用 $ 包裹（可用 AI 修公式修）"
                reason = "；".join(
                    part for part in (reason, unwrapped_reason) if part
                )
            # 未包裹公式只做字段级提示；其他公式问题仍保留原警告口径。
            status = (
                "warn"
                if entry.get("status") == "warn" or formula_reason
                else "pass"
            )
            if status == "warn":
                report["warn"] += 1
            else:
                report["pass"] += 1
            if not kp:
                report["pending_tag"] += 1
            report["_questions"][line_key] = q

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
            "formula_unwrapped": formula_unwrapped,
            "options": list((q or {}).get("options") or []),
            "solution": list((q or {}).get("solution") or []),
            "images": list((q or {}).get("images") or []),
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


def preview_file(path):
    """解析并逐行校验，不写题目库；供预览接口复用现有 validate 链路。"""
    rows = detect_and_read(path)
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

        q, reason, warning = validate(row, line_no)
        level_raw = str(_pick(row, LEVEL_KEYS) or "")
        try:
            level = int(float(re.sub(r"[^\d.\-]", "", level_raw))) if level_raw else 2
        except (TypeError, ValueError):
            level = level_raw
        entries.append({
            "line": line_no,
            "question": q,
            "reason": warning or reason,
            "status": "warn" if warning else None,
            "fields": {
                "stem": _pick(row, STEM_KEYS),
                "answer": _pick(row, ANSWER_KEYS),
                "solution": _pick(row, SOLUTION_KEYS),
                "kp_main": _pick_kp(row),
                "level": level,
                "type": _pick(row, TYPE_KEYS),
            },
        })
    return preview_questions(entries, path)


def import_file(path, progress_cb=None):
    db.init_db()
    rows = detect_and_read(path)
    report = {"total": len(rows), "ok": 0, "rejected": 0, "skipped": 0,
              "pending": 0, "pending_tag": 0, "pending_solution": 0,
              "rows": len(rows), "rejects": [], "skipped_reasons": {},
              "file": os.path.basename(path)}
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
    with db.conn() as c:
        for processed, (line_no, row) in enumerate(rows, 1):
            if None in row:
                report["rejected"] += 1
                if len(report["rejects"]) < 50:
                    report["rejects"].append({"line": line_no,
                        "reason": "这一行逗号比表头多：含逗号或引号的字段要用英文双引号包起来（LaTeX 里的 \\, 也算逗号）"})
            else:
                q, err, _warning = validate(row, line_no)
                if err:
                    report["rejected"] += 1
                    if len(report["rejects"]) < 50:
                        report["rejects"].append({"line": line_no, "reason": err})
                else:
                    try:
                        q = prepare_for_db(q)
                        created = db.upsert_question(q, connection=c)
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
                                    "reason": reason + "（重复导入）",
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
