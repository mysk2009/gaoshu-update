# -*- coding: utf-8 -*-
"""路径解析：开发态 / 打包后（PyInstaller）都走这里。

打包后：
  RES_DIR  = 解包出来的只读资源（web/dist、data/questions.csv 等）
  DATA_DIR = %LOCALAPPDATA%\\GaoshuTiku\\data
开发态：
  RES_DIR  = 项目根目录
  DATA_DIR = 项目根目录\\data
"""
import os
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime

FROZEN = bool(getattr(sys, "frozen", False))
IS_MACOS = sys.platform == "darwin"

if FROZEN:
    RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
else:
    RES_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _user_app_root():
    override = os.environ.get("GS_USER_DATA_ROOT")
    if override:
        return os.path.abspath(override)
    if IS_MACOS:
        return os.path.join(
            os.path.expanduser("~"), "Library", "Application Support", "GaoshuTiku"
        )
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "GaoshuTiku")


def _pick_data_dir():
    env = os.environ.get("GS_DATA_DIR")
    if env:
        return env
    if not FROZEN:
        return os.path.join(RES_DIR, "data")
    return os.path.join(_user_app_root(), "data")


DATA_DIR = _pick_data_dir()
IMAGES_DIR = os.path.join(DATA_DIR, "images")
SEED_FILES = ("knowledge_points.json", "questions.db", "questions.csv", "qbank_official.json")
QBANK_VERSION_FILE = "qbank_version.json"
QBANK_VERSION_SETTING = "qbank_version"


def state_dir():
    """Writable per-user state directory (outside the bundled read-only assets)."""
    target = _user_app_root()
    os.makedirs(target, exist_ok=True)
    return target


def _seed_frozen_data_dir():
    """首次启动时把只读安装资源里的题库复制到用户数据目录。"""
    if not FROZEN:
        return
    db_path = os.path.join(DATA_DIR, "questions.db")
    if os.path.exists(db_path):
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    source_dir = os.path.join(RES_DIR, "data")
    if not os.path.isdir(source_dir):
        return
    for root, _dirs, files in os.walk(source_dir):
        rel = os.path.relpath(root, source_dir)
        target_root = DATA_DIR if rel == "." else os.path.join(DATA_DIR, rel)
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            dst = os.path.join(target_root, name)
            if os.path.exists(dst):
                continue
            try:
                shutil.copyfile(os.path.join(root, name), dst)
            except Exception as e:
                print("[warn] 复制 %s 失败：%s" % (os.path.join(rel, name), e))


def _version_key(value):
    """Compare date-style versions without treating 10 as older than 9."""
    parts = []
    current = ""
    current_is_digit = None
    for char in str(value or "").strip():
        is_digit = char.isdigit()
        if current and is_digit != current_is_digit:
            parts.append((0, int(current)) if current_is_digit else (1, current))
            current = ""
        current += char
        current_is_digit = is_digit
    if current:
        parts.append((0, int(current)) if current_is_digit else (1, current))
    return tuple(parts)


def _local_qbank_version(db_path):
    try:
        connection = sqlite3.connect(db_path, timeout=5)
        try:
            row = connection.execute(
                "SELECT v FROM settings WHERE k=?",
                (QBANK_VERSION_SETTING,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return "0"
    return str(row[0]) if row and row[0] is not None else "0"


def _backup_database(source_path, backup_path):
    """Create a consistent SQLite backup, including any active WAL content."""
    backup_dir = os.path.dirname(backup_path)
    os.makedirs(backup_dir, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=".questions-before-qbank-upgrade-",
        suffix=".db.tmp",
        dir=backup_dir,
    )
    os.close(fd)
    try:
        source = sqlite3.connect(source_path, timeout=10)
        destination = sqlite3.connect(temporary, timeout=10)
        try:
            source.backup(destination)
            destination.commit()
            check = destination.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise sqlite3.DatabaseError("备份库完整性检查失败")
        finally:
            destination.close()
            source.close()
        with open(temporary, "rb+") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, backup_path)
    except Exception:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def _stage_knowledge_points(source_path, data_dir):
    with open(source_path, "rb") as source:
        payload = source.read()
    parsed = json.loads(payload.decode("utf-8-sig"))
    fd, temporary = tempfile.mkstemp(
        prefix=".knowledge-points-upgrade-",
        suffix=".json.tmp",
        dir=data_dir,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return temporary, len(parsed)
    except Exception:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def _quote_identifier(name):
    return '"' + str(name).replace('"', '""') + '"'


def _mark_seeded_qbank_version(data_dir=None, bundle_dir=None):
    """Record the package version after the first seed, not after a failed upgrade."""
    data_dir = os.path.abspath(data_dir or DATA_DIR)
    bundle_dir = os.path.abspath(bundle_dir or RES_DIR)
    local_db = os.path.join(data_dir, "questions.db")
    manifest_path = os.path.join(bundle_dir, "data", QBANK_VERSION_FILE)
    if not os.path.isfile(local_db) or not os.path.isfile(manifest_path):
        return False
    try:
        with open(manifest_path, "r", encoding="utf-8-sig") as handle:
            version = str(json.load(handle).get("version") or "").strip()
        if not version:
            return False
        connection = sqlite3.connect(local_db, timeout=10)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                "k TEXT PRIMARY KEY, v TEXT)"
            )
            connection.execute(
                "INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)",
                (QBANK_VERSION_SETTING, version),
            )
            connection.commit()
        finally:
            connection.close()
        return True
    except Exception as exc:
        print("[qbank] 首次播种版本写入失败：%s" % exc, flush=True)
        return False


def _upgrade_qbank_if_needed(data_dir=None, bundle_dir=None):
    """Replace only questions and the qbank version after a safe backup."""
    data_dir = os.path.abspath(data_dir or DATA_DIR)
    bundle_dir = os.path.abspath(bundle_dir or RES_DIR)
    local_db = os.path.join(data_dir, "questions.db")
    bundled_data_dir = os.path.join(bundle_dir, "data")
    bundled_db = os.path.join(bundled_data_dir, "questions.db")
    bundled_kp = os.path.join(bundled_data_dir, "knowledge_points.json")
    manifest_path = os.path.join(bundled_data_dir, QBANK_VERSION_FILE)

    if not os.path.isfile(local_db) or not os.path.isfile(manifest_path):
        return False
    if os.path.exists(bundled_db):
        try:
            if os.path.samefile(local_db, bundled_db):
                return False
        except OSError:
            return False
    if not os.path.isfile(bundled_db):
        print("[qbank] 升级跳过：安装包缺少 questions.db", flush=True)
        return False

    knowledge_points_temporary = None
    knowledge_points_backup = None
    knowledge_points_replaced = False
    try:
        with open(manifest_path, "r", encoding="utf-8-sig") as handle:
            manifest = json.load(handle)
        if not isinstance(manifest, dict):
            raise ValueError("qbank_version.json 格式不正确")
        bundled_version = str(manifest.get("version") or "").strip()
        expected_questions = int(manifest.get("question_count"))
        expected_kps = int(manifest.get("knowledge_points"))
        if not bundled_version or expected_questions < 0 or expected_kps < 0:
            raise ValueError("qbank_version.json 缺少有效版本或计数")

        local_version = _local_qbank_version(local_db)
        if _version_key(bundled_version) <= _version_key(local_version):
            return False

        source = sqlite3.connect(bundled_db, timeout=10)
        try:
            source.row_factory = sqlite3.Row
            bundled_count = int(
                source.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
            )
        finally:
            source.close()
        if bundled_count != expected_questions:
            raise ValueError(
                "安装包题库计数不一致：清单 %d，实际 %d"
                % (expected_questions, bundled_count)
            )

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = os.path.join(
            data_dir,
            "backups",
            "questions_before_qbank_upgrade_%s.db" % timestamp,
        )
        try:
            _backup_database(local_db, backup_path)
        except Exception as exc:
            print(
                "[qbank] 升级中止：题库备份失败，继续使用旧题库：%s" % exc,
                flush=True,
            )
            return False

        local_kp = os.path.join(data_dir, "knowledge_points.json")
        if os.path.isfile(local_kp):
            knowledge_points_backup = os.path.join(
                data_dir,
                "knowledge_points_backup_%s.json" % timestamp,
            )
            shutil.copy2(local_kp, knowledge_points_backup)
        knowledge_points_temporary, bundled_kp_count = _stage_knowledge_points(
            bundled_kp,
            data_dir,
        )
        if bundled_kp_count != expected_kps:
            raise ValueError(
                "安装包知识点计数不一致：清单 %d，实际 %d"
                % (expected_kps, bundled_kp_count)
            )

        local = sqlite3.connect(local_db, timeout=10, isolation_level=None)
        try:
            local.execute("PRAGMA foreign_keys=OFF")
            local.execute("BEGIN IMMEDIATE")
            try:
                local.execute(
                    "CREATE TABLE IF NOT EXISTS settings ("
                    "k TEXT PRIMARY KEY, v TEXT)"
                )
                local_columns = [
                    row[1] for row in local.execute("PRAGMA table_info(questions)")
                ]
                if not local_columns:
                    raise sqlite3.DatabaseError("本地 questions 表不存在")

                source = sqlite3.connect(bundled_db, timeout=10)
                try:
                    source.row_factory = sqlite3.Row
                    source_columns = {
                        row[1] for row in source.execute("PRAGMA table_info(questions)")
                    }
                    insert_columns = [
                        column for column in local_columns
                        if column in source_columns
                    ]
                    if "id" not in insert_columns:
                        raise sqlite3.DatabaseError("本地题库缺少 id 列")
                    old_count = int(
                        local.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
                    )
                    local.execute("DELETE FROM questions")
                    column_sql = ",".join(
                        _quote_identifier(column) for column in insert_columns
                    )
                    placeholders = ",".join("?" for _ in insert_columns)
                    insert_sql = "INSERT INTO questions (%s) VALUES (%s)" % (
                        column_sql,
                        placeholders,
                    )
                    rows = source.execute(
                        "SELECT %s FROM questions" % column_sql
                    )
                    for row in rows:
                        local.execute(insert_sql, tuple(row))
                finally:
                    source.close()

                new_count = int(
                    local.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
                )
                if new_count != expected_questions:
                    raise sqlite3.DatabaseError(
                        "升级后题库计数不一致：期望 %d，实际 %d"
                        % (expected_questions, new_count)
                    )
                updated = local.execute(
                    "UPDATE settings SET v=? WHERE k=?",
                    (bundled_version, QBANK_VERSION_SETTING),
                )
                if updated.rowcount == 0:
                    local.execute(
                        "INSERT INTO settings(k,v) VALUES(?,?)",
                        (QBANK_VERSION_SETTING, bundled_version),
                    )

                os.replace(knowledge_points_temporary, local_kp)
                knowledge_points_temporary = None
                knowledge_points_replaced = True
                local.execute("COMMIT")
            except Exception:
                try:
                    local.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if knowledge_points_replaced:
                    if knowledge_points_backup:
                        shutil.copy2(knowledge_points_backup, local_kp)
                    else:
                        try:
                            os.remove(local_kp)
                        except OSError:
                            pass
                raise
        finally:
            local.close()

        print(
            "[qbank] 题库已升级 %d → %d（本地记录保留）"
            % (old_count, new_count),
            flush=True,
        )
        return True
    except Exception as exc:
        print("[qbank] 升级失败，继续使用旧题库：%s" % exc, flush=True)
        return False
    finally:
        if knowledge_points_temporary:
            try:
                os.remove(knowledge_points_temporary)
            except OSError:
                pass


def ensure_runtime_files():
    """Upgrade an existing qbank, then seed missing runtime files."""
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(IMAGES_DIR, exist_ok=True)
    had_local_db = os.path.isfile(os.path.join(DATA_DIR, "questions.db"))
    _upgrade_qbank_if_needed()
    _seed_frozen_data_dir()
    for name in SEED_FILES:
        dst = os.path.join(DATA_DIR, name)
        if os.path.exists(dst):
            continue
        src = os.path.join(RES_DIR, "data", name)
        if os.path.exists(src):
            try:
                shutil.copyfile(src, dst)
            except Exception as e:
                print("[warn] 复制 %s 失败：%s" % (name, e))
    if not had_local_db:
        _mark_seeded_qbank_version()


def dist_dir():
    if FROZEN and IS_MACOS:
        target = os.path.join(_user_app_root(), "web", "dist")
        if os.path.isdir(target):
            return target
    return os.path.join(RES_DIR, "web", "dist")
