"""Qoder / Trae 修复包回归（对齐 magpie packages/qoder 0.2.62 与 packages/trae 0.2.32）。

不联网：请求体造型（business/model_config/parameters/工具）、签到活动窗口、
额度四池解析与新端点双读、401 续期重发、Trae clientShape 二次领取、
claim code 0 回读、Kimi schema 重写、五 function 模型面。
"""
import asyncio
import calendar
import json
import time

import pytest

from app.clients import credit_parse
from app.platforms.qoder import proxy as qproxy
from app.platforms.qoder import client as qclient
from app.platforms.qoder.protocol import transport as qtransport
from app.platforms.trae import client as tclient
from app.platforms.trae import proxy_solo as tsolo


def _trae_cred():
    """远未临期的凭证（避开 run_checkin 的 token 刷新分支，刷新窗 24h）。"""
    return {"accessToken": "at", "refreshToken": "rt",
            "userId": "660000000000000000",
            "expiresAt": time.time() + 3 * 86400}


# ---------------------------------------------------------------------------
# Qoder：business / model_config / parameters（#1 #6 #7）
# ---------------------------------------------------------------------------
def _register(reasoning=True, efforts=("low", "high", "max"), windows=(180000, 1000000)):
    qproxy.register_models([{
        "id": "gmodel", "name": "GLM-5.3", "is_reasoning": reasoning,
        "thinks": reasoning, "always_thinks": False, "efforts": list(efforts),
        "default_effort": "high", "max_input_tokens": 180000,
        "windows": list(windows), "default_window": 180000,
        "format": "openai", "is_vl": False, "source": "system",
    }])


def test_qoder_business_carries_model_key_version_product():
    _register()
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 32000,
         "messages": [{"role": "user", "content": "这是一条会被截到十个字的提示词"}]},
        "gmodel")
    b = out["business"]
    # 上游 qoderBody（magpie qoder index.mjs L1495-1539）：product "app"、
    # version = COSY_VERSION 1.1.69、model_key = 该模型 key（plugins#692：
    # 不带 model_key 会被按 Auto 计费）、name = prompt 前 10 字
    assert b["product"] == "app"
    assert b["version"] == "1.1.69"
    assert b["model_key"] == "gmodel"
    assert b["name"] == "这是一条会被截到十个"[:10]
    # auto 请求不写 model_key：Qoder 对缺 model_key 的调用按 Auto 计费
    out_auto = qproxy.prepare_body({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, "auto")
    assert "model_key" not in out_auto["business"]
    assert out_auto["business"]["product"] == "app"


def test_qoder_model_config_built_from_entry_not_whole_listing():
    _register()
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 32000,
         "messages": [{"role": "user", "content": "hi"}]}, "gmodel")
    mc = out["model_config"]
    # 上游 modelConfig（index.mjs L1462-1494）：9 字段现造，绝不整条下发
    assert set(mc) == {"key", "display_name", "model", "format", "is_vl",
                       "is_reasoning", "api_key", "url", "source",
                       "max_input_tokens"}
    assert mc["key"] == "gmodel"
    assert mc["display_name"] == "GLM-5.3"
    assert mc["model"] == "" and mc["api_key"] == "" and mc["url"] == ""
    assert mc["max_input_tokens"] == 180000
    # 思考开启时 is_reasoning 跟条目
    assert mc["is_reasoning"] is True
    # 思考关闭（短预算不思考）→ is_reasoning 关
    out2 = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 512,
         "messages": [{"role": "user", "content": "hi"}]}, "gmodel")
    assert out2["model_config"]["is_reasoning"] is False
    # auto / 未知 key：沿用模板捕获的 Auto 条目（只换 key）
    out3 = qproxy.prepare_body({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, "auto")
    assert out3["model_config"]["key"] == "auto"
    assert out3["model_config"]["display_name"] == "Auto"


def test_qoder_parameters_effort_and_small_budget():
    _register()
    # 无档位 + 大预算：思考开，按模型缺省档位发 reasoning_effort（上游
    # effortFor：want == "" 时回 [true, m.defaultEffort]）
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 32000,
         "messages": [{"role": "user", "content": "hi"}]}, "gmodel")
    assert out["parameters"]["enable_thinking"] is True
    assert out["parameters"]["reasoning_effort"] == "high"
    assert out["parameters"]["max_tokens"] == 32000
    # context_length：默认窗口装得下请求就用默认（上游 windowFor）
    assert out["parameters"]["context_length"] == 180000
    # 请求档位拟合到模型清单档位：medium → 同距取更高档 high（上游 fitEffort）
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 32000, "reasoning_effort": "medium",
         "messages": [{"role": "user", "content": "hi"}]}, "gmodel")
    assert out["parameters"]["reasoning_effort"] == "high"
    # SMALL_BUDGET=1024：没点档位且 max_tokens ≤ 1024 → 不思考（plugins#643）
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 1024,
         "messages": [{"role": "user", "content": "hi"}]}, "gmodel")
    assert out["parameters"]["enable_thinking"] is False
    # 不会思考的模型：恒不思考、is_reasoning 关
    qproxy.register_models([{"id": "qfmodel", "name": "Flash", "thinks": False,
                             "is_reasoning": False}])
    out = qproxy.prepare_body(
        {"model": "qfmodel", "max_tokens": 32000,
         "messages": [{"role": "user", "content": "hi"}]}, "qfmodel")
    assert out["parameters"]["enable_thinking"] is False
    assert out["model_config"]["is_reasoning"] is False
    # 条目无窗口数据（windows/max_input_tokens 都缺）→ 不写 context_length
    assert "context_length" not in out["parameters"]
    qproxy._MODEL_ENTRIES.clear()


def test_qoder_parameters_context_length_grows_for_big_prompt():
    _register()
    big = "x" * 700_000  # ~233K token，超出默认 180K → 升到 1M 档
    out = qproxy.prepare_body(
        {"model": "gmodel", "max_tokens": 32000,
         "messages": [{"role": "user", "content": big}]}, "gmodel")
    assert out["parameters"]["context_length"] == 1000000
    qproxy._MODEL_ENTRIES.clear()


# ---------------------------------------------------------------------------
# Qoder：历史轮 thinking 回传（#8）
# ---------------------------------------------------------------------------
def test_qoder_history_reasoning_roundtrip():
    _register()
    body = {"model": "gmodel", "messages": [
        {"role": "user", "content": "问题"},
        # OpenAI 扩展字段：assistant 带 reasoning_content
        {"role": "assistant", "content": "", "reasoning_content": "上一轮的思考",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "结果"},
        # Claude thinking 块：并入 reasoning_content
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "块的思考"},
            {"type": "text", "text": "答案"}]},
    ]}
    msgs = qproxy.prepare_body(body, "gmodel")["messages"]
    with_tools = [m for m in msgs if m.get("role") == "assistant" and m.get("tool_calls")]
    assert with_tools and with_tools[0]["reasoning_content"] == "上一轮的思考"
    plain = [m for m in msgs if m.get("role") == "assistant" and not m.get("tool_calls")]
    assert plain and plain[0]["reasoning_content"] == "块的思考"
    assert plain[0]["content"] == "答案"
    # reasoning_details（OpenRouter 形态）也收
    body2 = {"model": "gmodel", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a",
         "reasoning_details": [{"text": "细节思考"}]}]}
    msgs2 = qproxy.prepare_body(body2, "gmodel")["messages"]
    assert msgs2[-1]["reasoning_content"] == "细节思考"
    # 只有思考没有正文的一轮整个丢下（与 Qoder 客户端一致）
    body3 = {"model": "gmodel", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "只有思考"}]}]}
    msgs3 = qproxy.prepare_body(body3, "gmodel")["messages"]
    assert all(m.get("role") != "assistant" for m in msgs3)


# ---------------------------------------------------------------------------
# Qoder：tools 过 typedUnions（#9）
# ---------------------------------------------------------------------------
def test_qoder_tools_oneof_typed():
    schema = {
        "oneOf": [{"type": "object", "properties": {"a": {"type": "string"}}},
                  {"$ref": "#/$defs/b"}],
        "$defs": {"b": {"type": "object", "properties": {}}},
    }
    tools = [{"type": "function", "function": {"name": "t", "description": "d",
                                               "parameters": schema}}]
    out = qproxy.prepare_body({"model": "gmodel", "messages": [], "tools": tools}, "gmodel")
    patched = out["tools"][0]["function"]["parameters"]
    # oneOf 无 type 且各分支都是 object（含 $ref 链）→ 补 "type":"object"
    assert patched["type"] == "object"
    # 分支与 $defs 不动（上游只补 oneOf 所在节点）
    assert "type" not in patched["oneOf"][1]
    # 入参未被改动（副本修改）
    assert "type" not in schema
    # 非 object 分支（如 string）不补
    out2 = qproxy.prepare_body(
        {"model": "gmodel", "messages": [],
         "tools": [{"type": "function", "function": {
             "name": "t2", "parameters": {
                 "oneOf": [{"type": "string"}, {"type": "null"}]}}}]}, "gmodel")
    assert "type" not in out2["tools"][0]["function"]["parameters"]


# ---------------------------------------------------------------------------
# Qoder：签到 CLAIMED 按活动窗口判定（#2）
# ---------------------------------------------------------------------------
def _window_campaigns():
    # 每日积分窗口：2026-11-06 10:00（北京）开、次日 09:59 收
    start = calendar.timegm((2026, 11, 6, 2, 0, 0))  # UTC 02:00 = 北京 10:00
    end = start + 86399
    return start, end, [
        {"actionType": "CLAIM_BENEFIT", "claimStatus": "CLAIMED",
         "campaignId": "c-daily",
         "startAt": start * 1000, "endAt": end * 1000, "benefit": {"amount": 100}},
    ]


def test_qoder_checkin_claimed_window():
    client = qclient.QoderClient({"deviceToken": "dt-x", "uid": "u1"})
    now = time.time()
    # 窗口内（startAt <= now < endAt）的 CLAIMED → 今日已领取
    inside = {"actionType": "CLAIM_BENEFIT", "claimStatus": "CLAIMED",
              "campaignId": "c1", "startAt": (now - 3600) * 1000,
              "endAt": (now + 3600) * 1000}
    client.check_status = lambda: {"campaigns": [inside]}
    r = client.do_checkin()
    assert r["ok"] and r["status"] == "今日已领取"
    # 窗口已过的 CLAIMED → 不算已领（修复：CLAIMED 不再看 startAt/endAt 时
    # 会把昨天的活动读成「今日已领取」而漏签）
    expired = {"actionType": "CLAIM_BENEFIT", "claimStatus": "CLAIMED",
               "campaignId": "c2", "startAt": (now - 26 * 3600) * 1000,
               "endAt": (now - 25 * 3600) * 1000}
    client.check_status = lambda: {"campaigns": [expired]}
    r2 = client.do_checkin()
    assert not r2["ok"]
    assert "无可用签到活动" in r2["status"]
    # 未开的 CLAIMED（startAt 在未来）→ 不算已领 + 下一场开启时刻
    future = {"actionType": "CLAIM_BENEFIT", "claimStatus": "CLAIMED",
              "campaignId": "c3", "startAt": (now + 7200) * 1000,
              "endAt": (now + 90000) * 1000}
    client.check_status = lambda: {"campaigns": [future]}
    r3 = client.do_checkin()
    assert not r3["ok"]
    assert "下一场" in r3["status"] and r3.get("next_open_at")
    # 下一场 = min(startAt, nextOpens) = 未开场次的 startAt
    assert r3["next_open_at"] == pytest.approx(now + 7200, rel=0.01)


def test_qoder_next_open_uses_end_for_long_windows():
    # nextOpens = max(endAt, startAt + 1 天)：窗口跑超过一天时取 endAt。
    # 已收窗的场次其 nextOpens 也在过去 → 无下一场（上游同样过滤 t > now）
    now = time.time()
    long_window = {"startAt": (now - 48 * 3600) * 1000,
                   "endAt": (now - 1 * 3600) * 1000}
    assert qclient._next_open_at([long_window], now) is None
    # 未来才开的场次：min(startAt, nextOpens) = startAt
    upcoming = {"startAt": (now + 48 * 3600) * 1000,
                "endAt": (now + 60 * 3600) * 1000}
    assert qclient._next_open_at([upcoming], now) == pytest.approx(now + 48 * 3600, rel=0.01)
    # 未开 + 已收并存：取仍会开启的最早时刻
    assert qclient._next_open_at([long_window, upcoming], now) == \
        pytest.approx(now + 48 * 3600, rel=0.01)


def test_qoder_checkin_claimable_still_claimed():
    client = qclient.QoderClient({"deviceToken": "dt-x", "uid": "u1"})
    start, end, campaigns = _window_campaigns()
    client.check_status = lambda: {"campaigns": [
        dict(campaigns[0], claimStatus="CLAIMABLE")]}
    client._checkin_request = lambda method, path, body=None: {
        "status": "CLAIMED", "benefit": {"amount": 100}}
    r = client.do_checkin()
    assert r["ok"] and "领取成功" in r["status"] and r["amount"] == 100


# ---------------------------------------------------------------------------
# Qoder：额度四池 + 新端点双读（#5）
# ---------------------------------------------------------------------------
def test_qoder_parse_usage_four_pools_and_total():
    env = {"displayMode": "qoder", "qoderUsage": {
        "userQuota": {"used": 30, "total": 100},
        "addOnQuota": {"used": 5, "total": 50},
        "orgResourcePackage": {"used": 10, "cap": 200},
        "dedicatedResourcePackages": [{"used": 1, "total": 20},
                                      {"remaining": 7, "total": 10}],
    }}
    p = credit_parse.parse_qoder(env)
    assert p["ok"]
    assert p["remaining"] == pytest.approx(331.0)   # 70 + 45 + 190 + 19 + 7
    assert p["capacity"] == pytest.approx(380.0)
    sources = [s["source"] for s in p["segments"]]
    assert sources.count("专属包") == 2 and "团队共享" in sources
    # 套餐用尽但加量包有余 → 不算耗尽（plugins#454）
    env2 = {"displayMode": "qoder", "qoderUsage": {
        "userQuota": {"used": 100, "total": 100},
        "addOnQuota": {"remaining": 25, "total": 50}}}
    assert credit_parse.parse_qoder(env2)["remaining"] == 25
    # 旧形态照常
    old = {"userQuota": {"used": 10, "total": 100, "remaining": 90},
           "addOnQuota": {"used": 0, "total": 0, "remaining": 0}}
    p3 = credit_parse.parse_qoder(old)
    assert p3["ok"] and p3["remaining"] == 90


def test_qoder_usage_dual_read(monkeypatch):
    calls = []

    def fake_bearer_get(url, token, timeout=30, extra=None):
        calls.append((url, dict(extra or {})))
        if url == qclient.region.QUOTA_URL_V2:
            return {"displayMode": "qoder", "qoderUsage": {
                "userQuota": {"used": 10, "total": 100}}}
        if url == qclient.region.PLAN_URL:
            return {"plan_tier_name": "Pro"}
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(qtransport, "bearer_get", fake_bearer_get)
    client = qclient.QoderClient({"deviceToken": "dt-x", "uid": "u1"})
    out = client.query_credits_detail()
    assert calls[0][0] == qclient.region.QUOTA_URL_V2
    # 新端点要 Cosy-ClientType: 10 + UA "Qoder"（上游 fetchUsage 头）
    assert calls[0][1].get("Cosy-ClientType") == "10"
    assert calls[0][1].get("User-Agent") == "Qoder"
    assert out["qoderUsage"]["userQuota"]["total"] == 100
    assert out["_plan"] == "Pro"


def test_qoder_usage_falls_back_to_legacy_endpoint(monkeypatch):
    calls = []

    def fake_bearer_get(url, token, timeout=30, extra=None):
        calls.append(url)
        if url == qclient.region.QUOTA_URL_V2:
            raise qtransport.CosyError("HTTP 404", status=404, body="not found")
        if url == qclient.region.PLAN_URL:
            raise qtransport.CosyError("HTTP 404", status=404, body="")
        return {"userQuota": {"used": 1, "total": 2, "remaining": 1}}

    monkeypatch.setattr(qtransport, "bearer_get", fake_bearer_get)
    client = qclient.QoderClient({"deviceToken": "dt-x", "uid": "u1"})
    out = client.query_credits_detail()
    assert calls[0] == qclient.region.QUOTA_URL_V2
    assert calls[1] == qclient.region.QUOTA_URL   # 旧端点保留
    assert out["userQuota"]["remaining"] == 1


# ---------------------------------------------------------------------------
# Qoder：反代 401 lapsed 先续期重发一次（#12）
# ---------------------------------------------------------------------------
def test_qoder_relogin_refreshes_via_refresh_token(monkeypatch):
    # _relogin 走「库不可用 → 内存内刷新」兜底：monkeypatch oauth 刷新接口
    from app.platforms.qoder.protocol import oauth as qoauth

    def fake_refresh(rt):
        return {"device_token": "dt-new", "refresh_token": "drt-new",
                "expires_at": 4102444800}

    monkeypatch.setattr(qoauth, "refresh_device_token", fake_refresh)
    account = {"_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old"}}
    assert qproxy._relogin(account) is True
    assert account["_cred"]["deviceToken"] == "dt-new"
    assert account["_cred"]["refreshToken"] == "drt-new"
    # 无 refreshToken：不续期
    assert qproxy._relogin({"_cred": {"deviceToken": "dt"}}) is False


class _QResp:
    def __init__(self, status_code=200, text="", lines=()):
        self.status_code = status_code
        self._text = text
        self._lines = list(lines)

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _QFakeClient:
    def __init__(self, responses):
        self.responses = list(responses)

    def stream(self, method, url, content=None, headers=None, timeout=None):
        return self.responses.pop(0)


def _sse_chunk(text="hi"):
    """一帧完整的 SSE（data 行 + 帧尾空行，iter_sse 以空行分帧）。"""
    inner = json.dumps({"choices": [{"delta": {"content": text}}]},
                       ensure_ascii=False)
    frame = "data: " + json.dumps({"headers": {}, "body": inner,
                                   "statusCodeValue": 200}, ensure_ascii=False)
    return [frame, ""]


def _chat_body():
    return {"model": "gmodel", "messages": [{"role": "user", "content": "hi"}]}


def test_qoder_stream_401_relogin_then_resend(monkeypatch):
    _register()
    account = {"id": "a1", "uid": "u1", "user_id": "u1", "platform": "qoder",
               "_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old",
                         "uid": "u1"}}
    relogin_calls = []

    def fake_relogin(acc):
        relogin_calls.append(1)
        acc["_cred"]["deviceToken"] = "dt-new"
        return True

    monkeypatch.setattr(qproxy, "_relogin", fake_relogin)
    monkeypatch.setattr(qproxy.http, "get_client",
                        lambda: _QFakeClient([
                            _QResp(401, text='{"code":401,"message":"token expired"}'),
                            _QResp(200, lines=[*_sse_chunk("hi"), "data: [DONE]", ""]),
                        ]))

    async def run():
        out = []
        async for ch in qproxy.stream_chat(account, _chat_body(), "dt-old"):
            out.append(ch)
        return out

    chunks = asyncio.run(run())
    assert len(relogin_calls) == 1          # 只续期一次
    assert any('"content":"hi"' in c or '"content": "hi"' in c for c in chunks)
    # 续期后 token 落回 account["_cred"]（供池层/下次请求使用）
    assert account["_cred"]["deviceToken"] == "dt-new"


def test_qoder_401_relogin_offloads_blocking_refresh(monkeypatch):
    """续期是同步 HTTP + 落库，必须在工作线程跑，不能冻住事件循环。"""
    import threading

    _register()
    account = {"id": "a1", "uid": "u1", "user_id": "u1", "platform": "qoder",
               "_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old",
                         "uid": "u1"}}
    seen = {}

    def fake_relogin(acc):
        seen["thread"] = threading.current_thread()
        acc["_cred"]["deviceToken"] = "dt-new"
        return True

    monkeypatch.setattr(qproxy, "_relogin", fake_relogin)
    monkeypatch.setattr(qproxy.http, "get_client",
                        lambda: _QFakeClient([
                            _QResp(401, text='{"code":401,"message":"token expired"}'),
                            _QResp(200, lines=[*_sse_chunk("hi"), "data: [DONE]", ""]),
                        ]))

    async def run():
        async for _ in qproxy.stream_chat(account, _chat_body(), "dt-old"):
            pass

    asyncio.run(run())
    assert seen["thread"] is not threading.main_thread()


def test_qoder_stream_401_with_business_code_not_relogin(monkeypatch):
    _register()
    account = {"id": "a1", "uid": "u1", "user_id": "u1", "platform": "qoder",
               "_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old"}}

    def fake_relogin(acc):
        raise AssertionError("quota 业务码不该触发续期")

    monkeypatch.setattr(qproxy, "_relogin", fake_relogin)
    monkeypatch.setattr(qproxy.http, "get_client",
                        lambda: _QFakeClient([
                            # 401 带 quota 业务码 110：按 429 透传，不续期
                            _QResp(401, text='{"code":110,"message":"usage limit"}'),
                        ]))

    async def run():
        async for _ in qproxy.stream_chat(account, _chat_body(), "dt-old"):
            pass

    with pytest.raises(qproxy.UpstreamError) as ei:
        asyncio.run(run())
    assert ei.value.status == 429


def test_qoder_stream_second_401_raises(monkeypatch):
    _register()
    account = {"id": "a1", "uid": "u1", "user_id": "u1", "platform": "qoder",
               "_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old"}}
    monkeypatch.setattr(qproxy, "_relogin", lambda acc: True)
    monkeypatch.setattr(qproxy.http, "get_client",
                        lambda: _QFakeClient([
                            _QResp(401, text='{"code":401,"message":"x"}'),
                            _QResp(401, text='{"code":401,"message":"x"}'),
                        ]))

    async def run():
        async for _ in qproxy.stream_chat(account, _chat_body(), "dt-old"):
            pass

    with pytest.raises(qproxy.UpstreamError) as ei:
        asyncio.run(run())
    assert ei.value.status == 401


def test_qoder_collect_401_relogin_then_resend(monkeypatch):
    _register()
    account = {"id": "a1", "uid": "u1", "user_id": "u1", "platform": "qoder",
               "_cred": {"deviceToken": "dt-old", "refreshToken": "drt-old"}}
    monkeypatch.setattr(qproxy, "_relogin", lambda acc: True)
    monkeypatch.setattr(qproxy.http, "get_client",
                        lambda: _QFakeClient([
                            _QResp(401, text='{"code":401,"message":"x"}'),
                            _QResp(200, lines=[*_sse_chunk("ok"), "data: [DONE]", ""]),
                        ]))
    result = asyncio.run(qproxy.collect_chat(account, _chat_body(), "dt-old"))
    assert result["choices"][0]["message"]["content"] == "ok"


def test_qoder_translate_keeps_lapsed_shape():
    # 无业务码 401/403 → 401（lapsed）；带业务码按业务语义
    assert qproxy.translate_http_failure(401, '{"code":401,"message":"x"}')[0] == 401
    assert qproxy.translate_http_failure(403, "plain")[0] == 401
    assert qproxy.translate_http_failure(401, '{"code":110,"message":"q"}')[0] == 429
    assert qproxy.translate_http_failure(403, '{"code":10605,"message":"{}"}')[0] == 503


# ---------------------------------------------------------------------------
# Trae：clientShape 二次领取（#3）与 claim 回读（#4）
# ---------------------------------------------------------------------------
def test_trae_shape_device_is_15_digits_from_uid():
    d = tclient.shape_device("1234567890")
    assert len(d) == 15 and d.isdigit()
    assert d == tclient.shape_device("1234567890")      # 确定性
    assert tclient.shape_device("999") != d
    mu = tclient.shape_market_user("1234567890")
    assert len(mu) == 36 and mu.count("-") == 4          # UUID v4 形态
    assert tclient.shape_session("u") .endswith("")      # 64 hex
    assert len(tclient.shape_session("u")) == 64


def test_trae_9074_second_claim_in_client_shape(monkeypatch):
    client = tclient.TraeClient(_trae_cred())
    state = {"status_calls": 0}

    def fake_http(method, url, headers, body=None, timeout=60):
        if url.endswith("/status"):
            state["status_calls"] += 1
            # 第二次是 claim 后回读：已入账
            checked = state["status_calls"] >= 2
            return {"code": 0, "checked_in": checked,
                    "enable": True, "credits": 100 if checked else 0}
        if url.endswith("/claim"):
            if body == {}:
                # clientShape 二次领取（body {}）
                state["shape_headers"] = dict(headers)
                return {"code": 0, "message": "success"}
            state["ug_headers"] = dict(headers)
            return {"code": 9074, "message": "当前参与用户太多"}
        if "ide_user_ent_usage" in url:
            return {"user_entitlement_pack_list": [
                {"group_name": "A", "entitlement_base_info": {"quota": {"credits_limit": 50}}}]}
        raise AssertionError(f"unexpected {url}")

    monkeypatch.setattr(tclient, "http_request", fake_http)
    result = client.run_checkin()
    assert result["ok"], result
    assert "领取成功" in result["status"]
    # 二次领取形态：uid 派生 15 位设备号 + trae-mate 同款头
    sh = state["shape_headers"]
    assert sh["x-device-id"] == tclient.shape_device("660000000000000000")
    assert len(sh["x-device-id"]) == 15
    assert sh["x-market-client-id"] == "VSCode 1.107.1"
    assert sh["user-agent"] == "VSCode 1.107.1 (TRAE SOLO CN)"
    assert sh["x-user-region"] == "CN"
    assert sh["package-type"] == "stable_cn"
    assert sh["app-version"] == "0.1.45"
    # 首发 claim 仍是 ug 形态（body 带 req_source）
    assert state["ug_headers"]["x-device-id"] == client.device_id


def test_trae_9074_reclaim_still_9074_is_terminal(monkeypatch):
    client = tclient.TraeClient(_trae_cred())

    def fake_http(method, url, headers, body=None, timeout=60):
        if url.endswith("/status"):
            return {"code": 0, "checked_in": False, "enable": True}
        if url.endswith("/claim"):
            return {"code": 9074, "message": "当前参与用户太多"}
        if "ide_user_ent_usage" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(tclient, "http_request", fake_http)
    result = client.run_checkin()
    assert not result["ok"]
    assert "9074" in result["status"]


def test_trae_claim_code0_reread_not_credited(monkeypatch):
    client = tclient.TraeClient(_trae_cred())

    def fake_http(method, url, headers, body=None, timeout=60):
        if url.endswith("/status"):
            return {"code": 0, "checked_in": False, "enable": True}
        if url.endswith("/claim"):
            return {"code": 0, "message": "success"}   # 上游自称成功
        if "ide_user_ent_usage" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(tclient, "http_request", fake_http)
    result = client.run_checkin()
    assert not result["ok"]
    assert "未入账" in result["status"] and "不再重试" in result["status"]


def test_trae_claim_code0_reread_credited_uses_status_credits(monkeypatch):
    client = tclient.TraeClient(_trae_cred())
    state = {"status_calls": 0}

    def fake_http(method, url, headers, body=None, timeout=60):
        if url.endswith("/status"):
            state["status_calls"] += 1
            if state["status_calls"] == 1:
                return {"code": 0, "checked_in": False, "enable": True}
            # 真实 claim 回包无 credits；回读 status 才有（credits 与
            # extra_credits 同为 100 时实得 100，不叠加）
            return {"code": 0, "checked_in": True, "enable": True,
                    "credits": 100, "extra_credits": 100}
        if url.endswith("/claim"):
            return {"code": 0, "message": "success"}
        if "ide_user_ent_usage" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(tclient, "http_request", fake_http)
    result = client.run_checkin()
    assert result["ok"]
    assert result["status"] == "领取成功 +100"


def test_trae_status_enable_false_is_inactive(monkeypatch):
    client = tclient.TraeClient(_trae_cred())

    def fake_http(method, url, headers, body=None, timeout=60):
        if url.endswith("/status"):
            return {"code": 0, "checked_in": False, "enable": False}
        if "ide_user_ent_usage" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(tclient, "http_request", fake_http)
    result = client.run_checkin()
    assert not result["ok"]
    assert "未开启" in result["status"]


# ---------------------------------------------------------------------------
# Trae：Kimi schema 重写 + 空 tool result 占位（#10）
# ---------------------------------------------------------------------------
def test_trae_moonshot_schema_rewrites():
    root = {"type": "object", "properties": {
        "op": {"enum": ["a", "b"]},                       # enum 无 type → string
        "n": {"const": 5},                                # const 无 type → integer
        "w": {"$ref": "#/$defs/w", "type": "object"},     # $ref 与 type 并存 → 内联
        "x": {"type": "string", "anyOf": [{"type": "string"},
                                          {"type": "null"}]},  # type+anyOf → 删 type
    }}
    root["$defs"] = {"w": {"type": "object", "properties": {"q": {"type": "string"}}}}
    assert tsolo.moonshot_schema(root) is True
    props = root["properties"]
    assert props["op"] == {"type": "string", "enum": ["a", "b"]}
    assert props["n"] == {"type": "integer", "const": 5}
    assert props["w"]["properties"] == {"q": {"type": "string"}}
    assert "type" not in props["x"] and "anyOf" in props["x"]
    # enum 混入 null → [t, "null"]；混多种类型说不出 → 不动
    mixed = {"enum": ["a", None]}
    assert tsolo.moonshot_schema(mixed) is True
    assert mixed["type"] == ["string", "null"]
    unsayable = {"enum": ["a", 1]}
    tsolo.moonshot_schema(unsayable)
    assert "type" not in unsayable


def test_trae_prepare_only_rewrites_moonshot_models():
    tools = [{"type": "function", "function": {
        "name": "f", "description": "d",
        "parameters": {"properties": {"op": {"enum": ["a"]}}}}}]

    def packed(model):
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}],
                "tools": json.loads(json.dumps(tools))}
        out = tsolo.prepare_body(body)
        return json.loads(out["tools"][0]["function"]["parameters"])

    kimi = packed("kimi-k3")
    assert kimi["properties"]["op"] == {"type": "string", "enum": ["a"]}
    glm = packed("glm-5.2")
    assert "type" not in glm["properties"]["op"]      # 非 Kimi 模型一字不动


def test_trae_empty_tool_result_gets_placeholder():
    body = {"model": "glm-5.2", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "run", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": ""},
        {"role": "tool", "tool_call_id": "c2", "content": [{"type": "text", "text": "   "}]},
    ]}
    out = tsolo.prepare_body(body)
    texts = [m["content"][0]["text"] for m in out["messages"] if m.get("role") == "tool"]
    assert texts == ["(no output)", "(no output)"]


# ---------------------------------------------------------------------------
# Trae：五 function 模型面 + chatModel 过滤（#11）
# ---------------------------------------------------------------------------
def _cfg(cid, name, **kw):
    cfg = {"config_name": cid, "usage": "chat_completion",
           "display_config": {"display_name": name}}
    cfg.update(kw)
    return cfg


def test_trae_merge_functions_filter_and_listed_by():
    groups = {
        "chat_v3": [
            _cfg("glm-5.2", "GLM-5.2",
                 model_detail_list=[{"model_name": "glm-5.2__dev",
                                     "max_tokens": 32000}]),
            _cfg("summary", "Summary", usage="summary"),           # 非 chat_completion
            _cfg("custom_model_1", "C"),                            # 自定义槽位
            _cfg("off-one", "Off", config_switch=False),            # 被关掉
            _cfg("hide-one", "H", is_invisible_to_user=True),       # 不可见
        ],
        "solo_work_lite": [
            _cfg("glm-5.2", "GLM-5.2"),
            _cfg("kimi-k3", "Kimi K3"),
        ],
        "solo_agent": [
            _cfg("deepseek-v4.1-flash", "DeepSeek-V4.1-Flash",
                 model_detail_list=[{"model_name": "deepseek-v4.1-flash__dev",
                                     "max_tokens": 32000}]),
        ],
    }
    models = tsolo._merge_function_models(groups)
    by_id = {m["id"]: m for m in models}
    # 过滤：只剩可对话模型
    assert set(by_id) == {"glm-5.2", "kimi-k3", "deepseek-v4.1-flash"}
    # glm-5.2 两边都列：chat_v3 的条目带 __dev → 从 chat_v3 问
    assert by_id["glm-5.2"]["listed_by"] == "chat_v3"
    assert by_id["kimi-k3"]["listed_by"] == "solo_work_lite"
    assert by_id["deepseek-v4.1-flash"]["listed_by"] == "solo_agent"


def test_trae_merge_misnamed_entry_loses():
    # chat_v3 把 deepseek 叫成别人的名字（plugins#681）：SOLO 的正名条目赢
    groups = {
        "chat_v3": [
            _cfg("deepseek-v4.1-flash", "DeepSeek-V4-Flash 正式版"),
            _cfg("DeepSeek-V4-Flash-Official", "DeepSeek-V4-Flash 正式版"),
        ],
        "solo_work_lite": [
            _cfg("deepseek-v4.1-flash", "DeepSeek-V4.1-Flash"),
        ],
    }
    models = tsolo._merge_function_models(groups)
    by_id = {m["id"]: m for m in models}
    assert by_id["deepseek-v4.1-flash"]["listed_by"] == "solo_work_lite"
    assert by_id["deepseek-v4.1-flash"]["name"] == "DeepSeek-V4.1-Flash"


def test_trae_fetch_models_sync_batch_then_fallback(monkeypatch):
    account = {"uid": "u1", "_cred": {"deviceFingerprint": {
        "device_id": "1", "session_id": "2", "machine_id": "3"}}}

    batch_resp = {"function_configs": [
        {"function": "chat_v3", "config_info_list": [
            _cfg("glm-5.2", "GLM-5.2",
                 model_detail_list=[{"model_name": "glm-5.2__dev",
                                     "max_tokens": 32000}])]},
        {"function": "solo_work_lite", "config_info_list": [
            _cfg("kimi-k3", "Kimi K3")]},
    ]}

    class _Resp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            if self._payload is None:
                raise ValueError("no json")
            return self._payload

    class _Client:
        def __init__(self, plan):
            self.plan = list(plan)
            self.urls = []

        def post(self, url, json=None, headers=None, timeout=None):
            self.urls.append(url)
            return self.plan.pop(0)

    # 批量成功：一发拿全
    fake = _Client([_Resp(200, batch_resp)])
    monkeypatch.setattr(tsolo.http, "get_sync_client", lambda: fake)
    models = tsolo.fetch_models_sync(account, "at")
    assert fake.urls[0] == tsolo.BATCH_MODELS_URL
    assert {m["id"]: m["listed_by"] for m in models} == {
        "glm-5.2": "chat_v3", "kimi-k3": "solo_work_lite"}

    # 批量挂 → 逐 function 兜底（失败的 function 跳过）
    plan = [_Resp(500, text="boom")]
    for fn in tsolo.FUNCTIONS:
        if fn == "solo_work_lite":
            plan.append(_Resp(200, {"config_info_list": [_cfg("kimi-k3", "Kimi K3")]}))
        else:
            plan.append(_Resp(500, text="boom"))
    fake2 = _Client(plan)
    monkeypatch.setattr(tsolo.http, "get_sync_client", lambda: fake2)
    models2 = tsolo.fetch_models_sync(account, "at")
    assert fake2.urls[0] == tsolo.BATCH_MODELS_URL
    assert [m["id"] for m in models2] == ["kimi-k3"]
    assert models2[0]["listed_by"] == "solo_work_lite"


def test_trae_chat_functions_and_wrong_function_retry(monkeypatch):
    # listed_by 优先，另一个 function 作备选
    assert tsolo._chat_functions({"listed_by": "chat_v3"}, "solo_work_lite") == \
        ["chat_v3", "solo_work_lite"]
    assert tsolo._chat_functions(None, "solo_work_lite")[0] == "solo_work_lite"
    # wrongFunction 码集（上游 wrongFunction）
    assert tsolo._wrong_function_error(json.dumps({"code": 4001, "message": "m"}))
    assert tsolo._wrong_function_error(json.dumps({"code": "4023"}))
    assert tsolo._wrong_function_error(json.dumps({"code": 1005}))
    assert not tsolo._wrong_function_error(json.dumps({"code": 4008}))

    # collect_chat：首个 function 回 4023 → 换下一个重问一次
    # （本例测 v3 的 function 轮换：把 v5 关掉，强制走 v3 回退链路）
    async def no_v5(*args, **kwargs):
        raise tsolo.proxy_v5.V5Unavailable("v5 disabled in this test")

    monkeypatch.setattr(tsolo.proxy_v5, "collect_chat", no_v5)
    account = {"uid": "u1", "_cred": {}}
    meta = {"listed_by": "chat_v3"}
    calls = []

    async def fake_collect(account, payload, token):
        calls.append(payload["function"])
        if payload["function"] == "chat_v3":
            raise tsolo.UpstreamError(200, json.dumps({"code": 4023, "message": "model is unknown"}))
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    monkeypatch.setattr(tsolo, "_collect_once", fake_collect)
    result = asyncio.run(tsolo.collect_chat(
        account, {"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]},
        "at", meta))
    assert calls == ["chat_v3", "solo_work_lite"]
    assert result["choices"][0]["message"]["content"] == "ok"

    # 非 wrongFunction 错误不重试
    calls.clear()

    async def fake_collect2(account, payload, token):
        calls.append(payload["function"])
        raise tsolo.UpstreamError(200, json.dumps({"code": 4008, "message": "quota"}))

    monkeypatch.setattr(tsolo, "_collect_once", fake_collect2)
    with pytest.raises(tsolo.UpstreamError):
        asyncio.run(tsolo.collect_chat(
            account, {"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]},
            "at", meta))
    assert calls == ["chat_v3"]


def test_qoder_max_tokens_clamped_by_cap():
    """0.2.63 outputCap：lmodel 上限 131072——请求要得更高钳到上限，更低照发。"""
    from app.platforms.qoder import proxy as q
    out = {"parameters": {"max_tokens": 500000}}
    q._clamp_max_tokens(out, None, "lmodel")
    assert out["parameters"]["max_tokens"] == 131072
    out2 = {"parameters": {"max_tokens": 8000}}
    q._clamp_max_tokens(out2, None, "lmodel")
    assert out2["parameters"]["max_tokens"] == 8000
    # 未知上限的模型不钳
    out3 = {"parameters": {"max_tokens": 999999}}
    q._clamp_max_tokens(out3, None, "unknown-model")
    assert out3["parameters"]["max_tokens"] == 999999


def test_qoder_reclamp_from_error():
    """0.2.63 reclamp：错误文案带 Range 区间 → 记住上限并钳本次请求体。"""
    from app.platforms.qoder import proxy as q
    body = {"parameters": {"max_tokens": 500000}}
    assert q._reclamp_from_error(
        body,
        'Error in upstream response: Range of max_tokens should be [1, 131072]',
        "deepseek-v4")
    assert body["parameters"]["max_tokens"] == 131072
    assert q._LEARNED_CAPS["deepseek-v4"] == 131072
    # 下一次请求直接按习得上限钳（outputCap 优先级：习得 > 条目 > 兜底）
    out = {"parameters": {"max_tokens": 500000}}
    q._clamp_max_tokens(out, None, "deepseek-v4")
    assert out["parameters"]["max_tokens"] == 131072
    # 无区间文案不钳
    body2 = {"parameters": {"max_tokens": 500000}}
    assert not q._reclamp_from_error(body2, "some other error", "m1")
    assert body2["parameters"]["max_tokens"] == 500000
    q._LEARNED_CAPS.pop("deepseek-v4", None)


def test_trae_max_effort_maps_to_extra_high():
    """0.2.33 topsAtXhigh（请求侧）：max 档 → extra_high（Trae CN 顶格档的
    对外别名——极高是 DeepSeek-V4.1-Flash/GLM-5.3/Kimi-K3 这类模型的顶格），
    其余档位映射保持原语义。"""
    from app.platforms.trae import proxy_solo as ts
    body = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "max"}
    out = ts.prepare_body(body)
    assert out["reasoning_effort"] == "extra_high"
    # 显式档位照旧
    body2 = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
             "reasoning_effort": "low"}
    out2 = ts.prepare_body(body2)
    assert out2["reasoning_effort"] == "light"
    # 未知名仍剥掉（宁缺勿拒）
    body3 = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
             "reasoning_effort": "bogus"}
    out3 = ts.prepare_body(body3)
    assert "reasoning_effort" not in out3
