"""桌面客户端更新：检查 `desktop-v*` 发行版、下载并校验当前平台安装包。

桌面壳（Tauri）启动冻结后端时会设置 ``AWC_DESKTOP=1`` 与
``AWC_DESKTOP_VERSION=<桌面壳版本>``。桌面版是独立于服务端主体（``v*``）
的发行线，因此这里单独解析 ``desktop-vX.Y.Z`` 标签，避免把主体 Release
或插件 Release 当成桌面客户端版本。

下载完成后由前端调用桌面壳注入的 ``window.__AWC_DESKTOP__.installUpdate(path)``
启动安装器并退出应用；后端只负责网络请求、落盘与校验，路径严格限制在
``DATA_DIR/updates`` 下。
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .. import config, version
from . import updater

_DESKTOP_TAG_RE = re.compile(
    r"^desktop-v(\d+(?:\.\d+){1,3})(?:[-+][0-9A-Za-z.\-]+)?$")
_DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, connect=15.0, read=120.0)
_CHUNK_SIZE = 256 * 1024

_state_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "url": "", "releases": []}
_cancel_event = threading.Event()
_worker: threading.Thread | None = None
_state: dict[str, Any] = {
    "state": "idle",
    "phase": "",
    "target": "",
    "target_version": "",
    "filename": "",
    "path": "",
    "received": 0,
    "total": 0,
    "percent": 0,
    "error": "",
    "updated_at": 0.0,
}


class _Cancelled(Exception):
    """用户取消下载。"""


def _now() -> float:
    return time.time()


def _snapshot() -> dict[str, Any]:
    with _state_lock:
        return dict(_state)


def _update_state(**changes: Any) -> dict[str, Any]:
    with _state_lock:
        _state.update(changes, updated_at=_now())
        return dict(_state)


# ---------------------------------------------------------------------------
# 版本与平台
# ---------------------------------------------------------------------------
def is_desktop() -> bool:
    raw = os.environ.get("AWC_DESKTOP", "")
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


def current_version() -> str:
    env = os.environ.get("AWC_DESKTOP_VERSION", "").strip()
    return updater.normalize_version(env) or version.current_version()


def parse_version(tag: str) -> tuple[int, ...] | None:
    m = _DESKTOP_TAG_RE.match(str(tag or "").strip())
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def normalize_version(tag: str) -> str:
    parts = parse_version(tag)
    return ".".join(str(x) for x in parts) if parts is not None else ""


def platform_target() -> str:
    """当前平台对应的安装包目标名（与 desktop.yml 产物命名一致）。"""
    machine = platform.machine().lower()
    is_arm = machine in ("arm64", "aarch64")
    if sys.platform.startswith("win"):
        return "windows-x64"
    if sys.platform == "darwin":
        return "macos-arm64" if is_arm else "macos-x64"
    if sys.platform.startswith("linux"):
        return "linux-x64"
    return ""


def _preferred_suffixes(target: str) -> list[str]:
    if target.startswith("windows-"):
        return [".exe"]
    if target.startswith("macos-"):
        return [".dmg"]
    if target.startswith("linux-"):
        # 以 AppImage 方式启动时 APPIMAGE 由运行时注入，优先原地升级 AppImage；
        # 其余情况（deb 安装或普通桌面启动）优先 .deb，缺失时再退回 AppImage。
        if os.environ.get("APPIMAGE", "").strip():
            return [".appimage", ".deb"]
        return [".deb", ".appimage"]
    return []


def _pick_asset(assets: Any, target: str) -> dict[str, Any] | None:
    if not isinstance(assets, list) or not target:
        return None
    suffixes = _preferred_suffixes(target)
    candidates: list[dict[str, Any]] = []
    for raw in assets:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        low = name.lower()
        if f"-{target}".lower() not in low:
            continue
        candidates.append(raw)
    for suffix in suffixes:
        for raw in candidates:
            if str(raw.get("name") or "").lower().endswith(suffix):
                return raw
    return None


def _desktop_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("draft") or raw.get("prerelease"):
        return None
    tag = str(raw.get("tag_name") or "").strip()
    parsed = parse_version(tag)
    if parsed is None:
        return None
    version_text = ".".join(str(x) for x in parsed)
    return {
        "tag": tag,
        "version": version_text,
        "parsed": parsed,
        "name": str(raw.get("name") or tag),
        "notes": str(raw.get("body") or "").strip(),
        "url": str(raw.get("html_url") or ""),
        "publishedAt": str(raw.get("published_at") or ""),
        "assets": raw.get("assets") if isinstance(raw.get("assets"), list) else [],
    }


def _public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "tag": entry["tag"],
        "version": entry["version"],
        "name": entry["name"],
        "notes": entry["notes"],
        "url": entry["url"],
        "publishedAt": entry["publishedAt"],
    }


def _fetch_releases() -> list[dict[str, Any]]:
    base = updater._releases_base(config.UPDATE_URL)
    collected: list[dict[str, Any]] = []
    for page in range(1, 6):
        sep = "&" if "?" in base else "?"
        data = updater._api_get(f"{base}{sep}per_page=100&page={page}")
        if not isinstance(data, list):
            raise updater.UpdateError("检查更新失败：Release 列表格式异常")
        for raw in data:
            entry = _desktop_entry(raw)
            if entry is not None:
                collected.append(entry)
        if len(data) < 100:
            break
    collected.sort(key=lambda item: item["parsed"], reverse=True)
    return collected


def _cached_releases(force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    base = updater._releases_base(config.UPDATE_URL)
    with _cache_lock:
        if (not force and _cache["releases"] and _cache["url"] == base
                and now - _cache["at"] < config.UPDATE_CHECK_TTL):
            return list(_cache["releases"])
    releases = _fetch_releases()
    if not releases:
        raise updater.UpdateError("仓库尚未发布任何桌面版 Release")
    with _cache_lock:
        _cache.update(at=time.time(), url=base, releases=list(releases))
    return releases


def clear_cache() -> None:
    with _cache_lock:
        _cache.update(at=0.0, url="", releases=[])


# ---------------------------------------------------------------------------
# 检查更新
# ---------------------------------------------------------------------------
def check_updates(force: bool = False) -> dict[str, Any]:
    releases = _cached_releases(force=force)
    latest = releases[0]
    cur = current_version()
    target = platform_target()
    asset = _pick_asset(latest["assets"], target)
    reason = ""
    if asset is None:
        reason = (
            "最新桌面版未提供当前平台的安装包"
            f"（{target or sys.platform + '/' + platform.machine()}）")
    update_available = updater.is_newer(latest["version"], cur)
    changelog: list[dict[str, Any]] = []
    if update_available:
        cur_parsed = updater.parse_version(cur)
        for entry in releases:
            if entry["parsed"] <= latest["parsed"] and (
                    cur_parsed is None or entry["parsed"] > cur_parsed):
                changelog.append(_public_entry(entry))
    if not changelog:
        changelog = [_public_entry(latest)]
    return {
        "current": cur,
        "latest": latest["version"],
        "latestTag": latest["tag"],
        "updateAvailable": update_available,
        "releaseName": latest["name"],
        "releaseUrl": latest["url"],
        "publishedAt": latest["publishedAt"],
        "notes": latest["notes"],
        "changelog": changelog,
        "mode": "desktop",
        "canUpdate": asset is not None,
        "reason": reason,
    }


def current_info() -> dict[str, Any]:
    return {
        "version": current_version(),
        "mode": "desktop",
        "can_update": True,
        "reason": "",
        "platform": platform_target(),
    }


# ---------------------------------------------------------------------------
# 下载安装包
# ---------------------------------------------------------------------------
def updates_dir() -> Path:
    path = Path(config.DATA_DIR) / "updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def status() -> dict[str, Any]:
    return _snapshot()


def _safe_filename(name: str) -> str:
    base = Path(name).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    if not cleaned or cleaned in (".", ".."):
        raise updater.UpdateError("安装包文件名异常")
    return cleaned


def _verify_file(path: Path, asset: dict[str, Any]) -> None:
    if not path.is_file():
        raise updater.UpdateError("安装包文件不存在")
    expected_size = asset.get("size")
    if isinstance(expected_size, int) and expected_size > 0:
        actual = path.stat().st_size
        if actual != expected_size:
            raise updater.UpdateError(
                f"安装包大小校验失败（期望 {expected_size} 字节，实际 {actual} 字节）")
    digest = str(asset.get("digest") or "").strip().lower()
    if digest.startswith("sha256:"):
        expected = digest.split(":", 1)[1].strip()
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest().lower() != expected:
            raise updater.UpdateError("安装包 SHA-256 校验失败，下载内容可能已损坏")


def _stream_asset(asset: dict[str, Any], dest: Path) -> None:
    url = str(asset.get("browser_download_url") or "").strip()
    if not url:
        raise updater.UpdateError("安装包下载地址为空")
    headers = {"User-Agent": "ai-welfare-checkin-desktop-updater"}
    token = (config.UPDATE_GITHUB_TOKEN or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    received = 0
    try:
        with httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True,
                          headers=headers) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code in (403, 429):
                    raise updater.UpdateError(
                        "GitHub 下载受限（可能触发了限流），请稍后再试或配置 UPDATE_GITHUB_TOKEN")
                if resp.status_code != 200:
                    raise updater.UpdateError(f"下载安装包失败（GitHub 返回 {resp.status_code}）")
                raw_total = resp.headers.get("content-length") or asset.get("size") or 0
                try:
                    total = int(raw_total)
                except (TypeError, ValueError):
                    total = 0
                with dest.open("wb") as fh:
                    for chunk in resp.iter_bytes(_CHUNK_SIZE):
                        if _cancel_event.is_set():
                            raise _Cancelled()
                        if not chunk:
                            continue
                        fh.write(chunk)
                        received += len(chunk)
                        percent = int(received * 100 / total) if total > 0 else 0
                        if percent > 100:
                            percent = 100
                        _update_state(
                            received=received, total=total, percent=percent,
                            phase=f"正在下载安装包… {percent}%")
    except _Cancelled:
        raise
    except httpx.TimeoutException:
        raise updater.UpdateError("下载安装包超时，请检查网络或代理设置") from None
    except httpx.HTTPError as exc:
        raise updater.UpdateError(f"下载安装包失败：{exc}") from None
    if received <= 0:
        raise updater.UpdateError("下载安装包失败：未收到任何数据")


def _run_download(asset: dict[str, Any], dest: Path, version_text: str) -> None:
    global _worker
    part = dest.with_name(dest.name + ".part")
    try:
        try:
            part.unlink()
        except FileNotFoundError:
            pass
        _stream_asset(asset, part)
        _verify_file(part, asset)
        os.replace(part, dest)
        _update_state(
            state="ready", phase="下载完成，可以安装",
            path=str(dest), percent=100, error="",
            received=dest.stat().st_size,
            target=f"桌面版 v{version_text}",
            target_version=version_text,
        )
    except _Cancelled:
        try:
            part.unlink()
        except OSError:
            pass
        _update_state(state="cancelled", phase="已取消下载", error="", path="")
    except Exception as exc:  # noqa: BLE001 - 后台线程必须把失败写回状态
        try:
            part.unlink()
        except OSError:
            pass
        message = str(exc) if isinstance(exc, updater.UpdateError) else f"下载失败：{exc}"
        _update_state(state="failed", phase="下载失败", error=message, path="")
    finally:
        with _state_lock:
            _worker = None


def start_download() -> dict[str, Any]:
    """开始下载最新桌面版安装包（后台线程），返回当前下载状态。"""
    global _worker
    check = check_updates(force=False)
    if not check["updateAvailable"]:
        raise updater.UpdateError(f"当前桌面版已是最新版本（v{check['current']}）")
    target = platform_target()
    latest = _cached_releases()[0]
    asset = _pick_asset(latest["assets"], target)
    if asset is None:
        raise updater.UpdateError(check["reason"] or "没有适用于当前平台的安装包")
    filename = _safe_filename(str(asset.get("name") or ""))
    dest = updates_dir() / filename
    version_text = latest["version"]
    with _state_lock:
        if _worker is not None and _worker.is_alive():
            raise updater.UpdateError("安装包正在下载中，请等待当前下载完成")
        # 已下载过同一版本且校验通过：直接复用，避免重复下载大文件。
        if _state.get("state") == "ready" and _state.get("target_version") == version_text:
            existing = Path(str(_state.get("path") or ""))
            try:
                if existing.resolve().parent == updates_dir().resolve():
                    _verify_file(existing, asset)
                    return dict(_state)
            except updater.UpdateError:
                pass
        if dest.is_file():
            try:
                _verify_file(dest, asset)
                _state.update(
                    state="ready", phase="下载完成，可以安装",
                    target=f"桌面版 v{version_text}", target_version=version_text,
                    filename=filename, path=str(dest),
                    received=dest.stat().st_size, total=int(asset.get("size") or dest.stat().st_size),
                    percent=100, error="", updated_at=_now(),
                )
                return dict(_state)
            except updater.UpdateError:
                pass
        _cancel_event.clear()
        _state.update(
            state="downloading", phase="正在连接 GitHub…",
            target=f"桌面版 v{version_text}", target_version=version_text,
            filename=filename, path="", received=0,
            total=int(asset.get("size") or 0), percent=0, error="",
            updated_at=_now(),
        )
        _worker = threading.Thread(
            target=_run_download,
            args=(dict(asset), dest, version_text),
            name="desktop-update-download",
            daemon=True,
        )
        snapshot = dict(_state)
        _worker.start()
    return snapshot


def cancel_download() -> dict[str, Any]:
    with _state_lock:
        active = _worker is not None and _worker.is_alive()
    if active:
        _cancel_event.set()
    return status()
