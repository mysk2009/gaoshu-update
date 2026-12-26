# -*- coding: utf-8 -*-
"""Library-only similar-question search.

The ranking is intentionally implemented with the standard library only:
TF-IDF over character bigrams is sufficient for this catalogue size and
avoids adding a search dependency.
"""
import math
import re
import unicodedata
from collections import Counter

from app import db


_MATH_RE = re.compile(r"\$[^$]*\$")
_SPACE_RE = re.compile(r"\s+")


def _normalise_stem(stem):
    """Preserve math text while removing punctuation outside ``$...$``."""
    text = str(stem or "")
    out = []
    cursor = 0
    for match in _MATH_RE.finditer(text):
        outside = text[cursor:match.start()]
        out.append("".join(
            char for char in outside
            if not unicodedata.category(char).startswith(("P", "S"))
        ))
        out.append(match.group(0)[1:-1])
        cursor = match.end()
    outside = text[cursor:]
    out.append("".join(
        char for char in outside
        if not unicodedata.category(char).startswith(("P", "S"))
    ))
    return _SPACE_RE.sub("", "".join(out)).casefold()


def _bigrams(text):
    value = _normalise_stem(text)
    if len(value) < 2:
        return Counter([value] if value else [])
    return Counter(value[index:index + 2] for index in range(len(value) - 1))


def _tfidf_vectors(texts):
    grams = [_bigrams(text) for text in texts]
    count = len(grams)
    document_frequency = Counter()
    for vector in grams:
        document_frequency.update(vector.keys())
    idf = {
        gram: math.log((1 + count) / (1 + frequency)) + 1
        for gram, frequency in document_frequency.items()
    }
    vectors = []
    for vector in grams:
        weighted = {gram: frequency * idf[gram] for gram, frequency in vector.items()}
        norm = math.sqrt(sum(weight * weight for weight in weighted.values()))
        vectors.append({
            gram: weight / norm for gram, weight in weighted.items()
        } if norm else {})
    return vectors


def _similarities(target_stem, candidates):
    texts = [target_stem] + [row["stem"] for row in candidates]
    vectors = _tfidf_vectors(texts)
    target = vectors[0]
    result = []
    for vector in vectors[1:]:
        common = target.keys() & vector.keys()
        result.append(sum(target[gram] * vector[gram] for gram in common))
    return result


def _tier(row, target, target_meta):
    if row["kp_main"] == target["kp_main"]:
        return 0, "same-kp"
    meta = db.kp_meta(row["kp_main"])
    if (meta.get("section") or target_meta.get("section")) and (
            meta.get("section") == target_meta.get("section")):
        return 1, "same-section"
    if (meta.get("chapter") or target_meta.get("chapter")) and (
            meta.get("chapter") == target_meta.get("chapter")):
        return 2, "same-chapter"
    return None, None


def find_similar(qid, limit=0):
    """同型题按两组给：一组同知识点、一组同小节，组内难度升序（调用方按 group 字段拆）。

    前端分两栏折叠展示，不再跳转，直接就地显示题干、点开看解析，所以这里带完整 stem。
    limit>0 时每组最多取这么多条（0 = 不限）。
    """
    target = db.get_visible_question(qid)
    if not target:
        return None
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit < 0:
        limit = 0
    target_meta = db.kp_meta(target.get("kp_main") or "")

    with db.conn() as connection:
        rows = connection.execute(
            "SELECT id,stem,kp_main,level,type FROM questions "
            "WHERE deleted_at IS NULL AND proof_state='rendered' "
            "AND kp_main IS NOT NULL AND kp_main<>'' "
            "AND " + db.solution_steps_present_sql() + " AND id<>?",
            (qid,),
        ).fetchall()

    same_kp_rows = []
    other_rows = []
    for row in rows:
        tier_rank, _tier_name = _tier(row, target, target_meta)
        if tier_rank is None:
            continue
        if tier_rank == 0:
            same_kp_rows.append(row)
        elif tier_rank == 1:
            # 只收同小节；同章的题不再进来（跨小节跟本题关系太松）
            other_rows.append(row)

    similarity_by_id = dict(zip(
        (row["id"] for row in same_kp_rows + other_rows),
        _similarities(target.get("stem") or "", same_kp_rows + other_rows),
    ))
    target_type = target.get("type") or ""
    target_level = int(target.get("level") or 0)

    def sort_rows(pool):
        return sorted(pool, key=lambda row: (
            int(row["level"] or 0),
            0 if row["type"] == target_type else 1,
            -similarity_by_id.get(row["id"], 0.0),
            row["id"],
        ))

    def pack(pool, tier_name):
        items = []
        for row in sort_rows(pool):
            items.append({
                "id": row["id"],
                "level": row["level"],
                "type": row["type"],
                "kp_main": row["kp_main"],
                "tier": tier_name,
                "score": round(similarity_by_id.get(row["id"], 0.0), 6),
                "stem": row["stem"],
            })
        return items[:limit] if limit > 0 else items

    same_kp_items = pack(same_kp_rows, "same-kp")
    other_items = pack(other_rows, "same-section")

    return {
        "groups": [
            {"key": "same-kp", "title": "同知识点", "items": same_kp_items},
            {"key": "others", "title": "同小节", "items": other_items},
        ],
        "counts": {"same-kp": len(same_kp_items), "others": len(other_items)},
        "target": {"id": qid, "kp_main": target.get("kp_main"), "level": target_level, "type": target_type},
    }
