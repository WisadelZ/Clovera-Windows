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
"""软件更新：更新源探测、版本比较、Release 查询与下载。

只依赖 `requests`，不引入任何 UI 框架，可单独测试。

**下载链接来自更新清单**（OSS 上的 `update.json`，见 [fetch_manifest]）：清单里给出
「镜像加速前缀」与「网盘 / Release 跳转链接」，端上运行时拉取解析，因此增删节点、
换网盘链接都**不需要重新发版**（结构与字段规则见仓库外层的《UPDATE-JSON.md》）。

- **查询源**（带 `api`）：能查 Release 列表 / 最新版本，只有 GitHub 官方；
- **下载加速源**（带 `prefix`）：给 Release 里的文件加速，用法是把原始 GitHub 地址
  直接拼在代理地址后面（``https://gh-proxy.com/https://github.com/...``）。

「有没有新版本」仍由 GitHub API 判定；清单只负责**怎么下载**。

检查更新时**并行**探测各源时延（`probe_sources`）；拿到 Release 后由界面把候选下载地址
连同时延一起列出来让用户自己选（`download_options`）。下载时用户选中的源排在最前，
它失败再依次换后面的源（`download_from`），最后还有 GitHub 原址兜底。

排序遵循「**加速源优先**」：加速源按探测时延升序排在前面，GitHub 官方原址固定排最后。

注意：探测接口只用来排序，**不代表查询一定失败** —— 开了代理 / VPN 时首包往往较慢，
一次探测超时很常见，因此查询会按「探测通过的源 → 官方 API 兜底」逐个真试一次。
"""

import os
import re
import ssl
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter

from core.constants import UPDATE_MANIFEST_URL, UPDATE_RELEASES_URL, UPDATE_REPO

# 更新通道：稳定版取 GitHub 的 latest（不含预发布），公测版取最新一条（含预发布）
CHANNEL_STABLE = "stable"
CHANNEL_BETA = "beta"
CHANNELS = (CHANNEL_STABLE, CHANNEL_BETA)

# 清单里本端的平台键（安卓端对应 "android"；两端清单文件是同一份）
MANIFEST_PLATFORM = "windows"

# 官方查询源（也是下载的第一个候选地址）
OFFICIAL_SOURCE = {
    "name": "GitHub",
    "api": "https://api.github.com",
    "probe": "https://api.github.com/",
}

# 内置兜底镜像：拉不到清单时用它，保证私有域名挂了也还能加速下载。
# 正常情况以清单里的 mirrors 为准（增删节点改清单即可，无需发版）。
DEFAULT_MIRRORS = (
    {"name": "gh-proxy.com", "prefix": "https://gh-proxy.com/"},
    {"name": "ghfile.geekertao.top", "prefix": "https://ghfile.geekertao.top/"},
    {"name": "ghproxy.homeboyc.cn", "prefix": "https://ghproxy.homeboyc.cn/"},
    {"name": "ghproxy.net", "prefix": "https://ghproxy.net/"},
)

# 探测超时（秒）：超过即视为该源不可用。
# 定 8 秒而不是更短：走代理 / VPN 时首个请求要算上代理握手与 DNS，
# 3 秒会把「其实能用、只是首包慢」的源误判成不可用（实测踩过）。
PROBE_TIMEOUT = 8.0
# 拉取 Release / 下载的超时（秒）
REQUEST_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 30
# GitHub 要求带 User-Agent，否则直接 403
_HEADERS = {"User-Agent": "clovera-windows-updater", "Accept": "application/vnd.github+json"}


class UpdateCancelled(Exception):
    """用户主动停止了更新下载。"""


class _SystemCertAdapter(HTTPAdapter):
    """让 HTTPS 走**系统证书存储**，而不是 requests 默认的 certifi。

    原因：企业代理 / 安全软件常会往系统证书存储里装自己的根证书，浏览器信任它、
    certifi 不信任它 —— 结果就是「浏览器能打开 GitHub，程序却报
    CERTIFICATE_VERIFY_FAILED」，更新源被误判成不可用。
    """

    def __init__(self, ssl_context, **kwargs):
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)


_SESSION = None


def _session():
    """更新专用会话（系统证书 + 固定 UA），懒加载并复用连接池。"""
    global _SESSION
    if _SESSION is None:
        context = ssl.create_default_context()
        try:
            context.load_default_certs()
        except Exception:
            pass
        session = requests.Session()
        session.mount("https://", _SystemCertAdapter(context))
        session.headers.update(_HEADERS)
        _SESSION = session
    return _SESSION


def parse_version(text):
    """把 `v2.4.4` / `2.4.4-android.beta.2` 之类解析成可比较的数字元组。"""
    if not text:
        return ()
    numbers = re.findall(r"\d+", str(text))
    return tuple(int(n) for n in numbers[:4]) if numbers else ()


def is_newer(latest, current):
    """latest 是否比 current 新（按数字段逐个比较）。"""
    return parse_version(latest) > parse_version(current)


# ------------------------------------------------------------------
# 更新清单（OSS 上的 update.json）
# ------------------------------------------------------------------

def build_sources(mirrors):
    """把清单里的镜像转成「可探测、可拼接」的源列表（官方 GitHub 固定排最后）。

    列表里每项含 `name` / `prefix` / `probe`；镜像源的 `probe` 就是它的前缀根地址。
    """
    sources = [dict(OFFICIAL_SOURCE)]
    for item in mirrors or ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prefix = str(item.get("prefix") or "").strip()
        if name and prefix:
            sources.append({"name": name, "prefix": prefix, "probe": prefix})
    return tuple(sources)


def default_manifest():
    """拉不到清单时的内置兜底：用内置镜像，网盘为空，Release 页用仓库内置地址。"""
    return {
        "mirrors": [dict(item) for item in DEFAULT_MIRRORS],
        "release_page": UPDATE_RELEASES_URL,
        "netdisks": [],
    }


def parse_manifest(data, platform=MANIFEST_PLATFORM):
    """把清单 JSON 解析成本端要用的部分；结构不合法时抛异常（由 [fetch_manifest] 兜）。

    返回 ``{"mirrors": [{"name","prefix"}], "release_page": str, "netdisks": [{"name","url"}]}``。
    字段规则见仓库外层的《UPDATE-JSON.md》。
    """
    if not isinstance(data, dict):
        raise ValueError("update.json 顶层必须是对象")

    mirrors = []
    for item in data.get("mirrors") or ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prefix = str(item.get("prefix") or "").strip()
        if name and prefix:
            mirrors.append({"name": name, "prefix": prefix})

    section = (data.get("platforms") or {}).get(platform) or {}
    netdisks = []
    for item in section.get("netdisks") or ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if name and url:
            netdisks.append({"name": name, "url": url})

    release_page = str(section.get("release_page") or "").strip() or UPDATE_RELEASES_URL
    return {"mirrors": mirrors, "release_page": release_page, "netdisks": netdisks}


def fetch_manifest(timeout=REQUEST_TIMEOUT):
    """拉取并解析 OSS 上的 update.json；任何失败都返回 None（调用方改用内置兜底）。"""
    try:
        resp = _session().get(UPDATE_MANIFEST_URL, timeout=timeout)
        resp.raise_for_status()
        return parse_manifest(resp.json())
    except Exception:          # noqa: BLE001  网络 / 解析失败都退回内置兜底
        return None


def probe_source(source, timeout=PROBE_TIMEOUT):
    """探测单个源，返回 (是否可用, 时延秒)。

    加速源只要**连得上**就算可用（它们的根路径未必返回 200，回 404 也说明服务是活的）；
    查询源则要求接口真的可用（4xx / 5xx 都算不可用）。
    """
    start = time.monotonic()
    try:
        resp = _session().get(source["probe"], timeout=timeout)
    except requests.RequestException:
        return False, None
    if source.get("api") and resp.status_code >= 400:
        return False, None
    return True, time.monotonic() - start


def probe_sources(sources=None, timeout=PROBE_TIMEOUT):
    """**并行**探测给定更新源，按时延升序返回可用源（每项为 (source, latency)）。

    `sources` 不传时用内置兜底镜像（见 [default_manifest]）；正常由界面传入清单里的源。

    必须并行：任一源不通都要等满超时（8 秒），5 个源串行最坏能拖到 40 秒，
    界面就会长时间卡在「正在检查 / 正在测速」（用户实测抱怨过）。
    并行后总耗时约等于最慢的那一个。
    """
    if sources is None:
        sources = build_sources(DEFAULT_MIRRORS)
    sources = tuple(sources)
    if not sources:
        return []
    pool = ThreadPoolExecutor(max_workers=len(sources))
    available = []
    try:
        futures = {pool.submit(probe_source, source, timeout): source
                   for source in sources}
        for future in as_completed(futures):
            source = futures[future]
            try:
                ok, latency = future.result()
            except Exception:
                continue
            if ok:
                available.append((source, latency))
    finally:
        pool.shutdown(wait=False)
    available.sort(key=lambda item: item[1])
    return available


def api_candidates(available=None, timeout=PROBE_TIMEOUT):
    """可用于「查询 Release」的源，按探测时延排序；官方 API 永远兜底在最后。

    探测失败不等于查询失败（代理 / VPN 的首包慢、瞬时抖动都会误判），所以哪怕
    一个源都没探测通过，也把官方 API 带上真试一次。
    """
    if available is None:
        available = probe_sources(timeout=timeout)
    candidates = [source for source, _ in available if source.get("api")]
    if OFFICIAL_SOURCE not in candidates:
        candidates.append(OFFICIAL_SOURCE)
    return candidates


def download_options(asset_url, available=None, sources=None, timeout=PROBE_TIMEOUT):
    """列出可选的下载地址：**加速源在前，GitHub 原址最后兜底**。

    每项为 ``{"name", "url", "latency"}``，`latency` 是探测到的时延（毫秒，没测到为 None）——
    界面只展示源站名与时延，不展示拼接后的完整地址。

    加速源的拼接方式就是「前缀 + 原始 GitHub 地址」，例如
    ``https://gh-proxy.com/https://github.com/...``。
    国内直连 GitHub 常常超时，所以加速源排在前面，原址只在都跑不通时才试。
    """
    if sources is None:
        sources = build_sources(DEFAULT_MIRRORS)
    sources = tuple(sources)
    if available is None:
        available = probe_sources(sources, timeout)
    latency = {source["name"]: seconds for source, seconds in available}
    ordered = [source for source, _ in available if source.get("prefix")]
    for source in sources:
        if source.get("prefix") and source not in ordered:
            ordered.append(source)
    items = []
    for source in ordered:
        items.append(_option(source["name"], source["prefix"] + asset_url,
                             latency.get(source["name"])))
    items.append(_option(OFFICIAL_SOURCE["name"], asset_url,
                         latency.get(OFFICIAL_SOURCE["name"])))
    return items


def _option(name, url, latency):
    """构造一个候选下载项（把秒换算成毫秒，供界面展示）。"""
    return {"name": name, "url": url,
            "latency": None if latency is None else int(round(latency * 1000))}


def prefer_first(options, name):
    """把用户选中的源排到最前，其余按原顺序跟随（选中源失败时自动换下一个）。"""
    head = [item for item in options if item["name"] == name]
    tail = [item for item in options if item["name"] != name]
    return head + tail


def fetch_release(source, channel=CHANNEL_STABLE, repo=UPDATE_REPO, timeout=REQUEST_TIMEOUT):
    """查询指定通道的最新 Release；没有可用发布时返回 None。

    返回结构：
        {"version", "tag", "name", "body", "page", "prerelease", "assets": [...]}
    其中 assets 的每一项为 {"name", "url", "size"}。
    """
    if channel == CHANNEL_BETA:
        url = "%s/repos/%s/releases?per_page=20" % (source["api"], repo)
        resp = _session().get(url, timeout=timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        for item in resp.json() or []:
            if not item.get("draft"):
                return _release_info(item)
        return None

    url = "%s/repos/%s/releases/latest" % (source["api"], repo)
    resp = _session().get(url, timeout=timeout)
    if resp.status_code == 404:
        # 只有预发布（或一次都没发过）时 GitHub 会返回 404，视为当前通道暂无更新
        return None
    resp.raise_for_status()
    return _release_info(resp.json())


def _release_info(item):
    assets = [
        {
            "name": asset.get("name") or "",
            "url": asset.get("browser_download_url") or "",
            "size": asset.get("size") or 0,
        }
        for asset in (item.get("assets") or [])
    ]
    tag = item.get("tag_name") or item.get("name") or ""
    return {
        "version": tag.lstrip("vV"),
        "tag": tag,
        "name": item.get("name") or tag,
        "body": item.get("body") or "",
        "page": item.get("html_url") or UPDATE_RELEASES_URL,
        "prerelease": bool(item.get("prerelease")),
        "assets": assets,
    }


def pick_asset(assets, suffix=".exe"):
    """桌面端选择的安装包：第一个以 suffix 结尾的资产（通用包，无架构标识）。"""
    for asset in assets or []:
        if asset["name"].lower().endswith(suffix):
            return asset
    return None


def download(url, dest, on_progress=None, should_cancel=None, timeout=DOWNLOAD_TIMEOUT):
    """流式下载到 dest，`on_progress(done, total)` 用于刷新进度条。

    `should_cancel()` 返回真时抛出 [UpdateCancelled] 中断下载；
    无论失败还是被停止，都会清理未下载完的临时文件。
    """
    tmp = dest + ".part"
    try:
        with _session().get(url, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(tmp, "wb") as handle:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if should_cancel is not None and should_cancel():
                        raise UpdateCancelled()
                    if not chunk:
                        continue
                    handle.write(chunk)
                    done += len(chunk)
                    if on_progress is not None:
                        on_progress(done, total)
        os.replace(tmp, dest)
    except BaseException:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise
    return dest


def download_from(candidates, dest, on_progress=None, should_cancel=None,
                  timeout=DOWNLOAD_TIMEOUT):
    """按给定顺序逐个尝试候选地址下载，返回实际使用的源名。

    前一个地址失败（网络错误 / 4xx / 5xx）就换下一个；用户主动停止时立刻中断，
    不再往下试。全部失败时抛出最后一个异常，由界面提示。
    """
    last_error = None
    for item in candidates or []:
        if should_cancel is not None and should_cancel():
            raise UpdateCancelled()
        url = item["url"] if isinstance(item, dict) else item
        try:
            download(url, dest, on_progress=on_progress,
                     should_cancel=should_cancel, timeout=timeout)
            return item.get("name") if isinstance(item, dict) else url
        except UpdateCancelled:
            raise
        except Exception as exc:      # noqa: BLE001  换下一个源再试
            last_error = exc
            continue
    raise last_error or RuntimeError("所有更新源都无法下载")
