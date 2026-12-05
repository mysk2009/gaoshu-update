# -*- coding: utf-8 -*-
"""扫描件的公式风险判定。

扫描件靠 OCR/视觉模型转录，二维公式容易塌成一串字符（分式丢分数线、上标变普通数字）。
这里只做一件事：判断一段文本里还残留多少"公式痕迹"，用来给审核队列标红、拦住一键通过。
不做修复——修复交给本地规则和 AI。
"""
import re

# 出现这些记号，说明这段文字带着公式结构（不管是 LaTeX 还是 OCR 残渣）
FORMULA_MARKS = (
    "\\frac", "\\sqrt", "\\int", "\\sum", "\\prod", "\\lim", "\\alpha", "\\beta",
    "\\theta", "\\pi", "\\infty", "\\cdot", "\\times", "\\partial", "\\pm",
    "^", "_", "√", "∫", "∑", "∏", "≤", "≥", "≠", "≈", "±", "∞", "θ", "π",
    "\\", "{", "}",
)

# 明显的"公式塌方"特征：跟在变量后面的裸数字（x2、cosx2）或缺失空格的分式
COLLAPSE_HINTS = (
    "1-", "lim x", "limx", "cosx", "sinx", "tanx", "lnx", "e x",
)


def formula_marks(text):
    """返回文本里命中的公式记号（去重、保持稳定顺序）。"""
    source = str(text or "")
    if not source.strip():
        return []
    hits = []
    for mark in FORMULA_MARKS:
        if mark in source and mark not in hits:
            hits.append(mark)
    return hits


def has_formula(text):
    return bool(formula_marks(text))


def looks_collapsed(text):
    """粗判：这段文本像是公式被 OCR 拆坏了（缺空格的分式/函数连写）。"""
    original = str(text or "")
    source = re.sub(r"\s+", "", original)
    if not source:
        return False
    for hint in ("limx", "cosx", "sinx", "tanx", "lnx"):
        if hint in source:
            return True
    if not has_formula(original):
        return False

    # 单个记号可能是正常编号；至少两个独立迹象才认定为公式塌方。
    signals = (
        bool(re.search(r"[A-Za-z]\d", source)),
        bool(re.search(r"∫\d", source)),
        bool(re.search(r"(?:xx|aa|bb)", source)),
        original.count("=") >= 3,
        bool(re.search(r"[A-Za-z]{2,}\d+", source)),
    )
    return sum(signals) >= 2


def question_risk(question):
    """给一道题判风险：题干、选项、解析里出现公式记号就算有风险。

    返回 {"formula_risk": bool, "marks": [...], "collapsed": bool}
    """
    question = question or {}
    parts = [question.get("stem"), question.get("answer")]
    options = question.get("options") or []
    if isinstance(options, (list, tuple)):
        parts.extend(options)
    solution = question.get("solution") or []
    if isinstance(solution, (list, tuple)):
        parts.extend(solution)
    elif isinstance(solution, str):
        parts.append(solution)

    marks = []
    collapsed = False
    for part in parts:
        text = str(part or "")
        for mark in formula_marks(text):
            if mark not in marks:
                marks.append(mark)
        if looks_collapsed(text):
            collapsed = True
    return {"formula_risk": bool(marks), "marks": marks, "collapsed": collapsed}
