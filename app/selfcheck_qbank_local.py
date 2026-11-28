# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import traceback
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import auth, db  # noqa: E402
from app import routes_qbank as qr  # noqa: E402
from fastapi import HTTPException  # noqa: E402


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
            ok, detail = False, traceback.format_exc(limit=2).strip()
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


def table_counts():
    with db.conn() as connection:
        attempts = connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        mastery = connection.execute("SELECT COUNT(*) FROM mastery").fetchone()[0]
    return int(attempts), int(mastery)


def stored_question(qid):
    with db.conn() as connection:
        row = connection.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    return dict(row) if row is not None else None


def publish_state_count():
    with db.conn() as connection:
        return int(
            connection.execute("SELECT COUNT(*) FROM qbank_publish_state").fetchone()[0]
        )


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class PublishSession:
    def __init__(self, fail_batch=None):
        self.trust_env = True
        self.fail_batch = fail_batch
        self.publish_batches = []
        self.seq = 0

    def post(self, url, **kwargs):
        if url.endswith("/api/teacher/enter"):
            return FakeResponse(payload={"ok": True, "token": "mock-token"})
        changes = kwargs["json"]["changes"]
        self.publish_batches.append(len(changes))
        if self.fail_batch is not None and len(self.publish_batches) >= self.fail_batch:
            return FakeResponse(status_code=500, payload={"detail": "mock failure"})
        self.seq += len(changes)
        return FakeResponse(payload={"ok": True, "count": len(changes), "seq_max": self.seq})

    def close(self):
        pass


def main():
    checker = Checker()
    real_db = ROOT / "data" / "questions.db"
    if not real_db.is_file():
        print(f"FAIL 找不到真实题库 {real_db}")
        print("selfcheck: 0/1 passed")
        return 1

    md5_before = file_md5(real_db)
    original_db_path = db.DB_PATH
    original_session = qr.requests.Session
    try:
        with tempfile.TemporaryDirectory(prefix="gaoshu-qbank-selfcheck-") as temp_dir:
            temp_db = Path(temp_dir) / "questions.db"
            shutil.copy2(real_db, temp_db)
            db.DB_PATH = str(temp_db)
            db.init_db()

            questions = db.qbank_question_snapshot()
            if len(questions) < 5:
                raise RuntimeError("题库至少需要 5 道题才能自测")
            qids = [question["id"] for question in questions]
            q_first, q_offline, q_apply, q_remove, q_invalid = qids[:5]

            teacher_id = db.create_user(
                "qbank-selfcheck-teacher",
                "selfcheck-pass",
                role="teacher",
            )
            student_id = db.create_user(
                "qbank-selfcheck-student",
                "selfcheck-pass",
                role="student",
            )
            teacher_auth = f"Bearer {auth.make_token(teacher_id, 'teacher')}"
            student_auth = f"Bearer {auth.make_token(student_id, 'student')}"

            first_pending = qr.qbank_pending(
                class_code="SELFCHK",
                x_admin_token=None,
                authorization=teacher_auth,
            )
            checker.run(
                "首次待发布全部是 add",
                lambda: (
                    first_pending["counts"]["add"] == len(questions)
                    and first_pending["counts"]["update"] == 0
                    and first_pending["counts"]["remove"] == 0,
                    first_pending,
                ),
            )

            first_question = db.get_question(q_first)
            db.qbank_save_publish_state([{
                "qid": q_first,
                "content_hash": qr._question_hash(first_question),
                "action": "add",
            }], visible_total=0, class_code="SELFCHK")
            second_pending = qr.qbank_pending(
                class_code="SELFCHK",
                x_admin_token=None,
                authorization=teacher_auth,
            )
            checker.run(
                "已发布一题后 add 少一条",
                lambda: (
                    second_pending["counts"]["add"] == len(questions) - 1,
                    second_pending["counts"],
                ),
            )

            db.update_question(
                q_first,
                {"answer": "HASH-CHANGE-ANSWER"},
                actor="selfcheck",
                role="admin",
                log=False,
            )
            third_pending = qr.qbank_pending(
                class_code="SELFCHK",
                x_admin_token=None,
                authorization=teacher_auth,
            )
            checker.run(
                "改答案后出现一条 update",
                lambda: (
                    third_pending["counts"]["update"] == 1
                    and {"qid": q_first, "action": "update"} in third_pending["items"],
                    third_pending["items"][:5],
                ),
            )

            offline_question = db.get_question(q_offline)
            db.qbank_save_publish_state([{
                "qid": q_offline,
                "content_hash": qr._question_hash(offline_question),
                "action": "add",
            }], visible_total=0, class_code="SELFCHK")
            db.update_question(
                q_offline,
                {"proof_state": "offline"},
                actor="selfcheck",
                role="admin",
                log=False,
            )
            offline_pending = qr.qbank_pending(
                class_code="SELFCHK",
                x_admin_token=None,
                authorization=teacher_auth,
            )
            checker.run(
                "下架一题后出现一条 remove",
                lambda: (
                    offline_pending["counts"]["remove"] == 1
                    and {"qid": q_offline, "action": "remove"} in offline_pending["items"],
                    offline_pending["items"][:5],
                ),
            )

            before_apply_counts = table_counts()
            update_changes = [{
                "seq": 10,
                "qid": q_apply,
                "action": "update",
                "payload": {"answer": "TEST-ANSWER"},
            }]
            first_apply = qr.qbank_apply(
                qr.ApplyIn(
                    changes=update_changes,
                    seq=10,
                    owner_user_id=student_id,
                ),
                authorization=student_auth,
            )
            checker.run(
                "apply update 覆盖本机答案",
                lambda: (
                    first_apply["applied"] == 1
                    and db.get_question(q_apply)["answer"] == "TEST-ANSWER",
                    first_apply,
                ),
            )
            after_apply_counts = table_counts()
            checker.run(
                "apply 不改 attempts 和 mastery",
                lambda: (
                    before_apply_counts == after_apply_counts,
                    f"{before_apply_counts} -> {after_apply_counts}",
                ),
            )

            remove_changes = [{
                "seq": 11,
                "qid": q_remove,
                "action": "remove",
                "payload": None,
            }]
            qr.qbank_apply(
                qr.ApplyIn(
                    changes=remove_changes,
                    seq=11,
                    owner_user_id=student_id,
                ),
                authorization=student_auth,
            )
            checker.run(
                "apply remove 只做软删",
                lambda: (
                    db.get_visible_question(q_remove) is None
                    and (db.get_question(q_remove) or {}).get("stem") is not None,
                    stored_question(q_remove),
                ),
            )

            before_repeat = stored_question(q_apply)
            repeat_apply = qr.qbank_apply(
                qr.ApplyIn(
                    changes=update_changes,
                    seq=10,
                    owner_user_id=student_id,
                ),
                authorization=student_auth,
            )
            after_repeat = stored_question(q_apply)
            checker.run(
                "同一批 apply 再跑一次结果不变",
                lambda: (
                    repeat_apply["applied"] == first_apply["applied"]
                    and before_repeat == after_repeat,
                    {"result": repeat_apply, "changed": before_repeat != after_repeat},
                ),
            )

            status = qr.qbank_status(
                x_admin_token=None,
                authorization=student_auth,
            )
            checker.run(
                "重复应用旧批次不会让应用进度倒退",
                lambda: (status["applied_seq"] == 11, status),
            )

            invalid_apply = qr.qbank_apply(
                qr.ApplyIn(
                    changes=[
                        {
                            "seq": 20,
                            "qid": q_invalid,
                            "action": "update",
                            "payload": "not-an-object",
                        },
                        {
                            "seq": 21,
                            "qid": q_invalid,
                            "action": "update",
                            "payload": {"answer": "VALID-AFTER-INVALID"},
                        },
                    ],
                    seq=21,
                    owner_user_id=student_id,
                ),
                authorization=student_auth,
            )
            checker.run(
                "非法 payload 跳过且其余照常应用",
                lambda: (
                    invalid_apply["failed"] == 1
                    and invalid_apply["applied"] == 1
                    and db.get_question(q_invalid)["answer"] == "VALID-AFTER-INVALID",
                    invalid_apply,
                ),
            )

            publish_before = qr.qbank_pending(
                class_code="SELFCHK",
                x_admin_token=None,
                authorization=teacher_auth,
            )
            publish_items, _publish_counts, _publish_questions = qr._pending_snapshot("SELFCHK")
            state_before_ids = set(db.qbank_publish_state("SELFCHK"))
            expected_state_total = len(
                state_before_ids | {item["qid"] for item in publish_items}
            )
            success_session = PublishSession()
            qr.requests.Session = lambda: success_session
            published = qr.qbank_publish_now(
                qr.PublishNowIn(
                    cloud_base="https://mock-cloud.invalid",
                    class_code="SELFCHK",
                    secret="mock-secret",
                    limit=200,
                ),
                x_admin_token=None,
                authorization=teacher_auth,
            )
            expected_batches = (publish_before["counts"]["total"] + 199) // 200
            checker.run(
                "publish_now 分批并成功后写 state",
                lambda: (
                    published["published"] == publish_before["counts"]["total"]
                    and published["batches"] == expected_batches
                    and len(success_session.publish_batches) == expected_batches
                    and all(size <= 200 for size in success_session.publish_batches)
                    and publish_state_count() == expected_state_total,
                    {
                        "result": published,
                        "batch_sizes": success_session.publish_batches,
                        "state": publish_state_count(),
                    },
                ),
            )

            with db.conn() as connection:
                connection.execute("DELETE FROM qbank_publish_state")
            failure_session = PublishSession(fail_batch=2)
            qr.requests.Session = lambda: failure_session
            try:
                qr.qbank_publish_now(
                    qr.PublishNowIn(
                        cloud_base="https://mock-cloud.invalid",
                        class_code="SELFCHK",
                        secret="mock-secret",
                        limit=200,
                    ),
                    x_admin_token=None,
                    authorization=teacher_auth,
                )
            except HTTPException as exc:
                failure_status = exc.status_code
            else:
                failure_status = 200
            checker.run(
                "publish_now 任一批失败时不写 state",
                lambda: (
                    failure_status == 502
                    and publish_state_count() == 0
                    and len(failure_session.publish_batches) >= 2,
                    {
                        "status": failure_status,
                        "state": publish_state_count(),
                        "calls": failure_session.publish_batches,
                    },
                ),
            )
    except Exception:
        checker.run("自测流程", lambda: (False, traceback.format_exc()))
    finally:
        qr.requests.Session = original_session
        db.DB_PATH = original_db_path

    md5_after = file_md5(real_db)
    checker.run(
        "真实库自测前后 MD5 一致",
        lambda: (
            md5_before == md5_after,
            f"{md5_before} -> {md5_after}",
        ),
    )
    print(f"real db md5: {md5_before} -> {md5_after}")
    print(f"selfcheck: {checker.passed}/{checker.total} passed")
    return 0 if checker.passed == checker.total else 1


if __name__ == "__main__":
    raise SystemExit(main())
