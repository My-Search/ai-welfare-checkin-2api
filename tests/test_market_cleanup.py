"""插件市场「一键清理无账号插件」的判定契约。

锁死三条：
- 无账号的已安装插件（native / Magpie / WASM）→ 进入候选并可被清理；
- 有账号的插件保留；virtual 平台（zen）无账号也豁免；
- 刻意停用的动态插件不算闲置垃圾，不会被清理顺手删掉。
"""
import pytest

from app import config, db


@pytest.fixture
def cleanup_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    db._local = type(db._local)()
    db.init_db()

    from app.plugin_runtime.magpie import registry as magpie_registry
    from app.plugin_runtime.wasm import registry as wasm_registry

    magpie_registry.put_installed("magpie:@x/idle", {
        "id": "magpie:@x/idle", "name": "@x/idle", "title": "Idle",
        "version": "1.0.0", "runtime": "magpie", "source": "magpie",
        "providers": ["idle-provider"], "capabilities": [],
        "enabled": True, "path": "magpie/plugins/idle", "sourceRef": {},
    })
    magpie_registry.put_installed("magpie:@x/busy", {
        "id": "magpie:@x/busy", "name": "@x/busy", "title": "Busy",
        "version": "1.0.0", "runtime": "magpie", "source": "magpie",
        "providers": ["busy-provider"], "capabilities": [],
        "enabled": True, "path": "magpie/plugins/busy", "sourceRef": {},
    })
    magpie_registry.put_installed("magpie:@x/off", {
        "id": "magpie:@x/off", "name": "@x/off", "title": "Off",
        "version": "1.0.0", "runtime": "magpie", "source": "magpie",
        "providers": ["off-provider"], "capabilities": [],
        "enabled": False, "path": "magpie/plugins/off", "sourceRef": {},
    })
    wasm_registry.put_installed({
        "id": "agent2api-wasm-idle", "provider": "idle-wasm",
        "label": "Idle Wasm", "version": "0.1", "enabled": True,
        "wasmPath": str(root / "idle.wasm"), "origins": [],
    })

    from app.platforms import installed as installed_store
    from app.platforms._registry import reset_cache

    installed_store.save_installed(["workbuddy", "opencode-zen"])
    reset_cache()
    try:
        yield root
    finally:
        reset_cache()


def _make_user() -> str:
    db.create_user("u1", "p", is_admin=1)
    return db.list_users()[0]["id"]


def _candidate_ids(payload: dict) -> set[str]:
    return {c["id"] for c in payload["candidates"]}


def test_dry_run_lists_accountless_plugins(cleanup_env):
    from app.plugin_market import service

    uid = _make_user()
    # busy-provider 有账号 → magpie:@x/busy 保留；其余无账号 → 候选
    db.create_account(uid, "magpie-busy-provider", "Busy", "",
                      {"accessToken": "t"}, "root:magpie-busy-provider")

    preview = service.cleanup_unused(dry_run=True)
    ids = _candidate_ids(preview)
    assert "magpie:@x/idle" in ids
    assert "agent2api-wasm-idle:agent2api-wasm-idle" in ids or any(
        i.startswith("agent2api-wasm") for i in ids)
    assert "native:workbuddy" in ids
    assert "magpie:@x/busy" not in ids
    assert "magpie:@x/off" not in ids


def test_cleanup_removes_only_idle_and_keeps_accounts(cleanup_env):
    from app.plugin_market import service
    from app.plugin_runtime.magpie import registry as magpie_registry
    from app.plugin_runtime.wasm import registry as wasm_registry

    uid = _make_user()
    db.create_account(uid, "magpie-busy-provider", "Busy", "",
                      {"accessToken": "t"}, "root:magpie-busy-provider")

    result = service.cleanup_unused()
    removed = {r["id"] for r in result["removed"]}
    assert "magpie:@x/idle" in removed
    assert "magpie:@x/busy" not in removed
    assert result["failed"] == []
    assert magpie_registry.get_installed("magpie:@x/busy") is not None
    assert magpie_registry.get_installed("magpie:@x/idle") is None
    assert wasm_registry.list_installed() == []
    # 停用的动态插件不被清理顺手删掉
    assert magpie_registry.get_installed("magpie:@x/off") is not None
    # 账号原样保留
    assert db.list_accounts(uid)


def test_virtual_platform_exempt(cleanup_env):
    """zen 无账号是设计行为（virtual），不进候选。"""
    from app.plugin_market import service

    preview = service.cleanup_unused(dry_run=True)
    assert "native:opencode-zen" not in _candidate_ids(preview)


def test_cleanup_purges_aggregate_route_members(cleanup_env):
    """清理插件后，聚合路由里指向被清理平台的成员必须同步摘除。"""
    from app.plugin_market import service

    uid = _make_user()
    db.create_account(uid, "magpie-busy-provider", "Busy", "",
                      {"accessToken": "t"}, "root:magpie-busy-provider")

    # 两个入口：一个手动方式挂着将被清理平台（workbuddy / magpie-idle-provider /
    # wasm-idle-wasm）与保留平台（magpie-busy-provider）的成员；一个规则方式。
    eid = db.create_entry_model(uid, "router")
    db.add_entry_member(eid, uid, "workbuddy", "glm-5.3")
    db.add_entry_member(eid, uid, "magpie-idle-provider", "gpt-x")
    db.add_entry_member(eid, uid, "wasm-idle-wasm", "claude-y")
    db.add_entry_member(eid, uid, "magpie-busy-provider", "keep-me")

    service.cleanup_unused()
    left = [(m["platform"], m["model"])
            for m in db.list_entry_members(eid, uid)]
    assert left == [("magpie-busy-provider", "keep-me")]


def test_platform_removed_covers_manual_and_rule_entries(cleanup_env):
    """卸载插件 → 聚合路由成员同步摘除（手动方式直接删；规则方式摘完重排）。"""
    from app.plugin_market import service

    uid = _make_user()
    manual = db.create_entry_model(uid, "manual-entry")
    db.add_entry_member(manual, uid, "workbuddy", "glm-5.3")
    db.add_entry_member(manual, uid, "magpie-busy-provider", "keep")

    rule = db.create_entry_model(uid, "rule-entry")
    db.update_entry_model(rule, uid, member_mode="rule",
                          member_rules="workbuddy/*")
    db.add_entry_member(rule, uid, "workbuddy", "glm-5.3")

    service.uninstall("native:workbuddy", uid)
    assert [(m["platform"], m["model"])
            for m in db.list_entry_members(manual, uid)] == [
        ("magpie-busy-provider", "keep")]
    # 规则方式摘完重排：平台已卸载，规则不会再把它加回来
    assert db.list_entry_members(rule, uid) == []
