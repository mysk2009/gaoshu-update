# -*- coding: utf-8 -*-
"""Transactional updater for the externalized application runtime.

This module intentionally depends only on the Python standard library.  It is
bundled into the executable so that it remains available even when the
external ``runtime/app`` tree is broken.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
ALLOWED_PREFIXES = ("app/", "web/dist/")
# 根目录下允许单独更新的文件（精确匹配，不做前缀放行）
ALLOWED_ROOT_FILES = ("remote_update.py",)
WEB_DIST_PREFIX = "web/dist/"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg")
IMAGE_SIZE_TOLERANCE = 0.25
MAX_MANIFEST_BYTES = 512 * 1024
USER_AGENT = "GaoshuTiku-Updater/1"
DOWNLOAD_IDLE_TIMEOUT_SECONDS = 90
STATUS_STALE_TIMEOUT_SECONDS = 10 * 60
STATUS_LOCK_TIMEOUT_SECONDS = 0.25
DEFAULT_MANIFEST_URL = "https://gaoshu-update.onrender.com/latest.json"

_log = logging.getLogger("gaoshu.updater")
_install_root_override = None
_runtime_root_override = None
_status_lock = threading.RLock()
_worker_lock = threading.Lock()
_worker = None
_worker_stop_requested = threading.Event()
_active_download_response = None
_restart_requested = threading.Event()
_UNSET = object()
_IN_PROGRESS_STATES = frozenset(
    {"checking", "downloading", "verifying", "backing_up", "replacing"}
)


class UpdateError(RuntimeError):
    pass


class OfflineError(UpdateError):
    pass


class _DownloadStalledError(OfflineError):
    pass


class _UpdateCancelled(Exception):
    pass


def configure(install_root=_UNSET, runtime_dir=_UNSET, state_dir=_UNSET):
    """Configure paths before use (primarily for the frozen launcher)."""
    global _install_root_override, _runtime_root_override
    if install_root is not _UNSET:
        _install_root_override = (
            os.path.abspath(install_root) if install_root else None
        )
    if runtime_dir is not _UNSET:
        _runtime_root_override = (
            os.path.abspath(runtime_dir) if runtime_dir else None
        )
    if state_dir is not _UNSET and state_dir:
        os.environ["GS_UPDATE_STATE_DIR"] = os.path.abspath(state_dir)


def install_root():
    if _install_root_override:
        return _install_root_override
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def is_macos():
    return sys.platform == "darwin"


def _user_home():
    return os.path.expanduser("~")


def user_data_root():
    """Return the writable per-user application root.

    macOS keeps mutable runtime code outside the signed ``.app`` bundle.
    Windows intentionally keeps its already-validated install-directory layout.
    """
    override = os.environ.get("GS_USER_DATA_ROOT")
    if override:
        return os.path.abspath(override)
    if is_macos():
        return os.path.join(
            _user_home(), "Library", "Application Support", "GaoshuTiku"
        )
    base = os.environ.get("LOCALAPPDATA") or _user_home()
    return os.path.join(base, "GaoshuTiku")


def runtime_root():
    override = os.environ.get("GS_RUNTIME_ROOT")
    if override:
        return os.path.abspath(override)
    if _runtime_root_override:
        return _runtime_root_override
    if not getattr(sys, "frozen", False) and not is_macos():
        # 源码模式（python run.py / 启动高数题库.bat）：业务代码就在 app/
        return install_root()
    if is_macos():
        return os.path.join(user_data_root(), "runtime")
    return os.path.join(install_root(), "runtime")


def bundle_root():
    """Directory containing PyInstaller's bundled read-only resources."""
    if getattr(sys, "frozen", False):
        return os.path.abspath(
            getattr(sys, "_MEIPASS", os.path.join(install_root(), "_internal"))
        )
    internal = os.path.join(install_root(), "_internal")
    return internal if os.path.isdir(internal) else install_root()


def local_manifest_path():
    return os.path.join(runtime_root(), "manifest.json")


def web_dist_root():
    """Return the frontend tree that receives updates."""
    override = os.environ.get("GS_WEB_DIST_ROOT")
    if override:
        return os.path.abspath(override)
    if is_macos():
        return os.path.join(user_data_root(), "web", "dist")
    return os.path.join(bundle_root(), "web", "dist")


def _copy_missing_tree(source, destination):
    copied = 0
    if not os.path.isdir(source):
        return copied
    for root, _dirs, files in os.walk(source):
        relative = os.path.relpath(root, source)
        target_root = (
            destination if relative == "." else os.path.join(destination, relative)
        )
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            target = os.path.join(target_root, name)
            if os.path.exists(target):
                continue
            source_file = os.path.join(root, name)
            try:
                shutil.copy2(source_file, target)
                copied += 1
            except OSError as exc:
                _log.warning("failed to seed %s: %s", target, exc)
    return copied


def ensure_macos_runtime(bundle=None, user_root=None):
    """Seed mutable macOS runtime files from the app bundle once.

    Existing user files are never overwritten, so an updated runtime survives
    subsequent launches of the unchanged base ``.app``.
    """
    if not is_macos():
        return {"seeded": False, "copied": 0}
    source_bundle = os.path.abspath(bundle or bundle_root())
    target_root = os.path.abspath(user_root or user_data_root())
    runtime_source = os.path.join(source_bundle, "runtime")
    if not os.path.isdir(os.path.join(runtime_source, "app")):
        fallback = os.path.join(install_root(), "runtime")
        if os.path.isdir(os.path.join(fallback, "app")):
            runtime_source = fallback
    web_source = os.path.join(source_bundle, "web", "dist")
    if not os.path.isdir(runtime_source) or not os.path.isdir(web_source):
        raise UpdateError(
            "macOS 初始运行时代码不完整：runtime=%s web/dist=%s"
            % (runtime_source, web_source)
        )

    copied = _copy_missing_tree(
        runtime_source, os.path.join(target_root, "runtime")
    )
    copied += _copy_missing_tree(
        web_source, os.path.join(target_root, "web", "dist")
    )
    manifest_path = os.path.join(target_root, "runtime", "manifest.json")
    if not os.path.isfile(manifest_path):
        raise UpdateError("macOS 初始清单缺失：%s" % manifest_path)
    return {
        "seeded": True,
        "copied": copied,
        "runtimeRoot": os.path.join(target_root, "runtime"),
        "webDistRoot": os.path.join(target_root, "web", "dist"),
    }


def updater_state_dir():
    override = os.environ.get("GS_UPDATE_STATE_DIR")
    if override:
        target = os.path.abspath(override)
    else:
        target = os.path.join(user_data_root(), "updater")
    os.makedirs(target, exist_ok=True)
    return target


def _status_path():
    return os.path.join(updater_state_dir(), "status.json")


def _journal_path():
    return os.path.join(updater_state_dir(), "transaction.json")


def _last_install_path():
    return os.path.join(updater_state_dir(), "last-install.json")


def backup_root():
    return os.path.join(updater_state_dir(), "backup")


def staging_root():
    return os.path.join(updater_state_dir(), "staging")


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write(path, data, binary=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = "%s.%s.tmp" % (path, uuid.uuid4().hex)
    mode = "wb" if binary else "w"
    kwargs = {} if binary else {"encoding": "utf-8"}
    try:
        with open(temp, mode, **kwargs) as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass


def _atomic_json(path, data):
    _atomic_write(
        path,
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe_version(value):
    text = str(value or "").strip()
    if not text or len(text) > 128:
        raise UpdateError("版本号无效")
    return re.sub(r"[^0-9A-Za-z._-]+", "_", text)


def _current_manifest():
    data = _read_json(local_manifest_path())
    return data if isinstance(data, dict) else None


def current_version():
    env = os.environ.get("GAOSHU_APP_VERSION")
    if env:
        return str(env)
    manifest = _current_manifest()
    if manifest and manifest.get("version"):
        return str(manifest["version"])
    return "dev"


def load_config():
    config_path = os.environ.get("GS_UPDATE_CONFIG")
    if not config_path:
        config_path = os.path.join(install_root(), "update_config.json")
        if is_macos() and not os.path.isfile(config_path):
            config_path = os.path.join(bundle_root(), "update_config.json")
    raw = _read_json(config_path, {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    manifest_url = (
        (os.environ.get("GS_UPDATE_MANIFEST_URL") or "").strip()
        or str(raw.get("manifest_url") or "").strip()
        or DEFAULT_MANIFEST_URL
    )
    return {
        "manifest_url": manifest_url,
        "auto_check": bool(raw.get("auto_check", True)),
        "auto_apply": bool(raw.get("auto_apply", True)),
        "auto_restart": bool(raw.get("auto_restart", True)),
        "config_path": config_path,
    }


def _default_status():
    return {
        "state": "idle",
        "message": "尚未检查更新",
        "currentVersion": current_version(),
        "availableVersion": "",
        "progress": 0,
        "changedFiles": 0,
        "downloadedBytes": 0,
        "totalBytes": 0,
        "checkedAt": "",
        "backup": "",
        "error": "",
        "configured": bool(load_config()["manifest_url"]),
    }


def degraded_status(state="busy", message="更新服务响应较慢，请稍后重试"):
    """Return a fast, file-I/O-free status snapshot."""
    return {
        "state": state,
        "message": message,
        "currentVersion": "unknown",
        "availableVersion": "",
        "progress": 0,
        "changedFiles": 0,
        "downloadedBytes": 0,
        "totalBytes": 0,
        "checkedAt": "",
        "backup": "",
        "error": "",
        "configured": None,
        "running": None,
        "restartPending": _restart_requested.is_set(),
        "degraded": True,
    }


def get_status(timeout=STATUS_LOCK_TIMEOUT_SECONDS):
    """Read updater status without ever waiting indefinitely for its locks."""
    try:
        wait_seconds = max(0.0, float(timeout))
    except (TypeError, ValueError):
        wait_seconds = STATUS_LOCK_TIMEOUT_SECONDS
    deadline = time.monotonic() + wait_seconds
    if not _status_lock.acquire(timeout=wait_seconds):
        return degraded_status(
            "busy", "更新器正忙，暂时无法读取状态，请稍后重试"
        )
    try:
        status = _read_json(_status_path(), None)
        if not isinstance(status, dict):
            status = _default_status()
        running = _worker_is_alive(max(0.0, deadline - time.monotonic()))
        if running is None:
            return degraded_status(
                "busy", "更新器正忙，暂时无法读取状态，请稍后重试"
            )
        in_progress = status.get("state") in _IN_PROGRESS_STATES
        stale = in_progress and _status_is_stale(status)
        if in_progress and (not running or stale):
            # Do not mutate the status file or stop the worker from a status
            # read.  Either action can block behind the worker and recreate the
            # exact request starvation this fast path is meant to prevent.
            status = dict(status)
            status.update(
                state="interrupted",
                message="上次更新中断，可以重新检查",
                progress=0,
                error="",
            )
        status = dict(status)
        status.setdefault("currentVersion", "unknown")
        status.setdefault("configured", None)
        status["running"] = running
        status["restartPending"] = _restart_requested.is_set()
        return status
    finally:
        _status_lock.release()


def _set_status(**changes):
    with _status_lock:
        status = _read_json(_status_path(), None)
        if not isinstance(status, dict):
            status = _default_status()
        status.update(changes)
        status["currentVersion"] = current_version()
        status["configured"] = bool(load_config()["manifest_url"])
        status["updatedAt"] = _now_iso()
        _atomic_json(_status_path(), status)
        return dict(status)


def _worker_is_alive(timeout=None):
    if timeout is None:
        acquired = _worker_lock.acquire()
    else:
        acquired = _worker_lock.acquire(timeout=max(0.0, float(timeout)))
    if not acquired:
        return None
    try:
        return bool(_worker and _worker.is_alive())
    finally:
        _worker_lock.release()


def _status_is_stale(status, now=None):
    raw = str(status.get("updatedAt") or "").strip()
    if not raw:
        return False
    try:
        updated_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=current.tzinfo)
    try:
        age = current - updated_at.astimezone(timezone.utc)
    except (OverflowError, TypeError, ValueError):
        return False
    return age.total_seconds() > STATUS_STALE_TIMEOUT_SECONDS


def _request_worker_stop():
    _worker_stop_requested.set()
    with _worker_lock:
        response = _active_download_response
    if response is not None:
        try:
            response.close()
        except Exception:
            pass


def _raise_if_worker_stopped():
    if _worker_stop_requested.is_set():
        raise _UpdateCancelled()


def _manifest_file(path):
    if str(path).startswith(WEB_DIST_PREFIX):
        relative = PurePosixPath(path).relative_to("web/dist").parts
        return os.path.join(web_dist_root(), *relative)
    return os.path.join(runtime_root(), *PurePosixPath(path).parts)


def _replace_file_across_disks(source, target):
    """跨盘也安全的「替换目标文件」：先拷到目标同盘的临时名，再 rename。"""
    source = Path(source)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _same_drive(source, target):
        os.replace(source, target)
        return
    tmp = target.with_name(target.name + ".upd-new")
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass
    try:
        shutil.copy2(source, tmp)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    try:
        source.unlink()
    except OSError:
        pass


def _same_drive(left, right):
    try:
        return Path(left).resolve().drive.lower() == Path(right).resolve().drive.lower()
    except Exception:  # noqa: BLE001
        return False


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_image(rel_path: str) -> bool:
    return str(rel_path).lower().endswith(IMAGE_EXTS)


def _response_header(response, name):
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    lowered = str(name).lower()
    for key, candidate in headers.items():
        if str(key).lower() == lowered:
            return candidate
    return None


def _cf_polished_orig_size(value):
    """Return the declared origin size from a cf-polished header."""
    if value is None:
        return None
    for part in str(value).split(","):
        key, separator, raw_value = part.partition("=")
        if separator and key.strip().lower() == "orig_size":
            try:
                return int(raw_value.strip())
            except ValueError as exc:
                raise UpdateError(
                    "cf-polished 的 orig_size 无效：%s" % value
                ) from exc
    return None


def _validate_download_content(
    rel_path,
    actual_size,
    expected_size,
    actual_sha256=None,
    expected_sha256=None,
    context="文件",
    cf_polished_header=None,
    cf_polished_orig_size=None,
):
    """Validate one downloaded or staged file.

    Cloudflare Polish may recompress an image.  A matching ``orig_size`` in
    the ``cf-polished`` response header proves that the server's origin image
    is the file declared by the manifest.  Without that proof, images retain
    the bounded 25% size tolerance.  Non-images always require an exact size
    and SHA-256 match.
    """
    actual_size = int(actual_size)
    expected_size = int(expected_size)
    if _is_image(rel_path):
        if actual_size <= 0:
            raise UpdateError(
                "%s图片校验失败：%s（下载内容为空，清单 %d 字节）"
                % (context, rel_path, expected_size)
            )
        if cf_polished_orig_size is None and cf_polished_header is not None:
            cf_polished_orig_size = _cf_polished_orig_size(cf_polished_header)
        if cf_polished_orig_size is not None:
            if int(cf_polished_orig_size) != expected_size:
                raise UpdateError(
                    "%s图片校验失败：%s（cf-polished orig_size=%s，"
                    "清单 %d 字节；服务器原图与清单不是同一份）"
                    % (
                        context,
                        rel_path,
                        cf_polished_orig_size,
                        expected_size,
                    )
                )
            return
        difference = abs(actual_size - expected_size) / max(expected_size, 1)
        if difference > IMAGE_SIZE_TOLERANCE:
            raise UpdateError(
                "%s图片校验失败：%s（实际 %d 字节，清单 %d 字节，偏差 %.1f%%）"
                % (
                    context,
                    rel_path,
                    actual_size,
                    expected_size,
                    difference * 100,
                )
            )
        return
    if actual_size != expected_size:
        raise UpdateError(
            "%s文件大小校验失败：%s（实际 %d 字节，清单 %d 字节）"
            % (context, rel_path, actual_size, expected_size)
        )
    if actual_sha256 != expected_sha256:
        raise UpdateError(
            "%ssha256 校验失败：%s（实际 %d 字节，清单 %d 字节）"
            % (context, rel_path, actual_size, expected_size)
        )


def _validate_manifest_file(
    path, item, context="文件", cf_polished_orig_size=None
):
    actual_size = os.path.getsize(path)
    if _is_image(item["path"]):
        _validate_download_content(
            item["path"],
            actual_size,
            item["size"],
            context=context,
            cf_polished_orig_size=cf_polished_orig_size,
        )
        return
    _validate_download_content(
        item["path"],
        actual_size,
        item["size"],
        _file_sha256(path),
        item["sha256"],
        context,
    )


def _validate_relative_path(raw):
    text = str(raw or "").replace("\\", "/").strip()
    path = PurePosixPath(text)
    if (
        not text
        or path.is_absolute()
        or ".." in path.parts
        or "." in path.parts
        or not (
            any(text.startswith(prefix) for prefix in ALLOWED_PREFIXES)
            or text in ALLOWED_ROOT_FILES
        )
    ):
        raise UpdateError("清单包含不允许的文件路径：%s" % raw)
    return path.as_posix()


def _normalize_manifest(payload, manifest_url):
    if not isinstance(payload, dict):
        raise UpdateError("云端清单不是 JSON 对象")
    schema = int(payload.get("schema") or 0)
    if schema != SCHEMA_VERSION:
        raise UpdateError("不支持的清单版本：%s" % schema)
    version = str(payload.get("version") or "").strip()
    if not version:
        raise UpdateError("云端清单缺少版本号")
    files = payload.get("files")
    if not isinstance(files, list):
        raise UpdateError("云端清单缺少 files")
    normalized = []
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            raise UpdateError("文件条目格式错误")
        path = _validate_relative_path(item.get("path"))
        if path in seen:
            raise UpdateError("云端清单包含重复路径：%s" % path)
        seen.add(path)
        try:
            size = int(item.get("size"))
        except (TypeError, ValueError):
            raise UpdateError("文件大小无效：%s" % path)
        if size < 0:
            raise UpdateError("文件大小无效：%s" % path)
        sha256 = str(item.get("sha256") or "").lower()
        if not SHA256_RE.match(sha256):
            raise UpdateError("sha256 无效：%s" % path)
        raw_url = str(item.get("url") or "").strip()
        url = urllib.parse.urljoin(manifest_url, raw_url or path)
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            raise UpdateError("文件下载地址不安全：%s" % path)
        normalized.append({
            "path": path,
            "size": size,
            "sha256": sha256,
            "url": url,
        })
    return {
        "schema": SCHEMA_VERSION,
        "version": version,
        "generated_at": str(payload.get("generated_at") or ""),
        "files": normalized,
    }


def _fetch_manifest(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_MANIFEST_BYTES:
                raise UpdateError("云端清单过大")
            raw = response.read(MAX_MANIFEST_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OfflineError("无法连接更新服务器：%s" % exc)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise UpdateError("云端清单过大")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise UpdateError("云端清单不是有效 UTF-8 JSON：%s" % exc)
    return _normalize_manifest(payload, url)


def _compare(remote):
    changed = []
    current_files = {}
    for item in remote["files"]:
        target = _manifest_file(item["path"])
        matches = False
        if os.path.isfile(target):
            try:
                _validate_manifest_file(target, item, "本地")
                matches = True
                current_files[item["path"]] = item["sha256"]
            except OSError:
                matches = False
            except UpdateError:
                matches = False
        if not matches:
            changed.append(dict(item))
    previous = _current_manifest() or {}
    old_paths = {
        str(item.get("path") or "")
        for item in previous.get("files") or []
        if isinstance(item, dict)
    }
    new_paths = {item["path"] for item in remote["files"]}
    removed = sorted(
        path for path in old_paths - new_paths
        if path and (
            any(path.startswith(prefix) for prefix in ALLOWED_PREFIXES)
            or path in ALLOWED_ROOT_FILES
        )
    )
    version_changed = str(previous.get("version") or "") != remote["version"]
    return changed, removed, version_changed or bool(changed or removed)


def _download_file(item, destination, progress_cb):
    global _active_download_response
    request = urllib.request.Request(item["url"], headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    written = 0
    last_progress = time.monotonic()
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    try:
        with urllib.request.urlopen(
            request, timeout=DOWNLOAD_IDLE_TIMEOUT_SECONDS
        ) as response, open(destination, "wb") as out:
            last_progress = time.monotonic()
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if status != 200:
                raise UpdateError(
                    "下载 %s 返回 HTTP %s，要求 HTTP 200"
                    % (item["path"], status)
                )
            cf_polished_header = None
            cf_polished_orig_size = None
            max_download_size = item["size"]
            if _is_image(item["path"]):
                cf_polished_header = _response_header(
                    response, "cf-polished"
                )
                cf_polished_orig_size = _cf_polished_orig_size(
                    cf_polished_header
                )
                if cf_polished_orig_size is not None:
                    if cf_polished_orig_size != item["size"]:
                        raise UpdateError(
                            "下载图片校验失败：%s（cf-polished "
                            "orig_size=%s，清单 %d 字节；服务器原图与"
                            "清单不是同一份）"
                            % (
                                item["path"],
                                cf_polished_orig_size,
                                item["size"],
                            )
                        )
                    # The matching origin size is the integrity proof; Polish
                    # may change the delivered size without a useful bound.
                    max_download_size = None
                else:
                    max_download_size = int(
                        item["size"] * (1 + IMAGE_SIZE_TOLERANCE)
                    )
            with _worker_lock:
                _active_download_response = response
            try:
                _raise_if_worker_stopped()
                # read1 returns as soon as any data arrives, so a slow trickle
                # still refreshes the application-level progress clock.
                read = getattr(response, "read1", None) or response.read
                while True:
                    _raise_if_worker_stopped()
                    chunk = read(256 * 1024)
                    now = time.monotonic()
                    if now - last_progress >= DOWNLOAD_IDLE_TIMEOUT_SECONDS:
                        raise _DownloadStalledError(
                            "下载 %s 无响应，请稍后重试" % item["path"]
                        )
                    if not chunk:
                        break
                    last_progress = now
                    written += len(chunk)
                    if (
                        max_download_size is not None
                        and written > max_download_size
                    ):
                        _validate_download_content(
                            item["path"],
                            written,
                            item["size"],
                            digest.hexdigest(),
                            item["sha256"],
                            "下载",
                            cf_polished_header,
                        )
                    digest.update(chunk)
                    out.write(chunk)
                    progress_cb(len(chunk))
            finally:
                with _worker_lock:
                    if _active_download_response is response:
                        _active_download_response = None
    except _UpdateCancelled:
        raise
    except _DownloadStalledError:
        raise
    except (
        urllib.error.URLError,
        TimeoutError,
        socket.timeout,
        OSError,
        ValueError,
        http.client.HTTPException,
    ) as exc:
        _raise_if_worker_stopped()
        stalled = (
            isinstance(exc, (TimeoutError, socket.timeout))
            or time.monotonic() - last_progress >= DOWNLOAD_IDLE_TIMEOUT_SECONDS
        )
        if stalled:
            raise _DownloadStalledError(
                "下载 %s 无响应，请稍后重试" % item["path"]
            ) from exc
        raise OfflineError("下载 %s 失败：%s" % (item["path"], exc)) from exc
    except Exception:
        _raise_if_worker_stopped()
        raise
    actual = digest.hexdigest()
    _validate_download_content(
        item["path"],
        written,
        item["size"],
        actual,
        item["sha256"],
        "下载",
        cf_polished_header,
        cf_polished_orig_size,
    )
    if _is_image(item["path"]):
        if cf_polished_orig_size is not None:
            _log.info(
                "图片经 CDN 优化：清单 %d（orig_size=%d）→ 实际 %d 字节：%s",
                item["size"],
                cf_polished_orig_size,
                written,
                item["path"],
            )
        else:
            _log.info(
                "图片宽松校验通过：%s 实际 %d 字节，清单 %d 字节",
                item["path"],
                written,
                item["size"],
            )
    return cf_polished_orig_size


def _make_backup(old_version, files, old_manifest):
    version_dir = _safe_version(old_version or "unknown")
    target = os.path.join(backup_root(), version_dir)
    if os.path.isdir(target):
        shutil.rmtree(target)
    os.makedirs(target, exist_ok=True)
    entries = []
    for relative in files:
        safe_relative = _validate_relative_path(relative)
        source = _manifest_file(safe_relative)
        existed = os.path.isfile(source)
        backup = os.path.join(target, *PurePosixPath(safe_relative).parts)
        if existed:
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            shutil.copy2(source, backup)
        entries.append({"path": safe_relative, "existed": existed})
    manifest_backup = os.path.join(target, "_manifest.json")
    if old_manifest is not None:
        _atomic_json(manifest_backup, old_manifest)
    elif os.path.isfile(local_manifest_path()):
        shutil.copy2(local_manifest_path(), manifest_backup)
    return target, entries, manifest_backup


def _restore_entries(journal):
    backup_dir = journal["backup_dir"]
    errors = []
    for entry in reversed(journal.get("entries") or []):
        relative = _validate_relative_path(entry.get("path"))
        target = _manifest_file(relative)
        backup = os.path.join(backup_dir, *PurePosixPath(relative).parts)
        try:
            if entry.get("existed") and os.path.isfile(backup):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(backup, target)
            elif not entry.get("existed") and os.path.exists(target):
                os.remove(target)
        except OSError as exc:
            errors.append("%s: %s" % (relative, exc))
    manifest_backup = journal.get("manifest_backup")
    try:
        if manifest_backup and os.path.isfile(manifest_backup):
            os.makedirs(os.path.dirname(local_manifest_path()), exist_ok=True)
            shutil.copy2(manifest_backup, local_manifest_path())
        elif os.path.exists(local_manifest_path()):
            os.remove(local_manifest_path())
    except OSError as exc:
        errors.append("manifest: %s" % exc)
    return errors


def _rollback_journal(journal, reason):
    errors = _restore_entries(journal)
    if os.path.exists(_journal_path()):
        try:
            os.remove(_journal_path())
        except OSError:
            pass
    if errors:
        message = "回滚未完全成功：%s" % "；".join(errors)
        _set_status(state="rollback_failed", message=message, error=reason)
        return False
    _set_status(
        state="failed_rolled_back",
        message="更新失败，已自动回滚到原版本",
        progress=0,
        error=str(reason),
        backup=journal.get("backup_dir") or "",
    )
    return True


def recover_pending_update():
    """Finish or undo an interrupted transaction before business code loads."""
    journal = _read_json(_journal_path(), None)
    if not isinstance(journal, dict):
        return {"recovered": False}
    current = _current_manifest() or {}
    if (
        str(current.get("version") or "") == str(journal.get("new_version") or "")
        and not _restore_entries_needed(journal)
    ):
        try:
            os.remove(_journal_path())
        except OSError:
            pass
        return {"recovered": True, "rolledBack": False}
    ok = _rollback_journal(journal, "检测到上次更新中断")
    return {"recovered": True, "rolledBack": ok}


def _restore_entries_needed(journal):
    # A manifest at the new version is the transaction commit point.
    return False


def _apply(remote, config, auto):
    _raise_if_worker_stopped()
    old_manifest = _current_manifest()
    old_version = str((old_manifest or {}).get("version") or current_version())
    changed, removed, has_update = _compare(remote)
    if not has_update:
        _set_status(
            state="up_to_date",
            message="已是最新版本",
            availableVersion="",
            progress=100,
            changedFiles=0,
            checkedAt=_now_iso(),
        )
        return get_status()

    _set_status(
        state="available",
        message="发现新版本 %s" % remote["version"],
        availableVersion=remote["version"],
        changedFiles=len(changed) + len(removed),
        progress=0,
        checkedAt=_now_iso(),
    )
    if not auto:
        return get_status()

    safe_new = _safe_version(remote["version"])
    stage_dir = os.path.join(staging_root(), safe_new)
    if os.path.isdir(stage_dir):
        shutil.rmtree(stage_dir)
    os.makedirs(stage_dir, exist_ok=True)
    total_bytes = sum(item["size"] for item in changed)
    downloaded = 0
    _set_status(
        state="downloading",
        message="正在下载 %d 个文件" % len(changed),
        progress=0,
        changedFiles=len(changed) + len(removed),
        downloadedBytes=0,
        totalBytes=total_bytes,
    )

    def progress(count):
        nonlocal downloaded
        _raise_if_worker_stopped()
        downloaded += count
        percent = min(96, int(downloaded * 96 / total_bytes)) if total_bytes else 96
        _set_status(progress=percent, downloadedBytes=downloaded)

    staged = []
    manifest_offset = 0
    for item in changed:
        _raise_if_worker_stopped()
        destination = os.path.join(stage_dir, *PurePosixPath(item["path"]).parts)
        polished_orig_size = _download_file(item, destination, progress)
        staged.append((destination, item, polished_orig_size))
        manifest_offset += 1
        _set_status(message="正在下载 %d/%d" % (manifest_offset, len(changed)))

    _raise_if_worker_stopped()
    _set_status(state="verifying", message="正在校验所有下载文件", progress=98)
    polished_by_path = {}
    for destination, item, polished_orig_size in staged:
        _validate_manifest_file(
            destination,
            item,
            "暂存",
            cf_polished_orig_size=polished_orig_size,
        )
        polished_by_path[item["path"]] = polished_orig_size

    all_paths = [
        item["path"] for item in remote["files"]
    ] + removed
    _raise_if_worker_stopped()
    _set_status(state="backing_up", message="正在备份原版本", progress=99)
    backup_dir, entries, manifest_backup = _make_backup(
        old_version, all_paths, old_manifest,
    )
    journal = {
        "schema": SCHEMA_VERSION,
        "old_version": old_version,
        "new_version": remote["version"],
        "backup_dir": backup_dir,
        "manifest_backup": manifest_backup,
        "entries": entries,
        "phase": "replacing",
        "started_at": _now_iso(),
    }
    _atomic_json(_journal_path(), journal)
    _set_status(state="replacing", message="正在替换应用文件", progress=99, backup=backup_dir)

    try:
        stage_by_path = {
            item["path"]: destination for destination, item, _polished in staged
        }
        for item in remote["files"]:
            target = _manifest_file(item["path"])
            source = stage_by_path.get(item["path"])
            if source:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                _replace_file_across_disks(source, target)
        for relative in removed:
            target = _manifest_file(relative)
            if os.path.exists(target):
                os.remove(target)
        for item in remote["files"]:
            target = _manifest_file(item["path"])
            _validate_manifest_file(
                target,
                item,
                "替换后",
                cf_polished_orig_size=polished_by_path.get(item["path"]),
            )
        _atomic_json(local_manifest_path(), remote)
    except Exception as exc:
        _rollback_journal(journal, exc)
        raise
    else:
        try:
            os.remove(_journal_path())
        except OSError:
            pass
        _atomic_json(_last_install_path(), {
            "version": remote["version"],
            "previous_version": old_version,
            "backup_dir": backup_dir,
            "installed_at": _now_iso(),
        })
        try:
            shutil.rmtree(stage_dir)
        except OSError:
            pass
        _set_status(
            state="updated",
            message="已更新到 %s" % remote["version"],
            currentVersion=remote["version"],
            availableVersion="",
            progress=100,
            changedFiles=len(changed) + len(removed),
            backup=backup_dir,
            error="",
        )
        if (
            config.get("auto_restart", True)
            and os.environ.get("GS_UPDATE_SUPPRESS_RESTART") != "1"
        ):
            _restart_requested.set()
        return get_status()


def _worker_main(manifest_url, auto_apply):
    try:
        _set_status(state="checking", message="正在检查软件更新", progress=0, error="")
        remote = _fetch_manifest(manifest_url)
        _raise_if_worker_stopped()
        changed, removed, has_update = _compare(remote)
        if not has_update:
            _set_status(
                state="up_to_date",
                message="已是最新版本",
                availableVersion="",
                changedFiles=0,
                progress=100,
                checkedAt=_now_iso(),
                error="",
            )
            return
        _set_status(
            state="available",
            message="发现新版本 %s" % remote["version"],
            availableVersion=remote["version"],
            changedFiles=len(changed) + len(removed),
            progress=0,
            checkedAt=_now_iso(),
            error="",
        )
        if auto_apply:
            _apply(remote, load_config(), True)
    except _UpdateCancelled:
        return
    except _DownloadStalledError as exc:
        _set_status(
            state="failed",
            message="更新失败，原版本未改动",
            error=str(exc),
            progress=0,
        )
    except OfflineError as exc:
        _set_status(
            state="offline",
            message="网络不可用，已跳过更新检查",
            error=str(exc),
            progress=0,
        )
    except Exception as exc:
        _log.exception("update failed")
        rolled_back = _read_json(_status_path(), {}).get("state") == "failed_rolled_back"
        if not rolled_back:
            _set_status(
                state="failed_rolled_back" if auto_apply else "failed",
                message=(
                    "更新失败，已回滚，原版本保持不变"
                    if auto_apply
                    else "更新检查失败"
                ),
                error=str(exc),
                progress=0,
            )
    finally:
        with _worker_lock:
            global _worker
            _worker = None


def _start_worker(manifest_url, auto_apply):
    global _worker
    already_running = False
    with _worker_lock:
        if _worker and _worker.is_alive():
            already_running = True
        else:
            _worker_stop_requested.clear()
            _worker = threading.Thread(
                target=_worker_main,
                args=(manifest_url, auto_apply),
                name="gaoshu-updater",
                daemon=True,
            )
            _worker.start()
    if already_running:
        return get_status()
    for _ in range(20):
        status = get_status()
        if status.get("degraded") or status.get("state") in {
            "checking",
            "busy",
            "unknown",
        }:
            break
        time.sleep(0.01)
    return get_status()


def check_for_updates(auto_apply=False):
    config = load_config()
    if not config["manifest_url"]:
        return _set_status(
            state="not_configured",
            message="当前版本未配置软件更新地址",
            progress=0,
        )
    return _start_worker(config["manifest_url"], bool(auto_apply))


def start_auto_check():
    config = load_config()
    if not config["auto_check"] or not config["manifest_url"]:
        return get_status()

    def run():
        # Let the web UI paint before a small update can complete and restart.
        threading.Event().wait(1.0)
        check_for_updates(auto_apply=config["auto_apply"])

    threading.Thread(target=run, name="gaoshu-update-auto", daemon=True).start()
    return get_status()


def restart_requested():
    return _restart_requested.is_set()


def clear_restart_request():
    _restart_requested.clear()


def wait_for_restart(timeout):
    return _restart_requested.wait(max(0.0, float(timeout)))


def mark_install_healthy():
    """Mark the most recently installed runtime as having reached /health."""
    record = _read_json(_last_install_path(), {})
    if not isinstance(record, dict) or not record:
        return
    if record.get("healthy"):
        return
    record["healthy"] = True
    record["healthy_at"] = _now_iso()
    _atomic_json(_last_install_path(), record)


def rollback_installed_update():
    """Restore the previous application tree after a failed new-version launch."""
    record = _read_json(_last_install_path(), {})
    if not isinstance(record, dict):
        return False
    if record.get("healthy"):
        return False
    backup_dir = str(record.get("backup_dir") or "")
    backup_manifest = os.path.join(backup_dir, "_manifest.json")
    if not os.path.isdir(backup_dir) or not os.path.isfile(backup_manifest):
        return False
    previous_manifest = _read_json(backup_manifest, None)
    if not isinstance(previous_manifest, dict):
        return False
    restored = 0
    for entry in previous_manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        relative = _validate_relative_path(entry.get("path"))
        source = os.path.join(backup_dir, *PurePosixPath(relative).parts)
        target = _manifest_file(relative)
        if not os.path.isfile(source):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temp = target + ".rollback.tmp"
        shutil.copy2(source, temp)
        _replace_file_across_disks(temp, target)
        restored += 1
    _atomic_json(local_manifest_path(), previous_manifest)
    try:
        os.remove(_last_install_path())
    except OSError:
        pass
    _set_status(
        state="failed_rolled_back",
        message="新版本启动失败，已回滚到 %s" % previous_manifest.get("version", "原版本"),
        currentVersion=str(previous_manifest.get("version") or "dev"),
        progress=0,
        backup=backup_dir,
    )
    _log.warning("rolled back installed update, restored %d files", restored)
    return restored > 0
