# -*- coding: utf-8 -*-
"""极简数学排版：把 LaTeX 片段排成"盒子"，用于 PDF 导出。

目标（用户明确要求）：分式要上下两层带分数线，不能写成 a/b；上标要真上标（缩小上抬），
不能写成 ^(x)。只用 pymupdf 的矢量文字与线条，不产生任何图片对象。

支持子集：
  \\frac \\dfrac \\tfrac       分式
  ^ ^{...}  _ _{...}         上下标
  \\sqrt{...}                 根式
  \\left \\right              定界符（只取后面的字符）
  \\text{...}                 正文（不解析数学）
  array/cases/matrix/aligned  多行环境（按 & 分列、\\\\ 分行）
  希腊字母与常用数学符号（复用 export 的映射表）

未知多行环境也会降级为逐行排版，绝不把 \\begin{...} / \\end{...} 源码打进 PDF。

用法：
    from app import mathpdf
    mathpdf.setup("song", font_obj, "mathfb", fb_font_obj)
    boxes = mathpdf.parse(latex, size=11)
    for b in boxes: b.draw(page, x, baseline)
"""

import re
import sys

# ---------------------------------------------------------------- 字体与度量
_FONTS = {"primary": ("helv", None), "fallback": None}  # (名字, pymupdf.Font 对象)


def setup(primary_name, primary_font, fallback_name=None, fallback_font=None):
    _FONTS["primary"] = (primary_name, primary_font)
    _FONTS["fallback"] = (fallback_name, fallback_font) if (fallback_name and fallback_font) else None


GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ", "varphi": "φ", "chi": "χ",
    "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Pi": "Π", "Sigma": "Σ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}
SYMS = {
    "cdot": "·", "times": "×", "div": "÷", "pm": "±", "mp": "∓", "le": "≤", "leq": "≤",
    "leqslant": "≤", "ge": "≥", "geq": "≥", "geqslant": "≥", "neq": "≠", "ne": "≠",
    "approx": "≈", "equiv": "≡", "sim": "∼", "infty": "∞", "to": "→",
    "rightarrow": "→", "Rightarrow": "⇒", "Leftrightarrow": "⇔", "in": "∈", "notin": "∉",
    "subset": "⊂", "subseteq": "⊆", "cup": "∪", "cap": "∩", "partial": "∂", "nabla": "∇",
    "cdots": "⋯", "ldots": "…", "dots": "…", "quad": "  ", "qquad": "    ", "prime": "′",
    "circ": "∘", "angle": "∠", "perp": "⊥", "parallel": "∥", "sum": "Σ", "prod": "∏",
    "int": "∫", "iint": "∬", "oint": "∮", "lim": "lim", "sin": "sin", "cos": "cos",
    "tan": "tan", "cot": "cot", "sec": "sec", "csc": "csc", "ln": "ln", "log": "log",
    "exp": "exp", "arcsin": "arcsin", "arccos": "arccos", "arctan": "arctan", "max": "max",
    "min": "min", "sup": "sup", "inf": "inf", "left": "", "right": "", "displaystyle": "",
    "text": "", "mathrm": "", "mathbf": "", "operatorname": "", "limits": "", "not": "不",
    "exists": "∃", "forall": "∀", "emptyset": "∅", "because": "∵", "therefore": "∴",
    "cong": "≅", "propto": "∝", "mid": "|", "ell": "ℓ", "oplus": "⊕", "ni": "∋",
    "bullet": "•", "setminus": "∖", "deg": "deg", "lceil": "⌈", "rceil": "⌉",
    "vdots": "⋮", "mathbb": "", "bar": "", "underline": "", "overline": "",
    "stackrel": "", "tag": "", "xlongequal": "", "xrightarrow": "",
    "varliminf": "lim", "varlimsup": "lim", "substack": "", "mathcal": "",
    "pmb": "", "boldsymbol": "", "scriptstyle": "",
}
FUNCS = {"sin", "cos", "tan", "cot", "sec", "csc", "ln", "log", "exp",
         "arcsin", "arccos", "arctan", "max", "min", "sup", "inf"}
SPACES = {"\\,": "\u2009", "\\;": "\u2005", "\\:": "\u2005", "\\!": "", "\\ ": " ", "~": " "}
BIG_DELIMS = {
    "big", "Big", "bigg", "Bigg", "bigl", "Bigl", "biggl", "Biggl",
    "bigr", "Bigr", "biggr", "Biggr",
}
MATHBB = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ"}
IGNORED_COMMANDS = BIG_DELIMS | {
    "left", "right", "middle", "displaystyle", "scriptstyle", "limits",
    "mathrm", "mathbf", "operatorname", "text", "mathbb", "mathcal",
    "pmb", "boldsymbol",
}
_WARNED_UNKNOWN = set()

# 上下标 / 分式的几何比例（相对字号）
SCRIPT_SCALE = 0.72
SUP_RAISE = 0.34
SUB_DROP = 0.16
# 字形实际 bbox 比 TextBox 的理论 desc 略大；0.16em 在盒模型留白 0.06em 之外
# 再多留一层字体度量余量，保证 PDF span 也不会相碰。
SCRIPT_CLEARANCE = 0.16
SCRIPT_BASE_GAP = 0.12
FRAC_SCALE = 0.88
AXIS = 0.235
FRAC_GAP = 0.085
RULE_T = 0.045
FRAC_PAD = 0.14
PRIME_CHARS = {"\u2032", "\u2033"}
ARRAY_COL_GAP = 0.72
ARRAY_ROW_GAP = 0.24
ARRAY_MIN_ROW_H = 1.12
SCRIPT_TAIL_GAP = 0.04
BIG_OPERATOR_TAIL_GAP = 0.06
FORMULA_TAIL_GAP = 0.04
BIG_OPERATOR_CHARS = frozenset("∫∬∮Σ∏")


def warn_unknown_command(name):
    """未知命令只告警一次；调用方负责不把命令名渲染到页面。"""
    name = str(name or "")
    if not name or name in _WARNED_UNKNOWN:
        return
    _WARNED_UNKNOWN.add(name)
    print("[mathpdf] unsupported LaTeX command: \\%s" % name, file=sys.stderr)


def command_text(name):
    """给纯文本兜底路径使用的命令语义；未知命令返回空串并告警。"""
    if name == "varliminf" or name == "varlimsup":
        return "lim"
    if name in SYMS:
        return SYMS[name]
    if name in GREEK:
        return GREEK[name]
    if name in IGNORED_COMMANDS or len(name) == 1:
        return "" if name in IGNORED_COMMANDS else name
    warn_unknown_command(name)
    return ""


def _font(glyph):
    """按字形挑字体：主字体没有就用回退字体。

    ′ ″ 在宋体里是"全角"的字（宽 11pt，和汉字一样宽），会把 y′ 撑得很散，
    所以这两个字符固定走回退字体（Cambria 里约 2.8pt）。
    """
    name, f = _FONTS["primary"]
    fb = _FONTS["fallback"]
    narrow = glyph in PRIME_CHARS
    if not narrow and f is not None and f.has_glyph(ord(glyph)):
        return name, f
    if fb is not None and fb[1] is not None and fb[1].has_glyph(ord(glyph)):
        return fb[0], fb[1]
    return name, f


def _runs(text):
    """把字符串切成 [(片段, 字体名, 宽度)]，相邻同字体合并。"""
    out = []
    for ch in text:
        name, f = _font(ch)
        w = f.text_length(ch, 1.0) if f is not None else 0.5
        if out and out[-1][1] == name:
            out[-1] = (out[-1][0] + ch, name, out[-1][2] + w)
        else:
            out.append((ch, name, w))
    return out


# ---------------------------------------------------------------- 盒子
class Box:
    __slots__ = ("w", "asc", "desc")

    def draw(self, page, x, y, color=(0, 0, 0)):
        raise NotImplementedError

    @property
    def h(self):
        return self.asc + self.desc


class TextBox(Box):
    __slots__ = ("text", "size", "_runs")

    def __init__(self, text, size):
        self.text = text
        self.size = size
        self._runs = [(s, fn, w * size) for s, fn, w in _runs(text)]
        self.w = sum(r[2] for r in self._runs)
        self.asc = size * 0.86
        self.desc = size * 0.24

    def split_last(self):
        """把最后一个字符分出来（供 ^ _ 只作用于前一个原子）。"""
        if len(self.text) <= 1:
            return None, self
        head, tail = self.text[:-1], self.text[-1:]
        return None, (TextBox(head, self.size), TextBox(tail, self.size))

    def draw(self, page, x, y, color=(0, 0, 0)):
        cx = x
        for s, fn, w in self._runs:
            if s.strip():
                page.insert_text((cx, y), s, fontname=fn, fontsize=self.size, color=color)
            cx += w
        return self.w


class OperatorNameBox(Box):
    """直立算子名，例如 \\operatorname*{lim}；随后脚本按上下限排版。"""

    __slots__ = ("text",)

    def __init__(self, text, size):
        self.text = TextBox(text, size)
        self.w = self.text.w
        self.asc = self.text.asc
        self.desc = self.text.desc

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.text.draw(page, x, y, color)
        return self.w


class LimitsStackBox(Box):
    """把算子的上、下限居中压在算子正上/下方。"""

    __slots__ = ("base", "sup", "sub", "size", "_gap")

    def __init__(self, base, sup, sub, size):
        self.base, self.sup, self.sub, self.size = base, sup, sub, size
        self._gap = size * SCRIPT_BASE_GAP
        self._relayout()

    def _relayout(self):
        label_w = max([b.w for b in (self.sup, self.sub) if b is not None], default=0)
        self.w = max(self.base.w, label_w)
        self.asc = self.base.asc + (
            self._gap + self.sup.h if self.sup is not None else 0
        )
        self.desc = self.base.desc + (
            self._gap + self.sub.h if self.sub is not None else 0
        )

    def draw(self, page, x, y, color=(0, 0, 0)):
        base_x = x + (self.w - self.base.w) / 2
        self.base.draw(page, base_x, y, color)
        if self.sup is not None:
            self.sup.draw(
                page, x + (self.w - self.sup.w) / 2,
                y - self.base.asc - self._gap - self.sup.desc, color
            )
        if self.sub is not None:
            self.sub.draw(
                page, x + (self.w - self.sub.w) / 2,
                y + self.base.desc + self._gap + self.sub.asc, color
            )
        return self.w


class HBox(Box):
    __slots__ = ("items",)

    def __init__(self, items):
        self.items = [b for b in items if b is not None and (b.w > 0 or isinstance(b, SpaceBox))]
        self.w = sum(b.w for b in self.items)
        self.asc = max([b.asc for b in self.items], default=0)
        self.desc = max([b.desc for b in self.items], default=0)

    def draw(self, page, x, y, color=(0, 0, 0)):
        cx = x
        for b in self.items:
            b.draw(page, cx, y, color)
            cx += b.w
        return self.w


class SpaceBox(Box):
    __slots__ = ()

    def __init__(self, w, size):
        self.w = w
        self.asc = size * 0.86
        self.desc = 0.0

    def draw(self, page, x, y, color=(0, 0, 0)):
        return self.w


class FracBox(Box):
    __slots__ = ("num", "den", "size", "axis", "_gap")

    def __init__(self, num, den, size):
        self.num, self.den, self.size = num, den, size
        self.axis = AXIS * size
        gap = FRAC_GAP * size
        self.w = max(num.w, den.w) + 2 * FRAC_PAD * size
        self.asc = self.axis + gap + num.h
        self.desc = -self.axis + gap + den.h
        self._gap = gap

    def draw(self, page, x, y, color=(0, 0, 0)):
        cx = x + (self.w - self.num.w) / 2
        self.num.draw(page, cx, y - self.axis - self._gap - self.num.desc, color)
        rule_y = y - self.axis
        t = max(0.4, RULE_T * self.size)
        inset = min(2.0, self.w * 0.08)
        page.draw_line((x + inset, rule_y), (x + self.w - inset, rule_y),
                       color=color, width=t)
        cx = x + (self.w - self.den.w) / 2
        self.den.draw(page, cx, rule_y + t / 2 + self._gap + self.den.asc, color)
        return self.w


class ScriptBox(Box):
    __slots__ = ("base", "sup", "sub", "size",
                 "_sup_raise", "_sub_drop", "_clearance")

    def __init__(self, base, sup, sub, size):
        self.base, self.sup, self.sub, self.size = base, sup, sub, size
        self._relayout()

    def _relayout(self):
        """按当前上、下标重新计算盒宽和基线上下尺寸。"""
        sw = max([b.w for b in (self.sup, self.sub) if b is not None], default=0)
        self.w = self.base.w + sw + self.size * SCRIPT_BASE_GAP
        self._sup_raise = SUP_RAISE * self.size
        self._sub_drop = SUB_DROP * self.size
        self._clearance = SCRIPT_CLEARANCE * self.size

        # 同一基座同时有上下标时，不能只各自固定抬/降：高盒的下半截会落到
        # 下标上，普通数字在部分字体度量下也可能相碰。按 TeX 的分离思路，
        # 继续上移上标，直到两盒边界之间留出安全间距。
        if self.sup is not None and self.sub is not None:
            sub_top = self._sub_drop - self.sub.asc
            sup_bottom = -self._sup_raise + self.sup.desc
            wanted_bottom = sub_top - self._clearance
            if sup_bottom > wanted_bottom:
                self._sup_raise += sup_bottom - wanted_bottom

        # 高度按实际上下标边界重算，供调用方增加行间留白；不把 base 与 script 高度相加。
        self.asc = (max(self.base.asc, self._sup_raise + self.sup.asc)
                    if self.sup is not None else self.base.asc)
        self.desc = (max(self.base.desc, self._sub_drop + self.sub.desc)
                     if self.sub is not None else self.base.desc)

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.base.draw(page, x, y, color)
        sx = x + self.base.w + self.size * SCRIPT_BASE_GAP
        scripts = []
        if self.sub is not None:
            scripts.append((self.sub, y + self._sub_drop))
        if self.sup is not None:
            scripts.append((self.sup, y - self._sup_raise))
        # 坐标不变；较宽者后画，使后续文本提取的空格 bbox 从极限末端开始。
        for script, script_y in sorted(scripts, key=lambda pair: pair[0].w):
            script.draw(page, sx, script_y, color)
        return self.w


class RuleBox(Box):
    """给内容加可读的上/下横线，用于 \\bar、\\underline、\\overline。"""

    __slots__ = ("inner", "size", "position")

    def __init__(self, inner, size, position):
        self.inner, self.size, self.position = inner, size, position
        self.w = max(inner.w, size * 0.55)
        if position == "top":
            self.asc = inner.asc + size * 0.12
            self.desc = inner.desc
        else:
            self.asc = inner.asc
            self.desc = max(inner.desc, size * 0.18)

    def draw(self, page, x, y, color=(0, 0, 0)):
        inner_x = x + (self.w - self.inner.w) / 2
        self.inner.draw(page, inner_x, y, color)
        width = max(0.45, self.size * 0.045)
        if self.position == "top":
            rule_y = y - self.inner.asc - self.size * 0.07
        else:
            rule_y = y + max(self.inner.desc, self.size * 0.12)
        page.draw_line((x, rule_y), (x + self.w, rule_y), color=color, width=width)
        return self.w


class StackBox(Box):
    """把较小标注叠在主体正上方，用于 \\stackrel。"""

    __slots__ = ("base", "above", "size", "_gap")

    def __init__(self, base, above, size):
        self.base, self.above, self.size = base, above, size
        self._gap = size * 0.03
        self.w = max(base.w, above.w)
        self.asc = base.asc + self._gap + above.h
        self.desc = base.desc

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.base.draw(page, x + (self.w - self.base.w) / 2, y, color)
        self.above.draw(page, x + (self.w - self.above.w) / 2,
                        y - self.base.asc - self._gap - self.above.desc, color)
        return self.w


class XLongEqualBox(Box):
    """\\xlongequal[下]{上}：双横线关系符，上下各容一个短标注。"""

    __slots__ = ("above", "below", "size", "_line_gap")

    def __init__(self, above, below, size):
        self.above, self.below, self.size = above, below, size
        self._line_gap = max(0.55, size * 0.07)
        label_w = max(above.w if above else 0, below.w if below else 0)
        self.w = max(size * 2.1, label_w) + size * 0.20
        self.asc = max(size * 0.86, self._line_gap + (above.h if above else 0) + size * 0.10)
        self.desc = max(size * 0.24, self._line_gap + (below.h if below else 0) + size * 0.10)

    def draw(self, page, x, y, color=(0, 0, 0)):
        width = max(0.45, self.size * 0.04)
        page.draw_line((x, y - self._line_gap), (x + self.w, y - self._line_gap),
                       color=color, width=width)
        page.draw_line((x, y + self._line_gap), (x + self.w, y + self._line_gap),
                       color=color, width=width)
        if self.above:
            self.above.draw(page, x + (self.w - self.above.w) / 2,
                            y - self._line_gap - self.size * 0.10 - self.above.desc, color)
        if self.below:
            self.below.draw(page, x + (self.w - self.below.w) / 2,
                            y + self._line_gap + self.size * 0.10 + self.below.asc, color)
        return self.w


class LimitBox(Box):
    """varliminf / varlimsup 的 lim，带下横线或上横线。"""

    __slots__ = ("text", "size", "position")

    def __init__(self, size, position):
        self.text = TextBox("lim", size)
        self.size, self.position = size, position
        self.w = self.text.w + size * 0.10
        if position == "top":
            self.asc = self.text.asc + size * 0.12
            self.desc = self.text.desc
        else:
            self.asc = self.text.asc
            self.desc = self.text.desc + size * 0.12

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.text.draw(page, x, y, color)
        line_y = y - self.text.asc - self.size * 0.07 if self.position == "top" \
            else y + self.text.desc + self.size * 0.07
        page.draw_line((x, line_y), (x + self.text.w, line_y),
                       color=color, width=max(0.45, self.size * 0.04))
        return self.w


class AccentBox(Box):
    """点/双点等单字符重音。"""

    __slots__ = ("inner", "accent", "size")

    def __init__(self, inner, accent, size):
        self.inner, self.accent, self.size = inner, accent, size
        self.w = max(inner.w, size * 0.45)
        self.asc = inner.asc + size * 0.18
        self.desc = inner.desc

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.inner.draw(page, x + (self.w - self.inner.w) / 2, y, color)
        mark = TextBox(self.accent, self.size * 0.62)
        mark.draw(page, x + (self.w - mark.w) / 2,
                  y - self.inner.asc - self.size * 0.03, color)
        return self.w


class XArrowBox(Box):
    """\\xrightarrow[下]{上}：带标注的可变长箭头。"""

    __slots__ = ("above", "below", "size")

    def __init__(self, above, below, size):
        self.above, self.below, self.size = above, below, size
        label_w = max(above.w if above else 0, below.w if below else 0)
        self.w = max(size * 2.2, label_w) + size * 0.25
        self.asc = max(size * 0.86, (above.h if above else 0) + size * 0.20)
        self.desc = max(size * 0.24, (below.h if below else 0) + size * 0.20)

    def draw(self, page, x, y, color=(0, 0, 0)):
        width = max(0.5, self.size * 0.045)
        y_line = y - self.size * 0.20
        page.draw_line((x, y_line), (x + self.w, y_line), color=color, width=width)
        page.draw_line((x + self.w, y_line),
                       (x + self.w - self.size * 0.18, y_line - self.size * 0.10),
                       color=color, width=width)
        page.draw_line((x + self.w, y_line),
                       (x + self.w - self.size * 0.18, y_line + self.size * 0.10),
                       color=color, width=width)
        if self.above:
            self.above.draw(page, x + (self.w - self.above.w) / 2,
                            y_line - self.size * 0.08 - self.above.desc, color)
        if self.below:
            self.below.draw(page, x + (self.w - self.below.w) / 2,
                            y_line + self.size * 0.15 + self.below.asc, color)
        return self.w


class TagBox(Box):
    """公式编号：作为整行末尾时，由 export 放到版心右侧。"""

    __slots__ = ("body", "size")

    def __init__(self, body, size):
        self.body = TextBox("(" + body + ")", size)
        self.size = size
        self.w = max(size * 1.5, self.body.w + size * 0.45)
        self.asc = self.body.asc
        self.desc = self.body.desc

    def draw(self, page, x, y, color=(0, 0, 0)):
        self.body.draw(page, x + self.w - self.body.w, y, color)
        return self.w


class SqrtBox(Box):
    """根号用矢量折线画（字形 √ 无法随内容高度伸缩，会变成一根飘在上面的横线）。"""

    __slots__ = ("inner", "size", "_top")

    def __init__(self, inner, size):
        self.inner, self.size = inner, size
        self._top = max(inner.asc, size * 0.86) + size * 0.06   # 横线所在高度（相对基线）
        self.w = size * 0.34 + inner.w + size * 0.08
        self.asc = self._top + size * 0.06
        self.desc = max(inner.desc, size * 0.06)

    def draw(self, page, x, y, color=(0, 0, 0)):
        s = self.size
        lw = max(0.4, s * 0.045)
        top = y - self._top
        # 经典根号：左下短起笔 → 折下 → 长斜线上挑到顶部 → 横线盖住被开方内容
        page.draw_line((x, y - s * 0.10), (x + s * 0.09, y - s * 0.26), color=color, width=lw)
        page.draw_line((x + s * 0.09, y - s * 0.26), (x + s * 0.28, top), color=color, width=lw)
        inner_x = x + s * 0.30
        page.draw_line((x + s * 0.28, top), (inner_x + self.inner.w + s * 0.05, top),
                       color=color, width=lw)
        self.inner.draw(page, inner_x, y, color)
        return self.w


class ArrayBox(Box):
    """多行、多列数学盒子：array / cases / matrix / aligned 的公共底层。"""

    __slots__ = ("rows", "aligns", "size", "col_widths", "row_heights", "row_asc", "row_desc")

    def __init__(self, rows, aligns, size):
        self.rows = [[cell for cell in row] for row in rows if row] or [[SpaceBox(0, size)]]
        self.aligns = list(aligns or [])
        self.size = size
        ncols = max(len(row) for row in self.rows)
        self.col_widths = [0.0] * ncols
        self.row_asc, self.row_desc, self.row_heights = [], [], []
        for row in self.rows:
            row = list(row) + [SpaceBox(0, size)] * (ncols - len(row))
            for j, cell in enumerate(row):
                self.col_widths[j] = max(self.col_widths[j], cell.w)
            asc = max([cell.asc for cell in row], default=size * 0.86)
            desc = max([cell.desc for cell in row], default=size * 0.24)
            self.row_asc.append(asc)
            self.row_desc.append(desc)
            self.row_heights.append(max(asc + desc, size * ARRAY_MIN_ROW_H))

        gap = size * ARRAY_COL_GAP
        self.w = sum(self.col_widths) + gap * max(0, ncols - 1)
        total_h = sum(self.row_heights) + size * ARRAY_ROW_GAP * max(0, len(self.rows) - 1)
        self.desc = max(self.row_desc[-1], size * 0.24)
        self.asc = max(size * 0.86, total_h - self.desc)

    def _cell_x(self, row, col):
        x = sum(self.col_widths[:col]) + self.size * ARRAY_COL_GAP * col
        cell = self.rows[row][col]
        align = self.aligns[col] if col < len(self.aligns) else "c"
        if align == "r":
            x += self.col_widths[col] - cell.w
        elif align == "c":
            x += (self.col_widths[col] - cell.w) / 2
        return x

    def draw(self, page, x, y, color=(0, 0, 0)):
        top = y - self.asc
        cursor = top
        for i, row in enumerate(self.rows):
            row_h = self.row_heights[i]
            baseline = cursor + (row_h - (self.row_asc[i] + self.row_desc[i])) / 2 + self.row_asc[i]
            for j, cell in enumerate(row):
                cell.draw(page, x + self._cell_x(i, j), baseline, color)
            cursor += row_h
            if i + 1 < len(self.rows):
                cursor += self.size * ARRAY_ROW_GAP
        return self.w


class DelimitedBox(Box):
    """给矩阵/分组内容加可随高度伸缩的定界符。"""

    __slots__ = ("inner", "left", "right", "size", "_left_w", "_right_w")

    def __init__(self, inner, left, right, size):
        self.inner, self.left, self.right, self.size = inner, left, right, size
        self._left_w = size * 0.30 if left else 0.0
        self._right_w = size * 0.30 if right else 0.0
        pad = size * 0.10
        self.w = self._left_w + pad + inner.w + pad + self._right_w
        self.asc = inner.asc + size * 0.06
        self.desc = inner.desc + size * 0.06

    def _draw_delim(self, page, glyph, x, y, color):
        s = self.size
        top, bottom = y - self.asc, y + self.desc
        h = max(1.0, bottom - top)
        mid = (top + bottom) / 2
        lw = max(0.45, s * 0.045)
        if glyph == "(":
            page.draw_bezier((x + s * 0.24, top), (x - s * 0.02, top + h * 0.18),
                             (x - s * 0.02, bottom - h * 0.18), (x + s * 0.24, bottom),
                             color=color, width=lw)
        elif glyph == ")":
            page.draw_bezier((x, top), (x + s * 0.26, top + h * 0.18),
                             (x + s * 0.26, bottom - h * 0.18), (x, bottom),
                             color=color, width=lw)
        elif glyph == "[":
            page.draw_polyline([(x + s * 0.20, top), (x, top), (x, bottom), (x + s * 0.20, bottom)],
                               color=color, width=lw)
        elif glyph == "]":
            page.draw_polyline([(x, top), (x + s * 0.20, top), (x + s * 0.20, bottom), (x, bottom)],
                               color=color, width=lw)
        elif glyph in ("{", "}"):
            # 两段折线组成可伸缩花括号；中间尖点向左/右突出。
            if glyph == "{":
                pts = [(x + s * 0.22, top), (x + s * 0.08, top), (x + s * 0.08, mid - s * 0.16),
                       (x, mid), (x + s * 0.08, mid + s * 0.16), (x + s * 0.08, bottom),
                       (x + s * 0.22, bottom)]
            else:
                pts = [(x, top), (x + s * 0.14, top), (x + s * 0.14, mid - s * 0.16),
                       (x + s * 0.22, mid), (x + s * 0.14, mid + s * 0.16), (x + s * 0.14, bottom),
                       (x, bottom)]
            page.draw_polyline(pts, color=color, width=lw)
        elif glyph in ("|", "‖"):
            page.draw_line((x + s * 0.10, top), (x + s * 0.10, bottom), color=color, width=lw)
        elif glyph in ("⟨", "⟩"):
            sign = -1 if glyph == "⟨" else 1
            page.draw_polyline([(x + sign * -s * 0.02 + s * 0.16, top),
                                (x + s * 0.04, mid),
                                (x + sign * -s * 0.02 + s * 0.16, bottom)],
                               color=color, width=lw)
        elif glyph:
            TextBox(glyph, s).draw(page, x, y, color)

    def draw(self, page, x, y, color=(0, 0, 0)):
        if self.left:
            self._draw_delim(page, self.left, x, y, color)
        inner_x = x + self._left_w + self.size * 0.10
        self.inner.draw(page, inner_x, y, color)
        if self.right:
            self._draw_delim(page, self.right, inner_x + self.inner.w + self.size * 0.10, y, color)
        return self.w


# ---------------------------------------------------------------- 解析
def _group(s, i):
    """取一个参数：{...} 整组，或单个 token。返回 (内容, 新下标)。"""
    n = len(s)
    while i < n and s[i] == " ":
        i += 1
    if i >= n:
        return "", i
    if s[i] == "{":
        depth, j = 0, i
        while j < n:
            if s[j] == "{":
                depth += 1
            elif s[j] == "}":
                depth -= 1
                if depth == 0:
                    return s[i + 1:j], j + 1
            j += 1
        return s[i + 1:], n
    if s[i] == "\\":
        m = re.match(r"\\[A-Za-z]+", s[i:])
        if m:
            return m.group(0), i + m.end()
        return s[i:i + 2], i + 2
    return s[i], i + 1


def _optional_group(s, i):
    """读取 LaTeX 可选参数 [...]；不存在时返回 (None, i)。"""
    n = len(s)
    while i < n and s[i].isspace():
        i += 1
    if i >= n or s[i] != "[":
        return None, i
    depth, j = 1, i + 1
    while j < n:
        if s[j] == "[":
            depth += 1
        elif s[j] == "]":
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
        j += 1
    return s[i + 1:], n


def _text_box(text, size):
    if not text:
        return SpaceBox(0, size)
    return TextBox(text, size)


def _extract_environment(latex, i):
    """取 \\begin{env}...\\end{env} 的内容与结束位置，支持同名嵌套。"""
    m = re.match(r"\\begin\{([^{}]+)\}", latex[i:])
    if not m:
        return None, i
    stack = [m.group(1)]
    body_start = i + m.end()
    pos = body_start
    pattern = re.compile(r"\\(begin|end)\{([^{}]+)\}")
    while True:
        hit = pattern.search(latex, pos)
        if not hit:
            return latex[body_start:], len(latex)
        kind, name = hit.group(1), hit.group(2)
        if kind == "begin":
            stack.append(name)
        elif stack and name == stack[-1]:
            stack.pop()
            if not stack:
                return latex[body_start:hit.start()], hit.end()
        pos = hit.end()


def _split_rows(body):
    """只切顶层 \\\\；嵌套环境里的换行留给递归解析。"""
    rows, start, i, depth = [], 0, 0, 0
    while i < len(body):
        ch = body[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and body.startswith("\\\\", i):
            rows.append(body[start:i])
            i += 2
            if i < len(body) and body[i] == "[":
                close = body.find("]", i + 1)
                if close != -1:
                    i = close + 1
            start = i
            continue
        i += 1
    rows.append(body[start:])
    return rows


def _split_cells(row):
    """只切顶层 &，保留 \\& 和嵌套内容。"""
    cells, start, i, depth = [], 0, 0, 0
    while i < len(row):
        ch = row[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == "&" and depth == 0 and (i == 0 or row[i - 1] != "\\"):
            cells.append(row[start:i])
            start = i + 1
        i += 1
    cells.append(row[start:])
    return cells


def _env_box(env, body, spec, size):
    name = env.lower()
    raw_rows = _split_rows(body)
    unknown = name not in {"array", "cases", "pmatrix", "bmatrix", "vmatrix", "matrix", "aligned"}
    split_rows = [[part for part in _split_cells(row)] if not unknown else [row] for row in raw_rows]
    split_rows = [row for row in split_rows if any(part.strip() for part in row)]
    if not split_rows:
        return SpaceBox(0, size)
    rows = [[HBox(parse(cell, size)) for cell in row] for row in split_rows]
    ncols = max(len(row) for row in rows)
    if name == "array":
        aligns = [ch for ch in spec if ch in "lcr"][:ncols]
        aligns += ["c"] * (ncols - len(aligns))
    elif name == "aligned":
        aligns = [("r" if i % 2 == 0 else "l") for i in range(ncols)]
    else:
        aligns = ["c"] * ncols
    box = ArrayBox(rows, aligns, size)
    if name == "cases":
        return DelimitedBox(box, "{", "", size)
    if name == "pmatrix":
        return DelimitedBox(box, "(", ")", size)
    if name == "bmatrix":
        return DelimitedBox(box, "[", "]", size)
    if name == "vmatrix":
        return DelimitedBox(box, "|", "|", size)
    return box


def _read_delimiter(s, i):
    while i < len(s) and s[i].isspace():
        i += 1
    if i >= len(s):
        return "", i
    if s[i] == "\\":
        m = re.match(r"\\([A-Za-z]+)", s[i:])
        if m:
            return {"{": "{", "}": "}", "langle": "⟨", "rangle": "⟩",
                    "vert": "|", "Vert": "‖"}.get(m.group(1), ""), i + m.end()
        if i + 1 < len(s):
            return s[i + 1], i + 2
    return s[i], i + 1


def _find_right(latex, i):
    """找到与当前 \\left 配对的 \\right，嵌套 \\left 不计入外层。"""
    nested = 0
    while i < len(latex):
        hit = re.search(r"\\(left|right)\b", latex[i:])
        if not hit:
            return -1
        pos = i + hit.start()
        if hit.group(1) == "left":
            nested += 1
        elif nested:
            nested -= 1
        else:
            return pos
        i = i + hit.end()
    return -1


def _pad_script_tails(items, size):
    """在上下限盒与后续正文之间补不可见间距，不改变任何字形字号。"""
    out = []
    for item in items:
        out.append(item)
        if not isinstance(item, (ScriptBox, LimitsStackBox)):
            continue
        base = item.base
        base_text = ""
        if isinstance(base, TextBox):
            base_text = base.text
        elif isinstance(base, OperatorNameBox):
            base_text = base.text.text
        ratio = (BIG_OPERATOR_TAIL_GAP
                 if any(ch in BIG_OPERATOR_CHARS for ch in base_text)
                 else SCRIPT_TAIL_GAP)
        out.append(SpaceBox(size * ratio, size))
    return out


def operator_name_text(body):
    """把 \\operatorname 参数规范成直立名称；逐字母空格不进入正文。"""
    compact = re.sub(r"\s+", "", body or "")
    return compact if re.fullmatch(r"[A-Za-z]+", compact) else (body or "").strip()


def parse(latex, size):
    """把一段 LaTeX（不含外层 $）解析成盒子列表。"""
    items = []
    i, n = 0, len(latex)
    while i < n:
        ch = latex[i]
        if latex.startswith("\\begin{", i):
            body, end = _extract_environment(latex, i)
            m = re.match(r"\\begin\{([^{}]+)\}", latex[i:])
            env = m.group(1) if m else ""
            spec = ""
            # 列格式属于 begin 后、环境体前的参数；必须在环境体内部消费。
            if env.lower() == "array":
                lead = len(body) - len(body.lstrip())
                if body[lead:lead + 1] == "{":
                    spec, consumed = _group(body, lead)
                    body = body[consumed:]
            items.append(_env_box(env, body or "", spec, size))
            i = end
            continue
        if ch == "$":
            i += 1
            continue
        if ch == "{":
            inner, i = _group(latex, i)
            items.append(HBox(parse(inner, size)))
            continue
        if ch == "}":
            i += 1
            continue
        if ch == "\\":
            if latex[i:i + 2] in SPACES:
                items.append(SpaceBox(size * (0.25 if latex[i:i + 2] != "\\ " else 0.5), size))
                i += 2
                continue
            m = re.match(r"\\([A-Za-z]+)", latex[i:])
            if not m:
                ch2 = latex[i + 1:i + 2]
                if ch2 == "\\":
                    items.append(SpaceBox(size * 0.8, size))
                elif ch2 in "{}%&_#$":
                    items.append(_text_box(ch2, size))
                i += 2
                continue
            name = m.group(1)
            i += m.end()
            if name in ("frac", "dfrac", "tfrac"):
                num_s, i = _group(latex, i)
                den_s, i = _group(latex, i)
                fs = size * FRAC_SCALE
                items.append(FracBox(HBox(parse(num_s, fs)), HBox(parse(den_s, fs)), size))
                continue
            if name == "sqrt":
                inner_s, i = _group(latex, i)
                items.append(SqrtBox(HBox(parse(inner_s, size)), size))
                continue
            if name == "text":
                inner_s, i = _group(latex, i)
                items.append(_text_box(inner_s, size))
                continue
            if name == "operatorname":
                star = False
                while i < n and latex[i].isspace():
                    i += 1
                if i < n and latex[i] == "*":
                    star = True
                    i += 1
                inner_s, i = _group(latex, i)
                compact = re.sub(r"\s+", "", inner_s or "")
                if re.fullmatch(r"[A-Za-z]+", compact):
                    op = OperatorNameBox(compact, size)
                    items.append(op if star else op.text)
                else:
                    items.append(HBox(parse(inner_s, size)))
                continue
            if name in ("mathrm", "mathbf", "mathcal", "pmb", "boldsymbol"):
                inner_s, i = _group(latex, i)
                items.append(HBox(parse(inner_s, size)))
                continue
            if name in ("underline", "overline", "bar"):
                inner_s, i = _group(latex, i)
                inner = HBox(parse(inner_s, size))
                if inner.w <= 0:
                    inner = HBox([SpaceBox(size * 0.6, size)])
                position = "bottom" if name == "underline" else "top"
                items.append(RuleBox(inner, size, position))
                continue
            if name == "mathbb":
                inner_s, i = _group(latex, i)
                inner = HBox(parse(inner_s, size))
                if inner.items and all(isinstance(b, TextBox) for b in inner.items):
                    plain = "".join(b.text for b in inner.items)
                    items.append(_text_box("".join(MATHBB.get(c, c) for c in plain), size))
                else:
                    items.append(inner)
                continue
            if name == "stackrel":
                above_s, i = _group(latex, i)
                base_s, i = _group(latex, i)
                items.append(StackBox(HBox(parse(base_s, size)),
                                      HBox(parse(above_s, size * SCRIPT_SCALE)), size))
                continue
            if name == "xlongequal":
                below_s, i = _optional_group(latex, i)
                above_s, i = _group(latex, i)
                above = HBox(parse(above_s, size * SCRIPT_SCALE))
                below = HBox(parse(below_s, size * SCRIPT_SCALE)) if below_s is not None else None
                items.append(XLongEqualBox(above, below, size))
                continue
            if name == "xrightarrow":
                below_s, i = _optional_group(latex, i)
                above_s, i = _group(latex, i)
                above = HBox(parse(above_s, size * SCRIPT_SCALE))
                below = HBox(parse(below_s, size * SCRIPT_SCALE)) if below_s is not None else None
                items.append(XArrowBox(above, below, size))
                continue
            if name in ("varliminf", "varlimsup"):
                items.append(LimitBox(size, "bottom" if name == "varliminf" else "top"))
                continue
            if name in ("dot", "ddot"):
                inner_s, i = _group(latex, i)
                items.append(AccentBox(HBox(parse(inner_s, size)),
                                       "˙" if name == "dot" else "¨", size))
                continue
            if name == "tag":
                body, i = _group(latex, i)
                body = re.sub(r"\\([A-Za-z]+)", lambda mm: command_text(mm.group(1)), body)
                body = body.replace("{", "").replace("}", "").replace("$", "").strip()
                items.append(TagBox(body, size * 0.82))
                continue
            if name == "substack":
                inner_s, i = _group(latex, i)
                items.append(_env_box("matrix", inner_s, "", size * 0.82))
                continue
            if name == "left":
                left, inner_start = _read_delimiter(latex, i)
                right_pos = _find_right(latex, inner_start)
                if right_pos >= 0:
                    inner_s = latex[inner_start:right_pos]
                    right, i = _read_delimiter(latex, right_pos + len("\\right"))
                    items.append(DelimitedBox(HBox(parse(inner_s, size)),
                                              "" if left == "." else left,
                                              "" if right == "." else right, size))
                else:
                    i = inner_start
                continue
            if name == "right":
                _, i = _read_delimiter(latex, i)
                continue
            if name == "middle":
                delim, i = _read_delimiter(latex, i)
                if delim:
                    items.append(_text_box(delim, size))
                continue
            if name in BIG_DELIMS:
                continue
            if name in ("displaystyle", "scriptstyle", "limits"):
                continue
            if name in ("quad", "qquad"):
                sym = SYMS[name]
            elif name in SYMS:
                sym = SYMS[name]
            elif name in GREEK:
                sym = GREEK[name]
            elif len(name) == 1:
                sym = name
            else:
                warn_unknown_command(name)
                continue
            if sym:
                # x\sin、2\ln 这类：LaTeX 自带间距，这里补一个细空格，否则挤成 "xsin"
                if name in FUNCS and items:
                    prev = items[-1]
                    tail = prev.text if isinstance(prev, TextBox) else ""
                    if tail and (tail[-1].isalnum() or tail[-1] in ")]"):
                        items.append(SpaceBox(size * 0.16, size))
                items.append(_text_box(sym, size))
            continue
        if ch in "^_":
            i += 1
            arg, i = _group(latex, i)
            sub_box = HBox(parse(arg, size * SCRIPT_SCALE))
            # 作用在前一个原子上
            if (items and isinstance(items[-1], TextBox)
                    and not items[-1].text.strip()):
                items.pop()
            if items:
                last = items.pop()
                if isinstance(last, TextBox) and len(last.text) > 1:
                    keep, tail = last.text[:-1], last.text[-1:]
                    items.append(_text_box(keep, size))
                    last = _text_box(tail, size)
                if isinstance(last, ScriptBox):
                    if ch == "^":
                        last.sup = sub_box
                    else:
                        last.sub = sub_box
                    last._relayout()
                    items.append(last)
                elif isinstance(last, LimitsStackBox):
                    if ch == "^":
                        last.sup = sub_box
                    else:
                        last.sub = sub_box
                    last._relayout()
                    items.append(last)
                elif isinstance(last, OperatorNameBox):
                    items.append(LimitsStackBox(
                        last,
                        sub_box if ch == "^" else None,
                        sub_box if ch == "_" else None,
                        size
                    ))
                else:
                    items.append(ScriptBox(last, sub_box if ch == "^" else None,
                                           sub_box if ch == "_" else None, size))
            else:
                base = SpaceBox(0, size)
                items.append(ScriptBox(base, sub_box if ch == "^" else None,
                                       sub_box if ch == "_" else None, size))
            continue
        # 普通字符：成段收取，遇到特殊符号停
        j = i
        while j < n and latex[j] not in "\\{}^_$":
            j += 1
        chunk = latex[i:j]
        i = j
        if chunk:
            # y''、y' 要用真正的撇号字符：直接写半角 ' 会被渲染成引号
            chunk = chunk.replace("''", "\u2033").replace("'", "\u2032")
            items.append(_text_box(chunk, size))
    return _pad_script_tails(items, size)


def has_unsupported(latex):
    """只把当前没有矢量实现的表格横线交回纯文本兜底。"""
    return bool(re.search(r"\\(?:hline|cline)\b", latex or ""))


def font_name_for(ch):
    """这一字符该用哪个字体（宋体没有的符号走回退字体）。"""
    return _font(ch)[0]


def char_width(ch, size):
    name, f = _font(ch)
    return f.text_length(ch, size) if f is not None else size * 0.5
