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
"""全局常量：应用元信息、窗口尺寸、状态颜色、路由、界面字体。
"""

APP_NAME = "Clovera"
ARTIFACT_PREFIX = "Clovera-Windows"
APP_VERSION = "2.4.4-fix.1"

# 项目信息（帮助页展示用）
APP_AUTHOR = "WisadelZ"
PROJECT_URL = "https://github.com/WisadelZ/Clovera-Windows"
ISSUES_URL = PROJECT_URL + "/issues"
LICENSE_NAME = "GPL-3.0-or-later"
LICENSE_URL = "https://www.gnu.org/licenses/gpl-3.0.html"

# 软件更新：GitHub Release 仓库与发布页（仅作兜底，正常以更新清单为准）
UPDATE_REPO = "WisadelZ/Clovera-Windows"
UPDATE_RELEASES_URL = PROJECT_URL + "/releases"
# 更新清单（私有域名上的 update.json）：镜像加速节点、网盘链接、各平台 Release 页
# 结构、字段规则与拼接方式见仓库外层的《UPDATE-JSON.md》
UPDATE_MANIFEST_URL = "https://getproxy.wisadelz.cn/update.json"

# 热更补丁清单（hotfix.json）：按平台 / 软件版本区间分发运行时补丁
# 结构：{"schema_version":1,"packs":[{"pack_id","platform","app_min","app_max","res_version","file","url","sha256","note"}]}
HOTFIX_MANIFEST_URL = "https://getproxy.wisadelz.cn/hotfix.json"

# 服务端公告（notice.json）：启动后静默拉取，按需弹窗
NOTICE_URL = "https://getproxy.wisadelz.cn/notice.json"

# 内置基线资源版本：没有任何热更补丁时对外汇报的资源版本号
RES_VERSION_BASE = 1

# 默认窗口尺寸
WINDOW_WIDTH = 660
WINDOW_HEIGHT = 700
WINDOW_MIN_WIDTH = 540
WINDOW_MIN_HEIGHT = 520

# 状态颜色
COLOR_OK = "#27ae60"
COLOR_ERR = "#c0392b"
COLOR_IDLE = "#666666"

# 路由：首页固定为探索页，下载页与任务中心都是二级页，由首页顶栏 / 下载页进入
ROUTE_MAIN = "/"
ROUTE_DOWNLOAD = "/download"
ROUTE_TASKS = "/tasks"
ROUTE_ACCOUNT = "/account"
ROUTE_FAVORITE = "/favorite"
ROUTE_SETTINGS = "/settings"
ROUTE_EXPLORER = "/explorer"
ROUTE_ALBUM = "/album"

# 界面字体：微软雅黑 UI（Windows 10/11 自带），保证中英文混排字重均匀
UI_FONT_FAMILY = "Microsoft YaHei UI"

# 左上角导航按钮组（返回上一级 + 直接回主页）的 leading 宽度：容纳两个图标按钮
APPBAR_LEADING_WIDTH = 100
