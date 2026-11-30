# -*- coding: utf-8 -*-
"""Safe ZIP preprocessing for spreadsheet imports with question images."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field

from app import import_csv, paths


IMAGE_NAME_RE = re.compile(
    r"^[A-Za-z0-9._\-\u4e00-\u9fa5]+\.(?:png|jpg|jpeg|webp|gif)$",
    re.IGNORECASE,
)
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
TABLE_SUFFIXES = (".xlsx", ".xlsm", ".csv")
IMAGE_KEYS = ("配图", "图片", "image", "images")


@dataclass
class PreparedZipImport:
    rows: list
    images_imported: int
    images_missing: list[str]
    images_rejected: list[str]
    line_images: dict[str, dict] = field(default_factory=dict)


def _archive_error(message):
    return ValueError("ZIP 导入失败：%s" % message)


def _safe_member_parts(info):
    raw = str(info.filename or "")
    if "\x00" in raw:
        raise _archive_error("压缩包包含非法文件名")
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise _archive_error("压缩包包含绝对路径：%s" % raw)
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise _archive_error("压缩包包含路径穿越：%s" % raw)
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        raise _archive_error("压缩包包含符号链接：%s" % raw)
    return parts


def _extract_safely(path, root):
    root_real = os.path.realpath(root)
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                parts = _safe_member_parts(info)
                if not parts:
                    continue
                target = os.path.realpath(os.path.join(root, *parts))
                try:
                    inside = os.path.commonpath((root_real, target)) == root_real
                except ValueError:
                    inside = False
                if not inside:
                    raise _archive_error("压缩包路径越界：%s" % info.filename)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                try:
                    with archive.open(info, "r") as source, open(target, "wb") as output:
                        shutil.copyfileobj(source, output)
                except RuntimeError as exc:
                    raise _archive_error("无法读取压缩包文件 %s（可能已加密）" % info.filename) from exc
    except zipfile.BadZipFile as exc:
        raise _archive_error("文件不是有效的 ZIP") from exc


def _table_candidates(root):
    candidates = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(
            name for name in dirs
            if name != "__MACOSX" and not name.startswith(".")
        )
        for name in sorted(files):
            if name.startswith(("~$", "._")):
                continue
            suffix = os.path.splitext(name)[1].lower()
            if suffix not in TABLE_SUFFIXES:
                continue
            relative = os.path.relpath(os.path.join(current, name), root)
            candidates.append(relative.replace(os.sep, "/"))
    return candidates


def _find_table(root):
    candidates = _table_candidates(root)
    if not candidates:
        raise _archive_error("包内没有找到 .xlsx / .xlsm / .csv 表格")
    root_tables = [name for name in candidates if "/" not in name]
    if root_tables:
        pool = root_tables
    else:
        top_dirs = {name.split("/", 1)[0] for name in candidates}
        if len(top_dirs) != 1:
            raise _archive_error("包内一级目录不唯一，无法确定题目表格")
        top_dir = next(iter(top_dirs))
        pool = [
            name for name in candidates
            if name.startswith(top_dir + "/")
            and name.count("/") == 1
        ]
        if not pool:
            raise _archive_error("唯一一级子目录内没有找到题目表格")
    priority = {suffix: index for index, suffix in enumerate(TABLE_SUFFIXES)}
    return min(
        pool,
        key=lambda name: (
            priority.get(os.path.splitext(name)[1].lower(), len(priority)),
            name.casefold(),
        ),
    )


def _image_entries(root, table_name):
    table_dir = os.path.dirname(table_name).replace("\\", "/")
    entries = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(
            name for name in dirs
            if name != "__MACOSX" and not name.startswith(".")
        )
        for filename in sorted(files):
            if filename.startswith("._"):
                continue
            suffix = os.path.splitext(filename)[1].lower()
            if suffix not in IMAGE_SUFFIXES:
                continue
            relative = os.path.relpath(os.path.join(current, filename), root)
            relative = relative.replace(os.sep, "/")
            parent = os.path.dirname(relative)
            in_images_dir = any(
                part.casefold() == "images"
                for part in parent.split("/")
                if part
            )
            loose_at_table_root = parent == table_dir
            if in_images_dir or loose_at_table_root:
                entries.append(relative)
    return entries


def _find_package_image(entries, requested):
    exact = [entry for entry in entries if os.path.basename(entry) == requested]
    if exact:
        return exact[0]
    requested_stem, requested_suffix = os.path.splitext(requested)
    suffix_matches = [
        entry for entry in entries
        if os.path.splitext(os.path.basename(entry))[0] == requested_stem
        and os.path.splitext(entry)[1].casefold() == requested_suffix.casefold()
    ]
    return suffix_matches[0] if suffix_matches else None


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def _store_image(source, requested):
    os.makedirs(paths.IMAGES_DIR, exist_ok=True)
    source_hash = _sha256(source)
    stem, suffix = os.path.splitext(requested)
    candidate = os.path.join(paths.IMAGES_DIR, requested)
    counter = 0
    while True:
        if not os.path.exists(candidate):
            try:
                with open(source, "rb") as src, open(candidate, "xb") as output:
                    shutil.copyfileobj(src, output)
                return os.path.basename(candidate)
            except FileExistsError:
                continue
        if _sha256(candidate) == source_hash:
            return os.path.basename(candidate)
        counter += 1
        candidate = os.path.join(paths.IMAGES_DIR, "%s_%d%s" % (stem, counter, suffix))


def _image_key(row):
    normalized = {
        str(key).strip().casefold(): key
        for key in row
        if key is not None
    }
    for alias in IMAGE_KEYS:
        key = normalized.get(alias.casefold())
        if key is not None:
            return key
    return None


def _split_image_names(raw):
    return [
        value.strip()
        for value in re.split(r"\s*[,，;；]\s*", str(raw or ""))
        if value.strip()
    ]


def _prepared_report(rows, entries, root):
    image_paths = {
        entry: os.path.join(root, *entry.split("/"))
        for entry in entries
    }
    imported_names = set()
    missing = []
    rejected = []
    line_images = {}
    for line_no, row in rows:
        image_key = _image_key(row)
        requested_names = _split_image_names(row.get(image_key, "") if image_key else "")
        stored_names = []
        row_missing = []
        row_rejected = []
        for requested in requested_names:
            if not IMAGE_NAME_RE.fullmatch(requested):
                rejected.append(requested)
                row_rejected.append(requested)
                continue
            package_entry = _find_package_image(entries, requested)
            if package_entry is None:
                missing.append(requested)
                row_missing.append(requested)
                continue
            stored = _store_image(
                image_paths[package_entry],
                os.path.basename(package_entry),
            )
            imported_names.add(stored)
            if stored not in stored_names:
                stored_names.append(stored)
        if image_key is not None:
            row[image_key] = "|".join(stored_names)
        line_images[str(line_no)] = {
            "images": list(stored_names),
            "images_count": len(stored_names),
            "images_missing": row_missing,
            "images_rejected": row_rejected,
        }
    return PreparedZipImport(
        rows=rows,
        images_imported=len(imported_names),
        images_missing=list(dict.fromkeys(missing)),
        images_rejected=list(dict.fromkeys(rejected)),
        line_images=line_images,
    )


@contextmanager
def prepare_zip_import(path):
    """Extract, select table/images, persist attachments, and yield parsed rows."""
    parent = os.path.dirname(os.path.abspath(path)) or None
    temp_dir = tempfile.mkdtemp(prefix="gaoshu_zip_import_", dir=parent)
    try:
        _extract_safely(path, temp_dir)
        table_name = _find_table(temp_dir)
        table_path = os.path.join(temp_dir, *table_name.split("/"))
        rows = import_csv.check_question_table(table_path)
        prepared = _prepared_report(
            rows,
            _image_entries(temp_dir, table_name),
            temp_dir,
        )
        yield prepared
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
