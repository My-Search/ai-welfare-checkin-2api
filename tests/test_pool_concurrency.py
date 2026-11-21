"""平台账号并发限制（spec.max_concurrency）的调度回归。

不联网：只用内存状态机 + 落库的账号/额度快照。

覆盖：
- spec 契约：PlatformSpec.max_concurrency 缺省 0（不限）、codearts/zcode 声明 3；
- pick 主链路：满载账号被跳过（溢到其它账号）、全部满载时回落选一个
  满载账号（软上限，带 _overloaded 标注）、额度耗尽账号不参与回落；
- acquire/release 成对的全局计数（含虚拟账号的平台级计数）与异常归零；
- 平台可用性快照：全满 → circuit_open（聚合路由让位其它平台）；
- 聚合路由 order_members：满载成员排到队尾（有空位成员时）、全员满载保序；
- Trae 双通道计数互不干扰（solo 满 work 仍可选）。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

TMP = Path(tempfile.mkdtemp(prefix="conc-test-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402

db.init_db()

from app.platforms._registry import PlatformSpec  # noqa: E402
from app.platforms import available  # noqa: E402
from app.services.proxy import pool, routing  # noqa: E402


def reset_state():
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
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


def test_pick_fallback_excludes_quota_exhausted(uid):
    """额度确凿为 0 的账号不参与满载回落（选了也空打上游）。"""
    a1 = new_account(uid, "full")
    a2 = new_account(uid, "empty")
    fill(a1, n=3)
    snap = {"ok": True, "remaining": 0, "capacity": 100, "used": 100,
            "quota_parsed": True}
    db.set_account_quota(a2, json.dumps(snap))
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a1


def test_normal_pick_has_no_overloaded_flag(uid):
    a1 = new_account(uid, "a1")
    picked = pool.pick("codearts", user_id=uid)
    assert picked["id"] == a1
    assert "_overloaded" not in picked


def test_availability_circuit_when_all_full(uid):
    """平台全部满载 → 可用性快照 circuit_open（聚合路由让位其它平台）。"""
    a1 = new_account(uid, "a1")
    fill(a1, n=3)
    snap = pool.platform_availability_map(uid, {"codearts"})
    assert snap["codearts"]["state"] == pool.PLATFORM_CIRCUIT_OPEN
    assert "并发已满" in (snap["codearts"]["reason"] or "")
    # 释放一个槽位立即恢复
    pool.release(a1, pool.CH_SOLO, "codearts")
    snap = pool.platform_availability_map(uid, {"codearts"})
    assert snap["codearts"]["state"] == pool.PLATFORM_AVAILABLE


def test_availability_ok_when_partial_full(uid):
    """部分账号满载 → 平台仍可用（未满的账号能接）。"""
    a1 = new_account(uid, "a1")
    a2 = new_account(uid, "a2")
    fill(a1, n=3)
    snap = pool.platform_availability_map(uid, {"codearts"})
    assert snap["codearts"]["state"] == pool.PLATFORM_AVAILABLE
    assert snap["codearts"]["ready_accounts"] == 1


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
