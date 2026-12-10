# -*- coding: utf-8 -*-
"""推荐与诊断（规则层，零 Key 可跑）。

对外：
    update_mastery(m, results)          指数滑动的掌握度
    effective_mastery(m, days)          按天数衰减后的有效掌握度
    effective_mastery_map(user_id)      当前有效掌握度
    clamp_n(n)                          练习单题数 8–50
    predict_p(level_eff, mastery)       预测做对概率 0–1
    kp_gaps(user_id)                    知识点缺口
    build_candidates(user_id, want)     候选集（≥ max(20, 2*want)，上限 100）
    practice_plan(user_id, n)           候选集 + 练习单 + 缺口标记
    diagnostic_ids(user_id)             12 道诊断卷（同人同天同一套）
    profile_summary(user_id)            给 AI 的档案摘要（不喂原始作答记录）
    simulate_three_days(user_id)        验收用：三天推荐重合率
"""
import math
import random
import hashlib
from datetime import datetime, timedelta

from app import db

ALPHA = 0.2
PRIOR = 0.5

# 艾宾浩斯遗忘曲线：R(t) = exp(-t / S)，半衰期 N 满足 R(N) = 0.5，故 S = N / ln2。
# 1885 年原始实验（无意义音节）拟合出的半衰期只有 0.63 天左右，那是记音节的掉速；
# 数学知识比音节慢得多，所以默认半衰期按学科放宽（0.63 × 16 ≈ 10 天），
# 学生仍可在设置里按自己的复习节奏改成 1–365 天，改完立刻按新参数重算。
EBBINGHAUS_RAW_HALF_LIFE = 0.63
SUBJECT_SCALE = 15.9
DEFAULT_HALF_LIFE = round(EBBINGHAUS_RAW_HALF_LIFE * SUBJECT_SCALE, 1)
HALF_LIFE = DEFAULT_HALF_LIFE
LEVEL_BIAS = {"dont_know": -0.5, "misread": 0.0, "calc": 0.5}
FRESH_WEIGHT = {"calc": 0.20, "misread": 0.30}
ERROR_REASON = {
    "dont_know": "这类题上次标记为“不会”，先回炉做基础题",
    "calc": "方法你掌握了，这类题上次是算错，练手感",
    "misread": "这类题上次看错题意，换新题面练审题",
}


def update_mastery(mastery, results, alpha=ALPHA):
    """m' = m + α(r − m)。空列表原样返回（不许归零）。"""
    m = float(mastery)
    for r in results or []:
        m = m + alpha * (float(r) - m)
    return max(0.0, min(1.0, m))


def user_half_life_days(user_id):
    """读取用户半衰期；缺失、非整数或越界时回落到默认 10 天。"""
    if not user_id:
        return DEFAULT_HALF_LIFE
    raw = db.get_setting("half_life:%s" % user_id)
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HALF_LIFE
    return float(days) if 1 <= days <= 365 else DEFAULT_HALF_LIFE


def ebbinghaus_retention(days, half_life=None):
    """艾宾浩斯保持率 R(t) = exp(-t / S)，S = 半衰期 / ln2。

    S 是曲线的稳定性参数；半衰期 N 天时 R(N) = 0.5，与旧写法 0.5**(t/N) 数值等价，
    只是把系数换成标准形式，便于以后按间隔重复的思路调整 S。
    """
    n = float(half_life if half_life is not None else DEFAULT_HALF_LIFE)
    if n <= 0:
        n = DEFAULT_HALF_LIFE
    stability = n / math.log(2.0)
    return math.exp(-max(0.0, float(days)) / stability)


def effective_mastery(mastery, days, half_life=None):
    """按艾宾浩斯曲线衰减：高于 PRIOR 的向 PRIOR 回落，低于 PRIOR 的向 0 回落。"""
    if days is None:
        return PRIOR
    m = float(mastery)
    factor = ebbinghaus_retention(days, half_life)
    if m >= PRIOR:
        return PRIOR + (m - PRIOR) * factor
    return m * factor


def effective_mastery_map(user_id):
    """库中原掌握度按最近作答天数衰减；没有作答日期的知识点回落到 PRIOR。"""
    if not user_id:
        return {}
    raw = db.mastery_map(user_id)
    last_days = db.mastery_last_days(user_id)
    half_life = user_half_life_days(user_id)
    return {
        kp: effective_mastery(value, last_days.get(kp), half_life)
        for kp, value in raw.items()
    }


def clamp_n(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return 8
    if n < 8:
        return 8
    if n > 50:
        return 50
    return n


def predict_p(level_eff, mastery):
    """单调函数即可：难度越高越低，掌握度越高越高。"""
    try:
        le = float(level_eff)
    except (TypeError, ValueError):
        le = 3.0
    m = float(mastery if mastery is not None else 0.5)
    return 1.0 / (1.0 + math.exp(1.2 * (le - (0.5 + 4.0 * m))))


def _target_level(mastery, tag, error_kind, bank_min_level):
    """Blend mastery, gap/stretch and error bias, clamped to an available level."""
    target = 0.5 + 4.0 * float(mastery) + LEVEL_BIAS.get(error_kind, 0.0)
    if tag == "gap":
        target -= 0.5
    elif tag == "stretch":
        target += 0.5
    return max(float(bank_min_level), min(5.0, target))


def _recent_wrong(user_id):
    """{qid: 最近一次做错距今天数}"""
    out = {}
    if not user_id:
        return out
    today = datetime.now()
    for a in db.attempts_of(user_id, limit=2000):
        if a.get("result") != "wrong":
            continue
        try:
            d = datetime.strptime(a["created_at"][:10], "%Y-%m-%d")
        except Exception:
            continue
        days = (today - d).days
        qid = a["question_id"]
        if qid not in out or days < out[qid]:
            out[qid] = days
    return out


def _recent_right(user_id, within_days=2):
    """最近答对的题（仅降权，不再从候选池剔除）"""
    out = set()
    if not user_id:
        return out
    today = datetime.now()
    for a in db.attempts_of(user_id, limit=2000):
        if a.get("result") != "right":
            continue
        try:
            d = datetime.strptime(a["created_at"][:10], "%Y-%m-%d")
        except Exception:
            continue
        if (today - d).days <= within_days:
            out.add(a["question_id"])
    return out


def _recent_seen(user_id, within_days=2):
    out = set()
    if not user_id:
        return out
    today = datetime.now()
    for a in db.attempts_of(user_id, limit=2000):
        try:
            d = datetime.strptime(a["created_at"][:10], "%Y-%m-%d")
        except Exception:
            continue
        if (today - d).days <= within_days:
            out.add(a["question_id"])
    return out


def kp_gaps(user_id):
    """{kp: 缺口}；近期错题抬高缺口，已掌握知识点不被旧错题永久钉住。"""
    mastery = effective_mastery_map(user_id) if user_id else {}
    wrong_counts = db.wrong_kp_counts(user_id, within_days=30) if user_id else {}
    fresh_wrong_counts = db.wrong_kp_counts(user_id, within_days=7) if user_id else {}
    gaps = {}
    for kp in db.load_kps():
        m = mastery.get(kp, 0.5)
        gap = 1.0 - m
        wrong_count = wrong_counts.get(kp, 0)
        if wrong_count:
            # 第一次错题已由 (1-m) 表达；从第二次起才额外抬高缺口。
            gap = max(gap, min(1.0, 0.5 + 0.1 * max(0, wrong_count - 1)))
        if m >= 0.75 and not fresh_wrong_counts.get(kp):
            gap = min(gap, 1.0 - m)
        gaps[kp] = round(gap, 4)
    return gaps


def _dominant_error(profile):
    """返回唯一且占比 >=0.5 的主导错因；混合数据不偏置。"""
    if not profile:
        return None
    recent_total = int(profile.get("recent_total") or 0)
    if recent_total and int(profile.get("recent_right") or 0) > recent_total / 2.0:
        return None
    total = int(profile.get("total") or 0)
    if total <= 0:
        return None
    qualifying = [
        kind for kind in ("dont_know", "calc", "misread")
        if int(profile.get(kind) or 0) / float(total) >= 0.5
    ]
    if len(qualifying) != 1:
        return None
    return qualifying[0]


def _attempted_question_ids(user_id):
    if not user_id:
        return set()
    return {a["question_id"] for a in db.attempts_of(user_id, limit=2000)}


def _latest_results(user_id):
    """{qid: 最近一次作答结果}，与推荐历史使用相同的最近 2000 条窗口。"""
    out = {}
    if not user_id:
        return out
    for a in db.attempts_of(user_id, limit=2000):
        out.setdefault(a["question_id"], a.get("result"))
    return out


def _candidate_pool(user_id, want, exclude_ids=None, mastery_override=None, fresh_override=None,
                    day_seed=None, types=None, levels=None, source_kw=None, wide=False):
    want = clamp_n(want) if want is not None else 8
    has_filter = bool(types or levels or source_kw)
    pool_size = min(400, max(80, 6 * want)) if (has_filter or wide) else min(100, max(20, 2 * want))
    hidden = set(db.hidden_ids(user_id)) if user_id else set()
    exclude = set(exclude_ids or [])
    rows, page = [], 1
    while True:
        batch, total = db.list_questions(page=page, size=500, sort="level",
                                         user_id=user_id, include_hidden=False)
        rows.extend(batch)
        if not batch or len(rows) >= total:
            break
        page += 1
    if types:
        wanted = set(types)
        rows = [r for r in rows if r.get("type") in wanted]
    if levels:
        wanted_lv = {int(x) for x in levels}
        rows = [r for r in rows if int(r.get("level") or 0) in wanted_lv]
    if source_kw:
        rows = [r for r in rows if source_kw in str(r.get("source") or "")]
    if mastery_override is not None:
        mastery = dict(mastery_override)
    else:
        mastery = effective_mastery_map(user_id) if user_id else {}
    seed = day_seed or datetime.now().strftime("%Y-%m-%d")
    stable_seed = int(hashlib.sha256(str(seed).encode("utf-8")).hexdigest()[:16], 16)
    random.Random(stable_seed).shuffle(rows)
    wrong = _recent_wrong(user_id)
    attempted = _attempted_question_ids(user_id)
    latest_results = _latest_results(user_id)
    fresh_right = set(fresh_override) if fresh_override is not None else _recent_right(user_id)
    error_profiles = db.error_type_profile(user_id) if user_id else {}
    gaps = ({kp: round(1.0 - mastery.get(kp, 0.5), 4) for kp in db.load_kps()}
            if mastery_override is not None else (kp_gaps(user_id) if user_id else {}))
    bank_levels = []
    for q in rows:
        level = q.get("level_fit")
        if level is None:
            level = q.get("level", 2)
        try:
            bank_levels.append(float(level))
        except (TypeError, ValueError):
            continue
    bank_min_level = min(bank_levels) if bank_levels else 0.0

    scored = []
    for q in rows:
        qid = q["id"]
        if qid in hidden or qid in exclude:
            continue
        kp = q.get("kp_main") or ""
        m = mastery.get(kp, 0.5)
        m_up = 0.0
        for rel in q.get("kp_rel") or []:
            m_up = max(m_up, mastery.get(rel, 0.5))
        level_eff = q.get("level_fit")
        if level_eff is None:
            level_eff = q.get("level")
        if level_eff is None:
            level_eff = 2
        p = predict_p(level_eff, m)

        tag = "review"      # 默认：巩固（既不是缺口也不是拔高）
        boost = 0.0
        if kp and m >= 0.7:
            tag = "stretch"
        if qid in wrong and wrong[qid] <= 21:
            tag = "review"
            boost += 0.35 - 0.01 * wrong[qid]
        if m < 0.4 or (gaps.get(kp, 0.5) >= 0.6):
            tag = "gap"
            boost += 0.45 - m * 0.3
        error_kind = _dominant_error(error_profiles.get(kp))
        # 目标难度随掌握度上移：0→L0.5，0.5→L2.5，1.0→L4.5（L5 在掌握度高时可达）
        # 主导错因只平移目标难度，不让无错因数据的分支发生变化。
        target_level = _target_level(m, tag, error_kind, bank_min_level)
        dist = abs(level_eff - target_level)
        fit_bonus = max(0.0, 1.0 - dist / 2.5)
        # 同一天内稳定、隔天换一批：避免每天都推同一组题
        jitter = (int(hashlib.sha256((qid + str(seed)).encode("utf-8")).hexdigest()[:8], 16) % 7) * 0.045
        score = boost + 0.7 * fit_bonus + 0.15 * (1.0 - m) + jitter
        if qid in fresh_right:
            score -= 0.65  # 最近两天做对：降权，但仍保留在候选池
        if error_kind in FRESH_WEIGHT and qid not in attempted:
            score *= 1.0 + FRESH_WEIGHT[error_kind]
        if m_up and tag == "gap":
            score += 0.05
        item = {
            "id": qid,
            "kp": kp,
            "type": q.get("type"),
            "source": str(q.get("source") or "")[:60],
            "stem": str(q.get("stem") or "")[:80],
            "level": q.get("level"),
            "level_fit": q.get("level_fit"),
            "p_correct": round(p, 3),
            "tag": tag,
            "score": round(score, 4),
        }
        if error_kind and (qid not in attempted or latest_results.get(qid) == "wrong"):
            item["reason"] = ERROR_REASON[error_kind]
        scored.append((score, item, error_kind))

    scored.sort(key=lambda x: (-x[0], x[1]["id"]))
    if wide:
        buckets = {}
        for row in scored:
            buckets.setdefault(int(row[1].get("level") or 0), []).append(row)
        per_level = max(4, pool_size // max(1, len(buckets)))
        picked = []
        for lv in sorted(buckets):
            picked.extend(buckets[lv][:per_level])
        if len(picked) < pool_size:
            taken = {id(row[1]) for row in picked}
            for row in scored:
                if id(row[1]) in taken:
                    continue
                picked.append(row)
                if len(picked) >= pool_size:
                    break
    else:
        picked = scored[:pool_size]
    out = []
    for rank_score, c, error_kind in picked:
        c["_rank_score"] = rank_score
        if error_kind:
            c["_error_kind"] = error_kind
        c.pop("score", None)
        out.append(c)
    return out, len(scored)


def build_candidates(user_id, want=8, mastery_override=None, fresh_override=None, day_seed=None):
    """返回候选集；题库不足时按实际返回（不报错、不重复）。"""
    cands, _ = _candidate_pool(user_id, want, mastery_override=mastery_override,
                              fresh_override=fresh_override, day_seed=day_seed)
    for c in cands:
        c.pop("_rank_score", None)
        c.pop("_error_kind", None)
    return cands


def practice_plan(user_id, n=8, types=None, levels=None, source_kw=None, order=""):
    """练习单：从候选集里按 tag 配比挑 n 道（gap 优先，其次 review，最后 stretch）。"""
    n = clamp_n(n)
    cands, total = _candidate_pool(user_id, n, types=types, levels=levels, source_kw=source_kw,
                                   wide=(order == "asc"))
    seen = _recent_seen(user_id)
    tag_order = {"gap": 0, "review": 1, "stretch": 2}
    ranked = sorted(
        cands,
        key=lambda c: (
            tag_order.get(c["tag"], 3),
            -c.get("_rank_score", 0.0) if c.get("_error_kind")
            else abs(c["p_correct"] - 0.7) + (0.25 if c["id"] in seen else 0.0),
        ),
    )
    if order == "asc":
        buckets = {}
        for c in ranked:
            buckets.setdefault(int(c.get("level") or 0), []).append(c)
        picked = []
        level_keys = sorted(buckets)
        while len(picked) < n and level_keys:
            progressed = False
            for lv in level_keys:
                bucket = buckets.get(lv) or []
                if not bucket:
                    continue
                picked.append(bucket.pop(0))
                progressed = True
                if len(picked) >= n:
                    break
            if not progressed:
                break
        picked.sort(key=lambda c: int(c.get("level") or 0))
    else:
        picked = ranked[:n]
    for c in cands:
        c.pop("_rank_score", None)
        c.pop("_error_kind", None)
    shortfall = len(picked) < n
    return {
        "n": n,
        "candidates": cands,
        "practice": picked,
        "shortfall": shortfall,
        "available": len(picked),
        "mode": "rules",
        "fallback": True,
        "filters": {"types": types or [], "levels": levels or [], "source_kw": source_kw or "", "order": order},
    }


def diagnostic_ids(user_id):
    """固定 12 道，覆盖尽量多的主知识点、难度 L1–L3；同人同天同一套。"""
    if not user_id:
        key = "anon-" + str(random.random())
        saved = None
    else:
        key = str(user_id)
        saved = db.get_diag(key)
    if saved:
        rows = [db.get_visible_question(i) for i in saved]
        if all(rows):
            return rows
    pool = db.list_questions(page=1, size=500, sort="level",
                             level_min=1, level_max=3, user_id=user_id)[0]
    by_kp = {}
    for q in pool:
        by_kp.setdefault(q.get("kp_main") or "", []).append(q)
    rnd = random.Random("diag-" + key + "-" + datetime.now().strftime("%Y-%m-%d"))
    kps = list(by_kp.keys())
    rnd.shuffle(kps)
    picked = []
    for kp in kps:
        if len(picked) >= 12:
            break
        picked.append(rnd.choice(by_kp[kp]))
    if len(picked) < 12:
        rest = [q for q in pool if q not in picked]
        rnd.shuffle(rest)
        picked += rest[:12 - len(picked)]
    ids = [q["id"] for q in picked][:12]
    if user_id:
        db.save_diag(key, ids)
    return [q for q in (db.get_visible_question(i) for i in ids) if q]


def apply_diagnostic(user_id, answers):
    """诊断提交：把本轮结果累积到当前掌握度，不能整条覆盖。"""
    out = []
    grouped = {}
    for a in answers or []:
        q = db.get_visible_question(a.get("question_id"))
        if not q:
            continue
        kp = q.get("kp_main")
        if not kp:
            continue
        result = "right" if a.get("result") == "right" else "wrong"
        grouped.setdefault(kp, []).append(1 if result == "right" else 0)
        db.add_attempt(
            user_id,
            q["id"],
            result,
            error_type="none" if result == "right" else "dont_know",
            seconds=0,
            source="diagnostic",
            update_learning=False,
        )
    for kp, results in grouped.items():
        current = db.get_mastery(user_id, kp)
        m = update_mastery(0.5 if current is None else current, results)
        db.set_mastery(user_id, kp, m)
        out.append({"kp": kp, "mastery": round(m, 4)})
    return out


def profile_summary(user_id):
    """给 AI 的结构化摘要（不喂原始作答记录）。"""
    p = db.profile(user_id)
    user = db.get_user(user_id) if user_id else None
    errors = {}
    for a in db.attempts_of(user_id, limit=200) if user_id else []:
        if a.get("result") != "wrong":
            continue
        q = db.get_visible_question(a["question_id"])
        kp = (q or {}).get("kp_main") or "未知"
        errors[(kp, a.get("error_type") or "none")] = errors.get((kp, a.get("error_type") or "none"), 0) + 1
    recent = [{"kp": k, "error_type": t, "cnt": c} for (k, t), c in
              sorted(errors.items(), key=lambda x: -x[1])[:5]]
    return {
        "user": (user or {}).get("nickname") or "同学",
        "topics": [{"kp": t["kp"], "mastery": t["mastery"], "attempts": t["attempts"],
                    "wrong": t["wrong"]} for t in p["topics"][:12]],
        "recent_errors": recent,
        "questions_asked": [],
        "n_done": p["overall"]["done"],
        "overall": p["overall"],
        "by_level": p["by_level"],
    }


def simulate_three_days(user_id="mock01"):
    """验收用：造三天作答记录，算第二三天推荐与前一天的重合率。不写库。"""
    mastery = dict(db.mastery_map(user_id)) if user_id else {}
    done_right = set()   # 模拟里“最近做过”的题（对错都算）
    prev = [c["id"] for c in build_candidates(user_id, want=20, mastery_override=mastery,
                                              fresh_override=done_right, day_seed="sim-day1")[:20]]
    overlaps = []
    for day in range(2):
        for qid in prev:
            q = db.get_question(qid)
            if not q:
                continue
            kp = q.get("kp_main")
            if not kp:
                continue
            le = q.get("level_fit")
            if le is None:
                le = q.get("level")
            if le is None:
                le = 2
            p = predict_p(le, mastery.get(kp, 0.5))
            r = 1 if p > 0.55 else 0
            mastery[kp] = update_mastery(mastery.get(kp, 0.5), [r])
            done_right.add(qid)
        cands = build_candidates(user_id, want=20, mastery_override=mastery,
                                fresh_override=done_right, day_seed="sim-day%d" % (day + 2))
        cur = [c["id"] for c in cands[:20]]
        if prev and cur:
            overlaps.append(len(set(cur) & set(prev)) / float(len(prev)))
        prev = cur
    rate = sum(overlaps) / len(overlaps) if overlaps else 0.0
    return {"repeat_rate": round(rate, 3), "days": len(overlaps) + 1}
