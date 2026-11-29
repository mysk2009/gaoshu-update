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
import shutil
import sys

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


def ensure_runtime_files():
    """把只读资源里缺的种子文件复制到可写目录（只补缺失，不覆盖）。"""
    _seed_frozen_data_dir()
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(IMAGES_DIR, exist_ok=True)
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


def dist_dir():
    if FROZEN and IS_MACOS:
        target = os.path.join(_user_app_root(), "web", "dist")
        if os.path.isdir(target):
            return target
    return os.path.join(RES_DIR, "web", "dist")
