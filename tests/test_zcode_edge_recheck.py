"""ZCode Edge WAF 封锁停打 / 领取限流止损 / 当日复读回归（不联网，全 monkeypatch）。

背景（magpie packages/zcode 最新实现，逐行对比确认的三处行为级缺口）：
- Edge WAF 封锁页（阿里云边缘防火墙，405 + 空洞 HTML，index.mjs:2043/2061）按
  **出口 IP** 拦截：每账号共享出口地址，继续敲只会让防火墙继续计数（封锁约
  7 分钟，plugins#649/#369）。上游命中后整插件停打 zcode.z.ai 3 分钟，期间
  本地作答不发网络请求；
- 领取遇 429/3002 上游整轮止步（index.mjs:823/964-995；README 326-336 #503
  实证：30 分钟盲目重试 4 天吃满 180 次 429）；
- 「无可领 / 1004 / 1005」带 until 半小时后重问、全天反复（RECHECK_MS，
  index.mjs:916-933；README 291-325：ZCode 按自己节奏投放，周末套餐 19:00 才
  开场，11-04 实证 banner 比登录晚 28 分钟）。

回归点：封锁页判定与平台级 hold / hold 覆盖 billing 全路径 / claim 429/3002
止损 / 复读的排程-清除-封顶 / 调度 tick 的补跑入口。
"""
import asyncio
import datetime
import time

import pytest

from app.platforms.zcode import spec as zcode_spec
from app.platforms.zcode.protocol import billing
from app.platforms.zcode.protocol import captcha as zcaptcha
from app.platforms.zcode.protocol.billing import ZCodeBillingError
from app.services.proxy import pool


@pytest.fixture(autouse=True)
def _reset_edge_state():
    """每个用例前后清空封锁 hold 时间戳，避免用例间串味。"""
    zcode_spec._edge_until[0] = 0.0
    yield
    zcode_spec._edge_until[0] = 0.0


@pytest.fixture(autouse=True)
def _pin_billing_app_version(monkeypatch):
    """bill 族版本密封：manifest 跟版固定走钉定兜底，不打网络（本文件标注
    「不联网」；跟版行为在 test_zcode_claim_guard.py 单独覆盖）。"""
    monkeypatch.setattr(billing, "billing_app_version",
                        lambda profile=None: billing.constants.CLIENT_APP_VERSION)


def _hold(seconds: float) -> None:
    """直接置 hold 时间戳（模拟「已处于封锁期」）。"""
    zcode_spec._edge_until[0] = time.time() + seconds


# ── 修复 1：Edge WAF 封锁页判定与平台级 hold ───────────────────────────────

def test_classify_extra_marks_edge_hold():
    """405 + 封锁页 HTML：标记平台级 3 分钟 hold，按限流短档处理。"""
    page = ("<html><body><script src=\"https://errors.aliyun.com/x.js\">"
            "blocked</script></body></html>")
    kind = zcode_spec.classify_extra(405, page)
    from app.services.proxy import pool as _pool
    assert kind == _pool.ERR_SOFT_RATE      # 短档：封锁是出口维度的，凭证没坏
    assert zcode_spec.edge_held()
    assert "出口被临时封锁" in zcode_spec.edge_hold_message()
    assert "自动恢复" in zcode_spec.edge_hold_message()


def test_classify_extra_ignores_non_block_pages():
    """验证码挑战 / 3012 账号风控 / 无 HTML 的 4xx / 2xx 都不是封锁页。"""
    assert zcode_spec.classify_extra(
        403, "<html>captcha verify failed</html>") is None
    assert zcode_spec.classify_extra(
        405, '{"code":3012,"msg":"request has been blocked due to unusual activity"}') is None
    assert zcode_spec.classify_extra(400, '{"code":1004,"msg":"not eligible"}') is None
    assert zcode_spec.classify_extra(200, "<html>ok</html>") is None
    assert not zcode_spec.edge_held()       # 以上都不该触发平台停打


def test_edge_hold_message_minutes_fresh_hold():
    """新命中 hold 的文案带「约 3 分钟」（与上游 EDGE_HOLD 一致）。"""
    _hold(180)
    assert "约 3 分钟" in zcode_spec.edge_hold_message()
    _hold(30)
    assert "约 1 分钟" in zcode_spec.edge_hold_message()


def test_billing_request_fast_fails_during_hold(monkeypatch):
    """hold 期内 billing 全路径（签到/领取/额度共用）本地快速失败，不发网络请求。"""

    def forbidden(*a, **k):
        raise AssertionError("封锁期内不应发任何网络请求")

    monkeypatch.setattr(billing.httpx, "Client", forbidden)
    _hold(120)
    with pytest.raises(ZCodeBillingError) as ei:
        billing._request("GET", "https://x", {})
    assert "出口被临时封锁" in ei.value.message
    # feed 发现源同样快速失败（discover_plans → _touch_once → _request）
    with pytest.raises(ZCodeBillingError):
        billing.discover_plans("jwt-1")


def test_billing_request_marks_hold_on_block_page(monkeypatch):
    """签到路径收到封锁页（405 + HTML）同样触发平台级停打。"""
    page = "<html>errors.aliyun.com blocked</html>"

    class _Res:
        status_code = 405
        text = page

        def json(self):
            raise ValueError("not json")

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, *a, **k):
            return _Res()

    monkeypatch.setattr(billing.httpx, "Client", _Client)
    assert not zcode_spec.edge_held()
    with pytest.raises(ZCodeBillingError) as ei:
        billing._request("GET", "https://x", {})
    assert "HTTP 405" in ei.value.message       # 通用报错不变（无业务码可解）
    assert zcode_spec.edge_held()               # 但 hold 已被签到路径标记


def test_pool_classify_routes_block_page_via_spec_hook(monkeypatch):
    """注册表钩子全链路：pool.classify(zcode) 命中封锁页 → 限流短档 + hold。"""
    from app.platforms import installed
    monkeypatch.setattr(installed, "load_installed", lambda: ["zcode"])
    page = "<html>blocked by errors.aliyun.com</html>"
    assert not zcode_spec.edge_held()
    kind = pool.classify(405, page, platform="zcode")
    assert kind == pool.ERR_SOFT_RATE
    assert zcode_spec.edge_held()
    # 对照：3012 账号风控仍走中央表 → ERR_RESTRICTED，且不触发平台 hold
    zcode_spec._edge_until[0] = 0.0
    kind2 = pool.classify(405, '{"code":3012,"msg":"unusual activity"}',
                          platform="zcode")
    assert kind2 == pool.ERR_RESTRICTED
    assert not zcode_spec.edge_held()


def test_checkin_run_blocked_page_reports_hold(monkeypatch):
    """签到在封锁 hold 内：快速失败、文案可读，不打真实请求。"""
    from app.platforms.zcode.client import ZCodeClient

    _hold(120)
    client = ZCodeClient({"zcodejwttoken": "jwt-x"})
    res = client.run_checkin()      # _request 在建立连接前就抛，无需 monkeypatch
    assert res["ok"] is False
    assert "出口被临时封锁" in res["status"]
    assert not client.cred.get("_refresh_rejected")     # 封锁与凭证无关


def test_proxy_run_once_plan_channel_fast_fails_during_hold(monkeypatch):
    """反代发送前的 hold 检查：Plan 通道账号本地快速失败（405 + 可读文案）。"""
    from app.platforms import installed
    from app.services.proxy import dispatch
    from app.services.proxy import service as proxy_service

    monkeypatch.setattr(installed, "load_installed", lambda: ["zcode"])
    account = {"id": "zc-1", "platform": "zcode", "credentials": "{}",
               "enabled": 1, "proxy_enabled": 1}

    class _FakeClient:
        jwt = "jwt-x"
        cred = {"zcodejwttoken": "jwt-x"}

    def forbidden_prepare(account):
        return _FakeClient(), "jwt-x"

    monkeypatch.setattr(dispatch, "_prepare_account", forbidden_prepare)
    _hold(120)
    outcome = asyncio.run(proxy_service._run_once("zcode", account, {}, False))
    assert outcome["ok"] is False
    assert outcome["status"] == 405     # 上游对被 hold 的请求以同状态作答
    assert "出口被临时封锁" in outcome["error"]
    # 本地快速失败不冷却账号（封锁是出口维度的）
    st = pool.account_state("zc-1", platform="zcode")
    assert st["healthy"] and not st["cooling"]


def test_proxy_run_once_apikey_channel_bypasses_hold(monkeypatch):
    """API Key 通道（api.z.ai）不受 hold 影响（上游：api.z.ai is never held）。"""
    from app.platforms import installed
    from app.platforms.zcode import proxy as zcode_proxy
    from app.services.proxy import dispatch
    from app.services.proxy import service as proxy_service

    monkeypatch.setattr(installed, "load_installed", lambda: ["zcode"])
    account = {"id": "zc-2", "platform": "zcode", "credentials": "{}",
               "enabled": 1, "proxy_enabled": 1}

    class _FakeClient:
        jwt = ""            # 无 JWT：走 API Key 通道
        cred = {"apiKey": "k"}

    monkeypatch.setattr(dispatch, "_prepare_account",
                        lambda account: (_FakeClient(), "k"))

    async def fake_collect(account, body, token, **kwargs):
        return {"ok": True, "content": "hi"}

    monkeypatch.setattr(zcode_proxy, "collect_chat", fake_collect)
    _hold(120)
    outcome = asyncio.run(proxy_service._run_once("zcode", account, {}, False))
    assert outcome["ok"] is True


# ── 修复 2：领取循环 429/3002 止损 ─────────────────────────────────────────

def _claim_env(monkeypatch, plans, claim_impl):
    """签到领取链路的公共夹具：发现源固定 plans，claim 走 claim_impl。"""
    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: plans)
    attempts: list[str] = []

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        attempts.append(plan_id)
        return claim_impl(token, plan_id, param, region, profile)

    monkeypatch.setattr(billing, "claim_plan", claim)
    monkeypatch.setattr(zcaptcha, "get_param_with_region",
                        lambda wait=True: ("par", "cn"))
    monkeypatch.setattr(zcaptcha, "available", lambda: True)
    # 新增的领取安全校验闸（claimNeedsCaptcha 移植）在无网络环境会回落内置
    # 默认（enabled=True）而短路 claim；这些用例测的是 claim 分支本身，固定
    # 为「无校验」。
    monkeypatch.setattr(billing, "claim_guard_state", lambda timeout=8: False)
    return attempts


def test_checkin_stops_loop_on_429(monkeypatch):
    """claim 撞 429：立即终止本轮，不再逐个套餐尝试。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []},
             {"plan_id": "p2", "name": "活动B", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        raise ZCodeBillingError("上游限流（HTTP 429）", code=429)

    attempts = _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert attempts == ["p1"]               # 第二个套餐没有被试探
    assert res["ok"] is False
    assert "上游限流" in res["status"]
    assert "本轮跳过" in res["status"]
    assert "重新授权" not in res["status"]


def test_checkin_stops_loop_on_3002(monkeypatch):
    """claim 撞业务码 3002（HTTP 200/400 body）：同款止损。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []},
             {"plan_id": "p2", "name": "活动B", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        raise ZCodeBillingError("上游业务错误 code=3002 请求过于频繁", code=3002)

    attempts = _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert attempts == ["p1"]
    assert res["ok"] is False
    assert "上游限流" in res["status"]


def test_checkin_429_keeps_claimed_prefix(monkeypatch):
    """先领到 A 再撞 429：已领到的照常汇报，汇总形状不变。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1,
              "grants": [{"name": "GLM-5.3-Flash", "units": 100.0,
                          "period": "one_time"}]},
             {"plan_id": "p2", "name": "活动B", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        if plan_id == "p1":
            return {"plan_id": "p1"}
        raise ZCodeBillingError("上游限流（HTTP 429）", code=429)

    _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res["ok"] is False
    assert "已领取 活动A" in res["status"]
    assert "上游限流" in res["status"]
    assert res["credits"] == "100"


def test_checkin_other_failures_still_fan_out(monkeypatch):
    """非限流失败（1002 等）保持原语义：其余套餐继续尝试。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []},
             {"plan_id": "p2", "name": "活动B", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        raise ZCodeBillingError("上游业务错误 code=1002", code=1002)

    attempts = _claim_env(monkeypatch, plans, claim)
    ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert attempts == ["p1", "p2"]


# ── 修复 3：无可领 / 1004 / 1005 当日 30 分钟复读 ──────────────────────────

def _zcode_account(aid="zc-1"):
    return {"id": aid, "name": "ZCode 测试号", "platform": "zcode",
            "user_id": "u1", "credentials": "{}"}


@pytest.fixture(autouse=True)
def _reset_recheck_state():
    """每个用例前后清空复读计划（进程内存状态）。"""
    from app.services import scheduler
    scheduler._zcode_recheck.clear()
    yield
    scheduler._zcode_recheck.clear()


def test_checkin_no_plans_marks_recheck(monkeypatch):
    """「无可领」带复读标记（上游 inactive 的 until=recheck() 同语义）。"""
    from app.platforms.zcode.client import ZCodeClient

    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: [])
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res["ok"] is True
    assert res["status"] == "当前无可领活动套餐"
    assert res.get("recheck") is True


def test_checkin_all_1004_marks_recheck_with_version_hint(monkeypatch):
    """全员 1004：复读标记 + 版本门槛提示（README 318-325 实证口径）。"""
    from app.platforms.zcode.client import ZCodeClient
    from app.platforms.zcode.protocol import constants

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        raise ZCodeBillingError("上游业务错误 code=1004 not eligible", code=1004)

    _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res["ok"] is False
    assert res.get("recheck") is True
    assert "不符合领取条件" in res["status"]
    assert f"当前钉 {constants.CLIENT_APP_VERSION}" in res["status"]


def test_checkin_all_1005_marks_recheck(monkeypatch):
    """全员 1005（名额抢空）：同样当日复读（上游 failed 30 分钟后重问）。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        raise ZCodeBillingError("上游业务错误 code=1005", code=1005, next_at=1)

    _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res.get("recheck") is True
    assert "本期名额已被抢完" in res["status"]


def test_checkin_mixed_failures_not_marked(monkeypatch):
    """混入非 1004/1005 失败码（网络/HTTP 错误）不算纯终态：不排复读。"""
    from app.platforms.zcode.client import ZCodeClient

    plans = [{"plan_id": "p1", "name": "活动A", "priority": 1, "grants": []},
             {"plan_id": "p2", "name": "活动B", "priority": 1, "grants": []}]

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        code = 1004 if plan_id == "p1" else 500
        raise ZCodeBillingError(f"上游业务错误 code={code}", code=code)

    _claim_env(monkeypatch, plans, claim)
    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res.get("recheck") is None


def test_note_zcode_recheck_schedule_and_clear():
    """复读计划：终态续排 → ok 清除；失败（无标记）保持计划。"""
    from app.services import scheduler

    acct = _zcode_account()
    scheduler.note_zcode_recheck(acct, {"ok": True, "status": "当前无可领活动套餐",
                                        "recheck": True})
    entry = scheduler._zcode_recheck["zc-1"]
    assert entry["day"] == datetime.datetime.now().date().isoformat()
    assert entry["count"] == 1
    # 复读时刻 = now + 30 分钟，但当日 23:50 封顶（过线当天不再排）。
    # 写死 now+30min 会在 23:20–23:50 之间必挂，所以按封顶算期望值。
    today = datetime.datetime.now()
    cap = today.replace(hour=scheduler.ZCODE_RECHECK_DAY_END[0],
                        minute=scheduler.ZCODE_RECHECK_DAY_END[1],
                        second=0, microsecond=0)
    expected = min(today + datetime.timedelta(
        seconds=scheduler.ZCODE_RECHECK_SECONDS), cap)
    assert abs(entry["at"] - expected.timestamp()) <= 5

    # 失败（无标记）：计划保持不动（不打断当天的复读链）
    scheduler.note_zcode_recheck(acct, {"ok": False, "status": "上游限流"})
    assert scheduler._zcode_recheck["zc-1"] is entry

    # ok 且不带标记（已领到 / 均已领过）：当天不再复读
    scheduler.note_zcode_recheck(acct, {"ok": True, "status": "领取 1 个活动套餐"})
    assert "zc-1" not in scheduler._zcode_recheck


def test_note_zcode_recheck_caps_per_day():
    """每账号当日复读次数封顶（防呆），跨天计数重置。"""
    from app.services import scheduler

    acct = _zcode_account()
    res = {"ok": True, "recheck": True}
    for _ in range(scheduler.ZCODE_RECHECK_MAX_PER_DAY + 5):
        scheduler.note_zcode_recheck(acct, res)
    assert scheduler._zcode_recheck["zc-1"]["count"] == \
        scheduler.ZCODE_RECHECK_MAX_PER_DAY
    # 跨天：昨天的条目计数重置（day 变化即从 1 起算）
    scheduler._zcode_recheck["zc-1"]["day"] = "2000-01-01"
    scheduler.note_zcode_recheck(acct, res)
    assert scheduler._zcode_recheck["zc-1"]["count"] == 1


def test_zcode_recheck_due_caps_at_day_end():
    """复读时刻封顶当日 23:50，已过线当天不再排（不跨天）。"""
    from app.services.scheduler import _zcode_recheck_due

    assert _zcode_recheck_due(datetime.datetime(2026, 11, 7, 10, 0)) == \
        datetime.datetime(2026, 11, 7, 10, 30)
    assert _zcode_recheck_due(datetime.datetime(2026, 11, 7, 23, 40)) == \
        datetime.datetime(2026, 11, 7, 23, 50)
    assert _zcode_recheck_due(datetime.datetime(2026, 11, 7, 23, 55)) is None


def test_run_zcode_recheck_runs_due_account(monkeypatch):
    """调度补跑：到期账号执行一轮签到，结果终态时自动续排 +30 分钟。"""
    from app.services import checkin_service, scheduler

    acct = _zcode_account()
    ran: list[str] = []

    def fake_checkin(account):
        ran.append(account["id"])
        # 模拟 checkin_account 的漏斗行为：结果仍是终态 → 续排
        scheduler.note_zcode_recheck(
            account, {"ok": True, "status": "当前无可领活动套餐", "recheck": True})

    monkeypatch.setattr(scheduler.db, "get_account_by_id", lambda aid: acct)
    monkeypatch.setattr(checkin_service, "checkin_account", fake_checkin)

    scheduler._zcode_recheck["zc-1"] = {
        "at": time.time() - 1,
        "day": datetime.datetime.now().date().isoformat(), "count": 1}
    ran_count = scheduler.run_zcode_recheck(datetime.datetime.now())
    assert ran == ["zc-1"]
    assert ran_count == 1
    # 条目被续排到未来（不是原样的到期时刻）
    assert scheduler._zcode_recheck["zc-1"]["at"] > time.time() + 60


def test_run_zcode_recheck_clears_on_settled_result(monkeypatch):
    """复读结果已是 settled（ok 且无标记）：条目清除，当天不再复读。"""
    from app.services import checkin_service, scheduler

    acct = _zcode_account()

    def fake_checkin(account):
        scheduler.note_zcode_recheck(
            account, {"ok": True, "status": "领取 1 个活动套餐", "credits": "100"})

    monkeypatch.setattr(scheduler.db, "get_account_by_id", lambda aid: acct)
    monkeypatch.setattr(checkin_service, "checkin_account", fake_checkin)

    scheduler._zcode_recheck["zc-1"] = {
        "at": time.time() - 1,
        "day": datetime.datetime.now().date().isoformat(), "count": 1}
    scheduler.run_zcode_recheck(datetime.datetime.now())
    assert "zc-1" not in scheduler._zcode_recheck


def test_run_zcode_recheck_no_entry_or_lock_is_noop(monkeypatch):
    """无到期条目 / 执行权被占用：空转返回 0，条目保留不丢。"""
    from app.services import checkin_service, scheduler

    assert scheduler.run_zcode_recheck(datetime.datetime.now()) == 0

    scheduler._zcode_recheck["zc-1"] = {
        "at": time.time() - 1,
        "day": datetime.datetime.now().date().isoformat(), "count": 1}

    monkeypatch.setattr(checkin_service, "try_acquire", lambda: False)
    assert scheduler.run_zcode_recheck(datetime.datetime.now()) == 0
    assert "zc-1" in scheduler._zcode_recheck       # 下轮再试，不丢


def test_checkin_account_feeds_note_zcode_recheck(monkeypatch):
    """漏斗接线：checkin_account 把 run_checkin 原始结果交给复读计划维护。"""
    from app.services import checkin_service, scheduler

    acct = _zcode_account()
    # 平台注册表按「已安装平台」过滤：不依赖本机插件中心是否勾选了 zcode。
    from app import platforms
    zcode_platform = platforms.available("zcode")
    assert zcode_platform is not None and zcode_platform.spec.has_checkin
    monkeypatch.setattr(checkin_service.platforms, "get",
                        lambda key: zcode_platform if key == "zcode" else None)

    class _FakeClient:
        def run_checkin(self):
            return {"ok": True, "status": "当前无可领活动套餐",
                    "credits": "", "recheck": True}

    monkeypatch.setattr(checkin_service, "make_client",
                        lambda account: _FakeClient())
    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(scheduler, "note_zcode_recheck",
                        lambda account, res: recorded.append((account["id"], res)))
    # checkin_account 后续的落库/额度刷新与本用例无关，全部打桩
    monkeypatch.setattr(scheduler.db, "set_account_result", lambda *a, **k: None)
    monkeypatch.setattr(scheduler.db, "add_log", lambda *a, **k: None)
    monkeypatch.setattr(scheduler.db, "get_account", lambda *a, **k: None)
    monkeypatch.setattr(checkin_service.db, "get_account", lambda *a, **k: None)
    from app.services import quota_service
    monkeypatch.setattr(quota_service, "refresh_account_quota",
                        lambda account: {"ok": False})

    checkin_service.checkin_account(acct)
    assert recorded and recorded[0][0] == "zc-1"
    assert recorded[0][1].get("recheck") is True
