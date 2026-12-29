"""官方插件发行版索引：读取 GitHub Releases 上独立发版的平台插件包。

约定：
- 插件发行标签 ``plugin-<包名>-v<version>``（如 ``plugin-zcode-v1.0.1``），
  包名是内置包 ``app/platforms/<pkg>/`` 或独立外部插件 ``ext_plugins/<pkg>/``
  的目录名，version 是该包 spec.py 声明的独立 semver（与软件主体版本无关）；
- ``.github/workflows/plugin-release.yml`` 校验标签后把对应包目录打成
  ``plugin-<pkg>-<version>.zip`` 资产，发布为 **prerelease**——这样
  主体版本检查走的 ``/releases/latest`` 不会把插件发行版当成软件版本。

目录里的「可更新」只读本模块缓存（不阻塞页面）；管理员点「检查更新」或调用
``check-updates`` 时才真正请求 GitHub，失败给出可读错误并保留旧缓存。
"""
import json
import re
import threading
import time

import httpx

from .. import config
from ..core.plugin_tag import asset_name as _asset_name
from ..core.plugin_tag import parse_tag
from ..core.version import version_key

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "url": "", "latest": None}


class ReleaseError(Exception):
    """插件发行索引检查失败（信息可直接展示）。"""


_API_TIMEOUT = 15.0


def _api_get(url: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-welfare-checkin-plugin-updater",
    }
    token = (config.UPDATE_GITHUB_TOKEN or config.GITHUB_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=_API_TIMEOUT, follow_redirects=False) as client:
            resp = client.get(url, headers=headers)
    except httpx.TimeoutException:
        raise ReleaseError("检查插件更新超时，请稍后重试") from None
    except httpx.HTTPError:
        raise ReleaseError("无法连接插件发行服务（GitHub），请检查网络或代理设置") from None
    if resp.status_code == 404:
        raise ReleaseError("插件发行索引不存在（请检查 PLUGIN_RELEASES_URL）")
    if resp.status_code in (403, 429):
        raise ReleaseError(
            "GitHub API 访问受限（可能触发了匿名限流），请稍后再试或配置 UPDATE_GITHUB_TOKEN")
    if resp.status_code != 200:
        raise ReleaseError(f"检查插件更新失败（GitHub 返回 {resp.status_code}）")
    try:
        return resp.json()
    except ValueError:
        raise ReleaseError("检查插件更新失败：返回内容格式异常") from None


def _pick_asset(raw: dict, pkg: str, version: str) -> dict | None:
    expected = _asset_name(pkg, version)
    assets = [a for a in (raw.get("assets") or []) if isinstance(a, dict)]
    exact = [a for a in assets if str(a.get("name") or "") == expected]
    zips = [a for a in assets if str(a.get("name") or "").lower().endswith(".zip")]
    asset = (exact or zips or [None])[0]
    if not asset:
        return None
    return {
        "name": str(asset.get("name") or ""),
        "url": str(asset.get("browser_download_url") or ""),
        "size": int(asset.get("size") or 0),
        "digest": str(asset.get("digest") or ""),
    }


_META_RE = re.compile(r"<!--\s*plugin-meta\s*(\{.*?\})\s*-->", re.S)


def _parse_meta(body: str) -> dict:
    """解析发行说明里的 ``<!-- plugin-meta {...} -->``（仅供目录展示，不参与安装校验）。"""
    m = _META_RE.search(body or "")
    if not m:
        return {}
    try:
        raw = json.loads(m.group(1))
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key, limit in (("title", 120), ("description", 600), ("glyph", 40)):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()[:limit]
    icon = raw.get("icon")
    if (isinstance(icon, str) and icon.startswith("data:image/")
            and len(icon) <= 128 * 1024):
        out["icon"] = icon
    for key in ("capabilities", "permissions"):
        val = raw.get(key)
        if isinstance(val, list):
            out[key] = [str(x).strip()[:40] for x in val if str(x).strip()][:12]
    order = raw.get("order")
    if isinstance(order, int) and not isinstance(order, bool):
        out["order"] = order
    if isinstance(raw.get("key"), str) and raw["key"].strip():
        out["key"] = raw["key"].strip()[:64]
    return out


def parse_releases(data) -> dict[str, dict]:
    """GitHub Releases 列表 → ``{pkg: 最新一个插件发行版}``。"""
    if not isinstance(data, list):
        raise ReleaseError("检查插件更新失败：Release 列表格式异常")
    latest: dict[str, dict] = {}
    for raw in data:
        if not isinstance(raw, dict) or raw.get("draft"):
            continue
        parsed = parse_tag(str(raw.get("tag_name") or ""))
        if not parsed:
            continue
        pkg, version = parsed
        cur = latest.get(pkg)
        if cur is not None and version_key(version) <= version_key(cur["version"]):
            continue
        body = str(raw.get("body") or "").strip()
        latest[pkg] = {
            "package": pkg,
            "version": version,
            "tag": str(raw.get("tag_name") or ""),
            "name": str(raw.get("name") or raw.get("tag_name") or ""),
            "notes": body,
            "meta": _parse_meta(body),
            "url": str(raw.get("html_url") or ""),
            "publishedAt": str(raw.get("published_at") or ""),
            "asset": _pick_asset(raw, pkg, version),
        }
    return latest


def fetch(force: bool = False) -> dict[str, dict]:
    """取各内置平台包的最新插件发行版（带内存缓存；失败不写缓存）。"""
    url = config.PLUGIN_RELEASES_URL
    now = time.time()
    with _lock:
        cached = _cache.get("latest")
        if (not force and cached is not None and _cache.get("url") == url
                and now - float(_cache.get("at") or 0) < config.PLUGIN_UPDATE_CHECK_TTL):
            return {k: dict(v) for k, v in cached.items()}
    latest = parse_releases(_api_get(url))
    with _lock:
        _cache.update(at=time.time(), url=url, latest=latest)
    return {k: dict(v) for k, v in latest.items()}


def cached_latest() -> dict[str, dict] | None:
    """不联网：返回上一次成功检查的结果；从未检查/地址变了返回 None。"""
    with _lock:
        if _cache.get("latest") is None or _cache.get("url") != config.PLUGIN_RELEASES_URL:
            return None
        return {k: dict(v) for k, v in _cache["latest"].items()}


def last_checked_at() -> float:
    with _lock:
        if _cache.get("latest") is None or _cache.get("url") != config.PLUGIN_RELEASES_URL:
            return 0.0
        return float(_cache.get("at") or 0.0)


def clear_cache() -> None:
    with _lock:
        _cache.update(at=0.0, url="", latest=None)