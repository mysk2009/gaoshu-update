# -*- coding: utf-8 -*-
"""FastAPI 入口。

启动：uvicorn app.main:app --port 8000
     或双击根目录的 启动高数题库.bat

首次启动会自动建库；如果库里没有题、而 data/questions.csv 存在，就自动导入一次。
"""
import os
import logging
import re
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import auth, auto_upload, data_update, db, import_csv, paths
from app.routes_admin import router as admin_router
from app.routes_ai import router as ai_router
from app.routes_auth import router as auth_router
from app.routes_bank import router as bank_router
from app.routes_client_state import router as client_state_router
from app.routes_cloud_admin import router as cloud_admin_router
from app.routes_export import router as export_router
from app.routes_leaderboard import router as leaderboard_router
from app.routes_mybank import router as mybank_router
from app.routes_qbank import router as qbank_router
from app.routes_study import router as study_router
from app.routes_update import router as update_router

BASE_DIR = paths.RES_DIR
DIST_DIR = paths.dist_dir()
SEED_FILE = os.path.join(db.DATA_DIR, "questions.csv")
SEED_STATE = {"state": "idle", "total": 0, "done": 0, "ok": 0, "rejected": 0, "message": ""}
_seed_lock = threading.RLock()
_seed_thread = None
_leaderboard_lock = threading.Lock()
_leaderboard_thread = None
_log = logging.getLogger("uvicorn.error")


class ImageStaticFiles(StaticFiles):
    """按顺序从多个只读/可写目录提供图片，先找到的目录优先。"""

    def __init__(self, directories, **kwargs):
        self.directories = tuple(os.path.realpath(path) for path in directories)
        super().__init__(directory=self.directories[0], check_dir=False, **kwargs)

    def lookup_path(self, path):
        for directory in self.directories:
            full_path = os.path.realpath(os.path.join(directory, path))
            try:
                if os.path.commonpath([directory, full_path]) != directory:
                    continue
            except ValueError:
                continue
            if os.path.isfile(full_path):
                try:
                    return full_path, os.stat(full_path)
                except OSError:
                    continue
        return "", None


def _seed_snapshot():
    with _seed_lock:
        return dict(SEED_STATE)


def _seed_update(**changes):
    with _seed_lock:
        SEED_STATE.update(changes)


def _seed_worker():
    started = time.monotonic()

    def progress(done, total):
        _seed_update(total=int(total or 0), done=int(done or 0))

    try:
        rep = import_csv.import_file(SEED_FILE, progress_cb=progress)
        # 种子题库是随包发布的、人工整理并已审过的题：首次导入直接置为可见。
        # 否则全新部署后学生端一道题都看不到（要先去审核队列逐条通过）。
        try:
            with db.conn() as c:
                c.execute("UPDATE questions SET proof_state='rendered' WHERE proof_state='pending'")
        except Exception:
            pass
        elapsed = time.monotonic() - started
        _seed_update(state="done", total=rep["total"], done=rep["total"],
                     ok=rep["ok"], rejected=rep["rejected"], message="")
        print("[seed] 题库导入完成：成功 %d，驳回 %d，跳过 %d，耗时 %.2f 秒"
              % (rep["ok"], rep["rejected"], rep["skipped"], elapsed), flush=True)
        for r in rep["rejects"][:5]:
            print("       第 %s 行：%s" % (r["line"], r["reason"]), flush=True)
    except Exception as e:
        _seed_update(state="error", message=str(e))
        print("[seed] 题库导入失败：%s" % e, flush=True)


def _start_seed_worker():
    global _seed_thread
    with _seed_lock:
        if _seed_thread is not None and _seed_thread.is_alive():
            return False
        _seed_update(state="running", total=0, done=0, ok=0, rejected=0, message="")
        _seed_thread = threading.Thread(target=_seed_worker, name="seed-import", daemon=True)
        _seed_thread.start()
        return True


def _leaderboard_worker():
    try:
        if db.leaderboard_snapshot_exists(db.today_str()):
            return
        result = db.rebuild_leaderboard()
        print(
            "[leaderboard] 已生成 %s：%d 行，耗时 %d ms"
            % (result["snapshot_date"], result["rows"], result["elapsed_ms"]),
            flush=True,
        )
    except Exception as exc:
        print("[leaderboard] 后台生成失败：%s" % exc, flush=True)


def _start_leaderboard_worker():
    """Start one non-blocking rebuild when today's snapshot is absent."""
    global _leaderboard_thread
    try:
        if db.leaderboard_snapshot_exists(db.today_str()):
            return False
    except Exception as exc:
        print("[leaderboard] 检查今日快照失败：%s" % exc, flush=True)
        return False
    with _leaderboard_lock:
        if (
            _leaderboard_thread is not None
            and _leaderboard_thread.is_alive()
        ):
            return False
        _leaderboard_thread = threading.Thread(
            target=_leaderboard_worker,
            name="leaderboard-rebuild",
            daemon=True,
        )
        _leaderboard_thread.start()
        return True


def seed_if_empty():
    paths.ensure_runtime_files()
    db.init_db()
    try:
        migration = data_update.apply_data_update(db.DB_PATH)
        if migration.get("failed_packages"):
            print(
                "[data-update] 有数据包应用失败：%s"
                % ", ".join(migration["failed_packages"]),
                flush=True,
            )
        elif migration.get("applied_packages"):
            print(
                "[data-update] 已应用数据包 %s：新增 %d 题，补齐 %d 条年份"
                % (
                    ", ".join(migration["applied_packages"]),
                    migration.get("inserted_questions", 0),
                    migration.get("updated_exam_meta", 0),
                ),
                flush=True,
            )
        elif migration.get("present"):
            print("[data-update] 已应用，跳过重复合并", flush=True)
    except Exception as exc:
        print("[data-update] 合并失败，继续使用现有题库：%s" % exc, flush=True)
    try:
        n = db.count_questions(student_view=False)
    except Exception:
        n = 0
    if n == 0 and os.path.exists(SEED_FILE):
        if _start_seed_worker():
            print("[seed] 题库为空，已在后台开始导入 %s" % SEED_FILE, flush=True)
    return n


@asynccontextmanager
async def lifespan(app: FastAPI):
    with _seed_lock:
        SEED_STATE.update(state="idle", total=0, done=0, ok=0, rejected=0, message="")
    seed_if_empty()
    db.prune_import_previews()
    _start_leaderboard_worker()
    auto_upload.start_auto_upload_worker()
    try:
        local_image_count = sum(
            1 for entry in os.scandir(paths.IMAGES_DIR)
            if entry.is_file()
        )
    except OSError:
        local_image_count = 0
    try:
        bundled_image_count = sum(
            1 for entry in os.scandir(os.path.join(DIST_DIR, "images"))
            if entry.is_file()
        )
    except OSError:
        bundled_image_count = 0
    print(
        "images: %d 张（本机 %d 张 / 随包 %d 张）"
        % (local_image_count + bundled_image_count, local_image_count, bundled_image_count),
        flush=True,
    )
    tok = auth.admin_token()
    c = db.counts()
    print("[start] 题库 %d 道 / 用户 %d / 作答 %d" % (c["questions"], c["users"], c["attempts"]))
    src = "环境变量 ADMIN_TOKEN" if os.environ.get("ADMIN_TOKEN") else "data/admin_token.txt"
    print("[start] 管理员口令来源：%s（指纹 %s****）" % (src, tok[:4]))
    yield


app = FastAPI(title="一人一档高等数学练习推荐系统", version="V1.0", lifespan=lifespan)

# 同源部署优先；开发期放行 5173
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


VALIDATION_FIELD_LABELS = {
    "class_code": "class_code（班级码）",
    "local_class_code": "local_class_code（本地班级码）",
    "secret": "secret（口令）",
    "admin_secret": "admin_secret（管理口令）",
    "old_secret": "old_secret（原口令）",
    "new_secret": "new_secret（新口令）",
    "name": "name（班级名）",
}


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    messages = []
    for error in exc.errors():
        location = error.get("loc") or ()
        field = str(location[-1]) if location else "请求参数"
        label = VALIDATION_FIELD_LABELS.get(field, field)
        if error.get("type") == "missing":
            messages.append(f"字段 {label} 缺少")
        else:
            messages.append(f"字段 {label} 不合法")
    detail = "；".join(dict.fromkeys(messages)) or "请求参数不合法，请检查后重试"
    return JSONResponse({"detail": detail}, status_code=422)


@app.exception_handler(Exception)
async def internal_error_handler(request: Request, exc: Exception):
    request_id = os.urandom(6).hex()
    _log.exception(
        "Unhandled request error request_id=%s method=%s path=%s",
        request_id,
        request.method,
        request.url.path,
    )
    return JSONResponse(
        {
            "detail": {
                "code": "internal_error",
                "message": "导入服务处理失败，请稍后重试；若反复出现，请联系维护人员",
                "request_id": request_id,
            }
        },
        status_code=500,
    )


@app.middleware("http")
async def harden(request: Request, call_next):
    """Key 只在请求头里过一手：不读、不回写、不落日志。"""
    path = request.url.path
    method = request.method.upper()
    # 吃管理员口令的路径（/hide 是学生接口，不吃口令，必须排除）
    guarded = (
        path.startswith("/api/admin/")
        or (path == "/api/questions" and method == "POST")
        or (re.match(r"^/api/questions/[^/]+$", path) and method in ("GET", "PATCH", "PUT", "DELETE"))
        or (path.startswith("/api/questions/") and any(
            path.endswith(sfx) for sfx in (
                "/offline", "/restore", "/delete", "/undelete", "/rollback", "/edit_log")))
    )
    client_ip = request.client.host if request.client else "unknown"
    origin = request.headers.get("origin") or ""

    # 本次请求带的是有效管理员口令 → 标记「按管理员办事」。
    # 每个请求都显式设一次，避免线程复用串味。
    _mgr = (request.headers.get("x-admin-token") or "").strip()
    auth.mark_request_admin(bool(_mgr) and auth.is_admin(_mgr))

    def _secured(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Referrer-Policy"] = "same-origin"
        if origin and "Access-Control-Allow-Origin" not in resp.headers:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        return resp

    # 频控口径：只有「带了 X-Admin-Token 但口令不对」才计数。
    # 这样教师 Bearer、学生接口、匿名请求都不会被别人的爆破连坐；
    # 而正确口令永远放行并清零，管理员不会被锁死。
    bad_token = False
    if path_guarded := guarded:
        tok = (request.headers.get("x-admin-token") or "").strip()
        if tok:
            if auth.is_admin(tok):
                auth.clear_admin_failures(client_ip)
            elif auth.user_id_from(request.headers.get("authorization")):
                # 已登录的人在输口令：错口令不该算爆破，否则重试几次就把自己锁死，
                # 连登录状态一起遭殃（之前就是这么炸的）。直接拒绝，不计数。
                return _secured(JSONResponse({"detail": "管理员口令不正确"}, status_code=403))
            elif auth.admin_rate_limited(client_ip):
                return _secured(JSONResponse({"detail": "尝试次数过多，请 5 分钟后再试"}, status_code=429))
            else:
                bad_token = True
        # 不带 x-admin-token 的请求（教师 Bearer / 匿名 / 学生）不计数、不拦截

    response = await call_next(request)
    if path_guarded and bad_token and response.status_code in (401, 403):
        auth.record_admin_failure(client_ip)
    # 注意：这里绝不能对"任意成功请求"清零 —— 否则爆破者发 19 次错口令后
    # 再打一条匿名读题(200)就能把计数清空、无限重试。清零只发生在
    # 上面 pre-check 里"带了正确 X-Admin-Token"的分支。
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.get("/health")
def health():
    c = db.counts()
    return {"ok": True, "questions": c["questions"], "users": c["users"]}


@app.get("/api/instance/id")
def instance_id():
    """给启动器用：同一条 DATA_DIR 才有同一个 id，避免把 8000(旧版) 当成自己。"""
    import hashlib
    raw = os.path.abspath(db.DATA_DIR).lower().encode("utf-8")
    return {"id": hashlib.sha1(raw).hexdigest()[:12]}


@app.get("/api/seed/status")
def seed_status():
    return _seed_snapshot()


@app.post("/api/admin/seed/retry")
def retry_seed(x_admin_token: str = Header(None)):
    if not auth.is_admin(x_admin_token):
        raise HTTPException(403, "重试导入仅支持管理员口令")
    if _seed_snapshot()["state"] != "error":
        raise HTTPException(409, "当前没有失败的导入任务")
    if not os.path.exists(SEED_FILE):
        _seed_update(state="error", message="找不到题库文件：%s" % SEED_FILE)
        return _seed_snapshot()
    _start_seed_worker()
    return _seed_snapshot()


app.include_router(bank_router)
app.include_router(auth_router)
app.include_router(ai_router)
app.include_router(export_router)
app.include_router(leaderboard_router)
app.include_router(admin_router)
app.include_router(study_router)
app.include_router(cloud_admin_router)
app.include_router(qbank_router)
app.include_router(mybank_router)
app.include_router(client_state_router)
app.include_router(update_router)

if os.path.isdir(os.path.join(DIST_DIR, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST_DIR, "assets")), name="assets")

os.makedirs(paths.IMAGES_DIR, exist_ok=True)
app.mount(
    "/images",
    ImageStaticFiles([paths.IMAGES_DIR, os.path.join(DIST_DIR, "images")]),
    name="images",
)


@app.get("/{full_path:path}")
def spa(full_path: str):
    """前端单页应用回退。

    安全：只允许返回 dist 目录里的文件 —— 路径先 realpath，再校验仍在 dist 内，
    否则一律回 index.html。防止 `../../data/admin_token.txt` 这类穿越读文件。
    """
    if full_path.startswith("api/"):
        return JSONResponse({"detail": "接口不存在"}, status_code=404)
    dist_root = os.path.realpath(DIST_DIR)
    if full_path:
        target = os.path.realpath(os.path.join(dist_root, full_path))
        inside = os.path.commonpath([dist_root, target]) == dist_root
        if inside and os.path.isfile(target):
            return FileResponse(target, headers={"Cache-Control": "no-cache"})
        if not inside:
            return JSONResponse({"detail": "路径不合法"}, status_code=404)
    index = os.path.join(dist_root, "index.html")
    if os.path.isfile(index):
        return FileResponse(index, headers={"Cache-Control": "no-cache, must-revalidate"})
    return JSONResponse({"detail": "前端还没构建：请在 web 目录执行 npm run build，"
                                   "或直接用开发模式（npm run dev）"}, status_code=200)
