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
"""服务端公告：启动后静默拉取 notice.json，按需弹窗。

notice.json 为**双端分开填写**的结构（桌面端只读 ``platforms.windows``）：
``{"schema_version":2,"platforms":{"windows":{"date":"2026-10-07T17:05:00+08:00",
"title":"...","content":"...","content_i18n":{"zh_CN":"...","zh_TW":"...","en":"..."},"link":""}}}``

- 顶级没有 ``platforms`` / 没有 ``windows`` / 该段 ``content`` 去空白后为空 → 当作没有公告（静默）；
- ``date`` 用 ``datetime.fromisoformat`` 解析（精确到秒、可带时区偏移，容忍 ``Z`` 与空格分隔），
  以解析出的 **epoch 秒**作为「公告是否变化」的唯一判据；解析失败 → 当作没有公告；
- 静音状态存放在 ``<config_dir>/notice_state.json``：``{"muted_ts": <epoch 整数秒>,
  "muted_date": "<公告日期原始字符串>"}``，只有用户勾选「下次更新前不再弹出」并确定才写入。

本模块不依赖 UI 框架，可单独测试。
"""

import datetime
import json
import os

from core import config as conf_mod
from core import updater
from core.constants import NOTICE_URL

NOTICE_TIMEOUT = 5
STATE_FILENAME = "notice_state.json"
# 本端平台键（与公告清单里的 platforms 一致）
PLATFORM = "windows"


def _state_path():
    return os.path.join(conf_mod.config_dir(), STATE_FILENAME)


def _read_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(data):
    try:
        with open(_state_path(), "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass


def parse_ts(text):
    """把 ISO 8601 时间（精确到秒、可带时区偏移）解析成 epoch 整数秒；失败返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    try:
        return int(moment.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _windows_segment(data):
    """取出 ``platforms.windows`` 段；不存在或类型不对返回 None。"""
    if not isinstance(data, dict):
        return None
    platforms = data.get("platforms")
    if not isinstance(platforms, dict):
        return None
    segment = platforms.get(PLATFORM)
    return segment if isinstance(segment, dict) else None


def fetch(timeout=NOTICE_TIMEOUT):
    """拉取公告并返回本端（windows）段；不符合展示条件时返回 None。

    返回的是本端段的副本，额外带 ``ts``（epoch 整数秒）与规范化后的 ``date`` 字符串。
    """
    try:
        resp = updater._session().get(NOTICE_URL, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception:              # noqa: BLE001  无网络 / 403 / JSON 非法都静默
        return None
    segment = _windows_segment(data)
    if segment is None:
        return None
    if not str(segment.get("content") or "").strip():
        return None
    ts = parse_ts(segment.get("date"))
    if ts is None:
        return None
    notice = dict(segment)
    notice["ts"] = ts
    notice["date"] = str(segment.get("date") or "").strip()
    return notice


def pick_content(notice, language):
    """按界面语言取正文：``content_i18n`` 缺失 / 为空时回落 ``content``。"""
    mapping = notice.get("content_i18n")
    if isinstance(mapping, dict):
        text = str(mapping.get(language) or "").strip()
        if text:
            return text
    return str(notice.get("content") or "").strip()


def should_show(notice):
    """是否需要弹窗：公告 epoch 秒有效，且未被用户针对这一条静音。"""
    ts = notice.get("ts")
    if not isinstance(ts, int) or isinstance(ts, bool):
        return False
    return _read_state().get("muted_ts") != ts


def save_muted(notice):
    """记录「下次更新前不再弹出」：写入这一条公告的 epoch 秒与原始日期字符串。"""
    ts = notice.get("ts")
    if not isinstance(ts, int) or isinstance(ts, bool):
        return
    _write_state({"muted_ts": ts, "muted_date": str(notice.get("date") or "").strip()})