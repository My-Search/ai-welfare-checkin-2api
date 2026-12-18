"""账号并发限制（插件 spec 默认 + 账号级覆盖）的调度回归。

不联网：只用内存状态机 + 落库的账号/额度快照。

覆盖：
- spec 契约：PlatformSpec.max_concurrency 缺省 0（不限）、codearts/zcode 声明 3；
- 账号级覆盖：accounts.max_concurrency 为空=跟随插件默认，0=不限，>0=硬上限；
- pick 主链路：满载账号被跳过（溢到其它账号）、全部满载时回落选一个
  满载账号（软上限，带 _overloaded 标注）、额度耗尽账号不参与回落；
- acquire/release 成对的全局计数（含虚拟账号的平台级计数）与异常归零；
- 平台可用性快照：**满载不算不可用**（并发满载仍 available，只是并发满载集合
  单列）；只有登录失效/账号风控/本模型真实失败冷却才判 circuit_open；
- 模型级冷却：同账号 m1 失败只冷却 m1；额度快照 0 不触发冷却；
- 聚合路由 order_members：顺序模式把满载成员排到队尾、全员满载保序；粘性模式
  不重排（严格按会话算出的顺序）；
- Trae 双通道计数互不干扰（solo 满 work 仍可选）。
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="conc-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config as _config  # noqa: E402
from app import db  # noqa: E402
from app.db import core as _db_core  # noqa: E402


def _close_thread_conn():
    """断开当前线程缓存连接，下一次访问按当前 config.DB_PATH 重连。"""
    conn = getattr(_db_core._local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _db_core._local.conn = None


@pytest.fixture(autouse=True)
def _temp_db(monkeypatch):
    """每个用例切到独立的临时 SQLite，测完还原 config 与连接。

    tests/conftest.py 导入 app.platforms.base 时会先加载 app.config，模块顶部的
    os.environ 此时已经太晚（config 在 import 时就把 DB_PATH 定死为真实
    data/checkin.db）；之前因此在真实库里留下数百个 conc-* 测试用户
    （2026-12-17 清理）。这里用 monkeypatch 逐用例切换，既不污染真实库，也不影响
    其它依赖真实安装平台清单的测试模块。
    """
    monkeypatch.setattr(_config, "DATA_DIR", TMP)
    monkeypatch.setattr(_config, "DB_PATH", TMP / "t.db")
    monkeypatch.setattr(_config, "AUTHS_DIR", TMP / "auths")
    monkeypatch.setattr(_config, "LOG_DIR", TMP / "logs")
    _close_thread_conn()
    db.init_db()
    yield
    _close_thread_conn()

from app.platforms._registry import PlatformSpec  # noqa: E402
from app.platforms import available  # noqa: E402
from app.services.proxy import pool, routing  # noqa: E402


def reset_state():
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()
        pool._affinity.clear()
        pool._in_use.clear()
        pool._platform_in_use.clear()


@pytest.fixture(autouse=True)
def _clean():
    reset_state()
    yield
    reset_state()


@pytest.fixture()
def uid():
    """每个测试一个独立用户：账号池按 user_id 隔离，避免跨测试串池。"""
    import uuid
    name = f"conc-{uuid.uuid4().hex[:8]}"
    db.create_user(name, "x", is_admin=1)
    with db.db() as c:
        return c.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]


def new_account(uid_, name, *, platform="codearts") -> str:
    return db.create_account(uid_, platform, name, name,
                             {"accessToken": "t"}, None, enabled=1)


def fill(aid, channel=pool.CH_SOLO, n=1, platform="codearts"):
    """占用 n 个并发槽位（模拟其它请求在途）。"""
    for _ in range(n):
        pool.acquire(aid, channel, platform)


def test_spec_default_zero_means_unlimited():
    assert PlatformSpec(key="x", label="x").max_concurrency == 0


def test_spec_declared_platforms():
    assert available("codearts").spec.max_concurrency == 3
    assert available("zcode").spec.max_concurrency == 3
    # 未声明的平台保持不限
    assert available("workbuddy").spec.max_concurrency == 0


def test_platforms_meta_exposes_max_concurrency():
    import json as _json
    from app.platforms import install, meta
    # meta() 只含已安装平台：测试环境显式安装两个再断言
    install("codearts")
    install("workbuddy")
    by_key = {m["key"]: m for m in meta()}
    assert by_key["codearts"]["maxConcurrency"] == 3
    assert by_key["workbuddy"]["maxConcurrency"] == 0
    assert _json.dumps(by_key["codearts"])  # 序列化无异常


def test_acquire_release_counts_global(uid):
    a1 = new_account(uid, "a1")
    fill(a1, n=2)
    assert pool.account_in_use(a1) == 2
    assert pool.platform_in_use("codearts") == 2
    pool.release(a1, pool.CH_SOLO, "codearts")
    pool.release(a1, pool.CH_SOLO, "codearts")
    assert pool.account_in_use(a1) == 0
    # 计数归零后键被清理
    assert pool._in_use == {}
    assert pool._platform_in_use == {}


def test_pick_skips_full_account(uid):
    """单账号满载 → 自动溢到其它账号（阿杰任务的账号维度）。"""
    a1 = new_account(uid, "full")
    a2 = new_account(uid, "spare")
    fill(a1, n=3)  # codearts 上限 3：a1 已满
    for _ in range(3):
        picked = pool.pick("codearts", user_id=uid)
        assert picked["id"] == a2
        fill(picked["id"], n=1)


def test_pick_falls_back_when_all_full(uid):
    """全部账号满载 → 回落选一个满载账号（软上限，不熔断）。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    fill(a1, n=3)
    fill(a2, n=3)
    picked = pool.pick("codearts", user_id=uid)
    assert picked is not None
    assert picked["id"] in (a1, a2)
    assert picked.get("_overloaded") is True


def test_pick_ignores_quota_snapshot_without_real_failure(uid):
    """额度快照为 0 不再提前排除账号：只有真实调用失败才冷却。"""
    a1 = new_account(uid, "full")
    a2 = new_account(uid, "empty")
    fill(a1, n=3)
    snap = {"ok": True, "remaining": 0, "capacity": 100, "used": 100,
            "quota_parsed": True}
    db.set_account_quota(a2, json.dumps(snap))
    picked = pool.pick("codearts", user_id=uid, model="m1")
    assert picked["id"] == a2


def test_normal_pick_has_no_overloaded_flag(uid):
    a1 = new_account(uid, "a1")
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a1
    assert "_overloaded" not in picked


def test_availability_stays_available_when_all_full(uid):
    """平台全部满载 → 仍 available（满载只是暂态，不是不可用）。

    聚合路由只会把它当作「并发满载」调后顺序，不会跳过成员。
    """
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    snap = pool.platform_availability_map(uid, {"codearts"})
    assert snap["codearts"]["state"] == pool.PLATFORM_AVAILABLE
    assert snap["codearts"]["reason"] == ""
    # 满载另由 platforms_overloaded 表达
    assert pool.platforms_overloaded({"codearts"}, uid) == {"codearts"}
    pool.release(a1, pool.CH_SOLO, "codearts")
    assert pool.platforms_overloaded({"codearts"}, uid) == set()


def test_availability_ok_when_partial_full(uid):
    """部分账号满载不影响平台可用性（满载账号仍是「可用」账号）。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    fill(a1, n=3)
    snap = pool.platform_availability_map(uid, {"codearts"})
    assert snap["codearts"]["state"] == pool.PLATFORM_AVAILABLE
    # 「可用账号」按状态算（冷却/失效/额度耗尽才剔除），满载不算不可用
    assert snap["codearts"]["ready_accounts"] == 2


def test_order_members_moves_overloaded_to_tail(uid):
    """聚合路由：满载平台成员排到队尾（有空位成员时）。"""
    eid = db.create_entry_model(uid, "entry-x")
    db.add_entry_member(eid, uid, "codearts", "m1", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "m2", sort_order=1)
    entry = db.list_entry_models(uid)[0]
    entry["members"] = db.list_entry_members(eid, uid)

    ordered = routing.order_members(entry, user_id=uid,
                                    overloaded={"codearts"})
    assert [m["platform"] for m, _ in ordered] == ["workbuddy", "codearts"]
    # 无满载集合 → 原顺序
    ordered = routing.order_members(entry, user_id=uid)
    assert [m["platform"] for m, _ in ordered] == ["codearts", "workbuddy"]


def test_order_members_keeps_order_when_all_overloaded(uid):
    """全员满载 → 保持原顺序（必须有人接请求，等空位）。"""
    eid = db.create_entry_model(uid, "entry-y")
    db.add_entry_member(eid, uid, "codearts", "m1", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "m2", sort_order=1)
    entry = db.list_entry_models(uid)[0]
    entry["members"] = db.list_entry_members(eid, uid)
    ordered = routing.order_members(entry, user_id=uid,
                                    overloaded={"codearts", "workbuddy"})
    assert [m["platform"] for m, _ in ordered] == ["codearts", "workbuddy"]


def test_platforms_overloaded_global_across_entries(uid):
    """计数全局性：入口模型 A 占满的槽位，对入口模型 B 同样判定满载。"""
    new_account(uid, "a1")
    fill(a1 := pool.pick("codearts", user_id=uid)["id"], n=3)
    assert pool.platforms_overloaded({"codearts"}, uid) == {"codearts"}
    assert pool.platforms_overloaded({"workbuddy"}, uid) == set()
    pool.release(a1, pool.CH_SOLO, "codearts")
    assert pool.platforms_overloaded({"codearts"}, uid) == set()


def test_trae_channels_count_independently(uid):
    """Trae 双通道：solo 满载不影响 work 通道被选中。"""
    a1 = new_account(uid, "trae1", platform="trae")
    fill(a1, pool.CH_SOLO, n=3, platform="trae")  # trae spec 未声明=0，这里走全局上限判定
    # trae 未声明 max_concurrency（0=不限）→ solo 满载不影响选号
    picked = pool.pick("trae", user_id=uid)
    assert picked is not None and picked["_channel"] == pool.CH_SOLO


def test_virtual_platform_overload(uid):
    """无账号平台（zen）：并发上限 0 → 永不判满载。"""
    assert pool.platforms_overloaded({"opencode-zen"}, uid) == set()
    assert pool.pick("opencode-zen", user_id=uid) is not None


def test_status_exposes_max_concurrency(uid):
    new_account(uid, "a1")
    rows = {r["id"]: r for r in pool.status(uid)}
    row = next(iter(rows.values()))
    assert row["max_concurrency"] == 3


def test_order_members_sticky_ignores_overloaded(uid):
    """粘性模式不让位：顺序完全由会话哈希决定，满载集合不参与重排。"""
    eid = db.create_entry_model(uid, "entry-s", routing_mode=routing.ROUTING_STICKY)
    db.add_entry_member(eid, uid, "codearts", "m1", sort_order=0)
    db.add_entry_member(eid, uid, "workbuddy", "m2", sort_order=1)
    entry = db.list_entry_models(uid)[0]
    entry["members"] = db.list_entry_members(eid, uid)
    key = routing.session_sticky_key("sid", {})
    expected = [m["id"] for m in routing.sticky_order(entry["members"], key)]
    got = [m["id"] for m, _ in routing.order_members(
        entry, key, overloaded={"codearts"})]
    assert got == expected
    assert [s for _, s in routing.order_members(
        entry, key, overloaded={"codearts"})] == (
            [routing.ROUTE_STICKY] + [routing.ROUTE_STICKY_FALLBACK]
            * (len(got) - 1))


def test_account_level_override_wins_over_spec(uid):
    """账号级上限 1 覆盖插件默认 3：一个槽位就满载，自动溢到其它账号。"""
    a1 = db.create_account(uid, "codearts", "a1", "a1",
                           {"accessToken": "t"}, None, max_concurrency=1)
    a2 = new_account(uid, "a2")
    fill(a1, n=1)
    assert pool.max_concurrency_of_account(
        {"platform": "codearts", "max_concurrency": 1}) == 1
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a2


def test_account_level_zero_overrides_spec(uid):
    """账号级 0 = 显式不限：即使插件默认 3，也不判满载。"""
    a1 = db.create_account(uid, "codearts", "a1", "a1",
                           {"accessToken": "t"}, None, max_concurrency=0)
    fill(a1, n=3)
    assert pool.max_concurrency_of_account(
        {"platform": "codearts", "max_concurrency": 0}) == 0
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a1 and "_overloaded" not in picked
    assert pool.platforms_overloaded({"codearts"}, uid) == set()


def test_account_level_null_follows_spec_default(uid):
    """未配置（NULL）跟随插件默认：codearts 仍按 3 路。"""
    a1 = new_account(uid, "a1")
    row = db.get_account(a1, uid)
    assert pool.max_concurrency_of_account(row) == 3
    fill(a1, n=3)
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a1 and picked.get("_overloaded") is True


def test_parse_account_concurrency():
    assert pool.parse_account_concurrency(None) is None
    assert pool.parse_account_concurrency("") is None
    assert pool.parse_account_concurrency("  ") is None
    assert pool.parse_account_concurrency(0) == 0
    assert pool.parse_account_concurrency("4") == 4
    assert pool.parse_account_concurrency(pool.MAX_ACCOUNT_CONCURRENCY) == \
        pool.MAX_ACCOUNT_CONCURRENCY
    for bad in ("abc", -1, 1.5, pool.MAX_ACCOUNT_CONCURRENCY + 1):
        with pytest.raises(ValueError):
            pool.parse_account_concurrency(bad)


def test_status_exposes_effective_max_concurrency(uid):
    a1 = db.create_account(uid, "codearts", "a1", "a1",
                           {"accessToken": "t"}, None, max_concurrency=2)
    rows = {r["id"]: r for r in pool.status(uid)}
    assert rows[a1]["max_concurrency"] == 2


# ── 忙码动态收窄（narrow）──────────────────────────────────────────────────
def _reset_narrow():
    with pool._lock:
        pool._narrow.clear()


@pytest.fixture(autouse=True)
def _clean_narrow():
    _reset_narrow()
    yield
    _reset_narrow()


def test_narrow_requires_inflight_ge_2(uid):
    """单发请求被拒不算本机过载：不收窄（对齐上游 narrowed busy<2 返回 False）。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=1)
    assert pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts") is False
    assert pool._narrow == {}


def test_narrow_lowers_limit_and_pick_respects_it(uid):
    """在途 3 路全被拒（打满重问）→ 收窄到 2：第 3 路让位其它账号。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    fill(a1, n=3)
    assert pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts") is True
    with pool._lock:
        assert pool._narrow[(a1, pool.CH_SOLO)]["limit"] == 2
    # a1 已满（在途 3 ≥ 收窄后的 2）→ pick 溢到 a2
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a2


def test_narrow_expires_after_window(uid):
    """NARROW_FOR 到期自动恢复静态上限（挑号不再跳过）。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    # 时间拨到窗口之后：_narrow_limit_locked 应清掉收窄记录
    with pool._lock:
        key = (a1, pool.CH_SOLO)
        pool._narrow[key]["until"] = pool.time.time() - 1
    assert pool._narrow_limit_locked(a1, pool.CH_SOLO, 3, pool.time.time()) == 3
    with pool._lock:
        assert key not in pool._narrow


def test_narrow_min_floor_one(uid):
    """收窄下限 1：在途 2 被拒也至少留 1 路（不会自我封死）。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=2)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    with pool._lock:
        assert pool._narrow[(a1, pool.CH_SOLO)]["limit"] == 1


def test_narrow_never_grows(uid):
    """重复撞墙只在既有收窄值上继续下调，不回弹。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    with pool._lock:
        assert pool._narrow[(a1, pool.CH_SOLO)]["limit"] == 2
    pool.release(a1, pool.CH_SOLO, "codearts")   # 在途降到 2
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    with pool._lock:
        assert pool._narrow[(a1, pool.CH_SOLO)]["limit"] == 1


def test_narrow_skipped_for_unlimited_platform(uid):
    """不限并发平台（max_concurrency=0）没有收窄语义。"""
    a1 = new_account(uid, "a1", platform="workbuddy")
    fill(a1, n=2, platform="workbuddy")
    assert pool.note_busy_narrow(a1, pool.CH_SOLO, "workbuddy") is False


def test_reset_clears_narrow(uid):
    """手动恢复回到出厂可用态：收窄一并清除。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    pool.reset(a1)
    assert pool._narrow == {}


def test_narrow_not_cleared_by_success(uid):
    """收窄账号在降档内成功是常态：一次成功不提前解除（防震荡）。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")
    pool.note_success(a1, pool.CH_SOLO)
    with pool._lock:
        assert (a1, pool.CH_SOLO) in pool._narrow


def test_platform_full_uses_narrowed_limit(uid):
    """收窄参与平台满载判定：唯一账号收窄到 2 路、在途 2 → 平台满载。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    pool.note_busy_narrow(a1, pool.CH_SOLO, "codearts")   # limit = 3-1 = 2
    # 静态上限下未满（2<3），收窄后满（2≥2）
    pool.release(a1, pool.CH_SOLO, "codearts")            # in_use=2
    assert pool.platforms_overloaded({"codearts"}, uid) == {"codearts"}
    # 收窄到期恢复 → 不再满载（_narrow_limit_locked 走真实时钟，直接清记录）
    _reset_narrow()
    assert pool.platforms_overloaded({"codearts"}, uid) == set()


# ── 模型级冷却（只有真实调用失败才冷却）──────────────────────────────────
def test_model_cooldown_is_isolated_per_model(uid):
    """同账号：m1 真实失败后只冷却 m1，m2 仍可正常选中。"""
    a1 = new_account(uid, "a1")
    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == a1

    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")

    assert pool.pick("codearts", user_id=uid, model="m1") is None
    assert pool.pick("codearts", user_id=uid, model="m2")["id"] == a1


def test_quota_snapshot_zero_does_not_create_cooldown(uid):
    """额度快照 0 不是调用失败：不冷却、不阻止选号。"""
    a1 = new_account(uid, "a1")
    db.set_account_quota(a1, json.dumps({
        "ok": True, "remaining": 0, "capacity": 100, "used": 100,
        "quota_parsed": True}))
    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == a1
    state = pool.account_state(a1, platform="codearts")
    assert state["healthy"] and not state["cooling"]
    assert state["cooling_models"] == []


def test_expiry_cleanup_never_refreezes_by_quota(uid):
    """到期清理只清冷却，不会因为额度快照为 0 把账号重新冻住。"""
    a1 = new_account(uid, "a1")
    db.set_account_quota(a1, json.dumps({
        "ok": True, "remaining": 0, "capacity": 100, "used": 100,
        "quota_parsed": True}))
    pool.recheck_expired_cooldowns()
    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == a1


def test_model_cooldown_display_and_reset(uid):
    """账号级展示给出模型明细；手动恢复清空全部模型冷却。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")
    pool.note_error(a1, pool.ERR_SOFT_RATE, model="m2")
    state = pool.account_state(a1, platform="codearts")
    assert state["cooling"] is True and state["partial"] is True
    assert state["cooling_models"] == ["m1", "m2"]
    assert pool.reset(a1) is True
    state = pool.account_state(a1, platform="codearts")
    assert state["cooling_models"] == [] and not state["cooling"]


def test_account_level_restriction_wins_over_model_display(uid):
    """账号级风控封住所有通道时，模型明细不能把账号洗成「部分可用」。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")
    pool.note_error(a1, pool.ERR_RESTRICTED, model="m1")
    state = pool.account_state(a1, platform="codearts")
    assert state["cooling"] is True
    assert state["partial"] is False
    assert state["healthy"] is False
    assert state["cooling_models"] == ["m1"]


def test_platform_availability_is_model_aware(uid):
    """平台熔断按请求模型判定：m1 全冷却时 m2 仍可用。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    for aid in (a1, a2):
        pool.note_error(aid, pool.ERR_PLAN_LIMIT, model="m1")
    assert pool.platform_availability_map(uid, {"codearts"}, model="m1")[
        "codearts"]["state"] == pool.PLATFORM_CIRCUIT_OPEN
    assert pool.platform_availability_map(uid, {"codearts"}, model="m2")[
        "codearts"]["state"] == pool.PLATFORM_AVAILABLE


def test_account_wide_failures_still_block_all_models(uid):
    """登录失效与账号级风控仍是账号级：所有模型都不可用。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_SESSION_DEAD, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1") is None
    assert pool.pick("codearts", user_id=uid, model="m2") is None

    pool.reset(a1)
    pool.note_error(a1, pool.ERR_RESTRICTED, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1") is None
    assert pool.pick("codearts", user_id=uid, model="m2") is None


def test_auto_clear_never_releases_restricted_accounts(uid, monkeypatch):
    """平台自动解冷却只清真正冷却的账号，不放过风控账号。"""
    monkeypatch.setattr(pool.runtime_settings, "cooldown_clear_mode",
                        lambda platform: "any")
    restricted = new_account(uid, "restricted")
    normal = new_account(uid, "normal")
    pool.note_error(restricted, pool.ERR_RESTRICTED, model="m1",
                   platform="codearts", user_id=uid)

    # 普通账号的模型冷却触发「平台全部冷却 → 自动解冷却」，
    # 但风控账号必须保持封禁（否则会被立刻送回上游继续挨打）。
    pool.note_error(normal, pool.ERR_PLAN_LIMIT, model="m1",
                    platform="codearts", user_id=uid)
    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == normal
    assert pool.pick("codearts", user_id=uid, model="m2",
                     exclude={normal}) is None


def test_model_cooldown_isolated_across_accounts(uid):
    """同模型在不同账号上互不影响：A 的 m1 失败不影响 B 的 m1。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")

    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == a2
    assert pool.pick("codearts", user_id=uid, model="m1", exclude={a2}) is None


def test_model_cooldown_isolated_across_trae_channels(uid):
    """Trae 的 work 通道失败只冷却 work×该模型，同账号 solo 仍可承接。"""
    a1 = new_account(uid, "t", platform="trae")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, channel=pool.CH_WORK,
                    model="m1")
    picked = pool.pick("trae", user_id=uid, model="m1")
    assert picked["id"] == a1 and picked["_channel"] == pool.CH_SOLO

    pool.note_error(a1, pool.ERR_PLAN_LIMIT, channel=pool.CH_SOLO,
                    model="m1")
    assert pool.pick("trae", user_id=uid, model="m1") is None
    assert pool.pick("trae", user_id=uid,
                     model="m2")["_channel"] == pool.CH_SOLO


def test_ignore_cooldown_bypasses_model_but_not_account_level(uid):
    """拉模型清单忽略模型冷却，但仍排除登录失效/账号级风控。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1",
                     ignore_cooldown=True)["id"] == a1

    pool.note_error(a1, pool.ERR_RESTRICTED, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1",
                     ignore_cooldown=True) is None


def test_model_fail_streak_escalates_and_success_resets(uid):
    """同一模型连续失败 30s→60s→2min→4min；成功只清连击、不提前解冷却。"""
    a1 = new_account(uid, "a1")
    store = pool._model_entries[pool.CH_SOLO]
    key = (a1, "m1")

    for streak, expected in enumerate((30, 60, 120, 240), start=1):
        if key in store:
            store[key]["until"] = 0.0     # 模拟上次短冷却已到期
        t0 = time.time()
        pool.note_error(a1, pool.ERR_SERVER, model="m1")
        entry = store[key]
        assert expected - 2 <= entry["until"] - t0 <= expected + 2
        assert entry["fail_streak"] == streak

    pool.note_success(a1, model="m1")
    assert store[key]["fail_streak"] == 0
    assert store[key]["err_count"] == 0
    assert store[key]["until"] > time.time()   # 成功不清冷却

    store[key]["until"] = 0.0
    t0 = time.time()
    pool.note_error(a1, pool.ERR_SERVER, model="m1")
    assert 28 <= store[key]["until"] - t0 <= 32  # 连击归零后从 30s 重新起算


def test_expired_model_cooldown_is_cleaned(uid):
    """到期清理只删过期模型条目，随后该模型重新可选。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_PLAN_LIMIT, model="m1")
    assert pool.pick("codearts", user_id=uid, model="m1") is None

    pool._model_entries[pool.CH_SOLO][(a1, "m1")]["until"] = time.time() - 1
    assert pool.recheck_expired_cooldowns() >= 1
    assert (a1, "m1") not in pool._model_entries[pool.CH_SOLO]
    assert pool.pick("codearts", user_id=uid, model="m1")["id"] == a1


def test_note_error_without_model_falls_back_to_account_cooling(uid):
    """没有模型上下文的调用方（底层鉴权失败）退回账号级短冷却。"""
    a1 = new_account(uid, "a1")
    pool.note_error(a1, pool.ERR_SERVER)
    assert pool.pick("codearts", user_id=uid, model="m1") is None
    assert pool.pick("codearts", user_id=uid, model="m2") is None
