"""插件市场「一键清理无账号插件」的判定契约。

锁死三条：
- 无账号的已安装平台插件 → 进入候选并可被清理；
- 有账号的插件保留；virtual 平台（zen）无账号也豁免；
- 清理/卸载后聚合路由里指向被移除平台的成员同步摘除。
"""
import pytest

from app import config, db
from app import platforms as platform_registry
from app.platforms import installed as installed_store
from app.platforms._registry import reset_cache


@pytest.fixture
def cleanup_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.reset_connections()
    db.init_db()
    db.create_user("admin", "x", 1)
    uid = db.get_user_by_name("admin")["id"]
    installed_store.save_installed(["workbuddy", "trae", "opencode-zen"])
    reset_cache()
    try:
        yield uid
    finally:
        reset_cache()
        db.reset_connections()


def test_dry_run_lists_only_idle_plugins(cleanup_env):
    from app.plugin_market import service

    uid = cleanup_env
    # trae 有账号 → 保留；zen 是 virtual → 豁免；workbuddy 无账号 → 候选
    db.create_account(uid, "trae", "Trae 账号", "", {"accessToken": "t"}, None)
    preview = service.cleanup_unused(dry_run=True)
    ids = {c["id"] for c in preview["candidates"]}
    assert ids == {"native:workbuddy"}
    assert preview["kept"] == 2


def test_cleanup_removes_only_idle_and_keeps_accounts(cleanup_env):
    from app.plugin_market import service

    uid = cleanup_env
    db.create_account(uid, "trae", "Trae 账号", "", {"accessToken": "t"}, None)

    result = service.cleanup_unused()
    removed = {r["id"] for r in result["removed"]}
    assert removed == {"native:workbuddy"}
    assert result["failed"] == []
    assert "workbuddy" not in installed_store.load_installed()
    assert "trae" in installed_store.load_installed()
    assert "opencode-zen" in installed_store.load_installed()
    assert platform_registry.get("workbuddy") is None
    assert platform_registry.get("trae") is not None
    # 有账号的平台不被动到
    assert [a["platform"] for a in db.list_accounts(uid)] == ["trae"]


def test_cleanup_purges_aggregate_route_members(cleanup_env):
    """清理插件后，聚合路由里指向被清理平台的成员必须同步摘除。"""
    from app.plugin_market import service

    uid = cleanup_env
    db.create_account(uid, "trae", "Trae 账号", "", {"accessToken": "t"}, None)
    manual = db.create_entry_model(uid, "manual-entry")
    db.add_entry_member(manual, uid, "workbuddy", "glm-5.3")
    db.add_entry_member(manual, uid, "trae", "keep-me")

    service.cleanup_unused()
    left = [(m["platform"], m["model"])
            for m in db.list_entry_members(manual, uid)]
    assert left == [("trae", "keep-me")]


def test_platform_removed_covers_manual_and_rule_entries(cleanup_env):
    """卸载插件 → 聚合路由成员同步摘除（手动方式直接删；规则方式摘完重排）。"""
    from app.plugin_market import service

    uid = cleanup_env
    manual = db.create_entry_model(uid, "manual-entry")
    db.add_entry_member(manual, uid, "workbuddy", "glm-5.3")
    db.add_entry_member(manual, uid, "trae", "keep")

    rule = db.create_entry_model(uid, "rule-entry")
    db.update_entry_model(rule, uid, member_mode="rule",
                          member_rules="workbuddy/*")
    db.add_entry_member(rule, uid, "workbuddy", "glm-5.3")

    service.uninstall("native:workbuddy", uid)
    assert [(m["platform"], m["model"])
            for m in db.list_entry_members(manual, uid)] == [
        ("trae", "keep")]
    # 规则方式摘完重排：平台已卸载，规则不会再把它加回来
    assert db.list_entry_members(rule, uid) == []