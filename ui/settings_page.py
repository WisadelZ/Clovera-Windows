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
"""设置页：配置管理（导入 / 导出）、外观设置、语言设置、账号设置与「关于」。

外观、语言与账号设置均即时生效；语言切换会触发整棵视图树重建，
因此所有界面文本都必须通过 :meth:`AppUI.t` 获取。

「关于」（版本 / 作者 / 项目地址 / 分发协议 / 免责声明 / Issue 入口）与安卓端一致，
直接并入本页底部，不再单独做一个帮助页。
"""

import flet as ft

from core import hotfix
from core.config import conf_path
from core.constants import (APP_AUTHOR, APP_NAME, APP_VERSION, APPBAR_LEADING_WIDTH,
                            COLOR_OK, ISSUES_URL, LICENSE_NAME, LICENSE_URL,
                            PROJECT_URL, ROUTE_SETTINGS)
from utils.i18n import LANGUAGE_NAMES, LANGUAGES


class SettingsPage:
    def __init__(self, app):
        self.app = app

    def t(self, key, **kwargs):
        return self.app.t(key, **kwargs)

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------
    def build_view(self):
        app = self.app
        t = self.t

        self.status_text = ft.Text(app.status_text_value, size=12, color=app.status_color)

        # ---- 配置管理 ----
        config_section = self._section(
            t("section_config"), t("desc_config"),
            ft.Column([
                ft.Row([
                    ft.Button(t("btn_export_conf"), on_click=self._on_export),
                    ft.Button(t("btn_import_conf"), on_click=self._on_import),
                ], spacing=12),
                ft.Text(t("label_conf_path", path=conf_path()), size=11,
                        color=ft.Colors.ON_SURFACE_VARIANT, selectable=True),
            ], spacing=12),
        )

        # ---- 外观设置 ----
        self.theme_group = ft.RadioGroup(
            value=self._current_theme_mode(),
            on_change=self._on_theme_change,
            content=ft.Row([
                ft.Radio(value="light", label=t("theme_light")),
                ft.Radio(value="dark", label=t("theme_dark")),
                ft.Radio(value="system", label=t("theme_system")),
            ], spacing=8, wrap=True),
        )
        appearance_section = self._section(
            t("section_appearance"), t("desc_appearance"), self.theme_group)

        # ---- 语言设置 ----
        self.lang_group = ft.RadioGroup(
            value=app.i18n.language,
            on_change=self._on_language_change,
            content=ft.Row([
                ft.Radio(value=lang, label=LANGUAGE_NAMES[lang]) for lang in LANGUAGES
            ], spacing=8, wrap=True),
        )
        language_section = self._section(
            t("section_language"), t("desc_language"), self.lang_group)

        # ---- 账号设置 ----
        self.auto_login_switch = ft.Switch(
            label=t("switch_auto_login"),
            value=bool(app.conf["app"].get("auto_login", False)),
            on_change=self._on_auto_login_change)
        account_section = self._section(
            t("section_account"), t("desc_account"), self.auto_login_switch)

        # ---- 浏览设置 ----
        self.preview_switch = ft.Switch(
            label=t("switch_preview_pages"),
            value=bool(app.conf["app"].get("preview_pages", True)),
            on_change=self._on_preview_pages_change)
        browse_section = self._section(
            t("section_browse"), t("desc_browse"), self.preview_switch)

        # ---- 软件更新 ----
        self.channel_group = ft.RadioGroup(
            value=self._current_channel(),
            on_change=self._on_channel_change,
            content=ft.Row([
                ft.Radio(value="stable", label=t("update_channel_stable")),
                ft.Radio(value="beta", label=t("update_channel_beta")),
            ], spacing=8, wrap=True),
        )
        self.auto_update_switch = ft.Switch(
            label=t("switch_auto_update"),
            value=bool(app.conf["app"].get("auto_update", False)),
            on_change=self._on_auto_update_change)
        update_section = self._section(
            t("section_update"), t("desc_update"),
            ft.Column([
                ft.Text(t("label_update_channel"), size=12,
                        color=ft.Colors.ON_SURFACE_VARIANT),
                self.channel_group,
                ft.Row([
                    ft.Button(t("btn_check_update"), icon=ft.Icons.SYSTEM_UPDATE_ALT,
                              on_click=self._on_check_update),
                    self.auto_update_switch,
                ], spacing=12, wrap=True),
            ], spacing=10),
        )

        # ---- 缓存管理 ----
        cache_section = self._section(
            t("section_cache"), t("desc_cache"),
            ft.Row([
                ft.Button(t("btn_clear_cache"), icon=ft.Icons.DELETE_SWEEP,
                          on_click=self._on_clear_cache),
                ft.Button(t("btn_clear_hotfix"), icon=ft.Icons.RESTORE,
                          on_click=self._on_clear_hotfix),
            ], spacing=12, wrap=True),
        )

        content = ft.Column([
            config_section,
            appearance_section,
            language_section,
            account_section,
            browse_section,
            cache_section,
            update_section,
            self._about_section(),
            self.status_text,
        ], spacing=14, scroll=ft.ScrollMode.AUTO, expand=True)

        view = ft.View(
            route=ROUTE_SETTINGS,
            appbar=ft.AppBar(
                title=ft.Text(t("settings_title")),
                leading=app.nav_leading(),
                leading_width=APPBAR_LEADING_WIDTH,
                actions=[app.source_button()],
            ),
            controls=[content],
            padding=12,
        )
        app.bind_status(self.status_text)
        return view

    @staticmethod
    def _section(title, description, body):
        return ft.Container(
            content=ft.Column([
                ft.Text(title, size=15, weight=ft.FontWeight.BOLD),
                ft.Text(description, size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                body,
            ], spacing=10),
            border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
            border_radius=8,
            padding=14,
        )

    def _about_section(self):
        """「关于」：版本 / 作者 / 项目地址 / 分发协议 + 免责声明 + Issue 入口。

        与安卓端设置页底部一致：内容直接排在设置页里，不再单独做一个帮助页。
        """
        t = self.t
        about_card = self._card(ft.Column([
            self._about_row(t("help_version"), self._about_value(
                "%s v%s" % (APP_NAME, APP_VERSION))),
            self._about_row(t("help_res_version"),
                            self._about_value(str(hotfix.res_version()))),
            self._about_row(t("help_author"), self._about_value(APP_AUTHOR)),
            self._about_row(t("help_project"), self._about_link(PROJECT_URL)),
            self._about_row(t("help_license"), self._about_link(LICENSE_URL, LICENSE_NAME)),
        ], spacing=10))

        disclaimer_card = self._card(ft.Column([
            ft.Text(t("help_disclaimer_title"), size=15, weight=ft.FontWeight.BOLD),
            ft.Text(t("help_disclaimer", license=LICENSE_NAME), size=12,
                    color=ft.Colors.ON_SURFACE_VARIANT, selectable=True),
        ], spacing=10))

        # 仅提供跳转链接，软件内不提供直接反馈途径
        issue_card = self._card(ft.Column([
            ft.Text(t("help_issue_hint"), size=12),
            ft.Button(t("help_issue_link"), icon=ft.Icons.OPEN_IN_NEW, url=ISSUES_URL),
            self._about_link(ISSUES_URL),
        ], spacing=10))

        return ft.Column([
            ft.Text(t("about_title"), size=15, weight=ft.FontWeight.BOLD),
            about_card, disclaimer_card, issue_card,
        ], spacing=14)

    @staticmethod
    def _card(body):
        return ft.Container(
            content=body,
            border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
            border_radius=8,
            padding=14,
        )

    @staticmethod
    def _about_row(label, value):
        return ft.Row([
            ft.Text(label, size=12, width=72, color=ft.Colors.ON_SURFACE_VARIANT),
            value,
        ], spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.START)

    @staticmethod
    def _about_value(text):
        return ft.Text(text, size=12, selectable=True)

    @staticmethod
    def _about_link(url, text=None):
        """可点击的外链文本。"""
        return ft.Text(
            size=12,
            selectable=True,
            spans=[ft.TextSpan(
                text or url, url=url,
                style=ft.TextStyle(color=ft.Colors.PRIMARY,
                                   decoration=ft.TextDecoration.UNDERLINE))])

    def _current_theme_mode(self):
        mode = str(self.app.conf["app"].get("theme_mode") or "dark").lower()
        return mode if mode in ("light", "dark", "system") else "dark"

    def _current_channel(self):
        channel = str(self.app.conf["app"].get("update_channel") or "stable").lower()
        return channel if channel in ("stable", "beta") else "stable"

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------
    async def _on_export(self, e):
        await self.app.export_conf()

    async def _on_import(self, e):
        await self.app.import_conf()

    def _on_theme_change(self, e):
        mode = self.theme_group.value
        if mode:
            self.app.apply_theme(mode)

    def _on_language_change(self, e):
        language = self.lang_group.value
        if language and language != self.app.i18n.language:
            self.app.apply_language(language)

    def _on_clear_cache(self, e):
        """清除运行期间产生的内存缓存（不退出登录、不影响配置与下载任务）。"""
        self.app.clear_cache()

    def _on_clear_hotfix(self, e):
        """清除热更补丁：先确认，确认后清除补丁并强制重启应用。"""
        page = self.app.page

        def confirm(ev):
            page.pop_dialog()
            self.app.clear_hotfix()

        page.show_dialog(ft.AlertDialog(
            title=ft.Text(self.t("hotfix_clear_confirm_title")),
            content=ft.Text(self.t("hotfix_clear_confirm_body"), size=12, selectable=True),
            actions=[
                ft.TextButton(self.t("btn_cancel"),
                              on_click=lambda ev: page.pop_dialog()),
                ft.TextButton(self.t("btn_confirm"), on_click=confirm),
            ],
        ))

    def _on_auto_login_change(self, e):
        """自动登录开关：立即写盘，下次启动生效。"""
        enabled = bool(self.auto_login_switch.value)
        self.app.conf["app"]["auto_login"] = enabled
        self.app.flush_conf()
        self.app.set_status(
            self.t("status_auto_login_on" if enabled else "status_auto_login_off"),
            COLOR_OK)

    # ---- 浏览设置 ----

    def _on_preview_pages_change(self, e):
        """预览前五页开关：立即写盘，下次进详情页生效。"""
        enabled = bool(self.preview_switch.value)
        self.app.conf["app"]["preview_pages"] = enabled
        self.app.flush_conf()
        self.app.set_status(
            self.t("status_preview_on" if enabled else "status_preview_off"), COLOR_OK)

    # ---- 软件更新 ----

    def _on_check_update(self, e):
        """手动检查更新：探测更新源、查询最新 Release，有新版则弹窗询问。"""
        self.app.check_update()

    def _on_channel_change(self, e):
        """更新通道（稳定版 / 公测版）：长期设置，立即写盘。"""
        channel = self.channel_group.value
        if channel not in ("stable", "beta"):
            return
        self.app.conf["app"]["update_channel"] = channel
        self.app.flush_conf()
        label_key = "update_channel_stable" if channel == "stable" else "update_channel_beta"
        self.app.set_status(
            self.t("status_update_channel_saved", channel=self.t(label_key)), COLOR_OK)

    def _on_auto_update_change(self, e):
        """自动更新开关：立即写盘，下次启动时先静默检查。"""
        enabled = bool(self.auto_update_switch.value)
        self.app.conf["app"]["auto_update"] = enabled
        self.app.flush_conf()
        self.app.set_status(
            self.t("status_auto_update_on" if enabled else "status_auto_update_off"),
            COLOR_OK)
