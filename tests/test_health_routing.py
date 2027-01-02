"""聚合路由「健康值」策略 + 成员级模型冷却跳过 的回归测试。

覆盖：
- 成员统计滚动窗口：只保留最近 30 个样本，成功率优先、TTFB/TPS 只统计成功样本；
- 健康值排序：未知样本先采样，随后 成功率↓ → 首字节↑ → tps↑，并列保持原顺序；
- 同账号某模型失败只冷却该模型；同平台某模型全部账号不可用时只跳过该成员，
  同平台其它模型仍可路由，且跳过不污染成员失败样本；
- 迁移后的 recent_json 正常落库。
"""
import asyncio
import json
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="health-routing-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config as _config  # noqa: E402
from app import db  # noqa: E402
from app.db import core as _db_core  # noqa: E402


def _close_thread_conn():
    conn = getattr(_db_core._local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _db_core._local.conn = None


@pytest.fixture(autouse=True)
def _temp_db(monkeypatch):
    monkeypatch.setattr(_config, "DATA_DIR", TMP)
    monkeypatch.setattr(_config, "DB_PATH", TMP / "t.db")
    monkeypatch.setattr(_config, "AUTHS_DIR", TMP / "auths")
    monkeypatch.setattr(_config, "LOG_DIR", TMP / "logs")
    _close_thread_conn()
    db.init_db()
    yield
    _close_thread_conn()


from app.services.proxy import member_stats, pool, routing, service  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_pool():
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()
        pool._affinity.clear()
        pool._in_use.clear()
        pool._platform_in_use.clear()
    yield
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()
        pool._affinity.clear()
        pool._in_use.clear()
        pool._platform_in_use.clear()


@pytest.fixture()
def uid():
    name = f"health-{uuid.uuid4().hex[:8]}"
    db.create_user(name, "x", is_admin=1)
    with db.db() as c:
        return c.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]


def new_account(uid_, name, platform="codearts"):
    return db.create_account(uid_, platform, name, name,
                             {"accessToken": "t"}, None, enabled=1)


def test_recent_window_keeps_last_30_and_metrics(uid):
    aid = new_account(uid, "a1")
    eid = db.create_entry_model(uid, "health-window")
    mid = db.add_entry_member(eid, uid, "codearts", "m1")
    member_stats.reset(eid, uid)

    for _ in range(5):
        member_stats.note_result(uid, eid, mid, ok=False, error="boom")
    for i in range(30):
        member_stats.note_result(uid, eid, mid, ok=True,
                                 ttfb_ms=100 + i, speed_tps=10 + i)
    st = member_stats.snapshot(uid, eid, True)[mid]
    assert st["recent_samples"] == 30
    assert st["recent_success"] == 30
    assert st["recent_success_rate"] == 1.0
    assert st["recent_ttfb_ms"] == pytest.approx(114.5)
    assert st["recent_speed_tps"] == pytest.approx(24.5)

    # 再失败一次：最早的一条成功样本被移出窗口，成功率/首字节/tps 同步更新
    member_stats.note_result(uid, eid, mid, ok=False, error="late")
    st = member_stats.snapshot(uid, eid, True)[mid]
    assert st["recent_samples"] == 30
    assert st["recent_success"] == 29
    assert st["recent_success_rate"] == pytest.approx(round(29 / 30, 4))
    assert st["recent_ttfb_ms"] == pytest.approx(115.0)
    assert st["recent_speed_tps"] == pytest.approx(25.0)
    # 触发一次落盘节流后，DB 里的 recent_json 是完整的 30 条窗口
    member_stats._WRITTEN[(eid, mid)] = 0.0
    member_stats.snapshot(uid, eid, flush=True)
    rows = db.list_entry_member_stats(uid, eid)
    row = next(r for r in rows if r["member_id"] == mid)
    assert len(json.loads(row["recent_json"])) == 30
    assert aid


def test_recent_json_persisted_on_first_sample(uid):
    new_account(uid, "a1")
    eid = db.create_entry_model(uid, "health-db")
    mid = db.add_entry_member(eid, uid, "codearts", "m1")
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, mid, ok=True, ttfb_ms=42.0, speed_tps=7.5)
    row = next(r for r in db.list_entry_member_stats(uid, eid)
               if r["member_id"] == mid)
    samples = json.loads(row["recent_json"])
    assert samples == [[1, 42.0, 7.5]]


def test_health_routing_sort_order():
    def member(mid):
        return {"id": mid, "platform": "p", "model": mid,
                "enabled": 1, "sort_order": 0, "weight": 1}

    entry = {"id": "entry-health", "routing_mode": routing.ROUTING_HEALTH,
             "members": [member(x) for x in ("a", "b", "c", "d", "u", "b2")]}
    stats = {
        "a": {"recent_samples": 30, "recent_success_rate": 0.9,
              "recent_ttfb_ms": 50.0, "recent_speed_tps": 99.0},
        "b": {"recent_samples": 30, "recent_success_rate": 1.0,
              "recent_ttfb_ms": 300.0, "recent_speed_tps": 10.0},
        "b2": {"recent_samples": 30, "recent_success_rate": 1.0,
               "recent_ttfb_ms": 300.0, "recent_speed_tps": 10.0},
        "c": {"recent_samples": 30, "recent_success_rate": 1.0,
              "recent_ttfb_ms": 300.0, "recent_speed_tps": 30.0},
        "d": {"recent_samples": 30, "recent_success_rate": 1.0,
              "recent_ttfb_ms": 200.0, "recent_speed_tps": 5.0},
        "u": {"recent_samples": 0},
    }
    ordered = [m["id"] for m, _ in routing.order_members(entry, stats=stats)]
    # 未知样本先采样；成功率相同先比首字节，再比 tps；并列按原顺序
    assert ordered == ["u", "d", "c", "b", "b2", "a"]


def test_health_routing_uses_snapshot_and_mode_validation(uid):
    new_account(uid, "a1")
    eid = db.create_entry_model(uid, "health-live", routing_mode="ordered")
    m1 = db.add_entry_member(eid, uid, "codearts", "m1", sort_order=0)
    m2 = db.add_entry_member(eid, uid, "codearts", "m2", sort_order=1)
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, m1, ok=True, ttfb_ms=80, speed_tps=20)
    member_stats.note_result(uid, eid, m2, ok=False, error="fail")
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_HEALTH)
    entry = db.get_entry_model(eid, uid)
    entry["members"] = db.list_entry_members(eid, uid)
    ordered = [m["id"] for m, _ in routing.order_members(entry, user_id=uid)]
    assert ordered == [m1, m2]
    assert routing.routing_mode_of(entry) == routing.ROUTING_HEALTH
    from app.routers.entry_router import _validate_routing_mode
    assert _validate_routing_mode({"routing_mode": "health"}) == routing.ROUTING_HEALTH


def test_model_cooldown_skips_only_that_member_model(uid, monkeypatch):
    aid = new_account(uid, "a1")
    eid = db.create_entry_model(uid, "agg-model-skip", routing_mode="ordered")
    m1 = db.add_entry_member(eid, uid, "codearts", "m1", sort_order=0)
    m2 = db.add_entry_member(eid, uid, "codearts", "m2", sort_order=1)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "agg-model-skip")

    # 同一账号：m1 失败只冷却 m1，m2 仍可用
    pool.note_error(aid, pool.ERR_PLAN_LIMIT, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1") is None
    assert pool.pick("codearts", user_id=uid, model="m2")["id"] == aid

    members = entry["members"]
    av = pool.member_availability_map(uid, members)
    assert av[m1]["state"] == pool.PLATFORM_CIRCUIT_OPEN
    assert av[m2]["state"] == pool.PLATFORM_AVAILABLE
    ordered = [m["id"] for m, _ in routing.order_members(
        entry, availability=av, user_id=uid)]
    assert ordered == [m2]

    called = []

    async def fake_run_once(platform, account, body, stream, model_meta=None,
                            user_id="", model=""):
        called.append((platform, body.get("model")))
        return {"ok": True, "result": {"usage": {"completion_tokens": 2}},
                "ttfb_ms": 10.0}

    monkeypatch.setattr(service, "_run_once", fake_run_once)
    api_key = {"id": "k1", "name": "health-key", "user_id": uid}
    out = asyncio.run(service.chat_completions(
        {"model": "agg-model-skip",
         "messages": [{"role": "user", "content": "hi"}]},
        {}, api_key))
    assert out.get("result") is not None
    assert called == [("codearts", "m2")]
    # 被跳过的 m1 不记成员失败样本
    st = member_stats.snapshot(uid, eid)
    assert (st.get(m1) or {}).get("attempts", 0) == 0
    assert (st.get(m2) or {}).get("attempts", 1) == 1


def test_no_account_member_skipped_without_failure_sample(uid, monkeypatch):
    new_account(uid, "a1", "codearts")
    eid = db.create_entry_model(uid, "agg-no-account", routing_mode="ordered")
    ghost = db.add_entry_member(eid, uid, "workbuddy", "ghost", sort_order=0)
    real = db.add_entry_member(eid, uid, "codearts", "m2", sort_order=1)
    routing.invalidate(uid)
    called = []

    async def fake_run_once(platform, account, body, stream, model_meta=None,
                            user_id="", model=""):
        called.append((platform, body.get("model")))
        return {"ok": True, "result": {"usage": {"completion_tokens": 1}},
                "ttfb_ms": 5.0}

    monkeypatch.setattr(service, "_run_once", fake_run_once)
    api_key = {"id": "k1", "name": "health-key", "user_id": uid}
    out = asyncio.run(service.chat_completions(
        {"model": "agg-no-account",
         "messages": [{"role": "user", "content": "hi"}]},
        {}, api_key))
    assert out.get("result") is not None
    assert called == [("codearts", "m2")]
    st = member_stats.snapshot(uid, eid)
    assert (st.get(ghost) or {}).get("attempts", 0) == 0
    assert (st.get(real) or {}).get("attempts", 1) == 1


def test_unsampled_member_defaults_are_optimistic(uid):
    """未试过的成员按 100% / 0ms / 0 tok/s 展示与排序，避免从未被采样。"""
    from app.routers.entry_router import _empty_stats

    empty = _empty_stats()
    assert empty["recent_samples"] == 0
    assert empty["recent_success_rate"] == 1.0
    assert empty["recent_ttfb_ms"] == 0.0
    assert empty["recent_speed_tps"] == 0.0

    # 入库一行但窗口为空（如历史数据/重置后）也按同一套默认值展示
    raw = member_stats._blank()
    raw["attempts"] = 1
    row = member_stats._public(raw)
    assert row["recent_samples"] == 0
    assert row["recent_success_rate"] == 1.0
    assert row["recent_ttfb_ms"] == 0.0
    assert row["recent_speed_tps"] == 0.0

    # 窗口有样本后以真实样本为准：全失败 = 0%，首字节/速度没有有效样本
    aid = new_account(uid, "a1")
    eid = db.create_entry_model(uid, "health-default")
    mid = db.add_entry_member(eid, uid, "codearts", "m1")
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, mid, ok=False, error="boom")
    st = member_stats.snapshot(uid, eid, True)[mid]
    assert st["recent_samples"] == 1
    assert st["recent_success_rate"] == 0.0
    assert st["recent_ttfb_ms"] is None
    assert st["recent_speed_tps"] is None
    assert aid


def test_health_probe_retries_stale_degraded_member(monkeypatch):
    """成功率未满 100% 的成员超过复检间隔后优先复检一次，不会长期垫底。"""
    def member(mid):
        return {"id": mid, "platform": "p", "model": mid,
                "enabled": 1, "sort_order": 0, "weight": 1}

    entry = {"id": "entry-probe", "routing_mode": routing.ROUTING_HEALTH,
             "members": [member("ok"), member("bad")]}
    now = 10000.0
    monkeypatch.setattr(routing.time, "time", lambda: now)

    def stats(bad_last, bad_rate=0.0, bad_ttfb=None, bad_tps=None):
        return {
            "ok": {"recent_samples": 30, "recent_success_rate": 1.0,
                   "recent_ttfb_ms": 100.0, "recent_speed_tps": 50.0,
                   "last_at": now - 10},
            "bad": {"recent_samples": 30, "recent_success_rate": bad_rate,
                    "recent_ttfb_ms": bad_ttfb, "recent_speed_tps": bad_tps,
                    "last_at": bad_last},
        }

    # 刚失败过：按正常健康值排在 100% 成员之后
    ordered = [m["id"] for m, _ in routing.order_members(
        entry, stats=stats(now - 10))]
    assert ordered == ["ok", "bad"]

    # 超过复检间隔：优先复检一次（即使成功率是 0%）
    ordered = [m["id"] for m, _ in routing.order_members(
        entry, stats=stats(now - routing.HEALTH_PROBE_INTERVAL - 1))]
    assert ordered == ["bad", "ok"]

    # 部分成功的成员长期未尝试同样会复检；刚试过则恢复正常排序
    stale = stats(now - routing.HEALTH_PROBE_INTERVAL - 1, bad_rate=0.5,
                  bad_ttfb=500.0, bad_tps=10.0)
    assert [m["id"] for m, _ in routing.order_members(entry, stats=stale)] == ["bad", "ok"]
    fresh = stats(now - 10, bad_rate=0.5, bad_ttfb=500.0, bad_tps=10.0)
    assert [m["id"] for m, _ in routing.order_members(entry, stats=fresh)] == ["ok", "bad"]
