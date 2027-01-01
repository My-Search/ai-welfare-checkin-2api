"""WorkBuddy 修复包回归（W1-W7，对齐 magpie packages/workbuddy 0.2.24）。

不联网：
- W1 聊天身份 5.9.3 桌面形态（UA 三段式 / X-IDE-* / X-Agent-Runtime /
  x-stainless 族 / 去 x-codebuddy-request，国内+国际共用 identity.py）；
- W2 企业头补进 _auth_headers 与 refresh；
- W3 请求体翻译（max_completion_tokens→max_tokens、reasoning_content→reasoning）；
- W4 reasoning_effort none 对 OFF_TAKEN 两模型透传；
- W5 签到协议状态机（1001/1002/1003、active/today_checked_in、瞬时重试、
  401 探 summary 降级）；
- W6 meter 族 UA=WorkBuddy/5.9.3、主机保持 www.codebuddy.cn；
- W7 裸 401 刷新重发一次、auth_kept 不硬禁用、intl _is_dead 对裸 401 放行。
"""
import asyncio
import json
import time

import pytest

from app.platforms.workbuddy import client as wclient
from app.platforms.workbuddy import identity
from app.platforms.workbuddy import proxy as wproxy
from app.platforms.workbuddy import tool_contract
from app.platforms.workbuddy_intl import client as intl


def _wb_cred(**extra):
    cred = {"accessToken": "acc-x", "refreshToken": "ref-x", "uid": "u-123",
            "domain": "codebuddy.cn", "expiresAt": time.time() + 3 * 86400}
    cred.update(extra)
    return cred


def _wb_client(**extra):
    return wclient.WorkBuddyClient(_wb_cred(**extra))


# ---------------------------------------------------------------------------
# W1 聊天身份头
# ---------------------------------------------------------------------------
def test_w1_cli_agent_three_segment_form():
    """UA 三段式（magpie cliAgent L370-372）：产品段两 build 各按 product.json。"""
    assert (identity.cli_agent(identity.APP_NAME_CN)
            == "WorkBuddy/5.9.3 WorkBuddy/5.9.3 CLI/2.165.0")
    assert (identity.cli_agent(identity.APP_NAME_INTL)
            == "WorkBuddy/5.9.3 workbuddy-ai/5.9.3 CLI/2.165.0")


def test_w1_cn_chat_identity_is_593_desktop_form():
    """国内版聊天头 = 5.9.3 桌面形态（此前是 CLI/2.108.1 + x-codebuddy-request）。"""
    url, headers = wproxy._endpoint(
        {"platform": "workbuddy", "_cred": {"uid": "u1", "domain": "codebuddy.cn"}},
        "tok")
    assert url == wproxy.CN_SITE + '/v2/chat/completions'
    assert headers["User-Agent"] == "WorkBuddy/5.9.3 WorkBuddy/5.9.3 CLI/2.165.0"
    assert headers["X-IDE-Type"] == "WorkBuddy"
    assert headers["X-IDE-Name"] == "WorkBuddy"
    assert headers["X-IDE-Version"] == "5.9.3"
    assert headers["X-Agent-Type"] == "main"
    assert headers["X-Agent-Runtime"] == "local-agent"     # 5.9 新增
    assert headers["X-Agent-Intent"] == "craft"
    assert headers["X-Agent-Purpose"] == "conversation"
    assert headers["X-Product"] == "SaaS"
    assert headers["X-Requested-With"] == "XMLHttpRequest"
    assert headers["Authorization"] == "Bearer tok"
    assert headers["X-User-Id"] == "u1"
    assert headers["X-Domain"] == "codebuddy.cn"
    # 官方聊天不带 x-codebuddy-request（magpie sign/chatHeaders 无此头）
    lowered = {k.lower() for k in headers}
    assert "x-codebuddy-request" not in lowered
    # 国内版补齐 x-stainless 整族（SDK 指纹）
    for key in ("X-Stainless-Lang", "X-Stainless-Package-Version",
                "X-Stainless-OS", "X-Stainless-Arch", "X-Stainless-Runtime",
                "X-Stainless-Runtime-Version", "X-Stainless-Retry-Count",
                "X-Stainless-Timeout"):
        assert key in headers, key
    assert headers["X-Stainless-Package-Version"] == "6.25.0"
    assert headers["X-Stainless-Runtime-Version"] == "v22.21.1"
    # 会话头族保留（X-Root-Request-ID 一轮 send 内复用）
    assert headers["X-Root-Request-ID"]
    assert headers["X-Conversation-ID"]


def test_w1_intl_chat_headers_share_identity_generator():
    """国际版聊天头与国内版同源：仅 UA 产品段不同，会话头族保留。"""
    headers = intl.chat_headers({"uid": "u2", "accessToken": "t2",
                                 "domain": "www.workbuddy.ai"})
    assert headers["User-Agent"] == "WorkBuddy/5.9.3 workbuddy-ai/5.9.3 CLI/2.165.0"
    assert headers["X-IDE-Type"] == "WorkBuddy"
    assert headers["X-IDE-Version"] == "5.9.3"
    assert headers["X-Agent-Runtime"] == "local-agent"
    assert headers["Authorization"] == "Bearer t2"
    # 会话头族语义不变
    assert headers["X-Conversation-Request-ID"] == headers["X-Root-Request-ID"]
    assert headers["X-Request-ID"] == headers["X-Conversation-Message-ID"]
    lowered = {k.lower() for k in headers}
    assert "x-codebuddy-request" not in lowered
    assert headers["X-Stainless-Package-Version"] == "6.25.0"


def test_w1_chat_carries_enterprise_headers_for_team_accounts():
    """企业号聊天统一带企业头（magpie sign L362 对每个请求都带）。"""
    _, cn_headers = wproxy._endpoint(
        {"platform": "workbuddy",
         "_cred": {"uid": "u1", "domain": "codebuddy.cn", "enterpriseId": "ent-9"}},
        "tok")
    assert cn_headers["X-Enterprise-Id"] == "ent-9"
    assert cn_headers["X-Tenant-Id"] == "ent-9"
    intl_headers = intl.chat_headers({"uid": "u2", "accessToken": "t2",
                                      "enterpriseId": "ent-9"})
    assert intl_headers["X-Enterprise-Id"] == "ent-9"
    assert intl_headers["X-Tenant-Id"] == "ent-9"
    # 个人号不发
    assert "X-Enterprise-Id" not in wproxy._endpoint(
        {"platform": "workbuddy", "_cred": {"uid": "u1"}}, "tok")[1]


# ---------------------------------------------------------------------------
# W2 企业头
# ---------------------------------------------------------------------------
def test_w2_auth_headers_carry_enterprise_headers():
    """企业号 meter 族统一带 X-Enterprise-Id/X-Tenant-Id（meterAsked L1921）。"""
    headers = _wb_client(enterpriseId="ent-9")._auth_headers()
    assert headers["X-Enterprise-Id"] == "ent-9"
    assert headers["X-Tenant-Id"] == "ent-9"


def test_w2_personal_account_sends_no_enterprise_headers():
    headers = _wb_client()._auth_headers()
    assert "X-Enterprise-Id" not in headers
    assert "X-Tenant-Id" not in headers


def test_w2_refresh_carries_enterprise_headers(monkeypatch):
    """refresh 链路同样带企业头（magpie renew L267 对刷新统一带）。"""
    captured: dict = {}

    def fake_request(method, url, headers, body=None, **kwargs):
        captured.update(headers)
        return {"code": 0, "data": {"accessToken": "acc-new", "expiresIn": 3600}}

    monkeypatch.setattr(wclient, "http_request", fake_request)
    client = _wb_client(enterpriseId="ent-9")
    assert client.refresh() is True
    assert captured["X-Enterprise-Id"] == "ent-9"
    assert captured["X-Tenant-Id"] == "ent-9"
    assert captured["X-Refresh-Token"] == "ref-x"


# ---------------------------------------------------------------------------
# W3 请求体翻译
# ---------------------------------------------------------------------------
def test_w3_max_completion_tokens_renamed():
    body = {"model": "glm-5.3", "max_completion_tokens": 512,
            "messages": [{"role": "user", "content": "hi"}]}
    out = wproxy.prepare_body(body)
    assert out["max_tokens"] == 512
    assert "max_completion_tokens" not in out


def test_w3_existing_max_tokens_wins():
    body = {"model": "glm-5.3", "max_tokens": 100, "max_completion_tokens": 512,
            "messages": [{"role": "user", "content": "hi"}]}
    out = wproxy.prepare_body(body)
    assert out["max_tokens"] == 100
    assert "max_completion_tokens" not in out


def test_w3_history_reasoning_content_folded_into_reasoning():
    """实测 WorkBuddy 丢弃 reasoning_content，kimi-k2.6/minimax-m3 只认 reasoning。"""
    body = {"model": "kimi-k2.6", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning_content": "think-1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2",
         "reasoning_details": [{"text": "d1"}, {"summary": "d2"}]},
    ]}
    out = wproxy.prepare_body(body)
    assert out["messages"][1]["reasoning"] == "think-1"
    assert "reasoning_content" not in out["messages"][1]
    assert out["messages"][3]["reasoning"] == "d1d2"
    assert "reasoning_details" not in out["messages"][3]


def test_w3_existing_reasoning_field_not_overwritten():
    body = {"model": "kimi-k2.6", "messages": [
        {"role": "assistant", "content": "a",
         "reasoning": "keep", "reasoning_content": "rc"},
    ]}
    out = wproxy.prepare_body(body)
    assert out["messages"][0]["reasoning"] == "keep"
    assert "reasoning_content" not in out["messages"][0]


def test_w3_tool_merge_then_translation_no_conflict():
    """拆散批次先按 reasoning_content 合并（11148 自愈），再统一换名。"""
    body = {"model": "glm-5.3", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "f", "arguments": "{}"}}],
         "reasoning_content": "think-a"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c2", "type": "function",
                         "function": {"name": "g", "arguments": "{}"}}],
         "reasoning_content": "think-b"},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
    ]}
    out = wproxy.prepare_body(body)
    assistants = [m for m in out["messages"] if m.get("role") == "assistant"]
    assert len(assistants) == 1
    assert assistants[0]["reasoning"] == "think-a\nthink-b"
    assert "reasoning_content" not in assistants[0]


def test_w3_plain_body_untouched():
    """没有翻译点时请求体不变（messages 无 reasoning、顶层无新字段名）。"""
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
    out = wproxy.prepare_body(body)
    assert out["messages"][0] == {"role": "user", "content": "hi"}
    assert tool_contract.translate_upstream_names(
        {"model": "m", "messages": [{"role": "user", "content": "x"}]}) == set()


# ---------------------------------------------------------------------------
# W4 reasoning_effort none 透传
# ---------------------------------------------------------------------------
def test_w4_none_passthrough_for_off_taken_models():
    """OFF_TAKEN（magpie L123-131，实测 0 reasoning tokens）透传 "none"。"""
    for model in ("deepseek-v4.1-flash", "deepseek-v4.1-flash-sg"):
        out = wproxy.prepare_body({"model": model, "reasoning_effort": "none",
                                   "messages": [{"role": "user", "content": "hi"}]})
        assert out["reasoning_effort"] == "none", model
        assert "reasoning_summary" not in out


def test_w4_off_normalized_to_none_for_off_taken_models():
    out = wproxy.prepare_body({"model": "deepseek-v4.1-flash",
                               "reasoning_effort": "off",
                               "messages": [{"role": "user", "content": "hi"}]})
    assert out["reasoning_effort"] == "none"


def test_w4_none_still_dropped_for_other_models():
    out = wproxy.prepare_body({"model": "glm-5.3", "reasoning_effort": "none",
                               "messages": [{"role": "user", "content": "hi"}]})
    assert "reasoning_effort" not in out


def test_w4_explicit_effort_keeps_summary():
    out = wproxy.prepare_body({"model": "deepseek-v4.1-flash",
                               "reasoning_effort": "high",
                               "messages": [{"role": "user", "content": "hi"}]})
    assert out["reasoning_effort"] == "high"
    assert out["reasoning_summary"] == "auto"


# ---------------------------------------------------------------------------
# W5 签到协议状态机
# ---------------------------------------------------------------------------
def _checkin_runner(client, monkeypatch, status_resp, checkin_resp=None,
                    checkin_responses=None, probe=True):
    monkeypatch.setattr(client, "check_status", lambda: status_resp)
    if checkin_responses is None:
        monkeypatch.setattr(client, "do_checkin", lambda: checkin_resp)
    else:
        seq = list(checkin_responses)
        monkeypatch.setattr(client, "do_checkin", lambda: seq.pop(0))
    monkeypatch.setattr(client, "query_credits",
                        lambda: {"code": 0, "data": {"credits": 100}})
    monkeypatch.setattr(client, "query_credits_only", lambda: "当前积分: 100")
    monkeypatch.setattr(client, "_summary_probe_ok", lambda: probe)
    return client.run_checkin()


def test_w5_claim_success_path():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"code": 0,
                                           "data": {"credit": 5, "streak_days": 3}})
    assert result["ok"] is True
    assert result["status"] == "签到成功 +5积分，连续3天"
    assert result["credits"] == "当前积分: 100"


def test_w5_status_1001_means_done():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(), {"code": 1001})
    assert result["ok"] is True
    assert result["status"] == "今日已签到"
    assert result["credits"] == "当前积分: 100"


def test_w5_status_inactive():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": False}})
    assert result["ok"] is False
    assert "活动未开启" in result["status"]


def test_w5_already_checked_in_both_namings():
    for data in ({"active": True, "today_checked_in": 1, "today_credit": 30},
                 {"active": True, "todayCheckedIn": True, "daily_credit": "50"}):
        client = _wb_client()
        result = _checkin_runner(client, pytest.MonkeyPatch(),
                                 {"code": 0, "data": dict(data)})
        assert result["ok"] is True, data
        assert result["status"].startswith("今日已签到"), data
        assert "积分" in result["status"], data


def test_w5_claim_codes_1002_1003():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"code": 1002, "msg": "not eligible"})
    assert result["ok"] is False
    assert "无资格" in result["status"] and "not eligible" in result["status"]

    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"code": 1003, "msg": ""})
    assert result["ok"] is False
    assert "活动未开启" in result["status"]


def test_w5_claim_401_with_live_session_is_official_app_only():
    """401 探 summary 通着 → 登录态是好的，签到要官方 App（ineligible）。"""
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"_status": 401, "_raw": "x"}, probe=True)
    assert result["ok"] is False
    assert "官方" in result["status"]


def test_w5_claim_401_with_dead_session_is_expired():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"_status": 401, "_raw": "x"}, probe=False)
    assert result["ok"] is False
    assert result["status"] == "会话已失效，请重新登录"


def test_w5_transient_retry_then_success(monkeypatch):
    """5xx / code 10000 重试 2 次（2s/4s，测试里归零）。"""
    monkeypatch.setattr(wclient, "CHECKIN_RETRY_WAITS", (0.0, 0.0))
    client = _wb_client()
    result = _checkin_runner(
        client, monkeypatch, {"code": 0, "data": {"active": True}},
        checkin_responses=[{"_status": 502, "_raw": "bad gateway"},
                           {"code": 10000, "msg": "gateway"},
                           {"code": 0, "data": {"credit": 2}}])
    assert result["ok"] is True
    assert result["status"] == "签到成功 +2积分"


def test_w5_transient_exhausted_is_failed(monkeypatch):
    monkeypatch.setattr(wclient, "CHECKIN_RETRY_WAITS", (0.0, 0.0))
    client = _wb_client()
    result = _checkin_runner(
        client, monkeypatch, {"code": 0, "data": {"active": True}},
        checkin_responses=[{"_status": 503, "_raw": "x"},
                           {"_status": 503, "_raw": "x"},
                           {"_status": 503, "_raw": "x"}])
    assert result["ok"] is False
    assert result["status"].startswith("签到失败")


def test_w5_reply_error_is_failed_not_exception():
    client = _wb_client()
    result = _checkin_runner(client, pytest.MonkeyPatch(),
                             {"code": 0, "data": {"active": True}},
                             checkin_resp={"code": 12345, "msg": "boom"})
    assert result["ok"] is False
    assert "code=12345" in result["status"] and "boom" in result["status"]


def test_w5_status_session_dead_markers():
    for resp in ({"code": 12153}, {"_status": 401, "_raw": "x"},
                 {"code": 0, "msg": "Offline user session not found"}):
        client = _wb_client()
        result = _checkin_runner(client, pytest.MonkeyPatch(), resp)
        assert result["ok"] is False, resp
        assert result["status"] == "会话已失效，请重新登录", resp


def test_w5_summary_probe_uses_no_v2_prefix(monkeypatch):
    """401 探针路径对齐上游：/billing/meter/get-user-resource-summary 无 /v2。"""
    captured = {}

    def fake_request(method, url, headers, body=None, **kwargs):
        captured["url"] = url
        return {"code": 0, "data": {}}

    monkeypatch.setattr(wclient, "http_request", fake_request)
    client = _wb_client()
    assert client._summary_probe_ok() is True
    assert (captured["url"]
            == "https://www.codebuddy.cn/billing/meter/get-user-resource-summary")

    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"_status": 401, "_raw": "x"})
    assert client._summary_probe_ok() is False


# ---------------------------------------------------------------------------
# W6 meter 族 UA
# ---------------------------------------------------------------------------
def test_w6_meter_ua_is_workbuddy_593_and_host_kept():
    assert wclient.UA == "WorkBuddy/5.9.3"
    assert wclient.CHECKIN_BASE == "https://www.codebuddy.cn"    # 官方前门 copilot.tencent.com 是第一切换点
    headers = _wb_client()._auth_headers()
    assert headers["User-Agent"] == "WorkBuddy/5.9.3"


def test_w6_intl_billing_ua_bumped():
    """国际版 meter 族 UA 同为 meterAsked 形态（此前 5.5.2 已过期）。"""
    assert intl.BILLING_UA == "WorkBuddy/5.9.3"


# ---------------------------------------------------------------------------
# W7 裸 401 刷新重试
# ---------------------------------------------------------------------------
class _WBResp:
    def __init__(self, status_code=200, text="", lines=(), headers=None):
        self.status_code = status_code
        self._text = text
        self._lines = list(lines)
        self.headers = headers or {}

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _WBFakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def stream(self, method, url, timeout=None, **kwargs):
        self.requests.append({"url": url, "headers": kwargs.get("headers")})
        return self.responses.pop(0)


def _wb_sse(text="hi"):
    chunk = json.dumps({"choices": [{"delta": {"content": text}}]},
                       ensure_ascii=False)
    return [f"data: {chunk}", "", "data: [DONE]", ""]


_INVALID_CHALLENGE = 'Bearer realm="copilot", error="invalid_token"'


def test_w7_invalid_token_challenge_detection():
    assert wproxy._invalid_token_challenge(
        {"www-authenticate": _INVALID_CHALLENGE}) is True
    assert wproxy._invalid_token_challenge(
        {"www-authenticate": 'Bearer realm="copilot"'}) is False
    assert wproxy._invalid_token_challenge({}) is False


def test_w7_upstream_error_carries_auth_kept_flag():
    assert wproxy.UpstreamError(401, "x").auth_kept is False
    assert wproxy.UpstreamError(401, "x", auth_kept=True).auth_kept is True


def test_w7_stream_401_refresh_offloads_blocking_refresh(monkeypatch):
    """401 的强制刷新是同步 HTTP + 落库：放线程池，不阻塞事件循环。"""
    import threading

    account = {"id": "wb-w7t", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "old", "refreshToken": "rt",
                         "uid": "u1", "domain": "codebuddy.cn"}}
    seen = {}

    def fake_refresh(acc):
        seen["thread"] = threading.current_thread()
        return "new-tok"

    monkeypatch.setattr(wproxy, "_refresh_for_retry", fake_refresh)
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _WBFakeClient([
        _WBResp(401, text='{"code":12153,"msg":"expired"}'),
        _WBResp(200, lines=_wb_sse("hi"))]))

    async def run():
        async for _ in wproxy.stream_chat(
                account, {"model": "glm-5.3",
                          "messages": [{"role": "user", "content": "hi"}]}, "old"):
            pass

    asyncio.run(run())
    assert seen["thread"] is not threading.main_thread()


def test_w7_stream_401_refresh_then_resend(monkeypatch):
    account = {"id": "wb-w7a", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "old", "refreshToken": "rt",
                         "uid": "u1", "domain": "codebuddy.cn"}}
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    fake = _WBFakeClient([_WBResp(401, text='{"code":12153,"msg":"expired"}'),
                          _WBResp(200, lines=_wb_sse("hi"))])
    monkeypatch.setattr(wproxy.http, "get_client", lambda: fake)

    async def run():
        out = []
        async for ch in wproxy.stream_chat(
                account, {"model": "glm-5.3",
                          "messages": [{"role": "user", "content": "hi"}]}, "old"):
            out.append(ch)
        return out

    chunks = asyncio.run(run())
    assert any("hi" in c for c in chunks)
    assert len(fake.requests) == 2                          # 仅重发一次
    assert fake.requests[1]["headers"]["Authorization"] == "Bearer new-tok"


def test_w7_second_401_with_challenge_kept_first_time(monkeypatch):
    """刷新重发后仍 401 且带 invalid_token 挑战：首次保留账号并计数。

    magpie 0.2.90 起，「刚续期就被拒」不再立刻判登录失效（auth_kept=False），
    先按短冷却保留账号、等待 1 分钟后再续期；连续 6 次才判死
    （见 tests/test_upstream_sync_1227.py）。
    """
    account = {"id": "wb-w7b", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "old", "refreshToken": "rt"}}
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _WBFakeClient([
        _WBResp(401, text="x", headers={"www-authenticate": _INVALID_CHALLENGE}),
        _WBResp(401, text="x", headers={"www-authenticate": _INVALID_CHALLENGE}),
    ]))

    async def run():
        async for _ in wproxy.stream_chat(
                account, {"model": "glm-5.3",
                          "messages": [{"role": "user", "content": "hi"}]}, "old"):
            pass

    try:
        with pytest.raises(wproxy.UpstreamError) as ei:
            asyncio.run(run())
        assert ei.value.status == 401
        assert ei.value.auth_kept is True
        state = wproxy._renewed_refused["wb-w7b"]
        assert state["n"] == 1 and state["ended"] is False
    finally:
        wproxy._renewed_refused.pop("wb-w7b", None)


def test_w7_second_bare_401_keeps_account(monkeypatch):
    """无 invalid_token 挑战且响应体无业务码的裸 401：不花 refresh token，账号保留。"""
    account = {"id": "wb-w7c", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "old", "refreshToken": "rt"}}
    called = {"refresh": False}
    def no_refresh(acc):
        called["refresh"] = True
        return "new"
    monkeypatch.setattr(wproxy, "_refresh_for_retry", no_refresh)
    fake = _WBFakeClient([_WBResp(401, text="bare")])
    monkeypatch.setattr(wproxy.http, "get_client", lambda: fake)

    async def run():
        async for _ in wproxy.stream_chat(
                account, {"model": "glm-5.3",
                          "messages": [{"role": "user", "content": "hi"}]}, "old"):
            pass

    with pytest.raises(wproxy.UpstreamError) as ei:
        asyncio.run(run())
    assert ei.value.auth_kept is True
    assert called["refresh"] is False
    assert len(fake.requests) == 1


def test_w7_collect_401_refresh_then_resend(monkeypatch):
    account = {"id": "wb-w7d", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "old", "refreshToken": "rt"}}
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _WBFakeClient([
        _WBResp(401, text='{"code":12153,"msg":"x"}'),
        _WBResp(200, lines=_wb_sse("ok")),
    ]))
    result = asyncio.run(wproxy.collect_chat(
        account, {"model": "glm-5.3",
                  "messages": [{"role": "user", "content": "hi"}]}, "old"))
    assert result["choices"][0]["message"]["content"] == "ok"


def _install_platforms(monkeypatch, tmp_path):
    """注册表前置：安装清单落到 tmp 目录并安装全部内置平台。"""
    from app import config
    from app.platforms import available_platforms, installed

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    installed.save_installed([p.key for p in available_platforms()])


def test_w7_bare_401_after_refresh_is_soft_rate_not_disabled(monkeypatch, tmp_path):
    """service 落地：裸 401（auth_kept）→ 限流短冷却，不硬禁用账号。"""
    from app.services.proxy import pool, service

    _install_platforms(monkeypatch, tmp_path)
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _WBFakeClient([
        _WBResp(401, text="bare"), _WBResp(401, text="bare"),
    ]))
    account = {"id": "wb-w7e", "user_id": "u-fix", "platform": "workbuddy",
               "credentials": json.dumps(_wb_cred()),
               "enabled": 1, "proxy_enabled": 1}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        return await service._run_once("workbuddy", account, body, stream=True,
                                       user_id="u-fix")

    result = asyncio.run(run())
    assert result["kind"] == pool.ERR_SOFT_RATE
    assert result["status"] == 401
    state = pool.account_state("wb-w7e")
    assert state["disabled"] is False
    # 真实调用失败只冷却该模型，不把整个账号冻住
    assert state["cooling_models"] == ["glm-5.3"]


def test_w7_invalid_token_401_first_refusal_is_soft_rate(monkeypatch, tmp_path):
    """带 invalid_token 挑战的 401：首次续期后被拒保留账号（短冷却，不硬禁用）。

    magpie 0.2.90：连续 6 次才按 session_dead 硬禁用；见 test_upstream_sync_1227.py。
    """
    from app.services.proxy import pool, service

    _install_platforms(monkeypatch, tmp_path)
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _WBFakeClient([
        _WBResp(401, text="x", headers={"www-authenticate": _INVALID_CHALLENGE}),
        _WBResp(401, text="x", headers={"www-authenticate": _INVALID_CHALLENGE}),
    ]))
    account = {"id": "wb-w7f", "user_id": "u-fix", "platform": "workbuddy",
               "credentials": json.dumps(_wb_cred()),
               "enabled": 1, "proxy_enabled": 1}
    body = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        return await service._run_once("workbuddy", account, body, stream=True,
                                       user_id="u-fix")

    try:
        result = asyncio.run(run())
        assert result["kind"] == pool.ERR_SOFT_RATE
        assert pool.account_state("wb-w7f")["disabled"] is False
    finally:
        wproxy._renewed_refused.pop("wb-w7f", None)


def test_w7_intl_is_dead_bare_401_not_expired():
    """intl _is_dead：裸 401 不再判死（W7）；403/12153 语义不变。"""
    assert intl._is_dead({"_status": 401}) is False
    assert intl._is_dead({"_status": 403}) is True
    assert intl._is_dead({"code": "12153"}) is True
    # 风控（11140，403）仍不是登录失效
    assert intl._is_dead({"_status": 403, "code": 11140}) is False


def test_w7_refresh_rejected_marked_on_http_401(monkeypatch):
    """刷新被拒的判定以文案为准（magpie 0.2.89 signInGone，plugins#2156）。

    - 文案 invalid_grant / revoked（带 12153 或 401）→ 确认登录态已结束，标失效；
    - 只有一个错误码（12153 / 10000）或裸 401、5xx → 不算失效，保留凭证等重试。
    """
    # 1) invalid_grant 文案：失效
    client = _wb_client()
    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"_status": 400, "error": "invalid_grant: x"})
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is True

    # 2) 12153 + revoked 文案：失效
    client = _wb_client()
    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"code": 12153,
                                         "msg": "refresh token revoked"})
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is True

    # 3) 裸 HTTP 401（无 invalid_grant / revoked）：不标失效
    client = _wb_client()
    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"_status": 401, "_raw": "unauthorized"})
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is not True

    # 4) 12153 但文案是瞬时故障（无 revoked）：不标失效——这正是 #2156 误杀
    client = _wb_client()
    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"code": 12153,
                                         "msg": "token format error"})
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is not True

    # 5) 5xx：不标失效
    client = _wb_client()
    monkeypatch.setattr(wclient, "http_request",
                        lambda *a, **k: {"_status": 502, "_raw": "bad gateway"})
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is not True


def test_w7_intl_refresh_rejected_marked_on_http_401(monkeypatch):
    """国际版同口径：裸 401 不标失效，invalid_grant 才标。"""
    monkeypatch.setattr(intl, "http_request",
                        lambda *a, **k: {"_status": 401, "_raw": "x"})
    client = intl.WorkBuddyIntlClient(_wb_cred())
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is not True

    monkeypatch.setattr(intl, "http_request",
                        lambda *a, **k: {"_status": 400,
                                         "msg": "invalid_grant: revoked"})
    client = intl.WorkBuddyIntlClient(_wb_cred())
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is True


def test_refresh_gone_judges_by_words():
    """signInGone 判定表（逐条对齐上游）：码不算，文案才算。"""
    gone = wclient.refresh_gone
    # 明确失效
    assert gone({"code": 10000}, "invalid_grant") is True
    assert gone({"code": 12153}, "refresh token revoked") is True
    assert gone({"_status": 401}, "token revoked") is True
    # 不判失效：码本身不算，瞬时文案也不算
    assert gone({"code": 12153}, "token format error") is False
    assert gone({"code": 12153}, "") is False
    assert gone({"code": 10000}, "server busy") is False
    assert gone({"_status": 500}, "revoked") is False
    assert gone({"_status": 429}, "revoked") is False
    assert gone({}, "") is False


def test_growth_event_injection():
    """0.2.31 withGrowth：AI 站点聊天体注入 extra_vars.growthEvent + initiator。"""
    from app.platforms.workbuddy.proxy import with_growth, GROWTH_SEND
    payload = {"model": "deepseek-v4.1-flash",
               "messages": [{"role": "user", "content": "帮我写个脚本"}]}
    with_growth(payload, "conv-1234")
    vars_ = payload["extra_vars"]
    assert vars_["initiator"] == "user"
    events = json.loads(vars_["growthEvent"])
    assert len(events) == 1
    ev = events[0]
    assert ev["eventCode"] == GROWTH_SEND
    assert ev["id"] == "conv-1234"
    assert ev["extra"]["inputLength"] == len("帮我写个脚本")
    assert ev["extra"]["requestModelId"] == "deepseek-v4.1-flash"
    assert ev["extra"]["mode"] == "craft"
    # 重复注入不重复加（同会话 id 已有事件）
    with_growth(payload, "conv-1234")
    assert len(json.loads(payload["extra_vars"]["growthEvent"])) == 1
    # 保留调用方已有事件
    payload2 = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
                "extra_vars": {"growthEvent": json.dumps(
                    [{"eventCode": "other_event", "id": "x"}]),
                    "initiator": "sdk"}}
    with_growth(payload2, "conv-9")
    events2 = json.loads(payload2["extra_vars"]["growthEvent"])
    assert len(events2) == 2 and events2[0]["eventCode"] == "other_event"
    assert payload2["extra_vars"]["initiator"] == "sdk"   # 已有不覆盖
    # 无会话 id 不注入
    payload3 = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    with_growth(payload3, "")
    assert "extra_vars" not in payload3


def test_growth_input_length_skips_tool_results():
    """inputLengthOf：跳过工具结果轮，取最后一条用户自己的消息。"""
    from app.platforms.workbuddy.proxy import _growth_input_length
    msgs = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "tool_result", "content": "res"}]},
        {"role": "user", "content": "real words"},
    ]
    assert _growth_input_length(msgs) == len("real words")
    # 全是工具结果的会话为 0
    assert _growth_input_length([
        {"role": "user", "content": [{"type": "tool_result", "content": "r"}]}]) == 0


def test_newline_keepalive_judgement():
    from app.services.proxy.sse import is_newline_keepalive

    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "\r\n"}}]}) is True
    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "\n\n",
                                  "reasoning_content": "think"}}]}) is False
    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "\n",
                                  "tool_calls": [{"id": "c1"}]}}]}) is False
    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "\n"},
                      "finish_reason": "stop"}]}) is False
    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "\n"}}], "usage": {}}) is False
    assert is_newline_keepalive(
        {"choices": [{"delta": {"content": "正文"}}]}) is False


def test_wb_stream_drops_newline_keepalive(monkeypatch):
    """上游夹在正文间的纯换行分片不下发（magpie/Agent2API 已实测的保活帧）。"""
    account = {"id": "wb-nl", "user_id": "u", "platform": "workbuddy",
               "_cred": {"accessToken": "tok", "uid": "u1",
                         "domain": "codebuddy.cn"}}
    keepalive = json.dumps({"choices": [{"delta": {"content": "\n\n"}}]})
    real = json.dumps({"choices": [{"delta": {"content": "hi"}}]})
    fake = _WBFakeClient([_WBResp(200, lines=[
        f"data: {keepalive}", "", f"data: {real}", "", "data: [DONE]", ""])])
    monkeypatch.setattr(wproxy.http, "get_client", lambda: fake)

    async def run():
        out = []
        async for chunk in wproxy.stream_chat(
                account, {"model": "glm-5.3",
                          "messages": [{"role": "user", "content": "hi"}]}, "tok"):
            out.append(chunk)
        return out

    chunks = asyncio.run(run())
    payloads = [json.loads(line[6:]) for chunk in chunks
                for line in chunk.splitlines()
                if line.startswith("data: ") and line[6:] != "[DONE]"]
    contents = [p["choices"][0]["delta"].get("content", "")
                for p in payloads if p.get("choices")]
    assert "hi" in contents
    assert all(content.strip() != "" or content == "hi" for content in contents)
    assert "\n\n" not in contents


def test_codearts_stop_normalization():
    """0.3.25 normalizeStop：大陆网关**任何非空 stop 都拒收**（字符串也一样），
    一律整条删掉（plugins#1120，2026-11-25 逐模型实测；旧 0.3.15 的「数组取首个
    非空串」口径已失效，发出去就是 InferHub.001001005.400）。"""
    from app.platforms.codearts.proxy import prepare_chat_body
    out = prepare_chat_body({"model": "m", "messages": [], "stop": ["a", "b"]})
    assert "stop" not in out["body"]
    out2 = prepare_chat_body({"model": "m", "messages": [], "stop": ["", ""]})
    assert "stop" not in out2["body"]
    out3 = prepare_chat_body({"model": "m", "messages": [], "stop": ""})
    assert "stop" not in out3["body"]
    out4 = prepare_chat_body({"model": "m", "messages": [], "stop": "keep"})
    assert "stop" not in out4["body"]
    out5 = prepare_chat_body({"model": "m", "messages": []})
    assert "stop" not in out5["body"]
