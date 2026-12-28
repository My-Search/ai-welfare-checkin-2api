"""插件自动更新回归：默认开启、设置开关、到期判定、自动升级与失败记录。

覆盖：
- 默认开启（meta 未设置回退 config 默认值），可被环境变量默认值关闭；
- 设置写入 meta 立即生效、重启后仍保持；``due`` 按间隔与开关判定；
- ``run`` 走与手动更新同一路径：检查发行索引 → 升级已安装且有新版的插件 →
  结果写入 meta（设置页展示）；检查失败/单个更新失败只记录不抛出；无新版不下载。
- ``/api/plugin-market/auto-update`` GET/POST 鉴权与参数校验。
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_plugin_release import _raw_release, _zen_overlay_zip


@pytest.fixture
def auto_env(tmp_path, monkeypatch):
    from app import config, db, runtime_settings
    from app.platforms import installed
    from app.platforms._registry import reset_cache
    from app.plugin_market import releases

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "checkin.db")
    monkeypatch.setattr(config, "EXT_PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(config, "PLUGIN_PACKAGES_DIR", tmp_path / "plugin_packages")
    monkeypatch.setattr(
        config, "PLUGIN_RELEASES_URL",
        "https://api.github.com/repos/o/r/releases?per_page=100")
    monkeypatch.setattr(config, "PLUGIN_UPDATE_CHECK_TTL", 600)
    monkeypatch.setattr(config, "PLUGIN_AUTO_UPDATE", True)
    monkeypatch.setattr(config, "PLUGIN_AUTO_UPDATE_INTERVAL_HOURS", 6)
    db.reset_connections()
    db.init_db()
    runtime_settings.invalidate()
    releases.clear_cache()
    installed.save_installed([])
    reset_cache()
    yield tmp_path
    releases.clear_cache()
    runtime_settings.invalidate()
    reset_cache()
    db.reset_connections()


def _mock_zen_release(monkeypatch, version: str) -> bytes:
    """假装 GitHub 上 zen 有 ``version`` 发行版，并允许下载对应覆盖包。"""
    from app.core import download
    from app.platforms import installed
    from app.platforms._registry import reset_cache
    from app.plugin_market import releases
    from app.services.proxy import entry_sync

    installed.save_installed(["opencode-zen"])
    reset_cache()
    zip_bytes = _zen_overlay_zip(version)
    monkeypatch.setattr(
        releases, "_api_get",
        lambda url: [_raw_release("zen", version, zip_bytes)])
    monkeypatch.setattr(download, "download", lambda *a, **kw: zip_bytes)
    monkeypatch.setattr(entry_sync, "platform_installed", lambda key: None)
    return zip_bytes


def test_auto_update_enabled_by_default(auto_env):
    from app import runtime_settings
    from app.services import plugin_auto_update

    assert runtime_settings.auto_plugin_update_enabled() is True
    assert runtime_settings.plugin_auto_update_snapshot() == {
        "enabled": True, "intervalHours": 6, "last": {}}
    assert plugin_auto_update.due(now=1000.0) is True


def test_env_default_can_disable_auto_update(auto_env, monkeypatch):
    from app import config, runtime_settings

    monkeypatch.setattr(config, "PLUGIN_AUTO_UPDATE", False)
    runtime_settings.invalidate()
    assert runtime_settings.auto_plugin_update_enabled() is False


def test_toggle_off_persists_and_blocks_due(auto_env):
    from app import runtime_settings
    from app.services import plugin_auto_update

    runtime_settings.set_auto_plugin_update(False)
    assert runtime_settings.auto_plugin_update_enabled() is False
    # 清缓存模拟进程重启：值来自 meta，不改回默认开启
    runtime_settings.invalidate()
    assert runtime_settings.auto_plugin_update_enabled() is False
    assert plugin_auto_update.due(now=10**9) is False

    runtime_settings.set_auto_plugin_update(True)
    assert runtime_settings.auto_plugin_update_enabled() is True
    assert plugin_auto_update.due(now=10**9) is True


def test_due_respects_interval_from_last_result(auto_env):
    from app import runtime_settings
    from app.services import plugin_auto_update

    runtime_settings.set_plugin_auto_update_last({
        "at": 1000.0, "ok": True, "error": "", "updated": [], "failed": []})
    assert plugin_auto_update.due(now=1000.0 + 6 * 3600 - 1) is False
    assert plugin_auto_update.due(now=1000.0 + 6 * 3600) is True


def test_run_auto_updates_installed_plugin_and_records_result(auto_env, monkeypatch):
    from app import runtime_settings
    from app.platforms import installed
    from app.platforms._registry import reset_cache
    from app.plugin_market import service
    from app.services import plugin_auto_update

    _mock_zen_release(monkeypatch, "1.0.1")
    result = plugin_auto_update.run(now=2000.0)
    assert result["ok"] is True and result["error"] == ""
    assert result["updated"] == [{
        "id": "native:opencode-zen", "title": "OpenCode Zen",
        "from": "1.0.0", "to": "1.0.1",
    }]
    assert result["failed"] == []
    assert runtime_settings.plugin_auto_update_last() == result

    # 覆盖包已生效，目录里也不再有「可更新」
    assert "opencode-zen" in installed.load_installed()
    entry = next(e for e in service.catalog()["entries"]
                 if e["name"] == "opencode-zen")
    assert entry["version"] == "1.0.1" and entry["updateAvailable"] is False

    # 下一轮（间隔到后）没有新版：不下载、不报错
    reset_cache()
    again = plugin_auto_update.run(now=2000.0 + 6 * 3600)
    assert again["ok"] is True and again["updated"] == [] and again["failed"] == []


def test_run_noop_when_no_new_version(auto_env, monkeypatch):
    from app.core import download
    from app.platforms import installed
    from app.platforms._registry import reset_cache
    from app.plugin_market import releases
    from app.services import plugin_auto_update
    from app.services.proxy import entry_sync

    installed.save_installed(["opencode-zen"])
    reset_cache()
    monkeypatch.setattr(entry_sync, "platform_installed", lambda key: None)
    zip_bytes = _zen_overlay_zip("1.0.0")
    monkeypatch.setattr(
        releases, "_api_get", lambda url: [_raw_release("zen", "1.0.0", zip_bytes)])

    def _no_download(*a, **kw):
        raise AssertionError("无新版时不应下载")

    monkeypatch.setattr(download, "download", _no_download)
    result = plugin_auto_update.run(now=3000.0)
    assert result["ok"] is True and result["error"] == ""
    assert result["updated"] == [] and result["failed"] == []


def test_run_records_check_error_without_raising(auto_env, monkeypatch):
    from app import runtime_settings
    from app.plugin_market import releases
    from app.services import plugin_auto_update

    def boom(_url):
        raise releases.ReleaseError("无法连接插件发行服务（GitHub）")

    monkeypatch.setattr(releases, "_api_get", boom)
    result = plugin_auto_update.run(now=4000.0)
    assert result["ok"] is False
    assert result["error"] == "无法连接插件发行服务（GitHub）"
    assert result["updated"] == [] and result["failed"] == []
    assert runtime_settings.plugin_auto_update_last() == result


def test_run_records_failed_plugin(auto_env, monkeypatch):
    from app import runtime_settings
    from app.plugin_market import service
    from app.services import plugin_auto_update

    _mock_zen_release(monkeypatch, "1.0.1")

    def broken(*a, **kw):
        raise RuntimeError("下载超时")

    monkeypatch.setattr(service, "update_plugin", broken)
    result = plugin_auto_update.run(now=5000.0)
    assert result["ok"] is False and result["error"] == ""
    assert result["updated"] == []
    assert result["failed"][0]["id"] == "native:opencode-zen"
    assert result["failed"][0]["to"] == "1.0.1"
    assert "下载超时" in result["failed"][0]["error"]
    assert runtime_settings.plugin_auto_update_last()["failed"] == result["failed"]


def test_auto_update_api_get_toggle_and_validation(auto_env):
    from app import runtime_settings
    from app.core.auth import require_admin
    from app.routers import plugin_market_router

    app = FastAPI()
    app.include_router(plugin_market_router.router)
    app.dependency_overrides[require_admin] = lambda: {
        "id": "admin", "username": "admin", "is_admin": 1}
    client = TestClient(app)

    res = client.get("/api/plugin-market/auto-update")
    assert res.status_code == 200
    assert res.json() == {"enabled": True, "intervalHours": 6, "last": {}}

    res = client.post("/api/plugin-market/auto-update", json={"enabled": False})
    assert res.status_code == 200
    assert res.json()["enabled"] is False
    assert client.get("/api/plugin-market/auto-update").json()["enabled"] is False
    assert runtime_settings.auto_plugin_update_enabled() is False

    res = client.post("/api/plugin-market/auto-update", json={"enabled": True})
    assert res.status_code == 200 and res.json()["enabled"] is True

    assert client.post("/api/plugin-market/auto-update", json={}).status_code == 400
    assert client.post("/api/plugin-market/auto-update",
                       json={"enabled": "yes"}).status_code == 400