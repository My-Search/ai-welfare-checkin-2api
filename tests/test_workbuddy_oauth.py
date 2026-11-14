"""WorkBuddy OAuth 桌面身份改造回归（magpie 0.2.34 browserSignIn 对齐）。

覆盖点：
- 授权页改写（version + loginSessionId，拒绝非 https）；
- state 调用的桌面 platform 参数与 X-No-* 头族（国内 workbuddy / 国际
  workbuddy-ai，弃用 CLI 的 CodeBuddy 形态）；
- token 轮询的等待/失败/成功三态（11217 等待、显式业务码失败）；
- 登录账号（login/account）补 uid/昵称与 12151 兜底；
- 企业归属（who 直给 / 账号列表按「同 type 唯一」挑）；
- 云托管企业 endpoint 路由（endpointOf）。
"""
import asyncio
import base64
import json
import urllib.parse

import pytest

from app.platforms.workbuddy import client as wb_client
from app.platforms.workbuddy import oauth
from app.platforms.workbuddy import proxy as wb_proxy


def _fake_jwt(uid="u-jwt", ent=""):
    payload = {"preferred_username": uid}
    if ent:
        payload["enterpriseId"] = ent
    seg = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"hdr.{seg}.sig"


# ── 授权页改写 ────────────────────────────────────────────────────────────────
def test_auth_url_rewrite_adds_version_and_session():
    out = oauth._auth_url_of("https://sso.example.com/oauth?foo=1", "5.9.3")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(out).query)
    assert q["version"] == ["5.9.3"]
    assert len(q["loginSessionId"][0]) == 32
    assert q["foo"] == ["1"]
    assert urllib.parse.urlparse(out).scheme == "https"


def test_auth_url_rejects_non_https():
    with pytest.raises(Exception):
        oauth._auth_url_of("http://sso.example.com/oauth", "5.9.3")


# ── state 调用（桌面身份 + X-No-* 头族）─────────────────────────────────────
def _patch_flow(monkeypatch):
    monkeypatch.setattr(oauth.db, "create_oauth_flow", lambda *a, **k: None)


def test_cn_start_uses_desktop_platform(monkeypatch):
    calls = []

    def fake_http(method, url, headers, body=None, **kw):
        calls.append((method, url, headers, body))
        return {"data": {"state": "st1",
                         "authUrl": "https://sso.example.com/oauth"}}

    monkeypatch.setattr(oauth, "http_request", fake_http)
    _patch_flow(monkeypatch)
    out = oauth._wb_start(oauth.WORKBUDDY_AUTH_BASE, "workbuddy", None,
                          {"id": "u1"}, "workbuddy", "5.9.3", oauth.WORKBUDDY_UA)
    method, url, headers, body = calls[0]
    assert "platform=workbuddy" in url          # 桌面形态，不再是 CLI
    assert headers["User-Agent"] == "WorkBuddy/5.9.3"
    assert headers["X-No-Authorization"] == "true"
    assert headers["X-No-User-Id"] == "true"
    assert headers["X-No-Enterprise-Id"] == "true"
    assert headers["X-No-Department-Info"] == "true"
    assert "version=5.9.3" in out["auth_url"]


def test_intl_start_uses_workbuddy_ai_platform(monkeypatch):
    calls = []

    def fake_http(method, url, headers, body=None, **kw):
        calls.append((method, url, headers, body))
        return {"data": {"state": "st1",
                         "authUrl": "https://sso.workbuddy.ai/oauth"}}

    monkeypatch.setattr(oauth, "http_request", fake_http)
    _patch_flow(monkeypatch)
    out = oauth._wb_start(oauth.WORKBUDDY_INTL_AUTH_BASE, "workbuddy-intl", None,
                          {"id": "u1"}, "workbuddy-ai",
                          oauth.WORKBUDDY_APP_VERSION, oauth.WORKBUDDY_INTL_UA)
    method, url, headers, body = calls[0]
    assert "platform=workbuddy-ai" in url
    assert headers["X-No-User-Id"] == "true"
    assert "version=5.9.3" in out["auth_url"]


def test_intl_build_login_state_defaults_to_desktop(monkeypatch):
    """intl client 的 build_login_state 默认形态 = workbuddy-ai。"""
    from app.platforms.workbuddy_intl import client as intl
    seen = {}

    def fake_http(method, url, headers, body=None, **kw):
        seen["url"] = url
        seen["headers"] = headers
        return {"data": {"state": "st", "authUrl": "https://a.example.com/x"}}

    monkeypatch.setattr(intl, "http_request", fake_http)
    intl.build_login_state()
    assert "platform=workbuddy-ai" in seen["url"]
    assert seen["headers"]["X-No-Authorization"] == "true"
    # 旧网页端链路头不再发（与桌面 platform= 形态自相矛盾）
    assert "X-CodeBuddy-Request" not in seen["headers"]
    assert "Origin" not in seen["headers"]


# ── token 轮询三态 ────────────────────────────────────────────────────────────
def test_cn_poll_pending_on_11217(monkeypatch):
    monkeypatch.setattr(oauth, "http_request",
                        lambda *a, **k: {"code": 11217, "msg": "not yet"})
    assert oauth._wb_poll_token_cn("https://x", "st") == {}


def test_cn_poll_fails_on_explicit_error(monkeypatch):
    monkeypatch.setattr(oauth, "http_request",
                        lambda *a, **k: {"code": 11219, "msg": "state expired"})
    assert oauth._wb_poll_token_cn("https://x", "st") == {"error": "state expired"}


def test_cn_poll_pending_on_empty_data(monkeypatch):
    monkeypatch.setattr(oauth, "http_request",
                        lambda *a, **k: {"code": 0, "data": {}})
    assert oauth._wb_poll_token_cn("https://x", "st") == {}


def test_cn_poll_done_uses_who_uid_and_name(monkeypatch):
    access = _fake_jwt("u-jwt")
    calls = []

    def fake_http(method, url, headers, body=None, **kw):
        calls.append((method, url, headers))
        if oauth.AUTH_TOKEN_PATH in url:
            return {"code": 0, "data": {"accessToken": access,
                                        "refreshToken": "r", "expiresIn": 3600,
                                        "domain": "codebuddy.cn"}}
        if oauth.LOGIN_ACCOUNT_PATH in url:
            return {"code": 0, "data": {"uid": "u-who", "nickname": "张三",
                                        "type": "personal"}}
        raise AssertionError(url)

    monkeypatch.setattr(oauth, "http_request", fake_http)
    monkeypatch.setattr(oauth.time, "sleep", lambda s: None)
    out = oauth._wb_poll_token_cn("https://x", "st")
    assert out["uid"] == "u-who"                 # who 优先于 JWT
    assert out["credentials"]["uid"] == "u-who"
    assert out["credentials"]["domain"] == "codebuddy.cn"
    assert out["name"] == "张三"
    assert "enterpriseId" not in out["credentials"]   # 个人账号不带企业头
    # login/account 的头：Bearer + X-Domain + X-No-*（magpie L1908-1916）
    _, _, h2 = calls[1]
    assert h2["Authorization"].startswith("Bearer ")
    assert h2["X-Domain"] == "codebuddy.cn"
    assert h2["X-No-User-Id"] == "true"
    assert h2["X-No-Enterprise-Id"] == "true"


def test_cn_poll_falls_back_to_jwt_uid_when_account_never_binds(monkeypatch):
    """12151 一直不就绪：按 JWT uid 兜底收尾，授权不被卡死。"""
    access = _fake_jwt("u-jwt")

    def fake_http(method, url, headers, body=None, **kw):
        if oauth.AUTH_TOKEN_PATH in url:
            return {"code": 0, "data": {"accessToken": access,
                                        "refreshToken": "r", "expiresIn": 3600,
                                        "domain": "codebuddy.cn"}}
        if oauth.LOGIN_ACCOUNT_PATH in url:
            return {"code": 12151, "msg": "not ready"}
        raise AssertionError(url)

    monkeypatch.setattr(oauth, "http_request", fake_http)
    monkeypatch.setattr(oauth.time, "sleep", lambda s: None)
    out = oauth._wb_poll_token_cn("https://x", "st")
    assert out["uid"] == "u-jwt"
    assert "enterpriseId" not in out["credentials"]


def test_cn_poll_enterprise_via_accounts_list(monkeypatch):
    """who 是非个人但缺 enterpriseId：查账号列表按「同 type 唯一」挑。"""
    access = _fake_jwt("u-jwt")

    def fake_http(method, url, headers, body=None, **kw):
        if oauth.AUTH_TOKEN_PATH in url:
            return {"code": 0, "data": {"accessToken": access,
                                        "refreshToken": "r", "expiresIn": 3600,
                                        "domain": "codebuddy.cn"}}
        if oauth.LOGIN_ACCOUNT_PATH in url:
            return {"code": 0, "data": {"uid": "u-who", "type": "enterprise"}}
        if oauth.ACCOUNTS_PATH in url:
            return {"code": 0, "data": {"accounts": [
                {"uid": "u-who", "enterpriseId": "ent-1", "type": "enterprise"},
                {"uid": "u-who", "enterpriseId": "ent-2", "type": "personal"},
                {"uid": "other", "enterpriseId": "ent-x", "type": "enterprise"},
            ]}}
        raise AssertionError(url)

    monkeypatch.setattr(oauth, "http_request", fake_http)
    monkeypatch.setattr(oauth.time, "sleep", lambda s: None)
    out = oauth._wb_poll_token_cn("https://x", "st")
    assert out["credentials"]["enterpriseId"] == "ent-1"


def test_cn_poll_enterprise_from_who_direct(monkeypatch):
    access = _fake_jwt("u-jwt")

    def fake_http(method, url, headers, body=None, **kw):
        if oauth.AUTH_TOKEN_PATH in url:
            return {"code": 0, "data": {"accessToken": access,
                                        "refreshToken": "r", "expiresIn": 3600,
                                        "domain": "codebuddy.cn"}}
        if oauth.LOGIN_ACCOUNT_PATH in url:
            return {"code": 0, "data": {"uid": "u-who", "nickname": "团队号",
                                        "enterpriseId": "ent-9",
                                        "type": "enterprise"}}
        raise AssertionError(url)

    monkeypatch.setattr(oauth, "http_request", fake_http)
    monkeypatch.setattr(oauth.time, "sleep", lambda s: None)
    out = oauth._wb_poll_token_cn("https://x", "st")
    assert out["credentials"]["enterpriseId"] == "ent-9"


def test_intl_poll_keeps_shape_and_uses_who(monkeypatch):
    """国际版轮询返回形状不变（前端契约），uid/昵称来自 who。"""
    from app.platforms.workbuddy_intl import client as intl
    access = _fake_jwt("u-jwt")

    def fake_http(method, url, headers, body=None, **kw):
        if intl.AUTH_TOKEN_PATH in url:
            return {"code": 0, "data": {"accessToken": access,
                                        "refreshToken": "r", "expiresIn": 3600,
                                        "domain": intl.DOMAIN}}
        if intl.LOGIN_ACCOUNT_PATH in url:
            return {"code": 0, "data": {"uid": "u-who", "nickname": "Ann"}}
        raise AssertionError(url)

    monkeypatch.setattr(intl, "http_request", fake_http)
    monkeypatch.setattr(intl.time, "sleep", lambda s: None)
    out = intl.poll_login_token("st")
    assert out["status"] == "done"
    assert out["uid"] == "u-who"
    assert out["name"] == "Ann"
    assert out["credentials"]["realm"] == "intl"
    assert out["credentials"]["domain"] == intl.DOMAIN


# ── 云托管企业 endpoint 路由（magpie 0.2.32 endpointOf）──────────────────────
def test_endpoint_of_cloud_hosted_domains():
    d = "https://default"
    assert (wb_client.endpoint_of(d, {"domain": "team1.sso.copilot.tencent.com"})
            == "https://team1.sso.copilot.tencent.com")
    assert (wb_client.endpoint_of(d, {"domain": "team1.copilot.qq.com"})
            == "https://team1.copilot.qq.com")
    assert (wb_client.endpoint_of(d, {"domain": "team1.sso.codebuddy.cn"})
            == "https://team1.sso.codebuddy.cn")


def test_endpoint_of_non_cloud_domains_stay_default():
    d = "https://default"
    # iOA 形态匹配但服务在站点端点（客户端先查 iOA）
    assert (wb_client.endpoint_of(d, {"domain": "tencent.sso.copilot.tencent.com"})
            == d)
    assert (wb_client.endpoint_of(d, {"domain": "tencent.sso.codebuddy.cn"}) == d)
    assert wb_client.endpoint_of(d, {"domain": "codebuddy.cn"}) == d
    assert wb_client.endpoint_of(d, {"domain": "www.workbuddy.ai"}) == d
    assert wb_client.endpoint_of(d, {}) == d
    assert wb_client.endpoint_of(d, {"domain": "  "}) == d


def test_proxy_chat_uses_cloud_hosted_host():
    url, _ = wb_proxy._endpoint(
        {"platform": "workbuddy",
         "_cred": {"uid": "u1", "domain": "team9.sso.copilot.tencent.com"}},
        "tok")
    assert url == "https://team9.sso.copilot.tencent.com/v2/chat/completions"


def test_proxy_chat_normal_account_keeps_site():
    url, _ = wb_proxy._endpoint(
        {"platform": "workbuddy",
         "_cred": {"uid": "u1", "domain": "codebuddy.cn"}},
        "tok")
    assert url == "https://copilot.tencent.com/v2/chat/completions"


def test_proxy_intl_chat_uses_cloud_hosted_host():
    url, headers = wb_proxy._endpoint(
        {"platform": "workbuddy-intl",
         "_cred": {"uid": "u1", "domain": "team9.sso.codebuddy.cn"}},
        "tok")
    assert url == "https://team9.sso.codebuddy.cn/v2/chat/completions"
    assert headers["Content-Encoding"] == "gzip"


def test_intl_client_refresh_uses_cloud_hosted_host(monkeypatch):
    from app.platforms.workbuddy_intl import client as intl
    seen = {}

    def fake_http(method, url, headers, body=None, **kw):
        seen["url"] = url
        return {"_status": 401}

    monkeypatch.setattr(intl, "http_request", fake_http)
    c = intl.WorkBuddyIntlClient({"accessToken": "a", "refreshToken": "r",
                                  "domain": "team9.sso.codebuddy.cn"})
    assert c.refresh() is False
    assert seen["url"].startswith("https://team9.sso.codebuddy.cn/")
