"""桌面版客户端更新：主体 Release 安装包识别、平台选择、下载校验与 API。"""
import hashlib
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config
from app.core.auth import require_admin, require_user
from app.routers import update_router
from app.services import desktop_update, updater


@pytest.fixture(autouse=True)
def _clean_desktop_update(monkeypatch):
    updater.clear_cache()
    desktop_update.clear_cache()
    monkeypatch.setattr(desktop_update, "_worker", None)
    monkeypatch.setattr(desktop_update, "_cancel_event", desktop_update.threading.Event())
    with desktop_update._state_lock:
        desktop_update._state.update({
            "state": "idle", "phase": "", "target": "", "target_version": "",
            "filename": "", "path": "", "received": 0, "total": 0,
            "percent": 0, "error": "", "updated_at": 0.0,
        })
    yield
    worker = desktop_update._worker
    if worker is not None and worker.is_alive():
        desktop_update._cancel_event.set()
        worker.join(timeout=3)
    updater.clear_cache()
    desktop_update.clear_cache()


def _release(tag, assets=None, *, draft=False, prerelease=False, notes=""):
    return {
        "tag_name": tag,
        "name": tag.replace("desktop-v", "桌面版 v"),
        "body": notes,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "published_at": "2027-01-02T00:00:00Z",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets or [],
    }


def _asset(name, url=None, size=None, digest=None):
    data = {"name": name, "browser_download_url": url or f"https://dl.example/{name}"}
    if size is not None:
        data["size"] = size
    if digest is not None:
        data["digest"] = digest
    return data


def test_desktop_tag_parse_and_ignore_other_release_lines():
    assert desktop_update.parse_version("desktop-v1.2.0") == (1, 2, 0)
    assert desktop_update.parse_version("desktop-v2.0.1") == (2, 0, 1)
    assert desktop_update.parse_version("v1.10.7") is None
    assert desktop_update.parse_version("plugin-trae-v1.2.0") is None
    assert desktop_update.normalize_version("desktop-v1.2.3") == "1.2.3"
    assert desktop_update.normalize_version("1.2.3") == ""


def test_platform_asset_selection_prefers_platform_and_suffix(monkeypatch):
    assets = [
        _asset("AI-Welfare-Checkin-1.2.0-macos-arm64.dmg"),
        _asset("AI-Welfare-Checkin-1.2.0-linux-x64.deb"),
        _asset("AI-Welfare-Checkin-1.2.0-linux-x64.AppImage"),
        _asset("AI-Welfare-Checkin-1.2.0-windows-x64.exe"),
        _asset("AI-Welfare-Checkin-1.2.0-macos-x64.dmg"),
    ]
    win = desktop_update._pick_asset(assets, "windows-x64")
    assert win and win["name"].endswith("windows-x64.exe")
    mac_arm = desktop_update._pick_asset(assets, "macos-arm64")
    assert mac_arm and mac_arm["name"].endswith("macos-arm64.dmg")
    mac_x64 = desktop_update._pick_asset(assets, "macos-x64")
    assert mac_x64 and mac_x64["name"].endswith("macos-x64.dmg")

    monkeypatch.delenv("APPIMAGE", raising=False)
    linux_deb = desktop_update._pick_asset(assets, "linux-x64")
    assert linux_deb and linux_deb["name"].endswith(".deb")
    monkeypatch.setenv("APPIMAGE", "/tmp/app.AppImage")
    linux_app = desktop_update._pick_asset(assets, "linux-x64")
    assert linux_app and linux_app["name"].endswith(".AppImage")
    assert desktop_update._pick_asset(assets, "windows-x64") is not None
    assert desktop_update._pick_asset(assets, "") is None


def test_check_updates_desktop_mode(monkeypatch):
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.1.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "windows-x64")
    responses = [[
        _release("desktop-v1.2.0", [
            _asset("AI-Welfare-Checkin-1.2.0-windows-x64.exe", size=10),
        ], notes="### 桌面更新\n- 面板内更新"),
        _release("v1.10.7", []),
        _release("desktop-v1.1.0", [_asset("AI-Welfare-Checkin-1.1.0-windows-x64.exe")]),
        _release("desktop-v1.3.0", [], prerelease=True),
        _release("desktop-v9.0.0", [], draft=True),
        _release("plugin-trae-v1.3.0", []),
    ]]
    monkeypatch.setattr(updater, "_api_get", lambda url: responses[0])
    res = desktop_update.check_updates(force=True)
    assert res["mode"] == "desktop"
    assert res["latest"] == "1.2.0" and res["latestTag"] == "desktop-v1.2.0"
    assert res["current"] == "1.1.0"
    assert res["updateAvailable"] is True
    assert res["canUpdate"] is True and res["reason"] == ""
    assert "面板内更新" in res["notes"]
    assert [e["version"] for e in res["changelog"]] == ["1.2.0"]
    assert desktop_update.current_info()["mode"] == "desktop"
    assert desktop_update.current_info()["version"] == "1.1.0"


def test_check_updates_reads_desktop_installers_from_main_release(monkeypatch):
    """桌面版安装包挂在主体 v* Release 下，版本号按安装包文件名识别。"""
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.2.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "windows-x64")
    main_assets = [
        _asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe", size=10),
        _asset("AI-Welfare-Checkin-1.2.1-macos-arm64.dmg"),
        _asset("AI-Welfare-Checkin-1.2.1-macos-x64.dmg"),
        _asset("AI-Welfare-Checkin-1.2.1-linux-x64.deb"),
        _asset("AI-Welfare-Checkin-1.2.1-linux-x64.AppImage"),
    ]
    releases = [
        _release("v1.10.9", []),  # 主体 Release 没带桌面安装包，跳过
        _release("v1.10.8", main_assets, notes="### 桌面版\n- 修复菜单栏与图标"),
        _release("desktop-v1.2.0", [
            _asset("AI-Welfare-Checkin-1.2.0-windows-x64.exe"),
        ]),
        _release("v1.10.7", []),
        _release("desktop-v1.3.0", [], prerelease=True),
        _release("v1.10.10", [_asset("AI-Welfare-Checkin-1.3.0-windows-x64.exe")], draft=True),
        _release("v1.11.0", [_asset("AI-Welfare-Checkin-1.3.0-windows-x64.exe")], prerelease=True),
    ]
    monkeypatch.setattr(updater, "_api_get", lambda url: releases)
    res = desktop_update.check_updates(force=True)
    assert res["mode"] == "desktop"
    assert res["latest"] == "1.2.1" and res["latestTag"] == "v1.10.8"
    assert res["current"] == "1.2.0"
    assert res["updateAvailable"] is True
    assert res["canUpdate"] is True and res["reason"] == ""
    assert res["releaseUrl"].endswith("/releases/tag/v1.10.8")
    assert "修复菜单栏与图标" in res["notes"]
    assert [e["version"] for e in res["changelog"]] == ["1.2.1"]
    asset = desktop_update._pick_asset(main_assets, "windows-x64")
    assert asset and asset["name"] == "AI-Welfare-Checkin-1.2.1-windows-x64.exe"


def test_older_main_release_desktop_assets_do_not_override_newest(monkeypatch):
    """旧主体 Release 里按系统版本命名的历史桌面附件不能盖过最新版。"""
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.2.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "windows-x64")
    releases = [
        _release("v1.10.8", [
            _asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe", size=10),
        ]),
        _release("desktop-v1.2.0", [
            _asset("AI-Welfare-Checkin-1.2.0-windows-x64.exe"),
        ]),
        # 历史 v1.10.6 主体 Release：附件名用的是系统版本号（实际桌面壳 1.1.0）
        _release("v1.10.6", [
            _asset("AI-Welfare-Checkin-1.10.6-windows-x64.exe", size=11),
            _asset("AI-Welfare-Checkin-1.10.6-linux-x64.deb"),
        ]),
        _release("v1.10.7", []),
    ]
    monkeypatch.setattr(updater, "_api_get", lambda url: releases)
    res = desktop_update.check_updates(force=True)
    assert res["latest"] == "1.2.1" and res["latestTag"] == "v1.10.8"
    assert res["updateAvailable"] is True
    assert res["canUpdate"] is True
    assert [e["version"] for e in res["changelog"]] == ["1.2.1"]


def test_main_release_preferred_when_same_desktop_version_duplicated(monkeypatch):
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.2.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "windows-x64")
    releases = [
        _release("desktop-v1.2.1", [_asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe")]),
        _release("v1.10.8", [_asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe")]),
    ]
    monkeypatch.setattr(updater, "_api_get", lambda url: releases)
    res = desktop_update.check_updates(force=True)
    assert res["latest"] == "1.2.1"
    assert res["latestTag"] == "v1.10.8"


def test_main_release_missing_platform_asset_reports_reason(monkeypatch):
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.0.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "macos-arm64")
    monkeypatch.setattr(updater, "_api_get", lambda url: [
        _release("v1.10.8", [_asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe")]),
    ])
    res = desktop_update.check_updates(force=True)
    assert res["latest"] == "1.2.1" and res["latestTag"] == "v1.10.8"
    assert res["updateAvailable"] is True
    assert res["canUpdate"] is False
    assert "macos-arm64" in res["reason"]


def test_check_updates_missing_platform_asset_reports_reason(monkeypatch):
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.0.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "macos-arm64")
    monkeypatch.setattr(updater, "_api_get", lambda url: [
        _release("desktop-v1.2.0", [_asset("AI-Welfare-Checkin-1.2.0-windows-x64.exe")]),
    ])
    res = desktop_update.check_updates(force=True)
    assert res["updateAvailable"] is True
    assert res["canUpdate"] is False
    assert "macos-arm64" in res["reason"]


def test_is_desktop_env_flag(monkeypatch):
    monkeypatch.delenv("AWC_DESKTOP", raising=False)
    assert desktop_update.is_desktop() is False
    for value in ("1", "true", "yes"):
        monkeypatch.setenv("AWC_DESKTOP", value)
        assert desktop_update.is_desktop() is True
    for value in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("AWC_DESKTOP", value)
        assert desktop_update.is_desktop() is False


def _setup_download(monkeypatch, payload: bytes):
    root = Path(tempfile.mkdtemp(prefix="wc-desktop-update-"))
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "UPDATE_GITHUB_TOKEN", "")
    monkeypatch.setenv("AWC_DESKTOP", "1")
    monkeypatch.setenv("AWC_DESKTOP_VERSION", "1.0.0")
    monkeypatch.setattr(desktop_update, "platform_target", lambda: "windows-x64")
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    asset = _asset("AI-Welfare-Checkin-1.2.1-windows-x64.exe",
                   size=len(payload), digest=digest)
    monkeypatch.setattr(updater, "_api_get", lambda url: [
        _release("v1.10.8", [asset]),
    ])
    return root, asset


def _wait_idle():
    worker = desktop_update._worker
    if worker is not None:
        worker.join(timeout=5)
    deadline = time.time() + 2
    while time.time() < deadline and desktop_update.status()["state"] == "downloading":
        time.sleep(0.01)


def test_desktop_download_verifies_and_reuses_ready_file(monkeypatch):
    payload = b"installer-bytes"
    root, asset = _setup_download(monkeypatch, payload)
    calls = []

    def fake_stream(raw_asset, dest: Path):
        calls.append(raw_asset["name"])
        dest.write_bytes(payload)
        desktop_update._update_state(received=len(payload), total=len(payload), percent=100)

    monkeypatch.setattr(desktop_update, "_stream_asset", fake_stream)
    try:
        st = desktop_update.start_download()
        assert st["state"] == "downloading"
        assert st["target_version"] == "1.2.1"
        _wait_idle()
        done = desktop_update.status()
        assert done["state"] == "ready"
        assert done["percent"] == 100 and done["error"] == ""
        path = Path(done["path"])
        assert path.parent == root / "updates" and path.read_bytes() == payload
        assert calls == ["AI-Welfare-Checkin-1.2.1-windows-x64.exe"]

        again = desktop_update.start_download()
        assert again["state"] == "ready"
        assert calls == ["AI-Welfare-Checkin-1.2.1-windows-x64.exe"], "已校验文件应复用"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_desktop_download_digest_mismatch_fails_and_cleans_part(monkeypatch):
    payload = b"expected-installer"
    root, _asset_info = _setup_download(monkeypatch, payload)

    def fake_stream(raw_asset, dest: Path):
        dest.write_bytes(b"tampered-installer")

    monkeypatch.setattr(desktop_update, "_stream_asset", fake_stream)
    try:
        desktop_update.start_download()
        _wait_idle()
        st = desktop_update.status()
        assert st["state"] == "failed"
        assert "SHA-256" in st["error"]
        assert st["path"] == ""
        leftover = list((root / "updates").glob("*.part"))
        assert leftover == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_desktop_download_cancel_marks_cancelled(monkeypatch):
    payload = b"installer-bytes"
    root, _asset_info = _setup_download(monkeypatch, payload)

    def fake_stream(raw_asset, dest: Path):
        desktop_update._cancel_event.set()
        raise desktop_update._Cancelled()

    monkeypatch.setattr(desktop_update, "_stream_asset", fake_stream)
    try:
        desktop_update.start_download()
        _wait_idle()
        st = desktop_update.status()
        assert st["state"] == "cancelled"
        assert st["path"] == ""
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_desktop_update_api_requires_desktop_mode(monkeypatch):
    app = FastAPI()
    app.include_router(update_router.router)
    app.dependency_overrides[require_user] = lambda: {"id": "u", "username": "u", "is_admin": 1}
    app.dependency_overrides[require_admin] = lambda: {"id": "u", "username": "u", "is_admin": 1}
    client = TestClient(app)

    monkeypatch.setattr(desktop_update, "is_desktop", lambda: True)
    monkeypatch.setattr(desktop_update, "current_info", lambda: {
        "version": "1.2.0", "mode": "desktop", "can_update": True, "reason": "",
    })
    monkeypatch.setattr(desktop_update, "check_updates", lambda force=False: {
        "current": "1.1.0", "latest": "1.2.0", "latestTag": "desktop-v1.2.0",
        "updateAvailable": True, "changelog": [], "mode": "desktop",
        "canUpdate": True, "reason": "",
    })
    monkeypatch.setattr(desktop_update, "status", lambda: {"state": "ready", "path": "/x/a.exe"})
    monkeypatch.setattr(desktop_update, "cancel_download", lambda: {"state": "cancelled"})

    assert client.get("/api/update/current").json()["mode"] == "desktop"
    checked = client.post("/api/update/check", json={}).json()
    assert checked["mode"] == "desktop" and checked["latest"] == "1.2.0"
    assert client.get("/api/update/desktop/status").json()["state"] == "ready"
    assert client.post("/api/update/desktop/cancel").json()["state"] == "cancelled"
    r = client.post("/api/update/apply")
    assert r.status_code == 400 and "桌面版" in r.json()["detail"]

    monkeypatch.setattr(desktop_update, "is_desktop", lambda: False)
    monkeypatch.setattr(updater, "detect_environment", lambda: {
        "mode": "local", "can_update": False, "reason": "本机源码",
    })
    monkeypatch.setattr(updater, "current_version", lambda: "1.10.7")
    assert client.get("/api/update/current").json()["mode"] == "local"
    r = client.post("/api/update/desktop/download")
    assert r.status_code == 400 and "不是桌面版" in r.json()["detail"]
