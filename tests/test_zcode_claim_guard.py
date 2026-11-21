"""ZCode claim 门禁三态 + 忙码同字节重试回归（magpie 0.1.61 对齐）。

覆盖点：
- ``client_configs``：带 platform 参数、失败不缓存（读不到 ≠ 读到没有）；
- ``claim_guard_state`` 三态（缺失=false / 读不到=None / enabled!==false=true）；
- ``claim_plan`` 无校验直发（skip_captcha 不带验签头）；
- 反代忙码（3008/3009/3010）同字节重问（1s/2s，官方节奏）后再谈降级。
"""
import asyncio
import json

import httpx
import pytest

from app.platforms.zcode.protocol import billing
from app.platforms.zcode.protocol import constants as zc


@pytest.fixture(autouse=True)
def _fresh_config_cache():
    """每个用例重置 configs 缓存，避免 TTL 内串味。"""
    billing._config_cache.update({"at": 0.0, "value": None})
    yield
    billing._config_cache.update({"at": 0.0, "value": None})


@pytest.fixture(autouse=True)
def _pin_billing_version(monkeypatch):
    """bill 族版本密封：manifest 跟版固定走钉定兜底，不打网络。

    跟版行为（manifest 最新版优先 / 失败回退钉定 / UA 同号）在本文件
    ``test_billing_app_version_*`` 系列单独覆盖。
    """
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: None)


class _FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = json.dumps(body)

    def json(self):
        return json.loads(self._body)


class _FakeHttpx:
    """替换 billing.httpx.Client：捕获请求参数，回固定响应。"""

    last_params = None
    last_url = None
    status = 200
    body = {}

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None, **kw):
        type(self).last_url = url
        type(self).last_params = params
        return _FakeResp(type(self).status, type(self).body)


# ── client_configs ───────────────────────────────────────────────────────────
def test_client_configs_sends_version_and_platform(monkeypatch):
    monkeypatch.setattr(billing.httpx, "Client", _FakeHttpx)
    _FakeHttpx.status = 200
    _FakeHttpx.body = {"data": {"configs": {"captcha": {"enabled": False}}}}
    out = billing.client_configs()
    assert out == {"captcha": {"enabled": False}}
    assert _FakeHttpx.last_params["app_version"] == zc.CLIENT_APP_VERSION
    assert _FakeHttpx.last_params["platform"] == zc.CLIENT_PLATFORM


def test_client_configs_failure_returns_none_and_not_cached(monkeypatch):
    monkeypatch.setattr(billing.httpx, "Client", _FakeHttpx)
    _FakeHttpx.status = 500
    _FakeHttpx.body = {}
    assert billing.client_configs() is None
    # 失败不进缓存：下一次仍会真发请求
    assert billing._config_cache["value"] is None
    _FakeHttpx.status = 200
    _FakeHttpx.body = {"data": {"configs": {}}}
    assert billing.client_configs() == {}


def test_client_configs_caches_success(monkeypatch):
    monkeypatch.setattr(billing.httpx, "Client", _FakeHttpx)
    _FakeHttpx.status = 200
    _FakeHttpx.body = {"data": {"configs": {"captcha": None}}}
    assert billing.client_configs() == {"captcha": None}
    _FakeHttpx.body = {"data": {"configs": {"captcha": {"enabled": True}}}}
    # 10 分钟 TTL 内不重读
    assert billing.client_configs() == {"captcha": None}


# ── claim_guard_state 三态 ───────────────────────────────────────────────────
def test_guard_missing_captcha_means_no_check(monkeypatch):
    monkeypatch.setattr(billing, "client_configs", lambda timeout=15: {"other": 1})
    assert billing.claim_guard_state() is False


def test_guard_read_failure_is_unknown(monkeypatch):
    monkeypatch.setattr(billing, "client_configs", lambda timeout=15: None)
    assert billing.claim_guard_state() is None


def test_guard_enabled_true_is_guarded(monkeypatch):
    monkeypatch.setattr(billing, "client_configs",
                        lambda timeout=15: {"captcha": {"enabled": True}})
    assert billing.claim_guard_state() is True


def test_guard_enabled_absent_counts_guarded(monkeypatch):
    # enabled !== false：键缺失也当有校验（上游同口径）
    monkeypatch.setattr(billing, "client_configs",
                        lambda timeout=15: {"captcha": {"sceneId": "s"}})
    assert billing.claim_guard_state() is True


def test_guard_enabled_false_means_no_check(monkeypatch):
    monkeypatch.setattr(billing, "client_configs",
                        lambda timeout=15: {"captcha": {"enabled": False}})
    assert billing.claim_guard_state() is False


def test_guard_non_object_captcha_is_unknown(monkeypatch):
    monkeypatch.setattr(billing, "client_configs",
                        lambda timeout=15: {"captcha": "weird"})
    assert billing.claim_guard_state() is None
    monkeypatch.setattr(billing, "client_configs",
                        lambda timeout=15: {"captcha": ["a"]})
    assert billing.claim_guard_state() is None


# ── claim_plan skip_captcha ─────────────────────────────────────────────────
def test_claim_plan_requires_param_by_default():
    with pytest.raises(billing.ZCodeBillingError):
        billing.claim_plan("jwt", "p1", "")


def test_claim_plan_skip_captcha_sends_no_captcha_header(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, json_body=None):
        seen["headers"] = headers
        seen["body"] = json_body
        return {"code": 0, "data": {"plan": {"starts_at": 0, "ends_at": 0},
                                    "server_time": 0}}

    monkeypatch.setattr(billing, "_request", fake_request)
    out = billing.claim_plan("jwt", "p1", "", skip_captcha=True)
    assert out["plan_id"] == "p1"
    assert zc.CAPTCHA_HEADER not in seen["headers"]
    assert seen["body"] == {"plan_id": "p1"}


def test_claim_plan_with_param_keeps_captcha_headers(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, json_body=None):
        seen["headers"] = headers
        return {"code": 0, "data": {"plan": {}, "server_time": 0}}

    monkeypatch.setattr(billing, "_request", fake_request)
    billing.claim_plan("jwt", "p1", "par", "cn")
    assert seen["headers"][zc.CAPTCHA_HEADER] == "par"
    assert seen["headers"][zc.CAPTCHA_REGION_HEADER] == "cn"


# ── billing 路径版本动态跟随（官方升级后 claim 门槛随之抬高）────────────────
def test_billing_app_version_follows_manifest(monkeypatch):
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: "3.18.2")
    assert billing.billing_app_version() == "3.18.2"


def test_billing_app_version_falls_back_to_pinned(monkeypatch):
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: None)
    assert billing.billing_app_version() == zc.CLIENT_APP_VERSION


def test_billing_app_version_never_raises(monkeypatch):
    def boom(profile=None):
        raise RuntimeError("manifest exploded")

    monkeypatch.setattr(billing, "latest_client_version", boom)
    assert billing.billing_app_version() == zc.CLIENT_APP_VERSION


def test_identity_headers_ua_follows_app_version():
    """显式传版本时 UA 与 X-ZCode-App-Version 同号（官方客户端一致性）。"""
    from app.platforms.zcode.protocol import identity
    h = identity.identity_headers(None, app_version="3.18.2")
    assert h["User-Agent"] == "ZCode/3.18.2"
    assert h["X-ZCode-App-Version"] == "3.18.2"
    # 不传时维持钉定口径（聊天着装基准）
    h2 = identity.identity_headers(None)
    assert h2["User-Agent"] == zc.USER_AGENT
    assert h2["X-ZCode-App-Version"] == zc.CLIENT_APP_VERSION


def test_claim_plan_sends_manifest_version(monkeypatch):
    """claim 的版本头/UA 跟 manifest 最新版（官方升级后不再被版本门槛拒）。"""
    from app.platforms.zcode.protocol import identity
    seen = {}

    def fake_request(method, url, headers, json_body=None):
        seen["headers"] = headers
        return {"code": 0, "data": {"plan": {}, "server_time": 0}}

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: "3.18.2")
    billing.claim_plan("jwt", "p1", "", "", None, skip_captcha=True)
    assert seen["headers"]["X-ZCode-App-Version"] == "3.18.2"
    assert seen["headers"]["User-Agent"] == "ZCode/3.18.2"


def test_fetch_balance_sends_manifest_version(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, params=None, **kw):
        seen["headers"] = headers
        seen["params"] = params
        return {"code": 0, "data": {}}

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: "3.18.2")
    billing.fetch_balance("jwt", None)
    assert seen["headers"]["X-ZCode-App-Version"] == "3.18.2"
    assert seen["params"]["app_version"] == "3.18.2"


def test_touch_once_sends_manifest_version(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, params=None, **kw):
        seen["headers"] = headers
        return {"code": 0, "data": {"deliveries": []}}

    monkeypatch.setattr(billing, "_request", fake_request)
    monkeypatch.setattr(billing, "latest_client_version",
                        lambda profile=None: "3.18.2")
    billing._touch_once("jwt", None)
    assert seen["headers"]["X-ZCode-App-Version"] == "3.18.2"


# ── 忙码同字节重试（反代 Plan 通道）─────────────────────────────────────────
def test_busy_response_detects_busy_codes_only():
    assert proxy_busy('{"code":3008,"msg":"user concurrency limit exceeded"}')
    assert proxy_busy('{"code":3009,"msg":"model concurrency limit exceeded"}')
    assert proxy_busy('{"code":3010,"msg":"busy"}')
    assert not proxy_busy('{"code":3002,"msg":"rate limited"}')     # 限流不算忙码
    assert not proxy_busy('{"code":1005,"msg":"quota"}')
    assert not proxy_busy('not json')
    assert not proxy_busy('')


def proxy_busy(text):
    from app.platforms.zcode import proxy as zp
    return zp._busy_response(200, text)


class _FakeAsyncClient:
    """collect_chat 的假上游：按序回响应，记录每次发出的 body。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.posts = []

    async def post(self, url, headers=None, content=None, timeout=None):
        self.posts.append(bytes(content))
        return self.responses.pop(0)


_ANTHROPIC_OK = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "glm-5.3",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1},
}


def test_collect_chat_retries_same_bytes_on_busy(monkeypatch):
    """3008 ×2 后成功：同字节重问 1s/2s 节奏，不降级不换号。"""
    from app.platforms.zcode import proxy as zp

    busy = httpx.Response(
        429, text='{"code":3008,"msg":"user concurrency limit exceeded"}')
    ok = httpx.Response(200, json=_ANTHROPIC_OK)
    fake = _FakeAsyncClient([busy, busy, ok])
    monkeypatch.setattr(zp.http, "get_client", lambda: fake)

    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    account = {"id": "a1", "_cred": {"zcodejwttoken": "jwt", "uid": "u1"}}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    out = asyncio.run(zp.collect_chat(account, body, "jwt"))
    assert out["choices"][0]["message"]["content"] == "hi"
    assert len(fake.posts) == 3
    # 同字节：三次发出的 body 完全一致
    assert fake.posts[0] == fake.posts[1] == fake.posts[2]
    assert sleeps == list(zp.BUSY_WAITS)      # 1s / 2s，官方节奏


def test_collect_chat_gives_up_after_busy_waits(monkeypatch):
    """3008 打满重问次数仍忙：按原失败上抛（池层按 ERR_SOFT_RATE 短冷却）。"""
    from app.platforms.zcode import proxy as zp

    busy_text = '{"code":3008,"msg":"user concurrency limit exceeded"}'
    fake = _FakeAsyncClient([
        httpx.Response(429, text=busy_text),
        httpx.Response(429, text=busy_text),
        httpx.Response(429, text=busy_text),
    ])
    monkeypatch.setattr(zp.http, "get_client", lambda: fake)
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    account = {"id": "a1", "_cred": {"zcodejwttoken": "jwt", "uid": "u1"}}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(zp.UpstreamError):
        asyncio.run(zp.collect_chat(account, body, "jwt"))
    assert len(fake.posts) == len(zp.BUSY_WAITS) + 1


async def _noop():
    return None


# ── 忙码持续撞墙：账号收窄 + 平台停打（busyHold）────────────────────────────
def _reset_busy_state():
    from app.platforms.zcode import spec as zspec
    with zspec._busy_lock:
        zspec._busy_hits.clear()
        zspec._busy_until = 0.0


def test_note_busy_cap_arms_hold_after_n_hits(monkeypatch):
    """窗口内 BUSY_N 次撞墙 → 平台 hold 3 分钟；hold 内事件不计（防自我续期）。"""
    from app.platforms.zcode import spec as zspec
    _reset_busy_state()
    for _ in range(zspec.BUSY_N):
        zspec.note_busy_cap()
    assert zspec.busy_held()
    # hold 生效期间继续撞不续期
    for _ in range(zspec.BUSY_N * 2):
        zspec.note_busy_cap()
    with zspec._busy_lock:
        remain = zspec._busy_until
    zspec.note_busy_cap()
    with zspec._busy_lock:
        assert zspec._busy_until == remain
    assert zspec.busy_hold_message()
    _reset_busy_state()


def test_note_busy_cap_window_slides(monkeypatch):
    """超过窗口的旧撞墙滑出：不连续则永远不武装。"""
    from app.platforms.zcode import spec as zspec
    _reset_busy_state()
    ticks = iter([0.0, 10.0, 20.0, 30.0, 100.0, 100.0, 100.0])   # 前四次间隔 10s，第五次已出窗
    monkeypatch.setattr(zspec.time, "time", lambda: next(ticks))
    for _ in range(5):
        zspec.note_busy_cap()
    assert not zspec.busy_held()
    _reset_busy_state()


def test_busy_held_guard_blocks_plan_only(monkeypatch):
    """hold 门禁：Plan 通道拦截返回 429+文案；API Key 通道放行。"""
    from app.platforms.zcode import proxy as zp
    from app.platforms.zcode import spec as zspec
    _reset_busy_state()
    for _ in range(zspec.BUSY_N):
        zspec.note_busy_cap()
    assert zp._busy_held_guard({"id": "a1"}, True) is not None
    assert zp._busy_held_guard({"id": "a1"}, False) is None   # Key 通道放行
    assert zp._busy_held_guard({"id": "a1"}, True)[0] == 429
    _reset_busy_state()


def test_collect_chat_busy_gives_up_records_sustained(monkeypatch):
    """忙码重问打满仍忙：触发收窄判定 + 平台计数（_busy_sustained 被调用）。"""
    from app.platforms.zcode import proxy as zp
    from app.platforms.zcode import spec as zspec
    import app.services.proxy.pool as pool_mod
    _reset_busy_state()
    busy_text = '{"code":3008,"msg":"user concurrency limit exceeded"}'
    fake = _FakeAsyncClient([
        httpx.Response(429, text=busy_text),
        httpx.Response(429, text=busy_text),
        httpx.Response(429, text=busy_text),
    ])
    monkeypatch.setattr(zp.http, "get_client", lambda: fake)
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    calls = {"narrow": 0, "cap": 0}

    def fake_narrow(aid, channel, platform):
        calls["narrow"] += 1
        return False

    monkeypatch.setattr(pool_mod, "note_busy_narrow", fake_narrow)
    monkeypatch.setattr(zspec, "note_busy_cap", lambda: calls.__setitem__("cap", calls["cap"] + 1))
    # proxy._busy_sustained 里 pool 是延迟导入的模块属性：直接 patch 模块
    import app.services.proxy.pool as pool_real
    monkeypatch.setattr(pool_real, "note_busy_narrow", fake_narrow)
    account = {"id": "a1", "_cred": {"zcodejwttoken": "jwt", "uid": "u1"}}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(zp.UpstreamError):
        asyncio.run(zp.collect_chat(account, body, "jwt"))
    assert len(fake.posts) == len(zp.BUSY_WAITS) + 1
    assert calls["narrow"] == 1
    assert calls["cap"] == 1
    _reset_busy_state()


def test_stream_chat_busy_hold_local_fail_falls_back(monkeypatch):
    """hold 期流式请求：Plan 通道本地快速失败，有 API Key 则自动降级成功。"""
    from app.platforms.zcode import proxy as zp
    from app.platforms.zcode import spec as zspec
    _reset_busy_state()
    for _ in range(zspec.BUSY_N):
        zspec.note_busy_cap()

    class _KeyClient:
        async def post(self, url, headers=None, content=None, timeout=None):
            # 只有 Key 通道被真实发出（hold 期 Plan 不发网络）
            assert "api.z.ai" in url
            return httpx.Response(200, json=_ANTHROPIC_OK)

    monkeypatch.setattr(zp.http, "get_client", lambda: _KeyClient())
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    account = {"id": "a1",
               "_cred": {"zcodejwttoken": "jwt", "apiKey": "sk-x", "uid": "u1"}}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    out = asyncio.run(zp.collect_chat(account, body, "jwt"))
    assert out["choices"][0]["message"]["content"] == "hi"
    _reset_busy_state()


def test_stream_chat_busy_hold_no_key_raises_429(monkeypatch):
    """hold 期无 API Key：抛 429 UpstreamError，一次网络请求都不发。"""
    from app.platforms.zcode import proxy as zp
    from app.platforms.zcode import spec as zspec
    _reset_busy_state()
    for _ in range(zspec.BUSY_N):
        zspec.note_busy_cap()

    class _NoNet:
        def post(self, *a, **kw):
            raise AssertionError("hold 期不应发出网络请求")

    monkeypatch.setattr(zp.http, "get_client", lambda: _NoNet())
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    account = {"id": "a1", "_cred": {"zcodejwttoken": "jwt", "uid": "u1"}}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(zp.UpstreamError) as ei:
        asyncio.run(zp.collect_chat(account, body, "jwt"))
    assert ei.value.status == 429
    assert "已暂停" in ei.value.body
    _reset_busy_state()


def test_busy_codes_classified_as_soft_rate():
    """忙码进池层仍是 ERR_SOFT_RATE（3008/3009/3010 全员在册）。"""
    from app.services.proxy import pool
    body = '{"code":3010,"msg":"busy"}'
    assert pool.classify(429, body, "zcode") == pool.ERR_SOFT_RATE
