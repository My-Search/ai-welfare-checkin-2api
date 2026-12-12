"""聚合路由规则成员 + 平台优先级的回归。

规则方式不是前端假动作：成员由 ``entry_sync`` 按目录对账，顺序先按账号管理
页保存的平台优先级。这里锁住「优先级排序 / 增删对账 / 拉取失败只增不删 /
规则方式拒绝手改」四条边界。
"""
from pathlib import Path

import pytest

from app import config, db, platforms as platform_registry
from app.services import platform_order
from app.services.proxy import catalog, entry_sync


def _reset_db(monkeypatch, tmp_path: Path) -> str:
    """把库指到临时目录并建一个用户；返回 uid。"""
    conn = getattr(db._local, "conn", None)
    if conn is not None:
        conn.close()
        db._local.conn = None
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.init_db()
    db.create_user("u", "x")
    with db.db() as c:
        return c.execute("SELECT id FROM users WHERE username='u'").fetchone()["id"]


def _patch_catalog(monkeypatch, platforms, models):
    """把该用户的平台清单与各平台目录换成测试数据。"""
    monkeypatch.setattr(catalog, "user_platforms",
                        lambda uid: tuple(platforms))
    monkeypatch.setattr(catalog, "platform_label", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_prefix", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_entries", lambda uid, p: models[p])
    monkeypatch.setattr(catalog, "dynamic_models",
                        lambda uid, p, force=False: [])
    monkeypatch.setattr(catalog, "refresh_platforms",
                        lambda uid, plats: {})


def test_platform_priority_roundtrip(monkeypatch, tmp_path):
    uid = _reset_db(monkeypatch, tmp_path)
    db.reorder_user_platforms(uid, ["trae", "workbuddy"])
    assert db.list_user_platform_order(uid) == ["trae", "workbuddy"]
    # 未显式排序的平台保持原顺序排在后面；删掉的平台不占名额
    ordered = platform_order.ordered(uid, ["workbuddy", "trae", "qoder", "zen"])
    assert ordered == ["trae", "workbuddy", "qoder", "zen"]


def test_parse_rules():
    rules = entry_sync.parse_rules(
        "workbuddy/*\n# 注释\n\n*/glm-*\ntrae\nkimi\n")
    assert [(r.platform, r.model, r.bare) for r in rules] == [
        ("workbuddy", "*", False),
        ("*", "glm-*", False),
        ("trae", "*", True),
        ("kimi", "*", True),
    ]
    assert entry_sync.validate_rules("workbuddy/*\r\n") == "workbuddy/*"
    assert entry_sync.validate_rules("") == ""      # 空规则 = 没有成员


def test_sync_orders_by_platform_priority(monkeypatch, tmp_path):
    uid = _reset_db(monkeypatch, tmp_path)
    db.reorder_user_platforms(uid, ["trae", "workbuddy"])

    labels = {"workbuddy": "WorkBuddy", "trae": "Trae"}
    models = {
        "workbuddy": {"source": "dynamic", "models": [
            {"id": "wb-a"}, {"id": "glm-1"}, {"id": "glm-2"}]},
        "trae": {"source": "dynamic", "models": [
            {"id": "tr-b"}, {"id": "tr-a"}]},
    }
    monkeypatch.setattr(catalog, "user_platforms",
                        lambda uid: tuple(platform_order.ordered(
                            uid, ["workbuddy", "trae"])))
    monkeypatch.setattr(catalog, "platform_label",
                        lambda uid, p: labels.get(p, p))
    monkeypatch.setattr(catalog, "model_prefix", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_entries", lambda uid, p: models[p])
    monkeypatch.setattr(catalog, "dynamic_models",
                        lambda uid, p, force=False: [])

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="workbuddy/glm-*\ntrae/*")
    out = entry_sync.sync_entry(uid, eid)
    assert out["added"] == 4 and out["removed"] == 0
    members = db.list_entry_members(eid, uid)
    assert [(m["platform"], m["model"]) for m in members] == [
        ("trae", "tr-b"),
        ("trae", "tr-a"),
        ("workbuddy", "glm-1"),
        ("workbuddy", "glm-2"),
    ]
    # 上次同步摘要落库，管理页刷新后仍能看到
    entry = db.get_entry_model(eid, uid)
    assert entry["last_synced_at"]
    assert "新增 4" in entry["last_sync_summary"]


def test_sync_reconciles_when_model_list_is_authoritative(monkeypatch, tmp_path):
    uid = _reset_db(monkeypatch, tmp_path)
    state = {"models": [{"id": "a"}, {"id": "b"}]}
    monkeypatch.setattr(catalog, "user_platforms", lambda uid: ("workbuddy",))
    monkeypatch.setattr(catalog, "platform_label", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_prefix", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_entries", lambda uid, p: {
        "source": "dynamic", "models": state["models"]})
    monkeypatch.setattr(catalog, "dynamic_models",
                        lambda uid, p, force=False: [])

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="workbuddy/*")
    entry_sync.sync_entry(uid, eid)
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["a", "b"]

    state["models"] = [{"id": "b"}, {"id": "c"}]
    out = entry_sync.sync_entry(uid, eid)
    assert (out["added"], out["removed"], out["total"]) == (1, 1, 2)
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["b", "c"]


def test_full_sync_drops_platform_when_rules_narrow(
        monkeypatch, tmp_path):
    uid = _reset_db(monkeypatch, tmp_path)
    models = {
        "workbuddy": {"source": "dynamic", "models": [{"id": "wb"}]},
        "trae": {"source": "dynamic", "models": [{"id": "tr"}]},
    }
    monkeypatch.setattr(catalog, "user_platforms",
                        lambda uid: ("workbuddy", "trae"))
    monkeypatch.setattr(catalog, "platform_label", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_prefix", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_entries", lambda uid, p: models[p])
    monkeypatch.setattr(catalog, "refresh_platforms",
                        lambda uid, plats: {})

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="workbuddy/*\ntrae/*")
    entry_sync.sync_entry(uid, eid)
    assert [m["platform"] for m in db.list_entry_members(eid, uid)] == [
        "workbuddy", "trae"]

    # 规则收窄为只用 trae：workbuddy 不在命中集合里也必须被对账移除
    db.update_entry_model(eid, uid, member_rules="trae/*")
    out = entry_sync.sync_entry(uid, eid)
    assert out["removed"] == 1
    assert [(m["platform"], m["model"])
            for m in db.list_entry_members(eid, uid)] == [("trae", "tr")]


def test_sync_keeps_members_when_catalog_is_fallback_or_empty(
        monkeypatch, tmp_path):
    uid = _reset_db(monkeypatch, tmp_path)
    state = {"source": "static", "models": [{"id": "b"}]}
    monkeypatch.setattr(catalog, "user_platforms", lambda uid: ("workbuddy",))
    monkeypatch.setattr(catalog, "platform_label", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_prefix", lambda uid, p: p)
    monkeypatch.setattr(catalog, "model_entries",
                        lambda uid, p: {"source": state["source"],
                                        "models": state["models"]})
    monkeypatch.setattr(catalog, "dynamic_models",
                        lambda uid, p, force=False: [])

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="workbuddy/*")
    db.add_entry_member(eid, uid, "workbuddy", "a", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "b", sort_order=1)

    out = entry_sync.sync_entry(uid, eid)          # 拉取失败回退静态表 → 只增不删
    assert out["removed"] == 0
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["a", "b"]

    state["source"], state["models"] = "none", []
    out = entry_sync.sync_entry(uid, eid)          # 目录为空 → 保留现有成员
    assert out["removed"] == 0
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["a", "b"]


def test_bare_keyword_matches_model_names_across_platforms(
        monkeypatch, tmp_path):
    """不写 / 的关键字按模型名跨平台命中（kimi → 所有 kimi 模型）。"""
    uid = _reset_db(monkeypatch, tmp_path)
    models = {
        "workbuddy": {"source": "static", "models": [
            {"id": "glm-5.3"}, {"id": "kimi-k3"}]},
        "trae": {"source": "dynamic", "models": [
            {"id": "kimi-k2.6"}, {"id": "deepseek-v4"}]},
    }
    _patch_catalog(monkeypatch, ["workbuddy", "trae"], models)

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule", member_rules="kimi")
    db.add_entry_member(eid, uid, "workbuddy", "glm-5.3")   # 不命中，应移除

    out = entry_sync.sync_entry(uid, eid)
    assert (out["added"], out["removed"], out["total"]) == (2, 1, 2)
    assert [(m["platform"], m["model"])
            for m in db.list_entry_members(eid, uid)] == [
        ("workbuddy", "kimi-k3"),
        ("trae", "kimi-k2.6"),
    ]


def test_sync_removes_non_matching_members_even_on_fallback(
        monkeypatch, tmp_path):
    """回退静态表只影响「加入」：不命中的成员照样移除，不残留。"""
    uid = _reset_db(monkeypatch, tmp_path)
    models = {"workbuddy": {"source": "static", "models": [
        {"id": "glm-1"}]}}
    _patch_catalog(monkeypatch, ["workbuddy"], models)

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="workbuddy/glm-*")
    db.add_entry_member(eid, uid, "workbuddy", "glm-1", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "kimi-1", sort_order=1)

    out = entry_sync.sync_entry(uid, eid)
    assert (out["added"], out["removed"], out["total"]) == (0, 1, 1)
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["glm-1"]


def test_empty_rules_clear_members(monkeypatch, tmp_path):
    """空规则 = 没有命中任何模型：手动同步清空成员。"""
    uid = _reset_db(monkeypatch, tmp_path)
    models = {"workbuddy": {"source": "dynamic", "models": [
        {"id": "a"}, {"id": "b"}]}}
    _patch_catalog(monkeypatch, ["workbuddy"], models)

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule", member_rules="")
    db.add_entry_member(eid, uid, "workbuddy", "a", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "b", sort_order=1)

    out = entry_sync.sync_entry(uid, eid)
    assert (out["removed"], out["total"]) == (2, 0)
    assert db.list_entry_members(eid, uid) == []
    entry = db.get_entry_model(eid, uid)
    assert "移除 2" in entry["last_sync_summary"]


def test_rule_matches_registered_platform_alias(monkeypatch, tmp_path):
    """规则平台侧与直连前缀同源：codebuddy/cbcn 等别名也能命中。"""
    uid = _reset_db(monkeypatch, tmp_path)
    # 临时 DATA_DIR 没有 installed_platforms.json；这里直接查平台包清单，
    # 让别名（spec.aliases）参与匹配。
    monkeypatch.setattr(
        platform_registry, "get",
        lambda key: next((p for p in platform_registry.available_platforms()
                          if p.key == key), None))
    models = {"workbuddy": {"source": "dynamic", "models": [
        {"id": "kimi-k3"}, {"id": "glm-5.3"}]}}
    _patch_catalog(monkeypatch, ["workbuddy"], models)

    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule",
                          member_rules="codebuddy/kimi-*")
    out = entry_sync.sync_entry(uid, eid)
    assert out["added"] == 1
    assert [m["model"] for m in db.list_entry_members(eid, uid)] == ["kimi-k3"]


def test_platform_joined_syncs_bare_keyword_entry(monkeypatch, tmp_path):
    """裸关键字可能命中任何平台：新平台加入也要跑一次局部同步。"""
    uid = _reset_db(monkeypatch, tmp_path)
    eid = db.create_entry_model(uid, "router")
    db.update_entry_model(eid, uid, member_mode="rule", member_rules="kimi")

    calls = []
    monkeypatch.setattr(entry_sync, "sync_entry",
                        lambda uid, eid, **kw: calls.append((eid, kw)) or {})
    entry_sync._platform_joined_worker(uid, "trae")
    assert calls and calls[0][1]["platforms"] == {"trae"}


def test_rule_mode_rejects_manual_add():
    from app.routers import entry_router

    with pytest.raises(Exception):
        entry_router._assert_manual_member_mode({"member_mode": "rule"})
    # 手动方式不拦
    entry_router._assert_manual_member_mode({"member_mode": "manual"})