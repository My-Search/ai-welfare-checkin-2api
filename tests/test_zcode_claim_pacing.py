"""ZCode 领取链路的节奏与限流回归（不联网，全部 monkeypatch 上游请求）。

背景（2026-11-02/03 实证）：
- 活动名额按场次投放，抢空后 preview 返回 code=0 且**无 data**（上游隐藏），
  此时直接 claim 回 1005 "The claim quota for this plan has run out."，
  data.plan.ends_at = 下一窗口；
- 版本梯子（最多 4 个候选）逐账号各打一遍曾在 5 秒内发出 ~16 次 preview，
  触发 WAF 429（body 为空，惩罚窗口小时级）。

回归点：429 独立识别 / preview 兜底链路的结论按轮共享 / 1005 窗口解析
与文案 / 版本双通道取最大。（v3.17 起签到主发现源已改为 marketing/touch
feed，见 test_zcode_touch_feed.py；本文件保留旧 preview 兜底链路的回归。）
"""
import pytest

from app.platforms.zcode.protocol import billing
from app.platforms.zcode.protocol.billing import ZCodeBillingError


@pytest.fixture(autouse=True)
def _reset_caches():
    """每个用例前清空进程级缓存，避免用例间串味。"""
    billing._version_cache.update({"working": ""})
    billing._preview_round_cache.update({"at": 0.0, "ok_version": ""})
    billing._latest_version_cache.update({"at": 0.0, "ok": False, "value": None})
    billing._rate_limit_until[0] = 0.0   # 429 用例会真触发改写，须复位
    yield


@pytest.fixture(autouse=True)
def _pin_billing_app_version(monkeypatch):
    """bill 族版本密封：manifest 跟版固定走钉定兜底，不打网络。

    ``latest_client_version`` 本身的行为另有专测（stub httpx 直测），故这里
    只钉解析入口 ``billing_app_version``。跟版行为在
    test_zcode_claim_guard.py 单独覆盖。
    """
    monkeypatch.setattr(billing, "billing_app_version",
                        lambda profile=None: billing.constants.CLIENT_APP_VERSION)


def test_request_429_is_distinct_code(monkeypatch):
    """429 必须是独立业务码（与凭证失效/HTTP 错误区分），文案面向用户。"""
    class _Res:
        status_code = 429
        text = ""
        def json(self):
            raise ValueError("no body")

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
    with pytest.raises(ZCodeBillingError) as ei:
        billing._request("GET", "https://x", {})
    assert ei.value.code == 429
    assert "429" in ei.value.message
    assert not ei.value.expired        # 429 与凭证无关，不得错杀登录态


def test_preview_ladder_shared_within_round(monkeypatch):
    """首个账号打满梯子得出「全空」后，同轮后续账号只补一发。"""
    probes: list[str] = []

    def fake_once(token, profile, app_version):
        probes.append(app_version)
        return []                       # 所有候选都无可领

    monkeypatch.setattr(billing, "_preview_once", fake_once)
    monkeypatch.setattr(billing, "latest_client_version", lambda profile=None: "3.17.2")
    monkeypatch.setattr(billing.time, "sleep", lambda s: None)

    assert billing.preview_plans("jwt-1") == []
    ladder_len = len(probes)
    assert ladder_len >= 3              # latest + 钉定版本 + 兜底，梯子打满

    billing.preview_plans("jwt-2")
    billing.preview_plans("jwt-3")
    assert len(probes) == ladder_len + 2   # 后续账号各只打一发


def test_preview_round_cache_hit_version(monkeypatch):
    """首轮命中版本后，同轮后续账号直接用命中版本（一发即中）。"""
    probes: list[str] = []

    def fake_once(token, profile, app_version):
        probes.append(app_version)
        if app_version == "3.17.2":
            return [{"plan_id": "p1", "name": "X", "priority": 1, "grants": []}]
        return []

    monkeypatch.setattr(billing, "_preview_once", fake_once)
    monkeypatch.setattr(billing, "latest_client_version", lambda profile=None: "3.17.2")
    monkeypatch.setattr(billing.time, "sleep", lambda s: None)

    plans = billing.preview_plans("jwt-1")
    assert [p["plan_id"] for p in plans] == ["p1"]
    n_first = len(probes)

    plans2 = billing.preview_plans("jwt-2")
    assert [p["plan_id"] for p in plans2] == ["p1"]
    assert len(probes) == n_first + 1   # 第二个账号一发命中
    assert probes[-1] == "3.17.2"


def test_preview_round_expiry_reopens_ladder(monkeypatch):
    """结论窗口过期后重新打满梯子（活动按场次投放，要能赶上新场次）。"""
    probes: list[str] = []

    def fake_once(token, profile, app_version):
        probes.append(app_version)
        return []

    monkeypatch.setattr(billing, "_preview_once", fake_once)
    monkeypatch.setattr(billing, "latest_client_version", lambda profile=None: "3.17.2")
    monkeypatch.setattr(billing.time, "sleep", lambda s: None)

    billing.preview_plans("jwt-1")
    n_first = len(probes)
    billing.preview_plans("jwt-2")
    assert len(probes) == n_first + 1
    # 窗口过期：模拟时间前进
    billing._preview_round_cache["at"] -= billing._ROUND_TTL + 1
    billing.preview_plans("jwt-3")
    assert len(probes) >= n_first + 1 + 3   # 又是完整梯子


def test_claim_1005_parses_next_window(monkeypatch):
    """claim 1005：从 data.plan.ends_at（秒）解析下一窗口（毫秒）并进文案。"""
    body = {"code": 1005, "msg": "exceed quota limit",
            "data": {"plan": {"plan_id": "zcode-v3-start-plan-1102",
                              "ends_at": 1793667600}}}

    def fake_request(method, url, headers, **kwargs):
        raise ZCodeBillingError("上游业务错误 code=1005 exceed quota limit",
                                code=1005, body=body)

    monkeypatch.setattr(billing, "_request", fake_request)
    with pytest.raises(ZCodeBillingError) as ei:
        billing.claim_plan("jwt", "zcode-v3-start-plan-1102", "param")
    assert ei.value.code == 1005
    assert ei.value.next_at == 1793667600 * 1000

    receipt = billing.claim_error_from(ei.value, "zcode-v3-start-plan-1102")
    assert receipt["next_at"] == 1793667600 * 1000
    assert "本期名额已被抢完" in receipt["message"]
    assert "下一窗口" in receipt["message"]

    text = billing.quota_exhausted_text("活动套餐", ei.value)
    assert text.startswith("活动套餐（本期名额已被抢完")
    assert "下一窗口" in text


def test_claim_1005_without_window_keeps_clean_text():
    """无窗口信息（body 缺失）时文案不出现空括号/None。"""
    err = ZCodeBillingError("上游业务错误 code=1005", code=1005)
    receipt = billing.claim_error_from(err, "p1")
    assert receipt["next_at"] is None
    assert receipt["message"] == "本期名额已被抢完"
    assert billing.quota_exhausted_text("X", err) == "X（本期名额已被抢完）"


def test_latest_version_prefers_higher_channel(monkeypatch):
    """双通道 manifest：stable=3.16.3、preview=3.17.2 → 取 3.17.2。"""
    responses = {"1": "version: 3.16.3\nfiles: []",
                 "3": "version: 3.17.2\nfiles: []"}

    class _Res:
        status_code = 200
        text = ""

    class _Client:
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def get(self, url, params=None):
            r = _Res()
            r.text = responses.get(str((params or {}).get("channel")), "")
            return r

    monkeypatch.setattr(billing.httpx, "Client", _Client)
    assert billing.latest_client_version() == "3.17.2"


def test_latest_version_tolerates_channel_failure(monkeypatch):
    """preview 通道失败时回退 stable 结果，不整体返回 None。"""
    class _Res:
        status_code = 200
        text = "version: 3.16.3\n"

    class _Client:
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def get(self, url, params=None):
            if str((params or {}).get("channel")) == "3":
                raise billing.httpx.HTTPError("boom")
            return _Res()

    monkeypatch.setattr(billing.httpx, "Client", _Client)
    assert billing.latest_client_version() == "3.16.3"


def test_checkin_run_reports_429_gracefully(monkeypatch):
    """签到遇 429：不判失效、文案明确（本轮跳过，稍后自动重试）。"""
    from app.platforms.zcode.client import ZCodeClient

    client = ZCodeClient({"zcodejwttoken": "jwt-x"})
    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: (_ for _ in ()).throw(
                            ZCodeBillingError("上游限流（429），请稍后再试", code=429)))
    res = client.run_checkin()
    assert res["ok"] is False
    assert "429" in res["status"]
    assert "重新授权" not in res["status"]
    assert not client.cred.get("_refresh_rejected")   # 未误杀登录态


def test_checkin_run_reports_1005_with_window(monkeypatch):
    """签到领取遇 1005：失败列表带下一窗口，其余可领套餐继续尝试。"""
    from app.platforms.zcode.client import ZCodeClient
    from app.platforms.zcode.protocol import captcha as zcaptcha

    plan = {"plan_id": "p1", "name": "活动A", "priority": 10, "grants": []}
    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: [plan])

    def fake_claim(token, plan_id, param, region, profile, skip_captcha=False):
        assert plan_id == "p1"
        raise ZCodeBillingError("上游业务错误 code=1005", code=1005,
                                next_at=1793667600 * 1000)

    monkeypatch.setattr(billing, "claim_plan", fake_claim)
    monkeypatch.setattr(zcaptcha, "get_param_with_region", lambda wait=True: ("par", "cn"))
    monkeypatch.setattr(zcaptcha, "available", lambda: True)
    # 领取安全校验闸固定为「无校验」（无网络环境回落默认会短路 claim，见
    # test_zcode_edge_recheck._claim_env 同注）。
    monkeypatch.setattr(billing, "claim_guard_state", lambda timeout=8: False)

    client = ZCodeClient({"zcodejwttoken": "jwt-x"})
    res = client.run_checkin()
    assert res["ok"] is False
    assert "本期名额已被抢完" in res["status"]
    assert "下一窗口" in res["status"]
