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
"""UI 协调层：窗口设置、路由、全局状态、配置持久化、日志与业务调度。

界面视图（MainPage / SettingsPage）只负责呈现与收集输入，
所有业务动作集中在这里，便于测试与后续扩展。
"""

import copy
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

import flet as ft
import jmcomic
import yaml

from core import account as account_store
from core import checkin
from core import config as conf_mod
from core import favorite
from core import hotfix
from core import jmcompat
from core import notice as notice_mod
from core import sources as sources_mod
from core import updater
from core.config import THEME_MODES
from core.constants import (APP_VERSION, ARTIFACT_PREFIX, COLOR_ERR, COLOR_IDLE, COLOR_OK,
                            ROUTE_ACCOUNT, ROUTE_ALBUM, ROUTE_DOWNLOAD, ROUTE_EXPLORER,
                            ROUTE_FAVORITE, ROUTE_MAIN, ROUTE_SETTINGS,
                            ROUTE_TASKS, UI_FONT_FAMILY, UPDATE_RELEASES_URL,
                            WINDOW_HEIGHT, WINDOW_MIN_HEIGHT,
                            WINDOW_MIN_WIDTH, WINDOW_WIDTH)
from core.downloader import (album_url, build_option, fetch_cover, fetch_covers,
                             fetch_image_bytes, fresh_login_client, reset_session_client)
from core.logging_bridge import UiLogHandler
from core.task_queue import TaskQueue
from ui.account_page import AccountPage, show_checkin_dialog
from ui.album_page import AlbumPage
from ui.explore_page import ExplorePage
from ui.explorer_page import ExplorerPage
from ui.favorite_page import FavoritePage
from ui.main_page import MainPage
from ui.settings_page import SettingsPage
from ui.task_page import TaskPage
from utils.helpers import parse_ids
from utils.i18n import LANGUAGE_NAMES, LANGUAGES, I18n

MAX_LOG_LINES = 500

# 更新相关：弹窗统一限宽限高，内容多时内部滚动
UPDATE_DIALOG_WIDTH = 420
UPDATE_DIALOG_MAX_HEIGHT = 300
# 加载源弹窗：同样限宽限高，节点多时内部滚动
SOURCE_DIALOG_WIDTH = 320
SOURCE_DIALOG_MAX_HEIGHT = 240
# 启动后延迟多久做自动检查（等界面完全起来再用后台线程检查，避免抢首帧）
AUTO_UPDATE_DELAY = 2.5
# 公告比自动更新稍晚一点拉取，尽量避免两个弹窗同一时刻叠加
NOTICE_DELAY = 3.0
# 热更补丁加载失败累计到这个次数后，把「清除补丁」作为主按钮并给出提示
HOTFIX_CLEAR_HINT_COUNT = 3
# 进度刷新最小间隔（秒），避免高频 page.update() 拖慢界面
UPDATE_PROGRESS_INTERVAL = 0.2
# 更新过程里的临时文件后缀（下载完再改名为正式 exe）
UPDATE_TEMP_SUFFIX = ".download"
# 自我替换时旧 exe 的暂存后缀（进程活着时删不掉，留到下次启动清理）
UPDATE_OLD_SUFFIX = ".old"
# 新版先落到这个名字（与正在运行的 exe 无关），确认完整后再放回原名
UPDATE_STAGED_NAME = "%s-new.exe" % ARTIFACT_PREFIX
# 启动替换脚本后多久强制退出本进程（秒）
UPDATE_EXIT_DELAY = 0.5

# 替换脚本（**仅兜底**）：正常情况下更新由程序自己用文件操作完成替换（见 _apply_update），
# 只有那一步失败时才落这个脚本，请用户双击运行：等本进程退出 → 改名成正式 exe → 启动新版。
#
# 注意（踩过坑）：这个模板是用 Python 的 `%` 格式化的，脚本里的批处理变量必须写成 `%%名字%%`，
# 直接写 `%名字%` 会让格式化抛异常 —— 结果是脚本文件被创建成**空文件**、整个更新流程静默失败。
# 另外批处理只认 CRLF 换行，落盘前统一换行符（见 _write_update_script）。
_UPDATE_BAT = """@echo off
setlocal
set /a waited=0
:wait
tasklist /fi "PID eq %(pid)d" 2>nul | find "%(pid)d" >nul
if errorlevel 1 goto move
set /a waited+=1
if %%waited%% GEQ 60 goto move
ping -n 2 127.0.0.1 >nul
goto wait
:move
set /a tries=0
:move_try
move /y "%(new)s" "%(target)s" >nul 2>nul
if not exist "%(new)s" goto run
set /a tries+=1
if %%tries%% GEQ 60 goto run
ping -n 2 127.0.0.1 >nul
goto move_try
:run
if not exist "%(target)s" goto keepold
start "" "%(target)s"
if /i not "%(old)s"=="%(target)s" del /f /q "%(old)s" >nul 2>nul
goto done
:keepold
if /i not "%(old)s"=="%(target)s" if exist "%(old)s" start "" "%(old)s"
:done
del /f /q "%%~f0"
"""


def _human_size(size):
    """字节数转成便于阅读的字符串（进度条用）。"""
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return ("%.0f %s" if unit == "B" else "%.1f %s") % (value, unit)
        value /= 1024
    return "%.2f GB" % value


def _clean_update_leftovers():
    """启动时清理自我替换留下的残留（`<exe>.old` 与没下完的 `*.download`）。

    正在运行的 exe 自己删不掉（Windows 拒绝删除运行中的映像），但**改名可以** ——
    更新时先把旧 exe 改名为 `<exe>.old`，那个文件会一直留到本进程退出，
    所以只能等下一次启动时由这里顺手清掉。
    """
    app_dir = conf_mod.app_dir()
    exe_name = os.path.basename(os.path.abspath(sys.executable))
    keep_out = {exe_name + UPDATE_OLD_SUFFIX, UPDATE_STAGED_NAME}
    try:
        entries = os.listdir(app_dir)
    except OSError:
        return
    for name in entries:
        if name not in keep_out and not name.endswith(UPDATE_TEMP_SUFFIX):
            continue
        try:
            os.remove(os.path.join(app_dir, name))
        except OSError:
            pass


def _launch_detached(path):
    """以与本进程无关的方式启动一个程序（自我替换后拉起新版用）。

    先试 CreateProcess（DETACHED_PROCESS，不留控制台窗口），失败再退到 ShellExecute
    （`os.startfile`，等同于双击）—— 两条路都走不通才算失败。
    """
    try:
        subprocess.Popen([path], cwd=os.path.dirname(path),
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                         close_fds=True)
        return True
    except OSError:
        pass
    try:
        os.startfile(path)
        return True
    except OSError:
        return False


# 账号页要展示的账号状态字段：登录响应里就有，登录时一并加密保存
PROFILE_KEYS = ("level", "level_name", "exp", "next_level_exp", "exp_percent",
                "favorites", "favorites_max", "coin")


class AppUI:
    SAVE_DELAY = 0.5

    def __init__(self, page: ft.Page):
        self.page = page
        self.conf = conf_mod.load_conf()
        self.i18n = I18n(self.conf["app"].get("language"))

        # 运行状态（跨视图重建保留）
        self.nav_stack = []             # 导航来源栈：返回按钮据此回到上一级
        self.searching = False
        self.searched_id = ""
        self.searched_url = ""
        self.searched_cover = None      # 封面图字节，只留在内存里，不落盘
        self.search_text = ""
        self.detail_album_id = ""       # 探索页当前查看的本子 ID
        self.explore_page = None        # 缓存探索页，从详情返回时保留搜索结果
        self.favorite_page = None       # 缓存收藏页，从详情返回时保留页码与列表
        self.explorer_page = None       # 缓存资源管理器页，返回时保留搜索词与排序方式
        self.status_text_value = self.t("status_ready")
        self.status_color = COLOR_IDLE
        # 未落盘的界面输入，用于语言切换重建后还原
        self.pending_ids_text = ""
        self.pending_search_text = ""

        # 账号：登录信息从加密文件读取，凭据只留在内存里供下载层登录使用
        self.account = account_store.load_account()
        self.account_avatar = None      # 头像字节，只在内存里，不落盘
        self.logging_in = False
        self.account_picker = False     # 「切换账号」：已登录时也展示登录界面
        self.avatar_loading = False
        self.album_page = None          # 当前展示的本子详情页（收藏后同步星号）
        self.account_page = None        # 当前展示的账号页（异步结果就地刷新）
        # 账号页的收藏预览：None 表示还没取过，[] 表示取到空
        self.account_favorites = None
        self.account_favorites_loading = False
        self.account_favorites_error = None
        # 账号状态字段（等级 / 经验 / 收藏数）的补拉状态
        self.profile_loading = False
        self.profile_checked = False
        self._refreshing_account = False    # 是否处于「主动刷新账号数据」流程中
        self._account_epoch = 0             # 账号数据代次：换账号 / 清缓存后自增，作废旧请求
        if self.account:
            account_store.set_credentials(self.account.get("username"),
                                          self.account.get("password"))

        # 日志缓冲（跨视图重建保留）
        self.log_lines = []
        self.log_view = None
        self.status_text = None
        self.main_page = None
        self._save_timer = None

        # 下载队列：任务状态 / 进度 / 落盘都在 core.task_queue 里，界面只读它的快照
        self.task_page = None           # 缓存任务中心页，从别处返回时筛选与排序仍保留
        self._queue_busy = False        # 队列上一次的忙 / 闲状态（用于收尾提示）
        self._refresh_pending = False   # 是否已排队一次界面刷新（避免刷新任务堆积）
        self.queue = TaskQueue(conf_provider=self._queue_conf, log=self.append_log,
                               t=self.t, on_change=self._on_queue_change)

        # 目录/文件选择器：Flet 1.0 中 FilePicker 为 service，需注册到 page.services
        self.picker = ft.FilePicker()
        page.services.append(self.picker)

        # 软件更新：弹窗引用（用于叠加时先关旧的）、忙标记、取消标记、进度刷新节流
        self._update_dialog = None
        self._download_dialog = None      # 下载进度弹窗（收起后可再唤出）
        self._update_busy = False
        self._update_cancelled = False
        self._update_progress_tick = 0.0

        # 加载源：界面起来后静默测一次（只做一次）
        self._sources_loaded = False
        # 更新：本次检查拉到的更新清单（镜像 / 网盘 / Release 页），拉不到则内置兜底
        self._update_manifest = updater.default_manifest()
        # 更新：检查阶段并行探测到的源时延（供「请选择下载路径」弹窗展示）
        self._update_sources = []
        self._update_probing = False
        # 热更补丁：启动装载结果 (status, message)，build 后据此决定是否弹错误窗
        self._hotfix_status = ("none", "")
        # 清掉上次「自我替换」留下的 .old 残留：进程活着时那个文件删不掉，只能等下次启动
        _clean_update_leftovers()

        self._setup_window()
        self._setup_logging()
        self._restore_queue()
        # 响应兼容层与热更补丁：必须在任何 jmcomic 客户端创建之前完成
        # 两者都必须兜底：补丁 / 兼容层的任何异常都绝不能让程序启动失败
        try:
            jmcompat.install()
        except Exception as exc:   # noqa: BLE001  失败只记日志，按「未应用」处理
            logging.getLogger("jmcomic").warning(
                "响应兼容层装载失败：%s", exc, extra={"topic": "jm2pdf.compat"})
        try:
            self._hotfix_status = hotfix.load_at_startup()
        except Exception as exc:   # noqa: BLE001  启动装载异常按 error 处理，照样走失败弹窗
            self._hotfix_status = ("error", "%s: %s" % (type(exc).__name__, exc))
        page.on_route_change = self._on_route_change
        self.build()
        self._maybe_hotfix_error()
        self._maybe_auto_checkin()
        self._maybe_auto_update()
        self._maybe_notice()
        self._maybe_load_sources()

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def t(self, key, **kwargs):
        return self.i18n.t(key, **kwargs)

    def update(self):
        try:
            self.page.update()
        except Exception:
            pass

    @property
    def running(self):
        """队列里是否有排队中 / 下载中的任务。

        各页面用它来置灰按钮、决定能否重建视图；语义与旧版的「正在下载」一致，
        只是从「一个批次」变成了「队列里还有活动任务」。
        """
        return self.queue.has_active()

    def navigate(self, route):
        """跳转到目标路由，并记下来源路由供「返回上一级」使用。"""
        current = self.page.route or ROUTE_MAIN
        if route != current:
            self.nav_stack.append(current)
        self.page.navigate(route)

    def go_back(self):
        """返回上一级：回到进入当前页之前的那个页面；没有来源时回主页。"""
        route = self.nav_stack.pop() if self.nav_stack else ROUTE_MAIN
        if route == (self.page.route or ROUTE_MAIN):
            route = self.nav_stack.pop() if self.nav_stack else ROUTE_MAIN
        self.page.navigate(route)

    def go_home(self):
        """直接回主页：清空导航来源栈。"""
        self.nav_stack.clear()
        if (self.page.route or ROUTE_MAIN) != ROUTE_MAIN:
            self.page.navigate(ROUTE_MAIN)

    def nav_leading(self, on_back=None):
        """页面左上角的导航按钮组：返回上一级 + 直接回主页（叉图标）。

        两个按钮尺寸一致、紧挨着排列，作为 AppBar 的 leading 使用。
        """
        back = ft.IconButton(ft.Icons.ARROW_BACK, tooltip=self.t("btn_back"),
                             width=44, height=44, icon_size=20,
                             on_click=on_back or (lambda e: self.go_back()))
        home = ft.IconButton(ft.Icons.CLOSE, tooltip=self.t("btn_home"),
                             width=44, height=44, icon_size=20,
                             on_click=lambda e: self.go_home())
        return ft.Row([back, home], spacing=0,
                      vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _on_route_change(self, e=None):
        self.build()

    def theme_mode_value(self):
        mode = str(self.conf["app"].get("theme_mode") or "dark").lower()
        return {
            "light": ft.ThemeMode.LIGHT,
            "dark": ft.ThemeMode.DARK,
            "system": ft.ThemeMode.SYSTEM,
        }.get(mode, ft.ThemeMode.LIGHT)

    def _setup_window(self):
        page = self.page
        page.title = self.t("window_title", version=APP_VERSION)
        page.window.width = WINDOW_WIDTH
        page.window.height = WINDOW_HEIGHT
        page.window.min_width = WINDOW_MIN_WIDTH
        page.window.min_height = WINDOW_MIN_HEIGHT
        page.window.resizable = True
        # 明暗主题统一指定字体，避免默认字体下中英文混排字重忽粗忽细
        page.theme = ft.Theme(font_family=UI_FONT_FAMILY)
        page.dark_theme = ft.Theme(font_family=UI_FONT_FAMILY)
        page.theme_mode = self.theme_mode_value()
        # 队列有活动任务时拦下关窗，先落盘并询问是否退出（空闲时照常关闭）
        page.window.prevent_close = False
        page.window.on_event = self._on_window_event

    def _setup_logging(self):
        handler = UiLogHandler(self.append_log)
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logger = logging.getLogger("jmcomic")
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)

    # ------------------------------------------------------------------
    # 视图构建与状态绑定
    # ------------------------------------------------------------------
    def build(self):
        """按当前路由重建视图树。语言切换、导入配置后都会调用。

        首页为探索页（ROUTE_MAIN），下载页是二级页（ROUTE_DOWNLOAD）。
        """
        route = self.page.route or ROUTE_MAIN
        if route != ROUTE_ACCOUNT:
            # 离开账号页就不再停留在「切换账号」的登录界面上
            self.account_picker = False
        self.log_view = None
        self.main_page = None
        self.album_page = None
        self.account_page = None
        self.page.views.clear()
        if route == ROUTE_SETTINGS:
            view = SettingsPage(self).build_view()
        elif route == ROUTE_EXPLORER:
            # 缓存本页：从浏览层返回时搜索词与排序方式仍然保留
            if self.explorer_page is None:
                self.explorer_page = ExplorerPage(self)
            view = self.explorer_page.build_view()
        elif route == ROUTE_ACCOUNT:
            # 留存本页引用：头像 / 状态 / 收藏取回后在本页内就地刷新，不重建整页
            self.account_page = AccountPage(self)
            view = self.account_page.build_view()
        elif route == ROUTE_FAVORITE:
            # 缓存本页：从本子详情返回时页码与列表仍然保留
            if self.favorite_page is None:
                self.favorite_page = FavoritePage(self)
            view = self.favorite_page.build_view()
        elif route == ROUTE_DOWNLOAD:
            # 下载页不再是首页，但 main_page 仍指向它，供配置同步与入队使用
            self.main_page = MainPage(self)
            view = self.main_page.build_view()
        elif route == ROUTE_TASKS:
            # 缓存本页：返回时筛选、排序与搜索词都保留
            if self.task_page is None:
                self.task_page = TaskPage(self)
            view = self.task_page.build_view()
        elif route == ROUTE_ALBUM:
            # 留存本页引用：收藏成功后用于把星号变实心
            self.album_page = AlbumPage(self)
            view = self.album_page.build_view()
        else:
            if self.explore_page is None:
                self.explore_page = ExplorePage(self)
            view = self.explore_page.build_view()
        self.page.views.append(view)
        self.update()

    def rebuild(self, status=None, color=None):
        """刷新窗口标题并按需重置状态文本后重建视图。"""
        self.page.title = self.t("window_title", version=APP_VERSION)
        if status is None:
            self.status_text_value = self.t("status_ready")
            self.status_color = COLOR_IDLE
        else:
            self.status_text_value = status
            self.status_color = color or COLOR_OK
        self.build()

    def bind_status(self, control):
        """视图挂载时把状态文本控件接管过来，保证跨视图状态一致。"""
        self.status_text = control
        control.value = self.status_text_value
        control.color = self.status_color

    def bind_log_view(self, control):
        """把已有的日志缓冲回填到新视图的日志区。"""
        self.log_view = control
        control.controls = [self._log_control(line) for line in self.log_lines]

    def set_status(self, text, color=None):
        self.status_text_value = text
        self.status_color = color or COLOR_IDLE
        if self.status_text is not None:
            self.status_text.value = text
            self.status_text.color = self.status_color
        self.update()

    @staticmethod
    def _log_control(message):
        return ft.Text(message, size=11, color="#dcdcdc", selectable=True)

    def append_log(self, message):
        try:
            self.log_lines.append(message)
            if len(self.log_lines) > MAX_LOG_LINES:
                del self.log_lines[0:len(self.log_lines) - MAX_LOG_LINES]
            if self.log_view is not None:
                self.log_view.controls.append(self._log_control(message))
                if len(self.log_view.controls) > MAX_LOG_LINES:
                    del self.log_view.controls[0:len(self.log_view.controls) - MAX_LOG_LINES]
            self.update()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 配置持久化
    # ------------------------------------------------------------------
    def sync_conf(self):
        """把下载页上的输入同步进配置（设置页自身不缓存输入）。"""
        if self.main_page is not None:
            self.main_page.sync_conf_from_ui()

    def on_conf_change(self):
        """界面输入变更：立即同步到内存配置，延迟写盘。"""
        self.sync_conf()
        self.schedule_save()

    def schedule_save(self):
        if self._save_timer is not None:
            self._save_timer.cancel()
        self._save_timer = threading.Timer(self.SAVE_DELAY, self.flush_conf)
        self._save_timer.daemon = True
        self._save_timer.start()

    def flush_conf(self):
        if self._save_timer is not None:
            self._save_timer.cancel()
            self._save_timer = None
        try:
            conf_mod.save_conf(self.conf)
        except OSError as exc:
            self.set_status(self.t("status_conf_save_failed", error=exc), COLOR_ERR)

    async def export_conf(self):
        """把当前配置导出到用户选择的文件。"""
        self.sync_conf()
        try:
            target = await self.picker.save_file(
                dialog_title=self.t("export_dialog_title"),
                file_name=self.t("export_file_name"),
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=["yml", "yaml"],
            )
        except Exception as exc:
            self.set_status(self.t("status_export_failed", error=exc), COLOR_ERR)
            return
        if not target:
            self.set_status(self.t("status_export_canceled"), COLOR_IDLE)
            return
        try:
            conf_mod.export_conf(self.conf, target)
        except (OSError, yaml.YAMLError) as exc:
            self.set_status(self.t("status_export_failed", error=exc), COLOR_ERR)
            return
        self.set_status(self.t("status_exported", path=target), COLOR_OK)

    async def import_conf(self):
        """从用户选择的文件导入配置并立即刷新界面。"""
        if self.running:
            self.set_status(self.t("status_busy_restart"), COLOR_ERR)
            return
        try:
            files = await self.picker.pick_files(
                dialog_title=self.t("import_dialog_title"),
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=["yml", "yaml"],
                allow_multiple=False,
            )
        except Exception as exc:
            self.set_status(self.t("status_import_failed", error=exc), COLOR_ERR)
            return
        source = files[0].path if files else None
        if not source:
            self.set_status(self.t("status_import_canceled"), COLOR_IDLE)
            return
        try:
            imported = conf_mod.read_conf_file(source)
            conf_mod.save_conf(imported)
        except (OSError, yaml.YAMLError, ValueError) as exc:
            self.set_status(self.t("status_import_failed", error=exc), COLOR_ERR)
            return
        self.conf = imported
        self.i18n.set_language(self.conf["app"].get("language"))
        self.page.theme_mode = self.theme_mode_value()
        self.rebuild(status=self.t("status_imported"), color=COLOR_OK)

    # ------------------------------------------------------------------
    # 外观与语言
    # ------------------------------------------------------------------
    def apply_theme(self, mode):
        if mode not in THEME_MODES:
            return
        self.conf["app"]["theme_mode"] = mode
        self.page.theme_mode = self.theme_mode_value()
        self.flush_conf()
        self.set_status(self.t("status_theme_changed", theme=self.t("theme_" + mode)), COLOR_OK)

    def apply_language(self, language):
        if language not in LANGUAGES:
            return
        changed = language != self.i18n.language
        self.conf["app"]["language"] = language
        self.i18n.set_language(language)
        self.flush_conf()
        if not changed:
            return
        if self.running:
            # 下载线程持有旧视图引用，先保存设置，重启后生效
            self.set_status(self.t("status_busy_restart"), COLOR_ERR)
            return
        self.rebuild(
            status=self.t("status_lang_changed", language=LANGUAGE_NAMES[language]),
            color=COLOR_OK)

    # ------------------------------------------------------------------
    # 账号
    # ------------------------------------------------------------------
    def login(self, username, password):
        """发起登录：网络请求放到后台线程，完成后按结果重建视图。"""
        if self.logging_in:
            return
        self.logging_in = True
        self.set_status(self.t("status_logging_in"))
        self.page.run_thread(self._login_worker, username, password)

    def _login_worker(self, username, password):
        try:
            # 用全新会话登录：避免新客户端继承上一个账号已登录的 cookies，
            # 否则服务端会把这次登录当成「已登录」，直接返回旧账号的信息
            client = fresh_login_client(self.conf)
            resp = client.login(username, password)
            data = getattr(resp, "res_data", None)
            record = self._account_record(username, password, data)
            avatar = fetch_image_bytes(record["avatar_url"])
            # 换账号：先作废上一个账号的缓存与在途请求，再写入新账号的数据
            self._clear_account_cache()
            account_store.save_account(record)
        except Exception as exc:
            self.logging_in = False
            self.rebuild(status=self.t("status_login_failed", error=exc), color=COLOR_ERR)
            return
        self.account = record
        self.account_avatar = avatar
        self.profile_checked = True     # 登录时已经拿到状态字段，不必再补拉
        self.logging_in = False
        self.account_picker = False     # 登录成功后回到正常的已登录界面
        self.rebuild(status=self.t("status_login_ok", name=record["nickname"]),
                     color=COLOR_OK)

    def _account_record(self, username, password, profile, previous=None):
        """把登录响应的账号信息整理成待加密保存的记录。"""
        if not isinstance(profile, dict):
            profile = {}
        prev = previous or {}
        uid = str(profile.get("uid") or prev.get("uid") or "")
        record = dict(prev)
        record.update({
            "username": username,
            "password": password,
            "uid": uid,
            "nickname": (profile.get("fname") or profile.get("nickname")
                         or profile.get("username") or username),
            "avatar_url": self._avatar_url(profile.get("photo"), uid),
            "level": profile.get("level"),
            "level_name": profile.get("level_name"),
            "exp": profile.get("exp"),
            "next_level_exp": profile.get("nextLevelExp"),
            "exp_percent": profile.get("expPercent"),
            "favorites": profile.get("album_favorites"),
            "favorites_max": profile.get("album_favorites_max"),
            "coin": profile.get("coin"),
        })
        return record

    def ensure_account_profile(self):
        """账号页要展示的状态字段只有登录时才拿得到。

        旧版本存下来的记录里没有这些字段，这里补拉一次并写回加密文件；
        每个会话最多补一次，失败就继续展示已有内容，不打扰用户。
        """
        if (self.profile_checked or self.profile_loading or not self.account
                or all(self.account.get(key) is not None for key in PROFILE_KEYS)):
            return
        self.profile_checked = True
        self.profile_loading = True
        self.page.run_thread(self._profile_worker, self._account_epoch)

    def _profile_worker(self, epoch):
        try:
            credentials = account_store.get_credentials()
            client = fresh_login_client(self.conf)
            resp = client.login(*credentials)
            record = self._account_record(credentials[0], credentials[1],
                                          getattr(resp, "res_data", None),
                                          previous=self.account)
        except Exception:
            if epoch == self._account_epoch:
                self.profile_loading = False
            return                          # 补拉只是锦上添花，失败保持原样
        # 期间换了账号 / 清了缓存，或凭据已被别的账号覆盖：结果作废，
        # 绝不把上一个账号的状态与凭据写回去
        if epoch != self._account_epoch or account_store.get_credentials() != credentials:
            return
        account_store.save_account(record)
        self.account = record
        self.profile_loading = False
        if self.account_page is not None:
            self.account_page.refresh_account_info()

    def refresh_account_profile(self):
        """账号状态可能已变化（例如刚签完到）：强制补拉一次，让 J 币 / 经验跟上。"""
        if self.profile_loading or not self.account:
            return
        self.profile_loading = True
        self.page.run_thread(self._profile_worker, self._account_epoch)

    def _clear_account_cache(self):
        """清除由当前账号产生的内存缓存（头像、账号状态、收藏预览与收藏列表）。

        同时推进「账号数据代次」：仍在后台跑的旧请求回来时会发现代次已变而作废，
        不会把上一个账号的数据写回界面。
        """
        self._account_epoch += 1
        self.account_avatar = None
        self.avatar_loading = False
        self.favorite_page = None
        self.account_favorites = None
        self.account_favorites_error = None
        self.account_favorites_loading = False
        self.profile_checked = False
        self.profile_loading = False
        self._refreshing_account = False

    def clear_cache(self):
        """清除软件运行期间产生的内存缓存（不退出登录、不影响配置与下载任务）。"""
        self._clear_account_cache()
        # 列表页与搜索结果的缓存：置空后下次进入时重新获取
        self.explore_page = None
        self.explorer_page = None
        self.task_page = None
        self.album_page = None
        self.searched_id = ""
        self.searched_url = ""
        self.searched_cover = None
        self.search_text = ""
        self.set_status(self.t("status_cache_cleared"), COLOR_OK)

    def refresh_account_data(self):
        """账号页右上角刷新：重新拉取头像、账号状态与收藏预览。"""
        if not self.account:
            return
        self._clear_account_cache()
        self._refreshing_account = True
        self.set_status(self.t("status_account_refreshing"))
        if self.account_page is not None:
            self.account_page.set_avatar(None)
            self.account_page.refresh_account_info()
            self.account_page.refresh_favorites()
        self.ensure_avatar()
        self.ensure_account_favorites()
        self.refresh_account_profile()

    def logout(self):
        """退出当前账号：删掉当前账号的凭证，其它已保存账号原样保留。

        退出前先把本账号的缓存清干净（而不是等登录后再覆盖），
        既避免旧数据短暂残留，也照顾隐私。
        """
        try:
            account_store.remove_current_account()
        except OSError as exc:
            self.set_status(self.t("status_logout_failed", error=exc), COLOR_ERR)
            return
        reset_session_client()          # 连同收藏 / 签到用的登录会话一起丢掉
        self.account = None
        self.account_picker = False
        self._clear_account_cache()
        self.rebuild(status=self.t("status_logged_out"), color=COLOR_IDLE)

    def clear_all_accounts(self):
        """清除全部登录：删掉所有账号凭证并回到登录界面。"""
        try:
            account_store.clear_all_accounts()
        except OSError as exc:
            self.set_status(self.t("status_clear_all_failed", error=exc), COLOR_ERR)
            return
        reset_session_client()
        self.account = None
        self.account_picker = False
        self._clear_account_cache()
        self.rebuild(status=self.t("status_all_accounts_cleared"), color=COLOR_IDLE)

    def show_account_picker(self):
        """切换账号：保持当前账号登录态，直接在账号页展示含「已登录账号」的登录界面。"""
        # 当前账号理应出现在「已登录账号」列表里；文件里若缺失（例如写入被中断）
        # 就用内存里的记录补写回去，避免列表显示成空。
        username = (self.account or {}).get("username") or ""
        if username and not account_store.get_account(username):
            try:
                account_store.save_account(self.account)
            except OSError:
                pass
        self.account_picker = True
        self.rebuild()

    def cancel_account_picker(self):
        """放弃切换账号：不退出登录，回到账号页的已登录界面。"""
        self.account_picker = False
        self.rebuild()

    def switch_account(self, username):
        """登录指定的已保存账号（登录页勾按钮）：用保存的凭据重新登录。"""
        if self.logging_in:
            return
        record = account_store.get_account(username)
        if not record:
            self.set_status(self.t("status_account_not_found", name=username), COLOR_ERR)
            return
        self.login(username, record.get("password", ""))

    def remove_saved_account(self, username):
        """清除指定的已保存账号（登录页叉按钮）：删掉其凭证并实时刷新列表。"""
        username = (username or "").strip()
        was_current = bool(self.account
                           and (self.account.get("username") or "").strip() == username)
        try:
            removed = account_store.remove_account(username)
        except OSError as exc:
            self.set_status(self.t("status_account_remove_failed", error=exc), COLOR_ERR)
            return
        if not removed:
            return
        if was_current:
            # 清掉的正是当前账号：一并退出并回到登录界面
            reset_session_client()
            self.account = None
            self.account_picker = False
            self._clear_account_cache()
            self.rebuild(status=self.t("status_account_removed", name=username), color=COLOR_OK)
            return
        self.set_status(self.t("status_account_removed", name=username), COLOR_OK)
        if self.account_page is not None:
            self.account_page.refresh_accounts()

    def _maybe_auto_checkin(self):
        """启动时的自动登录：设置里开启且本机已有登录状态时，后台自动签到一次。

        未登录、签到失败、当天已经签到过都保持静默，只有真正签到成功才弹窗告知奖励。
        """
        if not self.conf["app"].get("auto_login"):
            return
        if not account_store.is_logged_in():
            return
        self.page.run_thread(self._auto_checkin_worker)

    def _auto_checkin_worker(self):
        try:
            result = checkin.check_in(self.conf)
        except Exception:
            return                  # 自动签到失败不打扰用户，手动签到才会给出原因
        if result["code"] != checkin.CODE_SUCCESS:
            return                  # 今天已经签到过：同样静默
        show_checkin_dialog(self, result)

    def add_to_favorite(self, album_id, folder_id):
        """把本子加入指定收藏夹：网络请求放到后台线程。"""
        self.set_status(self.t("status_favorite_adding"))
        self.page.run_thread(self._favorite_worker, album_id, folder_id)

    def remove_favorite(self, album_id):
        """取消收藏：网络请求放到后台线程。"""
        self.set_status(self.t("status_favorite_removing"))
        self.page.run_thread(self._remove_favorite_worker, album_id)

    def _favorite_worker(self, album_id, folder_id):
        try:
            favorite.add_to_folder(self.conf, album_id, folder_id)
        except Exception as exc:
            self.set_status(self.t("status_favorite_add_failed", error=exc), COLOR_ERR)
            return
        self._after_favorite_changed(True)
        self.set_status(self.t("status_favorite_added"), COLOR_OK)

    def _remove_favorite_worker(self, album_id):
        try:
            favorite.remove_from_favorites(self.conf, album_id)
        except Exception as exc:
            self.set_status(self.t("status_favorite_remove_failed", error=exc), COLOR_ERR)
            return
        self._after_favorite_changed(False)
        self.set_status(self.t("status_favorite_removed"), COLOR_OK)

    def _after_favorite_changed(self, favorited):
        """收藏变化后：刷新详情页星号，并让缓存的收藏数据失效。"""
        if self.album_page is not None:
            self.album_page.set_favorited(favorited)
        self.favorite_page = None
        self.account_favorites = None

    def ensure_account_favorites(self):
        """账号页预览：进入页面时读取前若干本收藏（含封面字节，只在内存里）。"""
        if (self.account_favorites is not None or self.account_favorites_loading
                or not self.account):
            return
        self.account_favorites_loading = True
        self.page.run_thread(self._account_favorites_worker, self._account_epoch)

    def _account_favorites_worker(self, epoch):
        try:
            items = favorite.preview_items(self.conf)
            fetch_covers(items)
            error = None
        except Exception as exc:
            items, error = [], exc
        if epoch != self._account_epoch:
            return                          # 期间换了账号 / 清了缓存：结果作废
        self.account_favorites = items
        self.account_favorites_error = error
        self.account_favorites_loading = False
        if self.account_page is not None:
            self.account_page.refresh_favorites()
        # 主动刷新流程：收藏预览是最后一块数据，回来后就给出完成提示
        if self._refreshing_account:
            self._refreshing_account = False
            if error is None:
                self.set_status(self.t("status_account_refreshed"), COLOR_OK)
            else:
                self.set_status(self.t("status_account_refresh_failed", error=error),
                                COLOR_ERR)

    @staticmethod
    def _avatar_url(photo, uid=""):
        """把头像字段规范成完整地址；已经是完整地址时原样返回。

        接口返回的头像只是文件名，而头像挂在移动端域名的 /media/users/ 下
        （网页域名 18comic.vip 上取不到），域名复用 jmcomic 运行时维护的那一组。
        """
        photo = (photo or "").strip()
        if photo.startswith(("http://", "https://")):
            return photo
        if not photo and uid:
            photo = "%s.jpg" % uid
        domain_list = jmcomic.JmModuleConfig.DOMAIN_API_LIST or []
        if not photo or not domain_list:
            return ""
        domain = str(domain_list[0]).rstrip("/")
        if not domain.startswith(("http://", "https://")):
            domain = "https://" + domain
        return "%s/media/users/%s" % (domain, photo)

    def ensure_avatar(self):
        """账号页展示头像前取一次头像字节（内存缓存，不落盘）。"""
        if self.account_avatar is not None or self.avatar_loading or not self.account:
            return
        url = self._avatar_url(self.account.get("avatar_url"), self.account.get("uid"))
        if not url:
            return
        self.avatar_loading = True
        self.page.run_thread(self._avatar_worker, url, self._account_epoch)

    def _avatar_worker(self, url, epoch):
        data = fetch_image_bytes(url)
        if epoch != self._account_epoch:
            return                          # 期间换了账号 / 清了缓存：结果作废
        self.account_avatar = data
        self.avatar_loading = False
        if self.account_page is not None:
            self.account_page.set_avatar(self.account_avatar)

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    def search(self):
        if self.searching:
            return
        self.sync_conf()
        aid = (self.main_page.search_field.value or "").strip()
        if not aid:
            self.set_status(self.t("status_search_need_id"), COLOR_ERR)
            return
        self.searching = True
        self.searched_id = ""
        self.searched_url = ""
        self.searched_cover = None
        self.search_text = ""
        self.main_page.refresh()
        self.set_status(self.t("status_searching"))
        self.page.run_thread(self._search_worker, aid)

    @staticmethod
    def _extract_tags(detail):
        try:
            tag_list = getattr(detail, "tags", None) or []
            if isinstance(tag_list, dict):
                flat = []
                for value in tag_list.values():
                    flat.extend(value if isinstance(value, list) else [value])
                tag_list = flat
            tags = ", ".join(str(item) for item in list(tag_list)[:10])
            if len(tag_list) > 10:
                tags += " ..."
            return tags
        except Exception:
            return ""

    def _search_worker(self, aid):
        cover = None
        try:
            option = build_option(self.conf)
            client = option.new_jm_client()
            detail = client.get_album_detail(aid)
            tags = self._extract_tags(detail)
            template = "search_info_tags" if tags else "search_info"
            text = self.t(template, id=detail.id, pages=detail.page_count,
                          chapters=len(detail), title=detail.title, tags=tags)
            ok, searched, url = True, str(detail.id), album_url(detail.id)
            # 封面只用于界面展示，失败不影响搜索结果的呈现
            cover = fetch_cover(detail.id)
        except Exception as exc:
            text, ok, searched, url = self.t("search_failed", error=exc), False, "", ""
        self.searching = False
        self.searched_id = searched
        self.searched_url = url
        self.searched_cover = cover
        self.search_text = text
        if self.main_page is not None:
            self.main_page.refresh()
        self.set_status(self.t("status_search_done") if ok else self.t("status_search_failed"),
                        COLOR_OK if ok else COLOR_ERR)
        self.append_log(self.t("search_result_log", text=text.replace("\n", " | ")))

    def add_searched(self):
        if not self.searched_id:
            self.set_status(self.t("status_add_no_result"), COLOR_ERR)
            return
        ids = parse_ids(self.main_page.ids_field.value)
        if self.searched_id in ids:
            self.set_status(self.t("status_add_exists", id=self.searched_id))
            return
        ids.append(self.searched_id)
        self.main_page.ids_field.value = ", ".join(ids)
        self.pending_ids_text = self.main_page.ids_field.value
        self.set_status(self.t("status_add_ok", id=self.searched_id), COLOR_OK)

    # ------------------------------------------------------------------
    # 探索与本子详情
    # ------------------------------------------------------------------
    def open_album(self, album_id):
        """打开本子详情页（探索页点击名称时调用）。"""
        self.detail_album_id = str(album_id)
        self.navigate(ROUTE_ALBUM)

    def append_ids(self, ids):
        """把 ID 加入主页的下载列表（返回真正新增的 ID 列表）。"""
        current = parse_ids(self.pending_ids_text)
        added = [str(album_id) for album_id in ids if str(album_id) not in current]
        if not added:
            self.set_status(self.t("status_add_exists", id=", ".join(str(i) for i in ids)))
            return []
        current.extend(added)
        self.pending_ids_text = ", ".join(current)
        if self.main_page is not None:
            self.main_page.ids_field.value = self.pending_ids_text
        self.set_status(self.t("status_added_queue", ids=", ".join(added)), COLOR_OK)
        return added

    # ------------------------------------------------------------------
    # 下载队列
    # ------------------------------------------------------------------
    def _queue_conf(self):
        """给队列取一份当前配置（深拷贝：下载中改配置不影响已在跑的任务）。"""
        return copy.deepcopy(self.conf)

    def start(self):
        """下载页「加入下载列表」：把输入框里的 ID 全部入队，随后清空输入框。"""
        if self.main_page is None:
            return
        if self.enqueue_ids(parse_ids(self.main_page.ids_field.value)):
            # 输入框只是「待入队列表」，入队后清空，避免同一批重复加入
            self.main_page.clear_ids()
            self.main_page.refresh()

    def download_ids(self, ids):
        """直接下载指定 ID（探索页与本子详情页的「直接下载」）：同样只是入队。"""
        self.enqueue_ids([str(album_id) for album_id in ids])

    def enqueue_ids(self, ids):
        """把 ID 加入下载队列，返回真正新增的 ID 列表。"""
        ids = [str(album_id).strip() for album_id in ids]
        ids = [album_id for album_id in ids if album_id]
        if not ids:
            self.set_status(self.t("status_need_ids"), COLOR_ERR)
            return []
        # 入队前把界面输入同步进配置并落盘：队列线程随后读的就是这份配置
        self.sync_conf()
        mail_conf = self.conf["mail"]
        if mail_conf.get("enable") and not (mail_conf.get("sender") and mail_conf.get("password")):
            self.set_status(self.t("status_mail_incomplete"), COLOR_ERR)
            return []
        try:
            conf_mod.save_conf(self.conf)
        except OSError:
            pass
        added, duplicated = self.queue.enqueue(ids)
        if added:
            self.set_status(self.t("status_task_enqueued", count=len(added)), COLOR_OK)
            # 详情只用于让等待中的任务也有名称与总页数，取不到不影响任务本身
            self.page.run_thread(self._prefetch_details, added)
        elif duplicated:
            self.set_status(self.t("status_task_duplicated",
                                   ids=", ".join(duplicated)), COLOR_ERR)
        return added

    def _prefetch_details(self, ids):
        """给刚入队的任务补名称与总页数（后台线程，逐个取，失败就跳过）。"""
        try:
            client = build_option(self.conf, with_login=False).new_jm_client()
        except Exception:
            return
        for album_id in ids:
            try:
                detail = client.get_album_detail(album_id)
            except Exception:
                continue
            self.queue.update_meta(album_id, getattr(detail, "name", ""),
                                   getattr(detail, "page_count", 0))

    # ------------------------------------------------------------------
    # 队列事件与界面刷新
    # ------------------------------------------------------------------
    def _on_queue_change(self):
        """队列状态 / 进度变化（可能来自下载线程）：把刷新交给页面事件循环。

        进度回调来自 jmcomic 的下载线程，直接改控件会像旧版那样「界面没反应」，
        因此统一用 ``page.run_task`` 排到页面事件循环里执行，并用待处理标记
        避免刷新任务堆积。
        """
        if self._refresh_pending:
            return
        self._refresh_pending = True
        try:
            self.page.run_task(self._apply_queue_refresh)
        except Exception:
            self._refresh_pending = False

    async def _apply_queue_refresh(self):
        """在页面事件循环里刷新与队列有关的界面。"""
        self._refresh_pending = False
        busy = self.queue.has_active()
        self._sync_close_flag(busy)
        if self.task_page is not None:
            self.task_page.refresh()
        if self.main_page is not None:
            self.main_page.refresh()
        if busy and not self._queue_busy:
            self._queue_busy = True
            self.set_status(self.t("status_downloading"))
        elif self._queue_busy and not busy:
            self._queue_busy = False
            self._set_queue_done_status()
        self.update()

    def _set_queue_done_status(self):
        """队列收尾：按本次会话的完成 / 失败情况给一句总结。"""
        session = self.queue.session()
        if session.get("failed"):
            self.set_status(self.t("status_download_retry"), COLOR_ERR)
        elif session.get("done"):
            self.set_status(self.t("status_done", count=session["done"],
                                   pdfs=session.get("pdfs", 0)), COLOR_OK)

    def _sync_close_flag(self, busy):
        """只在队列有活动任务时拦截关窗，空闲时保持系统默认的关闭行为。"""
        if bool(self.page.window.prevent_close) != bool(busy):
            self.page.window.prevent_close = bool(busy)

    def _restore_queue(self):
        """启动时恢复上次未完成的任务（不自动开跑，交给用户决定何时继续）。"""
        try:
            restored = self.queue.load()
        except Exception:
            return
        if restored:
            self.append_log(self.t("log_queue_restored", count=restored))

    # ------------------------------------------------------------------
    # 加载源（API 域名节点）
    # ------------------------------------------------------------------
    def source_button(self):
        """右上角的「切换加载源」按钮（探索 / 下载 / 账号及其子页面共用）。"""
        return ft.IconButton(ft.Icons.BOLT, tooltip=self.t("btn_source_switch"),
                             width=44, height=44, icon_size=20,
                             on_click=lambda e: self.open_source_dialog())

    def _maybe_load_sources(self):
        """界面加载完成后静默测一次所有可用源，把延迟最低的设为当前节点。"""
        if self._sources_loaded:
            return
        self._sources_loaded = True
        try:
            self.page.run_thread(self._load_sources)
        except Exception:
            pass

    def _load_sources(self):
        """后台线程：获取候选源并测速排序（失败静默，界面照旧用内置顺序）。"""
        try:
            sources_mod.refresh(self.conf)
        except Exception:
            pass

    def open_source_dialog(self):
        """「切换加载源」弹窗：列出节点、测速排序、切换、退出。

        节点按延迟升序展示为「节点 1..N」，不展示域名本身；点某一行即切换
        （只影响之后的新请求），「延迟测试」重新测一次并重排。
        """
        status = ft.Text("", size=12, color=COLOR_IDLE)
        rows = ft.Column(spacing=4, tight=True)

        def render(data):
            def pick(position):
                if sources_mod.select(position):
                    render(sources_mod.snapshot())
                    status.value = self.t("source_switched", index=position)
                    status.color = COLOR_OK
                    self.update()

            nodes = data.get("nodes") or []
            rows.controls = [self._source_row(item, data.get("current"), pick)
                             for item in nodes]
            if not nodes:
                rows.controls = [ft.Text(self.t("source_empty"), size=12, color=COLOR_ERR)]

        def test_worker():
            data = sources_mod.refresh(self.conf)
            render(data)
            status.value = self.t("source_tested", count=len(data.get("nodes") or []))
            status.color = COLOR_OK if data.get("nodes") else COLOR_ERR
            self.update()

        def run_test(e=None):
            status.value = self.t("source_testing")
            status.color = COLOR_IDLE
            self.update()
            self.page.run_thread(test_worker)

        data = sources_mod.snapshot()
        render(data)
        if not data.get("nodes"):
            # 还没测过（刚启动、后台那次还没跑完）：打开弹窗就先测一轮，
            # 免得用户看到「没有可用节点」还要自己去点「延迟测试」。
            # 先把列表换成中性的「正在测速」，否则测速期间会一直挂着红色的「没有可用节点」，
            # 看起来像「点了没反应 / 加载不出来」。
            rows.controls = [ft.Text(self.t("source_testing"), size=12, color=COLOR_IDLE)]
            run_test()
        self.page.show_dialog(ft.AlertDialog(
            modal=False,
            title=ft.Text(self.t("source_dialog_title"), size=16),
            content=ft.Container(
                content=ft.Column([rows, status], spacing=8, tight=True,
                                  scroll=ft.ScrollMode.AUTO),
                width=SOURCE_DIALOG_WIDTH,
                height=SOURCE_DIALOG_MAX_HEIGHT,
                alignment=ft.Alignment.TOP_LEFT),
            actions=[
                ft.TextButton(self.t("btn_source_test"), on_click=run_test),
                ft.TextButton(self.t("btn_exit"),
                              on_click=lambda e: self.page.pop_dialog()),
            ],
        ))

    def _source_row(self, item, current, on_pick):
        """一个节点行：节点序号 + 延迟，当前节点带勾选标记；点击即切换。"""
        index = item["index"]
        selected = index == current
        row = ft.Row([
            ft.Text(self.t("source_node", index=index), size=14,
                    weight=ft.FontWeight.BOLD if selected else None),
            ft.Text("%d ms" % item["delay"], size=12, color=COLOR_IDLE),
            ft.Container(expand=True),
            ft.Icon(ft.Icons.CHECK, size=18, color=COLOR_OK, visible=selected),
        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        return ft.Container(
            content=row, padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            border_radius=6,
            bgcolor=(ft.Colors.with_opacity(0.12, ft.Colors.PRIMARY)
                     if selected else None),
            on_click=lambda e: on_pick(index))

    # ------------------------------------------------------------------
    # 软件更新
    # ------------------------------------------------------------------
    def update_channel(self):
        """当前更新通道（stable / beta），非法值回退稳定版。"""
        channel = str(self.conf["app"].get("update_channel") or "stable").lower()
        return channel if channel in updater.CHANNELS else updater.CHANNEL_STABLE

    def check_update(self):
        """手动检查更新。

        - 更新正在下载时：直接回到下载进度弹窗，**不会**重新检查、也不会再起一次下载；
        - 其余情况：弹出可关闭的「正在检查」窗，关闭即放弃本次检查。
        """
        if self._download_dialog is not None:
            self._update_dialog = self._download_dialog
            self.page.show_dialog(self._download_dialog)
            return
        if self._update_busy:
            return
        self._update_busy = True
        self._update_cancelled = False
        self.set_status(self.t("status_update_checking"))
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(self.t("section_update"), size=16),
            content=self._dialog_content(ft.Text(self.t("status_update_checking"), size=12)),
            actions=[ft.TextButton(self.t("btn_cancel"),
                                   on_click=lambda e: self._cancel_check())],
        ))
        self.page.run_thread(self._update_worker, True)

    def _cancel_check(self):
        """取消检查更新：关掉弹窗并作废这次结果（不再弹任何后续窗口）。"""
        self._update_cancelled = True
        self._update_busy = False
        self._close_update_dialog()
        self.set_status(self.t("status_update_cancelled"), COLOR_IDLE)

    def _maybe_auto_update(self):
        """启动后按设置做一次静默检查（界面已构建完成之后才启动定时器）。"""
        if not bool(self.conf["app"].get("auto_update", False)):
            return
        timer = threading.Timer(AUTO_UPDATE_DELAY, self._auto_update_tick)
        timer.daemon = True
        timer.start()

    def _auto_update_tick(self):
        """自动检查的入口：交给 Flet 的后台线程执行（不阻塞界面）。"""
        if self._update_busy:
            return
        self._update_busy = True
        self._update_cancelled = False
        try:
            self.page.run_thread(self._update_worker, False)
        except Exception:
            self._update_busy = False

    def _update_worker(self, manual):
        """后台线程：拉更新清单 → 并行探测各源 → 逐个查询 Release → 有新版就弹窗询问。

        先拉 OSS 上的 update.json（清单），拿到镜像节点与网盘 / Release 链接；拉不到就用
        内置兜底（见 updater.default_manifest）。探测结果用来排序并给「选择下载路径」弹窗
        展示时延：查询会按「探测通过的源 → 官方 API 兜底」逐个真试一次，开了代理 / VPN
        导致探测全灭时也能查到更新（见 core.updater.api_candidates）。
        """
        release, source, available = None, None, []
        try:
            manifest = updater.fetch_manifest()
            if self._update_cancelled:
                return
            if manifest is not None:
                self._update_manifest = manifest
            available = updater.probe_sources(
                updater.build_sources(self._update_manifest["mirrors"]))
            if self._update_cancelled:
                return
            channel = self.update_channel()
            for candidate in updater.api_candidates(available):
                if self._update_cancelled:
                    return
                try:
                    release = updater.fetch_release(candidate, channel)
                except Exception:
                    continue          # 这个源查不动，换下一个（最后一个是官方兜底）
                source = candidate
                break
        except Exception as exc:
            if manual and not self._update_cancelled:
                self._show_message_dialog(self.t("update_failed_title"),
                                          self.t("update_check_failed", error=exc))
            return
        finally:
            self._update_busy = False

        if self._update_cancelled:
            return
        # 探测结果留着：点「立即更新」时直接用来列源，不必再测一遍
        self._update_sources = available
        if source is None:
            # 连官方兜底都查不动：手动检查时明确告知，并给出手动下载入口
            if manual:
                self._show_no_source_dialog()
            return
        if release is not None and updater.is_newer(release["version"], APP_VERSION):
            # 有软件更新：完全走原流程，忽略补丁（旧补丁随下次启动的版本校验自然弃用）
            self._show_update_dialog(release, source)
            return
        # 没有软件更新：检查是否有资源（热更补丁）更新
        updated_res = self._check_hotfix()
        if updated_res is not None:
            self._show_hotfix_ready_dialog(updated_res)
            return
        # 软件与资源都没有更新：自动更新时保持静默，手动检查才提示「已是最新版本」
        if manual:
            self._show_message_dialog(self.t("section_update"),
                                      self.t("update_no_update_body", version=APP_VERSION))

    def _check_hotfix(self):
        """没有软件更新时检查热更补丁：命中并安装成功返回新资源版本号，否则 None。

        任何失败（无命中 / 网络 / 403 / JSON 非法 / 校验失败）都静默，
        不影响原有的「已是最新版本」提示。
        """
        pack = hotfix.fetch_update(hotfix.res_version())
        if pack is None:
            return None
        if not hotfix.install_pack(pack):
            return None
        return pack["res_version"]

    def _show_hotfix_ready_dialog(self, res_version):
        """资源更新安装成功：提示新的资源版本，提供「立即重启 / 稍后」。"""
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(self.t("hotfix_ready_title"), size=16),
            content=self._dialog_content(
                ft.Text(self.t("hotfix_ready_body", version=res_version), size=12,
                        selectable=True)),
            actions=[
                ft.TextButton(self.t("btn_later"),
                              on_click=lambda e: self._close_update_dialog()),
                ft.TextButton(self.t("btn_restart_now"),
                              on_click=lambda e: self._restart_application()),
            ],
        ))

    # ---- 选择下载路径（用户自己挑源，不再由程序闷头选） ----
    def _show_source_dialog(self, release, asset):
        """列出候选下载源让用户自己挑：只显示源站名与时延，末尾附手动更新出口。

        默认选中排在最前面的那个（时延最低的加速源）；「重新测速」重新并行探测一遍。
        """
        self._source_release = release
        self._source_asset = asset
        self._source_testing = False
        self._source_options = updater.download_options(
            asset["url"], self._update_sources, self._mirror_sources())
        self._source_picked = self._source_options[0]["name"] if self._source_options else ""
        self._source_list = ft.Column(spacing=2, tight=True)
        self._render_source_list()
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(self.t("update_pick_source_title"), size=16),
            content=self._dialog_content(self._source_list),
            actions=[
                ft.TextButton(self.t("btn_retest"),
                              on_click=lambda e: self._retest_sources()),
                ft.TextButton(self.t("btn_confirm"),
                              on_click=lambda e: self._confirm_source()),
                ft.TextButton(self.t("btn_cancel"),
                              on_click=lambda e: self._close_update_dialog()),
            ],
        ))

    def _mirror_sources(self):
        """本次检查用到的镜像源（来自更新清单；清单拉不到时是内置兜底）。"""
        return updater.build_sources(self._update_manifest["mirrors"])

    def _release_page(self):
        """GitHub Releases 页面地址（来自更新清单；缺失时为仓库内置地址）。"""
        return self._update_manifest.get("release_page") or UPDATE_RELEASES_URL

    def _manual_rows(self):
        """网盘 + GitHub Release 的跳转行：按清单里的顺序逐个排，末尾固定是 Release。"""
        rows = [self._manual_row(item["name"], item["url"])
                for item in self._update_manifest.get("netdisks") or []]
        rows.append(self._manual_row(self.t("update_release_label"), self._release_page()))
        return rows

    def _render_source_list(self):
        """重建列表：可选的下载源在上，网盘 / GitHub Release 跳转出口在下。"""
        rows = [self._update_source_row(item) for item in self._source_options]
        rows.append(ft.Divider(height=9))
        rows.extend(self._manual_rows())
        self._source_list.controls = rows

    def _update_source_row(self, item):
        """更新弹窗里一个可选的下载源：左源站名、右时延；点一下即选中。

        名字带 `_update_` 前缀是**必须的**：本类另有一个同名的「切换加载源」弹窗行
        `_source_row(item, current, on_pick)`，同名会把后者覆盖掉（Python 后定义者生效），
        表现为打开「切换加载源」就报 `takes 2 positional arguments but 4 were given`。
        """
        picked = item["name"] == self._source_picked
        latency = item["latency"]
        return ft.Container(
            content=ft.Row([
                ft.Text("●" if picked else "○", size=11),
                ft.Text(item["name"], size=12,
                        weight=ft.FontWeight.BOLD if picked else None),
                ft.Container(expand=True),
                ft.Text("—" if latency is None else "%d ms" % latency,
                        size=11, color=ft.Colors.ON_SURFACE_VARIANT),
            ], spacing=8),
            on_click=lambda e, name=item["name"]: self._pick_source(name),
            padding=ft.Padding.symmetric(horizontal=6, vertical=5),
        )

    def _manual_row(self, label, url):
        """手动更新出口：点了直接跳转（没有链接时只作展示，不可点）。"""
        enabled = bool(url)
        return ft.Container(
            content=ft.Row([
                ft.Text(label, size=12,
                        color=None if enabled else ft.Colors.ON_SURFACE_VARIANT),
                ft.Container(expand=True),
                ft.Icon(ft.Icons.OPEN_IN_NEW, size=13,
                        color=ft.Colors.ON_SURFACE_VARIANT),
            ], spacing=8),
            on_click=(lambda e: self._close_update_dialog() or self._open_url(url))
            if enabled else None,
            padding=ft.Padding.symmetric(horizontal=6, vertical=5),
        )

    def _pick_source(self, name):
        """选中某个下载源（只改选中项，不动下载）。"""
        self._source_picked = name
        self._render_source_list()
        self.update()

    def _retest_sources(self):
        """重新并行测一遍所有源的时延并刷新列表。"""
        if self._source_testing:
            return
        self._source_testing = True
        self._source_list.controls = [ft.Text(self.t("update_testing"), size=12)]
        self.update()
        self.page.run_thread(self._retest_worker)

    def _retest_worker(self):
        """后台重测线程：探测完刷新列表；弹窗已被关掉就直接丢弃结果。"""
        try:
            available = updater.probe_sources(self._mirror_sources())
        except Exception:
            available = []
        if self._update_dialog is None:
            return
        self._update_sources = available
        self._source_options = updater.download_options(
            self._source_asset["url"], available, self._mirror_sources())
        names = [item["name"] for item in self._source_options]
        if self._source_picked not in names:
            self._source_picked = names[0] if names else ""
        self._source_testing = False
        self._render_source_list()
        self.update()

    def _confirm_source(self):
        """按用户选定的源开始下载（选中的源失败会自动换后面还没试过的源）。"""
        if not self._source_picked:
            return
        options = updater.prefer_first(self._source_options, self._source_picked)
        self._begin_download(self._source_release, self._source_asset, options)

    # ---- 弹窗 ----
    def _dialog_content(self, *controls):
        """弹窗正文容器：固定宽度 + 最大高度，内容超出时内部滚动。"""
        return ft.Container(
            content=ft.Column(list(controls), spacing=8, tight=True,
                              scroll=ft.ScrollMode.AUTO),
            width=UPDATE_DIALOG_WIDTH,
            height=UPDATE_DIALOG_MAX_HEIGHT,
            alignment=ft.Alignment.TOP_LEFT,
        )

    def _push_dialog(self, dialog):
        """显示更新相关弹窗：先关掉上一个，避免叠加成「点了按钮退不出去」。"""
        if self._update_dialog is not None and self._update_dialog.open:
            try:
                self.page.pop_dialog()
            except Exception:
                pass
        self._update_dialog = dialog
        self.page.show_dialog(dialog)

    def _close_update_dialog(self):
        # 只关「确实还开着」的那个弹窗，避免误关别的窗口
        if self._update_dialog is not None:
            try:
                self.page.pop_dialog()
            except Exception:
                pass
        self._update_dialog = None

    def _hide_download_dialog(self):
        """后台更新：只收起界面，下载继续在后台跑（不中断）。"""
        self._close_update_dialog()
        self.set_status(self.t("status_update_background"), COLOR_IDLE)

    def _stop_download(self):
        """停止更新：中断后台下载并收起弹窗（未下完的临时文件会被清掉）。"""
        self._update_cancelled = True
        self._download_dialog = None
        self._close_update_dialog()
        self.set_status(self.t("status_update_stopped"), COLOR_IDLE)

    def _abort_update_flow(self):
        """用户放弃这次更新（点「取消」）：直接收起弹窗。"""
        self._close_update_dialog()

    def _show_update_dialog(self, release, source):
        """发现新版本：展示版本号，让用户选择取消 / 立即更新。"""
        asset = updater.pick_asset(release["assets"], ".exe")
        body = self.t("update_found_body", current=APP_VERSION, latest=release["version"])
        actions = [
            ft.TextButton(self.t("btn_cancel"),
                          on_click=lambda e: self._abort_update_flow()),
        ]
        if asset is None:
            # 该 Release 没有可用的 exe：直接引导去发布页自行下载
            actions.append(ft.TextButton(
                self.t("btn_open_release"),
                on_click=lambda e: (self._close_update_dialog(),
                                    self._open_url(self._release_page()))))
        else:
            # 「立即更新」不再直接开下：先把候选源（含时延）列出来让用户自己挑
            actions.append(ft.TextButton(
                self.t("btn_update_now"),
                on_click=lambda e: self._show_source_dialog(release, asset)))
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(self.t("update_found_title"), size=16),
            content=self._dialog_content(ft.Text(body, size=12, selectable=True)),
            actions=actions,
        ))

    def _show_message_dialog(self, title, body, extra_action=None):
        """通用提示弹窗（限宽限高 + 内容可滚动 + 关闭按钮）。

        `extra_action` 用于补一个额外出口，例如「打开发布页」手动下载
        （所有更新源都跑不通时用）。
        """
        actions = []
        if extra_action is not None:
            actions.append(extra_action)
        actions.append(ft.TextButton(self.t("btn_close"),
                                     on_click=lambda e: self._close_update_dialog()))
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(title, size=16),
            content=self._dialog_content(ft.Text(body, size=12, selectable=True)),
            actions=actions,
        ))

    def _show_no_source_dialog(self):
        """所有更新源都不可用：引导去网盘 / GitHub Release 自行下载（可关闭）。"""
        self._push_dialog(ft.AlertDialog(
            title=ft.Text(self.t("update_no_source_title"), size=16),
            content=self._dialog_content(
                ft.Text(self.t("update_no_source_body"), size=12, selectable=True),
                ft.Divider(height=9),
                *self._manual_rows()),
            actions=[
                ft.TextButton(self.t("btn_close"),
                              on_click=lambda e: self._close_update_dialog()),
            ],
        ))

    # ---- 下载与安装 ----
    def _begin_download(self, release, asset, options):
        """用户选好下载源：关掉选择弹窗，开进度弹窗并在后台下载。"""
        self._close_update_dialog()
        self._update_busy = True
        self._update_cancelled = False
        self.page.run_thread(self._download_worker, release, asset, options)

    def _download_worker(self, release, asset, options):
        """后台线程：按选定的源顺序下载，进度写进弹窗里的进度条。

        `options` 已把用户选中的源排在最前，它失败会自动换后面还没试过的源。
        """
        bar = ft.ProgressBar(value=0, width=UPDATE_DIALOG_WIDTH - 40)
        text = ft.Text(self.t("update_progress_text", done="0 B", total="?"),
                       size=11, color=ft.Colors.ON_SURFACE_VARIANT)
        body = ft.Text(self.t("update_progress_body", source=options[0]["name"],
                              version=release["version"]), size=12, selectable=True)
        dialog = ft.AlertDialog(
            title=ft.Text(self.t("update_progress_title"), size=16),
            content=self._dialog_content(
                body, bar, text,
                ft.Text(self.t("update_restart_hint"), size=11,
                        color=ft.Colors.ON_SURFACE_VARIANT, selectable=True)),
            # 两个出口：停止更新 = 中断下载；后台更新 = 收起界面、下载照跑
            actions=[
                ft.TextButton(self.t("btn_stop_update"),
                              on_click=lambda e: self._stop_download()),
                ft.TextButton(self.t("btn_background_update"),
                              on_click=lambda e: self._hide_download_dialog()),
            ],
        )
        self._download_dialog = dialog
        self._push_dialog(dialog)
        self._update_progress_tick = 0.0
        dest = os.path.join(
            conf_mod.app_dir(),
            "%s-v%s.exe%s" % (ARTIFACT_PREFIX, release["version"], UPDATE_TEMP_SUFFIX))
        try:
            used = updater.download_from(options, dest,
                                         on_progress=self._progress_cb(bar, text),
                                         should_cancel=lambda: self._update_cancelled)
            body.value = self.t("update_progress_body", source=used,
                                version=release["version"])
            self.update()
        except updater.UpdateCancelled:
            # 用户点了「停止更新」：弹窗已被 _stop_download 收起，这里静默退出
            self._update_busy = False
            self._download_dialog = None
            return
        except Exception as exc:
            self._download_dialog = None
            self._close_update_dialog()
            # 加速源与官方原址都跑不通：给一个「打开发布页」的出口，让用户手动更新
            self._show_message_dialog(
                self.t("update_failed_title"),
                self.t("update_failed_body", error=exc),
                extra_action=ft.TextButton(
                    self.t("btn_open_release"),
                    on_click=lambda e: (self._close_update_dialog(),
                                        self._open_url(self._release_page()))))
            self._update_busy = False
            return
        self._update_busy = False
        self._download_dialog = None
        self._close_update_dialog()
        if not getattr(sys, "frozen", False):
            # 源码运行（开发 / 测试）没有可替换的 exe，只提示下载位置
            self._show_message_dialog(self.t("update_ready_title"),
                                      self.t("update_dev_body", path=dest))
            return
        self._apply_update(dest, release["version"])

    def _progress_cb(self, bar, text):
        """进度回调：按最小间隔节流刷新（下载在线程里，刷新走 page.update）。"""
        def on_progress(done, total):
            now = time.monotonic()
            if (total and done < total
                    and now - self._update_progress_tick < UPDATE_PROGRESS_INTERVAL):
                return
            self._update_progress_tick = now
            bar.value = (done / total) if total else None
            text.value = self.t("update_progress_text", done=_human_size(done),
                                total=_human_size(total) if total else "?")
            self.update()
        return on_progress

    def _apply_update(self, downloaded, version):
        """无感更新：把运行中的自己改名让位 → 新版放回原名 → 拉起新版 → 退出本进程。

        **不需要任何外部脚本**。Windows 不允许删除 / 覆盖正在运行的 exe，但**允许给它改名**
        （实测：改名 OK、腾出原名后写入新文件 OK、进程退出后删 `.old` OK），所以整条替换
        用普通文件操作就能走完，不再依赖 `cmd /c` 起的那个脚本、也不必等 PID 消失。
        任一步失败都会把名字改回去继续用旧版，并落一个脚本兜底。
        """
        exe = os.path.abspath(sys.executable)
        aside = exe + UPDATE_OLD_SUFFIX
        staged = os.path.join(conf_mod.app_dir(), UPDATE_STAGED_NAME)
        try:
            # 1) 新版先完整落到暂存名（跨盘 / 权限 / 空间问题都在这里暴露）
            shutil.copyfile(downloaded, staged)
            if os.path.getsize(staged) != os.path.getsize(downloaded):
                raise OSError("新版文件写入不完整")
            if os.path.exists(aside):
                os.remove(aside)              # 上次的残留（一般已在启动时清掉）
            # 2) 旧 exe 改名让位（正在运行也可以改名）
            os.rename(exe, aside)
            try:
                # 3) 原名已空出来，把新版放回去
                shutil.copyfile(staged, exe)
            except Exception:
                os.rename(aside, exe)         # 回滚：名字还回去，继续用旧版
                raise
            os.remove(staged)
        except Exception as exc:      # noqa: BLE001  替换不成也不能把用户丢在半路
            self._write_update_script(downloaded, version, exc)
            return
        self.queue.shutdown()
        if not _launch_detached(exe):
            # 新版已经就位，只是没能自动拉起：提示用户手动打开，别静默关掉程序
            self._show_message_dialog(
                self.t("update_failed_title"),
                self.t("update_relaunch_failed", path=exe))
            return
        self._destroy_window()
        # 新版启动要一两秒，这段时间本进程已经结束，不会两个实例抢配置
        threading.Timer(UPDATE_EXIT_DELAY, lambda: os._exit(0)).start()

    def _write_update_script(self, downloaded, version, error):
        """自我替换失败时的兜底：落一个替换脚本，请用户双击运行完成更新。"""
        target = os.path.join(conf_mod.app_dir(), "%s-v%s.exe" % (ARTIFACT_PREFIX, version))
        script = os.path.join(conf_mod.app_dir(), "update.bat")
        try:
            # 先把内容拼好再开文件：格式化出错要立刻报出来，而不是留下一个空脚本
            text = _UPDATE_BAT % {
                "pid": os.getpid(),
                "new": downloaded,
                "target": target,
                "old": os.path.abspath(sys.executable),
            }
            # 批处理必须用 CRLF 换行（LF 会让 goto / 标签失效），统一后再以 ANSI 写盘
            text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
            with open(script, "wb") as handle:
                handle.write(text.encode("mbcs", "replace"))
        except Exception as exc:      # noqa: BLE001  连脚本都写不出：如实告诉用户
            self._show_message_dialog(self.t("update_failed_title"),
                                      self.t("update_failed_body", error=exc))
            return
        self._show_message_dialog(
            self.t("update_failed_title"),
            self.t("update_script_body", path=script, error=error))

    @staticmethod
    def _open_url(url):
        """用系统默认浏览器打开链接（失败静默，不影响界面）。"""
        try:
            webbrowser.open(url)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 热更补丁 / 公告
    # ------------------------------------------------------------------
    def _maybe_hotfix_error(self):
        """热更补丁加载失败：build 完成后立刻弹**模态**窗，只给「重试 / 清除补丁」两个动作。

        两个动作都会在完成后重启应用 —— 绝不带着半加载状态继续使用。
        失败累计达到 [HOTFIX_CLEAR_HINT_COUNT] 次时，把「清除补丁」作为主按钮并给出提示。
        """
        status, message = self._hotfix_status
        if status != "error":
            return
        count = hotfix.failure_count()
        prefer_clear = count >= HOTFIX_CLEAR_HINT_COUNT
        body = self.t("hotfix_failed_body", error=message)
        if prefer_clear:
            body = body + "\n" + self.t("hotfix_failed_hint")

        retry = ft.TextButton(self.t("btn_hotfix_retry"),
                              on_click=lambda e: self._restart_application())
        if prefer_clear:
            clear = ft.FilledButton(self.t("btn_hotfix_clear"),
                                    on_click=lambda e: self.clear_hotfix())
            actions = [retry, clear]
        else:
            clear = ft.TextButton(self.t("btn_hotfix_clear"),
                                  on_click=lambda e: self.clear_hotfix())
            actions = [retry, clear]
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(self.t("hotfix_failed_title"), size=16),
            content=self._dialog_content(ft.Text(body, size=12, selectable=True)),
            actions=actions,
        )
        self.page.show_dialog(dialog)

    def clear_hotfix(self):
        """清除已安装的热更补丁并重启应用（设置页按钮与补丁失败弹窗共用）。"""
        try:
            hotfix.clear()
        except Exception:          # noqa: BLE001  清除失败也照常重启，避免半加载残留
            pass
        self._restart_application()

    def _restart_application(self):
        """重启应用：先拉起新进程，再关闭当前窗口并退出（复用更新流程的套路）。

        源码运行时用「解释器 + app.py」重新拉起；打包后直接拉起自身 exe。
        """
        self.queue.shutdown()
        exe = os.path.abspath(sys.executable)
        if getattr(sys, "frozen", False):
            _launch_detached(exe)
        else:
            script = os.path.join(conf_mod.app_dir(), "app.py")
            if os.path.isfile(script):
                try:
                    subprocess.Popen(
                        [exe, script], cwd=os.path.dirname(script),
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                        close_fds=True)
                except OSError:
                    pass
        self._destroy_window()
        # 新进程启动要一两秒，这段时间本进程已退出，不会两个实例抢配置；
        # 万一没拉起来也照常退出，避免带着半加载状态继续用（用户可手动重开）
        threading.Timer(UPDATE_EXIT_DELAY, lambda: os._exit(0)).start()

    def _maybe_notice(self):
        """启动后按 [NOTICE_DELAY] 延迟拉一次公告（静默失败，不需要任何设置开关）。"""
        timer = threading.Timer(NOTICE_DELAY, self._notice_tick)
        timer.daemon = True
        timer.start()

    def _notice_tick(self):
        """公告拉取入口：交给 Flet 的后台线程执行（不阻塞界面）。"""
        try:
            self.page.run_thread(self._notice_worker)
        except Exception:          # noqa: BLE001  界面已关等情况静默
            pass

    def _notice_worker(self):
        """后台线程：拉公告，命中且未被静音才弹窗；任何异常都不打扰用户。"""
        try:
            notice = notice_mod.fetch()
        except Exception:          # noqa: BLE001
            return
        if not notice:
            return
        try:
            if not notice_mod.should_show(notice):
                return
        except Exception:          # noqa: BLE001
            return
        self._show_notice_dialog(notice)

    def _show_notice_dialog(self, notice):
        """公告弹窗：正文可滚动，左下角复选框、右下角「确定」。"""
        title = str(notice.get("title") or "").strip() or self.t("notice_title_default")
        body = notice_mod.pick_content(notice, self.i18n.language)
        mute = ft.Checkbox(label=self.t("notice_mute_checkbox"), value=False)

        controls = [ft.Text(body, size=12, selectable=True)]
        link = str(notice.get("link") or "").strip()
        if link:
            controls.append(ft.TextButton(self.t("btn_notice_view"), url=link))

        def on_ok(e):
            if mute.value:
                notice_mod.save_muted(notice)
            self.page.pop_dialog()

        dialog = ft.AlertDialog(
            title=ft.Text(title, size=16),
            content=self._dialog_content(*controls),
            actions=[mute, ft.TextButton(self.t("btn_notice_ok"), on_click=on_ok)],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        )
        self.page.show_dialog(dialog)

    # ------------------------------------------------------------------
    # 关窗
    # ------------------------------------------------------------------
    def _on_window_event(self, e):
        """关窗事件：队列有活动任务时先落盘并询问，避免悄悄丢掉进度。"""
        if getattr(e, "type", None) != ft.WindowEventType.CLOSE:
            return
        count = self.queue.unfinished_count()
        if not count:
            self.queue.shutdown()
            self._destroy_window()
            return
        dialog = ft.AlertDialog(
            title=ft.Text(self.t("exit_confirm_title")),
            content=ft.Text(self.t("exit_confirm_body", count=count), size=12,
                            selectable=True),
            actions=[
                ft.TextButton(self.t("btn_cancel"),
                              on_click=lambda e: self.page.pop_dialog()),
                ft.TextButton(self.t("btn_exit_keep"),
                              on_click=lambda e: self._exit_keep_queue()),
            ],
        )
        self.page.show_dialog(dialog)

    def _exit_keep_queue(self):
        """确认退出：先落盘再关窗，未完成任务下次启动可继续。"""
        self.page.pop_dialog()
        self.queue.shutdown()
        self._destroy_window()

    def _destroy_window(self):
        self.page.run_task(self._close_window)

    async def _close_window(self):
        try:
            await self.page.window.destroy()
        except Exception:
            pass
