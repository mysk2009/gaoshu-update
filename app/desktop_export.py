# -*- coding: utf-8 -*-
"""Desktop-shell PDF persistence exposed to the WebView through pywebview."""

from __future__ import annotations

import base64
import binascii
import ctypes
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pymupdf


EXPORT_FOLDER_NAME = "高数练习卷"
_DOCUMENTS_FOLDER_ID = "FDD39AD0-238F-46AF-ADB4-6C85480369C7"
_INVALID_FILE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class DesktopExportError(RuntimeError):
    """A user-facing desktop save/open failure."""


def _windows_known_documents_directory():
    """Resolve the real Documents known folder, including redirects to OneDrive."""
    if sys.platform != "win32":
        return None

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    pointer = ctypes.c_void_p()
    try:
        folder_id = GUID.from_buffer_copy(
            uuid.UUID(_DOCUMENTS_FOLDER_ID).bytes_le
        )
        shell32 = ctypes.windll.shell32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(GUID),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32 = ctypes.windll.ole32
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        result = shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id),
            0,
            None,
            ctypes.byref(pointer),
        )
        if result != 0 or not pointer.value:
            return None
        resolved = ctypes.wstring_at(pointer.value)
        return Path(resolved) if resolved.strip() else None
    except (AttributeError, OSError, ValueError):
        return None
    finally:
        if pointer.value:
            try:
                ctypes.windll.ole32.CoTaskMemFree(pointer)
            except (AttributeError, OSError):
                pass


def documents_directory():
    """Return the user's Documents folder, preferring the Windows known folder."""
    if sys.platform == "win32":
        known = _windows_known_documents_directory()
        if known is not None:
            return Path(known)
    return Path.home() / "Documents"


def export_directory():
    """Return the fixed, discoverable folder used by desktop PDF exports."""
    return (documents_directory() / EXPORT_FOLDER_NAME).resolve()


def _timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _safe_filename_stem(value):
    name = str(value or "").replace("\x00", "")
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = _INVALID_FILE_CHARS.sub("", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:80].rstrip(" .") or "练习卷"


def _decode_pdf(encoded_pdf):
    if not isinstance(encoded_pdf, str) or not encoded_pdf.strip():
        raise DesktopExportError("没有收到 PDF 文件内容")
    try:
        data = base64.b64decode(encoded_pdf, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DesktopExportError("PDF 文件内容不是有效的 Base64 数据") from exc
    if not data:
        raise DesktopExportError("没有收到 PDF 文件内容")
    return data


def _validate_pdf_bytes(data):
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise DesktopExportError("生成的内容不是可打开的 PDF") from exc
    try:
        if not document.is_pdf:
            raise DesktopExportError("生成的内容不是 PDF")
        pages = int(document.page_count)
        if pages < 1:
            raise DesktopExportError("生成的 PDF 没有页面")
        return pages
    finally:
        document.close()


def _validate_pdf_file(path):
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DesktopExportError("保存后的 PDF 不存在或无法读取：%s" % exc) from exc
    if size <= 0:
        raise DesktopExportError("保存后的 PDF 是空文件")
    try:
        document = pymupdf.open(str(path))
    except Exception as exc:
        raise DesktopExportError("保存后的 PDF 无法打开：%s" % exc) from exc
    try:
        if not document.is_pdf:
            raise DesktopExportError("保存后的文件不是 PDF")
        pages = int(document.page_count)
        if pages < 1:
            raise DesktopExportError("保存后的 PDF 没有页面")
        return size, pages
    finally:
        document.close()


def _open_directory(directory):
    path = str(directory)
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if startfile is None:
            raise DesktopExportError("当前系统不支持打开文件夹")
        startfile(path)
        return
    command = ["open", path] if sys.platform == "darwin" else ["xdg-open", path]
    try:
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise DesktopExportError("打开文件夹失败：%s" % exc) from exc


class DesktopExportApi:
    """Methods injected into ``window.pywebview.api`` by the desktop shell."""

    def __init__(self, opener=None):
        self._opener = opener or _open_directory

    def save_pdf(self, encoded_pdf, requested_name="练习卷"):
        data = _decode_pdf(encoded_pdf)
        # Reject an unreadable payload before creating any user-visible file.
        _validate_pdf_bytes(data)

        directory = export_directory()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DesktopExportError("无法创建导出目录 %s：%s" % (directory, exc)) from exc

        stem = _safe_filename_stem(requested_name)
        stamp = _timestamp()
        target = None
        created = False
        try:
            for index in range(1, 10000):
                suffix = "" if index == 1 else "_%d" % index
                candidate = directory / ("%s_%s%s.pdf" % (stem, stamp, suffix))
                try:
                    handle = candidate.open("xb")
                except FileExistsError:
                    continue
                except OSError as exc:
                    raise DesktopExportError("无法写入 PDF：%s" % exc) from exc
                target = candidate
                created = True
                try:
                    with handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                except OSError as exc:
                    raise DesktopExportError("写入 PDF 失败：%s" % exc) from exc
                break
            if target is None:
                raise DesktopExportError("同名 PDF 文件过多，无法生成新文件")

            size, pages = _validate_pdf_file(target)
            return {
                "path": str(target.resolve()),
                "bytes": size,
                "pages": pages,
            }
        except Exception:
            if created and target is not None:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def open_folder(self, exported_path):
        directory = export_directory()
        candidate = Path(str(exported_path or "")).expanduser().resolve()
        if candidate.parent != directory:
            raise DesktopExportError("只能打开高数练习卷导出目录中的文件")
        try:
            self._opener(str(directory))
        except DesktopExportError:
            raise
        except OSError as exc:
            raise DesktopExportError("打开文件夹失败：%s" % exc) from exc
        return {
            "opened": True,
            "directory": str(directory),
        }
