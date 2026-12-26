"""原生插件生命周期回归：统一安装收尾 + 平台路由随启用清单失效。"""
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app import config, db
from app import platforms as platform_registry
from app.platforms import installed
from app.platforms._registry import reset_cache


@pytest.fixture
def lifecycle_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.reset_connections()
    db.init_db()
    reset_cache()
    try:
        yield tmp_path
    finally:
        reset_cache()
        db.reset_connections()


def test_install_native_key_mounts_and_syncs_entries(
        lifecycle_env, monkeypatch):
    from app.plugin_market import service
    from app.services.proxy import entry_sync

    installed.save_installed([])
    synced: list[str] = []
    mounted: list[tuple[object, str]] = []
    monkeypatch.setattr(entry_sync, "platform_installed",
                        lambda key: synced.append(key))
    monkeypatch.setattr(platform_registry, "mount_routers",
                        lambda app, p, **kw: mounted.append((app, p.key)))

    app = object()
    result = service.install_native_key("trae", "admin", mount_app=app)

    assert result["installed"] is True
    assert result["platforms"] == ["trae"]
    assert "trae" in installed.load_installed()
    assert synced == ["trae"]
    assert mounted == [(app, "trae")]


def test_market_install_and_enable_share_mount_and_sync(
        lifecycle_env, monkeypatch):
    from app.plugin_market import service
    from app.services.proxy import entry_sync

    installed.save_installed([])
    synced: list[str] = []
    mounted: list[tuple[object, str]] = []
    monkeypatch.setattr(entry_sync, "platform_installed",
                        lambda key: synced.append(key))
    monkeypatch.setattr(platform_registry, "mount_routers",
                        lambda app, p, **kw: mounted.append((app, p.key)))

    app = object()
    service.install("native:workbuddy", "admin", mount_app=app)
    assert synced == ["workbuddy"]
    assert mounted == [(app, "workbuddy")]

    service.uninstall("native:workbuddy", "admin")
    synced.clear()
    mounted.clear()
    service.set_enabled("native:workbuddy", True, "admin", mount_app=app)
    assert synced == ["workbuddy"]
    assert mounted == [(app, "workbuddy")]


def test_platform_router_is_per_app_and_rejects_uninstalled(
        lifecycle_env, monkeypatch):
    """路由挂载记录按 app 隔离；卸载后统一依赖让旧路由返回 404。"""
    installed.save_installed(["zcode"])
    reset_cache()

    router = APIRouter()

    @router.get("/ping")
    async def ping():
        return {"ok": True}

    def fake_platform():
        return SimpleNamespace(
            key="zcode",
            spec=SimpleNamespace(routers=("dummy",)),
            resolve=lambda _dotted: router,
        )

    app1 = FastAPI()
    platform_registry.mount_routers(app1, fake_platform())
    client1 = TestClient(app1)
    assert client1.get("/ping").status_code == 200

    # 卸载后：已挂载的旧路由不再对外提供服务（不是只靠前端隐藏入口）。
    installed.save_installed([])
    assert client1.get("/ping").status_code == 404

    # 新 app 必须真正重新挂载（旧实现用全局 set 会误判已挂载而漏挂）。
    app2 = FastAPI()
    platform_registry.mount_routers(app2, fake_platform())
    client2 = TestClient(app2)
    assert client2.get("/ping").status_code == 404
    installed.save_installed(["zcode"])
    assert client2.get("/ping").status_code == 200


def test_mount_routers_force_replaces_old_handlers(
        lifecycle_env):
    """插件独立更新后 force=True 重挂：旧路由被摘掉，新代码立即生效且不重复。"""
    installed.save_installed(["zcode"])
    reset_cache()

    router_v1 = APIRouter()

    @router_v1.get("/plugin-ping")
    async def ping_v1():
        return {"version": "v1"}

    router_v2 = APIRouter()

    @router_v2.get("/plugin-ping")
    async def ping_v2():
        return {"version": "v2"}

    def fake_platform(router):
        return SimpleNamespace(
            key="zcode",
            spec=SimpleNamespace(routers=("dummy",)),
            resolve=lambda _dotted: router,
        )

    app = FastAPI()
    platform_registry.mount_routers(app, fake_platform(router_v1))
    client = TestClient(app)
    assert client.get("/plugin-ping").json() == {"version": "v1"}
    routes_before = len(app.router.routes)

    # 默认重复挂载仍幂等跳过
    platform_registry.mount_routers(app, fake_platform(router_v2))
    assert client.get("/plugin-ping").json() == {"version": "v1"}

    # 插件更新：force 重挂后旧 handler 被替换，路由数量不增加
    platform_registry.mount_routers(app, fake_platform(router_v2), force=True)
    assert client.get("/plugin-ping").json() == {"version": "v2"}
    assert len(app.router.routes) == routes_before