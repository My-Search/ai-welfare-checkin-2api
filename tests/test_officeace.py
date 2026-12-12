"""OfficeAce 果办离线回归。

覆盖：凭据归一（直接 JSON / 官方 models.json / Basic 头）、稳定身份、
DPoP 密钥与 proof、华为云 SDK/V11 签名固定向量、请求体改写、额度汇总、
签到状态机、错误分类与 SSE 透传/内容审核。
"""
import asyncio
import base64
import json
import time

import pytest

from app.clients import credit_parse
from app.platforms import available
from app.platforms.base import PlatformError
from app.platforms.officeace import client as oa
from app.platforms.officeace import dpop, proxy, signer

BASE = "https://abc123.officeace.cn-southwest-2.huaweicloud-agentarts.com/v2"


def _creds(**extra):
    cred = {"baseUrl": BASE, "modelAppKey": "key-1",
            "modelAppSecret": "sec-1",
            "accessKeyId": "AKID", "secretAccessKey": "SKID",
            "securityToken": "TOKEN", "projectId": "PROJ",
            "expiresAt": time.time() + 10 * 86400}
    cred.update(extra)
    return cred


def test_registry_has_officeace():
    platform = available("officeace")
    assert platform is not None
    assert platform.spec.label == "OfficeAce 果办"
    assert platform.spec.token_field == "modelAppKey"
    assert platform.spec.auth and platform.spec.auth.type == "url-poll"
    assert platform.spec.paste and platform.spec.paste.check


def test_normalize_direct_and_official_models_json():
    direct = oa.normalize_import({"baseUrl": BASE, "modelAppKey": "k",
                                  "modelAppSecret": "s"})
    assert direct["modelAppKey"] == "k" and direct["uid"].startswith("officeace-")

    auth = "Basic " + base64.b64encode(b"k2:s2").decode()
    official = {"groups": [{"entries": [{"model_client_config": {
        "baseUrl": BASE, "custom_headers": {"Authorization": auth}}}]}]}
    nested = oa.normalize_import(official)
    assert (nested["modelAppKey"], nested["modelAppSecret"]) == ("k2", "s2")
    assert nested["baseUrl"] == BASE


def test_normalize_rejects_non_official_gateway():
    with pytest.raises(ValueError, match="官方"):
        oa.normalize_import({"baseUrl": "https://evil.example/v2",
                             "modelAppKey": "k", "modelAppSecret": "s"})


def test_normalize_rejects_two_different_model_accounts():
    header = "Basic " + base64.b64encode(b"k:s").decode()
    payload = {"a": [{"model_client_config": {"baseUrl": BASE,
                                              "authorization": header}}],
               "b": [{"model_client_config": {
                   "baseUrl": "https://other.officeace.cn-southwest-2."
                              "huaweicloud-agentarts.com/v2",
                   "modelAppKey": "k2", "modelAppSecret": "s2"}}]}
    with pytest.raises(ValueError, match="多组不同账号"):
        oa.normalize_import(payload)


def test_identity_is_stable_fnv():
    assert oa.identity({"baseUrl": BASE, "modelAppKey": "key-1"}) \
        == "officeace-c3c2b58120ee"
    assert oa.uid_of({"baseUrl": BASE + "/", "modelAppKey": "key-1"}) \
        == "officeace-c3c2b58120ee"


def test_dpop_pair_and_proof_shape():
    pair = dpop.generate_pair()
    private = pair["private_key_jwk"]
    assert private["kty"] == "EC" and private["crv"] == "P-256"
    assert pair["public_key_jwk"].get("d") is None
    token = dpop.proof(pair, "POST", "https://sts.example/token")
    header, payload, signature = token.split(".")
    assert len(dpop.b64url_decode(signature)) == 64
    decoded = json.loads(dpop.b64url_decode(header))
    assert decoded["alg"] == "ES256" and decoded["typ"] == "dpop+jwt"
    assert json.loads(dpop.b64url_decode(payload))["htm"] == "POST"


def test_signer_fixed_vectors():
    credential = {"accessKeyId": "AKID", "secretAccessKey": "SKID",
                  "securityToken": "TOKEN", "projectId": "PROJ"}
    v11 = signer.sign(
        credential, "V11", "GET",
        "https://abc123.officeace.cn-southwest-2.huaweicloud-agentarts.com"
        "/v1/subscription", b"", {"x-subscription-type": "v2"},
        date="20261204T030405Z")
    assert v11["authorization"] == (
        "V11-HMAC-SHA256 Credential=AKID/20261204/cn-southwest-2/apic, "
        "SignedHeaders=host;x-project-id;x-sdk-date;x-security-token;"
        "x-subscription-type, Signature="
        "85f595c42a302608f1037ae1daa84acd7e947549fc6f9746ecbbb4800a737c25")
    sdk = signer.sign(
        credential, "SDK", "GET", "https://iam.myhuaweicloud.com/v3/projects",
        b"", {}, date="20261204T030405Z")
    assert sdk["authorization"].endswith(
        "SignedHeaders=host;x-project-id;x-sdk-date;x-security-token, "
        "Signature=a86bb4e4de271efaa68873eeef82ca3646b19346aeaedff39a0548e1373d9b7a")
    assert signer.canonical_path("/v1/subscription") == "/v1/subscription/"
    assert signer.canonical_query("b=2&a=1&a=0") == "a=0&a=1&b=2"


def test_prepare_body_rules():
    out = proxy.prepare_body({"model": "deepseek-v4.1-flash", "max_tokens": 100,
                              "messages": [{"role": "user", "content": "hi"}]})
    assert out["stream"] is True
    assert out["max_tokens"] == 1124
    assert out["stream_options"] == {"include_usage": True}

    small = proxy.prepare_body({"model": "glm-5.3", "max_tokens": 10,
                                "messages": [{"role": "user", "content": "hi"}]})
    assert small["max_tokens"] == 10

    capped = proxy.prepare_body({"model": "glm-5.3", "max_tokens": 200000,
                                 "messages": [{"role": "user", "content": "hi"}]})
    assert capped["max_tokens"] == 131072


def _snapshot(checked=False, bonus=0.0):
    now = time.time()
    return {
        "subscribe_status": "SUBSCRIBED",
        "skus": [{
            "sku_name": "体验套餐",
            "expired_time": int((now + 86400) * 1000),
            "quotas": [{"sku_attr_code": "officeace_points",
                        "sku_value": 100, "current_value": 30,
                        "expired_time": 0}],
        }],
        "bonus_skus": [{
            "activity_id": "daily", "activity_name": "每日签到",
            "points": bonus, "current_value": 0,
            "effective_time": int((now if checked else now - 2 * 86400) * 1000),
            "expired_time": 0,
        }],
    }


def test_parse_officeace_quota():
    parsed = credit_parse.parse("officeace", _snapshot(bonus=50))
    assert parsed["ok"] is True and parsed["quota_parsed"] is True
    assert parsed["remaining"] == 120.0
    assert parsed["capacity"] == 150.0
    assert len(parsed["segments"]) == 2
    assert parsed["membership_expire"] is not None


def test_officeace_fetch_models_apig_1009_falls_back_to_control_plane(monkeypatch):
    """模型密钥被停用时，目录仍由控制面倍率接口提供（列表与积分无关）。"""
    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "/models" in url
        return {"_status": 401, "error_code": "APIG.1009",
                "error_msg": "AppKey or AppSecret is invalid"}

    def fake_gateway(secret, method, path, body=None, version=False):
        assert path == "/v1/model-token-rates"
        return {"models": [
            {"model_name": "glm-5.3", "cost_coefficient": 0.79},
            {"model_name": "not-in-official-whitelist", "cost_coefficient": 1.0},
        ]}

    monkeypatch.setattr(oa, "http_request", fake_http)
    monkeypatch.setattr(oa, "gateway_call", fake_gateway)

    models = oa.OfficeAceClient(_creds()).fetch_models()
    assert models == [{"id": "glm-5.3", "name": "glm-5.3", "rate": 0.79}]


def test_officeace_fetch_models_apig_1009_without_control_plane_keeps_error(monkeypatch):
    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        return {"_status": 401, "error_code": "APIG.1009",
                "error_msg": "AppKey or AppSecret is invalid"}

    def boom(*args, **kwargs):
        raise oa.ControlError(503, "control plane down")

    monkeypatch.setattr(oa, "http_request", fake_http)
    monkeypatch.setattr(oa, "gateway_call", boom)

    with pytest.raises(PlatformError, match="APIG.1009"):
        oa.OfficeAceClient(_creds()).fetch_models()


def test_parse_officeace_apig_1009_is_plan_not_login():
    parsed = credit_parse.parse("officeace", {
        "_status": 401, "error_code": "APIG.1009",
        "error_msg": "The API is inactive"})
    assert parsed["ok"] is False and parsed["expired"] is False
    assert "APIG.1009" in parsed["error"]

    expired = credit_parse.parse("officeace", {"_status": 401,
                                               "error_code": "APIG.0307"})
    assert expired["expired"] is True


def test_run_checkin_already_done():
    client = oa.OfficeAceClient(_creds())
    client.subscription = lambda: _snapshot(checked=True)
    client.query_credits_only = lambda: "当前积分: 100"
    result = client.run_checkin()
    assert result["ok"] is True and result["status"] == "今日已签到"


def test_run_checkin_unsubscribed():
    client = oa.OfficeAceClient(_creds())
    client.subscription = lambda: {"subscribe_status": "UNSUBSCRIBED"}
    result = client.run_checkin()
    assert result["ok"] is False and "官方客户端" in result["status"]


def test_run_checkin_claims_delta():
    client = oa.OfficeAceClient(_creds())
    client.subscription = lambda: _snapshot(bonus=0)
    client._ensure_project = lambda: None
    client.bonus = lambda: _snapshot(checked=True, bonus=50)
    client.query_credits_only = lambda: "当前积分: 120"
    result = client.run_checkin()
    assert result["ok"] is True
    assert result["status"] == "已领取 50 积分"
    assert result["credits"] == "当前积分: 120"


def test_run_checkin_uncertain_fails_without_retry(monkeypatch):
    client = oa.OfficeAceClient(_creds())
    client.subscription = lambda: _snapshot(bonus=0)
    client._ensure_project = lambda: None
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise oa.PlatformError("一次性结算结果未确认，未自动重复提交")

    client.bonus = boom
    result = client.run_checkin()
    assert result["ok"] is False
    assert calls["n"] == 1
    assert "未确认" in result["status"]


def test_code_of_classification(monkeypatch):
    from app.platforms.officeace import oauth

    monkeypatch.setattr(oauth, "http_request", lambda *a, **k: {
        "_status": 429, "error_code": "AgentArts.11000011",
        "error_msg": "Too many requests for the same state"})
    assert oauth._code_of("s") == ("", "pending", {"reason": "rate_limited"})

    monkeypatch.setattr(oauth, "http_request", lambda *a, **k: {
        "_status": 404, "error_code": "AgentArts.11000009",
        "error_msg": "Code not found or expired for the given state"})
    value, kind, meta = oauth._code_of("s")
    assert kind == "failed" and "过期" in meta["error"]

    monkeypatch.setattr(oauth, "http_request", lambda *a, **k: {
        "_status": 202, "error_code": "AgentArts.11000009",
        "error_msg": "Authorization code is not ready"})
    assert oauth._code_of("s") == (
        "", "pending", {"reason": "not_ready", "retry_after_ms": 5000})

    monkeypatch.setattr(oauth, "http_request", lambda *a, **k: {
        "_status": 200, "code": "auth-code"})
    assert oauth._code_of("s") == ("auth-code", "code", {})


def test_ensure_project_best_effort(monkeypatch):
    client = oa.OfficeAceClient(_creds(projectId=""))
    monkeypatch.setattr(oa, "resolve_project",
                        lambda secret: (_ for _ in ()).throw(
                            RuntimeError("The API does not exist")))
    client._ensure_project()
    assert not client.cred.get("projectId")


def test_authorize_project_lookup_is_best_effort(monkeypatch):
    from app.platforms.officeace import oauth

    monkeypatch.setattr(oauth, "_exchange", lambda flow, code: {
        "accessKeyId": "ak", "secretAccessKey": "sk",
        "securityToken": "st"})

    def no_iam(secret):
        raise RuntimeError("The API does not exist or has not been published")

    monkeypatch.setattr(oauth.client, "resolve_project", no_iam)
    monkeypatch.setattr(oauth.client, "permission", lambda secret: {
        "account": "acct", "principal": "prin", "model": {
            "model_auth_info": {"model_app_key": "k", "model_app_secret": "s"},
            "model_api_url_base": BASE,
        }})
    result = oauth._authorize({}, "code")
    assert result["credentials"]["modelAppKey"] == "k"
    assert "projectId" not in result["credentials"]


def test_authorize_permission_error_names_step(monkeypatch):
    from app.platforms.officeace import oauth

    monkeypatch.setattr(oauth, "_exchange", lambda flow, code: {
        "accessKeyId": "ak", "secretAccessKey": "sk",
        "securityToken": "st", "projectId": "p"})

    def boom(secret):
        raise RuntimeError("The API does not exist or has not been published")

    monkeypatch.setattr(oauth.client, "permission", boom)
    with pytest.raises(oa.PlatformError, match="权限校验失败"):
        oauth._authorize({}, "code")


def test_poll_backoff_and_expiry(monkeypatch):
    from app.platforms.officeace import oauth

    flow = {"flow_id": "f1", "platform": "officeace", "status": "pending",
            "state": "s1", "expires_at": time.time() + 600,
            "context": json.dumps({"verifier": "v", "pair": {}})}
    monkeypatch.setattr(oauth.db, "get_oauth_flow_by_flow_id",
                        lambda fid, uid: flow)

    def save_context(state, context):
        flow["context"] = context

    def finish(state, status, result):
        flow["status"] = status
        flow["result"] = result

    monkeypatch.setattr(oauth.db, "update_oauth_flow_context", save_context)
    monkeypatch.setattr(oauth.db, "finish_oauth_flow", finish)
    monkeypatch.setattr(oauth, "_code_of",
                        lambda state: ("", "pending",
                                       {"reason": "rate_limited"}))
    first = asyncio.run(oauth.officeace_poll("f1", {"id": "u"}))
    second = asyncio.run(oauth.officeace_poll("f1", {"id": "u"}))
    assert first == {"status": "pending", "reason": "rate_limited",
                     "retry_after_ms": 10000}
    assert second["retry_after_ms"] == 20000

    monkeypatch.setattr(oauth, "_code_of",
                        lambda state: ("", "failed",
                                       {"error": "授权状态已失效或已过期"}))
    failed = asyncio.run(oauth.officeace_poll("f1", {"id": "u"}))
    assert failed["status"] == "failed"
    assert "过期" in failed["error"]
    assert flow["status"] == "failed"


def test_classify_extra():
    assert oa.classify_extra(401, '{"error_code":"APIG.1009"}') == "plan_limit"
    assert oa.classify_extra(429, "") == "soft_rate"
    assert oa.classify_extra(
        400, '{"providerCode":"officeace_content_filter"}') == "client"
    assert oa.classify_extra(500, "") is None


class _Resp:
    def __init__(self, status=200, headers=None, text="", lines=()):
        self.status_code = status
        self.headers = headers or {"content-type": "text/event-stream"}
        self._text = text
        self._lines = list(lines)

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)

    def stream(self, method, url, timeout=None, **kwargs):
        return self.responses.pop(0)


def _sse(*payloads):
    lines = []
    for payload in payloads:
        lines.extend([f"data: {json.dumps(payload)}", ""])
    lines.extend(["data: [DONE]", ""])
    return lines


def _account():
    return {"id": "oa-1", "platform": "officeace", "_cred": _creds()}


def test_stream_chat_success(monkeypatch):
    monkeypatch.setattr(proxy.http, "get_client", lambda: _FakeClient([
        _Resp(lines=_sse({"choices": [{"delta": {"content": "可"}}]},
                         {"choices": [{"delta": {"content": "用"}}]}))]))
    chunks = []

    async def run():
        async for chunk in proxy.stream_chat(
                _account(), {"model": "deepseek-v4.1-flash",
                             "messages": [{"role": "user", "content": "hi"}]}, ""):
            chunks.append(chunk)

    asyncio.run(run())
    text = "".join(chunk for chunk in chunks)
    assert '"可"' in text and '"用"' in text
    assert "data: [DONE]" in text


def test_stream_chat_content_filter_before_output(monkeypatch):
    monkeypatch.setattr(proxy.http, "get_client", lambda: _FakeClient([
        _Resp(lines=_sse({"choices": [{
            "delta": {}, "finish_reason": "content_filter"}]}))]))
    with pytest.raises(proxy.UpstreamError) as error:
        asyncio.run(proxy.stream_chat(
            _account(), {"model": "glm-5.3",
                         "messages": [{"role": "user", "content": "hi"}]}, "")
            .__anext__())
    assert error.value.status == 400
    assert proxy.CONTENT_FILTER in error.value.body


def test_stream_chat_json_error_response(monkeypatch):
    monkeypatch.setattr(proxy.http, "get_client", lambda: _FakeClient([
        _Resp(headers={"content-type": "application/json"},
              text='{"error":{"message":"bad"}}')]))
    with pytest.raises(proxy.UpstreamError) as error:
        asyncio.run(proxy.stream_chat(
            _account(), {"model": "glm-5.3",
                         "messages": [{"role": "user", "content": "hi"}]}, "")
            .__anext__())
    assert error.value.status == 502


def test_collect_chat_aggregates_and_requires_done(monkeypatch):
    monkeypatch.setattr(proxy.http, "get_client", lambda: _FakeClient([
        _Resp(lines=_sse({"choices": [{"delta": {"content": "可"}}]},
                         {"choices": [{"delta": {"content": "用"},
                                       "finish_reason": "stop"}]}))]))
    result = asyncio.run(proxy.collect_chat(
        _account(), {"model": "glm-5.3", "stream": False,
                     "messages": [{"role": "user", "content": "hi"}]}, ""))
    assert result["choices"][0]["message"]["content"] == "可用"
    assert result["choices"][0]["finish_reason"] == "stop"

    monkeypatch.setattr(proxy.http, "get_client", lambda: _FakeClient([
        _Resp(lines=['data: {"choices":[{"delta":{"content":"x"}}]}', ""])]))
    with pytest.raises(proxy.UpstreamError, match="提前结束"):
        asyncio.run(proxy.collect_chat(
            _account(), {"model": "glm-5.3",
                         "messages": [{"role": "user", "content": "hi"}]}, ""))