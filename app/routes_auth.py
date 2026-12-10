# -*- coding: utf-8 -*-
"""账号 / 教师 / 班级 路由。学生自己注册就能用；教师由管理员创建。"""
import os
import secrets
import tempfile
import threading
import time
from typing import Any, List, Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app import auth, db, recommend, roster

router = APIRouter()
MAX_ROSTER_BYTES = 10 * 1024 * 1024
ROSTER_TOKEN_TTL = 15 * 60
_roster_tokens = {}
_roster_tokens_lock = threading.Lock()


class RegisterIn(BaseModel):
    nickname: str
    password: str
    class_code: Optional[str] = None


@router.post("/api/auth/register")
def register(body: RegisterIn, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if auth.register_rate_limited(client_ip):
        raise HTTPException(429, "注册尝试次数过多，请稍后再试", headers={"Retry-After": "300"})
    auth.record_register_attempt(client_ip)
    result = auth.register(body.nickname, body.password, (body.class_code or "").strip() or None)
    auth.save_last_user(result)
    return result


class LoginIn(BaseModel):
    nickname: str
    password: str


@router.post("/api/auth/login")
def login(body: LoginIn, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    result = auth.login(body.nickname, body.password, client_ip)
    auth.save_last_user(result)
    return result


@router.get("/api/auth/me")
def me(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "没登录")
    info = auth.user_by_token(authorization[7:].strip())
    if not info:
        raise HTTPException(401, "登录已失效，请重新登录")
    u = db.get_user(info["user_id"])
    return {"user": u, "role": info["role"]}


@router.post("/api/auth/logout")
def logout(authorization: Optional[str] = Header(None)):
    token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    auth.revoke_token(token)
    auth.clear_last_user()
    return {"ok": True, "message": "已退出登录"}


class MasterySettingsIn(BaseModel):
    half_life_days: Any


def _settings_user(authorization):
    user_id = auth.scope_user(authorization, None, strict_claim=True)
    if user_id is None:
        raise HTTPException(401, "请先登录")
    return user_id


@router.get("/api/settings/mastery")
def get_mastery_settings(authorization: Optional[str] = Header(None)):
    user_id = _settings_user(authorization)
    return {"half_life_days": int(recommend.user_half_life_days(user_id))}


@router.put("/api/settings/mastery")
def update_mastery_settings(body: MasterySettingsIn,
                            authorization: Optional[str] = Header(None)):
    user_id = _settings_user(authorization)
    value = body.half_life_days
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
        raise HTTPException(400, "半衰期要在 1–365 天之间")
    db.set_setting("half_life:%s" % user_id, value)
    return {"half_life_days": value}


class ClassIn(BaseModel):
    name: str


@router.post("/api/teacher/classes")
def create_class(body: ClassIn, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    if not (body.name or "").strip():
        raise HTTPException(400, "班级名不能为空")
    return db.create_class(info["user_id"], body.name.strip())


@router.get("/api/teacher/classes")
def list_classes(authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    return db.list_classes(info["user_id"])


@router.get("/api/teacher/classes/{code}/impact")
def class_impact(code: str, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, code)
    impact = db.class_impact(code)
    if impact is None:
        raise HTTPException(404, "班级不存在")
    return impact


@router.delete("/api/teacher/classes/{code}")
def delete_class(code: str, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, code)
    result = db.delete_class(code)
    if result is None:
        raise HTTPException(404, "班级不存在")
    return result


@router.get("/api/teacher/overview")
def overview(class_code: str, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    mine = {c["code"] for c in db.list_classes(info["user_id"])}
    if class_code not in mine:
        raise HTTPException(403, "这不是你名下的班级")
    students = db.class_students(class_code)
    # 错得最多的题
    hot = []
    with db.conn() as c:
        rows = c.execute(
            "SELECT a.question_id id, COUNT(*) n, SUM(CASE WHEN a.result='wrong' THEN 1 ELSE 0 END) w "
            "FROM attempts a JOIN users u ON u.id=a.user_id WHERE u.class_code=? "
            "GROUP BY a.question_id ORDER BY w DESC LIMIT 10", (class_code,)).fetchall()
    for r in rows:
        hot.append({"id": r["id"], "wrong_rate": round((r["w"] or 0) / r["n"], 3) if r["n"] else 0})
    return {"students": students, "hot_questions": hot}


def _teacher_roster_class(info, class_code):
    code = (class_code or "").strip().upper()
    mine = {c["code"] for c in db.list_classes(info["user_id"])}
    if code not in mine:
        raise HTTPException(403, "这不是你名下的班级")
    return code, mine


def _store_roster_token(teacher_id, class_code, rows):
    token = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _roster_tokens_lock:
        stale = [key for key, value in _roster_tokens.items()
                 if value["expires_at"] <= now]
        for key in stale:
            _roster_tokens.pop(key, None)
        _roster_tokens[token] = {
            "teacher_id": int(teacher_id),
            "class_code": class_code,
            "rows": rows,
            "expires_at": now + ROSTER_TOKEN_TTL,
        }
    return token


def _load_roster_token(token, teacher_id, class_code):
    token = (token or "").strip()
    with _roster_tokens_lock:
        cached = _roster_tokens.get(token)
        if not cached:
            return None
        if cached["expires_at"] <= time.monotonic():
            _roster_tokens.pop(token, None)
            return None
        if cached["teacher_id"] != int(teacher_id) or cached["class_code"] != class_code:
            raise HTTPException(403, "这份预览不属于当前教师或班级")
        return cached["rows"]


class RosterImportIn(BaseModel):
    class_code: str
    rows: Optional[List[Any]] = None
    token_from_parse: Optional[str] = None
    skipped_lines: Optional[List[int]] = None


class RosterEntryIn(BaseModel):
    class_code: str
    student_no: str
    real_name: str


class RosterUpdateIn(BaseModel):
    class_code: str
    student_no: Optional[str] = None
    real_name: Optional[str] = None


class RosterBulkDeleteIn(BaseModel):
    class_code: str
    student_nos: List[str]


@router.post("/api/teacher/roster/parse")
def roster_parse(file: UploadFile = File(...), class_code: str = Form(...),
                 student_no_col: Optional[str] = Form(None),
                 real_name_col: Optional[str] = Form(None),
                 auto_generate_no: bool = Form(True),
                 auto_no_prefix: Optional[str] = Form(None),
                 authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, mine = _teacher_roster_class(info, class_code)
    suffix = os.path.splitext(file.filename or "")[1].lower()
    if suffix not in (".csv", ".xlsx", ".xlsm", ".txt"):
        raise HTTPException(400, "只支持 .csv、.xlsx、.xlsm 或 .txt 文件")
    raw = file.file.read(MAX_ROSTER_BYTES + 1)
    if len(raw) > MAX_ROSTER_BYTES:
        raise HTTPException(413, "名单文件不能超过 10MB")

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp:
            temp.write(raw)
            temp_path = temp.name
        headers, raw_rows = roster.read_roster_table(temp_path, file.filename)
        suggested = roster.suggest_columns(headers)

        selected_student = (
            suggested["student_no_col"] if student_no_col is None
            else (student_no_col or "").strip() or None
        )
        selected_name = (
            suggested["real_name_col"] if real_name_col is None
            else (real_name_col or "").strip() or None
        )
        normalized_headers = {header.casefold() for header in headers}
        if selected_student and selected_student.casefold() not in normalized_headers:
            raise HTTPException(400, "找不到学号列「%s」，请重新指定" % selected_student)
        if not selected_name or selected_name.casefold() not in normalized_headers:
            raise HTTPException(400, "找不到姓名列，请指定列或下载模板")

        prefix = (auto_no_prefix or code).strip().upper()
        rows = roster.validate_rows(
            raw_rows, code, mine,
            student_no_col=selected_student,
            real_name_col=selected_name,
            auto_generate_no=auto_generate_no,
            auto_no_prefix=prefix,
        )
        sequence_warning = roster.looks_like_sequence(
            headers, raw_rows, selected_student,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except roster.RosterPermissionError as e:
        raise HTTPException(403, str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, "名单文件解析失败：%s" % e)
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass

    token = _store_roster_token(info["user_id"], code, rows)
    return {
        "rows": roster.public_rows(rows),
        "summary": roster.summary(rows),
        "token_from_parse": token,
        "headers": headers,
        "student_no_col": selected_student,
        "real_name_col": selected_name,
        "suggest": suggested,
        "mapping": {
            "student_no_col": selected_student,
            "real_name_col": selected_name,
            "auto_generate_no": auto_generate_no,
            "auto_no_prefix": prefix,
        },
        "sequence_warning": sequence_warning,
    }


@router.post("/api/teacher/roster/import")
def roster_import(body: RosterImportIn,
                  authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, mine = _teacher_roster_class(info, body.class_code)
    if body.token_from_parse:
        cached_rows = _load_roster_token(body.token_from_parse, info["user_id"], code)
        if cached_rows is None:
            raise HTTPException(400, "预览已失效，请重新上传文件")
        rows = cached_rows
    else:
        if body.rows is None:
            raise HTTPException(400, "请提供 rows 或 token_from_parse")
        try:
            rows = roster.validate_rows(body.rows, code, mine)
        except roster.RosterPermissionError as e:
            raise HTTPException(403, str(e))

    skipped_lines = {int(line) for line in (body.skipped_lines or [])}
    accepted = []
    rejected = []
    for row in rows:
        if row["line"] in skipped_lines:
            rejected.append({"line": row["line"], "reason": "已跳过此行"})
        elif row["status"] in ("invalid", "dup_in_file"):
            rejected.append({"line": row["line"], "reason": row["reason"]})
        else:
            accepted.append(row)

    try:
        counts = db.upsert_roster(accepted, db.now_str())
    except Exception as e:
        raise HTTPException(500, "导入失败，整批已回滚：%s" % e)
    return {
        "added": counts["added"],
        "updated": counts["updated"],
        "skipped": len(rejected),
        "rejected": rejected,
    }


@router.get("/api/teacher/roster")
def roster_list(class_code: str, authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, class_code)
    return db.roster_rows(code)


@router.get("/api/teacher/roster/template")
def roster_template(format: str = "csv",
                    authorization: Optional[str] = Header(None)):
    auth.require_teacher(authorization)
    format = (format or "csv").strip().lower()
    if format == "csv":
        return Response(
            content=roster.roster_template_csv().encode("utf-8"),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="roster_template.csv"',
            },
        )
    if format == "xlsx":
        return Response(
            content=roster.roster_template_xlsx(),
            media_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            headers={
                "Content-Disposition": (
                    'attachment; filename="roster_template.xlsx"'
                ),
            },
        )
    raise HTTPException(400, "模板格式只支持 csv 或 xlsx")


@router.post("/api/teacher/roster")
def roster_add(body: RosterEntryIn,
               authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, body.class_code)
    try:
        student_no, real_name = roster.validate_manual_entry(
            body.student_no, body.real_name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not db.add_roster(code, student_no, real_name, db.now_str()):
        raise HTTPException(409, "学号已存在，不能重复添加")
    return {"ok": True, "student_no": student_no, "real_name": real_name}


@router.post("/api/teacher/roster/bulk_delete")
def roster_bulk_delete(body: RosterBulkDeleteIn,
                       authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, body.class_code)
    deleted = db.delete_roster_many(code, body.student_nos)
    return {"deleted": deleted}


@router.patch("/api/teacher/roster/{student_no}")
def roster_update(student_no: str, body: RosterUpdateIn,
                  authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, body.class_code)
    current = next(
        (row for row in db.roster_rows(code) if row["student_no"] == student_no),
        None,
    )
    if not current:
        raise HTTPException(404, "名单里没有这个学号")
    new_student_no = student_no if body.student_no is None else body.student_no
    new_real_name = current["real_name"] if body.real_name is None else body.real_name
    try:
        new_student_no, new_real_name = roster.validate_manual_entry(
            new_student_no, new_real_name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    result = db.update_roster(code, student_no, new_student_no, new_real_name)
    if result is None:
        raise HTTPException(404, "名单里没有这个学号")
    if result is False:
        raise HTTPException(409, "新学号已存在，不能改成重复学号")
    return {
        "ok": True,
        "student_no": new_student_no,
        "real_name": new_real_name,
    }


@router.delete("/api/teacher/roster/{student_no}")
def roster_delete(student_no: str, class_code: str,
                  authorization: Optional[str] = Header(None)):
    info = auth.require_teacher(authorization)
    code, _ = _teacher_roster_class(info, class_code)
    if not db.delete_roster(code, student_no):
        raise HTTPException(404, "名单里没有这个学号")
    return {"ok": True}


class TeacherIn(BaseModel):
    nickname: str
    password: str


@router.post("/api/admin/teachers")
def create_teacher(body: TeacherIn, x_admin_token: Optional[str] = Header(None),
                   authorization: Optional[str] = Header(None)):
    auth.require_admin(x_admin_token, authorization)
    return auth.create_teacher(body.nickname, body.password)
