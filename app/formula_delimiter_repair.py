# -*- coding: utf-8 -*-
"""Preview and revalidate formula-delimiter repairs without guessing math."""
import re

from app import import_csv, mathnorm


_INLINE_ESCAPED = re.compile(r"(?<!\\)\\\(([\s\S]*?)\\\)(?!\\)")
_INLINE_ESCAPED_IN_DOLLARS = re.compile(r"\\\(([\s\S]*?)\\\)")
_WHOLE_NESTED_WITH_PUNCTUATION = re.compile(
    r"^\\\(([\s\S]*?)\\\)([，,。；;：:])$"
)


def _repair_dollar_body(body):
    whole = _WHOLE_NESTED_WITH_PUNCTUATION.fullmatch(body)
    if whole:
        return whole.group(1), whole.group(2)
    return _INLINE_ESCAPED_IN_DOLLARS.sub(
        lambda match: match.group(1),
        body,
    ), ""


def repair_delimiters(value):
    """Convert ``\\(...\\)`` to dollar math and remove redundant nesting.

    Dollar-delimited formulas are otherwise byte-for-byte unchanged. Isolated
    escaped inline formulas become dollar formulas; escaped inline delimiters
    already inside a dollar formula are removed instead of adding another pair.
    """
    text = str(value or "")
    if "\\(" not in text:
        return text

    pieces = []
    cursor = 0
    for start, end in import_csv._formula_ranges(text):
        pieces.append(_INLINE_ESCAPED.sub(
            lambda match: "$%s$" % match.group(1),
            text[cursor:start],
        ))
        width = 2 if text[start:start + 2] == "$$" else 1
        opening = text[start:start + width]
        closing = text[end - width:end]
        body = text[start + width:end - width]
        repaired_body, trailing = _repair_dollar_body(body)
        pieces.append(opening + repaired_body + closing + trailing)
        cursor = end
    pieces.append(_INLINE_ESCAPED.sub(
        lambda match: "$%s$" % match.group(1),
        text[cursor:],
    ))
    return "".join(pieces)


def _repair_value(value):
    if isinstance(value, list):
        return [repair_delimiters(item) for item in value]
    return repair_delimiters(value)


def _field_texts(question):
    fields = [
        ("题干", "stem", question.get("stem") or ""),
        ("答案", "answer", question.get("answer") or ""),
    ]
    for index, step in enumerate(question.get("solution") or [], 1):
        fields.append(("解析第 %d 步" % index, "solution", step))
    for index, option in enumerate(question.get("options") or []):
        fields.append(("选项 %s" % chr(65 + index), "options", option))
    return fields


def _reason_text(error):
    text = re.sub(
        r"^KaTeX parse error:\s*",
        "",
        str(error or "").strip(),
        flags=re.I,
    )
    return text or "KaTeX 无法渲染"


def inspect_question(question):
    """Build a non-mutating repair preview for one question."""
    original = dict(question)
    repaired = dict(original)
    changes = []

    for field, label in (
        ("stem", "题干"),
        ("answer", "答案"),
        ("solution", "解析"),
        ("options", "选项"),
    ):
        before = original.get(field)
        after = _repair_value(before if before is not None else [])
        if after == (before if before is not None else []):
            continue
        repaired[field] = after
        if isinstance(before, list):
            for index, (old_value, new_value) in enumerate(
                zip(before or [], after or []),
                1,
            ):
                if old_value == new_value:
                    continue
                item_label = label
                if field == "solution":
                    item_label += "第 %d 步" % index
                elif field == "options":
                    item_label += " %s" % chr(64 + index)
                changes.append({
                    "field": field,
                    "index": index,
                    "label": item_label,
                    "before": str(old_value or ""),
                    "after": str(new_value or ""),
                })
        else:
            changes.append({
                "field": field,
                "index": None,
                "label": label,
                "before": str(before or ""),
                "after": str(after or ""),
            })

    reasons = []
    mixed = import_csv.mixed_formula_delimiter_warning(
        repaired.get("stem"),
        repaired.get("answer"),
        repaired.get("solution"),
        repaired.get("options"),
    )
    if mixed:
        reasons.append(mixed)

    fields = _field_texts(repaired)
    for label, _field, text in fields:
        source = str(text or "")
        if source.count("\\(") != source.count("\\)"):
            reasons.append("%s里的 \\(...\\) 定界符未成对" % label)

    texts = [text for _label, _field, text in fields]
    errors = mathnorm.validate_katex_texts(texts, deep=True)
    for index, error in sorted(errors.items()):
        if index >= len(fields):
            continue
        label = fields[index][0]
        reasons.append("%s：%s" % (label, _reason_text(error)))

    unique_reasons = list(dict.fromkeys(reason for reason in reasons if reason))
    renderable = not unique_reasons
    return {
        "id": original.get("id"),
        "updated_at": original.get("updated_at") or "",
        "proof_state_before": original.get("proof_state") or "",
        "proof_state_after": "rendered" if renderable else "rejected",
        "renderable": renderable,
        "content_changed": bool(changes),
        "state_changed": renderable and original.get("proof_state") != "rendered",
        "reason": "；".join(unique_reasons),
        "changes": changes,
        "question": repaired,
    }


def summarize(previews):
    items = [item for item in previews if isinstance(item, dict)]
    content_changed = sum(bool(item.get("content_changed")) for item in items)
    promotable = sum(bool(item.get("renderable")) for item in items)
    still_rejected = len(items) - promotable
    failure_reasons = {}
    for item in items:
        if item.get("renderable"):
            continue
        reason = str(item.get("reason") or "未知渲染错误")
        failure_reasons[reason] = failure_reasons.get(reason, 0) + 1
    return {
        "selected_count": len(items),
        "content_changed_count": content_changed,
        "promotable_count": promotable,
        "still_rejected_count": still_rejected,
        "failure_reasons": failure_reasons,
        "unchanged_text_count": len(items) - content_changed,
        "state_change_count": sum(bool(item.get("state_changed")) for item in items),
    }
