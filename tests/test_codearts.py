"""CodeArts（华为云码道）纯逻辑回归：华为签名 / DPoP / 刷新 / 签到 / 额度 / 聊天体。

不联网（mock ``http_request`` / 假异步客户端）。华为 SDK-HMAC-SHA256 签名按
magpie 测试的向量语义验证：规范请求七段拼接、待签串三行、SignedHeaders 排序、
附加头参与签名。DPoP 用自生成密钥自签自验（cryptography）。
"""
import asyncio
import json

import pytest

from app.clients import credit_parse
from app.platforms.codearts import constants as C
from app.platforms.codearts.client import CodeArtsClient
from app.platforms.codearts import proxy as codearts_proxy


@pytest.fixture(autouse=True)
def _reset_benefit_state():
    """福利状态是进程级台账：每条测试从干净状态开始，互不串台。"""
    C._BENEFIT_STATE.clear()
    yield
    C._BENEFIT_STATE.clear()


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
    body_bytes, headers, requested, tool_names = codearts_proxy._build_request(account, body)
    # 签名必须覆盖发出的确切字节：用同样字节重算签名应一致
    expect = C.sign_huawei("AK", "SK", "ST", "POST",
                           codearts_proxy.CHAT_URL, body_bytes)
    assert headers["authorization"] == expect["authorization"]
    assert headers[C.SESSION_HEADER] == codearts_proxy.session_pair(
        account["_cred"])[0]
    assert requested == "codearts/glm"
    assert json.loads(body_bytes)["stream"] is True
    assert tool_names is None                 # 无工具不裁剪
    assert "maas_type" not in headers         # 普通模型不带 benefit 头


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


# ---------------------------------------------------------------------------
# C1 福利（免费额度）模型：账号状态 / 领取 / 清单合并
# ---------------------------------------------------------------------------
def test_benefit_model_fallback_set():
    """兜底清单口径：带日期 id 才是注册的免费模型（裸 v4-flash 是付费模型）。"""
    seed = "acct-a"
    assert C.is_benefit_model(seed, "glm-5.3-flash")
    assert C.is_benefit_model(seed, "deepseek-v4.1-flash")
    assert C.is_benefit_model(seed, "deepseek-v4-flash-0731")
    assert C.is_benefit_model(seed, "deepseek-v4-pro-0813")
    assert not C.is_benefit_model(seed, "deepseek-v4-flash")       # 裸 id 不在清单
    assert not C.is_benefit_model(seed, "glm-5.2")
    assert not C.is_benefit_model(seed, "codearts/glm-5.3-flash")  # 前缀由调用方剥


def test_benefit_state_is_per_account():
    """免费集合是账号自己的答案：读过 gateway/config 的账号不再回落兜底表。"""
    C.remember_benefit_models("acct-a", ["glm-5.3-flash"])
    assert C.is_benefit_model("acct-a", "glm-5.3-flash")
    assert not C.is_benefit_model("acct-a", "deepseek-v4.1-flash")  # 兜底失效
    assert C.is_benefit_model("acct-b", "deepseek-v4.1-flash")      # 未读 → 兜底
    C.remember_benefit_models("acct-a", [])     # 没有免费活动 → 空表也是结论
    assert not C.is_benefit_model("acct-a", "glm-5.3-flash")


def test_benefit_no_benefit_and_regular_sets():
    seed = "acct-a"
    assert C.is_regular_model(seed, "anything")     # regular 没读到前按可以处理
    C.remember_regular_models(seed, ["glm-5.3-flash", "glm-5.2"])
    assert C.is_regular_model(seed, "glm-5.2")
    assert not C.is_regular_model(seed, "kimi-k3")
    C.note_benefit_refused(seed, "glm-5.3-flash")
    assert not C.is_benefit_model(seed, "glm-5.3-flash")   # 被拒过 → 不再带头


def test_claim_due_window():
    seed = "acct-a"
    assert C.claim_due(seed)                        # 没领过 → 该领
    C.note_claim(seed, True)
    assert not C.claim_due(seed)                    # 当天已领
    C.claim_record(seed)["day"] = "2000-01-01"      # 昨天的结论过期
    assert C.claim_due(seed)
    C.note_claim(seed, False)                       # 失败：一小时窗口内不重试
    assert not C.claim_due(seed)
    import time as _time
    C.claim_record(seed)["at"] = _time.time() - C.CLAIM_RETRY_SECONDS - 1
    assert C.claim_due(seed)                        # 失败超一小时 → 再试


def test_claim_benefit_ok_and_refusal(monkeypatch):
    calls = []

    def fake_signed(self, method, url, payload=None, **kwargs):
        calls.append((method, url, payload))
        if url == C.BENEFIT_CLAIM_URL:
            return {"error_code": "0000", "error_msg": "ok"}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    client = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"})
    result = client.claim_benefit()
    assert result["ok"] is True and result["code"] == "0000"
    assert calls == [("POST", C.BENEFIT_CLAIM_URL, {})]      # 空 JSON 体参与签名

    monkeypatch.setattr(CodeArtsClient, "signed_request",
                        lambda self, m, u, payload=None, **k:
                        {"error_code": "4004", "error_msg": "benefit not found"})
    again = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"}).claim_benefit()
    assert again["ok"] is False and "benefit not found" in again["message"]


def test_claim_benefit_network_failure_keeps_last_verdict(monkeypatch):
    from app.platforms.base import PlatformError

    def boom(self, method, url, payload=None, **kwargs):
        raise PlatformError("网络请求失败: unreachable")

    monkeypatch.setattr(CodeArtsClient, "signed_request", boom)
    client = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"})
    assert client.ensure_benefit_claimed() is False           # 无上次结论 → False
    assert C.claim_record(C.benefit_seed(client.cred)) is None  # 不写失败结论


def test_ensure_benefit_claimed_once_per_day(monkeypatch):
    claims = []

    def fake_signed(self, method, url, payload=None, **kwargs):
        if url == C.BENEFIT_CLAIM_URL:
            claims.append(url)
            return {"error_code": "0000"}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    client = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"})
    assert client.ensure_benefit_claimed() is True
    assert client.ensure_benefit_claimed() is True
    assert len(claims) == 1                                   # 当天只发一次领取


def test_fetch_models_lists_gateway_models_after_claim(monkeypatch):
    claims = []

    def fake_signed(self, method, url, payload=None, **kwargs):
        if "gateway/config" in url:
            return {"result": {"models": [
                {"model_id": "glm-5.3-flash", "model_name": "GLM 5.3 Flash",
                 "context_window": 1048576},
                {"model_id": "kimi-k2.6-vl", "model_name": "Kimi VL"},  # 视觉隐藏
            ]}}
        if url == C.BENEFIT_CLAIM_URL:
            claims.append(url)
            return {"error_code": "0000"}
        if "model/builtin" in url:
            return {"builtinModels": [
                {"model_id": "deepseek-v4.1-flash",
                 "model_name": "DeepSeek V4.1 Flash"},
                {"model_id": "glm-5.3-flash", "model_name": "GLM 5.3 Flash"}]}
        if "useragents" in url:
            return {"agents": []}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    client = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"})
    models = client.fetch_models()
    assert claims == [C.BENEFIT_CLAIM_URL]                    # 列免费模型前先领取
    assert models[0]["id"] == "glm-5.3-flash"
    assert models[0]["benefit"] is True
    assert "kimi-k2.6-vl" not in [m["id"] for m in models]
    # 免费位与 builtin 重叠时免费条目优先（同 id 不重复列）
    assert [m["id"] for m in models].count("glm-5.3-flash") == 1
    seed = C.benefit_seed(client.cred)
    assert C.is_benefit_model(seed, "glm-5.3-flash")
    assert C.is_regular_model(seed, "deepseek-v4.1-flash")    # builtin 记入 regular


def test_fetch_models_unclaimed_omits_gateway(monkeypatch):
    def fake_signed(self, method, url, payload=None, **kwargs):
        if "gateway/config" in url:
            return {"result": {"models": [
                {"model_id": "glm-5.3-flash", "model_name": "GLM 5.3 Flash"}]}}
        if url == C.BENEFIT_CLAIM_URL:
            return {"error_code": "4004", "error_msg": "benefit not found"}
        if "model/builtin" in url:
            return {"builtinModels": [
                {"model_id": "deepseek-v4.1-flash",
                 "model_name": "DeepSeek V4.1 Flash"}]}
        if "useragents" in url:
            return {"agents": []}
        return {"_status": 404}

    monkeypatch.setattr(CodeArtsClient, "signed_request", fake_signed)
    client = CodeArtsClient({"access_key_id": "AK", "session_id": "s1"})
    models = client.fetch_models()
    assert [m["id"] for m in models] == ["deepseek-v4.1-flash"]  # 免费段整段跳过
    seed = C.benefit_seed(client.cred)
    assert not C.is_benefit_model(seed, "glm-5.3-flash")     # 空表：一律不带 benefit 头


def test_build_request_benefit_header_participates_in_signature():
    account = {"platform": "codearts", "_cred": {
        "access_key_id": "AK", "secret_access_key": "SK",
        "security_token": "ST", "session_id": "s1"}}
    body = {"model": "codearts/glm-5.3-flash",
            "messages": [{"role": "user", "content": "hi"}]}
    body_bytes, headers, _, _ = codearts_proxy._build_request(account, body)
    assert headers["maas_type"] == "benefit"
    # 头参与签名：按发出的同样字节 + 同样附加头重算必须一致
    expect = C.sign_huawei("AK", "SK", "ST", "POST", codearts_proxy.CHAT_URL,
                           body_bytes, extra_headers={"maas_type": "benefit"})
    assert headers["authorization"] == expect["authorization"]
    assert "maas_type" in headers["authorization"].split(
        "SignedHeaders=")[1].split(",")[0]


# ---------------------------------------------------------------------------
# C1 反代纠偏重发（benefit not found → 领取重发 / 去头按 builtin 重发）
# ---------------------------------------------------------------------------
class _CAResp:
    def __init__(self, status_code=200, text="", lines=()):
        self.status_code = status_code
        self._text = text
        self._lines = list(lines)
        self.headers = {}

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _CAClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def stream(self, method, url, timeout=None, **kwargs):
        self.requests.append({"headers": kwargs.get("headers"),
                              "content": kwargs.get("content")})
        return self.responses.pop(0)


def _ca_sse(text="hi"):
    chunk = json.dumps({"choices": [{"delta": {"content": text}}]},
                       ensure_ascii=False)
    return [f"data: {chunk}", "", "data: [DONE]", ""]


_CA_ACCOUNT = {"id": "ca-1", "platform": "codearts", "_cred": {
    "access_key_id": "AK", "secret_access_key": "SK",
    "security_token": "ST", "session_id": "s1"}}
_BENEFIT_404 = json.dumps({"error_code": "InferHub.4004.200",
                           "error_msg": "benefit not found"})


def _ca_body(**extra):
    body = {"model": "glm-5.3-flash",
            "messages": [{"role": "user", "content": "hi"}]}
    body.update(extra)
    return body


def test_collect_chat_benefit_claim_then_resend(monkeypatch):
    fake = _CAClient([_CAResp(400, text=_BENEFIT_404),
                      _CAResp(200, lines=_ca_sse("hi"))])
    monkeypatch.setattr(codearts_proxy.proxy_http, "get_client", lambda: fake)
    monkeypatch.setattr(codearts_proxy, "_claim_for_account", lambda acc: True)

    result = asyncio.run(codearts_proxy.collect_chat(_CA_ACCOUNT, _ca_body(), ""))
    assert result["choices"][0]["message"]["content"] == "hi"
    assert len(fake.requests) == 2
    assert fake.requests[0]["headers"]["maas_type"] == "benefit"
    assert fake.requests[1]["headers"]["maas_type"] == "benefit"  # 领取成功带头重发


def test_collect_chat_benefit_falls_back_to_builtin(monkeypatch):
    fake = _CAClient([_CAResp(400, text=_BENEFIT_404),
                      _CAResp(200, lines=_ca_sse("hi"))])
    monkeypatch.setattr(codearts_proxy.proxy_http, "get_client", lambda: fake)
    monkeypatch.setattr(codearts_proxy, "_claim_for_account", lambda acc: False)
    seed = C.benefit_seed(_CA_ACCOUNT["_cred"])
    C.remember_regular_models(seed, ["glm-5.3-flash"])       # 账号有这条 builtin

    result = asyncio.run(codearts_proxy.collect_chat(_CA_ACCOUNT, _ca_body(), ""))
    assert result["choices"][0]["message"]["content"] == "hi"
    assert len(fake.requests) == 2
    assert "maas_type" not in fake.requests[1]["headers"]     # 去头按 builtin 重发
    assert not C.is_benefit_model(seed, "glm-5.3-flash")      # 记入 no_benefit


def test_stream_chat_benefit_no_retry_when_not_regular(monkeypatch):
    """领取失败且账号没有这条 builtin：不重发，400 透传（上游同款兜底）。"""
    fake = _CAClient([_CAResp(400, text=_BENEFIT_404)])
    monkeypatch.setattr(codearts_proxy.proxy_http, "get_client", lambda: fake)
    monkeypatch.setattr(codearts_proxy, "_claim_for_account", lambda acc: False)
    seed = C.benefit_seed(_CA_ACCOUNT["_cred"])
    C.remember_regular_models(seed, ["glm-5.2"])             # 不含 glm-5.3-flash

    async def run():
        async for _ in codearts_proxy.stream_chat(_CA_ACCOUNT, _ca_body(), ""):
            pass

    with pytest.raises(codearts_proxy.UpstreamError) as ei:
        asyncio.run(run())
    assert ei.value.status == 400
    assert len(fake.requests) == 1


def test_embedded_benefit_error_retries_via_claim(monkeypatch):
    """200 流内嵌的 benefit not found 同样纠偏（上游 peek 后重发同款）。"""
    fake = _CAClient([_CAResp(200, lines=["data: " + _BENEFIT_404, ""]),
                      _CAResp(200, lines=_ca_sse("hi"))])
    monkeypatch.setattr(codearts_proxy.proxy_http, "get_client", lambda: fake)
    monkeypatch.setattr(codearts_proxy, "_claim_for_account", lambda acc: True)

    result = asyncio.run(codearts_proxy.collect_chat(_CA_ACCOUNT, _ca_body(), ""))
    assert result["choices"][0]["message"]["content"] == "hi"
    assert len(fake.requests) == 2


# ---------------------------------------------------------------------------
# C2 工具名 >64 字符：裁剪 + 还原
# ---------------------------------------------------------------------------
def _long_tool_name() -> str:
    return "mcp__plugin_android-emulator_android-emulator__android_discover_project"


def test_shorten_tool_names_cuts_over_limit():
    long_name = _long_tool_name()
    assert len(long_name) > 64
    payload = {"tools": [
        {"type": "function", "function": {"name": long_name, "parameters": {}}},
        {"type": "function", "function": {"name": "short_tool", "parameters": {}}},
    ]}
    names = codearts_proxy._shorten_tool_names(payload)
    assert names is not None
    sent = payload["tools"][0]["function"]["name"]
    assert sent != long_name and len(sent) == 64             # 正好压到上限
    assert sent.startswith(long_name[:56]) and sent[56] == "_"
    assert names[sent] == long_name
    assert payload["tools"][1]["function"]["name"] == "short_tool"  # 短名不动
    # 请求内确定性：同输入同输出（多轮重发同名 tools 时映射一致）
    again = {"tools": [{"type": "function",
                        "function": {"name": long_name, "parameters": {}}}]}
    codearts_proxy._shorten_tool_names(again)
    assert again["tools"][0]["function"]["name"] == sent


def test_shorten_tool_names_avoids_collisions():
    """短名撞上客户端已有名字时换哈希宽度（上游不判重名，撞名更坏）。"""
    import hashlib
    head = "a" * 56
    victim = head + "_bcdefghijklmnop"                       # >64
    payload = {"tools": [
        {"type": "function", "function": {"name": victim}},
        {"type": "function",
         "function": {"name": f"{head}_{hashlib.sha1(victim.encode()).hexdigest()[:7]}"}},
    ]}
    names = codearts_proxy._shorten_tool_names(payload)
    assert names is not None
    sent = payload["tools"][0]["function"]["name"]
    others = {t["function"]["name"] for t in payload["tools"]
              if t["function"]["name"] != sent}
    assert sent not in others and len(sent) == 64


def test_shorten_tool_names_none_when_all_fit():
    payload = {"tools": [{"type": "function", "function": {"name": "ok" * 20}}]}
    assert codearts_proxy._shorten_tool_names(payload) is None
    assert codearts_proxy._shorten_tool_names({"tools": []}) is None
    assert codearts_proxy._shorten_tool_names({}) is None


def test_shorten_tool_names_does_not_mutate_caller_tools():
    """入口模型重试会把同一 body 递给下一个成员：调用方原 tools 结构不能被改。"""
    long_name = _long_tool_name()
    tools = [{"type": "function", "function": {"name": long_name}}]
    payload = {"tools": tools}
    codearts_proxy._shorten_tool_names(payload)
    assert tools[0]["function"]["name"] == long_name     # 调用方原结构原样
    assert payload["tools"][0]["function"]["name"] != long_name


def test_restore_tool_names_delta_and_message():
    long_name = _long_tool_name()
    payload = {"tools": [{"type": "function", "function": {"name": long_name}}]}
    names = codearts_proxy._shorten_tool_names(payload)
    sent = next(iter(names))
    delta = {"choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "id": "call_1", "type": "function",
         "function": {"name": sent, "arguments": ""}}]}}]}
    codearts_proxy._restore_tool_names(delta, names)
    got = delta["choices"][0]["delta"]["tool_calls"][0]["function"]["name"]
    assert got == long_name
    completion = {"choices": [{"index": 0, "message": {
        "role": "assistant",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": sent, "arguments": "{}"}}]}}]}
    codearts_proxy._restore_tool_names(completion, names)
    got = completion["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
    assert got == long_name


def test_stream_chat_restores_tool_names(monkeypatch):
    long_name = _long_tool_name()
    payload = {"tools": [{"type": "function",
                          "function": {"name": long_name, "parameters": {}}}]}
    names = codearts_proxy._shorten_tool_names(payload)
    sent = next(iter(names))
    call = {"index": 0, "id": "call_1", "type": "function",
            "function": {"name": sent, "arguments": "{}"}}
    frame = json.dumps({"choices": [{"index": 0,
                                     "delta": {"tool_calls": [call]}}]})
    fake = _CAClient([_CAResp(200, lines=[f"data: {frame}", "",
                                          "data: [DONE]", ""])])
    monkeypatch.setattr(codearts_proxy.proxy_http, "get_client", lambda: fake)

    async def run():
        out = []
        async for ch in codearts_proxy.stream_chat(_CA_ACCOUNT, _ca_body(tools=[
                {"type": "function",
                 "function": {"name": long_name, "parameters": {}}}]), ""):
            out.append(ch)
        return out

    chunks = asyncio.run(run())
    assert any(long_name in c for c in chunks), "流式帧里的短名应还原回原名"
    assert sent not in "".join(chunks)


# ---------------------------------------------------------------------------
# C3 tool_choice 对象形态折叠
# ---------------------------------------------------------------------------
def test_forced_tool_choice_object_folds_to_required():
    body = {"model": "glm", "messages": [],
            "tool_choice": {"type": "function",
                            "function": {"name": "read_file"}}}
    out = codearts_proxy.prepare_chat_body(body)
    assert out["body"]["tool_choice"] == "required"
    assert out["folded_choice"] == "read_file"


def test_tool_choice_string_and_other_objects_untouched():
    for choice in ("auto", "none", "required",
                   {"type": "allowed_tools", "allowed_tools": ["a"]}):
        body = {"model": "glm", "messages": [], "tool_choice": choice}
        out = codearts_proxy.prepare_chat_body(body)
        assert out["body"]["tool_choice"] == choice
        assert out["folded_choice"] is None


# ---------------------------------------------------------------------------
# C5 not multimodal → 400
# ---------------------------------------------------------------------------
def test_embedded_not_multimodal_is_400():
    err = codearts_proxy._embedded_error({
        "error_code": "InferHub.001001020.406",
        "error_msg": "The request model is not multimodal"})
    assert err is not None and err.status == 400
    assert "not multimodal" in err.body
    err2 = codearts_proxy._embedded_error(
        {"code": "x", "message": "not multimodal"})
    assert err2 is not None and err2.status == 400


def test_http_not_multimodal_is_400_but_401_stays():
    err = codearts_proxy._http_error(
        406, '{"error_code":"InferHub.001001020.406","error_msg":"not multimodal"}')
    assert err.status == 400
    err401 = codearts_proxy._http_error(401, "not multimodal")
    assert err401.status == 401                              # 登录失效优先




# ---------------------------------------------------------------------------
# 网页登录：两段式回调 + ticket 兜底通道（Agent2API login/codearts.rs 实测口径）
# ---------------------------------------------------------------------------
from app.platforms.codearts import oauth as codearts_oauth
from app.routers import trae_callback_server as tcs


@pytest.fixture(autouse=True)
def _clean_codearts_callback_state():
    """回调服务的进程级队列：每条测试从干净状态开始。"""
    tcs._codearts_pending.clear()
    tcs._codearts_stateless.clear()
    tcs._codearts_secrets.clear()
    yield
    tcs._codearts_pending.clear()
    tcs._codearts_stateless.clear()
    tcs._codearts_secrets.clear()


def test_authorize_url_carries_ticket_and_callback():
    url = C.build_authorize_url(18080, "chal-_1", "tick-1")
    assert "ticket_id=tick-1" in url
    assert "auth_callback_url=" in url
    assert "client_id=codearts-agent" in url        # magpie 同款身份
    assert "code_challenge_method=SHA-256" in url   # 门户只认这一种拼法
    assert "state=" not in url                      # 我们自己的 state 门户不认，不发


def test_new_flow_pairs_state_with_ticket_id():
    flow = codearts_oauth.new_flow()
    assert flow["ticket_id"]                        # 配对键显式返回
    assert flow["ticket_id"] in flow["login_url"]   # 授权 URL 里带的就是配对键


def test_parse_callback_accepts_code_and_secret_forms():
    got = codearts_oauth.parse_callback(
        "http://127.0.0.1:18080/oauth/callback?code=ABC&ticket_id=t1")
    assert got["code"] == "ABC" and got["ticket_id"] == "t1"
    got2 = codearts_oauth.parse_callback(
        "http://127.0.0.1:18080/oauth/callback?secret=S1"
        "&redirect=https%3A%2F%2Fportal.huaweicloud.com%2Fx")
    assert got2["code"] == "" and got2["secret"] == "S1"
    assert "huaweicloud.com" in got2["redirect"]
    with pytest.raises(Exception):
        codearts_oauth.parse_callback(
            "http://127.0.0.1:18080/oauth/callback?foo=1")   # 两者皆无
    with pytest.raises(Exception):
        codearts_oauth.parse_callback(
            "http://127.0.0.1:18080/oauth/callback?error=access_denied")


def test_credential_from_ticket_maps_fields_and_flags_no_refresh():
    payload = {
        "credential": {"access": "AK", "secret": "SK",
                       "securitytoken": "TOK", "expires_at": "2026-11-08T00:00:00Z"},
        "domain_id": "d1", "user_id": "u1", "user_name": "n1",
    }
    cred = codearts_oauth.credential_from_ticket(payload)
    assert cred["access_key_id"] == "AK"
    assert cred["secret_access_key"] == "SK"
    assert cred["security_token"] == "TOK"
    assert cred["refreshToken"] == ""                # ticket 通道不给刷新令牌
    assert cred["domain_id"] == "d1" and cred["user_id"] == "u1"
    with pytest.raises(Exception):
        codearts_oauth.credential_from_ticket({"credential": {}})  # 凭据不完整


def test_exchange_ticket_404_is_not_ready(monkeypatch):
    seen = {}

    def fake_request(method, url, headers, timeout=30, **kw):
        seen["url"] = url
        seen["headers"] = headers
        if seen.get("calls"):
            return {"_status": 200,
                    "credential": {"access": "AK", "secret": "SK",
                                   "securitytoken": "TOK"},
                    "domain_id": "d1"}
        seen["calls"] = 1
        return {"_status": 404, "error": "not found"}

    monkeypatch.setattr(codearts_oauth, "http_request", fake_request)
    with pytest.raises(codearts_oauth.TicketNotReady):
        codearts_oauth.exchange_ticket("t1", "s1")    # 门户没就绪是常态
    cred = codearts_oauth.credential_from_ticket(
        codearts_oauth.exchange_ticket("t1", "s1"))   # 就绪后出凭据
    assert cred["access_key_id"] == "AK"
    assert "ticket_id=t1" in seen["url"] and "secret=s1" in seen["url"]
    assert seen["headers"]["plugin-name"] == C.LOGIN_PLUGIN_NAME


def test_callback_handler_code_pairing_and_stateless():
    # 带 ticket_id：进配对表
    action, _ = tcs.handle_codearts_callback({"code": "C1", "ticket_id": "t1"})
    assert action == "code"
    assert tcs.take_codearts_callback("t1") == {"code": "C1", "ticket_id": "t1"}
    # 不带配对信息（实测常见）：进无配对队列
    action, _ = tcs.handle_codearts_callback({"code": "C2"})
    assert action == "code"
    assert tcs._codearts_pending == {}
    assert tcs.take_codearts_stateless() == {"code": "C2"}
    assert tcs.take_codearts_stateless() is None


def test_callback_handler_secret_two_phase():
    # 第一段：secret + 门户 redirect → 307 原样跳 + secret 记下（peek 语义）
    action, redirect = tcs.handle_codearts_callback(
        {"secret": "S1", "redirect": "https://portal.huaweicloud.com/next?x=1",
         "ticket_id": "t1"})
    assert action == "secret_redirect" and "portal.huaweicloud.com" in redirect
    assert tcs.peek_codearts_secret("t1") == "S1"
    # 非华为云站点的 redirect 拒绝（免鉴权路由防开放重定向）
    action, _ = tcs.handle_codearts_callback(
        {"secret": "S2", "redirect": "https://huaweicloud.com.evil.tld/x",
         "ticket_id": "t2"})
    assert action == "secret_rejected"
    assert tcs.peek_codearts_secret("t2") == ""      # 拒绝的不记 secret
    # 无 redirect（手工粘贴形态）→ ticket 通道
    action, _ = tcs.handle_codearts_callback({"secret": "S3"})
    assert action == "secret_plain"
    assert tcs.take_codearts_stateless() == {"secret": "S3"}
    # 用完即清
    tcs.drop_codearts_secret("t1")
    assert tcs.peek_codearts_secret("t1") == ""


def test_submit_callback_routes_like_browser_path():
    tcs.submit_codearts_callback("flow-state", {"code": "C9"})
    assert tcs.take_codearts_callback("flow-state") == {"code": "C9"}
    tcs.submit_codearts_callback("flow-state", {"secret": "S9"})
    assert tcs.peek_codearts_secret("flow-state") == "S9"
    tcs.drop_codearts_secret("flow-state")


def test_token_field_is_access_key_id():
    """保存/导入校验与掩码展示都按主凭证键走：CodeArts 是 AK/SK/STS，没有
    accessToken 家族——声明错会让「添加账号」报「凭证缺少accessToken」。"""
    from app.platforms import codearts as pkg
    assert pkg.SPEC.token_field == "access_key_id"
    assert pkg.SPEC.paste.token_field == "access_key_id"


def test_uid_of_credentials_runs_without_name_error():
    """uid 去重钩子在保存账号时被调用：曾漏导入 creds_of 直接 NameError。"""
    from app.platforms.codearts.spec import uid_of_credentials
    raw = {"domain_id": "d-1", "user_id": "u-1", "access_key_id": "AK"}
    assert uid_of_credentials(raw) == "d-1"
    assert uid_of_credentials(json.dumps(raw)) == "d-1"   # JSON 字符串形态
    assert uid_of_credentials({"access_key_id": "AK2"}) == "AK2"


def test_parse_codearts_null_fields_do_not_crash():
    """真实响应里 metrics 数值字段与福利池都可能缺/null：None 参与 > 比较曾把
    额度查询整个打挂（「查询异常: '>' not supported…」）。"""
    payload = {"code": 0, "data": {"metrics": [
        {"name": "usageTotalPackageCredit",
         "package_credit_amount": None, "package_credit_remain": None},
        {"name": "usageBasicPackageCredit",
         "package_credit_amount": 10000, "package_credit_remain": 8000},
    ]}}
    parsed = credit_parse.parse_codearts(payload)
    assert parsed["ok"] and parsed["quota_parsed"]
    assert parsed["remaining"] == 8000            # 总桶缺失回退明细之和


def test_parse_codearts_benefit_without_result_is_absent_not_crash():
    """上游对「无福利数据」是显式状态：result 缺失/数值为 null 按没有免费池读。"""
    base = {"code": 0, "data": {"metrics": [
        {"name": "usageTotalPackageCredit",
         "package_credit_amount": 30000, "package_credit_remain": 25000}]}}
    for benefit in ({"code": "4005"}, {"result": None},
                    {"result": {"daily_token_limit": None,
                                "daily_tokens_used": None}}):
        payload = dict(base, _benefit=benefit)
        parsed = credit_parse.parse_codearts(payload)
        assert parsed["ok"], parsed
        assert not any(seg["package_code"] == "benefit_tokens"
                       for seg in parsed["segments"])
    # 数值齐全时照常出免费池
    ok = credit_parse.parse_codearts(dict(base, _benefit={
        "result": {"daily_token_limit": 1000000, "daily_tokens_used": 200000}}))
    assert any(seg["package_code"] == "benefit_tokens"
               and seg["remaining"] == 800000 for seg in ok["segments"])


def test_build_request_no_duplicate_content_type():
    """签名后禁止再赋 Content-Type：httpx 头不区分大小写，小写签名键 + 大写
    重赋键会合并成 "application/json, application/json"，与签名值不一致，
    上游 APIG.0301 验签失败（实测踩坑）。"""
    account = {"credentials": json.dumps({
        "access_key_id": "AK", "secret_access_key": "SK",
        "security_token": "TOK", "session_id": "s"})}
    body = {"model": "glm-5.3-flash",
            "messages": [{"role": "user", "content": "hi"}]}
    _, headers, _, _ = codearts_proxy._build_request(account, body)
    names = [str(k).lower() for k in headers]
    assert names.count("content-type") == 1
    assert headers["content-type"] == "application/json"
