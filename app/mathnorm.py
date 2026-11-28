# -*- coding: utf-8 -*-
"""把题库里的纯文本数学规范成可渲染的 KaTeX 行内公式。

转换只在数学片段内部进行；汉字和中文标点始终留在 ``$...$`` 外。生成结果
先用纯 Python 检查结构和已知命令；本机有 Node.js + KaTeX 时再做一次可选
的真实语法校验。校验问题只写入报告，不回退已经完成的转换。
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import re
import shutil
import subprocess
import threading
from collections import OrderedDict
from typing import Iterable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_KATEX_CACHE_LIMIT = 5000
_KATEX_CACHE: OrderedDict[str, str] = OrderedDict()
_KATEX_VALIDATION_LOCK = threading.Lock()
_NODE_PROCESS: subprocess.Popen[str] | None = None
_NODE_RESPONSES: queue.Queue[object] | None = None
_NODE_REQUEST_ID = 0
_NODE_EOF = object()
_KATEX_STATS = {
    "node_calls": 0,
    "formulas_requested": 0,
    "formulas_unique": 0,
    "formulas_sent": 0,
    "cache_hits": 0,
    "node_restarts": 0,
}
CHINESE_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
MATH_UNICODE = set("≠→≤≥∞±×÷∫Σ√·∘−–≈≠≡∈∉∀∃∂πθαβγδελμνρστφωΔΩΣ′″")
RELATION_OPERATORS = set("=<>+-*/^_|,;:")


def _suspicious_formula_probe(formula: str) -> str:
    """Mask LaTeX command names and text bodies before OCR-shape checks."""
    chars = list(str(formula or ""))
    for start, end in _text_argument_spans("".join(chars)):
        for index in range(start, end):
            chars[index] = " "
    probe = "".join(chars)
    return re.sub(
        r"\\[A-Za-z]+",
        lambda match: "#" * len(match.group(0)),
        probe,
    )


def suspicious_math_reason(text: str) -> str:
    """Return a human-readable hint when dollar formulas look OCR-flattened.

    This intentionally checks only ``$...$`` bodies. It is a soft signal for
    the preview status and must never reject otherwise importable content.
    """
    formulas, _error = _extract_formulas(str(text or ""))
    for formula in formulas:
        probe = _suspicious_formula_probe(formula)

        integral_flat = re.search(r"\\int\s*\d|∫\s*\d", formula)
        if integral_flat:
            return (
                "题干公式可能是 OCR 拍平的（积分号后直接跟数字 `%s`），"
                "建议用 AI 修公式" % integral_flat.group(0)
            )

        repeated = re.search(
            r"(?<![A-Za-z\\])([a-z])\1(?![A-Za-z])",
            probe,
        )
        if repeated:
            token = repeated.group(0)
            return "题干公式可能是 OCR 拍平的（出现 `%s`），建议用 AI 修公式" % token

        chars = list(probe)
        for start, end in _text_argument_spans(formula):
            for index in range(start, end):
                chars[index] = " "
        visible_probe = "".join(chars)

        for match in re.finditer(
            r"(?<![A-Za-z0-9\\^_])([A-Za-z])\s*(\d+)(?![A-Za-z0-9])",
            visible_probe,
        ):
            token = re.sub(r"\s+", " ", match.group(0))
            return "题干公式可能是 OCR 拍平的（出现 `%s`），建议用 AI 修公式" % token

        for match in re.finditer(
            r"(?<![A-Za-z0-9\\^_])(\d+)\s*([A-Za-z])(?![A-Za-z0-9])",
            visible_probe,
        ):
            digit, letter = match.group(1), match.group(2)
            # Keep common leading coefficients such as 2x in multi-part
            # formulas. OCR examples such as 1a and 2e still match.
            if not (
                len(digit) == 1
                and digit != "1"
                and letter != "e"
                and re.search(r"[+\-*/^_{}]", visible_probe)
            ):
                token = re.sub(r"\s+", " ", match.group(0))
                return (
                    "题干公式可能是 OCR 拍平的（出现 `%s`），建议用 AI 修公式"
                    % token
                )

        spaced_digit = re.search(
            r"(?<![A-Za-z0-9\\^_])([A-Za-z])\s+(\d+)(?![A-Za-z0-9])",
            visible_probe,
        )
        if spaced_digit:
            left = visible_probe[:spaced_digit.start()].rstrip()[-1:]
            right = visible_probe[spaced_digit.end():].lstrip()[:1]
            operators = RELATION_OPERATORS - {"=", ",", ";", ":"}
            if left not in operators and right not in operators:
                token = re.sub(r"\s+", " ", spaced_digit.group(0))
                return (
                    "题干公式可能是 OCR 拍平的（出现 `%s`），建议用 AI 修公式"
                    % token
                )

        for equals in re.finditer(r"=", visible_probe):
            left = visible_probe[:equals.start()].strip()
            right = visible_probe[equals.end():].strip()
            if not left or not right:
                continue
            operator_re = r"[+\-*/^_]"
            left_has_operator = bool(re.search(operator_re, left))
            right_has_operator = bool(re.search(operator_re, right))
            left_bare = bool(re.fullmatch(r"[A-Za-z0-9\s]+", left))
            right_bare = bool(re.fullmatch(r"[A-Za-z0-9\s]+", right))
            shorter = min(len(left), len(right))
            if (
                shorter < 4
                and left_has_operator != right_has_operator
                and (left_bare or right_bare)
            ):
                bare = right if right_bare else left
                # Lone variables/results are normal (x+1=2, x+y=z); the
                # flattened examples this rule targets contain mixed junk.
                if not re.fullmatch(r"[A-Za-z]|\d+", bare):
                    return (
                        "题干公式可能是 OCR 拍平的"
                        "（等号一边有运算符、另一边是裸字符），"
                        "建议用 AI 修公式"
                    )

        text_spans = _text_argument_spans(formula)
        for match in re.finditer(r"\\([A-Za-z]+)", formula):
            cursor = match.end()
            while cursor < len(formula) and formula[cursor].isspace():
                cursor += 1
            if cursor < len(formula) and formula[cursor] == "{":
                cursor += 1
                while cursor < len(formula) and formula[cursor].isspace():
                    cursor += 1
            if (
                cursor < len(formula)
                and CHINESE_RE.match(formula[cursor])
                and not _inside_spans(cursor, text_spans)
            ):
                return (
                    "题干公式可能是 OCR 拍平的（`\\%s` 后直接跟中文），"
                    "建议用 AI 修公式" % match.group(1)
                )

        single_chars = re.search(
            r"(?<![A-Za-z\\])(?:[A-Za-z]\s+){2,}[A-Za-z](?![A-Za-z])",
            visible_probe,
        )
        if single_chars:
            token = re.sub(r"\s+", " ", single_chars.group(0))
            return "题干公式可能是 OCR 拍平的（出现 `%s`），建议用 AI 修公式" % token
    return ""


MATH_SYMBOLS = {
    "≠": r"\neq",
    "→": r"\to",
    "≤": r"\leq",
    "≥": r"\geq",
    "∞": r"\infty",
    "±": r"\pm",
    "×": r"\times",
    "÷": r"\div",
    "∫": r"\int",
    "Σ": r"\sum",
    "·": r"\cdot",
    "∘": r"\circ",
    "−": "-",
    "–": "-",
    "≈": r"\approx",
    "≡": r"\equiv",
    "∈": r"\in",
    "∉": r"\notin",
    "∀": r"\forall",
    "∃": r"\exists",
    "∂": r"\partial",
    "π": r"\pi",
    "θ": r"\theta",
    "α": r"\alpha",
    "β": r"\beta",
    "γ": r"\gamma",
    "δ": r"\delta",
    "ε": r"\varepsilon",
    "λ": r"\lambda",
    "μ": r"\mu",
    "ν": r"\nu",
    "ρ": r"\rho",
    "σ": r"\sigma",
    "τ": r"\tau",
    "φ": r"\varphi",
    "ω": r"\omega",
    "Δ": r"\Delta",
    "Ω": r"\Omega",
    "′": "'",
    "″": "''",
    "~": r"\sim",
}

FUNCTION_NAMES = (
    "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
    "sin", "cos", "tan", "cot", "sec", "csc", "ln", "log",
)
FUNCTION_RE = re.compile(
    r"(?<!\\)\b(" + "|".join(FUNCTION_NAMES) + r")\b"
)
FUNCTION_END_RE = re.compile(
    r"(?<!\\)(\\(?:arcsin|arccos|arctan|sinh|cosh|tanh|sin|cos|tan|cot|sec|csc|ln|log))\s*$"
)
FUNCTION_COMMAND_RE = re.compile(
    r"\\(?:arcsin|arccos|arctan|sinh|cosh|tanh|sin|cos|tan|cot|sec|csc|ln|log)\b"
)

KATEX_COMMANDS = frozenset("""
above aleph alpha angle approx arccos arcsin arctan ast atop
bar begin beta bf big Big bigg Bigg biggl Biggr bigl bigr binom boldsymbol bot
boxed cfrac cdot cdots checkmark circ colon cong cos cosh cot csc cup cap
ddagger dagger ddots degree delta Delta dfrac div dots downarrow
ell emptyset end epsilon equiv eta exists exp
forall frac fbox
gamma Gamma ge geq gets
hat hbar hline hspace
in infty int imath jmath
lambda Lambda langle ldots le left leftarrow Leftarrow leq lim limits lfloor lnot llangle ln log
lor lvert
mapsto mathbf mathcal mathfrak mathit mathop mathrm mathsf mathtt max middle min mu
nabla ne neg neq newline ni notin
omega Omega operatorname over overbrace overline overset overrightarrow
parallel partial perp phi Phi pi Pi pm preceq prime prod propto psi Psi
qquad quad
rangle rceil Re rfloor rho right rightarrow Rightarrow rvert
sec setminus sigma Sigma sim simeq sin sinh space sqrt star subset subseteq supset supseteq sum
tan tanh tau text textcolor theta Theta times tilde to top triangle
underbrace underline underset uparrow varepsilon varkappa varphi varpi varrho varsigma vartheta vec
vee vert widehat widetilde wp xi Xi zeta
""".split())

KATEX_TOLERANT_COMMANDS = frozenset("""
displaystyle textstyle scriptstyle scriptscriptstyle
mathbb mathcal mathfrak mathbf mathrm mathit mathsf mathtt boldsymbol
oplus ominus otimes oslash odot mp pm limsup liminf deg arg det dim gcd
""".split())


def _is_math_char(char: str) -> bool:
    return (
        char.isascii() and (char.isalnum() or char in " \t\\^_=+-*/<>()[]{}|.,'~")
    ) or char in MATH_UNICODE


def _balanced(text: str, index: int, opener: str, closer: str) -> int:
    """Return the index after a balanced group, or -1 when it is incomplete."""
    if index >= len(text) or text[index] != opener:
        return -1
    depth = 1
    cursor = index + 1
    while cursor < len(text):
        if text[cursor] == "\\":
            cursor += 2
            continue
        if text[cursor] == opener:
            depth += 1
        elif text[cursor] == closer:
            depth -= 1
            if depth == 0:
                return cursor + 1
        cursor += 1
    return -1


def _balanced_backward(text: str, index: int, opener: str, closer: str) -> int:
    """Return the opening index of a balanced group ending at ``index``."""
    if index < 0 or text[index] != closer:
        return -1
    depth = 1
    cursor = index - 1
    while cursor >= 0:
        if text[cursor] == closer:
            depth += 1
        elif text[cursor] == opener:
            depth -= 1
            if depth == 0:
                return cursor
        cursor -= 1
    return -1


def _looks_like_math(value: str) -> bool:
    text = value.strip()
    if not text or CHINESE_RE.search(text) or text.startswith("$"):
        return False
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return False
    if re.fullmatch(r"[_.,;:]+", compact):
        return False
    if re.search(r"\\[A-Za-z]+", text):
        return True
    if any(char in MATH_UNICODE for char in text):
        return True
    if re.search(r"[=+\-*/^_<>]|(?<!\w)\d+(?:\.\d+)?", text):
        return True
    if FUNCTION_RE.search(text) or re.search(r"(?<!\\)\b(?:lim|log)\b", text):
        return True
    if re.fullmatch(r"[A-Za-z](?:'|′)?(?:\s*\([^)]*\))?", compact):
        return True
    if re.fullmatch(r"[A-Za-z]{1,3}", compact) and not re.fullmatch(
        r"(?:the|and|for|or|if|is|to|of|in|on|at|as|by)", compact, re.I
    ):
        return True
    return False


def _split_segments(text: str) -> list[dict]:
    """Split into protected dollar formulas and plain-text runs."""
    source = str(text or "")
    segments: list[dict] = []
    plain_start = 0
    cursor = 0

    def push_plain(end: int) -> None:
        nonlocal plain_start
        if end <= plain_start:
            return
        raw = source[plain_start:end]
        if raw:
            segments.append({"type": "plain", "value": raw})

    while cursor < len(source):
        if source[cursor] != "$":
            cursor += 1
            continue
        slashes = 0
        probe = cursor - 1
        while probe >= 0 and source[probe] == "\\":
            slashes += 1
            probe -= 1
        if slashes % 2:
            cursor += 1
            continue

        width = 2 if source[cursor:cursor + 2] == "$$" else 1
        closing = source.find("$" * width, cursor + width)
        if closing < 0:
            # Leave malformed delimiters intact so validation can fail safely.
            push_plain(len(source))
            plain_start = len(source)
            break
        push_plain(cursor)
        segments.append({
            "type": "formula",
            "value": source[cursor:closing + width],
        })
        cursor = closing + width
        plain_start = cursor
    push_plain(len(source))
    return segments


def _read_atom(text: str, index: int) -> int:
    """Read a command/group/identifier and return the first unread index."""
    cursor = index
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if cursor >= len(text):
        return cursor
    if text[cursor] == "\\":
        cursor += 1
        if cursor < len(text) and text[cursor].isalpha():
            while cursor < len(text) and text[cursor].isalpha():
                cursor += 1
        elif cursor < len(text):
            cursor += 1
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor < len(text) and text[cursor] == "{":
            end = _balanced(text, cursor, "{", "}")
            return end if end >= 0 else len(text)
        return cursor
    if text[cursor] in "({[":
        closer = {"(": ")", "{": "}", "[": "]"}[text[cursor]]
        end = _balanced(text, cursor, text[cursor], closer)
        return end if end >= 0 else cursor + 1
    if text[cursor].isalnum() or text[cursor] in ".'":
        while cursor < len(text) and (
            text[cursor].isalnum() or text[cursor] in ".'"
        ):
            cursor += 1
        return cursor
    return cursor + 1


def _wrap_scripts(text: str) -> str:
    output: list[str] = []
    cursor = 0
    while cursor < len(text):
        char = text[cursor]
        if char not in "^_" or (cursor > 0 and text[cursor - 1] == "\\"):
            output.append(char)
            cursor += 1
            continue
        probe = cursor + 1
        while probe < len(text) and text[probe].isspace():
            probe += 1
        if probe >= len(text):
            output.append(char)
            cursor += 1
            continue

        if text[probe] == "(":
            end = _balanced(text, probe, "(", ")")
            if end < 0:
                output.append(char)
                cursor += 1
                continue
            body = text[probe + 1:end - 1].strip()
            cursor = end
        elif text[probe] == "{":
            end = _balanced(text, probe, "{", "}")
            if end < 0:
                output.append(char)
                cursor += 1
                continue
            body = text[probe + 1:end - 1].strip()
            cursor = end
        else:
            start = probe
            if text[probe] in "+-" and probe + 1 < len(text):
                probe += 1
            if probe < len(text) and text[probe] == "\\":
                probe = _read_atom(text, probe)
            else:
                while probe < len(text) and (
                    text[probe].isalnum() or text[probe] in ".'"
                ):
                    probe += 1
            body = text[start:probe].strip()
            cursor = probe

        body = _wrap_scripts(body)
        output.append("%s{%s}" % (char, body))
    return "".join(output)


def _convert_roots(text: str) -> str:
    output: list[str] = []
    cursor = 0
    while cursor < len(text):
        if text[cursor] != "√":
            output.append(text[cursor])
            cursor += 1
            continue
        probe = cursor + 1
        while probe < len(text) and text[probe].isspace():
            probe += 1
        if probe < len(text) and text[probe] == "(":
            end = _balanced(text, probe, "(", ")")
            if end >= 0:
                body = text[probe + 1:end - 1].strip()
                output.append(r"\sqrt{%s}" % _convert_roots(body))
                cursor = end
                continue
        end = _read_atom(text, probe)
        if end <= probe:
            output.append(r"\sqrt{}")
            cursor += 1
            continue
        body = text[probe:end].strip()
        if body.startswith("{") and body.endswith("}"):
            body = body[1:-1]
        output.append(r"\sqrt{%s}" % _convert_roots(body))
        cursor = end
    return "".join(output)


def _convert_limits(text: str) -> str:
    patterns = (
        re.compile(r"(?<!\\)\blim\s*\(\s*([^()]+?)\s*\)"),
        re.compile(r"(?<!\\)\blim\s*_\s*\{\s*([^{}]+?)\s*\}"),
    )

    def replace_limit(match):
        body = match.group(1)
        if "→" not in body and r"\to" not in body:
            return match.group(0)
        return r"\lim_{%s}" % _relation_body(body)

    for pattern in patterns:
        text = pattern.sub(replace_limit, text)
    return text


def _relation_body(value: str) -> str:
    body = str(value or "").strip()
    body = body.replace("→", r"\to ")
    body = re.sub(r"\\to\s*", r"\\to ", body)
    return _wrap_scripts(body)


def _right_operand(text: str, index: int) -> tuple[str, int] | None:
    cursor = index
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    if cursor >= len(text):
        return None
    start = cursor
    if text[cursor] == "\\":
        end = _read_atom(text, cursor)
        if end <= cursor:
            return None
        cursor = end
        function = FUNCTION_COMMAND_RE.match(text, start)
        if function:
            argument_start = cursor
            while cursor < len(text) and text[cursor].isspace():
                cursor += 1
            argument_end = _read_atom(text, cursor)
            if argument_end > cursor:
                cursor = argument_end
            else:
                cursor = argument_start
        while cursor < len(text) and text[cursor] in "^_":
            script_end = _read_atom(text, cursor + 1)
            if script_end <= cursor + 1:
                break
            cursor = script_end
        return text[start:cursor].strip(), cursor
    if text[cursor] in "({[":
        closer = {"(": ")", "{": "}", "[": "]"}[text[cursor]]
        end = _balanced(text, cursor, text[cursor], closer)
        if end < 0:
            return None
        cursor = end
        while cursor < len(text) and text[cursor] in "^_":
            script_end = _read_atom(text, cursor + 1)
            if script_end <= cursor + 1:
                break
            cursor = script_end
        return text[start:cursor].strip(), cursor
    if text[cursor] in "+-":
        cursor += 1
    while cursor < len(text) and (
        text[cursor].isalnum() or text[cursor] in ".'{}"
    ):
        if text[cursor] == "{" and cursor > start:
            end = _balanced(text, cursor, "{", "}")
            if end < 0:
                break
            cursor = end
        else:
            cursor += 1
    while cursor < len(text) and text[cursor] in "^_":
        script_end = _read_atom(text, cursor + 1)
        if script_end <= cursor + 1:
            break
        cursor = script_end
    if cursor == start:
        return None
    return text[start:cursor].strip(), cursor


def _left_operand(text: str, index: int) -> tuple[str, int] | None:
    cursor = index - 1
    while cursor >= 0 and text[cursor].isspace():
        cursor -= 1
    if cursor < 0:
        return None
    end = cursor + 1

    if text[cursor] in ")}]":
        opener = {")": "(", "}": "{", "]": "["}[text[cursor]]
        start = _balanced_backward(text, cursor, opener, text[cursor])
        if start < 0:
            return None
        if opener == "{" and start > 0 and text[start - 1] in "^_":
            script_start = start - 1
            atom_start = script_start
            while atom_start > 0 and text[atom_start - 1].isspace():
                atom_start -= 1
            while atom_start > 0 and (
                text[atom_start - 1].isalnum() or text[atom_start - 1] in ".'"
            ):
                atom_start -= 1
            if atom_start > 0 and text[atom_start - 1] == "\\":
                atom_start -= 1
            start = atom_start
        elif opener == "{" and start > 0 and text[start - 1].isalpha():
            command_start = start - 1
            while command_start > 0 and (
                text[command_start - 1].isalpha() or text[command_start - 1] == "\\"
            ):
                command_start -= 1
            if text[command_start:start].startswith("\\"):
                start = command_start
    else:
        start = cursor
        while start > 0 and (
            text[start - 1].isalnum() or text[start - 1] in ".'"
        ):
            start -= 1

    # Include a leading coefficient/multiplicative atom, e.g. 2a^{3} or dx.
    while start > 0 and text[start - 1].isalnum():
        start -= 1

    # \sin x / x: the variable scan stops at x, then attach the function.
    before = text[:start].rstrip()
    function = FUNCTION_END_RE.search(before)
    if function:
        start = function.start()
    return text[start:end].strip(), start


def _convert_fractions(text: str) -> str:
    cursor = 0
    while True:
        slash = text.find("/", cursor)
        if slash < 0:
            return text
        if slash > 0 and text[slash - 1] == "\\":
            cursor = slash + 1
            continue
        left = _left_operand(text, slash)
        right = _right_operand(text, slash + 1)
        if not left or not right:
            cursor = slash + 1
            continue
        numerator, left_start = left
        denominator, right_end = right
        if not numerator or not denominator:
            cursor = slash + 1
            continue
        if numerator.startswith("(") and numerator.endswith(")"):
            numerator = numerator[1:-1].strip()
        if denominator.startswith("(") and denominator.endswith(")"):
            denominator = denominator[1:-1].strip()
        numerator = _convert_fractions(numerator)
        denominator = _convert_fractions(denominator)
        replacement = r"\frac{%s}{%s}" % (numerator, denominator)
        text = text[:left_start] + replacement + text[right_end:]
        cursor = left_start + len(replacement)


def _convert_expression(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return text
    text = re.sub(r"_{3,}", r"\\underline{\\hspace{2em}}", text)
    text = _convert_limits(text)
    text = re.sub(r"(?<!\\)\blim\b", r"\\lim", text)
    text = FUNCTION_RE.sub(lambda match: "\\" + match.group(1), text)
    text = _convert_roots(text)
    for symbol, command in MATH_SYMBOLS.items():
        if command.endswith(tuple("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")):
            command += " "
        text = text.replace(symbol, command)
    text = _wrap_scripts(text)
    text = _convert_fractions(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"\s+([)\]])", r"\1", text)
    text = re.sub(r"([(\[])\s+", r"\1", text)
    return text


def normalize_text(value: str, validate: bool = True) -> dict:
    """Convert one text field and optionally validate the converted result."""
    original = str(value or "")
    formulas, structural_error = _extract_formulas(original)
    formula = ""
    if not structural_error:
        for candidate in formulas:
            structural_error = _validate_formula(candidate)
            if structural_error:
                formula = candidate
                break
    if structural_error:
        return {
            "text": original,
            "changed": False,
            "ok": False,
            "error": structural_error,
            "formula": formula,
        }
    try:
        pieces: list[str] = []
        changed = False
        for segment in _split_segments(original):
            if segment["type"] == "formula":
                pieces.append(segment["value"])
                continue
            plain = segment["value"]
            output: list[str] = []
            cursor = 0
            while cursor < len(plain):
                if not _is_math_char(plain[cursor]):
                    output.append(plain[cursor])
                    cursor += 1
                    continue
                start = cursor
                last_math = cursor + 1
                while cursor < len(plain) and _is_math_char(plain[cursor]):
                    if not plain[cursor].isspace():
                        last_math = cursor + 1
                    cursor += 1
                candidate = plain[start:last_math]
                if _looks_like_math(candidate):
                    leading = candidate[:len(candidate) - len(candidate.lstrip())]
                    if leading:
                        output.append(leading)
                    candidate = candidate.lstrip()
                    converted = _convert_expression(candidate)
                    output.append("$%s$" % converted)
                    changed = changed or converted != candidate
                else:
                    output.append(candidate)
                if last_math < cursor:
                    output.append(plain[last_math:cursor])
            pieces.append("".join(output))
        converted_text = "".join(pieces)
    except Exception as exc:  # noqa: BLE001 - only conversion errors fall back
        return {
            "text": original,
            "changed": False,
            "ok": False,
            "error": "公式转换失败：%s" % exc,
        }

    if converted_text == original:
        changed = False
    result = {
        "text": converted_text,
        "changed": changed,
        "ok": True,
        "error": "",
    }
    if validate:
        error = validate_katex_texts([converted_text]).get(0, "")
        if error:
            result.update({"ok": False, "error": error})
    return result


def _formula_dollar_count(text: str) -> int:
    """Count unescaped formula delimiters, excluding plain-text amounts."""
    source = str(text or "")
    count = 0
    for index, char in enumerate(source):
        if char != "$":
            continue
        slashes = 0
        probe = index - 1
        while probe >= 0 and source[probe] == "\\":
            slashes += 1
            probe -= 1
        if slashes % 2:
            continue
        amount = re.match(r"^\$\d+(?:\.\d+)?", source[index:])
        if amount:
            previous = next(
                (char for char in reversed(source[:index]) if not char.isspace()),
                "",
            )
            following = source[index + amount.end():].lstrip()[:1]
            not_formula_end = not previous or not (
                previous in "}^_"
                or (previous.isascii() and previous.isalpha())
                or previous == ")"
            )
            amount_context = (
                not following
                or following in "。；！？，、）"
                or CHINESE_RE.match(following)
            )
            if not_formula_end and amount_context:
                continue
        count += 1
    return count


def _extract_formulas(text: str) -> tuple[list[str], str]:
    formulas: list[str] = []
    source = str(text or "")
    dollar_count = _formula_dollar_count(source)
    if dollar_count % 2:
        return formulas, "公式 $ 未配对（整段共 %d 个 $）" % dollar_count

    cursor = 0
    while cursor < len(source):
        if source[cursor] != "$":
            cursor += 1
            continue
        slashes = 0
        probe = cursor - 1
        while probe >= 0 and source[probe] == "\\":
            slashes += 1
            probe -= 1
        if slashes % 2:
            cursor += 1
            continue
        amount = re.match(r"^\$\d+(?:\.\d+)?", source[cursor:])
        if amount:
            previous = next(
                (char for char in reversed(source[:cursor]) if not char.isspace()),
                "",
            )
            following = source[cursor + amount.end():].lstrip()[:1]
            not_formula_end = not previous or not (
                previous in "}^_"
                or (previous.isascii() and previous.isalpha())
                or previous == ")"
            )
            amount_context = (
                not following
                or following in "。；！？，、）"
                or CHINESE_RE.match(following)
            )
            if not_formula_end and amount_context:
                cursor += amount.end()
                continue
        width = 2 if source[cursor:cursor + 2] == "$$" else 1
        closing = source.find("$" * width, cursor + width)
        if closing < 0:
            return formulas, "公式 $ 未配对（整段共 %d 个 $）" % dollar_count
        formulas.append(source[cursor + width:closing])
        cursor = closing + width
    return formulas, ""


def _text_argument_spans(formula: str) -> list[tuple[int, int]]:
    """Return body spans of ``\\text{...}`` arguments."""
    spans: list[tuple[int, int]] = []
    for match in re.finditer(r"\\([A-Za-z]+)", formula):
        if match.group(1) != "text":
            continue
        cursor = match.end()
        while cursor < len(formula) and formula[cursor].isspace():
            cursor += 1
        if cursor >= len(formula) or formula[cursor] != "{":
            continue
        end = _balanced(formula, cursor, "{", "}")
        if end >= 0:
            spans.append((cursor + 1, end - 1))
    return spans


def _inside_spans(index: int, spans: list[tuple[int, int]]) -> bool:
    for start, end in spans:
        if index < start:
            return False
        if start <= index < end:
            return True
    return False


def _script_argument_end(formula: str, start: int) -> int:
    """Return the end of one superscript/subscript argument."""
    cursor = start
    while cursor < len(formula) and formula[cursor].isspace():
        cursor += 1
    if cursor >= len(formula):
        return cursor
    if formula[cursor] == "{":
        end = _balanced(formula, cursor, "{", "}")
        return end if end >= 0 else len(formula)
    if formula[cursor] == "\\":
        end = _read_atom(formula, cursor)
        # A command such as \frac consumes more than its first braced group.
        while end > cursor:
            probe = end
            while probe < len(formula) and formula[probe].isspace():
                probe += 1
            if probe >= len(formula) or formula[probe] != "{":
                break
            group_end = _balanced(formula, probe, "{", "}")
            if group_end < 0:
                break
            end = group_end
        return end
    return cursor + 1


def _validate_formula(formula: str) -> str:
    """Validate one formula body with structure checks only.

    Command existence is deliberately left to the real KaTeX parser. A
    hand-maintained command whitelist rejects valid commands whenever KaTeX
    gains or already has syntax the list forgot.
    """
    text_spans = _text_argument_spans(formula)
    brace_depth = 0
    left_count = 0
    right_count = 0
    cursor = 0

    while cursor < len(formula):
        char = formula[cursor]
        if char == "\\":
            if cursor + 1 >= len(formula):
                return "公式末尾的 \\ 不完整"
            if formula[cursor + 1].isalpha():
                command_start = cursor + 1
                end = command_start
                while end < len(formula) and formula[end].isalpha():
                    end += 1
                command = formula[command_start:end]
                if command == "left":
                    left_count += 1
                elif command == "right":
                    if left_count <= right_count:
                        return "\\right 缺少对应的 \\left"
                    right_count += 1
                cursor = end
                continue
            cursor += 2
            continue

        if char == "{":
            brace_depth += 1
        elif char == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return "公式内 {} 不配平"
        elif CHINESE_RE.match(char) and not _inside_spans(cursor, text_spans):
            return "汉字被包进了公式"
        elif char in "^_" and not _inside_spans(cursor, text_spans):
            probe = cursor + 1
            while probe < len(formula) and formula[probe].isspace():
                probe += 1
            if probe >= len(formula) or formula[probe] in "^_}":
                return "上下标缺少内容"
            body_end = _script_argument_end(formula, probe)
            probe = body_end
            while probe < len(formula) and formula[probe].isspace():
                probe += 1
            if probe < len(formula) and formula[probe] == char:
                return "上下标重复叠加"
        cursor += 1

    if brace_depth:
        return "公式内 {} 不配平"
    if left_count != right_count:
        return "\\left / \\right 未成对"
    return ""


def _node_katex_enabled() -> bool:
    if os.environ.get("GS_NO_NODE") == "1":
        return False
    return bool(shutil.which("node")) and os.path.isdir(
        os.path.join(ROOT, "web", "node_modules", "katex")
    )


_NODE_KATEX_SCRIPT = r"""
const readline = require('readline');

(async () => {
  const { renderLatex } = await import('./web/src/lib/latex.js');
  const input = readline.createInterface({
    input: process.stdin,
    crlfDelay: Infinity,
  });
  for await (const line of input) {
    if (!line.trim()) continue;
    let request;
    try {
      request = JSON.parse(line);
      const formulas = Array.isArray(request.formulas) ? request.formulas : [];
      const errors = formulas.map(tex => {
        const rendered = renderLatex(String(tex), false);
        return rendered.ok
          ? ''
          : String(
            rendered.error && rendered.error.message
              || rendered.error
              || 'KaTeX 渲染失败'
          );
      });
      process.stdout.write(JSON.stringify({
        id: request.id,
        errors,
      }) + '\n');
    } catch (error) {
      process.stdout.write(JSON.stringify({
        id: request && request.id != null ? request.id : null,
        error: String(error && error.message || error),
      }) + '\n');
    }
  }
})().catch(error => {
  process.stderr.write(String(error && error.stack || error));
  process.exitCode = 1;
});
"""


def _pump_node_stdout(stream, responses: queue.Queue[object]) -> None:
    try:
        for line in stream:
            responses.put(line)
    finally:
        responses.put(_NODE_EOF)


def _stop_node_process() -> None:
    global _NODE_PROCESS, _NODE_RESPONSES
    process = _NODE_PROCESS
    _NODE_PROCESS = None
    _NODE_RESPONSES = None
    if process is None:
        return
    try:
        if process.poll() is None:
            process.kill()
    except Exception:  # noqa: BLE001 - process cleanup is best effort
        pass
    try:
        process.wait(timeout=2)
    except Exception:  # noqa: BLE001 - process cleanup is best effort
        pass


def _ensure_node_process() -> tuple[subprocess.Popen[str], queue.Queue[object]]:
    global _NODE_PROCESS, _NODE_RESPONSES
    if _NODE_PROCESS is not None and _NODE_PROCESS.poll() is None:
        if _NODE_RESPONSES is None:
            raise RuntimeError("KaTeX Node output queue is unavailable")
        return _NODE_PROCESS, _NODE_RESPONSES

    _stop_node_process()
    process = subprocess.Popen(
        ["node", "-e", _NODE_KATEX_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        bufsize=1,
        cwd=ROOT,
    )
    if process.stdin is None or process.stdout is None:
        _stop_node_process()
        raise RuntimeError("KaTeX Node stdio is unavailable")
    responses: queue.Queue[object] = queue.Queue()
    threading.Thread(
        target=_pump_node_stdout,
        args=(process.stdout, responses),
        name="katex-node-stdout",
        daemon=True,
    ).start()
    _NODE_PROCESS = process
    _NODE_RESPONSES = responses
    return process, responses


def _request_node_errors(formulas: list[str]) -> list[str] | None:
    """Ask the persistent Node process once, restarting it once on failure."""
    global _NODE_REQUEST_ID
    for attempt in range(2):
        try:
            process, responses = _ensure_node_process()
            _NODE_REQUEST_ID += 1
            request_id = _NODE_REQUEST_ID
            payload = json.dumps(
                {"id": request_id, "formulas": formulas},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            process.stdin.write(payload + "\n")
            process.stdin.flush()
            response = responses.get(timeout=15)
            if response is _NODE_EOF:
                raise RuntimeError("KaTeX Node process exited")
            parsed = json.loads(str(response))
            if parsed.get("id") != request_id or parsed.get("error"):
                raise RuntimeError("invalid KaTeX Node response")
            errors = parsed.get("errors")
            if not isinstance(errors, list) or len(errors) != len(formulas):
                raise RuntimeError("incomplete KaTeX Node response")
            return [str(item or "").strip() for item in errors]
        except Exception:  # noqa: BLE001 - Node.js is an optional enhancement
            _stop_node_process()
            if attempt == 0:
                _KATEX_STATS["node_restarts"] += 1
    return None


def _cache_get(formula: str) -> str | None:
    if formula not in _KATEX_CACHE:
        return None
    error = _KATEX_CACHE.pop(formula)
    _KATEX_CACHE[formula] = error
    return error


def _cache_put(formula: str, error: str) -> None:
    _KATEX_CACHE.pop(formula, None)
    _KATEX_CACHE[formula] = error
    while len(_KATEX_CACHE) > _KATEX_CACHE_LIMIT:
        _KATEX_CACHE.popitem(last=False)


def _validate_with_node_katex(formulas: list[str]) -> list[str]:
    """Return optional KaTeX errors, deduplicated and cached across requests."""
    if not formulas:
        return []
    values = [str(formula) for formula in formulas]
    with _KATEX_VALIDATION_LOCK:
        _KATEX_STATS["formulas_requested"] += len(values)
        unique = list(dict.fromkeys(values))
        _KATEX_STATS["formulas_unique"] += len(unique)
        errors_by_formula: dict[str, str] = {}
        missing: list[str] = []
        for formula in unique:
            cached = _cache_get(formula)
            if cached is None:
                missing.append(formula)
            else:
                errors_by_formula[formula] = cached
                _KATEX_STATS["cache_hits"] += 1

        if missing and _node_katex_enabled():
            _KATEX_STATS["node_calls"] += 1
            _KATEX_STATS["formulas_sent"] += len(missing)
            node_errors = _request_node_errors(missing)
            if node_errors is not None:
                for formula, error in zip(missing, node_errors):
                    errors_by_formula[formula] = error
                    _cache_put(formula, error)

        return [errors_by_formula.get(formula, "") for formula in values]


def _tolerant_commands_in_formula(formula: str) -> tuple[str, ...]:
    """Return tolerant commands in first-occurrence order."""
    seen = set()
    commands = []
    for match in re.finditer(r"\\([A-Za-z]+)", formula):
        command = match.group(1)
        if command in KATEX_TOLERANT_COMMANDS and command not in seen:
            seen.add(command)
            commands.append(command)
    return tuple(commands)


def _without_tolerant_commands(formula: str) -> str:
    """Replace tolerant commands with harmless equivalents for retry."""
    def replace(match: re.Match) -> str:
        command = match.group(1)
        if command not in KATEX_TOLERANT_COMMANDS:
            return match.group(0)
        if command in {"limsup", "liminf"}:
            return r"\lim"
        if command in {"deg", "arg", "det", "dim", "gcd"}:
            return r"\operatorname{%s}" % command
        return ""

    return re.sub(r"\\([A-Za-z]+)", replace, formula)


def _validation_issue(
    error: str,
    *,
    formula: str = "",
    warning: bool = False,
    tolerant_command: str = "",
) -> dict:
    return {
        "error": error,
        "formula": formula,
        "warning": warning,
        "tolerant_command": tolerant_command,
    }


def _validate_katex_issues(
    texts: Iterable[str],
    *,
    deep: bool = True,
) -> dict[int, list[dict]]:
    """Validate texts and retain field/formula context for reporting."""
    values = [str(value or "") for value in texts]
    extracted: list[list[str]] = []
    issues: dict[int, list[dict]] = {}
    for index, value in enumerate(values):
        formulas, error = _extract_formulas(value)
        if error:
            issues[index] = [_validation_issue(error)]
        extracted.append(formulas)
        if error:
            continue
        for formula in formulas:
            formula_error = _validate_formula(formula)
            if formula_error:
                issues[index] = [
                    _validation_issue(formula_error, formula=formula)
                ]
                break

    if not any(extracted) or not deep or not _node_katex_enabled():
        return issues

    flattened = [formula for formulas in extracted for formula in formulas]
    formula_errors = _validate_with_node_katex(flattened)
    offset = 0
    pending_tolerance = []
    for index, formulas in enumerate(extracted):
        field_errors = formula_errors[offset:offset + len(formulas)]
        offset += len(formulas)
        if index in issues:
            continue
        for formula, error in zip(formulas, field_errors):
            if not error:
                continue
            tolerant_commands = _tolerant_commands_in_formula(formula)
            if tolerant_commands:
                pending_tolerance.append((
                    index,
                    formula,
                    error,
                    tolerant_commands,
                ))
            else:
                issues[index] = [
                    _validation_issue(error, formula=formula)
                ]
            break

    if pending_tolerance:
        retry_formulas = [
            _without_tolerant_commands(formula)
            for _index, formula, _error, _commands in pending_tolerance
        ]
        retry_errors = _validate_with_node_katex(retry_formulas)
        for pending, retry_error in zip(pending_tolerance, retry_errors):
            index, formula, error, tolerant_commands = pending
            issues[index] = [_validation_issue(
                error,
                formula=formula,
                warning=not retry_error,
                tolerant_command=tolerant_commands[0] if not retry_error else "",
            )]
    return issues


def formula_validation_stats(*, reset: bool = False) -> dict[str, int]:
    """Return process-wide KaTeX validation counters for diagnostics/tests."""
    with _KATEX_VALIDATION_LOCK:
        result = dict(_KATEX_STATS)
        if reset:
            for key in _KATEX_STATS:
                _KATEX_STATS[key] = 0
        return result


def clear_formula_cache() -> None:
    """Clear the cross-request LRU; mainly useful for isolated tests."""
    with _KATEX_VALIDATION_LOCK:
        _KATEX_CACHE.clear()


atexit.register(_stop_node_process)


def validate_katex_texts(
    texts: Iterable[str],
    *,
    deep: bool = True,
) -> dict[int, str]:
    """Validate dollar formulas; ``deep=False`` skips the Node/KaTeX pass."""
    issues = _validate_katex_issues(texts, deep=deep)
    return {
        index: next((
            issue["error"]
            for issue in field_issues
            if not issue["warning"]
        ), "")
        for index, field_issues in issues.items()
        if any(not issue["warning"] for issue in field_issues)
    }


def _prepare_normalized_question(question: dict) -> dict:
    out = dict(question)
    current_original = {
        "stem": str(out.get("stem") or ""),
        "answer": str(out.get("answer") or ""),
        "solution": out.get("solution"),
    }
    import_original = out.get("_import_original")
    report_original = (
        import_original
        if isinstance(import_original, dict)
        else current_original
    )
    original_solution = out.get("solution")
    if isinstance(original_solution, (list, tuple)):
        solution_steps = [str(step or "") for step in original_solution]
    else:
        solution_steps = [str(original_solution or "")]
    solution_source = "\n".join(solution_steps)
    _whole_formulas, whole_solution_error = _extract_formulas(solution_source)
    step_has_unpaired_dollar = any(
        _extract_formulas(step)[1] for step in solution_steps
    )

    stem_result = normalize_text(out.get("stem") or "", validate=False)
    answer_result = normalize_text(out.get("answer") or "", validate=False)
    if whole_solution_error or step_has_unpaired_dollar:
        # The whole solution is the validation unit. A display-step boundary
        # may land inside a formula without making the source text invalid.
        step_results = [
            {
                "text": step,
                "changed": False,
                "ok": True,
                "error": "",
            }
            for step in solution_steps
        ]
    else:
        step_results = [
            normalize_text(step, validate=False) for step in solution_steps
        ]
    solution_changed = any(result["changed"] for result in step_results)
    solution_errors = [
        result["error"] for result in step_results if not result["ok"]
    ]
    all_texts = [
        stem_result["text"],
        answer_result["text"],
        "\n".join(result["text"] for result in step_results),
    ]

    solution_text: list[str] | str
    if isinstance(original_solution, (list, tuple)):
        solution_text = [result["text"] for result in step_results]
    else:
        solution_text = "\n".join(result["text"] for result in step_results)
    field_results = {
        "stem": stem_result,
        "answer": answer_result,
        "solution": {
            "text": solution_text,
            "changed": solution_changed,
            "ok": not solution_errors,
            "error": solution_errors[0] if solution_errors else "",
        },
    }
    return {
        "question": out,
        "original_solution": original_solution,
        "stem_result": stem_result,
        "answer_result": answer_result,
        "step_results": step_results,
        "solution_text": solution_text,
        "field_results": field_results,
        "all_texts": all_texts,
        "report_original": report_original,
    }


def _finish_normalized_question(
    question: dict,
    prepared: dict,
    issues: dict[int, list[dict]],
) -> tuple[dict, dict]:
    out = prepared["question"]
    stem_result = prepared["stem_result"]
    answer_result = prepared["answer_result"]
    step_results = prepared["step_results"]
    field_results = prepared["field_results"]
    warning_records = []
    for index, field_issues in issues.items():
        field = "stem" if index == 0 else "answer" if index == 1 else "solution"
        # Solutions are validated as one text. Step boundaries are display-only,
        # so a whole-solution error must not be mislabeled as "第 1 步".
        error_step = None
        original_value = prepared["report_original"].get(field)
        if field == "solution" and isinstance(original_value, (list, tuple)):
            if error_step is not None and error_step <= len(original_value):
                original_value = original_value[error_step - 1]
            else:
                original_value = "\n".join(str(step or "") for step in original_value)
        original_text = str(original_value or "")
        blocking = next(
            (issue for issue in field_issues if not issue["warning"]),
            None,
        )
        if blocking:
            update = {
                "ok": False,
                "error": blocking["error"],
                "formula": blocking.get("formula") or "",
                "original": original_text,
            }
            if error_step is not None and "error_step" not in field_results[field]:
                update["error_step"] = error_step
            field_results[field].update(update)
        field_warnings = [
            issue for issue in field_issues if issue["warning"]
        ]
        if field_warnings:
            messages = [
                issue["error"] for issue in field_warnings
            ]
            field_results[field].setdefault("warnings", []).extend(messages)
            for issue in field_warnings:
                warning_records.append({
                    "field": field,
                    "error_step": error_step,
                    "error": issue["error"],
                    "formula": issue.get("formula") or "",
                    "original": original_text,
                    "tolerant_command": issue.get("tolerant_command") or "",
                })

    # Validation errors are advisory. Keep the converted text; only a
    # conversion exception inside normalize_text falls back to its original.
    out["stem"] = stem_result["text"]
    out["answer"] = answer_result["text"]
    out["solution"] = prepared["solution_text"]

    report = {
        "changed": any(result["changed"] for result in field_results.values()),
        "ok": all(result["ok"] for result in field_results.values()),
        "fields": field_results,
        "warnings": warning_records,
        "original": prepared["report_original"],
        "converted": {
            "stem": stem_result["text"],
            "answer": answer_result["text"],
            "solution": [result["text"] for result in step_results],
        },
    }
    return out, report


def _validation_mode(validate: bool | str) -> str:
    if validate is False or validate is None:
        return "off"
    if validate == "fast":
        return "fast"
    return "deep"


def normalize_question(
    question: dict,
    validate: bool | str = True,
) -> tuple[dict, dict]:
    """Normalize one question.

    ``validate="fast"`` keeps all Python formula checks but skips the optional
    Node/KaTeX pass. Single-question callers keep the existing deep default.
    """
    prepared = _prepare_normalized_question(question)
    mode = _validation_mode(validate)
    issues = (
        _validate_katex_issues(prepared["all_texts"], deep=mode == "deep")
        if mode != "off"
        else {}
    )
    return _finish_normalized_question(question, prepared, issues)


def normalize_questions_bulk(
    questions: Iterable[dict],
    validate: bool | str = True,
) -> list[tuple[dict, dict]]:
    """Normalize many questions and deep-validate all formulas only once."""
    source = list(questions)
    prepared = [_prepare_normalized_question(question) for question in source]
    if not prepared:
        return []

    mode = _validation_mode(validate)
    text_counts = [len(item["all_texts"]) for item in prepared]
    all_texts = [
        text
        for item in prepared
        for text in item["all_texts"]
    ]
    all_issues = (
        _validate_katex_issues(all_texts, deep=mode == "deep")
        if mode != "off"
        else {}
    )

    results: list[tuple[dict, dict]] = []
    offset = 0
    for question, item, count in zip(source, prepared, text_counts):
        end = offset + count
        local_issues = {
            index - offset: errors
            for index, errors in all_issues.items()
            if offset <= index < end
        }
        results.append(_finish_normalized_question(question, item, local_issues))
        offset = end
    return results


def normalize_questions(questions: Iterable[dict]) -> list[tuple[dict, dict]]:
    return normalize_questions_bulk(questions, validate=True)
