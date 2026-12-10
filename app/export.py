# -*- coding: utf-8 -*-
"""PDF 导出（后端生成，不用浏览器打印）。

要求（selfcheck 会验）：
  · 页数 ≥1、PDF 里没有图片对象、字体已嵌入（子集名带 +）、页脚有「n / N」
  · 请求的每道题都出现在正文里（题号后面带题目 id）
用法：build_pdf(questions, mode="paper", per_page=4, blank_lines=6, levels=[3,4]) -> bytes
"""
import io
import os
import re

import pymupdf

from app import mathpdf
from app.paths import IMAGES_DIR

A4_W, A4_H = 595.0, 842.0
MARGIN = 52.0
BODY_TOP = MARGIN
LAYOUT_BOTTOM = A4_H - MARGIN - 18
IMAGE_MAX_HEIGHT_RATIO = 0.55
IMAGE_BOTTOM_GAP = 6.0
IMAGE_TEXT_ASCENT_PAD = 16.0
IMAGE_OVERLAP_EPSILON = 0.01
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\STSONG.TTF",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\Deng.ttf",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
]
FONT_PATH = next((p for p in FONT_CANDIDATES if os.path.exists(p)), None)


def _require_font():
    """没有中文字体就别装作能导出：报清楚，而不是印出一堆方块。"""
    if not FONT_PATH:
        raise RuntimeError("找不到中文字体，导出会变成方块。请把任意一个中文字体（.ttf/.ttc）"
                           "放到 data/font.ttf，或设置环境变量 PDF_FONT 指向字体文件。")
    return FONT_PATH
FONTNAME = "song"

# 数学符号回退字体：宋体缺 ⇒ ∉ ⊂ ∇ ⇔ ∘ ∼ 和缺图提示 ⚠；Segoe UI Symbol 覆盖最全。
FB_CANDIDATES = [
    r"C:\Windows\Fonts\seguisym.ttf",
    r"C:\Windows\Fonts\cambria.ttc",
    r"C:\Windows\Fonts\CAMBRIA.TTC",
    r"C:\Windows\Fonts\DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FB_PATH = next((p for p in FB_CANDIDATES if os.path.exists(p)), None)
FB_NAME = "mathfb"

GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ", "varphi": "φ", "chi": "χ",
    "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Pi": "Π", "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}
SYMS = {
    "cdot": "·", "times": "×", "div": "÷", "pm": "±", "mp": "∓", "le": "≤", "leq": "≤",
    "ge": "≥", "geq": "≥", "neq": "≠", "approx": "≈", "infty": "∞", "to": "→",
    "rightarrow": "→", "Rightarrow": "⇒", "Leftrightarrow": "⇔", "in": "∈", "notin": "∉",
    "subset": "⊂", "subseteq": "⊆", "cup": "∪", "cap": "∩", "partial": "∂", "nabla": "∇",
    "cdots": "…", "ldots": "…", "dots": "…", "quad": " ", "qquad": "  ", "prime": "′",
    "circ": "∘", "angle": "∠", "perp": "⊥", "parallel": "∥", "sum": "Σ", "prod": "∏",
    "int": "∫", "iint": "∬", "oint": "∮", "lim": "lim", "sin": "sin", "cos": "cos",
    "tan": "tan", "cot": "cot", "sec": "sec", "csc": "csc", "ln": "ln", "log": "log",
    "exp": "exp", "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan", "max": "max",
    "min": "min", "sup": "sup", "inf": "inf", "left": "", "right": "", "displaystyle": "",
    "text": "", "mathrm": "", "mathbf": "", "operatorname": "", "limits": "", "not": "不",
}
SUP = str.maketrans("0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ")
SUB = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
FIGURE_PLACEHOLDER = "[?]（图见原卷）"
FIGURE_PLACEHOLDER_RE = re.compile(r"\s*\[\?\]\s*[（(]\s*图见原卷\s*[）)]\s*")
FORMULA_MIN_SCALE = 0.72
FORMULA_BREAK_BEFORE = frozenset("=≈≠≤≥<>±∓+−-×÷·/→⇒⇔∼∝")
FORMULA_RIGHT_SAFETY = 1.0
NO_LINE_START = frozenset("。，；：、！？）》】」』”’")


def _question_fits(required_height, available_height):
    """Keep a normal question's stem, figures and options on one page.

    Kept as a module-level function so the audit can deliberately replace it
    with an always-true predicate for the required failure injection.
    """
    return required_height < available_height


def _brace_group(s, i):
    """从 s[i]=='{' 开始取整组，返回 (内容, 结束后的下标)。"""
    if i >= len(s) or s[i] != "{":
        # 单字符
        if i < len(s) and s[i] == "\\":
            j = i + 1
            while j < len(s) and s[j].isalpha():
                j += 1
            return s[i:j], j
        return (s[i] if i < len(s) else ""), i + 1
    depth, j = 0, i
    while j < len(s):
        if s[j] == "{":
            depth += 1
        elif s[j] == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
        j += 1
    return s[i + 1:], len(s)


def latex_to_text(latex):
    """把 LaTeX 转成可打印的纯文本（够看、不乱码、不丢结构）。"""
    s = (latex or "").replace("$$", "\n").replace("$", "")
    # 纯文本兜底也绝不能把环境标记源码印进 PDF。
    s = re.sub(r"\\(?:begin|end)\{[^{}]*\}", "", s)
    s = re.sub(r"\\operatorname\*?\s*\{([^{}]*)\}",
               lambda m: mathpdf.operator_name_text(m.group(1)), s)
    s = s.replace("\\\\", "\n")

    # 1) 分式（可嵌套）
    for _ in range(8):
        m = re.search(r"\\[dt]?frac", s)
        if not m:
            break
        a, j = _brace_group(s, m.end())
        b, k = _brace_group(s, j)
        num, den = latex_to_text(a), latex_to_text(b)

        def _wrap(t):
            # 单项式不加括号：y/x 好看过 (y)/(x)；复合式保留括号避免歧义
            return t if re.fullmatch(r"[\w.′²³ⁿ]+", t or "") else "(" + t + ")"

        s = s[:m.start()] + _wrap(num) + "/" + _wrap(den) + s[k:]

    # 2) 根式
    for _ in range(6):
        m = re.search(r"\\sqrt", s)
        if not m:
            break
        a, j = _brace_group(s, m.end())
        s = s[:m.start()] + "√(" + latex_to_text(a) + ")" + s[j:]

    # 3) 带下标的算子：lim_{x→0}、∫_a^b、Σ_{i=1}^{n}
    def _op(m):
        name, lo, hi = m.group(1), m.group(2) or "", m.group(3) or ""
        symbol = {"lim": "lim", "max": "max", "min": "min", "sup": "sup", "inf": "inf",
                  "sum": "Σ", "prod": "∏", "int": "∫", "iint": "∬"}.get(name, name)
        lo = latex_to_text(lo)
        hi = latex_to_text(hi)
        if lo and hi:
            return "%s[%s..%s]" % (symbol, lo, hi)
        if lo:
            return "%s(%s)" % (symbol, lo)
        if hi:
            return "%s^(%s)" % (symbol, hi)
        return symbol

    s = re.sub(r"\\(lim|max|min|sup|inf|sum|prod|int|iint)\s*_\s*\{([^{}]*)\}"
               r"(?:\s*\^\s*\{([^{}]*)\})?", _op, s)

    # 4) 希腊字母与符号（必须在上下标之前，否则 _{x\to 0} 转不动）
    def _cmd(m):
        return mathpdf.command_text(m.group(1))

    s = re.sub(r"\\([A-Za-z]+)", _cmd, s)

    # 5) 上下标
    def _sup_body(body):
        body = body.strip()
        if re.fullmatch(r"[\d\+\-=()n]+", body):
            return body.translate(SUP)
        return "^(" + body + ")"

    def _sub_body(body):
        body = body.strip()
        if re.fullmatch(r"[\d\+\-=()]+", body):
            return body.translate(SUB)
        return "(" + body + ")"

    for _ in range(4):
        s2 = re.sub(r"\^\s*\{([^{}]*)\}", lambda m: _sup_body(m.group(1)), s)
        s2 = re.sub(r"\^\s*([A-Za-z0-9])", lambda m: _sup_body(m.group(1)), s2)
        s2 = re.sub(r"_\s*\{([^{}]*)\}", lambda m: _sub_body(m.group(1)), s2)
        s2 = re.sub(r"_\s*([A-Za-z0-9])", lambda m: _sub_body(m.group(1)), s2)
        if s2 == s:
            break
        s = s2

    s = s.replace("\\,", " ").replace("\\;", " ").replace("\\!", "").replace("\\ ", " ")
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


class _Writer:
    def __init__(self, title="一人一档高等数学练习推荐系统 · 练习卷", subtitle=""):
        self.doc = pymupdf.open()
        self.pages = []
        self.inserted_images = 0
        self.title = title
        self.subtitle = subtitle
        self._active_question = None
        self._allow_continuation_marker = False
        env_font = os.environ.get("PDF_FONT")
        if env_font and os.path.exists(env_font):
            global FONT_PATH
            FONT_PATH = env_font
        self.font = pymupdf.Font(fontfile=_require_font())
        self.fb_font = None
        if FB_PATH:
            try:
                self.fb_font = pymupdf.Font(fontfile=FB_PATH)
            except Exception:
                self.fb_font = None
        self._image_clear_bottom = None
        mathpdf.setup(FONTNAME, self.font, FB_NAME if self.fb_font else None, self.fb_font)
        # 同一份字体对象也要给模块级用（parse 时按字形选字体）
        self.new_page()

    def new_page(self):
        page = self.doc.new_page(width=A4_W, height=A4_H)
        page.insert_font(fontname=FONTNAME, fontfile=FONT_PATH) if FONT_PATH else None
        if self.fb_font is not None:
            try:
                page.insert_font(fontname=FB_NAME, fontfile=FB_PATH)
            except Exception:
                pass
        self.pages.append(page)
        self.page = page
        self._image_clear_bottom = None
        if len(self.pages) == 1 and self.title:
            self._text(MARGIN, MARGIN + 20, self.title, 17)
            if self.subtitle:
                self._text(MARGIN, MARGIN + 40, self.subtitle, 8.5, gray=0.45)
            self.y = MARGIN + 74
        else:
            self.y = MARGIN + 10
        if self._active_question is not None and self._allow_continuation_marker:
            self._text(MARGIN, self.y, "%d. （续）" % self._active_question, 9,
                       gray=0.45)
            self.y += 9 * 1.55 + 5.5
        return page

    def _text(self, x, y, s, size=10.5, gray=0.0):
        page = self.page
        color = (gray, gray, gray)
        if FONT_PATH:
            page.insert_text((x, y), s, fontname=FONTNAME, fontsize=size, color=color)
        else:
            page.insert_text((x, y), s, fontsize=size, color=color)

    def width(self, s, size):
        if self.font:
            return self.font.text_length(s, size)
        return len(s) * size * 0.5

    def wrap(self, text, size, max_w):
        out = []
        for para in str(text).split("\n"):
            para = para.strip()
            if not para:
                out.append("")
                continue
            line = ""
            for ch in para:
                if self.width(line + ch, size) <= max_w:
                    line += ch
                else:
                    if ch == " ":
                        continue
                    carry = ""
                    if ch in NO_LINE_START and line:
                        m = re.search(r"\S+$", line)
                        if m:
                            carry = line[m.start():]
                            line = line[:m.start()]
                    if line:
                        out.append(line)
                    line = carry + ch
            out.append(line)
        return out

    def room(self, need=14):
        return self.y + need < A4_H - MARGIN - 18

    def line(self, text, size=10.5, indent=0.0, gray=0.0, lead=1.55):
        max_w = A4_W - 2 * MARGIN - indent
        for seg in self.wrap(text, size, max_w):
            if not self.room(size * lead):
                self.new_page()
            self._text(MARGIN + indent, self.y, seg, size, gray)
            self.y += size * lead

    # ------------------------------------------------------- 带公式的富文本行
    @staticmethod
    def _formula_units(boxes):
        """把顶层 TextBox 拆到运算符粒度；分式、根式、上下标仍保持不可拆。"""
        units = []
        for box in boxes:
            if not isinstance(box, mathpdf.TextBox):
                units.append(box)
                continue
            buf = ""
            for ch in box.text:
                if ch in FORMULA_BREAK_BEFORE:
                    if buf:
                        units.append(mathpdf.TextBox(buf, box.size))
                        buf = ""
                    units.append(mathpdf.TextBox(ch, box.size))
                else:
                    buf += ch
            if buf:
                units.append(mathpdf.TextBox(buf, box.size))
        return units

    @staticmethod
    def _hard_split_chunks(chunk, max_w):
        """公式自然块自身仍超宽时，按盒子边界保守切开；最后才拆长 TextBox。"""
        units = []
        for box in chunk:
            if box.w <= max_w or not isinstance(box, mathpdf.TextBox):
                units.append(box)
            else:
                units.extend(mathpdf.TextBox(ch, box.size) for ch in box.text)

        parts, cur, cur_w = [], [], 0.0
        for box in units:
            if cur and cur_w + box.w > max_w:
                parts.append(cur)
                cur, cur_w = [], 0.0
            cur.append(box)
            cur_w += box.w
        if cur:
            parts.append(cur)
        return parts

    @classmethod
    def _formula_chunks(cls, boxes, max_w):
        """优先在关系符/二元运算符前断行，再把相邻小块拼回可容纳的 HBox。"""
        units = cls._formula_units(boxes)
        natural, cur = [], []
        for unit in units:
            is_break = (isinstance(unit, mathpdf.TextBox)
                        and len(unit.text) == 1
                        and unit.text in FORMULA_BREAK_BEFORE)
            if is_break and cur:
                natural.append(cur)
                cur = []
            cur.append(unit)
        if cur:
            natural.append(cur)

        pieces = []
        for chunk in natural:
            chunk_w = sum(box.w for box in chunk)
            if chunk_w <= max_w:
                pieces.append(chunk)
            else:
                pieces.extend(cls._hard_split_chunks(chunk, max_w))

        packed, cur, cur_w = [], [], 0.0
        for chunk in pieces:
            chunk_w = sum(box.w for box in chunk)
            if cur and cur_w + chunk_w > max_w:
                packed.append(cur)
                cur, cur_w = [], 0.0
            cur.extend(chunk)
            cur_w += chunk_w
        if cur:
            packed.append(cur)
        return [mathpdf.HBox(chunk) for chunk in packed]

    @staticmethod
    def _split_tail(atom):
        """从换行原子上拆出最后一个可见排版块，供中文标点禁则回带。"""
        w, kind, obj = atom
        if kind != "f" or not isinstance(obj, mathpdf.HBox):
            return None, atom

        items = list(obj.items)
        last = len(items) - 1
        while last >= 0 and isinstance(items[last], mathpdf.SpaceBox):
            last -= 1
        if last < 0:
            return None, atom

        tail_items = items[last:]
        head_items = items[:last]
        item = items[last]
        if isinstance(item, mathpdf.TextBox) and len(item.text) > 1:
            head_items.append(mathpdf.TextBox(item.text[:-1], item.size))
            tail_items = [mathpdf.TextBox(item.text[-1:], item.size)] + items[last + 1:]

        head = mathpdf.HBox(head_items) if head_items else None
        tail = mathpdf.HBox(tail_items)
        return (
            ((head.w, "f", head) if head is not None else None),
            (tail.w, "f", tail)
        )

    def _normalize_line_punctuation(self, lines):
        """分行后兜底：中文标点不得成为下一行首原子。"""
        for line_no in range(1, len(lines)):
            line_indent, line_atoms = lines[line_no]
            while line_atoms and line_atoms[0][1] == "t" \
                    and line_atoms[0][2] in NO_LINE_START:
                prev_indent, prev_atoms = lines[line_no - 1]
                tail_index = len(prev_atoms) - 1
                while (tail_index >= 0 and prev_atoms[tail_index][1] == "t"
                       and prev_atoms[tail_index][2] == " "):
                    tail_index -= 1
                if tail_index < 0:
                    break
                head, carry = self._split_tail(prev_atoms[tail_index])
                prev_atoms = prev_atoms[:tail_index]
                if head is not None:
                    prev_atoms.append(head)
                lines[line_no - 1] = (prev_indent, prev_atoms)
                line_atoms = [carry] + line_atoms
                lines[line_no] = (line_indent, line_atoms)

    def _atoms(self, s, size, formula_scale=1.0, formula_max_w=None):
        """把一行拆成 [(宽, 't'|'b'|'f', 内容)]。

        't' 是普通文字，'b' 是其他矢量盒，'f' 是公式。
        超宽公式会缩到 formula_scale，并切成可在运算符处换行的多个 'f' 原子。
        """
        out = []

        def append_plain(text):
            # 少量旧题把字面 LaTeX 写在 $...$ 外。含命令或上下标时也走
            # mathpdf 的矢量解析，不能只检查反斜杠。
            has_latex = "\\" in text or re.search(r"(?:\^|_)\s*(?:\{|[A-Za-z0-9])", text)
            if has_latex:
                try:
                    boxes = mathpdf.parse(text, size)
                except Exception:
                    boxes = []
                if boxes:
                    for box in boxes:
                        if isinstance(box, mathpdf.TextBox):
                            for ch in box.text:
                                out.append((mathpdf.char_width(ch, size), "t", ch))
                        elif isinstance(box, mathpdf.SpaceBox) and box.w > 0:
                            out.append((box.w, "t", " "))
                        else:
                            out.append((box.w, "b", box))
                    return
                text = latex_to_text(text).replace("\n", " ")
            for ch in text:
                out.append((mathpdf.char_width(ch, size), "t", ch))

        pos = 0
        for hit in re.finditer(r"\$\$([\s\S]*?)\$\$|\$([^$]*)\$", s):
            plain = s[pos:hit.start()].replace("$$", "").replace("$", "")
            append_plain(plain)
            part = hit.group(1) if hit.group(1) is not None else hit.group(2)
            try:
                if mathpdf.has_unsupported(part):
                    for ch in latex_to_text(part):
                        out.append((mathpdf.char_width(ch, size), "t", ch))
                    pos = hit.end()
                    continue
                formula_size = size * formula_scale
                boxes = mathpdf.parse(part, formula_size)
            except Exception:
                boxes = []
            if not boxes:
                # 解析失败绝不能把公式吃掉：退回纯文本，宁可难看也不能丢内容
                for ch in latex_to_text(part):
                    out.append((mathpdf.char_width(ch, size), "t", ch))
            else:
                # \tag 要参与行尾对齐，不能藏进不可拆的整块 HBox。
                if isinstance(boxes[-1], mathpdf.TagBox):
                    limit = formula_max_w or (A4_W - 2 * MARGIN)
                    if len(boxes) > 1:
                        for chunk in self._formula_chunks(boxes[:-1], limit):
                            out.append((chunk.w, "f", chunk))
                    out.append((boxes[-1].w, "f", boxes[-1]))
                else:
                    limit = formula_max_w or (A4_W - 2 * MARGIN)
                    chunks = self._formula_chunks(boxes, limit)
                    # 只在整段公式末尾补最小右间距，避免与后续正文挤压。
                    for chunk_i, chunk in enumerate(chunks):
                        if chunk_i == len(chunks) - 1:
                            gap = mathpdf.SpaceBox(
                                mathpdf.FORMULA_TAIL_GAP * formula_size, formula_size)
                            chunk = mathpdf.HBox(chunk.items + [gap])
                        out.append((chunk.w, "f", chunk))
            pos = hit.end()
        tail = s[pos:].replace("$$", "").replace("$", "")
        append_plain(tail)
        return out

    def _prepare_rich_line(self, text, size=10.5, indent=0.0, gray=0.0,
                           lead=1.55, alert=False):
        """Lay out rich text without drawing; returns measurable line entries."""
        raw = FIGURE_PLACEHOLDER_RE.sub("", str(text))
        content_w = A4_W - 2 * MARGIN
        max_w = content_w - indent - FORMULA_RIGHT_SAFETY
        continuation_indent = indent + size
        continuation_w = content_w - continuation_indent - FORMULA_RIGHT_SAFETY
        color = (0.70, 0.12, 0.08) if alert else (gray, gray, gray)
        entries = []
        for para in raw.split("\n"):
            para = para.strip()
            if not para:
                entries.append(("blank", size * lead))
                continue

            atoms = self._atoms(para, size, formula_max_w=continuation_w)
            total_w = sum(w for w, _, _ in atoms)
            formula_w = sum(w for w, kind, _ in atoms if kind == "f")
            if total_w > max_w and formula_w > 0:
                plain_w = total_w - formula_w
                available = max(0.0, max_w - plain_w)
                formula_scale = max(FORMULA_MIN_SCALE,
                                    min(1.0, available / formula_w))
                atoms = self._atoms(para, size, formula_scale=formula_scale,
                                    formula_max_w=continuation_w)

            lines = []
            cur, cur_w, line_indent = [], 0.0, indent
            for w, kind, obj in atoms:
                avail = content_w - line_indent - FORMULA_RIGHT_SAFETY
                if cur and cur_w + w > avail:
                    if kind == "t" and obj == " ":
                        continue
                    carry = None
                    if kind == "t" and obj in NO_LINE_START:
                        tail_index = len(cur) - 1
                        while (tail_index >= 0 and cur[tail_index][1] == "t"
                               and cur[tail_index][2] == " "):
                            tail_index -= 1
                        if tail_index >= 0:
                            head, carry = self._split_tail(cur[tail_index])
                            cur = cur[:tail_index]
                            if head is not None:
                                cur.append(head)
                            cur_w = sum(atom[0] for atom in cur)
                    lines.append((line_indent, cur))
                    cur = [carry] if carry is not None else []
                    cur_w = carry[0] if carry is not None else 0.0
                    line_indent = continuation_indent
                    avail = content_w - line_indent - FORMULA_RIGHT_SAFETY
                    if kind == "t" and obj == " ":
                        continue
                cur.append((w, kind, obj))
                cur_w += w
            if cur:
                lines.append((line_indent, cur))
            self._normalize_line_punctuation(lines)

            for line_indent, atoms_line in lines:
                asc, desc = size * 0.86, size * 0.24
                for w, kind, obj in atoms_line:
                    if kind in ("b", "f"):
                        asc = max(asc, obj.asc)
                        desc = max(desc, obj.desc)
                step = max(size * lead, asc + desc + size * 0.20)
                baseline_pad = max(0.0, asc - size * 0.86)
                entries.append({
                    "kind": "line",
                    "indent": line_indent,
                    "atoms": atoms_line,
                    "size": size,
                    "color": color,
                    "asc": asc,
                    "step": step,
                    "baseline_pad": baseline_pad,
                })
        return entries

    def _measure_entries(self, entries, start_y, image_clear_bottom=None):
        """Return the end baseline/step position for already prepared entries."""
        y = start_y
        clear_bottom = image_clear_bottom
        for entry in entries:
            if isinstance(entry, tuple) and entry[0] == "blank":
                y += entry[1]
                continue
            asc = entry["asc"]
            if clear_bottom is not None:
                baseline = clear_bottom + max(asc, IMAGE_TEXT_ASCENT_PAD)
                y = max(y, baseline)
                clear_bottom = None
            y += entry["baseline_pad"] + entry["step"]
        return y

    def _draw_rich_entries(self, entries):
        for entry in entries:
            if isinstance(entry, tuple) and entry[0] == "blank":
                if not self.room(entry[1]):
                    self.new_page()
                self.y += entry[1]
                continue

            line_indent = entry["indent"]
            atoms_line = entry["atoms"]
            size = entry["size"]
            color = entry["color"]
            asc = entry["asc"]
            step = entry["step"]
            baseline_pad = entry["baseline_pad"]

            # 图片底边是硬边界。下一行以基线定位，必须把字形上升部
            # 单独计入，否则 6pt 的游标间距仍会被文字 bbox 吃掉。
            if self._image_clear_bottom is not None:
                baseline = self._image_clear_bottom + max(asc, IMAGE_TEXT_ASCENT_PAD)
                if self.y < baseline:
                    self.y = baseline
            # self.y 是当前绘制基线。array/cases 等高盒若直接画在这里，
            # 其上升部会侵入上一行；先补足超过普通行高的垂直空间。
            if not self.room(baseline_pad + step):
                self.new_page()
            self.y += baseline_pad
            # 高公式自动换页后，基线仍可能离版心上界过近，导致字形
            # bbox 越界。按本行实际上升高度重新钳制到版心内。
            if self.y - asc < BODY_TOP + 1.0:
                self.y = BODY_TOP + 1.0 + asc
            x = MARGIN + line_indent
            buf, buf_font = "", None

            def flush():
                nonlocal x, buf, buf_font
                if buf:
                    self.page.insert_text((x, self.y), buf, fontname=buf_font or FONTNAME,
                                          fontsize=size, color=color)
                    x += sum(mathpdf.char_width(c, size) for c in buf)
                    buf, buf_font = "", None

            for atom_i, (w, kind, obj) in enumerate(atoms_line):
                if kind in ("b", "f"):
                    flush()
                    if isinstance(obj, mathpdf.TagBox) and atom_i == len(atoms_line) - 1:
                        right_x = (A4_W - MARGIN - FORMULA_RIGHT_SAFETY - obj.w)
                        if right_x >= x:
                            obj.draw(self.page, right_x, self.y, color)
                            x = right_x + obj.w
                        else:
                            obj.draw(self.page, x, self.y, color)
                            x += obj.w
                    else:
                        obj.draw(self.page, x, self.y, color)
                        x += obj.w
                else:
                    fn = mathpdf.font_name_for(obj)
                    if buf and fn != buf_font:
                        flush()
                    buf += obj
                    buf_font = fn
            flush()
            self.y += step

    def rich_line(self, text, size=10.5, indent=0.0, gray=0.0, lead=1.55, alert=False):
        """含 $...$ 公式的一行：分式排成上下结构、上标缩小上抬，其余按纯文本。

        换行粒度：中文字符逐个可断，公式整块不可断（避免把分数线劈到两行）。
        """
        entries = self._prepare_rich_line(
            text, size=size, indent=indent, gray=gray, lead=lead, alert=alert)
        self._draw_rich_entries(entries)

    @staticmethod
    def _image_metrics(raw):
        name = os.path.basename(str(raw))
        path = os.path.join(IMAGES_DIR, name)
        if not name or not os.path.isfile(path):
            return None
        try:
            pix = pymupdf.Pixmap(path)
            px_w, px_h = pix.width, pix.height
            pix = None
            if px_w <= 0 or px_h <= 0:
                return None
            content_w = A4_W - 2 * MARGIN
            max_w = content_w * 0.70
            max_h = content_w * IMAGE_MAX_HEIGHT_RATIO
            scale = min(max_w / float(px_w), max_h / float(px_h))
            return path, float(px_w) * scale, float(px_h) * scale
        except Exception:
            return None

    def prepare_question_core(self, q):
        """Prepare the stem, figures, and options that must stay together."""
        stem = str(q.get("stem", ""))
        has_placeholder = bool(FIGURE_PLACEHOLDER_RE.search(stem))
        options = q.get("options") or []
        return {
            "stem": self._prepare_rich_line(stem, size=11),
            "images": list(q.get("images") or []),
            "has_placeholder": has_placeholder,
            "options": [
                self._prepare_rich_line(
                    "%s. %s" % ("ABCD"[j] if j < 4 else str(j + 1), option),
                    size=10.5, indent=14,
                )
                for j, option in enumerate(options)
            ],
        }

    def question_core_end(self, layout, start_y):
        y = start_y
        y += 9 * 1.55 + 5.5  # question heading and its fixed gap
        y = self._measure_entries(layout["stem"], y)

        clear_bottom = None
        images = layout["images"]
        if images:
            for raw in images:
                metrics = self._image_metrics(raw)
                if metrics is not None:
                    y += metrics[2] + IMAGE_BOTTOM_GAP
                    clear_bottom = y
                else:
                    missing = self._prepare_rich_line(
                        "（配图缺失）", size=9, gray=0.55)
                    y = self._measure_entries(missing, y)
                    y += 6
        elif layout["has_placeholder"]:
            missing = self._prepare_rich_line("（配图缺失）", size=9, gray=0.55)
            y = self._measure_entries(missing, y)
            y += 6

        for entries in layout["options"]:
            y = self._measure_entries(entries, y, image_clear_bottom=clear_bottom)
            clear_bottom = None
        return y

    def draw_question_core(self, layout, head):
        self.line(head, size=9, gray=0.45)
        self.gap(5.5)
        self._draw_rich_entries(layout["stem"])

        images = layout["images"]
        if images:
            self.question_images(images)
        elif layout["has_placeholder"]:
            missing = self._prepare_rich_line("（配图缺失）", size=9, gray=0.55)
            self._draw_rich_entries(missing)
            self.gap(6)

        for entries in layout["options"]:
            self._draw_rich_entries(entries)
        self._image_clear_bottom = None

    def gap(self, h=8):
        self.y += h

    def hline(self, gray=0.80, x0=None, x1=None):
        """在当前高度画一条浅色答题横线（正式卷子的作答区不该是大片空白）。"""
        left = MARGIN if x0 is None else x0
        right = A4_W - MARGIN if x1 is None else x1
        self.page.draw_line(pymupdf.Point(left, self.y), pymupdf.Point(right, self.y),
                            color=(gray, gray, gray), width=0.6)

    def question_images(self, images):
        """题干后的配图：等比限高、独占垂直空间并保留 6pt 图文间隔。"""
        content_w = A4_W - 2 * MARGIN
        for raw in images or []:
            metrics = self._image_metrics(raw)
            if metrics is None:
                self.line("（配图缺失）", size=9, gray=0.55)
                self.gap(6)
                continue
            path, draw_w, draw_h = metrics
            if not self.room(draw_h + IMAGE_BOTTOM_GAP):
                self.new_page()
            x = MARGIN + (content_w - draw_w) / 2
            rect = pymupdf.Rect(x, self.y, x + draw_w, self.y + draw_h)
            # rect 已按原始像素宽高比计算；不用 keep_proportion 让最终
            # placement 与本函数记录的底边完全一致。
            self.page.insert_image(rect, filename=path)
            self.inserted_images += 1
            self.y = rect.y1 + IMAGE_BOTTOM_GAP
            self._image_clear_bottom = self.y

    @staticmethod
    def _image_layout_errors(pdf_doc):
        """返回最终 PDF 中图片压字及图片下方 6pt 内文字的明细。"""
        errors = []
        for page_index, page in enumerate(pdf_doc, start=1):
            spans = []
            for block in page.get_text("dict").get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        if str(span.get("text", "")).strip():
                            spans.append((span["text"], pymupdf.Rect(span["bbox"])))
            for image_index, info in enumerate(page.get_images(full=True), start=1):
                image_rect = page.get_image_bbox(info)
                for text, text_rect in spans:
                    overlap = image_rect & text_rect
                    area = 0.0 if overlap.is_empty else abs(overlap.get_area())
                    if area > IMAGE_OVERLAP_EPSILON:
                        errors.append(
                            "page %d image %d overlaps %r by %.3f pt^2"
                            % (page_index, image_index, text, area)
                        )
                        continue
                    horizontal = min(image_rect.x1, text_rect.x1) > max(
                        image_rect.x0, text_rect.x0
                    )
                    below_gap = text_rect.y0 - image_rect.y1
                    if horizontal and -IMAGE_OVERLAP_EPSILON <= below_gap < (
                            IMAGE_BOTTOM_GAP - IMAGE_OVERLAP_EPSILON):
                        errors.append(
                            "page %d image %d is only %.3fpt above %r"
                            % (page_index, image_index, below_gap, text)
                        )
        return errors

    def finish(self):
        n = len(self.pages)
        # 重新 load_page：多页后旧的 Page 对象会失效（parent 变 None），必须按索引重取
        for i in range(1, n + 1):
            page = self.doc.load_page(i - 1)
            txt = "%d / %d" % (i, n)
            w = self.width(txt, 8.5)
            if FONT_PATH:
                page.insert_text((A4_W - MARGIN - FORMULA_RIGHT_SAFETY - w, A4_H - 30),
                                 txt, fontname=FONTNAME,
                                 fontsize=8.5, color=(0.45, 0.45, 0.45))
            else:
                page.insert_text((A4_W - MARGIN - FORMULA_RIGHT_SAFETY - w, A4_H - 30),
                                 txt, fontsize=8.5,
                                 color=(0.45, 0.45, 0.45))
        try:
            self.doc.subset_fonts()   # 子集化：否则整份中文字体嵌进去，PDF 会几 MB
        except Exception:
            pass
        buf = io.BytesIO()
        self.doc.save(buf, deflate=True, garbage=4)
        self.doc.close()
        pdf = buf.getvalue()
        check = pymupdf.open(stream=pdf, filetype="pdf")
        try:
            found = sum(len(page.get_images(full=True)) for page in check)
            layout_errors = self._image_layout_errors(check)
        finally:
            check.close()
        if found != self.inserted_images:
            raise RuntimeError("PDF 配图自检失败：期望 %d 个图片对象，实际 %d 个"
                               % (self.inserted_images, found))
        if layout_errors:
            raise RuntimeError("PDF 图文间距自检失败：%s" % "; ".join(layout_errors[:5]))
        return pdf


KIND_LABEL = {"single": "选择题", "blank": "填空题", "calc": "计算题", "proof": "证明题"}


def build_pdf(questions, mode="paper", per_page=4, blank_lines=6, levels=None, title=None,
              student="", with_ids=True):
    qs = list(questions or [])
    if levels:
        qs = [q for q in qs if q.get("level") in levels]
    per_page = max(1, int(per_page or 4))
    blank_lines = max(0, min(20, int(blank_lines or 0)))

    subtitle = "共 %d 道　｜　作答人：%s　｜　%s" % (
        len(qs), student or "＿＿＿＿", "题卷" if mode == "paper" else
        ("答案卷" if mode == "answer" else "题卷 + 答案"))
    w = _Writer(title or "一人一档高等数学练习推荐系统 · 练习卷", subtitle)

    count_on_page = 0
    for idx, q in enumerate(qs, start=1):
        if count_on_page >= per_page:
            w.new_page()
            count_on_page = 0

        layout = w.prepare_question_core(q)
        core_end = w.question_core_end(layout, w.y)
        core_height = core_end - w.y
        # 先测量题干、全部配图和选项；当前页剩余空间不足时整题换页。
        if not _question_fits(core_height, LAYOUT_BOTTOM - w.y):
            w.new_page()
            count_on_page = 0
        count_on_page += 1

        head = "%d. " % idx
        head += "（%s · L%d）" % (KIND_LABEL.get(q.get("type"), "计算题"), int(q.get("level") or 0))
        w._active_question = idx
        # 只有本身高于整页的题才允许带「（续）」拆页；普通题必须保持整题。
        full_page_height = LAYOUT_BOTTOM - (MARGIN + 10)
        w._allow_continuation_marker = not _question_fits(
            core_height, full_page_height)
        w.draw_question_core(layout, head)

        # 出处与题号一律不打印：来源只用于后台追溯（侵权时可定位下架），卷子上不出现
        if mode in ("paper", "both") and blank_lines:
            rows = blank_lines if q.get("type") != "single" else max(1, blank_lines // 3)
            for _ in range(rows):
                if not w.room(20):
                    break        # 留白不跨页：宁可少几行，也不要造出空白页
                # 只留空白，不画横线（用户要求：导出卷子上的横线全部去掉）
                w.y += 19
        if mode in ("answer", "both"):
            if mode == "both":
                w.gap(4)
            w.rich_line("答案：" + str(q.get("answer", "")), size=10.5, gray=0.0)
            for k, step in enumerate(q.get("solution") or [], start=1):
                w.rich_line("（%d）%s" % (k, step), size=10, indent=14, gray=0.1)
        w.gap(14)
        w._active_question = None
        w._allow_continuation_marker = False

    if len(w.pages) == 1 and not qs:
        w.line("（这份练习单里没有题目）", size=11, gray=0.4)
    return w.finish()
