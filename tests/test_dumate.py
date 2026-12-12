"""百度搭子（DuMate）纯逻辑回归：Cookie 解析与域名过滤 / gateway token 换取 /
每日签到四态 / 额度解析 / 反代请求构造 / 平台注册。

不联网（mock ``http_request``）。协议口径来自 magpie-dumate 0.3.0
（``index.mjs``：``consoleGet`` / ``consolePost`` / ``fetchGatewayToken`` /
``usage`` / ``checkin``）。
"""
import json
import time

import pytest

from app.clients import credit_parse
from app.platforms.dumate import constants as C
from app.platforms.dumate import proxy as dm_proxy
from app.platforms.dumate.client import DuMateClient
from app.platforms.base import PlatformError


# ---------------------------------------------------------------------------
# Cookie 解析与域名过滤
# ---------------------------------------------------------------------------
def test_parse_cookie_string_variants():
    """三种输入形态都要能解析（Cookie 串 / JSON 数组 / 单层映射）。"""
    assert C.parse_cookie_string("a=1; b=2") == [
        {"name": "a", "value": "1"}, {"name": "b", "value": "2"}]
    assert C.parse_cookie_string(
        '[{"name": "a", "value": "1"}]') == [{"name": "a", "value": "1"}]
    assert C.parse_cookie_string('{"a": "1"}') == [{"name": "a", "value": "1"}]
    assert C.parse_cookie_string("") == []
    assert C.parse_cookie_string("garbage") == []


def test_cookie_domain_filter_keeps_only_baidu():
    """不带点的键（BAIDUID 等）是域级 Cookie，带点的键（other.com）剔除。"""
    cookies = C.parse_cookie_string(
        "BAIDUID=abc; STOKEN=xyz; other.com=1; bce-user-info=tok")
    filtered = C.filter_cookies(cookies, "console.bce.baidu.com")
    names = {c["name"] for c in filtered}
    assert "BAIDUID" in names and "STOKEN" in names and "bce-user-info" in names
    assert "other.com" not in names


def test_build_cookie_header_quotes_special_values():
    """含 : | ; = 或空白的值要加引号（上游 Cookie 解析器对裸值敏感）。"""
    header = C.build_cookie_header(
        C.parse_cookie_string('a=1; b=x:y'), "console.bce.baidu.com")
    assert 'a=1' in header
    assert 'b="x:y"' in header


def test_parse_cookie_strips_quotes():
    assert C.parse_cookie_string('a="v"')[0]["value"] == "v"


def test_csrf_token_from_bce_user_info():
    """csrftoken 来自 bce-user-info cookie（不是名为 csrftoken 的键）。"""
    assert C.csrf_token_of(C.parse_cookie_string("bce-user-info=tok; x=1"),
                            "console.bce.baidu.com") == "tok"
    assert C.csrf_token_of(C.parse_cookie_string("csrftoken=nope"),
                            "console.bce.baidu.com") == ""


# ---------------------------------------------------------------------------
# 控制台请求（mock http_request）
# ---------------------------------------------------------------------------
def _client(monkeypatch, cookie="BAIDUID=abc; STOKEN=xyz; bce-sessionid=s1; bce-user-info=tok"):
    client = DuMateClient({"cookie": cookie})
    return client


def test_console_get_returns_result(monkeypatch):
    client = _client(monkeypatch)
    seen = {}

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        seen["url"] = url
        seen["headers"] = headers
        return {"code": 0, "result": {"token": "gt-123", "expired_at": ""},
                "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    result = client._console_get(C.TOKEN_PATH)
    assert result["token"] == "gt-123"
    assert seen["url"].startswith(C.CONSOLE_BASE)
    assert "Cookie" in seen["headers"]


def test_console_get_login_page_is_expired(monkeypatch):
    """HTML 登录页 → 登录失效（不是普通 500）。"""
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"_raw": "<!DOCTYPE html><html>登录</html>", "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    with pytest.raises(PlatformError) as exc:
        client._console_get(C.TOKEN_PATH)
    assert "登录态已失效" in str(exc.value)


def test_console_get_redirect_is_expired(monkeypatch):
    """302 跳登录页 → 登录失效。"""
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"_status": 302}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    with pytest.raises(PlatformError) as exc:
        client._console_get(C.TOKEN_PATH)
    assert "登录态已失效" in str(exc.value)


def test_console_post_sends_csrf_and_xhr_headers(monkeypatch):
    client = _client(monkeypatch)
    seen = {}

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        seen["method"] = method
        seen["headers"] = headers
        return {"code": 0, "result": {}, "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    client._console_post(C.LOGIN_BONUS_PATH, {})
    assert seen["method"] == "POST"
    assert seen["headers"]["csrftoken"] == "tok"
    assert seen["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert seen["headers"]["Origin"] == C.CONSOLE_BASE

def test_console_error_message_is_login_expired(monkeypatch):
    """JSON 里的「登录凭证」文案 → 登录失效。"""
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"code": 4001, "message": "登录凭证已失效", "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    with pytest.raises(PlatformError) as exc:
        client._console_get(C.TOKEN_PATH)
    assert "登录态已失效" in str(exc.value)


# ---------------------------------------------------------------------------
# gateway token 换取与续期
# ---------------------------------------------------------------------------
def test_fetch_gateway_token_parses_expiry(monkeypatch):
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"code": 0, "result": {
            "token": "gt-abc",
            "expired_at": "2026-11-20T12:00:00Z"}, "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    out = client.fetch_gateway_token()
    assert out["gatewayToken"] == "gt-abc"
    assert out["expiresAt"] > time.time()


def test_refresh_replaces_token_and_keeps_cookie(monkeypatch):
    """换 token 后 Cookie 必须保留（下次刷新还要用它）。"""
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"code": 0, "result": {"token": "gt-new", "expired_at": ""},
                "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    assert client.refresh() is True
    assert client.cred["gatewayToken"] == "gt-new"
    assert client.cookie.startswith("BAIDUID=abc")
    assert client.cred["expiresAt"] > time.time()


def test_refresh_failure_keeps_old_credentials(monkeypatch):
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"_raw": "<html>登录</html>", "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    assert client.refresh() is False
    assert client.cred.get("gatewayToken") is None


def test_ensure_token_adopts_rotation_without_spending_cookie_twice(monkeypatch):
    """ensure_token 走继任者缓存：上次刷新没落库时不再重复换 token。

    Cookie 换 gateway token 不是一次性票据，但重复换取会白打一次上游、
    且两次并发可能拿到互相覆盖的 token；统一走 refresh_with_cache 后，
    同一份 Cookie 的第二个客户端直接接替上一次的结果。
    """
    spent = []

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        spent.append(url)
        return {"code": 0, "result": {"token": f"gt-{len(spent)}", "expired_at": ""},
                "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)

    first = _client(monkeypatch)
    assert first.ensure_token() is True
    assert first.token == "gt-1"

    # 第二个客户端读到的仍是没有 token 的旧凭证（模拟落库失败）：
    # 缓存命中 → 直接接班，不花第二次。
    second = _client(monkeypatch)
    assert second.ensure_token() is True
    assert second.token == "gt-1"
    assert len(spent) == 1


# ---------------------------------------------------------------------------
# 每日签到（四态）
# ---------------------------------------------------------------------------
def _bonus(has_issued, total_points=0.0, times=0):
    return {"code": 0, "result": {"hasIssued": has_issued,
                                   "totalPoints": total_points,
                                   "totalTimes": times}, "_status": 200}


def test_checkin_claimed(monkeypatch):
    """本次领到：按 loginBonusInfo 的 totalPoints 差额算积分。"""
    client = _client(monkeypatch)
    calls = {"n": 0}

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        if url.endswith(C.LOGIN_BONUS_INFO_PATH):
            calls["n"] += 1
            return _bonus(calls["n"] > 1, 500.0 if calls["n"] > 1 else 0.0, 3)
        return {"code": 0, "result": {}, "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    monkeypatch.setattr(client, "query_credits_only", lambda: "")
    result = client.run_checkin()
    assert result["ok"] is True
    assert "+500 积分" in result["status"]


def test_checkin_done_when_already_issued(monkeypatch):
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return _bonus(True, 1000.0, 7)

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    monkeypatch.setattr(client, "query_credits_only", lambda: "")
    result = client.run_checkin()
    assert result["ok"] is True
    assert "今日已签到" in result["status"] and "7 天" in result["status"]


def test_checkin_inactive_when_not_credited(monkeypatch):
    """POST 成功但账本没到账 → inactive（不谎报已领）。"""
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        if url.endswith(C.LOGIN_BONUS_INFO_PATH):
            return _bonus(False, 0.0, 0)
        return {"code": 0, "result": {}, "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    result = client.run_checkin()
    assert result["ok"] is False
    assert "尚未到账" in result["status"]


def test_checkin_failed_on_login_expired(monkeypatch):
    client = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        return {"_status": 302}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    result = client.run_checkin()
    assert result["ok"] is False
    assert "登录态已失效" in result["status"]


# ---------------------------------------------------------------------------
# 额度解析
# ---------------------------------------------------------------------------
def test_parse_dumate_quota():
    parsed = credit_parse.parse_dumate({
        "_overview": {
            "totalPoints": 1000.0, "usedPoints": 250.0,
            "subscription": [{"name": "月卡", "status": "active",
                              "totalPoints": 800.0, "remainingPoints": 550.0,
                              "expireDate": 1795000000}],
            "incremental": [{"name": "加油包", "status": "expired",
                             "totalPoints": 200.0}],
        },
        "_bonus": {"totalTimes": 12},
    })
    assert parsed["ok"] is True
    assert parsed["remaining"] == 750.0
    assert parsed["capacity"] == 1000.0
    assert parsed["used"] == 250.0
    assert parsed["plan_name"] == "已签到 12 天"
    seg = next(s for s in parsed["segments"] if s["source"] == "月卡")
    assert seg["remaining"] == 550.0 and seg["total"] == 800.0
    assert seg["expires_at"] == 1795000000


def test_parse_dumate_missing_counts_is_error():
    """额度字段缺失 → 报错，不编 0。"""
    parsed = credit_parse.parse_dumate({"_overview": {"totalPoints": 10.0}})
    assert parsed["ok"] is False and parsed["error"]
    empty = credit_parse.parse_dumate({})
    assert empty["ok"] is False


def test_parse_dumate_expired_flag():
    parsed = credit_parse.parse_dumate({"_status": 401})
    assert parsed["ok"] is False and parsed["expired"] is True


def test_parse_routes_dumate():
    assert credit_parse.parse("dumate", {
        "_overview": {"totalPoints": 10.0, "usedPoints": 1.0}})["ok"] is True


# ---------------------------------------------------------------------------
# 反代
# ---------------------------------------------------------------------------
def test_proxy_prepare_body_defaults_model():
    payload = dm_proxy.prepare_chat_body({"messages": [{"role": "user", "content": "hi"}]})
    assert payload["model"] == C.DEFAULT_MODEL
    payload = dm_proxy.prepare_chat_body({"model": "m1", "_internal": 1})
    assert payload["model"] == "m1" and "_internal" not in payload


def test_proxy_quota_refusal_maps_to_429():
    assert dm_proxy._quota_refusal(429, "") is True
    assert dm_proxy._quota_refusal(403, "积分不足") is True
    assert dm_proxy._quota_refusal(500, "积分不足") is False
    assert dm_proxy._quota_refusal(403, "系统繁忙") is False


def test_proxy_error_text_reads_message():
    text = dm_proxy._error_text(400, json.dumps({"error": {"message": "坏了"}}))
    assert "坏了" in text


def test_proxy_chat_url():
    assert dm_proxy.chat_url().endswith("/gateway/apis/v1/chat/completions")


# ---------------------------------------------------------------------------
# 平台注册
# ---------------------------------------------------------------------------
def test_dumate_registered():
    from app.platforms import _registry
    reg = _registry._all()
    assert "dumate" in reg
    spec = reg["dumate"].spec
    assert spec.client_class == "app.platforms.dumate.client:DuMateClient"
    assert spec.credit_parser == "app.clients.credit_parse:parse_dumate"
    assert spec.proxy_module == "app.platforms.dumate.proxy"


# ---------------------------------------------------------------------------
# 必需会话 Cookie 前置校验（paste 前的可操作报错）
# ---------------------------------------------------------------------------
def test_missing_required_cookies_detects_absent_sessionid():
    """缺 bce-sessionid（httpOnly，document.cookie 拿不到）要被识别出来。"""
    assert C.missing_required_cookies(
        C.parse_cookie_string("BAIDUID=abc; bce-user-info=tok")) == ["bce-sessionid"]
    assert C.missing_required_cookies(
        C.parse_cookie_string("BAIDUID=abc; bce-sessionid=s1")) == []
    assert C.missing_required_cookies([]) == ["bce-sessionid"]


def test_missing_required_cookies_is_case_insensitive():
    """键名大小写不同也算存在（浏览器导出大小写不统一）。"""
    assert C.missing_required_cookies(
        C.parse_cookie_string("BCE-SESSIONID=s1")) == []


def test_check_cookie_raises_actionable_error():
    """缺键时报错要同时给出「缺哪个」与「怎么复制」两部分。"""
    client = DuMateClient({"cookie": "BAIDUID=abc; bce-user-info=tok"})
    with pytest.raises(PlatformError) as exc:
        client.check_cookie()
    message = str(exc.value)
    assert "bce-sessionid" in message
    assert "Network" in message
    assert client.check_cookie.__self__ is client


def test_check_cookie_passes_when_complete():
    client = DuMateClient({"cookie": "BAIDUID=abc; bce-sessionid=s1"})
    assert client.check_cookie() == {"ok": True}


def test_fetch_gateway_token_rejects_before_request(monkeypatch):
    """缺关键 Cookie 时不发请求（省一次上游往返），直接给可操作报错。"""
    client = DuMateClient({"cookie": "BAIDUID=abc"})
    called = {"n": 0}

    def fake(*a, **kw):
        called["n"] += 1
        return {"code": 0, "result": {"token": "gt"}, "_status": 200}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    with pytest.raises(PlatformError) as exc:
        client.fetch_gateway_token()
    assert "bce-sessionid" in str(exc.value)
    assert called["n"] == 0


def test_checkin_reports_missing_cookie(monkeypatch):
    """签到遇到缺键：状态里直接说明缺哪个键，而不是笼统「登录态已失效」。"""
    client = DuMateClient({"cookie": "BAIDUID=abc"})
    monkeypatch.setattr("app.platforms.dumate.client.http_request",
                        lambda *a, **kw: {"code": 0, "result": {}, "_status": 200})
    result = client.run_checkin()
    assert result["ok"] is False
    assert "bce-sessionid" in result["status"]


def test_paste_check_endpoint_declared():
    """manifest 要声明粘贴测活端点，前端才能保存前先探上游。"""
    from app.platforms import _registry
    spec = _registry._all()["dumate"].spec
    assert spec.paste is not None
    assert spec.paste.token_field == "cookie"
    assert spec.paste.check == "/api/oauth/dumate/check"


# ---------------------------------------------------------------------------
# 模型清单：上游 /models 优先，失败回退 22 项兜底
# ---------------------------------------------------------------------------
def test_fallback_models_covers_magpie_catalog():
    """兜底清单要与 magpie 0.3.0 的 22 个聊天模型对齐（不是只有 2 个）。"""
    ids = [m[0] for m in C.FALLBACK_MODELS]
    assert len(ids) == 22
    assert len(set(ids)) == 22
    for must in ("model-text", "dm-auto-model/text.L0", "deepseek-v4-pro",
                 "kimi-k3", "qwen3.8-max", "glm-53", "doubao-seed-2-0-pro"):
        assert must in ids
    # 元数据齐全：上下文 / 输出都是正数，否则前端上下文窗口会算错
    for mid, name, context, output, _reasoning in C.FALLBACK_MODELS:
        assert context > 0 and output > 0, mid
        assert name


def test_fetch_models_uses_upstream_models_endpoint(monkeypatch):
    """有 token 时优先用上游 /models 的真实清单（端点存在，只是需鉴权）。"""
    client = DuMateClient({"cookie": "BAIDUID=abc; bce-sessionid=s1",
                           "gatewayToken": "gt-1"})
    seen = {}

    def fake(method, url, headers, body=None, timeout=None, include_status=False):
        seen["url"] = url
        seen["headers"] = headers
        return {"_status": 200, "data": [
            {"id": "upstream-a", "name": "Upstream A", "context": 111, "output": 22},
            {"id": "model-text", "name": "Router"},
            {"id": "", "name": "skip-me"},
        ]}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    models = client.fetch_models()
    assert seen["url"].endswith("/gateway/apis/v1/models")
    assert seen["headers"]["Authorization"] == "Bearer gt-1"
    assert [m["id"] for m in models] == ["upstream-a", "model-text"]
    assert models[0]["context"] == 111


def test_fetch_models_falls_back_when_upstream_fails(monkeypatch):
    """上游 401 / 网络异常时回退兜底清单，不抛错（清单失败不影响可用性）。"""
    client = DuMateClient({"cookie": "BAIDUID=abc; bce-sessionid=s1",
                           "gatewayToken": "gt-1"})

    def unauthorized(*a, **kw):
        return {"_status": 401, "error_code": 336100,
                "error_message": "Incorrect API Key"}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", unauthorized)
    models = client.fetch_models()
    assert len(models) == len(C.FALLBACK_MODELS)
    assert models[0]["id"] == "model-text"

    def boom(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr("app.platforms.dumate.client.http_request", boom)
    assert len(client.fetch_models()) == len(C.FALLBACK_MODELS)


def test_fetch_models_without_token_skips_upstream(monkeypatch):
    """没有 token 时不发请求（必然 401），直接给兜底清单。"""
    client = DuMateClient({"cookie": "BAIDUID=abc; bce-sessionid=s1"})
    called = {"n": 0}

    def fake(*a, **kw):
        called["n"] += 1
        return {"_status": 200, "data": []}

    monkeypatch.setattr("app.platforms.dumate.client.http_request", fake)
    assert len(client.fetch_models()) == len(C.FALLBACK_MODELS)
    assert called["n"] == 0


def test_proxy_fetch_models_sync_reads_token_from_account(monkeypatch):
    """proxy 的同步入口把 account 里的 cookie 与传入 token 一起交给客户端。"""
    seen = {}

    class FakeClient:
        def __init__(self, credentials, on_credentials_change=None):
            seen["credentials"] = credentials

        def fetch_models(self):
            return [{"id": "x", "name": "x", "context": 1, "output": 1}]

    monkeypatch.setattr("app.platforms.dumate.client.DuMateClient", FakeClient)
    out = dm_proxy.fetch_models_sync(
        {"credentials": json.dumps({"cookie": "BAIDUID=abc"})}, "gt-9")
    assert out == [{"id": "x", "name": "x", "context": 1, "output": 1}]
    assert seen["credentials"]["gatewayToken"] == "gt-9"
    assert seen["credentials"]["cookie"] == "BAIDUID=abc"


def test_proxy_fetch_models_sync_tolerates_bad_credentials():
    """account 的 credentials 不是合法 JSON 时只靠 token 也要能跑。"""
    import app.platforms.dumate.proxy as proxy_mod
    out = proxy_mod.fetch_models_sync({"credentials": "not-json"}, "")
    assert out and out[0]["id"] == "model-text"
