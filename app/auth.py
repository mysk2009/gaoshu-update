# -*- coding: utf-8 -*-
"""账号、会话、鉴权。

三种身份：
  学生（默认）    注册即得，昵称+密码，班级码可选
  教师           由管理员创建，role=teacher，可改题/下架/建班
  管理员口令       X-Admin-Token == ADMIN_TOKEN（首次运行自动生成，写 data/admin_token.txt）
  教师管理密钥     X-Admin-Token == data/teacher_admin_token.txt（为空表示未启用）

对外：
  register / login / user_by_token / require_self / require_editor / require_admin
"""
import base64
import contextvars
import json
import os
import secrets
import threading
import time
import urllib.parse

from fastapi import Header, HTTPException

from app import db

TOKEN_FILE = os.path.join(db.DATA_DIR, "admin_token.txt")
TEACHER_TOKEN_FILE = os.path.join(db.DATA_DIR, "teacher_admin_token.txt")
_token_cache = {}
_admin_token_cache = {"value": ""}
_teacher_token_cache = {"loaded": False, "value": ""}
_admin_token_lock = threading.RLock()
_admin_failures = {}
_admin_failures_lock = threading.Lock()
_login_failures = {}
_login_failures_lock = threading.Lock()
_register_attempts = {}
_register_attempts_lock = threading.Lock()
ADMIN_FAIL_LIMIT = 20
ADMIN_FAIL_WINDOW = 5 * 60
LOGIN_FAIL_LIMIT = 10
REGISTER_ATTEMPT_LIMIT = 20
AUTH_RATE_WINDOW = 5 * 60


def _last_user_path():
    return os.path.join(os.path.dirname(db.DATA_DIR), "last_user.json")


def save_last_user(user):
    """Best-effort local login backup; never write this into the install tree."""
    if not isinstance(user, dict) or not str(user.get("token") or "").strip():
        return False
    payload = {
        "user_id": int(user.get("user_id") or 0),
        "nickname": str(user.get("nickname") or "").strip(),
        "role": str(user.get("role") or "student").strip(),
        "token": str(user.get("token") or "").strip(),
        "class_code": user.get("class_code"),
    }
    path = _last_user_path()
    temp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temp, path)
        return True
    except OSError:
        try:
            os.remove(temp)
        except OSError:
            pass
        return False


def load_last_user():
    try:
        with open(_last_user_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("token") or "").strip()
    if not token:
        return None
    return data


def clear_last_user():
    try:
        os.remove(_last_user_path())
    except OSError:
        pass

def _auth_rate_key(ip, nickname=""):
    return ((ip or "unknown").strip().lower(), (nickname or "").strip().casefold())


def _prune_auth_rate_bucket(store, now=None):
    now = now or time.monotonic()
    cutoff = now - AUTH_RATE_WINDOW
    for key, attempts in list(store.items()):
        attempts[:] = [t for t in attempts if t >= cutoff]
        if not attempts:
            store.pop(key, None)


def login_rate_limited(ip, nickname):
    """同一 IP + 昵称 5 分钟内失败 10 次后限流。"""
    key = _auth_rate_key(ip, nickname)
    with _login_failures_lock:
        _prune_auth_rate_bucket(_login_failures)
        return len(_login_failures.get(key, [])) >= LOGIN_FAIL_LIMIT


def record_login_failure(ip, nickname):
    key = _auth_rate_key(ip, nickname)
    with _login_failures_lock:
        _prune_auth_rate_bucket(_login_failures)
        _login_failures.setdefault(key, []).append(time.monotonic())


def clear_login_failures(ip, nickname):
    key = _auth_rate_key(ip, nickname)
    with _login_failures_lock:
        _login_failures.pop(key, None)


def register_rate_limited(ip):
    """注册按 IP 计数：5 分钟内最多发起 10 次。"""
    key = _auth_rate_key(ip)
    with _register_attempts_lock:
        _prune_auth_rate_bucket(_register_attempts)
        return len(_register_attempts.get(key, [])) >= REGISTER_ATTEMPT_LIMIT


def record_register_attempt(ip):
    key = _auth_rate_key(ip)
    with _register_attempts_lock:
        _prune_auth_rate_bucket(_register_attempts)
        _register_attempts.setdefault(key, []).append(time.monotonic())


def admin_token():
    """管理员口令：环境变量优先，否则首次运行生成一个并落盘。不许为空。"""
    with _admin_token_lock:
        cached = str(_admin_token_cache.get("value") or "").strip()
        if cached:
            return cached
        env = os.environ.get("ADMIN_TOKEN", "").strip()
        if env:
            _admin_token_cache["value"] = env
            return env
        if os.path.exists(TOKEN_FILE):
            with open(TOKEN_FILE, encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                _admin_token_cache["value"] = value
                return value
        value = secrets.token_urlsafe(12)
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="utf-8") as handle:
            handle.write(value)
        _admin_token_cache["value"] = value
        return value


def rotate_admin_token(new_token):
    """Atomically persist a new administrator token and refresh the process cache."""
    if os.environ.get("ADMIN_TOKEN", "").strip():
        raise HTTPException(
            409,
            "管理员口令由 ADMIN_TOKEN 环境变量管理，不能在页面修改",
        )
    value = str(new_token or "")
    if len(value) < 4 or len(value) > 64:
        raise HTTPException(400, "新口令长度必须在 4–64 位")
    if any(ord(char) < 32 for char in value):
        raise HTTPException(
            400,
            "新口令不能含控制字符",
        )
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    temp_file = TOKEN_FILE + ".tmp"
    with _admin_token_lock:
        with open(temp_file, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(temp_file, TOKEN_FILE)
        _admin_token_cache["value"] = value
    return {"ok": True, "message": "管理员口令已更新"}


def teacher_admin_token():
    """Second instance-level administrator key; absent/empty means disabled.

    每次都读文件（不做长期缓存）：多开实例时，任何一个实例生成/清空密钥，
    其它实例立刻就能认，不会因为启动时文件为空而一直 403。
    """
    try:
        if os.path.exists(TEACHER_TOKEN_FILE):
            with open(TEACHER_TOKEN_FILE, encoding="utf-8") as handle:
                value = handle.read().strip()
        else:
            value = ""
    except OSError:
        value = ""
    _teacher_token_cache["value"] = value
    _teacher_token_cache["loaded"] = True
    return value


def rotate_teacher_admin_token():
    value = secrets.token_urlsafe(12)
    os.makedirs(os.path.dirname(TEACHER_TOKEN_FILE), exist_ok=True)
    temp_file = TEACHER_TOKEN_FILE + ".tmp"
    with _admin_token_lock:
        with open(temp_file, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(temp_file, TEACHER_TOKEN_FILE)
        _teacher_token_cache.update({"loaded": True, "value": value})
    return {"ok": True, "teacher_token": value,
            "message": "教师管理密钥已生成，只显示这一次"}


def clear_teacher_admin_token():
    os.makedirs(os.path.dirname(TEACHER_TOKEN_FILE), exist_ok=True)
    temp_file = TEACHER_TOKEN_FILE + ".tmp"
    with _admin_token_lock:
        with open(temp_file, "w", encoding="utf-8") as handle:
            handle.write("")
        os.replace(temp_file, TEACHER_TOKEN_FILE)
        _teacher_token_cache.update({"loaded": True, "value": ""})
    return {"ok": True, "message": "教师管理密钥已清空"}


def make_token(user_id, role="student"):
    tok = secrets.token_urlsafe(18)
    _token_cache[tok] = {"user_id": int(user_id), "role": role}
    try:
        with db.conn() as c:
            c.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                      ("token:" + tok, "%s|%s" % (user_id, role)))
    except Exception:
        pass
    return tok


def user_by_token(token):
    if not token:
        return None
    if token in _token_cache:
        return _token_cache[token]
    try:
        with db.conn() as c:
            r = c.execute("SELECT v FROM settings WHERE k=?", ("token:" + token,)).fetchone()
    except Exception:
        return None
    if not r:
        return None
    uid, _, role = r["v"].partition("|")
    info = {"user_id": int(uid), "role": role or "student"}
    _token_cache[token] = info
    return info


def register(nickname, password, class_code=None):
    nickname = (nickname or "").strip()
    if len(nickname) < 2:
        raise HTTPException(400, "昵称至少 2 个字")
    if len(nickname) > 20:
        raise HTTPException(400, "昵称最多 20 个字")
    if len(password or "") < 4:
        raise HTTPException(400, "密码至少 4 位")
    if len(password or "") > 64:
        raise HTTPException(400, "密码最多 64 位")
    if class_code and not db.class_exists(class_code):
        raise HTTPException(400, "班级码不存在，请核对；没有班级码可以留空")
    try:
        uid = db.create_user(nickname, password, class_code, role="student")
    except ValueError:
        raise HTTPException(409, "这个昵称已经有人用了，换一个")
    return {"user_id": uid, "token": make_token(uid, "student"), "role": "student",
            "nickname": nickname}


def login(nickname, password, client_ip="unknown"):
    """先验密码再限流：正确密码永远放行，并清掉该 IP + 昵称的失败计数。"""
    u = db.verify_user(nickname or "", password or "")
    if u:
        clear_login_failures(client_ip, nickname)
        return {"user_id": u["id"], "token": make_token(u["id"], u["role"]), "role": u["role"],
                "nickname": u["nickname"], "class_code": u["class_code"]}
    with db.conn() as c:
        exists = c.execute(
            "SELECT 1 FROM users WHERE nickname=?", ((nickname or "").strip(),)
        ).fetchone() is not None
    if not exists:
        raise HTTPException(404, {
            "code": "local_nickname_not_found",
            "message": "本机没有这个昵称",
        })
    if login_rate_limited(client_ip, nickname):
        raise HTTPException(429, "尝试次数过多，请稍后再试", headers={"Retry-After": "300"})
    record_login_failure(client_ip, nickname)
    raise HTTPException(401, "昵称或密码不对")


def create_teacher(nickname, password):
    nickname = (nickname or "").strip()
    if len(nickname) < 2:
        raise HTTPException(400, "昵称至少 2 个字")
    if len(nickname) > 20:
        raise HTTPException(400, "昵称最多 20 个字")
    if len(password or "") < 4:
        raise HTTPException(400, "初始密码至少 4 位")
    if len(password or "") > 64:
        raise HTTPException(400, "初始密码最多 64 位")
    try:
        uid = db.create_user(nickname, password, None, role="teacher")
    except ValueError:
        raise HTTPException(409, "这个昵称已经有人用了")
    return {"user_id": uid, "role": "teacher", "nickname": nickname}


def scope_user(authorization, claimed, strict_claim=False):
    """只读接口的 user_id 归一：
    - 带合法 token：以 token 为准；claim 与之不符 → 403（不许看别人的档案）
    - 带了 Authorization 但 token 失效 → 401（前端据此清掉过期登录态）
    - 没 token：严格模式下只要 claim 了 user_id 就拒绝；普通只读列表可继续匿名
    """
    if authorization:
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "登录已失效，请重新登录")
        info = user_by_token(authorization[7:].strip())
        if not info:
            raise HTTPException(401, "登录已失效，请重新登录")
        uid = info["user_id"]
        if claimed is None or str(claimed) == "":
            return uid
        if str(claimed) != str(uid):
            raise HTTPException(403, "只能看自己的数据")
        return uid
    if strict_claim and claimed is not None and str(claimed) != "":
        raise HTTPException(401, "传入 user_id 时必须登录")
    uid = user_id_from(authorization)
    if uid is None:
        return None
    if claimed is None or str(claimed) == "":
        return uid
    if str(claimed) != str(uid):
        raise HTTPException(403, "只能看自己的数据")
    return uid


def soft_user(authorization):
    """只读接口用：有合法 token 就返回 user_id，没有就返回 None（不报错）。"""
    return user_id_from(authorization)


def user_id_from(authorization):
    """从 Authorization: Bearer xxx 取 user_id；没有/失效返回 None。"""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    info = user_by_token(authorization[7:].strip())
    return info["user_id"] if info else None


def require_self(authorization, user_id):
    """写档案/读档案必须带着自己的 token，且 user_id 必须是本人。"""
    uid = user_id_from(authorization)
    if uid is None:
        raise HTTPException(401, "请先登录")
    if str(user_id) != str(uid):
        raise HTTPException(403, "只能操作自己的档案")
    return uid


# 本次请求有没有带有效管理员口令（中间件在入口标好）。
# 有了它，学生账号也能用教师/管理功能，不必去库里改角色。
_REQUEST_IS_ADMIN = contextvars.ContextVar("request_is_admin", default=False)


def mark_request_admin(value=True):
    _REQUEST_IS_ADMIN.set(bool(value))


def request_is_admin():
    return bool(_REQUEST_IS_ADMIN.get())


def require_teacher(authorization):
    """教师接口：管理员口令（本次请求有效）或教师 token 都放行。

    没带凭证是 403；带了但已失效是 401，便于前端引导重登。
    """
    if request_is_admin():
        # 口令已校验过，不再要求 role=teacher。
        # 但仍带上当前登录账号的 user_id：建班/查班按人归属，缺了内部会拿 None 查库。
        info = None
        if authorization and authorization.lower().startswith("bearer "):
            info = user_by_token(authorization[7:].strip())
        return {
            "role": "admin",
            "actor": "admin",
            "user_id": (info or {}).get("user_id"),
            "nickname": (info or {}).get("nickname") or "管理员",
        }
    if not authorization:
        raise HTTPException(403, "需要教师账号")
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "登录已失效，请重新登录")
    info = user_by_token(authorization[7:].strip())
    if not info:
        raise HTTPException(401, "登录已失效，请重新登录")
    if info["role"] != "teacher":
        raise HTTPException(403, "需要教师账号")
    return dict(info, actor=str(info["user_id"]))


def is_admin(x_admin_token=None):
    raw = (x_admin_token or "").strip()
    if not raw:
        return False
    supplied_candidates = {raw}
    try:
        supplied_candidates.add(urllib.parse.unquote(raw))
    except Exception:
        pass
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        supplied_candidates.add(decoded)
    except Exception:
        pass
    expected_tokens = [admin_token(), teacher_admin_token()]
    return any(
        expected and candidate
        and secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
        for expected in expected_tokens
        for candidate in supplied_candidates
    )


def _prune_admin_failures(now=None):
    now = now or time.monotonic()
    cutoff = now - ADMIN_FAIL_WINDOW
    for ip, attempts in list(_admin_failures.items()):
        attempts[:] = [t for t in attempts if t >= cutoff]
        if not attempts:
            _admin_failures.pop(ip, None)


def admin_rate_limited(ip):
    """同一 IP 5 分钟内失败 20 次后拒绝继续尝试。"""
    ip = ip or "unknown"
    with _admin_failures_lock:
        _prune_admin_failures()
        return len(_admin_failures.get(ip, [])) >= ADMIN_FAIL_LIMIT


def record_admin_failure(ip):
    ip = ip or "unknown"
    with _admin_failures_lock:
        _prune_admin_failures()
        _admin_failures.setdefault(ip, []).append(time.monotonic())


def clear_admin_failures(ip):
    with _admin_failures_lock:
        _admin_failures.pop(ip or "unknown", None)


def require_editor(authorization=None, x_admin_token=None):
    """改题/下架：管理员口令 或 教师 token。"""
    if is_admin(x_admin_token):
        return {"role": "admin", "actor": "admin", "user_id": None}
    if authorization and authorization.lower().startswith("bearer "):
        info = user_by_token(authorization[7:].strip())
        if info and info["role"] == "teacher":
            return {"role": "teacher", "actor": str(info["user_id"]), "user_id": info["user_id"]}
    raise HTTPException(403, "需要管理员口令或教师账号")


def require_admin(x_admin_token=None, authorization=None):
    """运营接口：只认管理员口令或教师管理密钥；登录角色不能替代口令。"""
    if is_admin(x_admin_token):
        return {"role": "admin", "actor": "admin", "user_id": None}
    raise HTTPException(403, "口令不对")


def revoke_token(token):
    """删除会话行并清掉进程内缓存；重复退出也保持幂等。"""
    token = (token or "").strip()
    if not token:
        return False
    _token_cache.pop(token, None)
    try:
        with db.conn() as c:
            cur = c.execute("DELETE FROM settings WHERE k=?", ("token:" + token,))
            return cur.rowcount > 0
    except Exception:
        return False
