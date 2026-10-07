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
"""热更补丁：清单拉取、下载校验、安装与启动装载。

补丁是**纯运行时 monkeypatch**：补丁包根目录里的 ``patch.py`` 提供模块级 ``apply()``，
启动时在**任何 jmcomic 客户端创建之前**执行一次即可生效。补丁不落任何业务数据，
本地状态全部放在 ``<config_dir>/hotfix/`` 下：

- ``patch.py``       补丁本体（预检通过后才会执行）
- ``installed.json`` ``pack_id`` / ``res_version`` / ``app_version`` / ``sha256`` / ``applied_at``
- ``failed.json``    ``pack_id`` / ``error`` / ``count`` / ``at``（加载失败计数）

设计原则是**保守、可自愈**：任何一步不满足预期都不带着半加载状态继续用，
要么整套生效，要么整套清除（缺失 / 版本不符 / 语法错误都直接删掉补丁目录）。

本模块不依赖 UI 框架，可单独测试。
"""

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import time
import zipfile

from core import config as conf_mod
from core import updater
from core.constants import (APP_VERSION, HOTFIX_MANIFEST_URL, RES_VERSION_BASE)

# 复用界面的下载日志桥（core.logging_bridge 挂在 jmcomic 这个 logger 上）
logger = logging.getLogger("jmcomic")
# jmcomic 的默认日志格式要求 topic 字段，这里给一个固定值，避免格式告警
_LOG_EXTRA = {"topic": "jm2pdf.hotfix"}

HOTFIX_DIRNAME = "hotfix"
PATCH_FILENAME = "patch.py"
INSTALLED_FILENAME = "installed.json"
FAILED_FILENAME = "failed.json"

# 拉清单与下载补丁的超时（秒）
MANIFEST_TIMEOUT = 20
# 补丁包大小上限（字节）：补丁只是脚本，正常远小于 2MB
MAX_PACK_SIZE = 2 * 1024 * 1024
# 合法的 sha256 摘要：64 位小写十六进制
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# 本端平台键（与热更清单里的 platform 一致，小写）
PLATFORM = "windows"


# ------------------------------------------------------------------
# 路径与读写工具
# ------------------------------------------------------------------

def hotfix_dir():
    """补丁目录：``<config_dir>/hotfix``（放在 config 里，不污染程序根目录）。"""
    return os.path.join(conf_mod.config_dir(), HOTFIX_DIRNAME)


def patch_path():
    return os.path.join(hotfix_dir(), PATCH_FILENAME)


def _read_json(path):
    """读 JSON，文件缺失 / 解析失败一律返回 None。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    """以 UTF-8 写 JSON（先建父目录）。"""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def _remove_dir(path):
    """递归删除目录，缺失或失败都静默（自愈流程里不该因清理失败中断）。"""
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def _remove_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(256 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ------------------------------------------------------------------
# 本地状态：installed.json / failed.json
# ------------------------------------------------------------------

def _installed_matches(installed):
    """installed.json 是否与本端当前软件版本一致且是有效补丁。"""
    if not isinstance(installed, dict):
        return False
    if str(installed.get("app_version") or "") != APP_VERSION:
        return False
    if not str(installed.get("pack_id") or ""):
        return False
    res = installed.get("res_version")
    if not isinstance(res, int) or isinstance(res, bool) or res <= RES_VERSION_BASE:
        return False
    return True


def _record_failure(installed, error):
    """累加失败次数（语法预检失败与执行失败都会走到这里）。写盘失败不抛出。"""
    path = os.path.join(hotfix_dir(), FAILED_FILENAME)
    old = _read_json(path) or {}
    try:
        count = int(old.get("count") or 0) + 1
    except (TypeError, ValueError):
        count = 1
    try:
        _write_json(path, {
            "pack_id": str(installed.get("pack_id") or "") if isinstance(installed, dict) else "",
            "error": str(error),
            "count": count,
            "at": _now(),
        })
    except OSError:
        pass


def failure_count():
    """已记录的热更补丁加载失败次数（无记录为 0）。"""
    data = _read_json(os.path.join(hotfix_dir(), FAILED_FILENAME))
    if isinstance(data, dict):
        try:
            return int(data.get("count") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def res_version():
    """当前生效的资源版本：有有效补丁取补丁版本，否则为内置基线 [RES_VERSION_BASE]。"""
    if not os.path.isfile(patch_path()):
        return RES_VERSION_BASE
    installed = _read_json(os.path.join(hotfix_dir(), INSTALLED_FILENAME))
    if not _installed_matches(installed):
        return RES_VERSION_BASE
    return int(installed["res_version"])


def clear():
    """清除整个补丁目录（调用方随后应重启应用）。返回是否删除成功。"""
    directory = hotfix_dir()
    if not os.path.isdir(directory):
        return True
    try:
        shutil.rmtree(directory)
        return True
    except OSError:
        return False


# ------------------------------------------------------------------
# 启动装载
# ------------------------------------------------------------------

def load_at_startup():
    """启动时装载补丁，返回 ``(status, message)``。

    status 取值：
    - ``none``  没有补丁，或补丁与当前版本不符（不符时整个目录会被删掉）
    - ``ok``    补丁已成功加载并 apply
    - ``error`` 补丁存在但预检 / 执行失败（界面据此弹模态窗，绝不带病继续用）
    """
    directory = hotfix_dir()
    if not os.path.isdir(directory) or not os.path.isfile(patch_path()):
        return ("none", "")

    installed = _read_json(os.path.join(directory, INSTALLED_FILENAME))
    if not _installed_matches(installed):
        # 状态缺失或与当前版本不符：整套清除，避免残留污染
        _remove_dir(directory)
        logger.info("热更补丁与当前版本不符，已清除", extra=_LOG_EXTRA)
        return ("none", "")

    try:
        with open(patch_path(), "r", encoding="utf-8") as handle:
            source = handle.read()
    except OSError as exc:
        message = "读取补丁失败：%s" % exc
        _record_failure(installed, message)
        logger.warning("热更补丁加载失败：%s", message, extra=_LOG_EXTRA)
        return ("error", message)

    # 预检：只做语法检查，不执行任何用户代码
    try:
        code = compile(source, patch_path(), "exec")
    except (SyntaxError, ValueError) as exc:
        message = "补丁语法错误：%s" % exc
        _record_failure(installed, message)
        logger.warning("热更补丁加载失败：%s", message, extra=_LOG_EXTRA)
        return ("error", message)

    try:
        _execute(code, patch_path())
    except Exception as exc:      # noqa: BLE001  补丁是外部代码，必须整体兜住
        message = "%s: %s" % (type(exc).__name__, exc)
        _record_failure(installed, message)
        logger.warning("热更补丁加载失败：%s", message, extra=_LOG_EXTRA)
        return ("error", message)

    version = installed.get("res_version")
    # 成功应用后清零失败计数：计数只应在「连续失败」时累积，
    # 否则历史失败会污染界面的「≥3 次主按钮」判断
    _remove_file(os.path.join(hotfix_dir(), FAILED_FILENAME))
    logger.info("热更补丁已加载：pack_id=%s 资源版本=%s", installed.get("pack_id"), version,
                extra=_LOG_EXTRA)
    return ("ok", "资源版本 %s 已生效" % version)


def _execute(code, path):
    """导入补丁模块并调用其模块级 apply()。"""
    spec = importlib.util.spec_from_file_location("jm2pdf_hotfix", path)
    if spec is None or spec.loader is None:
        raise ImportError("无法加载补丁模块")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    apply = getattr(module, "apply", None)
    if not callable(apply):
        raise ValueError("补丁未定义 apply()")
    apply()


# ------------------------------------------------------------------
# 清单拉取与挑选
# ------------------------------------------------------------------

def fetch_manifest(timeout=MANIFEST_TIMEOUT):
    """拉取并返回 hotfix.json 原始对象；任何失败都返回 None（调用方静默）。"""
    try:
        resp = updater._session().get(HOTFIX_MANIFEST_URL, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception:              # noqa: BLE001  网络 / 403 / JSON 非法都静默
        return None
    return data if isinstance(data, dict) else None


def _version_in_range(version, lower, upper):
    """软件版本是否落在 [app_min, app_max] 闭区间内（按数字段比较）。"""
    current = updater.parse_version(version)
    if not current:
        return False
    if lower and current < updater.parse_version(lower):
        return False
    if upper and current > updater.parse_version(upper):
        return False
    return True


def select_pack(manifest, app_version, current_res, platform=PLATFORM):
    """从清单里挑出「平台匹配 + 版本在区间内 + 资源版本更高」中 res_version 最大的一个包。"""
    packs = manifest.get("packs") if isinstance(manifest, dict) else None
    if not isinstance(packs, list):
        return None
    best = None
    for item in packs:
        if not isinstance(item, dict):
            continue
        if str(item.get("platform") or "").lower() != platform:
            continue
        if not _version_in_range(app_version, item.get("app_min"), item.get("app_max")):
            continue
        res = item.get("res_version")
        if not isinstance(res, int) or isinstance(res, bool) or res <= current_res:
            continue
        if not str(item.get("url") or "").strip():
            continue
        if best is None or res > best["res_version"]:
            best = {
                "pack_id": str(item.get("pack_id") or ""),
                "platform": platform,
                "app_min": str(item.get("app_min") or ""),
                "app_max": str(item.get("app_max") or ""),
                "res_version": res,
                "file": str(item.get("file") or ""),
                "url": str(item.get("url") or "").strip(),
                "sha256": str(item.get("sha256") or "").strip().lower(),
                "note": str(item.get("note") or ""),
            }
    return best


def fetch_update(current_res, app_version=APP_VERSION, timeout=MANIFEST_TIMEOUT):
    """拉清单并挑出可用的补丁包；无命中 / 失败返回 None。"""
    manifest = fetch_manifest(timeout)
    if manifest is None:
        return None
    return select_pack(manifest, app_version, current_res)


# ------------------------------------------------------------------
# 下载与安装
# ------------------------------------------------------------------

def _valid_sha256(text):
    """sha256 是否为 64 位小写十六进制。"""
    return bool(_SHA256_RE.match(str(text or "").strip()))


def install_pack(pack, timeout=MANIFEST_TIMEOUT):
    """下载 → 校验 sha256 → 安装一个补丁包；任何失败都返回 False（静默）。

    只有 url 与 sha256 **同时存在且合法**（64 位小写十六进制）才允许安装，
    绝不允许安装未校验的补丁。
    """
    url = str(pack.get("url") or "").strip()
    expected = str(pack.get("sha256") or "").strip()
    if not url or not _valid_sha256(expected):
        logger.warning("热更补丁缺少有效的 url/sha256，已拒绝安装", extra=_LOG_EXTRA)
        return False
    tmp_zip = os.path.join(conf_mod.config_dir(), HOTFIX_DIRNAME + ".download")
    try:
        _download(url, tmp_zip, timeout)
        if _sha256(tmp_zip) != expected:
            logger.warning("热更补丁校验失败：sha256 不匹配", extra=_LOG_EXTRA)
            return False
        return install_zip(tmp_zip, pack)
    except Exception as exc:       # noqa: BLE001  下载 / 校验 / 解压任何失败都静默
        logger.warning("热更补丁安装失败：%s", exc, extra=_LOG_EXTRA)
        return False
    finally:
        _remove_file(tmp_zip)


def _download(url, dest, timeout):
    """流式下载并强制大小上限（补丁包只允许 2MB 以内）。"""
    with updater._session().get(url, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or 0)
        if total and total > MAX_PACK_SIZE:
            raise ValueError("补丁包超过大小上限")
        done = 0
        with open(dest, "wb") as handle:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                done += len(chunk)
                if done > MAX_PACK_SIZE:
                    raise ValueError("补丁包超过大小上限")
                handle.write(chunk)


def _is_root_patch(name):
    return name.replace("\\", "/") == PATCH_FILENAME


def _unsafe_name(name):
    normalized = name.replace("\\", "/")
    return (normalized.startswith("/") or normalized.startswith("../")
            or "/../" in normalized or normalized == "..")


def install_zip(zip_path, meta):
    """解压校验（根目录必须含 patch.py）→ 先写临时目录再原子替换 → 写 installed.json。"""
    directory = hotfix_dir()
    parent = os.path.dirname(directory)
    temp = os.path.join(parent, HOTFIX_DIRNAME + ".tmp")
    backup = os.path.join(parent, HOTFIX_DIRNAME + ".old")
    _remove_dir(temp)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            if not any(_is_root_patch(name) for name in names):
                raise ValueError("补丁包缺少 patch.py")
            if any(_unsafe_name(name) for name in names):
                raise ValueError("补丁包包含非法路径")
            os.makedirs(temp, exist_ok=True)
            archive.extractall(temp)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        _remove_dir(temp)
        logger.warning("热更补丁解压失败：%s", exc, extra=_LOG_EXTRA)
        return False

    # 原子替换：现有目录先让位，新目录就位后再清理旧目录
    _remove_dir(backup)
    try:
        if os.path.isdir(directory):
            os.rename(directory, backup)
        os.rename(temp, directory)
    except OSError as exc:
        _remove_dir(temp)
        if not os.path.isdir(directory) and os.path.isdir(backup):
            try:
                os.rename(backup, directory)
            except OSError:
                pass
        logger.warning("热更补丁替换失败：%s", exc, extra=_LOG_EXTRA)
        return False
    _remove_dir(backup)

    version = meta.get("res_version")
    installed = {
        "pack_id": str(meta.get("pack_id") or ""),
        "res_version": version if isinstance(version, int) and not isinstance(version, bool)
        else RES_VERSION_BASE,
        "app_version": APP_VERSION,
        "sha256": str(meta.get("sha256") or "").lower(),
        "applied_at": _now(),
    }
    try:
        _write_json(os.path.join(directory, INSTALLED_FILENAME), installed)
    except OSError as exc:
        logger.warning("热更补丁状态写入失败：%s", exc, extra=_LOG_EXTRA)
        return False
    return True