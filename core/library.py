# -*- coding: utf-8 -*-
# Copyright (C) 2026 WisadelZ
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""下载目录管理：扫描分组、搜索过滤、排序、系统打开、删除到回收站。

供资源管理器页使用。扫描只遍历下载目录的第一层：本子 PDF 与其图片文件夹
都直接位于该层下（由 ``dir_rule`` 决定）。

过滤与排序都在扫描结果上做纯内存运算，不重新读盘；只有按作者 / 标签 /
本子 ID 搜索或按页数排序时才需要读 PDF 元数据（由界面按需触发并缓存，
见 :func:`read_pdf_info`）。
"""

import ctypes
import os
import re
from ctypes import wintypes

from core import pdf_metadata

PDF_SUFFIX = ".pdf"

# 搜索方式：名称按文件 / 文件夹名匹配，其余四种按 PDF 元数据匹配
SEARCH_MODES = ("all", "name", "author", "tag", "id")
DEFAULT_SEARCH_MODE = "all"

# 需要读 PDF 元数据的搜索方式（只有「名称」不需要）
_META_MODES = ("all", "author", "tag", "id")

# 排序字段与各自的默认方向（名称升序，其余降序更符合直觉）
SORT_KEYS = ("name", "time", "size", "pages")
DEFAULT_SORT_KEY = "name"
SORT_DESC_DEFAULT = {"name": False, "time": True, "size": True, "pages": True}

# SHFileOperationW 的常量
_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040          # 关键：移入回收站而不是直接删除
_FOF_NOERRORUI = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    """Windows Shell 文件操作结构体（仅用到删除相关字段）。"""

    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _folder_size(path):
    """统计文件夹第一层内所有文件的大小合计（不递归，避免大目录扫描过慢）。"""
    total = 0
    try:
        with os.scandir(path) as children:
            for child in children:
                try:
                    if child.is_file():
                        total += child.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def scan_library(base_dir):
    """扫描下载目录，把同名的 PDF 与图片文件夹归为同一本漫画。

    返回列表，每项形如 ``{"name": 名称, "pdf": PDF 绝对路径或空串,
    "folder": 图片文件夹绝对路径或空串, "size": 占用字节数,
    "mtime": 最近修改时间}``，按名称不区分大小写排序。
    """
    entries = {}
    if not os.path.isdir(base_dir):
        return []
    for item in os.scandir(base_dir):
        name = None
        if item.is_dir():
            name = item.name
        elif item.is_file() and item.name.lower().endswith(PDF_SUFFIX):
            name = item.name[: -len(PDF_SUFFIX)]
        if name is None:
            continue
        entry = entries.setdefault(
            name, {"name": name, "pdf": "", "folder": "", "size": 0, "mtime": 0.0})
        if item.is_dir():
            entry["folder"] = item.path
            entry["size"] += _folder_size(item.path)
        else:
            entry["pdf"] = item.path
            try:
                entry["size"] += item.stat().st_size
            except OSError:
                pass
        try:
            entry["mtime"] = max(entry["mtime"], item.stat().st_mtime)
        except OSError:
            pass
    return sorted(entries.values(), key=lambda entry: entry["name"].lower())


def mode_needs_metadata(mode):
    """该搜索方式是否需要 PDF 元数据（不需要时界面省掉一次读盘）。"""
    return mode in _META_MODES


def read_pdf_info(pdf_path):
    """读取一个 PDF 里的漫画资料，供搜索与排序使用；读不到返回 None。

    返回 ``{"title", "author", "tags", "album_id", "pages"}``，其中 pages 为
    int 或 None（旧版本生成的 PDF 没有元数据、文件损坏等都会走到 None）。
    """
    if not pdf_path:
        return None
    try:
        meta = pdf_metadata.read_metadata(pdf_path)
    except Exception:      # 读元数据只是锦上添花，任何异常都不应影响列表展示
        return None
    if not meta:
        return None
    pages = str(meta.get("pages") or "").strip()
    return {
        "title": meta.get("title") or "",
        "author": meta.get("author") or "",
        "tags": meta.get("tags") or "",
        "album_id": meta.get("album_id") or "",
        "pages": int(pages) if pages.isdigit() else None,
    }


def _matches(entry, text, mode, info):
    """判断一条扫描结果是否命中关键词；text 已转为小写。"""
    name = (entry.get("name") or "").casefold()
    if mode == "name":
        return text in name
    meta = info.get(entry.get("pdf") or "") or {}
    fields = {
        "title": (meta.get("title") or "").casefold(),
        "author": (meta.get("author") or "").casefold(),
        "tags": (meta.get("tags") or "").casefold(),
        "album_id": (meta.get("album_id") or "").casefold(),
    }
    if mode == "author":
        return text in fields["author"]
    if mode == "tag":
        return text in fields["tags"]
    if mode == "id":
        return text in fields["album_id"]
    # 全部：名称 + 元数据各项，任一命中即可
    return any(text in value for value in [name] + list(fields.values()))


def filter_entries(entries, keyword, mode=DEFAULT_SEARCH_MODE, info=None):
    """按关键词与搜索方式过滤扫描结果；info 为 ``{PDF 路径: read_pdf_info 结果}``。"""
    text = (keyword or "").strip().casefold()
    if not text:
        return list(entries)
    info = info or {}
    return [entry for entry in entries if _matches(entry, text, mode, info)]


def sort_entries(entries, key=DEFAULT_SORT_KEY, desc=None, info=None):
    """在内存里排序扫描结果；页数取不到（非 PDF / 无元数据）的排到末尾。

    ``desc`` 为 None 时按该字段的默认方向排（见 :data:`SORT_DESC_DEFAULT`）。
    """
    if key not in SORT_KEYS:
        key = DEFAULT_SORT_KEY
    if desc is None:
        desc = SORT_DESC_DEFAULT[key]
    if key == "name":
        return sorted(entries, key=lambda entry: entry["name"].casefold(), reverse=desc)
    if key in ("time", "size"):
        return sorted(entries, key=lambda entry: entry.get(key) or 0, reverse=desc)
    # 页数：先把取不到页数的挑出来，避免它们按 0 混进正常排序里
    info = info or {}

    def pages_of(entry):
        pages = (info.get(entry.get("pdf") or "") or {}).get("pages")
        return pages if isinstance(pages, int) else None

    known = sorted((e for e in entries if pages_of(e) is not None),
                   key=pages_of, reverse=desc)
    return known + [e for e in entries if pages_of(e) is None]


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")

# 方格视图的封面缩略图宽度（再大对格子也没意义，还拖慢列表）
COVER_MAX_WIDTH = 240


def read_cover(path, max_width=COVER_MAX_WIDTH):
    """取一个条目的封面字节：PDF 取第一页内嵌图，图片文件夹取首图。

    统一缩成小图（只当方格视图的缩略图用）；取不到返回 None。
    """
    raw = None
    if os.path.isdir(path):
        raw = _read_folder_cover(path)
    elif path.lower().endswith(PDF_SUFFIX):
        raw = _read_pdf_cover(path)
    if not raw:
        return None
    return _shrink_cover(raw, max_width)


def _read_folder_cover(folder):
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for name in names:
        if name.lower().endswith(IMAGE_SUFFIXES):
            try:
                with open(os.path.join(folder, name), "rb") as handle:
                    return handle.read()
            except OSError:
                continue
    return None


def _read_pdf_cover(pdf_path):
    """用 pypdf 取第一页里的第一张内嵌图（原始字节）。"""
    try:
        from pypdf import PdfReader

        pages = PdfReader(pdf_path).pages
        if not pages:
            return None
        for image in pages[0].images:
            return image.data
    except Exception:
        return None
    return None


def _shrink_cover(raw, max_width):
    """把封面统一转成小尺寸 JPEG；Pillow 不可用时退回原始字节。"""
    try:
        from io import BytesIO

        from PIL import Image
    except Exception:
        return raw
    try:
        with Image.open(BytesIO(raw)) as img:
            img = img.convert("RGB")
            if img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))),
                                 Image.LANCZOS)
            out = BytesIO()
            img.save(out, format="JPEG", quality=80)
            return out.getvalue()
    except Exception:
        return None


# 阅读器「保存当前页」的落盘目录名（位于下载目录下）
PICTURE_DIRNAME = "picture"

# 按文件头判断图片格式；拿不准时按 JPEG 处理
_IMAGE_SIGNATURES = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"),
                     (b"GIF8", ".gif"), (b"BM", ".bmp"))

# 文件名里不允许出现的字符（Windows 与安卓都照顾到）
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def image_extension(data):
    """按文件头判断图片扩展名（含点），拿不准时返回 ``.jpg``。"""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    for signature, extension in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return extension
    return ".jpg"


def save_page_image(base_dir, album_id, page_index, data):
    """把阅读中的一页保存到 ``<下载目录>/picture/<本子ID>-<页码5位>.<扩展名>``。

    页码按 1 起补零到 5 位（``1462837-00003.jpg``）；本子 ID 取不到时用文件名兜底。
    返回保存后的绝对路径。
    """
    folder = os.path.join(base_dir, PICTURE_DIRNAME)
    os.makedirs(folder, exist_ok=True)
    stem = _BAD_NAME_CHARS.sub("_", str(album_id or "").strip()) or "album"
    name = "%s-%05d%s" % (stem, int(page_index) + 1, image_extension(data))
    path = os.path.join(folder, name)
    with open(path, "wb") as file:
        file.write(data)
    return path


def open_path(path):
    """用系统默认方式打开文件或文件夹（文件夹会打开资源管理器）。"""
    os.startfile(path)


def delete_to_recycle_bin(paths):
    """把文件 / 文件夹移入回收站，可从回收站恢复。

    删除失败时抛出 OSError，由调用方提示用户。
    """
    targets = [os.path.abspath(path) for path in paths]
    if not targets:
        return
    # pFrom 要求多个路径以 \0 分隔、整体再以 \0\0 结尾
    operation = _SHFILEOPSTRUCTW()
    operation.wFunc = _FO_DELETE
    operation.pFrom = "\0".join(targets) + "\0\0"
    operation.fFlags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0:
        raise OSError("系统删除接口返回错误码 %d" % result)
    if operation.fAnyOperationsAborted:
        raise OSError("删除操作被中断")
