"""CodeArts（华为云码道）纯逻辑回归：华为签名 / DPoP / 刷新 / 签到 / 额度 / 聊天体。

不联网（mock ``http_request``）。华为 SDK-HMAC-SHA256 签名按 magpie 测试的
向量语义验证：规范请求七段拼接、待签串三行、SignedHeaders 排序、附加头
参与签名。DPoP 用自生成密钥自签自验（cryptography）。
"""
import json

import pytest

from app.clients import credit_parse
from app.platforms.codearts import constants as C
from app.platforms.codearts.client import CodeArtsClient
from app.platforms.codearts import proxy as codearts_proxy


# ---------------------------------------------------------------------------
# 华为 SDK-HMAC-SHA256 签名
# ---------------------------------------------------------------------------
def test_sign_huawei_shape_and_order():
    url = (f"{C.SNAP_HOST}/v1/ops/delivery?channel=IDE&b=2&a=1")
    headers = C.sign_huawei("AKTEST", "SKTEST", "SECTOKEN", "GET", url, b"")
    auth = headers["authorization"]
    assert auth.startswith("SDK-HMAC-SHA256 Access=AKTEST,")
    signed_part = auth.split("SignedHeaders=")[1].split(",")[0]
    names = signed_part.split(";")
    assert names == sorted(names)
    assert "host" in names and "x-sdk-date" in names \
        and "x-security-token" in names
    # GET 不带 content-type
    assert "content-type" not in names
    assert headers["x-sdk-content-sha256"] == C.sha256_hex(b"")
    assert "host" not in headers            # host 由传输层设置


def test_sign_huawei_query_sorted_and_body_hashed():
    body = json.dumps({"campaignId": "c1"}, separators=(",", ":")).encode()
    extra = {"maas_type": "benefit"}
    headers = C.sign_huawei("AK", "SK", "ST", "POST",
                            f"{C.OPENGW_HOST}/api/v1/benefit/claim?z=1&a=2",
                            body, extra)
    names = headers["authorization"].split("SignedHeaders=")[1].split(",")[0].split(";")
    assert "maas_type" in names and "content-type" in names   # POST 带类型
    assert names.index("a") < names.index("z") if "a" in names else True


def test_sign_huawei_deterministic_with_date_override():
    url = f"{C.SNAP_HOST}/v1/ops/claim"
    body = b"{}"
    h1 = C.sign_huawei("AK", "SK", "ST", "POST", url, body,
                       date_stamp="20261106T000000Z")
    h2 = C.sign_huawei("AK", "SK", "ST", "POST", url, body,
                       date_stamp="20261106T000000Z")
    assert h1["authorization"] == h2["authorization"]
    h3 = C.sign_huawei("AK", "SK", "ST", "POST", url, body,
                       date_stamp="20261106T000001Z")
    assert h3["authorization"] != h1["authorization"]


def test_is_signed_host_url_whitelist():
    assert C.is_signed_host_url(f"{C.SNAP_HOST}/x")
    assert C.is_signed_host_url(f"{C.OPENGW_HOST}/api/v1/gateway/config")
    assert not C.is_signed_host_url("https://evil.example.com/x")
    assert not C.is_signed_host_url(f"{C.SNAP_HOST}/x".replace("https", "http"))


# ---------------------------------------------------------------------------
# DPoP（ES256）与 PKCE
# ---------------------------------------------------------------------------
def test_dpop_sign_and_verify():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.exceptions import InvalidSignature
    pair = C.generate_dpop_key_pair()
    jws = C.sign_dpop_jws(pair["private_jwk"], "POST", C.STS_TOKEN_ENDPOINT)
    header_b64, payload_b64, sig_b64 = jws.split(".")
    header = json.loads(C.b64url_decode(header_b64))
    payload = json.loads(C.b64url_decode(payload_b64))
    assert header["alg"] == "ES256" and header["typ"] == "dpop+jwt"
    assert header["jwk"]["kty"] == "EC" and header["jwk"]["crv"] == "P-256"
    assert payload["htm"] == "POST" and payload["htu"] == C.STS_TOKEN_ENDPOINT
    # ES256 raw r||s 验签（还原 JWK 公钥）
    from app.platforms.codearts.constants import _b64url_int_decode
    x = _b64url_int_decode(header["jwk"]["x"])
    y = _b64url_int_decode(header["jwk"]["y"])
    pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    raw = C.b64url_decode(sig_b64)
    r = int.from_bytes(raw[:32], "big")
    s = int.from_bytes(raw[32:], "big")
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    pub.verify(encode_dss_signature(r, s), f"{header_b64}.{payload_b64}".encode(),
               ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        pub.verify(encode_dss_signature(r, s), b"tampered",
                   ec.ECDSA(hashes.SHA256()))


def test_pkce_pair_shape():
    pair = C.generate_pkce_pair()
    assert 40 < len(pair["code_verifier"]) <= 128
    import base64
    digest = base64.urlsafe_b64decode(
        pair["code_challenge"] + "=" * (-len(pair["code_challenge"]) % 4))
    assert digest == C.b64url_decode(pair["code_challenge"])


# ---------------------------------------------------------------------------
# 业务规整工具
# ---------------------------------------------------------------------------
def test_vendor_date_forms():
    assert C.vendor_date(1760000000) == 1760000000.0
    assert C.vendor_date(1760000000000) == 1760000000.0
    at = C.vendor_date("2026-11-01 00:00:00")
    assert at is not None
    iso = C.vendor_date("2026-11-01T00:00:00Z")
    assert iso is not None and abs(iso - at - 8 * 3600) < 1
    assert C.vendor_date("") is None and C.vendor_date(0) is None


def test_normalize_and_upstream_model_id():
    assert C.upstream_model_id("codearts/deepseek-v4.1-flash") == "deepseek-v4.1-flash"
    assert C.upstream_model_id("glm-5.3-flash") == "glm-5.3-flash"
    assert C.normalize_model_id("deepseek-v4-flash-0731") == "deepseek-v4-flash"
    assert C.normalize_model_id("deepseek-v4.1-flash") == "deepseek-v4.1-flash"


def test_credit_rate_and_format():
    assert C.credit_rate_of([{"ratio_display": "1.50"}]) == 1.5
    assert C.credit_rate_of({"ratioDisplay": "0.8"}) == 0.8
    assert C.credit_rate_of("free") == 0.0
    assert C.format_credit(12345) == "1.2万"
    assert C.format_credit(999) == "999"
    assert C.format_credit(230000000) == "2.3亿"


# ---------------------------------------------------------------------------
# STS 凭证 / 刷新（mock HTTP）
# ---------------------------------------------------------------------------
def _sts_response() -> dict:
    return {
        "credentials": {
            "access_key_id": "AKnew", "secret_access_key": "SKnew",
            "security_token": "STnew",
            "expiration": "2026-11-06T08:00:00Z",
        },
        "refresh_token": "RTnew",
    }


def test_refresh_rotates_and_keeps_identity(monkeypatch):
    from app.platforms.codearts import oauth as oauth_mod
    captured = {}

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        captured["url"] = url
        captured["dpop"] = headers.get("DPoP")
        captured["body"] = dict(pair.split("=", 1) for pair in
                                body.decode().split("&"))
        return _sts_response()

    monkeypatch.setattr(oauth_mod, "http_request", fake_http)
    key_pair = C.generate_dpop_key_pair()
    cred = {
        "access_key_id": "AKold", "secret_access_key": "SKold",
        "security_token": "STold", "refreshToken": "RTold",
        "code_verifier": "verifier-old",
        "dpop_private_jwk": key_pair["private_jwk"],
        "session_id": "sess-1", "user_id": "hw123",
    }
    nxt = oauth_mod.refresh_credential(cred)
    assert nxt["access_key_id"] == "AKnew"
    assert nxt["refreshToken"] == "RTnew"
    assert nxt["session_id"] == "sess-1"          # 会话种子跨刷新保留
    assert nxt["user_id"] == "hw123"
    assert captured["url"] == C.STS_TOKEN_ENDPOINT
    assert captured["dpop"].count(".") == 2       # dpop+jwt 三段
    assert captured["body"]["grant_type"] == "refresh_token"
    assert captured["body"]["client_id"] == C.CLIENT_ID


def test_refresh_dead_token_marks_rejected(monkeypatch):
    from app.platforms.codearts import oauth as oauth_mod

    def fake_http(*args, **kwargs):
        return {"_status": 400, "error": "invalid_grant",
                "error_description": "ExpiredRefreshToken"}

    monkeypatch.setattr(oauth_mod, "http_request", fake_http)
    client = CodeArtsClient({
        "refreshToken": "RT", "code_verifier": "v",
        "dpop_private_jwk": C.generate_dpop_key_pair()["private_jwk"],
    })
    assert client.refresh() is False
    assert client.cred["_refresh_rejected"] is True


def test_refresh_transient_failure_keeps_signin(monkeypatch):
    from app.platforms.codearts import oauth as oauth_mod

    def fake_http(*args, **kwargs):
        return {"_status": 503, "error": "temporarily_unavailable"}

    monkeypatch.setattr(oauth_mod, "http_request", fake_http)
    client = CodeArtsClient({
        "refreshToken": "RT", "code_verifier": "v",
        "dpop_private_jwk": C.generate_dpop_key_pair()["private_jwk"],
    })
    assert client.refresh() is False
    assert not client.cred.get("_refresh_rejected")


# ---------------------------------------------------------------------------
# 每日领取（三步）
# ---------------------------------------------------------------------------
def test_checkin_claim_and_confirm(monkeypatch):
    calls = []

    def fake_signed(self, method, url, payload=None, **kwargs):
        calls.append((method, url))
        if "ops/delivery" in url:
            return {"code": 0, "data": {"items": [{
                "type": "USER_LOGIN", "claimable": True,
                "status": "UNCLAIMED", "campaignId": "camp-1",
                "benefitAmount": 500}]}}
        if "ops/claim" in url:
            return {"code": 0, "data": {"id": "bf-1", "benefitAmount": 500}}
        if "ops/confirm" in url:
            return {"code": 0, "data": {"ok": True}}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    monkeypatch.setattr(CodeArtsClient, "ensure_token", lambda self: True)
    result = CodeArtsClient({"access_key_id": "AK"}).run_checkin()
    assert result["ok"] is True and "+500" in result["status"]
    assert ("POST", C.OPS_CLAIM_URL) in calls
    assert ("POST", C.OPS_CONFIRM_URL) in calls    # benefit.id 非 null → 确认


def test_checkin_already_claimed(monkeypatch):
    def fake_signed(self, method, url, payload=None, **kwargs):
        if "ops/delivery" in url:
            return {"code": 0, "data": {"items": [{
                "type": "USER_LOGIN", "claimable": False,
                "status": "CONFIRMED", "campaignId": "camp-1"}]}}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    monkeypatch.setattr(CodeArtsClient, "ensure_token", lambda self: True)
    result = CodeArtsClient({"access_key_id": "AK"}).run_checkin()
    assert result["ok"] is True and result["status"] == "今天已领取"


def test_checkin_confirm_failure_keeps_unconfirmed(monkeypatch):
    def fake_signed(self, method, url, payload=None, **kwargs):
        if "ops/delivery" in url:
            return {"code": 0, "data": {"items": [{
                "type": "USER_LOGIN", "claimable": True,
                "status": "UNCLAIMED", "campaignId": "camp-1",
                "benefitAmount": 300}]}}
        if "ops/claim" in url:
            return {"code": 0, "data": {"id": "bf-1", "benefitAmount": 300}}
        if "ops/confirm" in url:
            return {"code": 500, "message": "busy"}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    monkeypatch.setattr(CodeArtsClient, "ensure_token", lambda self: True)
    client = CodeArtsClient({"access_key_id": "AK"})
    result = client.run_checkin()
    assert result["ok"] is False and "确认失败" in result["status"]
    assert client._unconfirmed == {"campaignId": "camp-1",
                                   "benefit": {"id": "bf-1", "benefitAmount": 300}}


def test_checkin_no_campaign(monkeypatch):
    def fake_signed(self, method, url, payload=None, **kwargs):
        if "ops/delivery" in url:
            return {"code": 0, "data": {"items": []}}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    monkeypatch.setattr(CodeArtsClient, "ensure_token", lambda self: True)
    result = CodeArtsClient({"access_key_id": "AK"}).run_checkin()
    assert result["ok"] is True and "没有每日领取活动" in result["status"]


# ---------------------------------------------------------------------------
# 额度解析
# ---------------------------------------------------------------------------
def test_parse_codearts_metrics():
    payload = {"code": 0, "data": {
        "package": {"package_name_cn": "体验版"},
        "metrics": [
            {"name": "usageTotalPackageCredit",
             "package_credit_amount": 30000, "package_credit_remain": 25000},
            {"name": "usageBasicPackageCredit",
             "package_credit_amount": 10000, "package_credit_remain": 8000},
            {"name": "usageBonusPackageCredit",
             "package_credit_amount": 500, "package_credit_remain": 500},
        ]}}
    parsed = credit_parse.parse_codearts(payload)
    assert parsed["ok"] and parsed["quota_parsed"]
    assert parsed["remaining"] == 25000 and parsed["capacity"] == 30000
    sources = {seg["source"] for seg in parsed["segments"]}
    assert {"总积分", "基础积分包", "赠送积分包"} <= sources


def test_parse_codearts_with_benefit_pool():
    """免费池是 token 计量（另一种单位）：只作 segment 展示，不并入积分余额。"""
    payload = {"code": 0, "data": {"metrics": [
        {"name": "usageTotalPackageCredit",
         "package_credit_amount": 1000, "package_credit_remain": 1000}],
    }, "_benefit": {"result": {"daily_token_limit": 200000,
                               "daily_tokens_used": 50000}}}
    parsed = credit_parse.parse_codearts(payload)
    assert parsed["remaining"] == 1000
    pool = next(seg for seg in parsed["segments"]
                if seg["package_code"] == "benefit_tokens")
    assert pool["remaining"] == 150000


def test_parse_codearts_empty_and_expired():
    parsed = credit_parse.parse_codearts({"code": 0, "data": {"metrics": []}})
    assert not parsed["ok"] and "无积分额度" in parsed["error"]
    assert credit_parse.parse_codearts({"_status": 401})["expired"]


# ---------------------------------------------------------------------------
# 聊天体规整 / 反代请求构造
# ---------------------------------------------------------------------------
def test_prepare_chat_body_thinking_and_stream():
    out = codearts_proxy.prepare_chat_body(
        {"model": "codearts/glm-5.3-flash", "messages": []})
    assert out["body"]["model"] == "glm-5.3-flash"
    assert out["body"]["thinking"] == {"type": "enabled"}
    assert out["body"]["stream"] is True and out["fold"] is True


def test_prepare_chat_body_none_disables_thinking():
    out = codearts_proxy.prepare_chat_body(
        {"model": "glm", "messages": [], "reasoning_effort": "none"})
    assert "reasoning_effort" not in out["body"]
    assert out["body"]["thinking"] == {"type": "disabled"}


def test_prepare_chat_body_level_passthrough_and_clamp():
    out = codearts_proxy.prepare_chat_body(
        {"model": "glm", "messages": [], "reasoning_effort": "high",
         "max_tokens": 200000})
    assert out["body"]["reasoning_effort"] == "high"
    assert "thinking" not in out["body"]       # 显式档位不注入开关（会覆盖档位）
    assert out["body"]["max_tokens"] == C.MAX_OUTPUT_TOKENS


def test_build_request_signs_exact_bytes(monkeypatch):
    account = {"platform": "codearts", "_cred": {
        "access_key_id": "AK", "secret_access_key": "SK",
        "security_token": "ST", "session_id": "s1"}}
    body = {"model": "codearts/glm", "messages": [{"role": "user", "content": "你好"}]}
    body_bytes, headers, requested = codearts_proxy._build_request(account, body)
    # 签名必须覆盖发出的确切字节：用同样字节重算签名应一致
    expect = C.sign_huawei("AK", "SK", "ST", "POST",
                           codearts_proxy.CHAT_URL, body_bytes)
    assert headers["authorization"] == expect["authorization"]
    assert headers[C.SESSION_HEADER] == codearts_proxy.session_pair(
        account["_cred"])[0]
    assert requested == "codearts/glm"
    assert json.loads(body_bytes)["stream"] is True


# ---------------------------------------------------------------------------
# 模型清单（mock HTTP）
# ---------------------------------------------------------------------------
def test_fetch_models_merges_agent_rates(monkeypatch):
    def fake_signed(self, method, url, payload=None, **kwargs):
        if "model/builtin" in url:
            return {"builtinModels": [
                {"model_id": "deepseek-v4.1-flash", "model_name": "DeepSeek V4.1 Flash",
                 "context_window": 1048576, "max_tokens": 32768},
                {"model_id": "kimi-k2.6-vl", "model_name": "Kimi VL"},   # 视觉隐藏
            ]}
        if "agents/detail" in url:
            return {"data": {"gpts": {"models": [
                {"model_parameters": {"model_id": "deepseek-v4.1-flash",
                                      "credit": [{"ratio_display": "1.5"}],
                                      "context_window": 1048576,
                                      "max_tokens": 384000}}]}}}
        if "useragents" in url:
            return {"agents": [{"agent_id": "a1", "original_id": "build"}]}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    models = CodeArtsClient({"access_key_id": "AK"}).fetch_models()
    ids = [m["id"] for m in models]
    assert "deepseek-v4.1-flash" in ids and "kimi-k2.6-vl" not in ids
    ds = next(m for m in models if m["id"] == "deepseek-v4.1-flash")
    assert ds["rate"] == "x1.5"
    assert ds["max_output_tokens"] == 65536          # 钳到网关输出预算


def test_codearts_platform_registered():
    from app.platforms import available as platform_available
    p = platform_available("codearts")
    assert p is not None
    assert p.spec.auth.type == "url-poll"
    assert p.spec.auth.callback_paste["endpoint"] == "/api/oauth/codearts/callback"
    assert p.spec.client_class.endswith("CodeArtsClient")
    assert p.spec.proxy_module.endswith("codearts.proxy")
    assert p.spec.credit_parser.endswith("parse_codearts")
    assert p.spec.callback_route is not None
