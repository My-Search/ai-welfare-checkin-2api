"""新增平台（OfficeAce / 小浣熊 / AutoClaw）的纯逻辑回归。

不联网：签名向量、额度解析、凭证归一、AutoClaw 路由与 system 提示规整。
"""
import json
import time
from pathlib import Path

import pytest

from app.clients import credit_parse, jwt_util, officeace
from app.clients.autoclaw import (AutoClawClient, resolve_route,
                                  signed_auth_headers, strip_route_prefix)
from app.clients.raccoon import RaccoonClient, user_id_of_token
from app.services.proxy import openai_compat

FIXTURE = Path(__file__).parent / "fixtures" / "signer_vectors.json"


# ---------------------------------------------------------------------------
# OfficeAce
# ---------------------------------------------------------------------------
def _fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_officeace_signer_matches_reference_vectors():
    fx = _fixture()
    credential = {
        "accessKeyId": fx["credential"]["accessKey"],
        "secretAccessKey": fx["credential"]["secretKey"],
        "securityToken": fx["credential"]["securityToken"],
        "projectId": fx["credential"]["projectId"],
    }
    checked = 0
    for case in fx["cases"]:
        headers = list((case.get("extra_headers") or {}).items())
        if case.get("content_type"):
            headers.append(("Content-Type", case["content_type"]))
        final, canonical, string_to_sign, signature = officeace.sign_request(
            case["method"], case["url"], headers, case["body"].encode(),
            credential, fx["region"], case["algorithm"], case["x_sdk_date"])
        assert canonical == case["canonical_request"], case["name"]
        assert string_to_sign == case["string_to_sign"], case["name"]
        assert signature == case["signature"], case["name"]
        sent = {name.lower(): value for name, value in final}
        assert sent["authorization"] == case["authorization"], case["name"]
        checked += 1
    assert checked == len(fx["cases"])


def test_officeace_summary_and_parser():
    payload = {
        "subscribe_status": "SUBSCRIBED",
        "skus": [{
            "sku_name": "标准版",
            "expired_time": "2099-01-01T00:00:00Z",
            "quotas": [
                {"sku_attr_code": "officeace_points", "sku_value": "500",
                 "current_value": "120"},
                {"sku_attr_code": "online_search_count", "sku_value": "200",
                 "current_value": "0"},
            ],
        }],
        # 奖励条目可能没有 activity_id，只有 activity_name
        "bonus_skus": [{"activity_name": "新用户专属福利", "points": "100",
                        "current_value": "0"}],
    }
    summary = officeace.summarize_subscription(payload)
    assert summary["remaining"] == 480
    assert summary["capacity"] == 600

    parsed = credit_parse.parse_officeace(payload)
    assert parsed["ok"] and not parsed["expired"]
    assert parsed["remaining"] == 480
    assert len(parsed["segments"]) == 2

    expired = credit_parse.parse_officeace({"_status": 401})
    assert expired["expired"]


def test_officeace_credentials_aliases():
    cred = {
        "api_base": "https://gw.example.com/v2",
        "appKey": "k", "appSecret": "s",
        "access_key_id": "AK", "secret_access_key": "SK",
    }
    client = officeace.OfficeAceClient(cred)
    assert client.base_url == "https://gw.example.com/v2"
    assert client.can_forward()
    assert client.has_control_plane()
    assert officeace.gateway_base(client.base_url) == "https://gw.example.com"
    assert officeace.normalize_base("https://gw.example.com") == \
        "https://gw.example.com/v2"


def test_officeace_fetch_models_attaches_rates(monkeypatch):
    from app.clients import officeace as officeace_mod

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if url.endswith("/v1/model-token-rates"):
            return {"models": [
                {"model_name": "GLM-5.3", "cost_coefficient": "0.30"},
                {"model_name": "glm-5.3-flash", "cost_coefficient": 0},
            ]}
        if url.endswith("/models"):
            return {"data": [
                {"id": "glm-5.3", "display_name": "GLM 5.3", "context_window": 198000},
                {"id": "glm-5.3-flash", "display_name": "GLM 5.3 Flash"},
            ]}
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(officeace_mod, "http_request", fake_http)
    client = officeace_mod.OfficeAceClient({
        "baseUrl": "https://gw.example.com/v2", "modelAppKey": "k",
        "modelAppSecret": "s", "accessKeyId": "AK", "secretAccessKey": "SK",
    })
    models = {m["id"]: m for m in client.fetch_models()}
    assert models["glm-5.3"]["rate"] == 0.3
    assert models["glm-5.3-flash"]["rate"] == 0.0
    assert models["glm-5.3"]["max_input_tokens"] == 198000


# ---------------------------------------------------------------------------
# 小浣熊
# ---------------------------------------------------------------------------
def _jwt(claims: dict) -> str:
    import base64
    raw = json.dumps(claims).encode()
    return "h." + base64.urlsafe_b64encode(raw).decode().rstrip("=") + ".s"


def test_raccoon_jwt_user_id_and_parse():
    token = _jwt({"iss": "6d446a", "name": "小明"})
    assert user_id_of_token(token) == str(int("6d446a", 16))
    assert jwt_util.expiry_seconds(_jwt({"exp": 1_800_000_000})) == 1_800_000_000

    client = RaccoonClient({"accessToken": token})
    assert client.cred["uid"] == str(int("6d446a", 16))
    assert client.cred["name"] == "小明"

    parsed = credit_parse.parse_raccoon({"code": 0, "data": {
        "available_points": 120, "daily_points": 50, "monthly_points": 40,
        "reward_points": 20, "topup_points": 10,
    }})
    assert parsed["ok"] and parsed["remaining"] == 120
    assert len(parsed["segments"]) == 4

    assert credit_parse.parse_raccoon({"_status": 401})["expired"]


def test_raccoon_accepts_token_alias():
    client = RaccoonClient({"token": _jwt({"sub": "u1"})})
    assert client.primary_token()
    assert client.cred["uid"] == "u1"


# ---------------------------------------------------------------------------
# AutoClaw
# ---------------------------------------------------------------------------
def test_autoclaw_signed_headers_shape():
    headers = signed_auth_headers("tok")
    assert headers["X-Auth-Appid"] == "100003"
    assert headers["X-Product"] == "autoclaw"
    assert headers["X-Version"]
    assert len(headers["X-Auth-Sign"]) == 32
    assert headers["authorization"] == "Bearer tok"


def test_autoclaw_resolve_route():
    assert resolve_route("glm-5.3") == ("zaicoding_glm-5.3", "glm-5.3")
    assert resolve_route("GLM-5.3-Flash") == ("zai_glm-5.3-flash", "glm-5.3-flash")
    assert resolve_route("zaicoding_glm-5.3") == ("zaicoding_glm-5.3", "glm-5.3")
    assert resolve_route("zai_custom_x") == ("zai_custom_x", "custom_x")
    assert resolve_route("unknown-model") == ("zai_auto", "auto")
    assert strip_route_prefix("zaicoding_glm-5.3") == "glm-5.3"


def test_autoclaw_parse_v2_and_v1():
    v2 = {
        "code": 0,
        "data": {
            "total_balance": 300,
            "wallets": [
                {"display": True, "display_name": "赠送积分",
                 "public_wallet_type": "daily", "balance": 100, "priority": 1},
                {"display": False, "balance": 999, "priority": 0},
                {"display": True, "display_name": "订阅积分",
                 "public_wallet_type": "monthly", "balance": 200, "priority": 2},
            ],
        },
        "_expiring": {"code": 0, "data": {
            "expiring_points": 5, "expiring_points_text": "5 积分将于 7 天后过期"}},
    }
    parsed = credit_parse.parse_autoclaw(v2)
    assert parsed["ok"] and parsed["remaining"] == 300
    assert [s["source"] for s in parsed["segments"]] == ["赠送积分", "订阅积分", "即将过期"]

    v1 = {"code": 0, "data": {"total_balance": 10, "wallet_instances": [
        {"status": "active", "display": True, "wallet_scope": "wallet_scope_daily",
         "balance": 10}]}}
    parsed_v1 = credit_parse.parse_autoclaw(v1)
    assert parsed_v1["remaining"] == 10
    assert parsed_v1["segments"][0]["source"] == "赠送积分"

    assert credit_parse.parse_autoclaw({"code": 410000})["expired"]


def test_autoclaw_client_region_and_cred():
    client = AutoClawClient({"accessToken": _jwt({"user_id": "u9"}),
                             "refreshToken": "r", "deviceId": "d"})
    assert client.region == "cn"
    assert client.cred["uid"] == "u9"
    out = client.to_cred()
    assert out["deviceId"] == "d" and out["region"] == "cn"


def test_autoclaw_prompt_normalization_and_max_tokens():
    account = {"platform": "autoclaw", "credentials": "{}",
               "_cred": {"accessToken": "tok"}}
    body = {
        "model": "glm-5.3",
        "max_tokens": 1024,
        "messages": [{"role": "system", "content": "You are Claude Code, Anthropic's CLI."},
                     {"role": "user", "content": "hi"}],
    }
    url, headers, payload, requested = openai_compat._prepare(account, body, "tok")
    assert url.endswith("/autoclaw-proxy/proxy/autoclaw/chat/completions")
    assert headers["X-Request-Model"] == "zaicoding_glm-5.3"
    assert headers["X-Authorization"] == "Bearer tok"
    assert payload["model"] == "glm-5.3"
    assert payload["max_tokens"] == 10000
    system = payload["messages"][0]["content"]
    assert system.startswith("You are a personal assistant running inside OpenClaw.")
    assert "## Tooling" in system
    assert "You are Claude Code" not in system
    assert requested == "glm-5.3"


def test_officeace_proxy_prepare_adds_reasoning_allowance_and_basic_auth():
    account = {"platform": "officeace", "credentials": "{}", "_cred": {
        "baseUrl": "https://gw.example.com", "modelAppKey": "k",
        "modelAppSecret": "s"}}
    url, headers, payload, _ = openai_compat._prepare(
        account, {"model": "glm-5.3", "max_tokens": 1000,
                  "messages": [{"role": "user", "content": "hi"}]}, "k")
    assert url == "https://gw.example.com/v2/chat/completions"
    assert headers["Authorization"].startswith("Basic ")
    assert payload["stream"] is True
    assert payload["max_tokens"] == 2024
    assert payload["stream_options"]["include_usage"] is True


def test_officeace_requires_gateway_credentials_for_proxy():
    with pytest.raises(openai_compat.UpstreamError):
        openai_compat._prepare({"platform": "officeace", "credentials": "{",
                                "_cred": {}}, {"model": "x", "messages": []}, "")


# ---------------------------------------------------------------------------
# 签到链路（mock HTTP，不联网）
# ---------------------------------------------------------------------------
def test_officeace_checkin_flow(monkeypatch):
    from app.clients import officeace as officeace_mod
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        calls.append((method, url))
        if url.endswith("/v1/subscription"):
            return {
                "subscribe_status": "SUBSCRIBED",
                "skus": [{"sku_name": "标准版", "quotas": [
                    {"sku_attr_code": "officeace_points", "sku_value": "500",
                     "current_value": "100"}]}],
                "bonus_skus": [],
            }
        if url.endswith("/v1/subscription/bonus/claim"):
            return {
                "subscribe_status": "SUBSCRIBED",
                "skus": [{"sku_name": "标准版", "quotas": [
                    {"sku_attr_code": "officeace_points", "sku_value": "500",
                     "current_value": "100"}]}],
                "bonus_skus": [{"activity_name": "每日签到", "points": "100",
                                "current_value": "0"}],
            }
        return {"_status": 404}

    monkeypatch.setattr(officeace_mod, "http_request", fake_http)
    client = officeace_mod.OfficeAceClient({
        "baseUrl": "https://gw.example.com/v2", "modelAppKey": "k",
        "modelAppSecret": "s", "accessKeyId": "AK", "secretAccessKey": "SK",
    })
    result = client.run_checkin()
    assert result["ok"] is True
    assert "100" in result["status"]
    assert any("bonus/claim" in url for _m, url in calls)


def test_raccoon_checkin_flow(monkeypatch):
    from app.clients import raccoon as raccoon_mod
    from app.clients.raccoon import beijing_today
    token = _jwt({"exp": 1_900_000_000, "sub": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "setting_info" in url:
            return {"code": 0, "data": {}}
        if "/bills" in url:
            return {"code": 0, "data": {"items": [
                {"points": 50, "created_at": f"{beijing_today()}T08:00:00"},
                {"points": 0, "created_at": f"{beijing_today()}T09:00:00"},
            ]}}
        if "/balance" in url:
            return {"code": 0, "data": {"available_points": 50}}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": token})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "今日积分 +50" in result["status"]


def test_autoclaw_checkin_flow(monkeypatch):
    from app.clients import autoclaw as autoclaw_mod
    token = _jwt({"exp": 1_900_000_000, "user_id": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "autoclaw-task-complete" in url:
            return {"code": 0, "data": {"success": True, "already_completed": False,
                                        "reward_points": 100}}
        if "user-info" in url:
            return {"code": 0, "data": {}}
        if "wallets" in url:
            return {"code": 0, "data": {"total_balance": 400, "wallets": [
                {"display": True, "display_name": "赠送积分", "balance": 400,
                 "priority": 1}]}}
        if "points/expiring" in url:
            return {"code": 0, "data": {}}
        return {"_status": 404}

    monkeypatch.setattr(autoclaw_mod, "http_request", fake_http)
    client = autoclaw_mod.AutoClawClient({"accessToken": token})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "获得 100 积分" in result["status"]
    assert result["credits"] == "当前积分: 400"


def test_autoclaw_refresh_flow(monkeypatch):
    from app.clients import autoclaw as autoclaw_mod
    new_token = _jwt({"exp": 1_950_000_000, "user_id": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "/userapi/v1/refresh" in url
        return {"code": 0, "data": {"access_token": new_token,
                                    "refresh_token": "r2"}}

    monkeypatch.setattr(autoclaw_mod, "http_request", fake_http)
    client = autoclaw_mod.AutoClawClient({"accessToken": _jwt({"sub": "x"}),
                                          "refreshToken": "r1"})
    assert client.refresh() is True
    assert client.cred["refreshToken"] == "r2"
    assert client.cred["expiresAt"] == 1_950_000_000


def test_raccoon_refresh_flow(monkeypatch):
    from app.clients import raccoon as raccoon_mod
    new_token = _jwt({"exp": 1_950_000_000, "sub": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert url.endswith("/refresh")
        return {"code": 0, "data": {"access_token": new_token,
                                    "refresh_token": "r2"}}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": _jwt({"sub": "x"}),
                                        "refreshToken": "r1"})
    assert client.refresh() is True
    assert client.cred["refreshToken"] == "r2"
    assert client.cred["expiresAt"] == 1_950_000_000


# ---------------------------------------------------------------------------
# OAuth 流程（纯逻辑 / mock HTTP）
# ---------------------------------------------------------------------------
def test_raccoon_oauth_callback_and_exchange(monkeypatch):
    from app.clients import raccoon_oauth
    token = _jwt({"exp": 1_900_000_000, "sub": "u1", "name": "小明"})
    state = raccoon_oauth.new_state()
    assert len(state) == 64 and all(c in "0123456789abcdef" for c in state)
    url = f"office-raccoon://auth/callback?code=abc&state={state}"
    assert raccoon_oauth.parse_callback(url, state) == "abc"
    loop = f"http://127.0.0.1:18080/auth/callback?code=abc&state={state}"
    assert raccoon_oauth.parse_callback(loop, state) == "abc"
    with pytest.raises(Exception):
        raccoon_oauth.parse_callback(url, "other")

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        return {"code": 0, "data": {"access_token": token,
                                    "refresh_token": "r1"}}

    monkeypatch.setattr(raccoon_oauth, "http_request", fake_http)
    creds = raccoon_oauth.exchange_code("abc")
    assert creds["accessToken"] == token
    assert creds["uid"] == "u1"
    assert creds["name"] == "小明"


def _b64(seg: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def test_officeace_pkce_and_dpop_proof():
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    from app.clients import officeace_oauth

    verifier, challenge = officeace_oauth.new_pkce()
    expected = base64.urlsafe_b64encode(
        __import__("hashlib").sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected
    assert 43 <= len(verifier) <= 128

    jwk = officeace_oauth.generate_dpop()
    proof = officeace_oauth.dpop_proof(jwk, "post", officeace_oauth.TOKEN_URL,
                                       now_ms=1_790_439_420_327)
    head_b64, payload_b64, sig_b64 = proof.split(".")
    header = json.loads(_b64(head_b64))
    payload = json.loads(_b64(payload_b64))
    assert header["alg"] == "ES256" and header["typ"] == "dpop+jwt"
    assert header["jwk"]["kty"] == "EC" and header["jwk"]["crv"] == "P-256"
    assert "d" not in header["jwk"]
    assert payload["htm"] == "POST"
    assert payload["htu"] == officeace_oauth.TOKEN_URL
    assert payload["iat"] == 1_790_439_420
    assert len(payload["jti"]) == 64

    public = ec.EllipticCurvePublicNumbers(
        int.from_bytes(_b64(header["jwk"]["x"]), "big"),
        int.from_bytes(_b64(header["jwk"]["y"]), "big"),
        ec.SECP256R1()).public_key()
    r = int.from_bytes(_b64(sig_b64)[:32], "big")
    s = int.from_bytes(_b64(sig_b64)[32:], "big")
    public.verify(utils.encode_dss_signature(r, s),
                  f"{head_b64}.{payload_b64}".encode(), ec.ECDSA(hashes.SHA256()))


def test_officeace_oauth_flow_mocked(monkeypatch):
    from app.clients import officeace_oauth

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if url.endswith("/v1/claw/auth/state"):
            return {"state": "st1"}
        if "/v1/claw/auth/code" in url:
            return {"code": "code1", "_status": 200}
        if url == officeace_oauth.TOKEN_URL:
            return {
                "credentials": {
                    "access_key_id": "AK", "secret_access_key": "SK",
                    "security_token": "ST",
                    "expiration": "2030-01-01T00:00:00Z",
                },
                "refresh_token": "rt1",
                "id_token": _jwt({"user_profile": {"account_name": "alice",
                                                   "principal_id": "p1"}}),
            }
        if url.endswith("/v3/projects"):
            return {"projects": [{"name": officeace_oauth.REGION,
                                  "id": "proj1", "enabled": True}]}
        if url.endswith("/v1/claw/client-permission-validate"):
            return {"account_id": "acc1", "principal_id": "p1",
                    "subscription": {"model_info": {
                        "model_api_url_base": "gw.example.com",
                        "model_auth_info": {"model_app_key": "k",
                                            "model_app_secret": "s"}}}}
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(officeace_oauth, "http_request", fake_http)
    context = officeace_oauth.start_flow()
    assert context["state"] == "st1"
    from urllib.parse import parse_qs, urlparse
    service = parse_qs(urlparse(context["auth_url"]).query)["service"][0]
    assert "code_challenge_method=SHA-256" in service
    assert "client_id=pdp5_for_agentarts" in service
    assert officeace_oauth.poll_code("st1") == "code1"

    creds = officeace_oauth.finish_flow(context, "code1")
    assert creds["baseUrl"] == "https://gw.example.com/v2"
    assert creds["modelAppKey"] == "k"
    assert creds["refreshToken"] == "rt1"
    assert creds["projectId"] == "proj1"
    assert creds["uid"] == "acc1"
    assert creds["name"] == "alice"
    assert creds["dpopKey"]["d"]


def test_officeace_poll_treats_202_as_pending(monkeypatch):
    from app.clients import officeace_oauth

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        return {"_status": 202}

    monkeypatch.setattr(officeace_oauth, "http_request", fake_http)
    assert officeace_oauth.poll_code("st") is None


def test_autoclaw_oauth_navigate_and_parse():
    from app.clients import autoclaw_oauth

    assert autoclaw_oauth.navigate_uri("zai") == \
        "http://localhost:18432/auth/callback-zai"
    assert autoclaw_oauth.navigate_uri("google").endswith(
        "/auth/callback-google")
    assert "18080" in autoclaw_oauth.navigate_uri("google")
    code, state = autoclaw_oauth.parse_callback(
        "http://localhost:18432/auth/callback-zai?code=c1&state=s1", "zai")
    assert (code, state) == ("c1", "s1")
    with pytest.raises(Exception):
        autoclaw_oauth.parse_callback(
            "http://localhost:9999/auth/callback-zai?code=c1&state=s1", "zai")


def test_autoclaw_oauth_exchange_mocked(monkeypatch):
    from app.clients import autoclaw_oauth

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "zai-oauth-login" in url
        return {"code": 0, "data": {
            "access_token": "tok", "refresh_token": "rt",
            "user_id": "u1", "user_name": "Alice"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.exchange_code(
        "zai", "code", "state", autoclaw_oauth.navigate_uri("zai"), "dev")
    assert creds["accessToken"] == "tok"
    assert creds["deviceId"] == "dev"
    assert creds["region"] == "intl"
    assert creds["uid"] == "u1"
    assert creds["name"] == "Alice"


def test_autoclaw_sms_helpers_and_login(monkeypatch):
    from app.clients import autoclaw_oauth

    assert autoclaw_oauth.normalize_phone("+86 138-0000-0000") == "13800000000"
    assert autoclaw_oauth.normalize_code("001234") == 1234
    with pytest.raises(Exception):
        autoclaw_oauth.normalize_phone("12345")

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "agent-login" in url
        assert not url.endswith("/")
        assert body["code"] == 1234      # 上游契约要求数字
        return {"code": 0, "data": {
            "access_token": "tok", "refresh_token": "rt"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.login_with_code("13800000000", "001234", "dev")
    assert creds["accessToken"] == "tok"
    assert creds["deviceId"] == "dev"
    assert creds["region"] == "cn"


def test_autoclaw_post_follows_307(monkeypatch):
    from app.clients import autoclaw_oauth
    seen = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        seen.append(url)
        if len(seen) == 1:
            return {"_status": 307, "_location": "/userapi/v1/agent-login"}
        return {"code": 0, "data": {"access_token": "tok", "refresh_token": "rt"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.login_with_code("13800000000", "001234", "dev")
    assert creds["accessToken"] == "tok"
    assert len(seen) == 2 and seen[1].endswith("/userapi/v1/agent-login")

# ---------------------------------------------------------------------------
# Token 刷新策略（AutoClaw 短寿命 / 失效标记不回写）
# ---------------------------------------------------------------------------
def test_autoclaw_uses_short_margin_and_hourly_rotation():
    now = int(time.time())
    # 24h 寿命、签发 2 小时：不临期，但已到每小时强制轮换点
    older = AutoClawClient({"accessToken": _jwt({
        "iat": now - 2 * 3600, "exp": now + 22 * 3600, "user_id": "u1"}),
        "refreshToken": "r1", "expiresAt": now + 22 * 3600})
    assert older.refresh_margin_seconds == 5 * 60
    assert older.needs_refresh() is False
    assert older.refresh_due() is True

    # 刚签发 1 分钟：既不临期也不该强制刷新
    fresh = AutoClawClient({"accessToken": _jwt({
        "iat": now - 60, "exp": now + 86340}), "refreshToken": "r1",
        "expiresAt": now + 86340})
    assert fresh.needs_refresh() is False
    assert fresh.refresh_due() is False

    # 只剩 100 秒：进入 5 分钟临期窗口
    expiring = AutoClawClient({"accessToken": _jwt({
        "iat": now - 86300, "exp": now + 100}), "refreshToken": "r1",
        "expiresAt": now + 100})
    assert expiring.needs_refresh() is True
    assert expiring.refresh_due() is True


def test_autoclaw_issued_at_survives_credential_roundtrip():
    now = int(time.time())
    client = AutoClawClient({"accessToken": _jwt({
        "iat": now - 30, "exp": now + 86370, "user_id": "u1"}),
        "refreshToken": "r1", "expiresAt": now + 86370})
    cred = client.to_cred()
    assert cred["issuedAt"] == now - 30
    again = AutoClawClient(cred)
    assert again._issued_at() == now - 30


def test_mark_refresh_rejected_does_not_persist_stale_credentials():
    from app.clients.base import BaseClient

    written = []

    class Dummy(BaseClient):
        def refresh(self):
            return False

    client = Dummy({"accessToken": "old", "refreshToken": "r1",
                    "expiresAt": time.time() - 1},
                   on_credentials_change=written.append)
    client.mark_refresh_rejected(True)
    assert written == []
    assert client.token_dead() is True


# ---------------------------------------------------------------------------
# 反代：新平台错误分类 / 出站 UA / AutoClaw auto 路由
# ---------------------------------------------------------------------------
def test_proxy_default_user_agent_is_undici():
    from app import config
    from app.services.proxy import http

    client = http.get_sync_client()
    try:
        assert config.UPSTREAM_USER_AGENT == "undici"
        assert client.headers.get("user-agent") == "undici"
    finally:
        http.close_sync_client()


def test_pool_classify_new_platform_codes():
    from app.services.proxy import pool

    # AutoClaw 6 位码：免费额度用完/付费墙 → 额度限制，不能判成登录失效
    assert pool.classify(
        403, '{"code":810000,"message":"GLM-5.3 免费额度已用完"}'
    ) == pool.ERR_PLAN_LIMIT
    assert pool.classify(
        403, '{"code":810001,"message":"forbidden"}'
    ) == pool.ERR_PLAN_LIMIT
    assert pool.classify(
        403, '{"code":410000,"message":"token expired"}'
    ) == pool.ERR_SESSION_DEAD
    # 小浣熊 HTTP 200 流内字符串码
    assert pool.classify(
        200,
        '{"error":{"code":"user_model_rate_limited",'
        '"message":"您的模型请求频率超限，请稍后重试","type":"rate_limit_error"}}'
    ) == pool.ERR_SOFT_RATE
    # OfficeAce 模型级错误 → 请求侧，不罚账号
    assert pool.classify(
        403, '{"error":{"code":"ModelArts.81009","message":"Invalid model."}}'
    ) == pool.ERR_CLIENT
    # OfficeAce 网关 Basic 失效 → 凭证问题
    assert pool.classify(
        401, '{"error_code":"APIG.1009","error_msg":"AppKey or AppSecret is invalid"}'
    ) == pool.ERR_SESSION_DEAD


def test_autoclaw_plan_limit_is_not_auth_expiry():
    payload = {"_status": 403, "code": 810000,
               "message": "GLM-5.3 免费额度已用完,开通连续包月会员继续使用"}
    assert credit_parse.is_plan_limit(payload) is True
    result = credit_parse.parse_autoclaw(payload)
    assert result["ok"] is False and result["expired"] is False
    assert "免费额度" in result["error"]

    # 410000 才是登录失效
    assert credit_parse.parse_autoclaw({"_status": 401})["expired"] is True


def test_quota_auth_error_excludes_autoclaw_plan_limit():
    from app.services import quota_service

    plan = {"_status": 403, "code": 810000}
    assert quota_service._is_auth_error(plan) is False
    assert quota_service._is_auth_error({"_status": 401, "code": 410000}) is True


def test_autoclaw_catalog_includes_auto_route():
    ids = [m["id"] for m in AutoClawClient({}).fetch_models()]
    assert ids[:3] == ["auto", "glm-5.3", "glm-5.3-flash"]
    assert resolve_route("auto") == ("zai_auto", "auto")
    assert resolve_route("Auto") == ("zai_auto", "auto")
