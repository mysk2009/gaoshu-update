# -*- coding: utf-8 -*-
"""数据访问层 —— 全项目唯一碰 SQL 的地方。

上层（routes / recommend / ai / export）只调用本文件暴露的函数，不写 SQL，
因此换库（PostgreSQL、学校已有系统、队友的正式题库）只改这一个文件。

对外接口（稳定，不许改名）：
    init_db()                     建表
    load_kps() / kp_meta(kp)      知识点枚举（文件是唯一源，不进库双写）
    list_questions(**filters)     题库列表（不含 solution）
    get_question(qid)             单题（含 solution）
    count_questions(**filters)    计数
    topics()                      章节树/知识点/来源/题型/六档直方图
    insert_question(d)            新建一题（手工录入 / 导入都用它）
    upsert_question(d)            幂等写入（按 id）
    update_question(qid, patch)   改题 + 写 edit_log
    offline_question(qid)         下架
    add_attempt(...)              作答回填（同时更新 kp_stats / mastery）
    get_mastery / set_mastery / mastery_map / mastery_last_days
    error_type_profile(user_id)          错因分布（每知识点最近 8 条）
    profile(user_id)              档案
    hide_question / unhide_question / hidden_questions / hidden_ids
    add_kp_report / queue_reports
    users: create_user / find_user / set_class / get_user
    classes: create_class / list_classes / class_impact / delete_class / class_students
    diag: save_diag / get_diag / diagnostic_submission_exists
          claim_diagnostic_submission / mark_diagnostic_submitted
"""
import os
import re
import json
import sqlite3
import hashlib
import secrets
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta

import requests

from app.paths import DATA_DIR, RES_DIR, ensure_runtime_files  # noqa: E402

BASE_DIR = RES_DIR
ensure_runtime_files()
KP_PATH = os.path.join(DATA_DIR, "knowledge_points.json")
DB_PATH = os.environ.get("DB_PATH") or os.path.join(DATA_DIR, "questions.db")
LEADERBOARD_CLOUD_URL = (
    os.environ.get("LEADERBOARD_CLOUD_URL")
    or "https://gaoshu-cloud.onrender.com/api/leaderboard"
)

LEVELS = 6
KINDS = ("single", "blank", "calc", "proof")
STATES = ("pending", "proofed", "rendered", "offline", "rejected")
SOURCE_GROUPS = (
    ("kaoyan", "考研真题（1987–2026）"),
    ("contest", "竞赛真题（第 9–16 届）"),
)
OTHER_SOURCE_GROUP = ("other", "其他来源")
IMPORT_PREVIEW_RETENTION_SECONDS = 24 * 60 * 60

_kp_cache = None
_kp_cache_mtime = None


# ----------------------------------------------------------------- 基础设施
def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _next_question_updated_at(c):
    """Return a question timestamp that is newer than every stored timestamp.

    The qbank polling fingerprint is MAX(updated_at), so second-resolution
    timestamps can hide a second edit made in the same second or an edit made
    when another row already has the current second as its maximum.
    """
    candidate = datetime.now()
    latest = c.execute(
        "SELECT MAX(REPLACE(updated_at, 'T', ' ')) FROM questions"
    ).fetchone()[0]
    if latest:
        try:
            stored = datetime.fromisoformat(
                str(latest).replace("Z", "+00:00")
            )
            if stored.tzinfo is not None:
                stored = stored.astimezone().replace(tzinfo=None)
            if candidate <= stored:
                candidate = stored + timedelta(microseconds=1)
        except (TypeError, ValueError):
            # All timestamps written by this module are parseable. If an old
            # hand-edited value is not, the current high-resolution value still
            # keeps ordinary edits moving forward.
            pass
    return candidate.strftime("%Y-%m-%d %H:%M:%S.%f")


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def preview_text(stem, limit=84):
    """Turn a LaTeX-bearing question stem into a compact plain-text preview."""
    text = str(stem or "")

    def _group(source, pos):
        """Read one balanced {...} group, returning (content, next_pos)."""
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if pos >= len(source) or source[pos] != "{":
            return None, pos
        start = pos + 1
        depth = 1
        pos += 1
        while pos < len(source):
            if source[pos] == "{":
                depth += 1
            elif source[pos] == "}":
                depth -= 1
                if depth == 0:
                    return source[start:pos], pos + 1
            pos += 1
        return source[start:], pos

    def _atom(source, pos):
        """Read a braced group, a command, or one plain character."""
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if pos >= len(source):
            return None, pos
        if source[pos] == "{":
            return _group(source, pos)
        if source[pos] == "\\":
            start = pos
            pos += 1
            if pos < len(source) and source[pos].isalpha():
                while pos < len(source) and source[pos].isalpha():
                    pos += 1
            elif pos < len(source):
                pos += 1
            return source[start:pos], pos
        return source[pos], pos + 1

    def _bracket(source, pos):
        while pos < len(source) and source[pos].isspace():
            pos += 1
        if pos >= len(source) or source[pos] != "[":
            return None, pos
        end = source.find("]", pos + 1)
        if end < 0:
            return None, pos
        return source[pos + 1:end], end + 1

    fraction_names = {"frac", "dfrac", "tfrac"}
    wrapper_names = {
        "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "text",
        "textrm", "textbf", "textit", "mathbb", "mathcal",
        "operatorname", "boxed", "overline", "underline",
    }
    ignored_names = {
        "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
        "limits", "nolimits", "left", "right", "middle",
        "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr",
        "biggl", "biggr", "Biggl", "Biggr", "hline",
    }

    def _needs_parentheses(value):
        depth = 0
        for pos, char in enumerate(value):
            if char in "({":
                depth += 1
            elif char in ")}":
                depth = max(0, depth - 1)
            elif depth == 0 and char in "+-/=<>":
                if char == "-" and pos == 0:
                    continue
                return True
        return False

    def _expand_structures(source):
        """Expand fractions, roots and wrappers without regex brace limits."""
        out = []
        pos = 0
        while pos < len(source):
            if source[pos] != "\\":
                out.append(source[pos])
                pos += 1
                continue

            match = re.match(r"\\([A-Za-z]+)", source[pos:])
            if not match:
                out.append(source[pos])
                pos += 1
                continue

            name = match.group(1)
            after = pos + len(match.group(0))

            if name in fraction_names:
                numerator, next_pos = _atom(source, after)
                denominator, next_pos = _atom(source, next_pos)
                if numerator is not None and denominator is not None:
                    numerator = _expand_structures(numerator)
                    denominator = _expand_structures(denominator)
                    if _needs_parentheses(numerator):
                        numerator = "(" + numerator + ")"
                    if _needs_parentheses(denominator):
                        denominator = "(" + denominator + ")"
                    out.append(numerator + "/" + denominator)
                    pos = next_pos
                    continue

            if name == "sqrt":
                index, next_pos = _bracket(source, after)
                radicand, next_pos = _atom(source, next_pos)
                if radicand is not None:
                    prefix = ""
                    if index is not None:
                        index = _expand_structures(index).translate(str.maketrans(
                            "0123456789+-=()n",
                            "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ",
                        ))
                        prefix = index
                    radicand = _expand_structures(radicand)
                    if (re.search(r"[+\-/=<>]", radicand)
                            and not (radicand.startswith("(")
                                     and radicand.endswith(")"))):
                        radicand = "(" + radicand + ")"
                    out.append(prefix + "√" + radicand)
                    pos = next_pos
                    continue

            if name in wrapper_names:
                content, next_pos = _atom(source, after)
                if content is not None:
                    out.append(_expand_structures(content))
                    pos = next_pos
                else:
                    pos = after
                continue

            if name in ("begin", "end"):
                _, next_pos = _atom(source, after)
                pos = next_pos
                continue

            if name in ignored_names:
                pos = after
                continue

            # Keep a boundary when a later expansion removes adjacent braces.
            # Without it, \setminus\mathbb{Q} becomes \setminusQ and no
            # longer looks like the command \setminus.
            out.append(source[pos:after] + "\x00")
            pos = after
        return "".join(out)

    # Remove spacing and line-break commands before expanding structures.
    text = re.sub(r"\\(?:,|;|!)", "", text)
    text = re.sub(r"\\(?:quad|qquad)\b", "", text)
    text = re.sub(r"(?<!\\)\\\s+", "", text)
    text = text.replace("\\\\", "; ").replace("~", " ")
    text = _expand_structures(text)

    # Primes are common enough to deserve typographic characters. LaTeX and
    # the source data both use version sequences such as \prime \prime.
    text = re.sub(r"(?:\s*\\prime\s*){2,}", "″", text)
    text = re.sub(r"\\prime\b", "′", text)
    text = text.replace("''", "″").replace("'", "′")

    symbols = {
        "prime": "′", "infty": "∞", "to": "→", "rightarrow": "→",
        "longrightarrow": "→", "leftrightarrow": "↔",
        "Leftrightarrow": "⇔", "Rightarrow": "⇒",
        "le": "≤", "leq": "≤", "leqslant": "≤",
        "ge": "≥", "geq": "≥", "geqslant": "≥",
        "ne": "≠", "neq": "≠", "pm": "±", "mp": "∓",
        "cdot": "·", "times": "×", "div": "÷",
        "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
        "sum": "Σ", "prod": "∏", "sqrt": "√",
        "in": "∈", "notin": "∉", "ni": "∋",
        "subset": "⊂", "subseteq": "⊆", "supset": "⊃",
        "supseteq": "⊇", "cup": "∪", "cap": "∩",
        "setminus": "∖", "forall": "∀", "exists": "∃",
        "nexists": "∄", "partial": "∂", "nabla": "∇",
        "equiv": "≡", "approx": "≈", "sim": "∼",
        "cdots": "⋯", "dots": "…", "ldots": "…",
        "vdots": "⋮", "ddots": "⋱", "angle": "∠",
        "perp": "⊥", "parallel": "∥", "because": "∵",
        "therefore": "∴", "bullet": "•", "mid": "|",
        "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
        "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
        "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
        "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
        "omicron": "ο", "pi": "π", "varpi": "ϖ", "rho": "ρ",
        "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ",
        "upsilon": "υ", "phi": "φ", "varphi": "φ", "chi": "χ",
        "psi": "ψ", "omega": "ω",
        "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
        "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
        "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
        "frac": "", "dfrac": "", "tfrac": "", "mathrm": "",
        "mathbf": "", "text": "", "quad": "", "qquad": "",
    }

    # Resolve commands before scripts lose their braces. Otherwise a command
    # such as \infty in x_n\to\infty can merge with the following n.
    text = re.sub(
        r"\\([A-Za-z]+)",
        lambda match: symbols.get(match.group(1), match.group(1)),
        text,
    )
    text = re.sub(r"\\(.)", r"\1", text)

    def _strip_scripts(source):
        out = []
        pos = 0
        while pos < len(source):
            if source[pos] not in "^_":
                out.append(source[pos])
                pos += 1
                continue
            braced = False
            probe = pos + 1
            while probe < len(source) and source[probe].isspace():
                probe += 1
            if probe < len(source) and source[probe] == "{":
                braced = True
            content, next_pos = _atom(source, pos + 1)
            if content is not None:
                content = _strip_scripts(content)
                content = content.replace("\x00", "")
                content = re.sub(r"′\s*′", "″", content)
                if braced and len(re.sub(r"\s+", "", content)) > 1:
                    content = "(" + content + ")"
                out.append(content)
            pos = next_pos
        return "".join(out)

    text = _strip_scripts(text)
    text = text.replace("$", "").replace("^", "").replace("_", "")
    text = text.replace("{", "").replace("}", "")
    text = text.replace("&", "").replace("\\", "").replace("\x00", "")

    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"′\s*′", "″", text)
    text = re.sub(r"\s*([()\[\],;，；：:])\s*", r"\1", text)
    text = re.sub(
        r"\s*([=+\-*/<>≤≥≠→·×÷±∓∈∉⊂⊆⊃⊇∪∩∖′″])\s*",
        r"\1",
        text,
    )
    text = re.sub(
        r"(?<![A-Za-z])([A-Za-z])\s+([A-Za-z])(?![A-Za-z])",
        r"\1\2",
        text,
    )
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+", "", text)
    text = re.sub(r"\s+(?=[\u4e00-\u9fff])", "", text)
    text = text.strip()

    limit = max(0, int(limit))
    if len(text) > limit:
        if not limit:
            return ""
        text = text[:max(0, limit - 1)].rstrip()
        text = re.sub(r"\\[A-Za-z]*$", "", text).rstrip()
        text = text[:max(0, limit - 1)] + "…"
    return text


class DatabaseBusyError(RuntimeError):
    pass


class _RetryConnection(sqlite3.Connection):
    _DELAYS = (0.02, 0.06, 0.15)

    def _retry(self, operation):
        for attempt in range(len(self._DELAYS) + 1):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if "database is locked" not in str(exc).lower():
                    raise
                if attempt == len(self._DELAYS):
                    raise DatabaseBusyError("数据库正忙，请稍后重试") from exc
                time.sleep(self._DELAYS[attempt])

    def execute(self, *args, **kwargs):
        return self._retry(lambda: super(_RetryConnection, self).execute(*args, **kwargs))

    def executemany(self, *args, **kwargs):
        return self._retry(lambda: super(_RetryConnection, self).executemany(*args, **kwargs))

    def executescript(self, *args, **kwargs):
        return self._retry(lambda: super(_RetryConnection, self).executescript(*args, **kwargs))

    def commit(self):
        return self._retry(lambda: super(_RetryConnection, self).commit())


@contextmanager
def conn():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=0, factory=_RetryConnection)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA busy_timeout=0")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        yield c
        c.commit()
    finally:
        c.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id          TEXT PRIMARY KEY,
    stem        TEXT NOT NULL,
    options     TEXT NOT NULL DEFAULT '[]',
    answer      TEXT NOT NULL,
    solution    TEXT NOT NULL DEFAULT '[]',
    kp_main     TEXT,
    kp_rel      TEXT NOT NULL DEFAULT '[]',
    level       INTEGER NOT NULL,
    level_fit   REAL,
    type        TEXT NOT NULL DEFAULT 'calc',
    source      TEXT,
    exam_year   INTEGER,
    exam_type   TEXT,
    exam_org    TEXT,
    origin      TEXT NOT NULL DEFAULT 'official',
    origin_user INTEGER,
    proof_state TEXT NOT NULL DEFAULT 'rendered',
    deleted_at  TEXT,
    created_at  TEXT,
    updated_at  TEXT,
    stats       TEXT NOT NULL DEFAULT '{}',
    images      TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_q_kp    ON questions(kp_main);
CREATE INDEX IF NOT EXISTS ix_q_state ON questions(proof_state);
CREATE INDEX IF NOT EXISTS ix_q_level ON questions(level);

CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    nickname   TEXT UNIQUE NOT NULL,
    pwd_hash   TEXT NOT NULL,
    class_code TEXT,
    role       TEXT NOT NULL DEFAULT 'student',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS classes (
    code       TEXT PRIMARY KEY,
    teacher_id INTEGER,
    name       TEXT,
    expires_at TEXT,
    cloud_code TEXT,
    cloud_secret TEXT
);

CREATE TABLE IF NOT EXISTS roster (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  class_code TEXT NOT NULL,
  student_no TEXT NOT NULL,
  real_name  TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(class_code, student_no)
);

CREATE TABLE IF NOT EXISTS attempts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    question_id     TEXT NOT NULL,
    result          TEXT NOT NULL,
    error_type      TEXT,
    seconds         INTEGER DEFAULT 0,
    viewed_solution INTEGER DEFAULT 0,
    source          TEXT NOT NULL DEFAULT 'practice',
    created_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_a_user ON attempts(user_id);
CREATE INDEX IF NOT EXISTS ix_a_q    ON attempts(question_id);
CREATE INDEX IF NOT EXISTS ix_a_user_q_time
    ON attempts(user_id, question_id, created_at, id);
CREATE INDEX IF NOT EXISTS ix_a_created ON attempts(created_at);

CREATE TABLE IF NOT EXISTS leaderboard_daily (
    snapshot_date   TEXT NOT NULL,
    user_id         INTEGER NOT NULL,
    nickname        TEXT,
    done_count      INTEGER NOT NULL,
    correct_count   INTEGER NOT NULL,
    accuracy        REAL NOT NULL,
    weighted_score  REAL NOT NULL,
    rank            INTEGER NOT NULL,
    computed_at     TEXT NOT NULL,
    PRIMARY KEY (snapshot_date, user_id)
);
CREATE INDEX IF NOT EXISTS ix_leaderboard_daily_rank
    ON leaderboard_daily(snapshot_date, rank);

CREATE TABLE IF NOT EXISTS sync_devices (
  device_uuid TEXT PRIMARY KEY, class_code TEXT NOT NULL,
  nickname TEXT, attempts_count INTEGER DEFAULT 0,
  first_at TEXT, last_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_attempts (
  device_uuid TEXT NOT NULL, attempt_id TEXT NOT NULL,
  class_code TEXT NOT NULL, qid TEXT NOT NULL, correct INTEGER,
  use_sec INTEGER, ts TEXT, received_at TEXT NOT NULL,
  PRIMARY KEY (device_uuid, attempt_id)
);

CREATE TABLE IF NOT EXISTS mastery (
    user_id    INTEGER NOT NULL,
    kp         TEXT NOT NULL,
    value      REAL NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (user_id, kp)
);

CREATE TABLE IF NOT EXISTS kp_stats (
    kp       TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    correct  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_hidden (
    user_id     INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    created_at  TEXT,
    PRIMARY KEY (user_id, question_id)
);

CREATE TABLE IF NOT EXISTS kp_reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id TEXT,
    user_id     INTEGER,
    note        TEXT,
    created_at  TEXT,
    handled     INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS practice_reasons (
    user_id     INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    why         TEXT NOT NULL,
    created_at  TEXT,
    PRIMARY KEY (user_id, question_id)
);

CREATE TABLE IF NOT EXISTS edit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id TEXT,
    actor       TEXT,
    role        TEXT,
    fields      TEXT,
    old_value   TEXT,
    new_value   TEXT,
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS diagnostic_sessions (
    user_id TEXT NOT NULL,
    day     TEXT NOT NULL,
    ids     TEXT NOT NULL,
    PRIMARY KEY (user_id, day)
);

CREATE TABLE IF NOT EXISTS diagnostic_submissions (
    user_id      INTEGER PRIMARY KEY,
    submitted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS favorites (
  user_id     INTEGER NOT NULL,
  question_id TEXT    NOT NULL,
  created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
  PRIMARY KEY (user_id, question_id)
);
CREATE INDEX IF NOT EXISTS idx_favorites_user ON favorites(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS wrongbook_dismissed (
  user_id     INTEGER NOT NULL,
  question_id TEXT    NOT NULL,
  created_at  TEXT    NOT NULL,
  PRIMARY KEY (user_id, question_id)
);

CREATE TABLE IF NOT EXISTS review_archive (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  class_code TEXT NOT NULL,
  qid TEXT NOT NULL,
  archived_at TEXT NOT NULL,
  reason TEXT DEFAULT '',
  status TEXT DEFAULT 'archived',
  UNIQUE(class_code, qid)
);

CREATE TABLE IF NOT EXISTS import_batches (
  id TEXT PRIMARY KEY,
  actor TEXT,
  file TEXT,
  qids TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS import_preview (
  token       TEXT PRIMARY KEY,
  actor       TEXT NOT NULL,
  filename    TEXT,
  payload     TEXT NOT NULL,
  created_at  REAL NOT NULL,
  used_at     REAL
);
CREATE INDEX IF NOT EXISTS ix_import_preview_created
  ON import_preview(created_at);

CREATE TABLE IF NOT EXISTS qbank_publish_state (
  class_code   TEXT NOT NULL DEFAULT '',
  qid          TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  published_at TEXT,
  action       TEXT NOT NULL DEFAULT 'update',
  PRIMARY KEY (class_code, qid)
);

CREATE TABLE IF NOT EXISTS qbank_baseline (
  qid        TEXT PRIMARY KEY,
  payload    TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qbank_active_class (
  id         INTEGER PRIMARY KEY CHECK (id = 1),
  class_code TEXT NOT NULL,
  switched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS qbank_global_removed (
  qid        TEXT PRIMARY KEY,
  removed_at TEXT NOT NULL
);
"""


def book_of(source):
    """source 存「书名 P页码」，界面与统计按书名聚合。"""
    src = (source or "").strip()
    if not src:
        return "未标注出处"
    book = re.sub(r"\s*P\d+.*$", "", src).strip()
    return book or src


def _source_group(source):
    """题库出处筛选口径：原始 source 只读，仅映射到两个大赛道。"""
    src = source or ""
    if src.startswith("考研"):
        return "kaoyan"
    if "竞赛" in src:
        return "contest"
    return "other"


def init_db():
    with conn() as c:
        c.executescript(SCHEMA)
        publish_cols = {
            r[1] for r in c.execute("PRAGMA table_info(qbank_publish_state)")
        }
        if "class_code" not in publish_cols:
            c.execute("SAVEPOINT qbank_publish_state_migration")
            try:
                c.execute("DROP TABLE IF EXISTS qbank_publish_state_new")
                c.execute(
                    """
                    CREATE TABLE qbank_publish_state_new (
                      class_code   TEXT NOT NULL DEFAULT '',
                      qid          TEXT NOT NULL,
                      content_hash TEXT NOT NULL,
                      published_at TEXT,
                      action       TEXT NOT NULL DEFAULT 'update',
                      PRIMARY KEY (class_code, qid)
                    )
                    """
                )
                c.execute(
                    """
                    INSERT INTO qbank_publish_state_new
                      (class_code, qid, content_hash, published_at, action)
                    SELECT '', qid, content_hash, published_at, action
                    FROM qbank_publish_state
                    """
                )
                c.execute("DROP TABLE qbank_publish_state")
                c.execute(
                    "ALTER TABLE qbank_publish_state_new "
                    "RENAME TO qbank_publish_state"
                )
            except Exception:
                c.execute("ROLLBACK TO qbank_publish_state_migration")
                c.execute("RELEASE qbank_publish_state_migration")
                raise
            else:
                c.execute("RELEASE qbank_publish_state_migration")
        class_cols = {r[1] for r in c.execute("PRAGMA table_info(classes)")}
        if "cloud_code" not in class_cols:
            c.execute("ALTER TABLE classes ADD COLUMN cloud_code TEXT")
        if "cloud_secret" not in class_cols:
            c.execute("ALTER TABLE classes ADD COLUMN cloud_secret TEXT")
        review_archive_cols = {
            r[1] for r in c.execute("PRAGMA table_info(review_archive)")
        }
        if "status" not in review_archive_cols:
            c.execute(
                "ALTER TABLE review_archive "
                "ADD COLUMN status TEXT DEFAULT 'archived'"
            )
        c.execute(
            "UPDATE classes SET cloud_code=code "
            "WHERE cloud_code IS NULL OR TRIM(cloud_code)=''"
        )
        # 清理历史匿名脏反馈；同一用户对同一题只保留一条反馈。
        c.execute("DELETE FROM kp_reports WHERE user_id IS NULL AND note='anonymous spam'")
        c.execute(
            "DELETE FROM kp_reports WHERE user_id IS NOT NULL AND id NOT IN "
            "(SELECT MIN(id) FROM kp_reports WHERE user_id IS NOT NULL GROUP BY question_id, user_id)")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_kp_report_user_q "
                  "ON kp_reports(question_id,user_id)")
        cols = {r[1] for r in c.execute("PRAGMA table_info(questions)")}
        _ensure_images_column(c, cols)
        if "stats" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN stats TEXT NOT NULL DEFAULT '{}'")
        if "deleted_at" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN deleted_at TEXT")
        if "origin" not in cols:
            c.execute(
                "ALTER TABLE questions ADD COLUMN origin TEXT NOT NULL DEFAULT 'official'"
            )
        if "origin_user" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN origin_user INTEGER")
        if "exam_year" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN exam_year INTEGER")
        if "exam_type" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN exam_type TEXT")
        if "exam_org" not in cols:
            c.execute("ALTER TABLE questions ADD COLUMN exam_org TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS ix_q_deleted ON questions(deleted_at)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS ix_q_exam_year ON questions(exam_year)"
        )
        attempt_cols = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
        if "source" not in attempt_cols:
            c.execute("ALTER TABLE attempts ADD COLUMN source TEXT NOT NULL DEFAULT 'practice'")
        blank = json.dumps({"attempts": 0, "correct_rate": None, "level_fit": None},
                           ensure_ascii=False)
        c.execute("UPDATE questions SET stats=? WHERE stats IS NULL OR stats='{}'", (blank,))
    return DB_PATH


def _ensure_images_column(c, cols=None):
    """给旧库补 images 列；返回本次是否发生了结构变更。"""
    cols = cols if cols is not None else {
        r[1] for r in c.execute("PRAGMA table_info(questions)")}
    if "images" in cols:
        return 0
    c.execute("ALTER TABLE questions ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")
    return 1


def migrate_images():
    """公开的幂等迁移入口：返回 1 表示补列，0 表示已经是新版结构。"""
    with conn() as c:
        return _ensure_images_column(c)


def get_setting(key):
    """读取 settings 键值；不存在时返回 None。"""
    with conn() as c:
        r = c.execute("SELECT v FROM settings WHERE k=?", (str(key),)).fetchone()
    return r["v"] if r else None


def set_setting(key, value):
    """写入 settings 键值，沿用现有 (k, v) 表。"""
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                  (str(key), str(value)))


def _uid(u):
    """把可能传进来的字符串 user_id 兜成 int（非数字兜成 -1，查不到任何行，不崩溃）。"""
    try:
        return int(u)
    except (TypeError, ValueError):
        return -1


def _ensure_favorite_times_local(c):
    """One-time migration: legacy favorites were stored as UTC, new rows are local."""
    marker = "favorites_created_at_local_v1"
    if c.execute("SELECT 1 FROM settings WHERE k=?", (marker,)).fetchone():
        return
    c.execute(
        "UPDATE favorites SET created_at="
        "strftime('%Y-%m-%d %H:%M:%S', created_at, '+8 hours') "
        "WHERE created_at IS NOT NULL"
    )
    c.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
              (marker, now_str()))


# ------------------------------------------------------------- 知识点枚举
def load_kps():
    """返回 {kp: {chapter, section, grade}}；文件是唯一源。"""
    global _kp_cache, _kp_cache_mtime
    try:
        mtime = os.stat(KP_PATH).st_mtime_ns
    except OSError:
        mtime = None
    if _kp_cache is not None and _kp_cache_mtime == mtime:
        return _kp_cache
    if mtime is None:
        _kp_cache = {}
        _kp_cache_mtime = mtime
        return _kp_cache
    data = json.load(open(KP_PATH, encoding="utf-8"))
    if isinstance(data, dict) and "kps" in data and isinstance(data["kps"], (dict, list)):
        raw = data["kps"]
        if isinstance(raw, list):
            data = {x["kp"]: x for x in raw}
        else:
            data = raw
    _kp_cache = {k: (v if isinstance(v, dict) else {}) for k, v in data.items()}
    _kp_cache_mtime = mtime
    return _kp_cache


def reload_kps():
    global _kp_cache, _kp_cache_mtime
    _kp_cache = None
    _kp_cache_mtime = None
    return load_kps()


def kp_meta(kp):
    return load_kps().get(kp, {})


def chapters_tree():
    """按 knowledge_points.json 的 chapter / section 组织，顺序按出现顺序。"""
    order, tree = [], {}
    for kp, meta in load_kps().items():
        ch = meta.get("chapter") or "未分类"
        sec = meta.get("section") or ""
        if ch not in tree:
            tree[ch] = {"name": ch, "children": [], "_seen": set()}
            order.append(ch)
        if sec and sec not in tree[ch]["_seen"]:
            tree[ch]["_seen"].add(sec)
            tree[ch]["children"].append({"name": sec, "kps": []})
        if sec:
            for child in tree[ch]["children"]:
                if child["name"] == sec:
                    child["kps"].append(kp)
                    break
        else:
            tree[ch]["children"].append({"name": "（未分节）", "kps": [kp]})
    result = []
    for ch in order:
        node = tree[ch]
        node.pop("_seen", None)
        result.append(node)
    return result


# --------------------------------------------------------------- 行 → 字典
def _loads(v, default):
    if v is None or v == "":
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default


def row_to_question(row, with_solution=True, stats=None):
    if row is None:
        return None
    d = {
        "id": row["id"],
        "stem": row["stem"],
        "options": _loads(row["options"], []),
        "answer": row["answer"],
        "kp_main": row["kp_main"],
        "kp_rel": _loads(row["kp_rel"], []),
        "level": row["level"],
        "level_fit": row["level_fit"],
        "type": row["type"],
        "source": row["source"],
        "exam_year": row["exam_year"] if "exam_year" in row.keys() else None,
        "exam_type": row["exam_type"] if "exam_type" in row.keys() else None,
        "exam_org": row["exam_org"] if "exam_org" in row.keys() else None,
        "origin": row["origin"] if "origin" in row.keys() else "official",
        "origin_user": row["origin_user"] if "origin_user" in row.keys() else None,
        "proof_state": row["proof_state"],
        "deleted_at": row["deleted_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "images": _loads(row["images"], []) if "images" in row.keys() else [],
        "stats": stats if stats is not None else question_stats(row["id"]),
    }
    if with_solution:
        d["solution"] = _loads(row["solution"], [])
    metadata = _loads(row["stats"] if "stats" in row.keys() else "{}", {})
    if isinstance(metadata, dict):
        for field in ("answer_source", "solution_source"):
            value = str(metadata.get(field) or "").strip()
            if value:
                d[field] = value
        if metadata.get("needs_review"):
            d["needs_review"] = True
    return d


def question_stats(qid):
    with conn() as c:
        r = c.execute(
            "SELECT COUNT(*) n, SUM(CASE WHEN result='right' THEN 1 ELSE 0 END) ok "
            "FROM attempts WHERE question_id=?", (qid,)).fetchone()
        lf = c.execute("SELECT level_fit FROM questions WHERE id=?", (qid,)).fetchone()
    n = r["n"] or 0
    ok = r["ok"] or 0
    return {
        "attempts": int(n),
        "correct_rate": round(ok / n, 4) if n else None,
        "level_fit": (lf["level_fit"] if lf else None),
    }


# ------------------------------------------------------------------ 题库
def solution_steps_present_sql(alias=""):
    """SQL predicate for an array containing at least one non-blank text step."""
    column = f"{alias}.solution" if alias else "solution"
    return (
        f"json_valid({column})=1 AND json_type({column})='array' "
        f"AND EXISTS (SELECT 1 FROM json_each({column}) AS solution_step "
        "WHERE solution_step.type='text' "
        "AND TRIM(solution_step.value)<>'')"
    )


def has_solution_steps(question):
    """Return whether a materialized question contains at least one text step."""
    solution = (question or {}).get("solution")
    return isinstance(solution, list) and any(
        isinstance(step, str) and step.strip() for step in solution
    )


def _where(filters, student_view=True):
    sql, args = [], []
    if student_view:
        # 契约：没有知识点的题不进学生可见库（打标后才能出现）
        sql.append("deleted_at IS NULL")
        sql.append("proof_state='rendered' AND kp_main IS NOT NULL AND kp_main <> ''")
        # 学生端只能看到有实际解析步骤的题；管理端用 student_view=False
        # 仍可读取待修复题，避免数据修复入口被过滤掉。
        sql.append(solution_steps_present_sql())
    kp = (filters.get("kp") or "").strip()
    if kp:
        # LIKE 里的 % 和 _ 是通配符：用户输入必须转义，否则 kp=% 会命中所有 kp_rel 非空的题
        esc = kp.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql.append("(kp_main=? OR kp_rel LIKE ? ESCAPE '\\')")
        args += [kp, '%"' + esc + '"%']
    if filters.get("level_min") is not None:
        sql.append("level >= ?")
        args.append(int(filters["level_min"]))
    if filters.get("level_max") is not None:
        sql.append("level <= ?")
        args.append(int(filters["level_max"]))
    if filters.get("source"):
        book = filters["source"]
        sql.append("(source = ? OR source LIKE ?)")
        args += [book, book + " P%"]
    src = filters.get("src")
    if src == "kaoyan":
        sql.append("source LIKE ?")
        args.append("考研%")
    elif src == "contest":
        sql.append("source LIKE ?")
        args.append("%竞赛%")
    elif src == "other":
        sql.append("source NOT LIKE ? AND source NOT LIKE ?")
        args += ["考研%", "%竞赛%"]
    if filters.get("type"):
        sql.append("type = ?")
        args.append(filters["type"])
    if filters.get("exam_year") is not None:
        sql.append("exam_year = ?")
        args.append(int(filters["exam_year"]))
    if filters.get("exam_type"):
        sql.append("exam_type = ?")
        args.append(filters["exam_type"])
    if filters.get("exam_org"):
        sql.append("exam_org = ?")
        args.append(filters["exam_org"])
    # 章节/节：由知识点反查（章节不是题目字段）
    scope_kps = None
    if filters.get("chapter"):
        ch = filters["chapter"]
        scope_kps = [k for k, m in load_kps().items() if (m.get("chapter") or "未分类") == ch]
        if not scope_kps:
            return " WHERE 1=0", []
    if filters.get("section"):
        sec = filters["section"]
        base = scope_kps if scope_kps is not None else list(load_kps().keys())
        scope_kps = [k for k in base if (kp_meta(k).get("section") or "") == sec]
        if not scope_kps:
            return " WHERE 1=0", []
    if scope_kps is not None:
        sql.append("kp_main IN (%s)" % ",".join("?" * len(scope_kps)))
        args += scope_kps
    q = (filters.get("q") or "").strip()
    if q:
        # 与 kp 同一口径：% 和 _ 是 LIKE 通配符，用户输入必须转义，
        # 否则 q=% 会命中全库（等同空搜索，语义不对）
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql.append("(id LIKE ? ESCAPE '\\' OR stem LIKE ? ESCAPE '\\'"
                   " OR IFNULL(kp_main,'') LIKE ? ESCAPE '\\'"
                   " OR IFNULL(source,'') LIKE ? ESCAPE '\\')")
        like = "%" + esc + "%"
        args += [like, like, like, like]
    return " WHERE " + " AND ".join(sql) if sql else "", args


SORTS = {
    "level": "level ASC, id ASC",
    "created_at": "created_at DESC, id DESC",
    "my_wrong": None,  # 需要 user_id，单独处理
}


def list_questions(page=1, size=20, sort="created_at", user_id=None,
                   include_hidden=False, student_view=True, **filters):
    where, args = _where(filters, student_view)
    page = max(1, int(page or 1))
    size = min(2000, max(1, int(size or 20)))
    hidden_sql = ""
    if user_id and not include_hidden:
        hidden_sql = " AND id NOT IN (SELECT question_id FROM user_hidden WHERE user_id=?)"
    if sort == "my_wrong" and user_id:
        order = ("(SELECT COUNT(*) FROM attempts a WHERE a.question_id=questions.id "
                 "AND a.user_id=? AND a.result='wrong') DESC, id ASC")
        order_args = [_uid(user_id)]
    else:
        order = SORTS.get(sort) or SORTS["created_at"]
        order_args = []

    select = ("SELECT id,stem,options,answer,kp_main,kp_rel,level,level_fit,type,source,"
              "exam_year,exam_type,exam_org,"
              "origin,origin_user,"
              "proof_state,deleted_at,created_at,updated_at,images,NULL AS solution "
              "FROM questions")
    count_sql = "SELECT COUNT(*) FROM questions"
    sql_where = where + hidden_sql
    with conn() as c:
        total = c.execute(count_sql + sql_where, args + ([_uid(user_id)] if hidden_sql else [])).fetchone()[0]
        rows = c.execute(select + sql_where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                         args + ([_uid(user_id)] if hidden_sql else []) + order_args + [size, (page - 1) * size]).fetchall()
        status = {}
        stats = {}
        favorites = set()
        if user_id:
            ids = [r["id"] for r in rows]
            if ids:
                q = ("SELECT question_id, result FROM attempts WHERE user_id=? AND question_id IN (%s)"
                     % ",".join("?" * len(ids)))
                for r in c.execute(q, [_uid(user_id)] + ids):
                    if r["result"] == "wrong":
                        status[r["question_id"]] = "wrong"
                    elif status.get(r["question_id"]) != "wrong":
                        status[r["question_id"]] = "right"
                favorites = {
                    r["question_id"] for r in c.execute(
                        "SELECT question_id FROM favorites "
                        "WHERE user_id=? AND question_id IN (%s)"
                        % ",".join("?" * len(ids)),
                        [_uid(user_id)] + ids,
                    )
                }
        if rows:
            ids = [r["id"] for r in rows]
            q = ("SELECT question_id, COUNT(*) n, "
                 "SUM(CASE WHEN result='right' THEN 1 ELSE 0 END) ok "
                 "FROM attempts WHERE question_id IN (%s) GROUP BY question_id"
                 % ",".join("?" * len(ids)))
            for r in c.execute(q, ids):
                n = r["n"] or 0
                stats[r["question_id"]] = {
                    "attempts": int(n),
                    "correct_rate": round((r["ok"] or 0) / n, 4) if n else None,
                }
    items = []
    for r in rows:
        d = row_to_question(r, with_solution=False, stats=None)
        images = d.pop("images", [])
        d["has_image"] = bool(images)
        s = stats.get(r["id"], {"attempts": 0, "correct_rate": None})
        d["stats"] = {**s, "level_fit": r["level_fit"]}
        d["my_status"] = status.get(r["id"], "untouched")
        d["is_favorite"] = r["id"] in favorites
        items.append(d)
    return items, total


def count_questions(student_view=True, **filters):
    where, args = _where(filters, student_view)
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM questions" + where, args).fetchone()[0]


def exam_papers():
    """Return visible exam questions grouped by year and paper name."""
    where, args = _where({}, student_view=True)
    sql = (
        "SELECT exam_year, exam_org, MIN(exam_type) AS exam_type, "
        "COUNT(*) AS question_count, MIN(id) AS first_question_id "
        "FROM questions" + where +
        " AND TRIM(CAST(exam_year AS TEXT)) <> ''"
        " AND exam_org IS NOT NULL AND TRIM(exam_org) <> ''"
        " GROUP BY exam_year, exam_org"
        " ORDER BY exam_year DESC, exam_org ASC"
    )
    with conn() as c:
        rows = c.execute(sql, args).fetchall()
    return [
        {
            "year": int(row["exam_year"]),
            "paper": str(row["exam_org"]),
            "exam_type": str(row["exam_type"] or ""),
            "question_count": int(row["question_count"] or 0),
            "first_question_id": str(row["first_question_id"] or ""),
        }
        for row in rows
    ]


def exam_paper_questions(year, paper):
    """Return the compact, ordered question list for one exam paper."""
    where, args = _where({}, student_view=True)
    sql = (
        "SELECT id, stem, type, level, kp_main, source, exam_year, exam_type, exam_org "
        "FROM questions" + where +
        " AND exam_year = ? AND exam_org = ?"
        " ORDER BY type ASC, level ASC, id ASC"
    )
    with conn() as c:
        rows = c.execute(sql, args + [int(year), str(paper)]).fetchall()
    return [
        {
            "id": str(row["id"]),
            "stem": str(row["stem"] or ""),
            "type": str(row["type"] or ""),
            "level": int(row["level"] or 0),
            "kp_main": str(row["kp_main"] or ""),
            "source": str(row["source"] or ""),
            "exam_year": int(row["exam_year"]),
            "exam_type": str(row["exam_type"] or ""),
            "exam_org": str(row["exam_org"] or ""),
        }
        for row in rows
    ]


def exam_candidates(years=None, sources=None, types=None, level_min=None,
                    level_max=None, limit=300):
    """Return visible year-tagged candidates for natural-language paper assembly."""
    where, args = _where({}, student_view=True)
    clauses = [where]
    args = list(args)
    clauses.append("exam_year IS NOT NULL")

    year_values = []
    for value in years or []:
        try:
            year_values.append(int(value))
        except (TypeError, ValueError):
            continue
    if year_values:
        clauses.append("exam_year IN (%s)" % ",".join("?" * len(year_values)))
        args.extend(year_values)
    if level_min is not None:
        clauses.append("level >= ?")
        args.append(max(0, min(5, int(level_min))))
    if level_max is not None:
        clauses.append("level <= ?")
        args.append(max(0, min(5, int(level_max))))

    type_values = [str(value) for value in (types or []) if str(value).strip()]
    if type_values:
        clauses.append("type IN (%s)" % ",".join("?" * len(type_values)))
        args.extend(type_values)

    source_values = [str(value).strip() for value in (sources or []) if str(value).strip()]
    if source_values:
        source_clauses = []
        for value in source_values:
            like = "%" + value + "%"
            source_clauses.append(
                "(exam_type LIKE ? OR exam_org LIKE ? OR IFNULL(source,'') LIKE ?)"
            )
            args.extend([like, like, like])
        clauses.append("(" + " OR ".join(source_clauses) + ")")

    sql_where = " WHERE " + " AND ".join(
        clause.removeprefix(" WHERE ") if clause.startswith(" WHERE ") else clause
        for clause in clauses
    )
    sql = (
        "SELECT id, stem, type, level, kp_main, source, exam_year, exam_type, exam_org "
        "FROM questions" + sql_where +
        " ORDER BY exam_year DESC, level ASC, id ASC LIMIT ?"
    )
    args.append(max(1, min(500, int(limit or 300))))
    with conn() as c:
        rows = c.execute(sql, args).fetchall()
    return [
        {
            "id": str(row["id"]),
            "stem": str(row["stem"] or ""),
            "type": str(row["type"] or ""),
            "level": int(row["level"] or 0),
            "kp": str(row["kp_main"] or ""),
            "source": str(row["source"] or ""),
            "exam_year": int(row["exam_year"]),
            "exam_type": str(row["exam_type"] or ""),
            "exam_org": str(row["exam_org"] or ""),
        }
        for row in rows
    ]


def qbank_version():
    """Return a cheap fingerprint and visible count for polling clients."""
    where, args = _where({}, student_view=True)
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS count, "
            "COALESCE(MAX(REPLACE(updated_at, 'T', ' ')), '') AS max_updated "
            "FROM questions" + where,
            args,
        ).fetchone()
        settings = {
            item["k"]: item["v"]
            for item in c.execute(
                "SELECT k,v FROM settings WHERE k IN "
                "('qbank_applied_seq','qbank_applied_global_seq')"
            ).fetchall()
        }
    count = int(row["count"] or 0)
    class_seq = str(settings.get("qbank_applied_seq") or "0")
    global_seq = str(settings.get("qbank_applied_global_seq") or "0")
    updated = str(row["max_updated"] or "")
    return {
        "version": f"{count}:{updated}:{class_seq}:{global_seq}",
        "count": count,
    }


def get_question(qid):
    with conn() as c:
        row = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    return row_to_question(row, with_solution=True)


def export_questions():
    """一次查询导出全部题目内容，不逐题回表统计。"""
    with conn() as c:
        rows = c.execute("SELECT * FROM questions ORDER BY id").fetchall()
    fields = ("id", "stem", "answer", "solution", "options", "images",
              "kp_main", "kp_rel", "level", "type", "source",
              "exam_year", "exam_type", "exam_org")
    return [
        {key: row_to_question(row, with_solution=True, stats={}).get(key)
         for key in fields}
        for row in rows
    ]


def get_visible_question(qid):
    """学生可见的题：审核通过且有知识点。AI/导出/作答都用这个，别用 get_question。"""
    q = get_question(qid)
    if not q:
        return None
    if (q.get("deleted_at") or q.get("proof_state") != "rendered"
            or not (q.get("kp_main") or "").strip()
            or not has_solution_steps(q)):
        return None
    return q


def _study_item(row):
    return {
        "id": row["id"],
        "stem": row["stem"],
        "preview": preview_text(row["stem"]),
        "level": row["level"],
        "kp_main": row["kp_main"],
        "source": row["source"],
        "origin": row["origin"] if "origin" in row.keys() else "official",
        "origin_user": (
            row["origin_user"] if "origin_user" in row.keys() else None
        ),
        "qtype": row["type"],
        "wrong_count": int(row["wrong_count"] or 0),
        "last_wrong_at": row["last_wrong_at"],
        "favorited_at": row["favorited_at"],
        "resolved": bool(row["resolved"]),
    }


def _paginate(items, page=1, size=20):
    size = max(1, int(size or 20))
    page = _clamp_page(page, size, len(items))
    start = (page - 1) * size
    return items[start:start + size]


def _clamp_page(page, size, total):
    page = max(1, int(page or 1))
    total_pages = max(1, (int(total) + size - 1) // size)
    return min(page, total_pages)


def list_wrongbook(user_id, page=1, size=20):
    uid = _uid(user_id)
    with conn() as c:
        rows = c.execute(
            "WITH latest AS ("
            "  SELECT question_id, result"
            "  FROM attempts"
            "  WHERE user_id=? AND id IN ("
            "    SELECT MAX(id) FROM attempts WHERE user_id=? GROUP BY question_id"
            "  )"
            "), stats AS ("
            "  SELECT question_id,"
            "         SUM(CASE WHEN result='wrong' THEN 1 ELSE 0 END) wrong_count,"
            "         MAX(CASE WHEN result='wrong' THEN created_at END) last_wrong_at"
            "  FROM attempts WHERE user_id=? GROUP BY question_id"
            ") "
            "SELECT q.id, q.stem, q.level, q.kp_main, q.source, q.type,"
            "       q.origin, q.origin_user,"
            "       stats.wrong_count, stats.last_wrong_at, favorites.created_at favorited_at,"
            "       CASE WHEN latest.result='right' THEN 1 ELSE 0 END resolved "
            "FROM stats "
            "JOIN latest ON latest.question_id=stats.question_id "
            "JOIN questions q ON q.id=stats.question_id "
            "LEFT JOIN favorites ON favorites.user_id=? AND favorites.question_id=q.id "
            "LEFT JOIN wrongbook_dismissed dismissed "
            "  ON dismissed.user_id=? AND dismissed.question_id=q.id "
            "WHERE stats.wrong_count>0 AND dismissed.question_id IS NULL "
            "AND q.deleted_at IS NULL "
            "AND q.proof_state='rendered' "
            "AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "AND " + solution_steps_present_sql("q") + " "
            "ORDER BY CASE WHEN latest.result='right' THEN 1 ELSE 0 END, "
            "         stats.last_wrong_at DESC, q.id ASC",
            (uid, uid, uid, uid, uid),
        ).fetchall()
    items = [_study_item(r) for r in rows]
    size = max(1, int(size or 20))
    actual_page = _clamp_page(page, size, len(items))
    return _paginate(items, actual_page, size), len(items), actual_page


def dismiss_wrongbook(user_id, qid):
    uid = _uid(user_id)
    with conn() as c:
        has_wrong = c.execute(
            "SELECT 1 FROM attempts WHERE user_id=? AND question_id=? AND result='wrong' LIMIT 1",
            (uid, qid),
        ).fetchone()
        if not has_wrong:
            return False
        c.execute(
            "INSERT OR IGNORE INTO wrongbook_dismissed(user_id,question_id,created_at) "
            "VALUES(?,?,?)",
            (uid, qid, now_str()),
        )
    return True


def _batch_existing_question_ids(c, ids):
    """Return unique IDs that still exist and have not been soft-deleted."""
    unique_ids = list(dict.fromkeys(str(qid) for qid in ids))
    if not unique_ids:
        return []
    placeholders = ",".join("?" * len(unique_ids))
    rows = c.execute(
        "SELECT id FROM questions WHERE deleted_at IS NULL AND id IN (%s)" % placeholders,
        unique_ids,
    ).fetchall()
    return [r["id"] for r in rows]


def _batch_visible_question_ids(c, ids):
    """Return unique IDs a student may currently add to favorites."""
    unique_ids = list(dict.fromkeys(str(qid) for qid in ids))
    if not unique_ids:
        return []
    placeholders = ",".join("?" * len(unique_ids))
    rows = c.execute(
        "SELECT id FROM questions "
        "WHERE deleted_at IS NULL AND proof_state='rendered' "
        "AND kp_main IS NOT NULL AND kp_main<>'' "
        "AND " + solution_steps_present_sql() + " "
        "AND id IN (%s)" % placeholders,
        unique_ids,
    ).fetchall()
    return [r["id"] for r in rows]


def _batch_wrongbook_ids(c, user_id, ids):
    """Return unique IDs currently visible in this user's wrong book."""
    unique_ids = list(dict.fromkeys(str(qid) for qid in ids))
    if not unique_ids:
        return []
    placeholders = ",".join("?" * len(unique_ids))
    rows = c.execute(
        "SELECT q.id FROM questions q "
        "WHERE q.id IN (%s) "
        "AND q.deleted_at IS NULL "
        "AND q.proof_state='rendered' "
        "AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
        "AND " + solution_steps_present_sql("q") + " "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM wrongbook_dismissed dismissed "
        "  WHERE dismissed.user_id=? AND dismissed.question_id=q.id"
        ") "
        "AND EXISTS ("
        "  SELECT 1 FROM attempts "
        "  WHERE user_id=? AND question_id=q.id AND result='wrong'"
        ") "
        "ORDER BY q.id ASC" % placeholders,
        unique_ids + [user_id, user_id],
    ).fetchall()
    return [r["id"] for r in rows]


def dismiss_wrongbook_batch(user_id, ids):
    """Dismiss many wrong-book items in one transaction; repeated IDs are ignored."""
    uid = _uid(user_id)
    requested = len(ids)
    with conn() as c:
        valid_ids = _batch_wrongbook_ids(c, uid, ids)
        changes_before = c.total_changes
        if valid_ids:
            c.executemany(
                "INSERT OR IGNORE INTO wrongbook_dismissed(user_id,question_id,created_at) "
                "VALUES(?,?,?)",
                [(uid, qid, now_str()) for qid in valid_ids],
            )
        removed = c.total_changes - changes_before
    return {
        "removed": removed,
        "requested": requested,
        "skipped": requested - len(valid_ids),
    }


def restore_wrongbook(user_id, qid):
    with conn() as c:
        c.execute(
            "DELETE FROM wrongbook_dismissed WHERE user_id=? AND question_id=?",
            (_uid(user_id), qid),
        )


def list_favorites(user_id, page=1, size=20):
    uid = _uid(user_id)
    with conn() as c:
        _ensure_favorite_times_local(c)
        rows = c.execute(
            "SELECT q.id, q.stem, q.level, q.kp_main, q.source, q.type,"
            "       q.origin, q.origin_user,"
            "       0 wrong_count, NULL last_wrong_at, favorites.created_at favorited_at,"
            "       0 resolved "
            "FROM favorites "
            "JOIN questions q ON q.id=favorites.question_id "
            "WHERE favorites.user_id=? AND q.deleted_at IS NULL "
            "AND q.proof_state='rendered' "
            "AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "AND " + solution_steps_present_sql("q") + " "
            "ORDER BY favorites.created_at DESC, q.id ASC",
            (uid,),
        ).fetchall()
    items = [_study_item(r) for r in rows]
    return _paginate(items, page, size), len(items)


def is_favorite(user_id, qid):
    if user_id is None:
        return False
    with conn() as c:
        return c.execute(
            "SELECT 1 FROM favorites WHERE user_id=? AND question_id=?",
            (_uid(user_id), qid),
        ).fetchone() is not None


def add_favorite(user_id, qid):
    with conn() as c:
        _ensure_favorite_times_local(c)
        c.execute(
            "INSERT OR IGNORE INTO favorites(user_id,question_id,created_at) VALUES(?,?,?)",
            (_uid(user_id), qid, now_str()),
        )


def add_favorites_batch(user_id, ids):
    """Add visible questions to favorites; existing and unknown IDs are skipped."""
    uid = _uid(user_id)
    requested = len(ids)
    with conn() as c:
        valid_ids = _batch_visible_question_ids(c, ids)
        if valid_ids:
            placeholders = ",".join("?" * len(valid_ids))
            before = c.execute(
                "SELECT COUNT(*) FROM favorites "
                "WHERE user_id=? AND question_id IN (%s)" % placeholders,
                [uid] + valid_ids,
            ).fetchone()[0]
            c.executemany(
                "INSERT OR IGNORE INTO favorites(user_id,question_id,created_at) "
                "VALUES(?,?,?)",
                [(uid, qid, now_str()) for qid in valid_ids],
            )
            after = c.execute(
                "SELECT COUNT(*) FROM favorites "
                "WHERE user_id=? AND question_id IN (%s)" % placeholders,
                [uid] + valid_ids,
            ).fetchone()[0]
            added = after - before
        else:
            added = 0
    return {
        "added": added,
        "requested": requested,
        "skipped": requested - added,
    }


def remove_favorite(user_id, qid):
    with conn() as c:
        c.execute(
            "DELETE FROM favorites WHERE user_id=? AND question_id=?",
            (_uid(user_id), qid),
        )


def remove_favorites_batch(user_id, ids):
    """Remove many favorites in one transaction and count only deleted rows."""
    uid = _uid(user_id)
    requested = len(ids)
    with conn() as c:
        valid_ids = _batch_existing_question_ids(c, ids)
        if valid_ids:
            placeholders = ",".join("?" * len(valid_ids))
            before = c.execute(
                "SELECT COUNT(*) FROM favorites "
                "WHERE user_id=? AND question_id IN (%s)" % placeholders,
                [uid] + valid_ids,
            ).fetchone()[0]
            c.executemany(
                "DELETE FROM favorites WHERE user_id=? AND question_id=?",
                [(uid, qid) for qid in valid_ids],
            )
            after = c.execute(
                "SELECT COUNT(*) FROM favorites "
                "WHERE user_id=? AND question_id IN (%s)" % placeholders,
                [uid] + valid_ids,
            ).fetchone()[0]
            removed = before - after
        else:
            removed = 0
    return {
        "removed": removed,
        "requested": requested,
        "skipped": requested - len(valid_ids),
    }


def archive_review_items(class_code, qids, reason=""):
    """Archive review rows for one class and return the number newly hidden."""
    values = list(dict.fromkeys(
        str(qid).strip() for qid in (qids or [])
        if str(qid).strip()
    ))
    if not values:
        return 0
    archived_at = now_str()
    with conn() as c:
        before = c.execute(
            "SELECT COUNT(*) FROM review_archive "
            "WHERE class_code=? AND status='archived'",
            (class_code,),
        ).fetchone()[0]
        c.executemany(
            "INSERT OR IGNORE INTO review_archive"
            "(class_code,qid,archived_at,reason) VALUES(?,?,?,?)",
            [(class_code, qid, archived_at, reason or "") for qid in values],
        )
        after = c.execute(
            "SELECT COUNT(*) FROM review_archive "
            "WHERE class_code=? AND status='archived'",
            (class_code,),
        ).fetchone()[0]
    return after - before


def unarchive_review_items(class_code, qids):
    """Restore archived review rows for one class and return rows removed."""
    values = list(dict.fromkeys(
        str(qid).strip() for qid in (qids or [])
        if str(qid).strip()
    ))
    if not values:
        return 0
    restored = 0
    with conn() as c:
        for start in range(0, len(values), 500):
            chunk = values[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            cursor = c.execute(
                "DELETE FROM review_archive WHERE class_code=? "
                "AND status='archived' AND qid IN (%s)" % marks,
                [class_code, *chunk],
            )
            restored += cursor.rowcount
    return restored


def remove_review_items(class_code, qids):
    """Permanently hide review rows for one class without touching questions."""
    values = list(dict.fromkeys(
        str(qid).strip() for qid in (qids or [])
        if str(qid).strip()
    ))
    if not values:
        return 0
    archived_at = now_str()
    with conn() as c:
        for start in range(0, len(values), 500):
            chunk = values[start:start + 500]
            c.executemany(
                "INSERT INTO review_archive"
                "(class_code,qid,archived_at,reason,status) "
                "VALUES(?,?,?,?,'removed') "
                "ON CONFLICT(class_code,qid) DO UPDATE SET status='removed'",
                [(class_code, qid, archived_at, "") for qid in chunk],
            )
    return len(values)


def archived_qids(class_code):
    """Return every restorable question currently archived for a class."""
    with conn() as c:
        rows = c.execute(
            "SELECT qid FROM review_archive "
            "WHERE class_code=? AND status='archived'",
            (class_code,),
        ).fetchall()
    return {str(row["qid"]) for row in rows}


def hidden_review_qids(class_code):
    """Return qids hidden from the review list, including permanent removals."""
    with conn() as c:
        rows = c.execute(
            "SELECT qid FROM review_archive "
            "WHERE class_code=? AND status IN ('archived','removed')",
            (class_code,),
        ).fetchall()
    return {str(row["qid"]) for row in rows}


def archived_review_list(class_code):
    """Return archived review metadata, newest first."""
    with conn() as c:
        rows = c.execute(
            "SELECT qid, archived_at, reason FROM review_archive "
            "WHERE class_code=? AND status='archived' "
            "ORDER BY archived_at DESC, id DESC",
            (class_code,),
        ).fetchall()
    return [dict(row) for row in rows]


def topics():
    chapters = chapters_tree()
    with conn() as c:
        lv_rows = c.execute("SELECT kp_main, level, COUNT(*) n FROM questions "
                            "WHERE deleted_at IS NULL AND proof_state='rendered' "
                            "GROUP BY kp_main, level").fetchall()
        meta_rows = c.execute("SELECT source, type, COUNT(*) n FROM questions "
                              "WHERE deleted_at IS NULL AND proof_state='rendered' "
                              "GROUP BY source, type").fetchall()
        question_count = int(
            c.execute(
                "SELECT COUNT(*) FROM questions "
                "WHERE deleted_at IS NULL AND proof_state='rendered'"
            ).fetchone()[0]
        )
    per_kp_lv, per_kp = {}, {}
    for r in lv_rows:
        kp = r["kp_main"]
        if not kp:
            continue
        arr = per_kp_lv.setdefault(kp, [0] * LEVELS)
        lv = int(r["level"] or 0)
        if 0 <= lv < LEVELS:
            arr[lv] += r["n"]
        per_kp[kp] = per_kp.get(kp, 0) + r["n"]

    src_count = {key: 0 for key, _ in SOURCE_GROUPS}
    src_count[OTHER_SOURCE_GROUP[0]] = 0
    type_count = {}
    for r in meta_rows:
        src_count[_source_group(r["source"])] += r["n"]
        type_count[r["type"]] = type_count.get(r["type"], 0) + r["n"]

    def merge(kps):
        arr = [0] * LEVELS
        for k in kps:
            for i, v in enumerate(per_kp_lv.get(k, [0] * LEVELS)):
                arr[i] += v
        return arr

    def hist_json(arr):
        return [{"level": i, "count": arr[i]} for i in range(LEVELS)]

    out, total_lv = [], [0] * LEVELS
    for ch in chapters:
        children, ch_kps = [], []
        for sec in ch["children"]:
            kps = sec["kps"]
            ch_kps += kps
            sec_arr = merge(kps)
            children.append({
                "name": sec["name"],
                "section": sec["name"],
                "kp": kps[0] if kps else "",
                "count": sum(sec_arr),
                "level_hist": hist_json(sec_arr),
                "kps": [{"kp": k, "count": per_kp.get(k, 0),
                         "level_hist": hist_json(per_kp_lv.get(k, [0] * LEVELS))} for k in kps],
            })
        ch_arr = merge(ch_kps)
        for i in range(LEVELS):
            total_lv[i] += ch_arr[i]
        out.append({"name": ch["name"], "chapter": ch["name"], "count": sum(ch_arr),
                    "level_hist": hist_json(ch_arr), "children": children})

    sources = [
        {"key": key, "label": label, "count": src_count[key]}
        for key, label in SOURCE_GROUPS if src_count[key]
    ]
    if src_count[OTHER_SOURCE_GROUP[0]]:
        sources.append({
            "key": OTHER_SOURCE_GROUP[0],
            "label": OTHER_SOURCE_GROUP[1],
            "count": src_count[OTHER_SOURCE_GROUP[0]],
        })

    return {
        "chapters": out,
        "kps": [{"kp": k, "count": v, "level_hist": hist_json(per_kp_lv.get(k, [0] * LEVELS))}
                for k, v in sorted(per_kp.items(), key=lambda x: -x[1])],
        "sources": sources,
        "types": [{"type": k, "count": v} for k, v in sorted(type_count.items(), key=lambda x: -x[1])],
        "level_hist": hist_json(total_lv),
        "total": sum(total_lv),
        "question_count": question_count,
        "practice_counts": practice_counts(),
    }


def make_qid(kp, stem):
    meta = kp_meta(kp) if kp else {}
    grade = int(meta.get("grade") or 1)
    chapter = (meta.get("chapter") or "")
    ch_no = "00"
    for i, ch in enumerate(chapters_tree(), start=1):
        if ch["name"] == chapter:
            ch_no = "%02d" % i
            break
    h = hashlib.md5((stem or "").strip().encode("utf-8")).hexdigest()
    tail = int(h[:6], 16) % 10000
    return "GS%d-%s-%04d" % (grade, ch_no, tail)


def _stem_compare_key(stem):
    text = unicodedata.normalize("NFKC", str(stem or ""))
    text = re.sub(r"\\[,!;]", "", text)
    text = re.sub(r"\\(?:dfrac|tfrac)\b", r"\\frac", text)
    text = re.sub(r"\\(?:left|right)\b", "", text)
    while re.search(r"\\text\s*\{([^{}]*)\}", text):
        text = re.sub(r"\\text\s*\{([^{}]*)\}", r"\1", text)
    return re.sub(r"\s+", "", text)


def _upsert_question(c, d):
    """执行 upsert，返回 (created, hit_id)，不自行提交事务。"""
    key = _stem_compare_key(d.get("stem"))
    kp = d.get("kp_main") or ""
    existing = c.execute(
        "SELECT id,stem FROM questions "
        "WHERE IFNULL(kp_main,'')=? AND deleted_at IS NULL",
        (kp,),
    ).fetchall()
    for row in existing:
        if _stem_compare_key(row["stem"]) != key:
            continue
        images = d.get("images")
        if images:
            encoded = json.dumps(images, ensure_ascii=False)
            c.execute(
                "UPDATE questions SET images=? WHERE id=? AND images<>?",
                (encoded, row["id"], encoded),
            )
        return False, row["id"]
    if d.get("id"):
        for _ in range(50):
            row = c.execute(
                "SELECT stem,deleted_at FROM questions WHERE id=?",
                (d["id"],),
            ).fetchone()
            if row is None:
                break
            same_stem = (
                (row["stem"] or "").strip() == (d.get("stem") or "").strip()
            )
            is_deleted = row["deleted_at"] is not None
            if same_stem and not is_deleted:
                images = d.get("images")
                if images:
                    c.execute(
                        "UPDATE questions SET images=? WHERE id=? AND images<>?",
                        (json.dumps(images, ensure_ascii=False), d["id"],
                         json.dumps(images, ensure_ascii=False)))
                return False, d["id"]
            if same_stem and is_deleted:
                stamp = now_str()
                values = (
                    d["stem"],
                    json.dumps(d.get("options") or [], ensure_ascii=False),
                    d["answer"],
                    json.dumps(d.get("solution") or [], ensure_ascii=False),
                    d.get("kp_main"),
                    json.dumps(d.get("kp_rel") or [], ensure_ascii=False),
                    int(d.get("level", 2)),
                    d.get("level_fit"),
                    d.get("type") or "calc",
                    d.get("source"),
                    d.get("exam_year"),
                    d.get("exam_type"),
                    d.get("exam_org"),
                    d.get("origin") or "official",
                    d.get("origin_user"),
                    d.get("proof_state") or "rendered",
                    d.get("created_at") or stamp,
                    d.get("updated_at") or stamp,
                    json.dumps(
                        d.get("stats") or {
                            "attempts": 0,
                            "correct_rate": None,
                            "level_fit": None,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(d.get("images") or [], ensure_ascii=False),
                    d["id"],
                )
                restored = c.execute(
                    "UPDATE questions SET "
                    "stem=?,options=?,answer=?,solution=?,kp_main=?,kp_rel=?,"
                    "level=?,level_fit=?,type=?,source=?,exam_year=?,exam_type=?,"
                    "exam_org=?,origin=?,origin_user=?,"
                    "proof_state=?,created_at=?,updated_at=?,stats=?,images=?,"
                    "deleted_at=NULL WHERE id=? AND deleted_at IS NOT NULL",
                    values,
                )
                if restored.rowcount != 1:
                    raise RuntimeError("已删除题号 %s 恢复失败" % d["id"])
                return True, d["id"]
            head, tail = d["id"].rsplit("-", 1)
            try:
                d["id"] = "%s-%04d" % (head, (int(tail) + 1) % 10000)
            except ValueError:
                d["id"] = d["id"] + "X"
        else:
            raise RuntimeError("题号连续碰撞，放弃写入：%s" % d.get("stem", "")[:40])
    inserted = c.execute(
        "INSERT INTO questions(id,stem,options,answer,solution,kp_main,kp_rel,level,level_fit,"
        "type,source,exam_year,exam_type,exam_org,origin,origin_user,proof_state,"
        "created_at,updated_at,stats,images) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["id"], d["stem"], json.dumps(d.get("options") or [], ensure_ascii=False),
         d["answer"], json.dumps(d.get("solution") or [], ensure_ascii=False),
         d.get("kp_main"), json.dumps(d.get("kp_rel") or [], ensure_ascii=False),
         int(d.get("level", 2)), d.get("level_fit"), d.get("type") or "calc",
         d.get("source"), d.get("exam_year"), d.get("exam_type"),
         d.get("exam_org"), d.get("origin") or "official", d.get("origin_user"),
         d.get("proof_state") or "rendered",
         d.get("created_at") or now_str(), d.get("updated_at") or now_str(),
         json.dumps(d.get("stats") or {"attempts": 0, "correct_rate": None, "level_fit": None},
                    ensure_ascii=False),
         json.dumps(d.get("images") or [], ensure_ascii=False)))
    if inserted.rowcount != 1:
        raise RuntimeError("题号 %s 写库未生效" % d["id"])
    return True, d["id"]


def upsert_question(d, connection=None, with_hit=False):
    """按 id 幂等写入。

    · 同 id + 同题干  → 视为重复导入，返回 False（幂等）
    · 同 id + 不同题干 → 题号撞车，换一个号再写入（绝不静默吞掉数据）

    connection 仅供批量导入复用连接；不传时保持原有的单次写入语义。
    with_hit=True 时返回 (created, hit_id)，供导入报错指出命中的旧题号。
    """
    if connection is not None:
        result = _upsert_question(connection, d)
    else:
        init_db()
        with conn() as c:
            result = _upsert_question(c, d)
    return result if with_hit else result[0]


def create_import_batch(batch_id, actor, file, qids, connection=None):
    def _insert(c):
        c.execute(
            "INSERT INTO import_batches(id,actor,file,qids,created_at) VALUES(?,?,?,?,?)",
            (str(batch_id), str(actor or ""), str(file or ""),
             json.dumps(list(qids or []), ensure_ascii=False), now_str()),
        )

    if connection is not None:
        _insert(connection)
        return
    with conn() as c:
        _insert(c)


def create_import_preview(
    token,
    actor,
    filename,
    questions,
    created_at=None,
    items=None,
    kps=None,
    need_new_count=0,
    sheets_read=None,
    sheets_skipped=None,
    connection=None,
):
    payload = questions
    if items is not None:
        payload = {
            "questions": questions,
            "items": list(items),
            "kps": list(kps or []),
            "need_new_count": int(need_new_count or 0),
            "sheets_read": list(sheets_read or []),
            "sheets_skipped": list(sheets_skipped or []),
        }
    def _insert(c):
        c.execute(
            "INSERT INTO import_preview(token,actor,filename,payload,created_at,used_at) "
            "VALUES(?,?,?,?,?,NULL)",
            (
                str(token),
                str(actor or ""),
                str(filename or ""),
                json.dumps(payload, ensure_ascii=False),
                float(created_at if created_at is not None else time.time()),
            ),
        )

    if connection is not None:
        _insert(connection)
        return
    with conn() as c:
        _insert(c)


def get_import_preview(token):
    with conn() as c:
        row = c.execute(
            "SELECT token,actor,filename,payload,created_at,used_at "
            "FROM import_preview WHERE token=?",
            (str(token),),
        ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("questions"), dict)
        and isinstance(payload.get("items"), list)
    ):
        questions = payload["questions"]
        items = payload["items"]
        kps = payload.get("kps") if isinstance(payload.get("kps"), list) else []
        need_new_count = int(payload.get("need_new_count") or 0)
        sheets_read = (
            payload.get("sheets_read")
            if isinstance(payload.get("sheets_read"), list)
            else []
        )
        sheets_skipped = (
            payload.get("sheets_skipped")
            if isinstance(payload.get("sheets_skipped"), list)
            else []
        )
    else:
        questions = payload
        items = []
        kps = []
        need_new_count = 0
        sheets_read = []
        sheets_skipped = []
    return {
        "token": row["token"],
        "actor": row["actor"],
        "filename": row["filename"],
        "questions": questions,
        "items": items,
        "kps": kps,
        "need_new_count": need_new_count,
        "sheets_read": sheets_read,
        "sheets_skipped": sheets_skipped,
        "created_at": float(row["created_at"]),
        "used_at": None if row["used_at"] is None else float(row["used_at"]),
    }


def refresh_import_preview(token, refreshed_at=None):
    """Extend an unused preview's lifetime without changing its content."""
    now = float(refreshed_at if refreshed_at is not None else time.time())
    with conn() as c:
        return c.execute(
            "UPDATE import_preview SET created_at=? "
            "WHERE token=? AND used_at IS NULL",
            (now, str(token)),
        ).rowcount


def update_import_preview_items(
    token,
    items,
    need_new_count=None,
    questions=None,
):
    with conn() as c:
        row = c.execute(
            "SELECT payload FROM import_preview WHERE token=? AND used_at IS NULL",
            (str(token),),
        ).fetchone()
        if row is None:
            return 0
        payload = json.loads(row["payload"])
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("questions"), dict)
        ):
            payload = {"questions": payload, "kps": [], "need_new_count": 0}
        payload["items"] = list(items or [])
        if need_new_count is not None:
            payload["need_new_count"] = int(need_new_count or 0)
        if questions is not None:
            payload["questions"] = dict(questions)
        return c.execute(
            "UPDATE import_preview SET payload=? WHERE token=? AND used_at IS NULL",
            (json.dumps(payload, ensure_ascii=False), str(token)),
        ).rowcount


def mark_import_preview_used(token, used_at=None, connection=None):
    def _update(c):
        return c.execute(
            "UPDATE import_preview SET used_at=? WHERE token=? AND used_at IS NULL",
            (
                float(used_at if used_at is not None else time.time()),
                str(token),
            ),
        ).rowcount

    if connection is not None:
        return _update(connection)
    with conn() as c:
        return _update(c)


def prune_import_previews(
    older_than_seconds=IMPORT_PREVIEW_RETENTION_SECONDS,
    now=None,
):
    cutoff = float(now if now is not None else time.time()) - float(older_than_seconds)
    with conn() as c:
        return c.execute(
            "DELETE FROM import_preview WHERE created_at < ?",
            (cutoff,),
        ).rowcount


def undo_import_batch(batch_id):
    """删除批次记录的本次新建题；重复撤销返回 0，不报错。"""
    with conn() as c:
        row = c.execute("SELECT qids FROM import_batches WHERE id=?",
                        (str(batch_id),)).fetchone()
        if not row:
            return 0
        qids = _loads(row["qids"], [])
        removed = 0
        if qids:
            marks = ",".join("?" * len(qids))
            related = (
                ("attempts", "question_id"), ("user_hidden", "question_id"),
                ("practice_reasons", "question_id"), ("favorites", "question_id"),
                ("wrongbook_dismissed", "question_id"), ("kp_reports", "question_id"),
                ("review_archive", "qid"),
            )
            for table, column in related:
                c.execute("DELETE FROM %s WHERE %s IN (%s)" % (table, column, marks), qids)
            removed = c.execute(
                "DELETE FROM questions WHERE id IN (%s)" % marks, qids
            ).rowcount
        c.execute("DELETE FROM import_batches WHERE id=?", (str(batch_id),))
    return removed


def insert_question(d):
    """返回 (id, created)。created=False 表示题干重复、没有写入。"""
    d = dict(d)
    if not d.get("id"):
        d["id"] = make_qid(d.get("kp_main"), d.get("stem", ""))
    d.setdefault("proof_state", "rendered")
    d.setdefault("created_at", now_str())
    d.setdefault("updated_at", now_str())
    created = upsert_question(d)
    return d["id"], created


def update_question(qid, patch, actor="admin", role="admin", log=True):
    allowed = (
        "stem", "options", "answer", "solution", "kp_main", "kp_rel", "level",
        "level_fit", "source", "exam_year", "exam_type", "exam_org", "type",
        "proof_state", "deleted_at", "images",
    )
    patch = dict(patch or {})
    if "kp_main" in patch and not str(patch.get("kp_main") or "").strip():
        patch["kp_main"] = None
        patch.setdefault("proof_state", "pending")
    with conn() as c:
        row = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
        if not row:
            return None
        cur = row_to_question(row, with_solution=True)
        changed, old, new = [], {}, {}
        sets, args = [], []
        for k in allowed:
            if k not in patch:
                continue
            if patch[k] is None and k not in (
                "kp_main", "level_fit", "deleted_at", "exam_year", "exam_type",
                "exam_org",
            ):
                continue
            v = patch[k]
            if k in ("options", "solution", "kp_rel", "images"):
                v = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, tuple)) else v
            if str(v) == str(json.dumps(cur.get(k), ensure_ascii=False)
                             if k in ("options", "solution", "kp_rel", "images") else cur.get(k)):
                continue
            changed.append(k)
            old[k] = cur.get(k)
            new[k] = patch[k]
            sets.append("%s=?" % k)
            args.append(int(v) if k == "level" else v)
        if not changed:
            return cur
        updated_at = _next_question_updated_at(c)
        sets.append("updated_at=?")
        args.append(updated_at)
        c.execute("UPDATE questions SET " + ",".join(sets) + " WHERE id=?", args + [qid])
        if log:
            c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                      " VALUES(?,?,?,?,?,?,?)",
                      (qid, str(actor), role, json.dumps(changed, ensure_ascii=False),
                       json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False), now_str()))
    return get_question(qid)


def offline_question(qid, reason="", actor="admin", role="admin"):
    with conn() as c:
        row = c.execute("SELECT proof_state FROM questions WHERE id=?", (qid,)).fetchone()
        old_state = row["proof_state"] if row else None
        c.execute("UPDATE questions SET proof_state='offline', updated_at=? WHERE id=?", (now_str(), qid))
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), role, json.dumps(["proof_state"], ensure_ascii=False),
                   json.dumps({"proof_state": old_state}, ensure_ascii=False),
                   json.dumps({"proof_state": "offline", "reason": reason or ""}, ensure_ascii=False),
                   now_str()))
    return get_question(qid)


def restore_question(qid, actor="admin", role="admin"):
    q = get_question(qid)
    if q and not (q.get("kp_main") or "").strip():
        return None
    with conn() as c:
        row = c.execute("SELECT proof_state FROM questions WHERE id=?", (qid,)).fetchone()
        old_state = row["proof_state"] if row else None
        c.execute("UPDATE questions SET proof_state='rendered', updated_at=? WHERE id=?", (now_str(), qid))
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), role, json.dumps(["proof_state"], ensure_ascii=False),
                   json.dumps({"proof_state": old_state}, ensure_ascii=False),
                   json.dumps({"proof_state": "rendered"}, ensure_ascii=False), now_str()))
    return get_question(qid)


def edit_logs(qid):
    with conn() as c:
        rows = c.execute("SELECT * FROM edit_log WHERE question_id=? ORDER BY created_at DESC, id DESC",
                         (qid,)).fetchall()
    return [{"id": r["id"], "actor": r["actor"], "role": r["role"],
             "fields": _loads(r["fields"], []), "old_value": _loads(r["old_value"], {}),
             "new_value": _loads(r["new_value"], {}), "created_at": r["created_at"]} for r in rows]


def _flag_subset(raw):
    try:
        stats = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(stats, dict):
        return {}
    keys = (
        "scan",
        "formula_risk",
        "formula_checked",
        "formula_marks",
        "formula_collapsed",
        "answer_source",
        "solution_source",
        "needs_review",
    )
    return {key: stats[key] for key in keys if key in stats}


def question_flags(qid):
    """读出一道题的扫描/公式标记（给审核闸门用）。"""
    with conn() as c:
        row = c.execute("SELECT stats FROM questions WHERE id=?", (qid,)).fetchone()
    return _flag_subset(row["stats"]) if row else {}


def set_question_flag(qid, key, value):
    """把单个标记写进 stats，不动其它字段。"""
    with conn() as c:
        row = c.execute("SELECT stats FROM questions WHERE id=?", (qid,)).fetchone()
        if not row:
            return False
        try:
            stats = json.loads(row["stats"] or "{}")
        except (TypeError, ValueError):
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        stats[str(key)] = value
        c.execute("UPDATE questions SET stats=? WHERE id=?",
                  (json.dumps(stats, ensure_ascii=False), qid))
    return True


def pending_queue():
    with conn() as c:
        rows = c.execute("SELECT * FROM questions WHERE deleted_at IS NULL "
                         "AND (proof_state IN ('pending','proofed','offline') "
                         "OR (proof_state='rendered' "
                         "AND (kp_main IS NULL OR TRIM(kp_main)=''))) "
                         "ORDER BY updated_at DESC").fetchall()
    items = []
    for row in rows:
        item = row_to_question(row, with_solution=True, stats={})
        flags = _flag_subset(row["stats"])
        if flags:
            item["scan_flags"] = flags
        items.append(item)
    return items


def deleted_questions():
    with conn() as c:
        rows = c.execute("SELECT * FROM questions WHERE deleted_at IS NOT NULL "
                         "ORDER BY deleted_at DESC, id ASC").fetchall()
    return [row_to_question(r, with_solution=True, stats={}) for r in rows]


def rejected_questions():
    with conn() as c:
        rows = c.execute("SELECT * FROM questions "
                         "WHERE proof_state = 'rejected' AND deleted_at IS NULL "
                         "ORDER BY updated_at DESC").fetchall()
    return [row_to_question(r, with_solution=True, stats={}) for r in rows]


def practice_counts():
    """Return the practice/total split with one shared invariant."""
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN proof_state='rendered'"
            " AND kp_main IS NOT NULL AND TRIM(kp_main)<>''"
            " THEN 1 ELSE 0 END) AS practice,"
            " SUM(CASE WHEN proof_state='rejected' THEN 1 ELSE 0 END) AS rejected,"
            " SUM(CASE WHEN proof_state='rendered'"
            " AND (kp_main IS NULL OR TRIM(kp_main)='')"
            " THEN 1 ELSE 0 END) AS rendered_without_kp,"
            " SUM(CASE WHEN proof_state IN ('pending','proofed')"
            " THEN 1 ELSE 0 END) AS pending,"
            " SUM(CASE WHEN proof_state='offline' THEN 1 ELSE 0 END) AS offline"
            " FROM questions WHERE deleted_at IS NULL"
        ).fetchone()
    total = int(row["total"] or 0)
    practice = int(row["practice"] or 0)
    result = {
        "total": total,
        "practice": practice,
        "needs_attention": max(0, total - practice),
        "rejected": int(row["rejected"] or 0),
        "rendered_without_kp": int(row["rendered_without_kp"] or 0),
        "pending": int(row["pending"] or 0),
        "offline": int(row["offline"] or 0),
    }
    result["split_total"] = result["practice"] + result["needs_attention"]
    return result


def apply_formula_delimiter_repairs(updates, actor="admin", role="admin"):
    """Atomically save delimiter repairs plus recomputed proof states."""
    saved = []
    stamp = now_str()
    with conn() as c:
        for raw in updates or []:
            update = dict(raw)
            qid = str(update.get("id") or "").strip()
            patch = update.get("patch")
            if not qid or not isinstance(patch, dict) or not patch:
                continue
            row = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
            if row is None:
                continue
            current = row_to_question(row, with_solution=True, stats={})
            old_values = {field: current.get(field) for field in patch}
            fields = list(patch)
            values = []
            for field in fields:
                value = patch[field]
                if field in ("solution", "options"):
                    value = json.dumps(value or [], ensure_ascii=False)
                values.append(value)
            c.execute(
                "UPDATE questions SET "
                + ",".join("%s=?" % field for field in fields)
                + ",updated_at=? WHERE id=?",
                values + [stamp, qid],
            )
            note = str(update.get("reason") or "").strip()
            c.execute(
                "INSERT INTO edit_log"
                "(question_id,actor,role,fields,old_value,new_value,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    qid,
                    str(actor),
                    role,
                    json.dumps(fields, ensure_ascii=False),
                    json.dumps(old_values, ensure_ascii=False),
                    json.dumps(
                        {**patch, "reason": note} if note else patch,
                        ensure_ascii=False,
                    ),
                    stamp,
                ),
            )
            saved.append(qid)
    return saved


def soft_delete_question(qid, actor="admin", role="admin"):
    with conn() as c:
        row = c.execute("SELECT deleted_at FROM questions WHERE id=?", (qid,)).fetchone()
        if not row:
            return None
        if row["deleted_at"]:
            return get_question(qid)
        stamp = now_str()
        c.execute("UPDATE questions SET deleted_at=?, updated_at=? WHERE id=?",
                  (stamp, stamp, qid))
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), role, json.dumps(["deleted_at"], ensure_ascii=False),
                   json.dumps({"deleted_at": None}, ensure_ascii=False),
                   json.dumps({"deleted_at": stamp}, ensure_ascii=False), stamp))
    return get_question(qid)


def undelete_question(qid, actor="admin", role="admin"):
    with conn() as c:
        row = c.execute("SELECT deleted_at FROM questions WHERE id=?", (qid,)).fetchone()
        if not row:
            return None
        if not row["deleted_at"]:
            return get_question(qid)
        old_deleted = row["deleted_at"]
        stamp = now_str()
        c.execute("UPDATE questions SET deleted_at=NULL, updated_at=? WHERE id=?",
                  (stamp, qid))
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), role, json.dumps(["deleted_at"], ensure_ascii=False),
                   json.dumps({"deleted_at": old_deleted}, ensure_ascii=False),
                   json.dumps({"deleted_at": None}, ensure_ascii=False), stamp))
    return get_question(qid)


def hard_delete_question(qid, actor="admin"):
    with conn() as c:
        row = c.execute("SELECT deleted_at, proof_state FROM questions WHERE id=?",
                        (qid,)).fetchone()
        if not row:
            return False
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), "admin",
                   json.dumps(["question"], ensure_ascii=False),
                   json.dumps({"deleted_at": row["deleted_at"],
                               "proof_state": row["proof_state"]}, ensure_ascii=False),
                   json.dumps({"hard_deleted": True}, ensure_ascii=False), now_str()))
        c.execute("DELETE FROM attempts WHERE question_id=?", (qid,))
        c.execute("DELETE FROM user_hidden WHERE question_id=?", (qid,))
        c.execute("DELETE FROM practice_reasons WHERE question_id=?", (qid,))
        c.execute("DELETE FROM questions WHERE id=?", (qid,))
    return True


def set_proof_state(qid, state, actor="admin", role="admin", note=""):
    with conn() as c:
        row = c.execute("SELECT proof_state FROM questions WHERE id=?", (qid,)).fetchone()
        old_state = row["proof_state"] if row else None
        c.execute("UPDATE questions SET proof_state=?, updated_at=? WHERE id=?", (state, now_str(), qid))
        c.execute("INSERT INTO edit_log(question_id,actor,role,fields,old_value,new_value,created_at)"
                  " VALUES(?,?,?,?,?,?,?)",
                  (qid, str(actor), role, json.dumps(["proof_state"], ensure_ascii=False),
                   json.dumps({"proof_state": old_state}, ensure_ascii=False),
                   json.dumps({"proof_state": state, "note": note or ""}, ensure_ascii=False),
                   now_str()))
    return True


# ------------------------------------------------------------------ 作答
def add_attempt(user_id, question_id, result, error_type="none", seconds=0,
                viewed_solution=False, source="practice", update_learning=True):
    """写一次作答；同时更新 kp_stats、mastery、level_fit 校准。返回 {mastery, kp}。"""
    from app import recommend as rec
    with conn() as c:
        cur = c.execute(
                        "INSERT INTO attempts(user_id,question_id,result,error_type,seconds,"
                        "viewed_solution,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (_uid(user_id), question_id, result, error_type or "none",
                         int(seconds or 0), 1 if viewed_solution else 0,
                         source or "practice", now_str()))
        attempt_id = cur.lastrowid
        q = c.execute("SELECT kp_main, level_fit, level FROM questions WHERE id=?", (question_id,)).fetchone()
        kp = q["kp_main"] if q else None
        if kp:
            c.execute("INSERT INTO kp_stats(kp,attempts,correct) VALUES(?,1,?) "
                      "ON CONFLICT(kp) DO UPDATE SET attempts=attempts+1, correct=correct+excluded.correct",
                      (kp, 1 if result == "right" else 0))
        mrow = c.execute("SELECT value FROM mastery WHERE user_id=? AND kp=?",
                         (_uid(user_id), kp)).fetchone() if kp else None
        before = mrow["value"] if mrow else 0.5
        signal = 1.0 if result == "right" else 0.0
        if result == "right" and viewed_solution:
            signal = 0.5   # 答对但靠看了解析，说明还不牢，按半个对算
        after = rec.update_mastery(before, [signal]) if update_learning else before
        if kp and update_learning:
            c.execute("INSERT INTO mastery(user_id,kp,value,updated_at) VALUES(?,?,?,?) "
                      "ON CONFLICT(user_id,kp) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                      (_uid(user_id), kp, after, now_str()))
        # 难度校准：同题作答 ≥30 次后用实测正确率反推 level_fit；顺带回写 stats
        st = c.execute("SELECT COUNT(*) n, SUM(CASE WHEN result='right' THEN 1 ELSE 0 END) ok "
                       "FROM attempts WHERE question_id=?", (question_id,)).fetchone()
        n_all = st["n"] or 0
        ok_all = st["ok"] or 0
        fit = None
        if n_all >= 30:
            rate = ok_all / n_all
            lv = q["level"] if q else 2
            fit = round(min(5.0, max(0.0, lv + (0.75 - rate) * 4)), 1)
            c.execute("UPDATE questions SET level_fit=? WHERE id=?", (fit, question_id))
        c.execute("UPDATE questions SET stats=? WHERE id=?",
                  (json.dumps({"attempts": int(n_all),
                               "correct_rate": round(ok_all / n_all, 4) if n_all else None,
                               "level_fit": fit}, ensure_ascii=False), question_id))
    return {"kp": kp, "mastery": round(after, 4), "attempt_id": attempt_id}


def set_attempt_viewed(attempt_id, user_id):
    """作答之后再点开解析：补记 viewed_solution（不改对错、不新增作答）。"""
    with conn() as c:
        cur = c.execute("UPDATE attempts SET viewed_solution=1 WHERE id=? AND user_id=?",
                        (int(attempt_id), _uid(user_id)))
        return cur.rowcount > 0


def attempts_of(user_id, limit=1000):
    with conn() as c:
        rows = c.execute("SELECT * FROM attempts WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                         (_uid(user_id), limit)).fetchall()
    return [dict(r) for r in rows]


def _leaderboard_date(snapshot_date=None):
    if snapshot_date is None or str(snapshot_date).strip() == "":
        return today_str()
    value = str(snapshot_date).strip()
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("date 必须是 YYYY-MM-DD") from exc
    if parsed.strftime("%Y-%m-%d") != value:
        raise ValueError("date 必须是 YYYY-MM-DD")
    return value


def _leaderboard_nickname(nickname, user_id):
    value = str(nickname or "").strip()
    if value:
        return value
    try:
        suffix = str(abs(int(user_id)))[-2:]
    except (TypeError, ValueError):
        suffix = "0"
    return "同学" + suffix


def leaderboard_snapshot_exists(snapshot_date=None):
    snapshot_date = _leaderboard_date(snapshot_date)
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM leaderboard_daily WHERE snapshot_date=? LIMIT 1",
            (snapshot_date,),
        ).fetchone()
    return row is not None


def rebuild_leaderboard(snapshot_date=None):
    """Rebuild one daily leaderboard snapshot from attempts through that date."""
    snapshot_date = _leaderboard_date(snapshot_date)
    next_day = (
        datetime.strptime(snapshot_date, "%Y-%m-%d") + timedelta(days=1)
    ).strftime("%Y-%m-%d")
    computed_at = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    started = time.monotonic()

    level_score = (
        "CASE COALESCE(CAST(q.level AS INTEGER), 2) "
        "WHEN 0 THEN 0.6 WHEN 1 THEN 0.8 WHEN 2 THEN 1.0 "
        "WHEN 3 THEN 1.3 WHEN 4 THEN 1.7 ELSE 2.2 END"
    )
    with conn() as c:
        rows = c.execute(
            "WITH ranked AS ("
            "  SELECT a.id, a.user_id, a.question_id, a.result,"
            "         ROW_NUMBER() OVER ("
            "           PARTITION BY a.user_id, a.question_id"
            "           ORDER BY COALESCE(a.created_at, '') DESC, a.id DESC"
            "         ) AS row_num"
            "  FROM attempts a"
            "  WHERE a.user_id IS NOT NULL"
            "    AND a.created_at IS NOT NULL"
            "    AND a.created_at < ?"
            "), latest AS ("
            "  SELECT user_id, question_id, result"
            "  FROM ranked WHERE row_num=1"
            "), scored AS ("
            "  SELECT latest.user_id, latest.result, "
            + level_score + " AS base_score "
            "  FROM latest JOIN questions q ON q.id=latest.question_id"
            ") "
            "SELECT scored.user_id, users.nickname,"
            "       COUNT(*) AS done_count,"
            "       SUM(CASE WHEN scored.result='right' THEN 1 ELSE 0 END) "
            "         AS correct_count,"
            "       SUM(CASE WHEN scored.result='right'"
            "                THEN scored.base_score"
            "                ELSE scored.base_score * 0.3 END) AS weighted_score "
            "FROM scored LEFT JOIN users ON users.id=scored.user_id "
            "GROUP BY scored.user_id, users.nickname",
            (next_day,),
        ).fetchall()

        ranked = []
        for row in rows:
            done_count = int(row["done_count"] or 0)
            correct_count = int(row["correct_count"] or 0)
            accuracy = correct_count / done_count if done_count else 0.0
            weighted_score = max(0.0, float(row["weighted_score"] or 0.0))
            ranked.append(
                {
                    "user_id": int(row["user_id"]),
                    "nickname": _leaderboard_nickname(
                        row["nickname"], row["user_id"]
                    ),
                    "done_count": done_count,
                    "correct_count": correct_count,
                    "accuracy": round(accuracy, 4),
                    "weighted_score": round(weighted_score, 4),
                    "_sort_score": weighted_score,
                }
            )

        ranked.sort(
            key=lambda item: (
                -item["_sort_score"],
                -item["correct_count"],
                item["user_id"],
            )
        )

        c.execute(
            "DELETE FROM leaderboard_daily WHERE snapshot_date=?",
            (snapshot_date,),
        )
        c.executemany(
            "INSERT INTO leaderboard_daily("
            "snapshot_date,user_id,nickname,done_count,correct_count,"
            "accuracy,weighted_score,rank,computed_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (
                    snapshot_date,
                    item["user_id"],
                    item["nickname"],
                    item["done_count"],
                    item["correct_count"],
                    item["accuracy"],
                    item["weighted_score"],
                    index,
                    computed_at,
                )
                for index, item in enumerate(ranked, start=1)
            ],
        )

    return {
        "snapshot_date": snapshot_date,
        "rows": len(ranked),
        "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        "computed_at": computed_at,
    }


class LeaderboardCloudError(RuntimeError):
    """Raised when the upstream class leaderboard cannot be loaded."""


def _cloud_class_leaderboard(limit, user_id, class_code):
    params = {"limit": limit, "class_code": class_code}
    if user_id is not None:
        params["user_id"] = user_id
    try:
        response = requests.get(LEADERBOARD_CLOUD_URL, params=params, timeout=60)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise LeaderboardCloudError("云端排行榜暂时拿不到，请稍后再试") from exc
    if not isinstance(payload, dict):
        raise LeaderboardCloudError("云端排行榜返回格式不正确")
    payload["scope"] = "class"
    payload["class_code"] = payload.get("class_code") or class_code
    return payload


def leaderboard(limit=20, user_id=None, scope="global", class_code=""):
    """Read the latest precomputed snapshot; never aggregate attempts at read time."""
    limit = max(1, min(100, int(limit or 20)))
    try:
        wanted_user_id = int(user_id) if user_id is not None else None
    except (TypeError, ValueError):
        wanted_user_id = None
    normalized_scope = str(scope or "global").strip().lower()
    normalized_class_code = str(class_code or "").strip().upper()
    if normalized_scope == "class" and normalized_class_code:
        return _cloud_class_leaderboard(
            limit,
            wanted_user_id,
            normalized_class_code,
        )

    with conn() as c:
        summary = c.execute(
            "SELECT snapshot_date, MAX(computed_at) AS computed_at, "
            "       COUNT(*) AS total_users "
            "FROM leaderboard_daily "
            "WHERE snapshot_date = ("
            "  SELECT MAX(snapshot_date) FROM leaderboard_daily"
            ") "
            "GROUP BY snapshot_date"
        ).fetchone()
        if summary is None or int(summary["total_users"] or 0) == 0:
            return {
                "snapshot_date": None,
                "computed_at": None,
                "total_users": 0,
                "items": [],
                "me": None,
            }

        snapshot_date = summary["snapshot_date"]
        item_rows = c.execute(
            "SELECT user_id, nickname, done_count, correct_count, accuracy, "
            "       weighted_score, rank "
            "FROM leaderboard_daily "
            "WHERE snapshot_date=? ORDER BY rank LIMIT ?",
            (snapshot_date, limit),
        ).fetchall()
        me_row = None
        if wanted_user_id is not None:
            me_row = c.execute(
                "SELECT nickname, done_count, correct_count, accuracy, "
                "       weighted_score, rank "
                "FROM leaderboard_daily "
                "WHERE snapshot_date=? AND user_id=?",
                (snapshot_date, wanted_user_id),
            ).fetchone()

    items = []
    for row in item_rows:
        items.append(
            {
                "rank": int(row["rank"]),
                "nickname": _leaderboard_nickname(
                    row["nickname"], row["user_id"]
                ),
                "done_count": int(row["done_count"]),
                "correct_count": int(row["correct_count"]),
                "accuracy": float(row["accuracy"]),
                "weighted_score": float(row["weighted_score"]),
                "is_me": (
                    wanted_user_id is not None
                    and int(row["user_id"]) == wanted_user_id
                ),
            }
        )

    me = None
    if me_row is not None:
        me = {
            "rank": int(me_row["rank"]),
            "nickname": _leaderboard_nickname(
                me_row["nickname"], wanted_user_id
            ),
            "done_count": int(me_row["done_count"]),
            "correct_count": int(me_row["correct_count"]),
            "accuracy": float(me_row["accuracy"]),
            "weighted_score": float(me_row["weighted_score"]),
        }

    return {
        "snapshot_date": summary["snapshot_date"],
        "computed_at": summary["computed_at"],
        "total_users": int(summary["total_users"] or 0),
        "items": items,
        "me": me,
    }


def receive_sync(class_code, device_uuid, nickname, attempts):
    """Store one student submission atomically and deduplicate by device+attempt."""
    received_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    accepted = 0
    with conn() as c:
        c.execute(
            "INSERT INTO sync_devices("
            "device_uuid,class_code,nickname,attempts_count,first_at,last_at"
            ") VALUES(?,?,?,0,?,?) "
            "ON CONFLICT(device_uuid) DO UPDATE SET "
            "class_code=excluded.class_code,nickname=excluded.nickname,last_at=excluded.last_at",
            (device_uuid, class_code, nickname, received_at, received_at),
        )
        for item in attempts:
            cur = c.execute(
                "INSERT OR IGNORE INTO sync_attempts("
                "device_uuid,attempt_id,class_code,qid,correct,use_sec,ts,received_at"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    device_uuid,
                    str(item.get("attempt_id") or ""),
                    class_code,
                    str(item.get("qid") or ""),
                    item.get("correct"),
                    item.get("use_sec"),
                    item.get("ts"),
                    received_at,
                ),
            )
            accepted += max(cur.rowcount, 0)
        if accepted:
            c.execute(
                "UPDATE sync_devices SET attempts_count=COALESCE(attempts_count,0)+?, "
                "last_at=? WHERE device_uuid=?",
                (accepted, received_at, device_uuid),
            )
        total_received = c.execute(
            "SELECT COUNT(*) FROM sync_attempts WHERE class_code=?", (class_code,)
        ).fetchone()[0]
    return {
        "accepted": accepted,
        "duplicated": len(attempts) - accepted,
        "total_received": total_received,
    }


def sync_status(class_code):
    with conn() as c:
        devices = c.execute(
            "SELECT device_uuid,nickname,attempts_count,last_at FROM sync_devices "
            "WHERE class_code=? ORDER BY last_at DESC, device_uuid",
            (class_code,),
        ).fetchall()
        total_received = c.execute(
            "SELECT COUNT(*) FROM sync_attempts WHERE class_code=?", (class_code,)
        ).fetchone()[0]
    return {
        "received_count": len(devices),
        "last_received_at": devices[0]["last_at"] if devices else None,
        "total_received": total_received,
        "devices": [
            {
                "device_uuid": row["device_uuid"],
                "nickname": row["nickname"],
                "attempts": row["attempts_count"] or 0,
                "last_at": row["last_at"],
            }
            for row in devices
        ],
    }


def sync_items(class_code, limit=50):
    with conn() as c:
        rows = c.execute(
            "SELECT sa.device_uuid,sd.nickname,COUNT(*) attempts,"
            "MAX(sa.received_at) last_at "
            "FROM sync_attempts sa LEFT JOIN sync_devices sd "
            "ON sd.device_uuid=sa.device_uuid "
            "WHERE sa.class_code=? "
            "GROUP BY sa.device_uuid,sa.received_at,sd.nickname "
            "ORDER BY last_at DESC LIMIT ?",
            (class_code, max(1, min(int(limit), 50))),
        ).fetchall()
    return [dict(row) for row in rows]


def wrong_kp_counts(user_id, within_days=30):
    """{kp: 错题次数}；默认只统计最近 30 天，主知识点与上游知识点都计入。"""
    since = None
    if within_days is not None:
        since = (datetime.now() - timedelta(days=max(0, int(within_days)))).strftime(
            "%Y-%m-%d 00:00:00")
    with conn() as c:
        if since:
            rows = c.execute(
                "SELECT q.kp_main, q.kp_rel FROM attempts a "
                "JOIN questions q ON q.id=a.question_id "
                "WHERE a.user_id=? AND a.result='wrong' AND a.created_at>=? "
                "AND q.deleted_at IS NULL",
                (_uid(user_id), since)).fetchall()
        else:
            rows = c.execute(
                "SELECT q.kp_main, q.kp_rel FROM attempts a "
                "JOIN questions q ON q.id=a.question_id "
                "WHERE a.user_id=? AND a.result='wrong' AND q.deleted_at IS NULL",
                (_uid(user_id),)).fetchall()
    counts = {}
    for r in rows:
        groups = []
        if (r["kp_main"] or "").strip():
            groups.append(r["kp_main"])
        groups += [k for k in (_loads(r["kp_rel"], []) or []) if k and k not in groups]
        for kp in groups:
            counts[kp] = counts.get(kp, 0) + 1
    return counts


# --------------------------------------------------------------- 掌握度
def _mastery_signal(result, viewed_solution):
    if result != "right":
        return 0.0
    return 0.5 if viewed_solution else 1.0


def _recalc_mastery_with_conn(c, user_id, kp=None):
    from app import recommend as rec

    uid = _uid(user_id)
    if kp is None:
        c.execute("DELETE FROM mastery WHERE user_id=?", (uid,))
        rows = c.execute(
            "SELECT q.kp_main kp, a.result, a.viewed_solution, "
            "       a.created_at, a.id "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "ORDER BY a.created_at, a.id",
            (uid,),
        ).fetchall()
    else:
        c.execute("DELETE FROM mastery WHERE user_id=? AND kp=?", (uid, kp))
        rows = c.execute(
            "SELECT q.kp_main kp, a.result, a.viewed_solution, "
            "       a.created_at, a.id "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.kp_main=? "
            "ORDER BY a.created_at, a.id",
            (uid, kp),
        ).fetchall()

    signals = {}
    for row in rows:
        signals.setdefault(row["kp"], []).append(
            _mastery_signal(row["result"], row["viewed_solution"])
        )
    stamp = now_str()
    for item_kp, values in signals.items():
        value = rec.update_mastery(
            rec.PRIOR, values, alpha=rec.ALPHA
        )
        c.execute(
            "INSERT INTO mastery(user_id,kp,value,updated_at) VALUES(?,?,?,?)",
            (uid, item_kp, value, stamp),
        )
    return sorted(signals)


def recalc_mastery(user_id, kp=None):
    """按 attempts 重算掌握度。kp 为 None 时重算该用户全部知识点。"""
    with conn() as c:
        return _recalc_mastery_with_conn(c, user_id, kp)


def _recalc_kp_stats_with_conn(c, kp=None):
    if kp is None:
        c.execute("DELETE FROM kp_stats")
        rows = c.execute(
            "SELECT q.kp_main kp, COUNT(*) attempts, "
            "       SUM(CASE WHEN a.result='right' THEN 1 ELSE 0 END) correct "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "GROUP BY q.kp_main"
        ).fetchall()
    else:
        c.execute("DELETE FROM kp_stats WHERE kp=?", (kp,))
        rows = c.execute(
            "SELECT q.kp_main kp, COUNT(*) attempts, "
            "       SUM(CASE WHEN a.result='right' THEN 1 ELSE 0 END) correct "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE q.kp_main=? GROUP BY q.kp_main",
            (kp,),
        ).fetchall()
    for row in rows:
        c.execute(
            "INSERT INTO kp_stats(kp,attempts,correct) VALUES(?,?,?)",
            (row["kp"], int(row["attempts"] or 0), int(row["correct"] or 0)),
        )
    return sorted(row["kp"] for row in rows)


def recalc_kp_stats(kp=None):
    """按 attempts 重算知识点统计（kp_stats 表的 attempts / correct）。"""
    with conn() as c:
        return _recalc_kp_stats_with_conn(c, kp)


def delete_my_question(qid, user_id):
    """彻底删除学生自己导入的一道题，并在同一事务里清掉全部影响。"""
    uid = _uid(user_id)
    with conn() as c:
        row = c.execute(
            "SELECT origin,origin_user,kp_main FROM questions WHERE id=?",
            (str(qid),),
        ).fetchone()
        try:
            owner_id = int(row["origin_user"]) if row is not None else None
        except (TypeError, ValueError):
            owner_id = None
        if (
            row is None
            or row["origin"] != "student"
            or owner_id != uid
        ):
            return {
                "ok": False,
                "reason": "forbidden",
                "removed_attempts": 0,
                "recalced_kps": [],
            }

        kp = (row["kp_main"] or "").strip()
        removed_attempts = c.execute(
            "DELETE FROM attempts WHERE question_id=? AND user_id=?",
            (str(qid), uid),
        ).rowcount
        for table, column in (
            ("favorites", "question_id"),
            ("user_hidden", "question_id"),
            ("practice_reasons", "question_id"),
            ("wrongbook_dismissed", "question_id"),
            ("kp_reports", "question_id"),
            ("review_archive", "qid"),
            ("qbank_publish_state", "qid"),
            ("qbank_baseline", "qid"),
            ("qbank_global_removed", "qid"),
        ):
            c.execute(
                "DELETE FROM %s WHERE %s=?" % (table, column),
                (str(qid),),
            )
        c.execute("DELETE FROM questions WHERE id=?", (str(qid),))

        recalced = []
        if kp:
            recalced = _recalc_mastery_with_conn(c, uid, kp)
            _recalc_kp_stats_with_conn(c, kp)
        return {
            "ok": True,
            "reason": "",
            "removed_attempts": int(removed_attempts or 0),
            "recalced_kps": sorted(set(recalced)),
        }


def get_mastery(user_id, kp):
    with conn() as c:
        r = c.execute("SELECT value FROM mastery WHERE user_id=? AND kp=?", (_uid(user_id), kp)).fetchone()
    return r["value"] if r else None


def set_mastery(user_id, kp, value):
    with conn() as c:
        c.execute("INSERT INTO mastery(user_id,kp,value,updated_at) VALUES(?,?,?,?) "
                  "ON CONFLICT(user_id,kp) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                  (_uid(user_id), kp, float(value), now_str()))


def mastery_map(user_id):
    with conn() as c:
        rows = c.execute("SELECT kp, value FROM mastery WHERE user_id=?", (_uid(user_id),)).fetchall()
    return {r["kp"]: r["value"] for r in rows}


def mastery_last_days(user_id):
    """{kp: 距最近一次作答的整数天数}；没有作答记录的知识点不出现。"""
    with conn() as c:
        rows = c.execute(
            "SELECT q.kp_main kp, MAX(a.created_at) last_at "
            "FROM attempts a JOIN questions q ON q.id=a.question_id AND q.deleted_at IS NULL "
            "WHERE a.user_id=? AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "GROUP BY q.kp_main",
            (_uid(user_id),)).fetchall()
    today = datetime.now().date()
    out = {}
    for r in rows:
        try:
            last = datetime.strptime((r["last_at"] or "")[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        out[r["kp"]] = max(0, (today - last).days)
    return out


ERROR_TYPE_ALIASES = {
    "calc": "calc",
    "算错": "calc",
    "dont_know": "dont_know",
    "dont-know": "dont_know",
    "不会": "dont_know",
    "misread": "misread",
    "看错": "misread",
    "看错题": "misread",
}


def error_type_profile(user_id):
    """每个知识点的错因分布，以及最近 8 条作答中的答对占比。"""
    with conn() as c:
        rows = c.execute(
            "SELECT q.kp_main kp, a.result, a.error_type "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.kp_main IS NOT NULL AND q.kp_main<>'' "
            "ORDER BY a.created_at DESC, a.id DESC",
            (_uid(user_id),)).fetchall()
    out = {}
    for r in rows:
        kp = r["kp"]
        item = out.setdefault(kp, {
            "calc": 0, "dont_know": 0, "misread": 0, "total": 0,
            "recent_right": 0, "recent_total": 0,
        })
        if item["recent_total"] < 8:
            item["recent_total"] += 1
            if r["result"] == "right":
                item["recent_right"] += 1
        if r["result"] != "wrong" or item["total"] >= 8:
            continue
        item["total"] += 1
        kind = ERROR_TYPE_ALIASES.get(str(r["error_type"] or "").strip().lower())
        if kind:
            item[kind] += 1
    return out


# ---------------------------------------------------------------- 档案
def profile(user_id):
    from app import recommend as rec

    uid = _uid(user_id)
    with conn() as c:
        overall = c.execute(
            "SELECT COUNT(*) n, SUM(CASE WHEN a.result='right' THEN 1 ELSE 0 END) ok "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.deleted_at IS NULL", (uid,)).fetchone()
        by_level = c.execute(
            "SELECT q.level lv, COUNT(*) n, SUM(CASE WHEN a.result='right' THEN 1 ELSE 0 END) ok "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.deleted_at IS NULL GROUP BY q.level",
            (uid,)).fetchall()
        topics_rows = c.execute(
            "SELECT q.kp_main kp, COUNT(*) n, SUM(CASE WHEN a.result='right' THEN 1 ELSE 0 END) ok,"
            " SUM(CASE WHEN a.result='wrong' THEN 1 ELSE 0 END) wrong "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND q.kp_main IS NOT NULL AND q.deleted_at IS NULL "
            "GROUP BY q.kp_main", (uid,)).fetchall()
        since = (datetime.now() - timedelta(days=29)).strftime("%Y-%m-%d")
        curve_rows = c.execute(
            "SELECT substr(a.created_at,1,10) d, COUNT(*) n "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND a.created_at>=? AND q.deleted_at IS NULL "
            "GROUP BY d ORDER BY d", (uid, since)).fetchall()
        wrong_rows = c.execute(
            "SELECT q.id, q.kp_main, q.kp_rel, q.level, a.error_type, MAX(a.created_at) t "
            "FROM attempts a JOIN questions q ON q.id=a.question_id "
            "WHERE a.user_id=? AND a.result='wrong' AND q.deleted_at IS NULL "
            "GROUP BY q.id ORDER BY t DESC", (uid,)).fetchall()
        reason_rows = c.execute(
            "SELECT r.question_id, r.why, r.created_at FROM practice_reasons r "
            "JOIN questions q ON q.id=r.question_id "
            "WHERE r.user_id=? AND q.deleted_at IS NULL ORDER BY r.created_at DESC",
            (uid,)).fetchall()
    m = mastery_map(uid)
    last_days = mastery_last_days(uid)
    half_life = rec.user_half_life_days(uid)

    def mastery_fields(kp):
        raw = m.get(kp, 0.5)
        days = last_days.get(kp)
        days_7d = days + 7 if days is not None else 7
        return {
            "mastery": round(rec.effective_mastery(raw, days, half_life), 4),
            "mastery_7d": round(rec.effective_mastery(raw, days_7d, half_life), 4),
            "mastery_raw": round(raw, 4),
            "mastery_last_days": days,
            "half_life_days": int(half_life),
        }

    n = overall["n"] or 0
    ok = overall["ok"] or 0
    topics = []
    for r in topics_rows:
        topics.append({
            "kp": r["kp"],
            **mastery_fields(r["kp"]),
            "attempts": r["n"],
            "wrong": r["wrong"] or 0,
            "correct_rate": round((r["ok"] or 0) / r["n"], 4) if r["n"] else None,
        })
    for kp in m:
        if not any(t["kp"] == kp for t in topics):
            topics.append({
                "kp": kp,
                **mastery_fields(kp),
                "attempts": 0,
                "wrong": 0,
                "correct_rate": None,
            })
    topics.sort(key=lambda x: x["mastery"])
    curve = []
    day_map = {r["d"]: r["n"] for r in curve_rows}
    for i in range(29, -1, -1):
        d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        curve.append({"date": d, "n": day_map.get(d, 0)})
    wrong_book = []
    for r in wrong_rows:
        rel = _loads(r["kp_rel"], []) or []
        groups = []
        if (r["kp_main"] or "").strip():
            groups.append(r["kp_main"])
        groups += [k for k in rel if k and k not in groups]
        wrong_book.append({
            "id": r["id"], "kp": r["kp_main"], "kp_rel": rel, "groups": groups,
            "level": r["level"], "error_type": r["error_type"], "last_at": r["t"],
        })
    return {
        "half_life_days": int(half_life),
        "overall": {"done": n, "correct_rate": round(ok / n, 4) if n else None},
        "by_level": [{"level": r["lv"], "done": r["n"],
                      "correct_rate": round((r["ok"] or 0) / r["n"], 4) if r["n"] else None}
                     for r in by_level],
        "topics": topics,
        "curve": curve,
        "wrong_book": wrong_book,
        "practice_reasons": [
            {"question_id": r["question_id"], "why": r["why"], "created_at": r["created_at"]}
            for r in reason_rows
        ],
    }


# --------------------------------------------------------------- 折叠
def hide_question(user_id, qid):
    with conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO user_hidden(user_id,question_id,created_at) VALUES(?,?,?)",
            (_uid(user_id), qid, now_str()))
        return cur.rowcount > 0


def unhide_question(user_id, qid):
    with conn() as c:
        cur = c.execute("DELETE FROM user_hidden WHERE user_id=? AND question_id=?",
                        (_uid(user_id), qid))
        return cur.rowcount > 0


def hidden_ids(user_id):
    with conn() as c:
        return [r[0] for r in c.execute("SELECT question_id FROM user_hidden WHERE user_id=?", (_uid(user_id),))]


def hidden_questions(user_id):
    with conn() as c:
        rows = c.execute("SELECT q.* FROM questions q JOIN user_hidden h ON h.question_id=q.id "
                         "WHERE h.user_id=? AND q.deleted_at IS NULL "
                         "ORDER BY h.created_at DESC", (_uid(user_id),)).fetchall()
    return [row_to_question(r, with_solution=False, stats=None) for r in rows]


def unhide_all(user_id):
    with conn() as c:
        c.execute("DELETE FROM user_hidden WHERE user_id=?", (_uid(user_id),))


# ------------------------------------------------------------ 知识点反馈
def add_kp_report(qid, user_id, note=""):
    with conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO kp_reports(question_id,user_id,note,created_at) VALUES(?,?,?,?)",
            (qid, _uid(user_id), note, now_str()))
        return cur.rowcount > 0


def queue_reports(handled=0):
    with conn() as c:
        rows = c.execute("SELECT * FROM kp_reports WHERE handled=? ORDER BY created_at DESC",
                         (handled,)).fetchall()
    return [dict(r) for r in rows]


def handle_report(rid):
    with conn() as c:
        c.execute("UPDATE kp_reports SET handled=1 WHERE id=?", (rid,))


def save_practice_reasons(user_id, reasons):
    """保存本次 AI 精选理由；question_id 之外的题仍由前端白名单校验。"""
    uid = _uid(user_id)
    saved = 0
    with conn() as c:
        for item in reasons or []:
            qid = str(item.get("question_id") or "").strip()
            why = str(item.get("why") or "").strip()[:160]
            if not qid or not why:
                continue
            c.execute(
                "INSERT INTO practice_reasons(user_id,question_id,why,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(user_id,question_id) DO UPDATE SET "
                "why=excluded.why, created_at=excluded.created_at",
                (uid, qid, why, now_str()))
            saved += 1
    return saved


# ---------------------------------------------------------------- 用户
def _hash(pwd, salt):
    return hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt.encode("utf-8"), 120000).hex()


def create_user(nickname, password, class_code=None, role="student"):
    salt = secrets.token_hex(8)
    with conn() as c:
        try:
            cur = c.execute("INSERT INTO users(nickname,pwd_hash,class_code,role,created_at) "
                            "VALUES(?,?,?,?,?)",
                            (nickname.strip(), salt + "$" + _hash(password, salt),
                             class_code or None, role, now_str()))
        except sqlite3.IntegrityError:
            raise ValueError("nickname_exists")
        return cur.lastrowid


def verify_user(nickname, password):
    with conn() as c:
        r = c.execute("SELECT * FROM users WHERE nickname=?", (nickname.strip(),)).fetchone()
    if not r:
        return None
    salt, _, h = r["pwd_hash"].partition("$")
    if _hash(password, salt) != h:
        return None
    return {"id": r["id"], "nickname": r["nickname"], "role": r["role"], "class_code": r["class_code"]}


def get_user(user_id):
    with conn() as c:
        r = c.execute("SELECT id,nickname,role,class_code,created_at FROM users WHERE id=?",
                      (_uid(user_id),)).fetchone()
    return dict(r) if r else None


def set_user_class(user_id, code):
    with conn() as c:
        c.execute("UPDATE users SET class_code=? WHERE id=?", (code, _uid(user_id)))


def class_exists(code):
    with conn() as c:
        return c.execute("SELECT 1 FROM classes WHERE code=?", (code,)).fetchone() is not None


def create_class(teacher_id, name, days=180):
    code = secrets.token_hex(3).upper()
    exp = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")
    with conn() as c:
        c.execute(
            "INSERT INTO classes(code,teacher_id,name,expires_at,cloud_code) "
            "VALUES(?,?,?,?,?)",
            (code, teacher_id, name, exp, code),
        )
    return {
        "code": code,
        "name": name,
        "expires_at": exp,
        "cloud_code": code,
        "cloud_secret": None,
    }


def list_classes(teacher_id):
    with conn() as c:
        rows = c.execute(
            """
            SELECT c.*,
              (SELECT COUNT(*) FROM users AS u
               WHERE u.class_code = c.code) AS student_count,
              (SELECT COUNT(*) FROM roster AS r
               WHERE r.class_code = c.code) AS roster_count
            FROM classes AS c
            WHERE c.teacher_id=?
            """,
            (teacher_id,),
        ).fetchall()
        out = []
        for r in rows:
            out.append({"code": r["code"], "name": r["name"],
                        "students": int(r["student_count"] or 0),
                        "roster": int(r["roster_count"] or 0),
                        "expires_at": r["expires_at"],
                        "cloud_code": r["cloud_code"] or r["code"],
                        "cloud_secret": r["cloud_secret"]})
    return out


def set_cloud_credentials(class_code, cloud_code, cloud_secret):
    with conn() as c:
        cursor = c.execute(
            "UPDATE classes SET cloud_code=?, cloud_secret=? WHERE code=?",
            (cloud_code, cloud_secret, class_code),
        )
        return cursor.rowcount == 1


def set_cloud_secret(class_code, cloud_secret):
    with conn() as c:
        cursor = c.execute(
            "UPDATE classes SET cloud_secret=? WHERE code=?",
            (cloud_secret, class_code),
        )
        return cursor.rowcount == 1


def clear_cloud_credentials(class_code):
    with conn() as c:
        cursor = c.execute(
            "UPDATE classes SET cloud_code=NULL, cloud_secret=NULL WHERE code=?",
            (class_code,),
        )
        return cursor.rowcount == 1


def class_impact(class_code):
    """Return the class name and the data affected by deleting it."""
    with conn() as c:
        row = c.execute(
            "SELECT name FROM classes WHERE code=?", (class_code,),
        ).fetchone()
        if not row:
            return None
        roster = c.execute(
            "SELECT COUNT(*) FROM roster WHERE class_code=?", (class_code,),
        ).fetchone()[0]
        students = c.execute(
            "SELECT COUNT(*) FROM users WHERE class_code=?", (class_code,),
        ).fetchone()[0]
        attempts = c.execute(
            "SELECT COUNT(*) FROM attempts a "
            "JOIN users u ON u.id=a.user_id WHERE u.class_code=?",
            (class_code,),
        ).fetchone()[0]
    return {
        "name": row["name"],
        "roster": roster,
        "students": students,
        "attempts": attempts,
    }


def delete_class(class_code):
    """Delete one class, its roster, and the class members' attempts."""
    with conn() as c:
        row = c.execute(
            "SELECT name FROM classes WHERE code=?", (class_code,),
        ).fetchone()
        if not row:
            return None

        # Reuse the class row in the same transaction so the response reports
        # exactly what this deletion detaches.
        deleted_class = c.execute(
            "DELETE FROM classes WHERE code=?", (class_code,),
        ).rowcount
        if deleted_class != 1:
            return None
        deleted_roster = c.execute(
            "DELETE FROM roster WHERE class_code=?", (class_code,),
        ).rowcount
        deleted_attempts = c.execute(
            "DELETE FROM attempts WHERE user_id IN "
            "(SELECT id FROM users WHERE class_code=?)",
            (class_code,),
        ).rowcount
        detached_students = c.execute(
            "UPDATE users SET class_code=NULL WHERE class_code=?", (class_code,),
        ).rowcount
    return {
        "ok": True,
        "deleted_roster": deleted_roster,
        "deleted_attempts": deleted_attempts,
        "detached_students": detached_students,
    }


def roster_rows(class_code):
    with conn() as c:
        rows = c.execute(
            "SELECT student_no, real_name, created_at FROM roster "
            "WHERE class_code=? ORDER BY student_no ASC",
            (class_code,),
        ).fetchall()
    return [dict(r) for r in rows]


def roster_snapshot(class_codes):
    codes = list(dict.fromkeys(class_codes or []))
    if not codes:
        return []
    marks = ",".join("?" for _ in codes)
    with conn() as c:
        rows = c.execute(
            "SELECT class_code, student_no, real_name, created_at FROM roster "
            "WHERE class_code IN (%s)" % marks,
            codes,
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_roster(entries, created_at):
    """在单事务中新增或更新名单；返回新增、更新计数。"""
    added = 0
    updated = 0
    with conn() as c:
        for entry in entries:
            class_code = entry["class_code"]
            student_no = entry["student_no"]
            real_name = entry["real_name"]
            exists = c.execute(
                "SELECT 1 FROM roster WHERE class_code=? AND student_no=?",
                (class_code, student_no),
            ).fetchone()
            if exists:
                c.execute(
                    "UPDATE roster SET real_name=? WHERE class_code=? AND student_no=?",
                    (real_name, class_code, student_no),
                )
                updated += 1
            else:
                c.execute(
                    "INSERT INTO roster(class_code,student_no,real_name,created_at) "
                    "VALUES(?,?,?,?)",
                    (class_code, student_no, real_name, created_at),
                )
                added += 1
    return {"added": added, "updated": updated}


def add_roster(class_code, student_no, real_name, created_at):
    """新增单个学生；同学号冲突时返回 False。"""
    try:
        with conn() as c:
            c.execute(
                "INSERT INTO roster(class_code,student_no,real_name,created_at) "
                "VALUES(?,?,?,?)",
                (class_code, student_no, real_name, created_at),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def update_roster(class_code, old_student_no, new_student_no, real_name):
    """修改学号和/或姓名。返回 None=原记录不存在，False=新学号冲突，True=成功。"""
    with conn() as c:
        current = c.execute(
            "SELECT 1 FROM roster WHERE class_code=? AND student_no=?",
            (class_code, old_student_no),
        ).fetchone()
        if not current:
            return None
        if new_student_no != old_student_no:
            conflict = c.execute(
                "SELECT 1 FROM roster WHERE class_code=? AND student_no=?",
                (class_code, new_student_no),
            ).fetchone()
            if conflict:
                return False
        c.execute(
            "UPDATE roster SET student_no=?, real_name=? "
            "WHERE class_code=? AND student_no=?",
            (new_student_no, real_name, class_code, old_student_no),
        )
    return True


def delete_roster(class_code, student_no):
    with conn() as c:
        cur = c.execute(
            "DELETE FROM roster WHERE class_code=? AND student_no=?",
            (class_code, student_no),
        )
    return cur.rowcount > 0


def delete_roster_many(class_code, student_nos):
    """在单事务中批量删除名单；返回实际删除行数。"""
    values = list(dict.fromkeys(
        str(student_no).strip() for student_no in (student_nos or [])
        if str(student_no).strip()
    ))
    if not values:
        return 0
    deleted = 0
    with conn() as c:
        # SQLite 旧版本默认最多 999 个绑定参数，分片仍属于同一个事务和同一次请求。
        for start in range(0, len(values), 500):
            chunk = values[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            cur = c.execute(
                "DELETE FROM roster WHERE class_code=? "
                "AND student_no IN (%s)" % marks,
                [class_code, *chunk],
            )
            deleted += cur.rowcount
    return deleted


def class_students(code):
    with conn() as c:
        rows = c.execute("SELECT id,nickname FROM users WHERE class_code=?", (code,)).fetchall()
    out = []
    for r in rows:
        p = profile(r["id"])
        weak = p["topics"][0]["kp"] if p["topics"] else None
        out.append({"nickname": r["nickname"], "done": p["overall"]["done"],
                    "correct_rate": p["overall"]["correct_rate"], "weakest_kp": weak})
    return out


# ------------------------------------------------------------ 诊断卷
def save_diag(user_id, ids):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO diagnostic_sessions(user_id,day,ids) VALUES(?,?,?)",
                  (str(user_id), today_str(), json.dumps(ids)))


def get_diag(user_id):
    with conn() as c:
        r = c.execute("SELECT ids FROM diagnostic_sessions WHERE user_id=? AND day=?",
                      (str(user_id), today_str())).fetchone()
    return _loads(r["ids"], None) if r else None


def diagnostic_submission_exists(user_id):
    """Whether this user has submitted a diagnostic in this or an older build."""
    uid = _uid(user_id)
    with conn() as c:
        r = c.execute(
            "SELECT 1 FROM diagnostic_submissions WHERE user_id=? "
            "UNION ALL "
            "SELECT 1 FROM attempts WHERE user_id=? AND source='diagnostic' LIMIT 1",
            (uid, uid),
        ).fetchone()
    return r is not None


def claim_diagnostic_submission(user_id):
    """Atomically reserve the single student submission slot.

    The insert doubles as the cross-process guard. A legacy submission whose
    marker predates diagnostic_submissions is detected from its attempts.
    """
    uid = _uid(user_id)
    with conn() as c:
        cursor = c.execute(
            "INSERT OR IGNORE INTO diagnostic_submissions(user_id,submitted_at) "
            "SELECT ?,? WHERE NOT EXISTS ("
            "  SELECT 1 FROM attempts WHERE user_id=? AND source='diagnostic'"
            ")",
            (uid, now_str(), uid),
        )
        return cursor.rowcount == 1


def mark_diagnostic_submitted(user_id):
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO diagnostic_submissions(user_id,submitted_at) VALUES(?,?)",
            (_uid(user_id), now_str()),
        )


# ------------------------------------------------------------ 运维小工具
def counts():
    with conn() as c:
        q = c.execute("SELECT COUNT(*) FROM questions "
                      "WHERE deleted_at IS NULL AND proof_state='rendered'").fetchone()[0]
        u = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        a = c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
    return {"questions": q, "users": u, "attempts": a}


# ------------------------------------------------------------ 题库存量发布
QBANK_PAYLOAD_FIELDS = (
    "stem",
    "options",
    "answer",
    "solution",
    "kp_main",
    "kp_rel",
    "level",
    "type",
    "source",
    "images",
    "proof_state",
)
QBANK_JSON_FIELDS = ("options", "solution", "kp_rel", "images")


def qbank_question_snapshot():
    """返回本机题库快照，不附加作答统计。"""
    with conn() as c:
        rows = c.execute("SELECT * FROM questions ORDER BY id").fetchall()
    return [
        row_to_question(row, with_solution=True, stats={})
        for row in rows
    ]


def _qbank_class_code(class_code):
    return str(class_code or "").strip().upper()


def _qbank_publish_view_key(class_code):
    code = _qbank_class_code(class_code)
    return "qbank_publish_view" if not code else "qbank_publish_view:" + code


def qbank_publish_state(class_code):
    code = _qbank_class_code(class_code)
    with conn() as c:
        rows = c.execute(
            "SELECT qid,content_hash,published_at,action "
            "FROM qbank_publish_state WHERE class_code=? ORDER BY qid",
            (code,),
        ).fetchall()
    return {
        row["qid"]: {
            "content_hash": row["content_hash"],
            "published_at": row["published_at"],
            "action": row["action"],
        }
        for row in rows
    }


def qbank_mark_published_seq(seq):
    """记下本机发布出去的云端序号（老师发布后即为最新，不再提示更新）。"""
    try:
        value = int(seq or 0)
    except (TypeError, ValueError):
        return
    if value <= 0:
        return
    current = 0
    try:
        current = int(get_setting("qbank_published_seq") or 0)
    except (TypeError, ValueError):
        current = 0
    if value <= current:
        return
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
            ("qbank_published_seq", str(value)),
        )


def qbank_published_total(class_code):
    code = _qbank_class_code(class_code)
    view_key = _qbank_publish_view_key(code)
    with conn() as c:
        saved = c.execute(
            "SELECT v FROM settings WHERE k=?", (view_key,)
        ).fetchone()
        if saved is not None:
            try:
                return max(0, int(saved["v"]))
            except (TypeError, ValueError):
                pass
        return int(c.execute(
            "SELECT COUNT(*) FROM qbank_publish_state WHERE class_code=?",
            (code,),
        ).fetchone()[0])


def qbank_forget_publish(class_code, qids):
    """撤掉本班这些题的「已发布」记录，下次发布会重新算。"""
    code = _qbank_class_code(class_code)
    targets = [str(q) for q in (qids or []) if str(q)]
    if not targets:
        return 0
    removed = 0
    with conn() as c:
        for qid in targets:
            cur = c.execute(
                "DELETE FROM qbank_publish_state WHERE class_code=? AND qid=?",
                (code, qid),
            )
            removed += cur.rowcount or 0
    return removed


def qbank_recent_imports(days, official_ids, class_code=""):
    """最近 N 天导进来的题（只算官方基础库之外的，也就是老师自己加的）。"""
    code = _qbank_class_code(class_code)
    horizon = (datetime.now() - timedelta(days=max(1, int(days or 30)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    skip = {str(x) for x in (official_ids or set())}
    state = qbank_publish_state(code) if code else {}
    rows = []
    for question in qbank_question_snapshot():
        qid = str(question["id"])
        if qid in skip:
            continue
        created = str(question.get("created_at") or "")
        if created and created < horizon:
            continue
        # 已经删掉的不再列出来（在运营页的删除列表里恢复）
        if question.get("deleted_at"):
            continue
        previous = state.get(qid)
        options = question.get("options") or []
        if isinstance(options, str):
            try:
                options = json.loads(options)
            except (TypeError, ValueError):
                options = []
        if not isinstance(options, list):
            options = []
        images = question.get("images") or []
        if isinstance(images, str):
            try:
                images = json.loads(images)
            except (TypeError, ValueError):
                images = []
        if not isinstance(images, list):
            images = []
        rows.append(
            {
                "qid": qid,
                "stem": question.get("stem") or "",
                "answer": question.get("answer") or "",
                "solution": question.get("solution") or "",
                "options": options,
                "images": images,
                "kp_rel": question.get("kp_rel") or [],
                "kp_main": question.get("kp_main") or "",
                "level": question.get("level"),
                "type": question.get("type") or "",
                "source": question.get("source") or "",
                "proof_state": question.get("proof_state") or "",
                "created_at": created,
                "deleted_at": question.get("deleted_at"),
                "published": bool(previous),
                "published_at": (previous or {}).get("published_at") or "",
                "published_action": (previous or {}).get("action") or "",
            }
        )
    rows.sort(key=lambda item: item["created_at"], reverse=True)
    return rows


def qbank_save_publish_state(entries, visible_total, class_code):
    """原子记录已成功推送到云端的题目状态。"""
    code = _qbank_class_code(class_code)
    values = [
        (
            code,
            str(item["qid"]),
            str(item["content_hash"]),
            item.get("published_at") or now_str(),
            str(item.get("action") or "update"),
        )
        for item in entries
    ]
    with conn() as c:
        for value in values:
            c.execute(
                "INSERT INTO qbank_publish_state"
                "(class_code,qid,content_hash,published_at,action) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(class_code,qid) DO UPDATE SET "
                "content_hash=excluded.content_hash,"
                "published_at=excluded.published_at,"
                "action=excluded.action",
                value,
            )
        if visible_total is not None:
            c.execute(
                "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                (_qbank_publish_view_key(code), str(int(visible_total))),
            )
    return len(values)


def _qbank_json_value(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _qbank_patch(payload):
    patch = {}
    for field in QBANK_PAYLOAD_FIELDS:
        if field not in payload:
            continue
        value = payload[field]
        if field in QBANK_JSON_FIELDS:
            if value is None:
                raise ValueError("列表字段不能为空")
            value = _qbank_json_value(value)
        elif field == "level":
            if isinstance(value, bool) or value is None:
                raise ValueError("难度不合法")
            value = int(value)
        elif field in ("stem", "answer", "type", "proof_state"):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("必填字段不能为空")
        elif field in ("kp_main", "source"):
            if value is not None and not isinstance(value, str):
                raise ValueError("文本字段不合法")
        patch[field] = value
    return patch


def _qbank_remember_baseline(c, qid):
    if c.execute("SELECT 1 FROM qbank_baseline WHERE qid=?", (qid,)).fetchone():
        return
    row = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if row is None:
        return
    payload = row_to_question(
        row,
        with_solution=True,
        stats=_loads(row["stats"], {}),
    )
    c.execute(
        "INSERT INTO qbank_baseline(qid,payload,created_at) VALUES(?,?,?)",
        (qid, json.dumps(payload, ensure_ascii=False), now_str()),
    )


def _qbank_advance_seq(c, key, applied_seq):
    row = c.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    try:
        current_seq = int(row["v"]) if row and row["v"] is not None else 0
    except (TypeError, ValueError):
        current_seq = 0
    next_seq = max(current_seq, int(applied_seq or 0))
    c.execute(
        "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
        (key, str(next_seq)),
    )
    return next_seq


def _qbank_apply_items(c, changes, applied_seq, seq_key, global_change):
    applied = 0
    failed = 0
    for change in changes:
        if not isinstance(change, dict):
            failed += 1
            continue
        qid = change.get("qid")
        if not isinstance(qid, str) or not qid.strip():
            failed += 1
            continue
        qid = qid.strip()
        action = change.get("action")
        if action not in ("add", "update", "remove"):
            failed += 1
            continue

        if action == "remove":
            _qbank_remember_baseline(c, qid)
            if global_change:
                c.execute(
                    "INSERT OR REPLACE INTO qbank_global_removed(qid,removed_at) "
                    "VALUES(?,?)",
                    (qid, now_str()),
                )
            c.execute(
                "UPDATE questions SET proof_state='offline',updated_at=? "
                "WHERE id=? AND proof_state<>'offline'",
                (now_str(), qid),
            )
            applied += 1
            continue

        payload = change.get("payload")
        if not isinstance(payload, dict):
            failed += 1
            continue
        try:
            patch = _qbank_patch(payload)
        except (TypeError, ValueError):
            failed += 1
            continue

        globally_removed = c.execute(
            "SELECT 1 FROM qbank_global_removed WHERE qid=?",
            (qid,),
        ).fetchone() is not None
        if global_change and globally_removed:
            c.execute("DELETE FROM qbank_global_removed WHERE qid=?", (qid,))
            if "proof_state" not in patch:
                patch["proof_state"] = "rendered"
        elif not global_change and globally_removed:
            patch.pop("proof_state", None)

        _qbank_remember_baseline(c, qid)
        row = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
        if row is not None:
            fields = [
                field for field, value in patch.items()
                if row[field] != value
            ]
            if fields:
                c.execute(
                    "UPDATE questions SET "
                    + ",".join("%s=?" % field for field in fields)
                    + ",updated_at=? WHERE id=?",
                    [patch[field] for field in fields] + [now_str(), qid],
                )
        else:
            now = now_str()
            values = {
                "id": qid,
                "stem": "",
                "options": "[]",
                "answer": "",
                "solution": "[]",
                "kp_main": None,
                "kp_rel": "[]",
                "level": 2,
                "level_fit": None,
                "type": "calc",
                "source": None,
                "proof_state": "rendered",
                "created_at": now,
                "updated_at": now,
                "stats": json.dumps(
                    {"attempts": 0, "correct_rate": None, "level_fit": None},
                    ensure_ascii=False,
                ),
                "images": "[]",
            }
            values.update(patch)
            c.execute(
                "INSERT INTO questions"
                "(id,stem,options,answer,solution,kp_main,kp_rel,level,level_fit,"
                "type,source,proof_state,created_at,updated_at,stats,images) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    values["id"],
                    values["stem"],
                    values["options"],
                    values["answer"],
                    values["solution"],
                    values["kp_main"],
                    values["kp_rel"],
                    values["level"],
                    values["level_fit"],
                    values["type"],
                    values["source"],
                    values["proof_state"],
                    values["created_at"],
                    values["updated_at"],
                    values["stats"],
                    values["images"],
                ),
            )
        if not global_change and globally_removed:
            c.execute(
                "UPDATE questions SET proof_state='offline',updated_at=? WHERE id=?",
                (now_str(), qid),
            )
        applied += 1

    next_seq = _qbank_advance_seq(c, seq_key, applied_seq)
    return {"applied": applied, "failed": failed, "seq": next_seq}


def qbank_apply_changes(changes, applied_seq):
    with conn() as c:
        result = _qbank_apply_items(
            c,
            changes,
            applied_seq,
            "qbank_applied_seq",
            global_change=False,
        )
    return {"applied": result["applied"], "failed": result["failed"]}


def qbank_apply_global_changes(changes, applied_seq):
    with conn() as c:
        result = _qbank_apply_items(
            c,
            changes,
            applied_seq,
            "qbank_applied_global_seq",
            global_change=True,
        )
    return result


def qbank_active_class():
    with conn() as c:
        row = c.execute(
            "SELECT class_code FROM qbank_active_class WHERE id=1"
        ).fetchone()
    return _qbank_class_code(row["class_code"]) if row else ""


def qbank_switch_class(new_class_code):
    new_code = _qbank_class_code(new_class_code)
    restored = 0
    with conn() as c:
        row = c.execute(
            "SELECT class_code FROM qbank_active_class WHERE id=1"
        ).fetchone()
        current_code = _qbank_class_code(row["class_code"]) if row else ""
        if new_code == current_code:
            return {"switched": False, "restored": 0, "class_code": current_code}

        baselines = c.execute(
            "SELECT qid,payload FROM qbank_baseline ORDER BY qid"
        ).fetchall()
        for item in baselines:
            try:
                payload = json.loads(item["payload"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            patch = {
                key: payload[key]
                for key in (
                    "stem", "options", "answer", "solution", "kp_main", "kp_rel",
                    "level", "level_fit", "type", "source", "proof_state",
                    "deleted_at", "images",
                )
                if key in payload
            }
            update_question(
                item["qid"],
                patch,
                actor="system_rebase",
                role="system",
                log=False,
            )
            restored += 1

        c.execute("DELETE FROM qbank_baseline")
        c.execute(
            "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
            ("qbank_applied_seq", "0"),
        )
        # 换班会把题还原成基础版，之前应用的「全局修正」也跟着被撤掉了。
        # 全局进度必须归零，否则以后每次检查都会误判"已经是最新的"，
        # 开发者修过的题再也回不来。
        c.execute(
            "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
            ("qbank_applied_global_seq", "0"),
        )
        c.execute(
            "INSERT OR REPLACE INTO qbank_active_class(id,class_code,switched_at) "
            "VALUES(1,?,?)",
            (new_code, now_str()),
        )
        c.execute(
            "UPDATE questions SET proof_state='offline',updated_at=? "
            "WHERE id IN (SELECT qid FROM qbank_global_removed) "
            "AND proof_state<>'offline'",
            (now_str(),),
        )
    return {"switched": True, "restored": restored, "class_code": new_code}
