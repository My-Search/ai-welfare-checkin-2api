"""ZCode v3.17 签到发现源回归（不联网，全部 monkeypatch）。

背景（2026-11-04/05，magpie packages/zcode 0.1.50 实证 + 本地 checkin.db）：
桌面端 v3.17 弃用 billing/preview，可领套餐只出现在 marketing/touch
banner feed；feed 与 claim 按 X-ZCode-App-Version 卡投放（3.16.3 全员
1004、3.17.2 可领）。claim 的业务码放在 HTTP 4xx 的 JSON body 里。

回归点：feed 解析 / feed 独任（空投放也不再打 preview）/ 不可读时回退
preview / HTTP 4xx body code 保留 / 版本门槛 / Start Plan 着装路径。
"""
import pytest

from app.platforms.zcode.protocol import billing, constants
from app.platforms.zcode.protocol.billing import ZCodeBillingError


@pytest.fixture(autouse=True)
def _reset_caches():
    """每个用例前清空进程级缓存与 feed seq，避免用例间串味。"""
    billing._preview_round_cache.update({"at": 0.0, "ok_version": ""})
    billing._version_cache.update({"working": ""})
    billing._rate_limit_until[0] = 0.0
    billing._touch_seq[0] = 0
    yield


def _feed_body():
    """官方形态的 banner feed：按钮里带 claim_zcode_plan，名在 background。"""
    return {
        "code": 0,
        "data": {
            "deliveries": [{
                "banner": {
                    "buttons": [{
                        "action": {"type": "claim_zcode_plan",
                                   "args": {"plan_id": "zcode-weekend-build-1102"}}
                    }],
                    "background": {"args": {
                        "zcode_plan": {
                            "plan_id": "zcode-weekend-build-1102",
                            "name": "ZCODE WEEKEND BUILD",
                            "priority": 101,
                            "entitlements": [{
                                "show_name": "GLM-5.3-Flash",
                                "meter": "model_usage", "unit_type": "token",
                                "grant_units": 500000000, "period": "one_time",
                            }],
                        }
                    }},
                }
            }]
        },
    }


def test_touch_plans_walks_nested_actions():
    """deliveries 内层嵌套的按钮动作与套餐名都能提取，且按 plan_id 去重。"""
    body = _feed_body()
    body["data"]["deliveries"].append(body["data"]["deliveries"][0])
    plans = billing.touch_plans(body)
    assert len(plans) == 1
    assert plans[0]["plan_id"] == "zcode-weekend-build-1102"
    assert plans[0]["name"] == "ZCODE WEEKEND BUILD"
    assert plans[0]["priority"] == 101
    # 官方 fixture 的 entitlements 要保留：签到日志据此显示实际领取额度
    assert len(plans[0]["grants"]) == 1
    assert plans[0]["grants"][0]["units"] == 500000000.0


def test_touch_plans_distinguishes_empty_from_unreadable():
    """无投放 = []（定案），响应坏掉 = None（交调用方回退）。"""
    assert billing.touch_plans({"code": 0, "data": {}}) == []
    assert billing.touch_plans({"code": 0, "data": {"deliveries": []}}) == []
    assert billing.touch_plans({"code": 0, "data": {"deliveries": "bad"}}) is None
    assert billing.touch_plans(None) is None


def test_touch_plans_falls_back_when_no_plan_details():
    """banner 只有按钮 action、没有 zcode_plan 详情时也要产出可领取条目。"""
    body = {"code": 0, "data": {"deliveries": [{
        "banner": {"buttons": [{
            "action": {"type": "claim_zcode_plan",
                       "args": {"plan_id": "bare-plan-id"}}
        }]}
    }]}}
    plans = billing.touch_plans(body)
    assert len(plans) == 1
    assert plans[0]["plan_id"] == "bare-plan-id"
    assert plans[0]["name"] == "bare-plan-id"
    assert plans[0]["grants"] == []


@pytest.fixture(autouse=True)
def _pin_billing_version(monkeypatch):
    """bill 族版本密封：manifest 跟版在单测里固定走钉定兜底，不打网络。

    跟版行为本身（manifest 最新版优先 / 失败回退钉定）在
    test_zcode_claim_guard.py 单独覆盖。
    """
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: None)


def test_discover_uses_feed_alone(monkeypatch):
    """feed 有 banner 时签到只发一发请求，preview 完全不碰（v3.17 独任源）。"""
    calls: list[tuple] = []

    def fake_request(method, url, headers, **kwargs):
        calls.append((url, kwargs.get("params"), headers))
        return _feed_body()

    def forbidden_preview(*a, **k):
        raise AssertionError("v3.17 feed 已读到，不应再轮询 preview")

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "preview_plans", forbidden_preview)
    plans = billing.discover_plans("jwt-1")
    assert [p["plan_id"] for p in plans] == ["zcode-weekend-build-1102"]
    assert len(calls) == 1
    url, params, headers = calls[0]
    assert constants.MARKETING_TOUCH_PATH in url
    assert params == {"seq": 0}                     # 一轮只问一次，seq 从 0 起
    assert headers["X-ZCode-App-Version"] == constants.CLIENT_APP_VERSION
    assert headers["X-Client-Language"] in ("zh-CN", "en-US")
    assert billing._touch_seq[0] == 1               # seq 只自增一次


def test_discover_empty_feed_still_skips_preview(monkeypatch):
    """feed 正常读到但无投放：直接定案「无可领」，不再打 preview 版本梯子。"""
    calls: list[str] = []

    def fake_request(method, url, headers, **kwargs):
        calls.append(url)
        return {"code": 0, "data": {"deliveries": []}}

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "preview_plans",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("feed 读到空投放也不该回退 preview")))
    assert billing.discover_plans("jwt-1") == []
    assert len(calls) == 1


def test_discover_falls_back_when_feed_unreadable(monkeypatch):
    """feed 响应不可读（非 JSON / deliveries 非列表）才回退旧 preview 链路。"""
    fallback = [{"plan_id": "legacy-plan", "name": "旧活动",
                 "description": "", "priority": 0, "grants": []}]

    def fake_request(method, url, headers, **kwargs):
        return {"code": 0, "data": {"deliveries": "unreadable"}}

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "preview_plans",
                        lambda token, profile=None: fallback)
    assert billing.discover_plans("jwt-1") == fallback


def test_discover_honors_rate_limit_cooldown(monkeypatch):
    """WAF 冷却期内 feed 也快速失败，不发任何真实请求。"""
    def forbidden(*a, **k):
        raise AssertionError("冷却期内不应发请求")

    billing._rate_limit_until[0] = billing.time.time() + 60
    monkeypatch.setattr(billing, "_request", forbidden)
    with pytest.raises(ZCodeBillingError) as ei:
        billing.discover_plans("jwt-1")
    assert ei.value.code == 429


def test_request_4xx_keeps_body_business_code(monkeypatch):
    """claim 的 1004 / 3007 落在 HTTP 400 的 JSON body 里，必须保留 code。"""
    class _Res:
        status_code = 400
        text = '{"code":1004,"msg":"not eligible for this plan yet"}'

        def json(self):
            return {"code": 1004, "msg": "not eligible for this plan yet"}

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
        billing._request("POST", "https://x", {})
    assert ei.value.code == 1004
    assert not ei.value.expired
    assert "1004" in ei.value.message
    # 下游按 code 出文案：不能被通用 HTTP 错误吞掉
    assert billing._CLAIM_FAIL[ei.value.code] == "不符合领取条件"


def test_request_4xx_string_code_is_normalized(monkeypatch):
    """上游把 code 写成字符串 "3007" 时归一为 int，换区重试分支照样生效。"""
    class _Res:
        status_code = 400
        text = '{"code":"3007","msg":"captcha verify failed"}'

        def json(self):
            return {"code": "3007", "msg": "captcha verify failed"}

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
        billing._request("POST", "https://x", {})
    assert ei.value.code == 3007
    assert isinstance(ei.value.code, int)


def test_request_4xx_non_json_is_generic_http_error(monkeypatch):
    """WAF/HTML 拦截页（无 JSON body）仍退回通用 HTTP 错误，不改旧语义。"""
    class _Res:
        status_code = 502
        text = "<html>blocked</html>"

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
    with pytest.raises(ZCodeBillingError) as ei:
        billing._request("GET", "https://x", {})
    assert ei.value.code == -1
    assert "HTTP 502" in ei.value.message


def test_app_version_is_3172():
    """v3.17 门槛：feed/claim 的 X-ZCode-App-Version 必须 >= 3.17.2。"""
    parts = tuple(int(p) for p in constants.CLIENT_APP_VERSION.split("."))
    assert parts >= (3, 17, 2)
    assert constants.USER_AGENT == f"ZCode/{constants.CLIENT_APP_VERSION}"


def test_start_plan_prompt_path_is_valid():
    """插件化迁移后着装文本仍可读（路径 bug 曾让着装静默失效）。"""
    from pathlib import Path
    from app.platforms.zcode import proxy

    previous = proxy._SYSTEM_JSON
    try:
        proxy._SYSTEM_JSON = None
        p = proxy._prompt()
        assert p.get("cliPrefix")
        assert Path(proxy.__file__).parent.joinpath(
            "protocol", "zcode_prompt.json").exists()
    finally:
        proxy._SYSTEM_JSON = previous
