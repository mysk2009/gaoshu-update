# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import auth, db  # noqa: E402
from app import routes_admin as ar  # noqa: E402
from app import routes_qbank as qr  # noqa: E402


class Checker:
    def __init__(self):
        self.passed = 0
        self.total = 0

    def run(self, name, check):
        self.total += 1
        try:
            result = check()
            if isinstance(result, tuple):
                ok, detail = result
            else:
                ok, detail = bool(result), ""
        except Exception:
            ok, detail = False, traceback.format_exc(limit=3).strip()
        if ok:
            self.passed += 1
            print(f"PASS {name}")
        else:
            print(f"FAIL {name}")
            if detail:
                print(f"     {detail}")


def file_md5(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def table_columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def table_count(table):
    with db.conn() as connection:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def stored_question(qid):
    with db.conn() as connection:
        row = connection.execute(
            "SELECT * FROM questions WHERE id=?", (qid,)
        ).fetchone()
    return dict(row) if row is not None else None


def clear_qbank_state(connection):
    for table in (
        "qbank_publish_state",
        "qbank_baseline",
        "qbank_active_class",
        "qbank_global_removed",
    ):
        connection.execute(f"DELETE FROM {table}")
    connection.execute(
        "DELETE FROM settings WHERE k LIKE 'qbank_%' OR k LIKE 'token:%'"
    )


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class PublishSession:
    def __init__(self):
        self.batches = []
        self.seq = 0

    def post(self, url, **kwargs):
        if url.endswith("/api/teacher/enter"):
            return FakeResponse(payload={"ok": True, "token": "selfcheck-token"})
        changes = kwargs["json"]["changes"]
        self.batches.append(len(changes))
        self.seq += len(changes)
        return FakeResponse(payload={"ok": True, "seq_max": self.seq})

    def close(self):
        return None


def main():
    checker = Checker()
    real_db = ROOT / "data" / "questions.db"
    if not real_db.is_file():
        print(f"FAIL 找不到真实题库: {real_db}")
        print("selfcheck: 0/1 passed")
        return 1

    md5_before = file_md5(real_db)
    original_db_path = db.DB_PATH
    original_session = qr.requests.Session
    original_upload_dir = ar.UPLOAD_DIR
    original_admin_env = os.environ.get("ADMIN_TOKEN")
    original_admin_cache = auth._admin_token_cache.get("value", "")
    temp_root = None

    try:
        temp_root = tempfile.TemporaryDirectory(prefix="gaoshu-qbank-local2-")
        temp_path = Path(temp_root.name)

        legacy_db = temp_path / "legacy.db"
        with sqlite3.connect(legacy_db) as connection:
            connection.execute(
                """
                CREATE TABLE qbank_publish_state (
                  qid TEXT PRIMARY KEY,
                  content_hash TEXT NOT NULL,
                  published_at TEXT,
                  action TEXT NOT NULL DEFAULT 'update'
                )
                """
            )
            connection.execute(
                "INSERT INTO qbank_publish_state"
                "(qid,content_hash,published_at,action) VALUES(?,?,?,?)",
                ("LEGACY-1", "legacy-hash", "2026-01-02 03:04:05", "add"),
            )
            connection.commit()
        db.DB_PATH = str(legacy_db)
        db.init_db()

        def check_migration():
            with db.conn() as connection:
                columns = table_columns(connection, "qbank_publish_state")
                row = connection.execute(
                    "SELECT class_code,qid,content_hash,published_at,action "
                    "FROM qbank_publish_state WHERE qid='LEGACY-1'"
                ).fetchone()
            ok = (
                {"class_code", "qid", "content_hash", "published_at", "action"}
                <= columns
                and row is not None
                and row["class_code"] == ""
                and row["content_hash"] == "legacy-hash"
                and row["action"] == "add"
            )
            return ok, {"columns": sorted(columns), "row": dict(row) if row else None}

        checker.run("旧库迁移保留数据并补 class_code", check_migration)

        work_db = temp_path / "questions-copy.db"
        shutil.copy2(real_db, work_db)
        db.DB_PATH = str(work_db)
        db.init_db()
        with db.conn() as connection:
            clear_qbank_state(connection)

        visible = db.list_questions(size=2000, student_view=True)[0]
        if len(visible) < 8:
            raise RuntimeError("可见题库至少需要 8 道题")
        qids = [question["id"] for question in visible[:8]]
        q_publish, q_switch, q_global, q_remove, q_seq, q_personal, _q7, _q8 = qids

        teacher_id = db.create_user(
            "local2-selfcheck-teacher", "selfcheck-pass", role="teacher"
        )
        student_id = db.create_user(
            "local2-selfcheck-student", "selfcheck-pass", role="student"
        )
        teacher_auth = f"Bearer {auth.make_token(teacher_id, 'teacher')}"
        student_auth = f"Bearer {auth.make_token(student_id, 'student')}"

        original_publish_answer = db.get_question(q_publish)["answer"]
        db.update_question(
            q_publish,
            {"answer": original_publish_answer + "-CLASS-A"},
            actor="selfcheck",
            role="admin",
            log=False,
        )
        pending_a = qr.qbank_pending(
            class_code="CLASSA",
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_b = qr.qbank_pending(
            class_code="CLASSB",
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_a_full = qr._pending_snapshot("CLASSA")[0]
        pending_b_full = qr._pending_snapshot("CLASSB")[0]
        publish_session_a = PublishSession()
        qr.requests.Session = lambda: publish_session_a
        published_a = qr.qbank_publish_now(
            qr.PublishNowIn(
                cloud_base="https://selfcheck.invalid",
                class_code="CLASSA",
                secret="selfcheck",
                limit=200,
            ),
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_b_after_a = qr.qbank_pending(
            class_code="CLASSB",
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_b_after_a_full = qr._pending_snapshot("CLASSB")[0]
        publish_session_b = PublishSession()
        qr.requests.Session = lambda: publish_session_b
        published_b = qr.qbank_publish_now(
            qr.PublishNowIn(
                cloud_base="https://selfcheck.invalid",
                class_code="CLASSB",
                secret="selfcheck",
                limit=200,
            ),
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_b_after_b = qr.qbank_pending(
            class_code="CLASSB",
            x_admin_token=None,
            authorization=teacher_auth,
        )
        pending_b_after_b_full = qr._pending_snapshot("CLASSB")[0]

        def check_multi_class():
            def ids(items):
                return {item["qid"] for item in items}
            ok = (
                q_publish in ids(pending_a_full)
                and q_publish in ids(pending_b_full)
                and q_publish in ids(pending_b_after_a_full)
                and q_publish not in ids(pending_b_after_b_full)
                and published_a["published"] > 0
                and published_b["published"] > 0
            )
            return ok, {
                "A_before": q_publish in ids(pending_a_full),
                "B_before": q_publish in ids(pending_b_full),
                "B_after_A": q_publish in ids(pending_b_after_a_full),
                "B_after_B": q_publish in ids(pending_b_after_b_full),
                "published": [published_a["published"], published_b["published"]],
            }

        checker.run("多班发布记录隔离且 B 班不漏发", check_multi_class)

        db.qbank_switch_class("CLASSA")
        switch_original = db.get_question(q_switch)
        db.qbank_apply_changes(
            [{
                "qid": q_switch,
                "action": "update",
                "payload": {"answer": "SWITCH-CLASS-A"},
            }],
            17,
        )
        switched = db.qbank_switch_class("CLASSB")
        restored_question = db.get_question(q_switch)

        def check_switch():
            with db.conn() as connection:
                applied_seq = connection.execute(
                    "SELECT v FROM settings WHERE k='qbank_applied_seq'"
                ).fetchone()
            ok = (
                table_count("qbank_baseline") == 0
                and switched["switched"] is True
                and switched["restored"] == 1
                and restored_question["answer"] == switch_original["answer"]
                and applied_seq is not None
                and applied_seq["v"] == "0"
            )
            return ok, {
                "switched": switched,
                "before": switch_original["answer"],
                "after": restored_question["answer"],
                "applied_seq": applied_seq["v"] if applied_seq else None,
            }

        checker.run("换班恢复 baseline、清表和归零班级进度", check_switch)

        db.qbank_apply_changes(
            [{
                "qid": q_global,
                "action": "update",
                "payload": {"answer": "CLASS-X"},
            }],
            20,
        )
        global_result = db.qbank_apply_global_changes(
            [{
                "seq": 21,
                "qid": q_global,
                "action": "update",
                "payload": {"answer": "GLOBAL-Y"},
            }],
            21,
        )

        def check_global_priority():
            answer = db.get_question(q_global)["answer"]
            return answer == "GLOBAL-Y" and global_result["applied"] == 1, {
                "answer": answer,
                "result": global_result,
            }

        checker.run("全局改动覆盖班级改动", check_global_priority)

        db.qbank_apply_changes(
            [{
                "qid": q_remove,
                "action": "update",
                "payload": {
                    "answer": "CLASS-REMOVE-ATTEMPT",
                    "proof_state": "rendered",
                },
            }],
            22,
        )
        remove_result = db.qbank_apply_global_changes(
            [{"seq": 23, "qid": q_remove, "action": "remove"}],
            23,
        )
        db.qbank_apply_changes(
            [{
                "qid": q_remove,
                "action": "update",
                "payload": {
                    "answer": "CLASS-CANNOT-REVIVE",
                    "proof_state": "rendered",
                },
            }],
            24,
        )

        def check_global_remove():
            row = stored_question(q_remove)
            listed = {
                question["id"]
                for question in db.list_questions(size=2000, student_view=True)[0]
            }
            return (
                remove_result["applied"] == 1
                and row is not None
                and row["proof_state"] == "offline"
                and q_remove not in listed
            ), {
                "result": remove_result,
                "proof_state": row["proof_state"] if row else None,
                "visible": q_remove in listed,
            }

        checker.run("全局下架强制生效且不能被班级改动复活", check_global_remove)

        current_global_seq = int(
            db.get_setting("qbank_applied_global_seq") or 0
        )
        high_seq = current_global_seq + 100
        db.qbank_apply_global_changes(
            [{
                "seq": high_seq,
                "qid": q_seq,
                "action": "update",
                "payload": {"answer": "SEQ-HIGH"},
            }],
            high_seq,
        )
        db.qbank_apply_global_changes(
            [{
                "seq": high_seq - 50,
                "qid": q_seq,
                "action": "update",
                "payload": {"answer": "SEQ-LOW"},
            }],
            high_seq - 50,
        )

        def check_global_seq():
            value = int(db.get_setting("qbank_applied_global_seq") or 0)
            return value == high_seq, {"expected": high_seq, "actual": value}

        checker.run("全局进度只前进不倒退", check_global_seq)

        personal_result = qr.qbank_apply_global(
            qr.ApplyGlobalIn(
                changes=[{
                    "seq": high_seq + 1,
                    "qid": q_personal,
                    "action": "update",
                    "payload": {"answer": "PERSONAL-GLOBAL"},
                }],
                seq=high_seq + 1,
            ),
            x_admin_token=None,
            authorization=student_auth,
        )

        def check_personal():
            answer = db.get_question(q_personal)["answer"]
            return (
                personal_result["applied"] == 1
                and answer == "PERSONAL-GLOBAL"
                and db.get_user(student_id)["class_code"] is None
            ), {"result": personal_result, "answer": answer}

        checker.run("个人用户未加班级也可应用全局改动", check_personal)

        os.environ["ADMIN_TOKEN"] = "local2-selfcheck-admin-token"
        auth._admin_token_cache["value"] = ""
        admin_token = auth.admin_token()
        ar.UPLOAD_DIR = str(temp_path / "_upload")
        test_app = FastAPI()
        test_app.include_router(ar.router)
        client = TestClient(test_app)
        csv_body = (
            "stem,answer,solution,kp_main,source,level,type,options\n"
            "自检导入题,1,[],函数极限,自检,1,calc,\n"
        ).encode("utf-8-sig")

        def import_status(headers):
            response = client.post(
                "/api/admin/import",
                headers=headers,
                files={"file": ("selfcheck.csv", csv_body, "text/csv")},
            )
            return response.status_code

        status_admin = import_status({"X-Admin-Token": admin_token})
        status_teacher = import_status({"Authorization": teacher_auth})
        status_student = import_status({"Authorization": student_auth})
        status_anonymous = import_status({})

        def check_permissions():
            actual = {
                "admin": status_admin,
                "teacher": status_teacher,
                "student": status_student,
                "anonymous": status_anonymous,
            }
            return actual == {
                "admin": 200,
                "teacher": 200,
                "student": 403,
                "anonymous": 401,
            }, actual

        checker.run("导入端点管理员/老师/学生/匿名权限", check_permissions)
    except Exception:
        checker.run("自测初始化与执行", lambda: (False, traceback.format_exc()))
    finally:
        qr.requests.Session = original_session
        ar.UPLOAD_DIR = original_upload_dir
        db.DB_PATH = original_db_path
        if original_admin_env is None:
            os.environ.pop("ADMIN_TOKEN", None)
        else:
            os.environ["ADMIN_TOKEN"] = original_admin_env
        auth._admin_token_cache["value"] = original_admin_cache
        if temp_root is not None:
            temp_root.cleanup()

    md5_after = file_md5(real_db)
    checker.run(
        "真实题库 md5 前后一致",
        lambda: (
            md5_before == md5_after,
            f"{md5_before} -> {md5_after}",
        ),
    )
    print(f"real db md5: {md5_before} -> {md5_after}")
    print(f"{checker.passed}/{checker.total} passed")
    return 0 if checker.passed == checker.total else 1


if __name__ == "__main__":
    raise SystemExit(main())
