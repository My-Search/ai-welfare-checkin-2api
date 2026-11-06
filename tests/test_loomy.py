"""Loomy（讯飞）纯逻辑回归：签名 / 登录链 / 签到差值 / 双钱包解析 / 聊天体适配。

不联网（mock ``http_request``）。签名校验复刻 magpie fake.mjs 的重签比对——
path/date/nonce/md5 全部参与待签串，客户端与服务端各算一遍必须一致。
"""
import base64
import hashlib
import hmac
import json

import pytest

from app.clients import credit_parse
from app.platforms.loomy import constants as C
from app.platforms.loomy.client import LoomyClient
from app.services.proxy import openai_compat

AK = C.ACCESS_KEY_ID
SK = C.ACCESS_KEY_SECRET


def _recompute_signature(method: str, path: str, body_string: str,
                         date: str, nonce: str) -> str:
    """与 magpie fake.mjs 相同的服务端重签（OAuth 1.0 形态转义）。"""
    clean = path if path.startswith("/") else f"/{path}"
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean[:-1]
    escaped = "/".join(
        __import__("urllib.parse", fromlist=["quote"]).quote(seg, safe="")
        for seg in clean.split("/"))
    md5 = base64.b64encode(
        hashlib.md5(body_string.encode()).digest()).decode() if body_string else ""
    string_to_sign = "\n".join([
        method, escaped, "", md5, "application/json", date, nonce, "", ""])
    return base64.b64encode(
        hmac.new(SK.encode(), string_to_sign.encode(), hashlib.sha1).digest()).decode()


# ---------------------------------------------------------------------------
# 签名（九段待签串）
# ---------------------------------------------------------------------------
def test_sign_headers_shape_and_resign_match():
    body_string = json.dumps({"a": 1}, separators=(",", ":"))
    headers = C.sign_headers("POST", "/login/phone/sendMsgCode", body_string)
    assert headers["Authorization"].startswith(f"account {AK}:")
    assert headers["Date"].endswith("GMT")
    assert len(headers["Nonce"].split("-")) == 5          # uuid 带连字符
    assert headers["Content-MD5"] == C.content_md5(body_string)
    # 服务端按收到的头重签必须一致（path/date/nonce/md5 全参与）
    signature = headers["Authorization"].split(":", 1)[1]
    assert signature == _recompute_signature(
        "POST", "/login/phone/sendMsgCode", body_string,
        headers["Date"], headers["Nonce"])


def test_sign_headers_empty_body_has_no_md5_header():
    headers = C.sign_headers("GET", "/x", "")
    assert "Content-MD5" not in headers
    assert headers["Authorization"].startswith(f"account {AK}:")


def test_escaped_path_rules():
    assert C.escaped_path("/login/phone/sendMsgCode") == "/login/phone/sendMsgCode"
    assert C.escaped_path("a/b/") == "/a/b"
    assert C.escaped_path("/带中文/段") == "/%E5%B8%A6%E4%B8%AD%E6%96%87/%E6%AE%B5"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def test_normalize_phone():
    assert C.normalize_phone("13800138000") == "13800138000"
    assert C.normalize_phone("+86 138-0013-8000") == "13800138000"
    assert C.normalize_phone("8613800138000") == "13800138000"
    assert C.normalize_phone("12345") is None
    assert C.normalize_phone("12800138000") is None      # 第二位必须 3-9


def test_mask_phone():
    assert C.mask_phone("13800138000") == "138****8000"
    assert C.mask_phone("123") == "123"


def test_split_rate_suffix():
    assert C.split_rate_suffix("DeepSeek V4 Flash 0731 (x3.0)") == \
        ("DeepSeek V4 Flash 0731", "x3.0")
    assert C.split_rate_suffix("GLM 5.3 Flash(x0.8)") == ("GLM 5.3 Flash", "x0.8")
    assert C.split_rate_suffix("Spark X2.5 （x0.1）") == ("Spark X2.5", "x0.1")
    assert C.split_rate_suffix("限时免费") == ("限时免费", "")
    assert C.split_rate_suffix("Model (free)") == ("Model (free)", "")


# ---------------------------------------------------------------------------
# 登录链（mock 账号域）
# ---------------------------------------------------------------------------
def test_sms_login_chain(monkeypatch):
    """发码 → msgid → 换 14 天 session；签名由服务端重签比对。"""
    from app.platforms.loomy import client as loomy_mod
    state = {"sms_sent": None}

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        body_string = body.decode() if isinstance(body, bytes) else str(body or "")
        assert headers["Authorization"].startswith(f"account {AK}:")
        signature = headers["Authorization"].split(":", 1)[1]
        path = url.replace(C.XFYUN_BASE, "")
        assert signature == _recompute_signature(
            method, path, body_string, headers["Date"], headers["Nonce"])
        payload = json.loads(body_string or "{}")
        param = payload.get("param") or {}
        if url.endswith("/login/phone/sendMsgCode"):
            assert param["ccode"] == "86" and param["phone"] == "13800138000"
            state["sms_sent"] = "msg-1"
            return {"code": C.OK, "desc": "sent", "data": {"msgid": "msg-1"}}
        if url.endswith("/login/phone/checkCode"):
            assert state["sms_sent"] == "msg-1"
            assert param["mcode"] == "123456" and param["msgid"] == "msg-1"
            assert param["expire"] == C.SESSION_TTL
            return {"code": C.OK, "desc": "ok",
                    "data": {"session": "sess-1", "userid": "261014155255771375"}}
        return {"_status": 404}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    client = LoomyClient({})
    msgid = client.send_sms("13800138000")
    assert msgid == "msg-1"
    cred = client.login_with_code("13800138000", "123456", msgid)
    assert cred["accessToken"] == "sess-1"
    assert cred["uid"] == "261014155255771375"
    assert cred["expiresAt"] - cred["issuedAt"] == C.SESSION_TTL
    assert cred["phoneTail"] == "138****8000"


def test_sms_send_failure_carries_upstream_message(monkeypatch):
    from app.platforms.loomy import client as loomy_mod

    def fake_http(*args, **kwargs):
        return {"code": "020005", "desc": "phone format error"}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    with pytest.raises(Exception, match="phone format error"):
        LoomyClient({}).send_sms("13800138000")


# ---------------------------------------------------------------------------
# 签到（first-login 前后差值判 claimed/done）
# ---------------------------------------------------------------------------
def test_checkin_claims_when_daily_balance_rises(monkeypatch):
    from app.platforms.loomy import client as loomy_mod
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        calls.append(url)
        if "/points/records" in url:
            balance = 3000 if len(calls) == 1 else 5000
            return {"code": C.OK, "data": {"data": {
                "dailyBalance": balance, "balance": 8000,
                "dailyLimitPoints": 5000, "dailyRemainingPoints": balance}}}
        if "/points/first-login" in url:
            return {"code": C.OK, "data": {"data": {"dailyBalance": 5000}}}
        return {"_status": 404}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    client = LoomyClient({"accessToken": "sess-1", "uid": "u1"})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "+2000" in result["status"]


def test_checkin_repeat_is_done(monkeypatch):
    from app.platforms.loomy import client as loomy_mod
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        calls.append(url)
        if "/points/records" in url:
            return {"code": C.OK, "data": {"data": {
                "dailyBalance": 5000, "balance": 8000,
                "dailyLimitPoints": 5000, "dailyRemainingPoints": 5000}}}
        if "/points/first-login" in url:
            return {"code": C.OK, "data": {"data": {"dailyBalance": 5000}}}
        return {"_status": 404}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    result = LoomyClient({"accessToken": "sess-1", "uid": "u1"}).run_checkin()
    assert result["ok"] is True
    assert "+" not in result["status"]


def test_token_request_sends_dual_headers(monkeypatch):
    """双头会话：token + Bearer 同发；带 body 时 charset=utf-8 必带。"""
    from app.platforms.loomy import client as loomy_mod
    seen = {}

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        seen.update(headers)
        return {"code": C.OK, "data": {"data": {"dailyBalance": 1, "balance": 2}}}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    client = LoomyClient({"accessToken": "sess-1"})
    client.query_points()
    assert seen.get("token") == "sess-1"
    assert seen.get("Authorization") == "Bearer sess-1"
    client._token_request("POST", "/api/v1/points/first-login", {})
    assert seen.get("Content-Type") == "application/json;charset=utf-8"


def test_token_request_missing_session_raises():
    with pytest.raises(Exception, match="登录态缺失"):
        LoomyClient({}).query_points()


# ---------------------------------------------------------------------------
# 双钱包解析
# ---------------------------------------------------------------------------
def test_parse_loomy_wallet_pair():
    parsed = credit_parse.parse_loomy({"code": "000000", "data": {"data": {
        "dailyBalance": 3000, "balance": 8000,
        "dailyLimitPoints": 5000, "dailyRemainingPoints": 3000}}})
    assert parsed["ok"] and parsed["quota_parsed"]
    assert parsed["capacity"] == 13000 and parsed["remaining"] == 11000
    kinds = {seg["source"]: seg for seg in parsed["segments"]}
    assert kinds["每日赠送积分"]["remaining"] == 3000
    assert kinds["每日赠送积分"]["total"] == 5000
    assert kinds["永久积分"]["remaining"] == 8000


def test_parse_loomy_daily_without_limit_pair():
    parsed = credit_parse.parse_loomy({"code": "000000", "data": {"data": {
        "dailyBalance": 1200, "balance": 100}}})
    assert parsed["ok"]
    assert parsed["remaining"] == 1300


def test_parse_loomy_missing_balance_fields_is_error_not_zero():
    parsed = credit_parse.parse_loomy({"code": "000000", "data": {"data": {}}})
    assert not parsed["ok"] and "没有返回余额字段" in parsed["error"]


def test_parse_loomy_auth_codes_expired():
    for code in ("020002", "100002"):
        assert credit_parse.parse_loomy({"code": code})["expired"]
    assert credit_parse.parse_loomy({"_status": 401})["expired"]


# ---------------------------------------------------------------------------
# 聊天请求体适配（反代）
# ---------------------------------------------------------------------------
def test_fold_reasoning_levels():
    body = {"reasoning_effort": "minimal"}
    assert C.fold_reasoning(body) and body["reasoning_effort"] == "low"
    body = {"reasoning_effort": "max"}
    assert C.fold_reasoning(body) and body["reasoning_effort"] == "high"
    body = {"reasoning_effort": "weird"}
    assert C.fold_reasoning(body) and "reasoning_effort" not in body
    body = {"reasoning": {"effort": "medium"}}
    assert not C.fold_reasoning(body)          # 已是合法档位，不动
    assert body["reasoning"]["effort"] == "medium"


def test_deepseek_images_become_tags():
    body = {"model": "deepseek-v4-flash-0731", "messages": [
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            {"type": "text", "text": "看图"},
        ]}]}
    assert C.rewrite_images_to_tags(body) == 1
    content = body["messages"][0]["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    assert "<image_base64>data:image/png;base64,AAA</image_base64>" in content[0]["text"]


def test_non_deepseek_images_untouched():
    body = {"model": "Kimi-k2.6", "messages": [
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]}]}
    C.adapt_chat_body(body)
    assert body["messages"][0]["content"][0]["type"] == "image_url"


# ---------------------------------------------------------------------------
# 反代请求构造
# ---------------------------------------------------------------------------
def test_openai_compat_loomy_prepare():
    account = {"platform": "loomy",
               "credentials": json.dumps({"accessToken": "sess-1"})}
    url, headers, payload, requested = openai_compat._prepare(
        account, {"model": "Kimi-k2.6", "messages": [{"role": "user", "content": "hi"}]},
        "sess-1")
    assert url == f"{C.MODEL_BASE}/chat/completions"
    assert headers["token"] == "sess-1"
    assert headers["Authorization"] == "Bearer sess-1"
    assert headers["Content-Type"] == "application/json;charset=utf-8"
    assert payload["stream"] is True
    assert requested == "Kimi-k2.6"


def test_openai_compat_loomy_reasoning_folded_in_prepare():
    account = {"platform": "loomy", "credentials": json.dumps({"accessToken": "s"})}
    _, _, payload, _ = openai_compat._prepare(
        account, {"model": "GLM-5.3-Flash", "messages": [], "reasoning_effort": "minimal"}, "s")
    assert payload["reasoning_effort"] == "low"


# ---------------------------------------------------------------------------
# 模型清单 / 平台注册
# ---------------------------------------------------------------------------
def test_fetch_models_splits_rate(monkeypatch):
    from app.platforms.loomy import client as loomy_mod

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        return {"code": C.OK, "data": [
            {"id": "DeepSeek-V4.1-Flash", "name": "DeepSeek V4.1 Flash (x2.0)",
             "capabilities": {"reasoning": True}},
            {"id": "spark-x", "name": "Spark-X2.5 (限时免费) (x0.0)"},
            {"id": "DeepSeek-V4.1-Flash", "name": "重复项"},
        ]}

    monkeypatch.setattr(loomy_mod, "http_request", fake_http)
    models = LoomyClient({"accessToken": "sess-1"}).fetch_models()
    assert [m["id"] for m in models] == ["DeepSeek-V4.1-Flash", "spark-x"]
    assert models[0]["rate"] == "x2.0"
    assert models[1]["name"] == "Spark-X2.5 (限时免费)"


def test_loomy_platform_registered():
    # available()：可用平台（不论是否安装——安装集在插件中心勾选，落盘
    # installed_platforms.json，测试环境与生产一致地不含未勾选的 loomy）
    from app.platforms import available as platform_available
    p = platform_available("loomy")
    assert p is not None
    assert p.spec.auth.type == "sms"
    assert p.spec.auth.sms["send"] == "/api/oauth/loomy/sms/send"
    assert p.spec.client_class.endswith("LoomyClient")
    assert p.spec.credit_parser.endswith("parse_loomy")
    assert p.spec.renewable is False
