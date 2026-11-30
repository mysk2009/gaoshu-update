from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

import requests

from app import paths


IMAGE_NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp)")
IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
# 云端数据库位于境外（Neon 新加坡），单请求实测 20–30 秒。
IMAGE_REQUEST_TIMEOUT = 60


def _valid_image_name(raw_name: object) -> str:
    if not isinstance(raw_name, str):
        return ""
    name = raw_name
    if ".." in name or not IMAGE_NAME_PATTERN.fullmatch(name):
        return ""
    return name


def _normalized_image_name(raw_value: object) -> str:
    if not isinstance(raw_value, str):
        return ""
    raw = raw_value.strip()
    if not raw or raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", raw):
        return ""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    return _valid_image_name(name)


def _decoded_images(payload: dict[str, Any]) -> list[Any]:
    images = payload.get("images")
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except (TypeError, ValueError):
            return []
    return images if isinstance(images, list) else []


def image_names_from_changes(changes: Iterable[object]) -> list[str]:
    names: set[str] = set()
    for change in changes:
        if not isinstance(change, dict):
            continue
        payload = change.get("payload")
        if not isinstance(payload, dict):
            continue
        for raw_name in _decoded_images(payload):
            name = _normalized_image_name(raw_name)
            if name:
                names.add(name)
    return sorted(names)


def _normalized_names(raw_names: Iterable[object]) -> list[str]:
    return sorted(
        {
            name
            for raw_name in raw_names
            if (name := _normalized_image_name(raw_name))
        }
    )


def _images_dir() -> Path:
    target = Path(paths.IMAGES_DIR)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _manifest(
    session: requests.Session,
    cloud_base: str,
    *,
    params: dict[str, str],
    headers: dict[str, str],
) -> dict[str, dict[str, Any]] | None:
    try:
        response = session.get(
            f"{cloud_base}/api/qbank/images/manifest",
            params=params,
            headers=headers,
            timeout=IMAGE_REQUEST_TIMEOUT,
        )
        if response.status_code != 200:
            return None
        data = response.json()
        items = data.get("items")
        if not isinstance(items, list):
            items = data.get("images")
        if not isinstance(items, list):
            return None
        manifest = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            name = _valid_image_name(item.get("name"))
            if name:
                manifest[name] = item
        return manifest
    except (requests.RequestException, ValueError, TypeError):
        return None


def _atomic_write(target: Path, data: bytes) -> None:
    fd, temporary_name = tempfile.mkstemp(
        prefix=".download-",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary_path, target)
    finally:
        if temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def upload_missing_images(
    session: requests.Session,
    cloud_base: str,
    changes: Iterable[object],
    *,
    params: dict[str, str],
    headers: dict[str, str],
) -> dict[str, Any]:
    names = image_names_from_changes(changes)
    result: dict[str, Any] = {
        "available": True,
        "uploaded": 0,
        "failed": [],
        "local_missing": [],
        "message": "",
    }
    if not names:
        return result

    remote_manifest = _manifest(
        session,
        cloud_base,
        params=params,
        headers=headers,
    )
    if remote_manifest is None:
        result["available"] = False
        return result

    images_dir = _images_dir()
    for name in names:
        path = images_dir / name
        if not path.is_file():
            result["local_missing"].append(name)
            continue
        if name in remote_manifest:
            continue
        try:
            data = path.read_bytes()
            response = session.post(
                f"{cloud_base}/api/qbank/images",
                params={**params, "name": name},
                headers={
                    **headers,
                    "Content-Type": IMAGE_MEDIA_TYPES.get(
                        path.suffix.lower(),
                        "application/octet-stream",
                    ),
                },
                data=data,
                timeout=IMAGE_REQUEST_TIMEOUT,
            )
            if response.status_code in (200, 201):
                result["uploaded"] += 1
            else:
                result["failed"].append(name)
        except (OSError, requests.RequestException):
            result["failed"].append(name)

    if result["failed"]:
        result["message"] = f"图片 {len(result['failed'])} 张上传失败"
    elif result["uploaded"]:
        result["message"] = f"已上传图片 {result['uploaded']} 张"
    return result


def download_missing_images(
    session: requests.Session,
    cloud_base: str,
    raw_names: Iterable[object],
    *,
    params: dict[str, str],
    headers: dict[str, str],
) -> dict[str, Any]:
    names = _normalized_names(raw_names)
    result: dict[str, Any] = {
        "available": True,
        "downloaded": 0,
        "failed": [],
        "remote_missing": [],
        "message": "",
    }
    if not names:
        return result

    remote_manifest = _manifest(
        session,
        cloud_base,
        params=params,
        headers=headers,
    )
    if remote_manifest is None:
        result["available"] = False
        return result

    images_dir = _images_dir()
    for name in names:
        path = images_dir / name
        if path.is_file():
            continue
        if name not in remote_manifest:
            result["remote_missing"].append(name)
            continue
        try:
            response = session.get(
                f"{cloud_base}/api/qbank/images/{name}",
                params=params,
                headers=headers,
                timeout=IMAGE_REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                result["remote_missing"].append(name)
                continue
            if response.status_code != 200 or not response.content:
                result["failed"].append(name)
                continue
            _atomic_write(path, response.content)
            result["downloaded"] += 1
        except (OSError, requests.RequestException):
            result["failed"].append(name)

    messages = []
    if result["downloaded"]:
        messages.append(f"补齐图片 {result['downloaded']} 张")
    if result["failed"]:
        messages.append(f"{len(result['failed'])} 张图片下载失败")
    result["message"] = "；".join(messages)
    return result
