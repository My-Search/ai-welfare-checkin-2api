"""MiniMax Code 纯逻辑回归：签名黄金向量 / OAuth 设备码 / 聊天双向翻译 /
签到面板 / 计划窗口 / 积分账本额度 / 模型清单解析 / 平台注册。

不联网（mock ``http_request`` / 假异步客户端）。签名向量来自 magpie
``packages/minimax`` 的 ``sign.test.mjs``（mcode 0.6.2 口径），计划窗口向量
来自其 ``usage.test.mjs``——console 的 ``*_used_percent`` 实测是 ``"24%"``
字符串，parseFloat 语义是解析正确的前提。
"""
import json
import time
import urllib.parse

import pytest

from app.clients import credit_parse
from app.platforms.minimax import client as mm_client
from app.platforms.minimax import constants as C
from app.platforms.minimax import oauth as mm_oauth
from app.platforms.minimax import proxy as mm_proxy


# ---------------------------------------------------------------------------
# 账号 API 签名（magpie sign.test.mjs 黄金向量）
# ---------------------------------------------------------------------------
def _site(site_id="minimax"):
    site = dict(C.SITES[site_id])
    if site_id == "minimax":
        site["agent"] = "https://agent.minimaxi.com"
    else:
        site["agent"] = "https://agent.minimax.io"
    return site


_NOW = 1790000000123


def test_sign_get_matches_golden_vector():
    site = _site()
    query = C.account_query(site, "0", now_ms=_NOW, tz_offset=28800,
                            platform="darwin")
    assert query == ("device_platform=mcode&biz_id=3&app_id=3001&version_code=22201"
                     "&unix=1790000000123&timezone_offset=28800&sys_language=zh&lang=zh"
                     "&device_id=0&os_name=darwin&browser_name=mcode&user_id=0&client=mcode")
    url, headers = C.sign_account(site, "/v1/api/user/info", query, "tok", None, _NOW)
    assert url == f"https://agent.minimaxi.com/v1/api/user/info?{query}"
    assert headers["yy"] == "ea384f50aae587ea2048557a2e1b30b1"
    assert headers["x-signature"] == "03015677c012162b07bc060014868ead"
    assert headers["x-timestamp"] == "1790000000"
    assert headers["Authorization"] == "Bearer tok"
    assert headers["User-Agent"] == "MiniMaxCode"


def test_sign_post_matches_golden_vector():
    site = _site("minimax-global")
    query = C.account_query(site, "u-42", now_ms=_NOW, tz_offset=0, platform="linux")
    body = json.dumps({"workspace_id": 7}, separators=(",", ":"))
    url, headers = C.sign_account(site, "/matrix/api/v1/commerce/get_membership_info",
                                  query, "tok", body, _NOW)
    assert headers["yy"] == "078fc5529cd0bee0e3f4b587421d726d"
    assert headers["x-signature"] == "cdc435f7a98e23c841ecd445dfa82439"
    assert headers["x-timestamp"] == "1790000000"


def test_sign_get_and_post_formulas_follow_bundle():
    """任意请求按 bundle 公式重签一致（magpie sign.test.mjs 第三个用例）。"""
    import hashlib
    md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
    site = _site()
    path = "/matrix/api/v1/user/get_user_extra_info"
    body = {"workspace_id": "w 1"}
    query = C.account_query(site, "9", now_ms=_NOW, tz_offset=480)
    body_json = json.dumps(body, separators=(",", ":"))
    _, headers = C.sign_account(site, path, query, "x", body_json, _NOW)
    at = f"{path}?{query}"
    encoded = urllib.parse.quote(at, safe="-_.!~*'()")
    stamp = md5(str(_NOW))
    assert headers["yy"] == md5(f"{encoded}_{body_json}{stamp}ooui")
    assert headers["x-signature"] == md5(f"{_NOW // 1000}{C.SIGN_SECRET}{body_json}")
    # GET 形态：空 body 占位 {}
    _, h2 = C.sign_account(site, path, query, "x", None, _NOW)
    assert h2["yy"] == md5(f"{encoded}_{{}}{stamp}ooui")
    assert h2["x-signature"] == md5(f"{_NOW // 1000}{C.SIGN_SECRET}")


def test_with_origin_keeps_path_query():
    url = "https://agent.minimaxi.com/v1/api/user/info?a=1&b=2"
    assert C.with_origin(url, "https://agent.minimax.cn") == \
        "https://agent.minimax.cn/v1/api/user/info?a=1&b=2"


# ---------------------------------------------------------------------------
# OAuth 设备码（PKCE + MiniMax 变体）
# ---------------------------------------------------------------------------
def _fake_form(monkeypatch, responder):
    """替换 http_request，按 ``(method, url, headers, body)`` 应答。"""
    calls = []

    def fake(method, url, headers, body=None, timeout=30, include_status=False,
             use_env_proxy=False):
        calls.append({"method": method, "url": url, "body": body})
        return responder(method, url, headers, body)

    monkeypatch.setattr(mm_oauth, "http_request", fake)
    return calls


def test_start_device_standard(monkeypatch):
    calls = _fake_form(monkeypatch, lambda m, u, h, b: {
        "device_code": "DC1", "user_code": "ABCD-1234",
        "verification_uri": "https://account.minimax.cn/activate",
        "verification_uri_complete": "https://account.minimax.cn/activate?code=ABCD-1234",
        "expires_in": 600, "interval": 5,
    })
    site = _site()
    flow = mm_oauth.start_device(site)
    assert flow["poll"] == {"device_code": "DC1"}
    assert flow["user_code"] == "ABCD-1234"
    assert flow["interval_ms"] == 5000
    assert 590 < flow["deadline"] - time.time() <= 600
    sent = urllib.parse.parse_qs(calls[0]["body"].decode())
    assert sent["client_id"] == ["mcode-public"]
    assert sent["scope"] == ["agent.default"]
    assert sent["audience"] == ["agent-backend"]
    assert sent["code_challenge_method"] == ["S256"]
    assert len(sent["code_challenge"][0]) == 43


def test_start_device_user_code_variant(monkeypatch):
    """MiniMax 变体：无 device_code、expired_in 是绝对毫秒、interval 单位毫秒。"""
    _fake_form(monkeypatch, lambda m, u, h, b: {
        "user_code": "XYZ", "verification_uri": "https://account.minimax.cn/activate",
        "expired_in": int(time.time() * 1000) + 120_000, "interval": 2000,
    })
    flow = mm_oauth.start_device(_site())
    assert flow["poll"] == {"user_code": "XYZ"}
    assert 100 < flow["deadline"] - time.time() <= 120
    assert flow["interval_ms"] == 2000


def test_poll_token_pending_then_ready(monkeypatch):
    flow = {"poll": {"device_code": "DC"}, "code_verifier": "v",
            "deadline": time.time() + 60}
    responses = iter([
        {"error": "authorization_pending", "_status": 400},
        {"error": "slow_down", "_status": 400},
        {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600},
    ])
    _fake_form(monkeypatch, lambda m, u, h, b: next(responses))
    site = _site()
    assert mm_oauth.poll_token(site, flow) == {"status": "pending"}
    assert mm_oauth.poll_token(site, flow) == {"status": "pending"}
    ready = mm_oauth.poll_token(site, flow)
    assert ready["status"] == "ready"
    cred = ready["credentials"]
    assert cred["accessToken"] == "AT" and cred["refreshToken"] == "RT"
    assert cred["expiresAt"] > time.time()


def test_poll_token_denied_and_expired(monkeypatch):
    flow = {"poll": {"device_code": "DC"}, "code_verifier": "v",
            "deadline": time.time() + 60}
    _fake_form(monkeypatch, lambda m, u, h, b: {"error": "access_denied", "_status": 400})
    with pytest.raises(PlatformError := __import__("app.platforms.base", fromlist=["PlatformError"]).PlatformError):
        mm_oauth.poll_token(_site(), flow)
    flow2 = {"poll": {"device_code": "DC"}, "code_verifier": "v",
             "deadline": time.time() + 60}
    _fake_form(monkeypatch, lambda m, u, h, b: {"error": "expired_token", "_status": 400})
    assert mm_oauth.poll_token(_site(), flow2) == {"status": "expired"}


def test_poll_token_deadline():
    flow = {"poll": {}, "code_verifier": "v", "deadline": time.time() - 1}
    assert mm_oauth.poll_token(_site(), flow) == {"status": "expired"}


def test_refresh_access_keeps_old_on_transient(monkeypatch):
    _fake_form(monkeypatch, lambda m, u, h, b: {"error": "server_error", "_status": 500})
    with pytest.raises(Exception) as exc:
        mm_oauth.refresh_access(_site(), "OLD")
    assert "请重新登录" not in str(exc.value)     # 瞬时失败保留登录态
    _fake_form(monkeypatch, lambda m, u, h, b: {"error": "invalid_grant", "_status": 400})
    with pytest.raises(Exception) as exc2:
        mm_oauth.refresh_access(_site(), "OLD")
    assert "请重新登录" in str(exc2.value)        # invalid_grant + 400 是终态


def test_refresh_access_rotates(monkeypatch):
    _fake_form(monkeypatch, lambda m, u, h, b: {
        "access_token": "NEW", "refresh_token": "NEW_R", "expires_in": 3600})
    fresh = mm_oauth.refresh_access(_site(), "OLD")
    assert fresh["refreshToken"] == "NEW_R"       # 轮换语义：必须用新 refresh


# ---------------------------------------------------------------------------
# 聊天双向翻译（OpenAI ⇄ Anthropic）
# ---------------------------------------------------------------------------
def _openai_body():
    return {
        "model": "MiniMax-M2.7",
        "messages": [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好！", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "get_weather", "arguments": '{"city": "北京"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "晴 25 度"},
            {"role": "user", "content": [
                {"type": "text", "text": "图片如何？"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,abc"}}]},
        ],
        "max_tokens": 1024,
        "temperature": 0.7,
        "stop": ["END"],
        "tools": [{"type": "function", "function": {
            "name": "get_weather", "description": "查天气",
            "parameters": {"type": "object",
                           "properties": {"city": {"type": "string"}}}}}],
        "tool_choice": "auto",
        "reasoning_effort": "high",
        "stream": True,
    }


def test_prepare_chat_body_maps_everything():
    out = mm_proxy.prepare_chat_body(_openai_body())
    assert out["model"] == "MiniMax-M2.7"
    assert out["system"] == "你是助手"
    assert out["max_tokens"] == 1024
    assert out["stop_sequences"] == ["END"]
    assert out["temperature"] == 0.7
    assert out["thinking"] == {"type": "adaptive"}
    assert out["output_config"] == {"effort": "high"}
    assert out["stream"] is True
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["user", "assistant", "user", "user"]
    tool_use = out["messages"][1]["content"][1]
    assert tool_use["type"] == "tool_use" and tool_use["id"] == "call_1"
    assert tool_use["input"] == {"city": "北京"}
    tool_result = out["messages"][2]["content"][0]
    assert tool_result == {"type": "tool_result", "tool_use_id": "call_1",
                           "content": "晴 25 度"}
    image = out["messages"][3]["content"][1]
    assert image["type"] == "image"
    assert image["source"] == {"type": "base64", "media_type": "image/png",
                               "data": "abc"}
    assert out["tools"][0]["name"] == "get_weather"
    assert out["tool_choice"] == {"type": "auto"}


def test_prepare_chat_body_effort_levels():
    mk = lambda effort: {"model": "MiniMax-M3", "stream": True,        # noqa: E731
                         "messages": [{"role": "user", "content": "hi"}],
                         "reasoning_effort": effort}
    assert mm_proxy.prepare_chat_body(mk("none"))["thinking"] == {"type": "disabled"}
    out = mm_proxy.prepare_chat_body(mk("xhigh"))
    assert out["output_config"] == {"effort": "xhigh"}
    assert "thinking" not in mm_proxy.prepare_chat_body(mk("minimal"))


def test_prepare_chat_body_tool_choice_variants():
    mk = lambda choice: {"model": "MiniMax-M3", "stream": True,        # noqa: E731
                         "messages": [{"role": "user", "content": "hi"}],
                         "tools": [{"type": "function",
                                    "function": {"name": "f", "parameters": {}}}],
                         "tool_choice": choice}
    assert mm_proxy.prepare_chat_body(mk("required"))["tool_choice"] == {"type": "any"}
    out = mm_proxy.prepare_chat_body(mk("none"))
    assert "tools" not in out and "tool_choice" not in out
    out2 = mm_proxy.prepare_chat_body(mk({"type": "function",
                                          "function": {"name": "f"}}))
    assert out2["tool_choice"] == {"type": "tool", "name": "f"}


def test_prepare_chat_body_max_tokens_clamped():
    mk = lambda model, **kw: {"model": model, "stream": True,          # noqa: E731
                              "messages": [{"role": "user", "content": "hi"}], **kw}
    assert mm_proxy.prepare_chat_body(mk("MiniMax-M2.7", max_tokens=10**8))["max_tokens"] == 128000
    assert mm_proxy.prepare_chat_body(mk("MiniMax-M3", max_tokens=10**8))["max_tokens"] == 524288
    assert mm_proxy.prepare_chat_body(mk("MiniMax-M3"))["max_tokens"] == 4096


def test_prepare_chat_body_requires_messages():
    with pytest.raises(mm_proxy.UpstreamError):
        mm_proxy.prepare_chat_body({"model": "MiniMax-M3", "messages": []})


def test_anthropic_to_result_with_thinking_and_tools():
    data = {"id": "msg_1", "model": "MiniMax-M2.7", "stop_reason": "tool_use",
            "content": [{"type": "thinking", "thinking": "让我想想"},
                        {"type": "text", "text": "结果"},
                        {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
                         "input": {"city": "北京"}}],
            "usage": {"input_tokens": 10, "output_tokens": 5,
                      "cache_read_input_tokens": 3}}
    result = mm_proxy.anthropic_to_result(data, "MiniMax-M2.7")
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    message = result["choices"][0]["message"]
    assert message["content"] == "结果"
    assert message["reasoning_content"] == "让我想想"
    assert message["tool_calls"][0]["function"]["name"] == "get_weather"
    assert result["usage"]["prompt_tokens"] == 10
    assert result["usage"]["completion_tokens"] == 5
    assert result["usage"]["prompt_tokens_details"] == {"cached_tokens": 3}


def _feed_all(events):
    conv = mm_proxy._StreamConverter("MiniMax-M2.7")
    frames = [conv.start()]
    for evt in events:
        frames.extend(conv.feed(evt))
    frames.append(conv.done())
    return conv, "".join(frames)


def test_stream_converter_thinking_tool_text():
    events = [
        {"type": "message_start",
         "message": {"id": "msg_x", "usage": {"input_tokens": 7}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking"}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": "思考中"}},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "tu1", "name": "f"}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"a":'}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": "1}"}},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 2,
         "delta": {"type": "text_delta", "text": "答案"}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
         "usage": {"output_tokens": 9}},
    ]
    conv, text = _feed_all(events)
    assert "思考中" in text and "答案" in text
    args = ""
    for line in text.splitlines():
        if line.startswith("data: ") and "tool_calls" in line:
            delta = json.loads(line[6:])["choices"][0]["delta"]
            if "tool_calls" in delta:
                args += delta["tool_calls"][0]["function"].get("arguments") or ""
    assert args == '{"a":1}'
    final = json.loads([l for l in text.splitlines()
                        if l.startswith("data: ") and "finish_reason" in l
                        and '"tool_calls"' in l][-1][6:])
    assert final["choices"][0]["finish_reason"] == "tool_calls"
    assert final["usage"]["prompt_tokens"] == 7
    assert final["usage"]["completion_tokens"] == 9


def test_quota_refusal_normalised_to_429():
    with pytest.raises(mm_proxy.UpstreamError) as exc:
        mm_proxy._raise_for_status(402, json.dumps(
            {"error": {"message": "余额不足 insufficient credits"}}))
    assert exc.value.status == 429
    assert "usage limit reached" in exc.value.body
    with pytest.raises(mm_proxy.UpstreamError) as exc2:
        mm_proxy._raise_for_status(401, json.dumps({"error": "invalid access token"}))
    assert exc2.value.status == 401


def test_merge_tool_calls_by_block_index():
    store, block_of, slots = {}, {}, [0]
    mm_proxy._merge_tool_start(store, {"index": 1, "content_block": {
        "type": "tool_use", "id": "t1", "name": "f"}}, block_of, slots)
    mm_proxy._merge_tool_args(store, {"index": 1}, block_of, '{"x":')
    mm_proxy._merge_tool_args(store, {"index": 1}, block_of, "9}")
    assert store[0]["function"]["arguments"] == '{"x":9}'


def test_chat_headers_shape_and_stable_session():
    account = {"id": "acc-1", "platform": "minimax"}
    headers = mm_proxy._headers(account, "tok")
    assert headers["Authorization"] == "Bearer tok"
    assert headers["x-api-key"] == C.PLACEHOLDER_API_KEY
    assert headers["User-Agent"] == "MiniMaxAgent"
    assert headers["X-Mavis-Agent-Id"] == "main"
    assert headers["accept-encoding"] == "identity"     # gzip 会整段缓存
    assert headers["anthropic-version"] == "2023-06-01"
    again = mm_proxy._headers({"id": "acc-1"}, "tok")
    assert headers["X-Mavis-Session-Id"] == again["X-Mavis-Session-Id"]


def test_chat_url_by_platform():
    assert mm_proxy.chat_url("minimax") == \
        "https://agent.minimax.cn/mavis/api/v1/llm/v1/messages"
    assert mm_proxy.chat_url("minimax-global") == \
        "https://agent.minimax.io/mavis/api/v1/llm/v1/messages"


# ---------------------------------------------------------------------------
# 模型清单 / 签到面板 / 计划窗口
# ---------------------------------------------------------------------------
def test_parse_models_order_and_verified_limits():
    payload = {"providers": [{
        "providerId": "minimax",
        "config": {
            "models": {
                "MiniMax-M3": {"name": "MiniMax-M3",
                               "limit": {"context": 512000, "output": 128000},
                               "modalities": {"input": ["text", "image"]}},
                "MiniMax-M2.7": {"name": "MiniMax-M2.7",
                                 "limit": {"context": 200000, "output": 128000},
                                 "modalities": {"input": ["text"]}},
            },
            "model_order": ["MiniMax-M3"],
        },
    }]}
    models = mm_client.parse_models(payload)
    assert [m["id"] for m in models] == ["MiniMax-M3", "MiniMax-M2.7"]
    m3 = models[0]
    assert m3["max_input_tokens"] == 1048576       # 实测值覆盖保守声明
    assert m3["max_output_tokens"] == 524288
    assert m3["supports_images"] is True
    assert models[1]["supports_images"] is False
    assert mm_client.parse_models({}) == []


def test_signin_days_shape_and_streak():
    days = [{"day_no": i + 1, "status": 3, "is_today": i == 4, "points": 5}
            for i in range(6)] + [{"day_no": 7, "status": 2}]
    parsed = mm_client._signin_days({"data": {"days": days}})
    assert parsed is not None and len(parsed) == 7
    assert mm_client._streak(parsed, 4) == 5
    assert mm_client._streak(parsed, 6) == 0
    assert mm_client._signin_days({"data": {"days": [{"day_no": 1}]}}) is None
    assert mm_client._signin_days({"data": {"days": [
        {"day_no": i} for i in (2, 1)]}}) is None    # day_no 必须恰好 1..7


def _console_reply():
    return {"model_remains": [
        {"model_name": "general", "current_interval_status": 3,
         "current_interval_total_count": -1, "current_interval_used_count": -1,
         "current_weekly_status": 1, "current_weekly_total_count": -1,
         "current_weekly_used_count": -1,
         "current_weekly_used_percent": "24%", "current_weekly_total_percent": "150%"},
        {"model_name": "video", "current_interval_status": 1,
         "current_interval_total_count": 3, "current_interval_used_count": 0,
         "current_interval_used_percent": "0%", "current_interval_total_percent": "100%",
         "current_weekly_status": 1, "current_weekly_total_count": 21,
         "current_weekly_used_count": 1, "current_weekly_used_percent": "5%",
         "current_weekly_total_percent": "100%"},
    ], "base_resp": {"status_code": 0}}


def test_plan_windows_console_reply_vector():
    ws = mm_client._plan_windows(_console_reply())
    got = []
    for w in ws:
        if w.get("display") == "Unlimited":
            got.append((w["name"], w["display"], w.get("aside")))
        else:
            got.append((w["name"], w["used"], w.get("amount"), w.get("limit"),
                        w.get("unit")))
    assert got == [
        ("Allowance", "Unlimited", True),
        ("7 days", 16, 24, 150, "%"),
        ("Video · Allowance", 0, 0, 3, "videos"),
        ("Video · 7 days", 5, 1, 21, "videos"),
    ]


def _general_windows(fields):
    return mm_client._plan_windows(
        {"model_remains": [{"model_name": "general", **fields}],
         "base_resp": {"status_code": 0}})


def test_plan_windows_percent_and_used_up():
    ws = _general_windows({
        "current_interval_status": 1, "current_interval_used_percent": "50%",
        "current_interval_total_percent": "200%",
        "current_weekly_status": 1, "current_weekly_used_percent": "30%",
        "current_weekly_total_percent": "300%"})
    assert [(w["used"], w.get("amount"), w.get("limit")) for w in ws] == \
        [(25, 50, 200), (10, 30, 300)]
    ws2 = _general_windows({"current_weekly_status": 1,
                            "current_weekly_used_percent": "24%",
                            "current_weekly_total_percent": "100%"})
    assert ws2[0].get("limit") is None          # plain 100% 是份额不是计数
    ws3 = _general_windows({"current_weekly_status": 2,
                            "current_weekly_used_percent": "149%",
                            "current_weekly_total_percent": "150%"})
    assert ws3[0]["used"] == 100 and ws3[0]["amount"] == 150 and ws3[0]["limit"] == 150


def test_plan_windows_unlimited_and_empty_bucket():
    ws = _general_windows({"current_interval_status": 1,
                           "current_interval_used_percent": "1%",
                           "current_interval_total_percent": "100%",
                           "current_weekly_status": 3,
                           "current_weekly_total_count": -1})
    assert ws[-1] == {"name": "7 days", "display": "Unlimited", "aside": True}
    # 两个桶都 unlimited 且计数缺 → 该模型组整行跳过
    assert mm_client._plan_windows({"model_remains": [
        {"model_name": "foo", "current_interval_status": 3,
         "current_weekly_status": 3}]}) == []
    # 非 general 的 unlimited 不出段
    assert mm_client._plan_windows({"model_remains": [
        {"model_name": "video", "current_interval_status": 3,
         "current_weekly_status": 3}]}) == []


def test_plan_windows_boost_and_plain_share():
    week = lambda boost: _general_windows({                     # noqa: E731
        "current_weekly_status": 1, "current_weekly_remaining_percent": 83,
        **boost})[0]
    boosted = week({"weekly_boost_permille": 1500})
    assert boosted["used"] == 17
    assert abs(boosted["amount"] - 25.5) < 0.01
    assert boosted["limit"] == 150 and boosted["unit"] == "%"
    for plain in ({}, {"weekly_boost_permille": 1000}, {"weekly_boost_permille": 0}):
        w = week(plain)
        assert w["used"] == 17
        assert w.get("limit") is None


def test_plan_windows_error_envelope():
    with pytest.raises(Exception) as exc:
        mm_client._plan_windows({"base_resp": {"status_code": 1, "status_msg": "err"}})
    assert "err" in str(exc.value)


# ---------------------------------------------------------------------------
# 额度解析（账本主计数 + 会员/窗口展示）
# ---------------------------------------------------------------------------
def _credit_batches(now_ms=None):
    now_ms = now_ms or int(time.time() * 1000)
    return [
        {"credit_type": 1, "granted_amount": "1,200.5", "remaining_amount": "1,000.5",
         "expire_at_ms": now_ms + 10 * 86400000},
        {"credit_type": 2, "granted_amount": "5", "remaining_amount": "5",
         "expire_at_ms": now_ms + 30 * 86400000},
        {"credit_type": 1, "granted_amount": "100", "remaining_amount": "50",
         "expire_at_ms": now_ms - 1000},     # 已过期
    ]


def test_parse_minimax_ledger_primary():
    parsed = credit_parse.parse_minimax({
        "_batches": _credit_batches(),
        "_membership": {"hasTokenPlan": True, "tier": "max", "opGroupId": "g1"},
        "_windows": [{"name": "5 hours", "used": 16.0, "amount": 24, "limit": 150,
                      "unit": "%"}],
        "_title": "TokenPlanMax-年度会员",
    })
    assert parsed["ok"] is True
    assert parsed["remaining"] == 1005.5
    assert parsed["capacity"] == 1205.5
    assert parsed["used"] == 200.0
    assert parsed["quota_parsed"] is True
    assert parsed["plan_name"] == "TokenPlanMax-年度会员"
    credits = next(s for s in parsed["segments"] if s["package_code"] == "credits")
    assert credits["remaining"] == 1005.5 and credits["total"] == 1205.5


def test_parse_minimax_balance_fallback_and_missing():
    parsed = credit_parse.parse_minimax(
        {"_membership": {"balance": "88.5"}, "_batches_error": "read fail"})
    assert parsed["ok"] is True and parsed["remaining"] == 88.5
    missing = credit_parse.parse_minimax({"_membership": {}, "_batches_error": "x"})
    assert missing["ok"] is False and missing["error"]


def test_parse_minimax_unknown_membership_international():
    parsed = credit_parse.parse_minimax({
        "_membership": {"unknown": True},
        "_batches": [{"credit_type": 2, "granted_amount": "10",
                      "remaining_amount": "10",
                      "expire_at_ms": int(time.time() * 1000) + 86400000}]})
    assert parsed["ok"] is True and parsed["remaining"] == 10.0


def test_parse_minimax_window_exhaustion_does_not_kill_account():
    parsed = credit_parse.parse_minimax({
        "_batches": [{"credit_type": 1, "granted_amount": "100",
                      "remaining_amount": "0",
                      "expire_at_ms": int(time.time() * 1000) + 86400000}],
        "_membership": {"hasTokenPlan": True, "opGroupId": "g"},
        "_windows": [{"name": "5 hours", "used": 100.0, "amount": 150, "limit": 150,
                      "unit": "%", "aside": True}]})
    assert parsed["ok"] is True and parsed["remaining"] == 0.0


def test_parse_minimax_expired_flag():
    parsed = credit_parse.parse_minimax({"_status": 401})
    assert parsed["ok"] is False and parsed["expired"] is True


def test_parse_routes_minimax():
    assert credit_parse.parse("minimax", {"_batches": _credit_batches()})["ok"]
    assert credit_parse.parse("minimax-global", {"_batches": _credit_batches()})["ok"]


# ---------------------------------------------------------------------------
# 客户端：签到 / 额度载荷 / 刷新
# ---------------------------------------------------------------------------
def _client(monkeypatch=None, creds=None, site="minimax"):
    from app.platforms.minimax.client import MiniMaxClient
    client = MiniMaxClient(creds or {"accessToken": "AT", "refreshToken": "RT",
                                     "expiresAt": time.time() + 3600,
                                     "realUserID": "42"})
    client.site = _site(site)
    return client


def test_run_checkin_claimed_today(monkeypatch):
    client = _client(monkeypatch)
    days = [{"day_no": i + 1, "status": 3} for i in range(5)]
    days.append({"day_no": 6, "status": 2, "is_today": True})
    days.append({"day_no": 7, "status": 1})
    seen = []

    def fake_account_request(path, **kw):
        seen.append(path)
        if path == C.SIGNIN_STATUS_PATH:
            return {"data": {"days": days}}
        if path == C.SIGNIN_CLAIM_PATH:
            return {"data": {"claim_result": 1, "points": 10}}
        raise AssertionError(path)

    monkeypatch.setattr(client, "_account_request", fake_account_request)
    monkeypatch.setattr(client, "query_credits_only", lambda: "当前额度: 100 / 100")
    result = client.run_checkin()
    assert result["ok"] is True and "签到成功" in result["status"]
    # day1-5 全是已签 + 今天领到 → 连续 6 天
    assert "10 积分" in result["status"] and "连续 6 天" in result["status"]
    assert C.SIGNIN_CLAIM_PATH in seen


def test_run_checkin_already_done(monkeypatch):
    client = _client(monkeypatch)
    days = [{"day_no": 1, "status": 1}] + [
        {"day_no": i, "status": 3} for i in range(2, 7)]
    days.append({"day_no": 7, "status": 3, "is_today": True})
    monkeypatch.setattr(client, "_account_request",
                        lambda path, **kw: {"data": {"days": days}})
    result = client.run_checkin()
    assert result["ok"] is True and "已签到" in result["status"]


def test_run_checkin_inactive_and_ineligible(monkeypatch):
    client = _client(monkeypatch)
    days = [{"day_no": i, "status": 1} for i in range(1, 7)]
    days.append({"day_no": 7, "status": 1, "is_today": True})
    monkeypatch.setattr(client, "_account_request",
                        lambda path, **kw: {"data": {"days": days}})
    result = client.run_checkin()
    assert result["ok"] is True and "未开始" in result["status"]

    days2 = [{"day_no": i, "status": 1} for i in range(1, 7)]
    days2.append({"day_no": 7, "status": 4, "is_today": True})
    monkeypatch.setattr(client, "_account_request",
                        lambda path, **kw: {"data": {"days": days2}})
    result2 = client.run_checkin()
    assert result2["ok"] is True and "不可签到" in result2["status"]


def test_run_checkin_malformed_panel(monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setattr(client, "_account_request",
                        lambda path, **kw: {"data": {"days": [{"day_no": 1}]}})
    result = client.run_checkin()
    assert result["ok"] is False and "面板" in result["status"]


def test_run_checkin_auth_refusal(monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setattr(client, "ensure_user_id",
                        lambda: (_ for _ in ()).throw(
                            __import__("app.platforms.base", fromlist=["PlatformError"]).PlatformError(
                                "MiniMax 登录已失效，请重新登录（HTTP 401）")))
    result = client.run_checkin()
    assert result["ok"] is False and "登录已失效" in result["status"]


def test_send_encodes_post_body_as_bytes(monkeypatch):
    """POST 签名请求：body 必须是 bytes（http_request 对 str 会二次 json.dumps）。

    str 传过去实际发出 '"{}"'（JSON 字符串）而非 {} 对象，matrix 接口绑定失败
    回 400 "bind body failed ... mismatched type"。
    """
    client = _client(monkeypatch)
    captured = {}

    def fake_http(method, url, headers, body=None, timeout=None,
                  include_status=False):
        captured["method"] = method
        captured["body"] = body
        return {"_status": 200, "ok": True}

    monkeypatch.setattr("app.platforms.minimax.client.http_request", fake_http)
    client._send("https://agent.minimax.io/matrix/api/v1/x", {}, "{}", 10)
    assert captured["method"] == "POST"
    assert captured["body"] == b"{}"
    client._send("https://agent.minimax.io/matrix/api/v1/x", {}, None, 10)
    assert captured["method"] == "GET"
    assert captured["body"] is None


def test_query_credits_detail_assembles_best_effort(monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setattr(client, "ensure_user_id", lambda: "42")
    monkeypatch.setattr(client, "fetch_membership",
                        lambda uid: {"hasTokenPlan": True, "opGroupId": "g1"})
    monkeypatch.setattr(client, "fetch_plan_windows",
                        lambda gid: ([{"name": "5 hours", "used": 16.0}], ""))
    monkeypatch.setattr(client, "fetch_credit_batches", lambda uid: _credit_batches())
    payload = client.query_credits_detail()
    assert payload["_membership"]["hasTokenPlan"] is True
    assert len(payload["_batches"]) == 3
    assert payload["_windows"]


def test_parse_minimax_empty_ledger_marks_pending():
    """账本读到但为空 → 报错但带 credit_ledger_pending（签到积分入账延迟）。"""
    parsed = credit_parse.parse_minimax({"_membership": {}, "_batches": []})
    assert parsed["ok"] is False
    assert parsed.get("credit_ledger_pending") is True
    # 读取失败（没有 _batches 键）不带标记：那不是入账延迟
    failed = credit_parse.parse_minimax({"_membership": {}, "_batches_error": "x"})
    assert failed["ok"] is False
    assert "credit_ledger_pending" not in failed


def test_query_credits_detail_retries_empty_ledger(monkeypatch):
    """空账本 → 等 CREDIT_EMPTY_RETRY_DELAY 秒后补拉一次。"""
    client = _client(monkeypatch)
    monkeypatch.setattr(client, "ensure_user_id", lambda: "42")
    monkeypatch.setattr(client, "fetch_membership", lambda uid: {})
    calls = {"n": 0}

    def fake_batches(uid):
        calls["n"] += 1
        return [] if calls["n"] == 1 else _credit_batches()

    monkeypatch.setattr(client, "fetch_credit_batches", fake_batches)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    payload = client.query_credits_detail()
    assert calls["n"] == 2                              # 补拉了一次
    assert len(payload["_batches"]) == 3

    # retry_empty=False（定时巡检路径）不补拉
    calls["n"] = 0
    monkeypatch.setattr(client, "fetch_credit_batches", lambda uid: [])
    payload = client.query_credits_detail(retry_empty=False)
    assert payload["_batches"] == []


def test_recheck_pending_quota_schedules_once(monkeypatch):
    """签到后额度刷新若带 credit_ledger_pending → 20 秒后台补刷；不带不补刷。"""
    from app.services import checkin_service
    from app.platforms.base import PlatformError
    refreshed = []

    class FakeQuota:
        @staticmethod
        def refresh_account_quota(account):
            refreshed.append(account["id"])
            return {"ok": True}

    monkeypatch.setattr(checkin_service.db, "get_account",
                        lambda aid, uid: {"id": aid, "enabled": 1})
    monkeypatch.setattr(checkin_service.time, "sleep", lambda s: None)
    import app.services.quota_service as qs
    monkeypatch.setattr(qs, "refresh_account_quota",
                        FakeQuota.refresh_account_quota)

    # 带标记 → 补刷
    checkin_service._recheck_pending_quota("aid1", "uid1",
                                           {"credit_ledger_pending": True})
    for _ in range(50):
        if refreshed:
            break
        time.sleep(0.02)
    assert refreshed == ["aid1"]

    # 不带标记 → 不补刷
    refreshed.clear()
    checkin_service._recheck_pending_quota("aid2", "uid1", {"ok": False})
    time.sleep(0.15)
    assert refreshed == []


def test_query_credits_detail_isolates_errors(monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setattr(client, "ensure_user_id", lambda: "42")
    base = __import__("app.platforms.base", fromlist=["PlatformError"]).PlatformError

    def boom(path=None):
        raise base("boom")

    monkeypatch.setattr(client, "fetch_membership", lambda uid: (_ for _ in ()).throw(
        base("积分接口超时")))
    monkeypatch.setattr(client, "fetch_credit_batches", lambda uid: _credit_batches())
    payload = client.query_credits_detail()
    assert "_batches" in payload                    # 账本独立成功
    assert "membership_error" in payload["_membership_error"] or \
        payload["_membership_error"] == "积分接口超时"


def test_refresh_rotates_and_updates_cred(monkeypatch):
    """轮换语义：换成功后 cred 必须整体更新（含新 refreshToken）。

    持久化由 ``ensure_token`` 编排（``on_credentials_change`` 回调），refresh
    本身只改内存凭证——见 ``BaseClient.ensure_token``。
    """
    client = _client(monkeypatch)
    seen = []

    def fake_refresh(site, token):
        seen.append(token)
        return {"accessToken": "NEW", "refreshToken": "NEW_R",
                "expiresAt": time.time() + 3600}

    monkeypatch.setattr(mm_oauth, "refresh_access", fake_refresh)
    assert client.refresh() is True
    assert client.cred["accessToken"] == "NEW"
    assert client.cred["refreshToken"] == "NEW_R"
    assert seen == ["RT"]


def test_refresh_rejected_marks_dead(monkeypatch):
    client = _client(monkeypatch)

    def fake_refresh(site, token):
        raise __import__("app.platforms.base", fromlist=["PlatformError"]).PlatformError(
            "MiniMax 刷新失败：invalid_grant（请重新登录）")

    monkeypatch.setattr(mm_oauth, "refresh_access", fake_refresh)
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is True


def test_to_cred_strips_internals():
    client = _client()
    client.cred["_refresh_rejected"] = True
    out = client.to_cred()
    assert out["accessToken"] == "AT" and out["refreshToken"] == "RT"
    assert not any(k.startswith("_") for k in out)


# ---------------------------------------------------------------------------
# 平台注册表
# ---------------------------------------------------------------------------
def test_registry_holds_both_sites():
    from app.platforms import available
    cn = available("minimax")
    intl = available("minimax-global")
    assert cn is not None and intl is not None
    assert cn.spec.client_class.endswith("MiniMaxClient")
    assert intl.spec.client_class.endswith("MiniMaxGlobalClient")
    assert cn.spec.proxy_module == intl.spec.proxy_module
    assert cn.spec.credit_parser.endswith("parse_minimax")
    for spec in (cn.spec, intl.spec):
        assert spec.auth.type == "device-poll"
        assert spec.models_fetch == "client"
        assert "MiniMax-M3" in spec.static_models
        assert spec.logo == "minimax.svg"


def test_uid_extractor_prefers_real_user_id():
    from app.platforms.minimax.spec import uid_of_credentials
    assert uid_of_credentials({"realUserID": "42"}) == "42"
    assert uid_of_credentials({"accountId": "acc"}) == "acc"
    assert uid_of_credentials({"subject": "sub", "email": "a@b.c"}) == "sub"
    assert uid_of_credentials({}) == ""


def test_account_view_masks_token():
    from app.platforms.minimax.spec import account_view
    view = account_view({"credentials": json.dumps(
        {"accessToken": "x" * 40, "email": "a@b.c"})})
    assert "…" in view["token_masked"] and view["email"] == "a@b.c"


def test_models_fetch_client_shape(monkeypatch):
    """fetch_models 供 catalog 的 ``models_fetch="client"`` 调用。"""
    client = _client()
    monkeypatch.setattr(
        "app.platforms.minimax.client.http_request",
        lambda method, url, headers, timeout=10, include_status=False: {
            "providers": [{"providerId": "minimax", "config": {"models": {
                "MiniMax-M3": {"name": "MiniMax-M3",
                               "limit": {"context": 512000, "output": 128000},
                               "modalities": {"input": ["text"]}}}}}]})
    models = client.fetch_models()
    assert [m["id"] for m in models] == ["MiniMax-M3"]
    assert models[0]["max_input_tokens"] == 1048576
