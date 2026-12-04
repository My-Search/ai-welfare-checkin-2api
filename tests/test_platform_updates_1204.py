"""2026-12-04 平台更新回归：保存前探活 / 反代协议补齐。

覆盖：
- 通用粘贴测活路由（平台 + 完整 credentials 的接线）
- 小浣熊会话身份头
- Trae 输出上限按模型目录钳制
- AutoClaw 远程模型目录 + 路由表
- Qoder 排队租约释放（ask/finish）
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.platforms.autoclaw import client as autoclaw
from app.platforms.autoclaw.client import AutoClawClient, resolve_route
from app.platforms.qoder import proxy as qoder_proxy
from app.platforms.trae.proxy_solo import prepare_body
from app.routers import accounts_router
from app.services.proxy import openai_compat


# ---------------------------------------------------------------------------
# 通用粘贴测活路由
# ---------------------------------------------------------------------------
class _ProbeClient:
    def __init__(self, credentials, on_change=None):
        self.cred = dict(credentials)
        self.account_id = ""

    def probe(self):
        if not self.cred.get("accessToken"):
            raise ValueError("bad")
        return self.cred

    def to_cred(self):
        return dict(self.cred, probed=True)


def test_probe_route_passes_full_credentials(monkeypatch):
    platform = SimpleNamespace(
        spec=SimpleNamespace(addable=True),
        client_cls=_ProbeClient,
        token_field="accessToken",
        uid_extractor=None,
    )
    monkeypatch.setattr(accounts_router.platform_registry, "get", lambda key: platform)
    result = asyncio.run(accounts_router.probe_pasted_credentials(
        {"platform": "demo", "credentials": {"accessToken": "t", "extra": 1}},
        user={"id": 7},
    ))
    assert result["ok"] is True
    assert result["credentials"]["probed"] is True
    assert result["credentials"]["extra"] == 1


def test_probe_route_rejects_missing_platform():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(accounts_router.probe_pasted_credentials(
            {"credentials": {"accessToken": "t"}}, user={"id": 7}))
    assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# 小浣熊会话头
# ---------------------------------------------------------------------------
def test_raccoon_session_and_turn_headers():
    body = {"model": "x", "messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "在"},
        {"role": "user", "content": "继续"},
    ]}
    account = {"platform": "raccoon", "uid": "u1",
               "_cred": {"accessToken": "tok"}}
    _url, headers, _payload, _model = openai_compat._prepare(account, body, "tok")
    session = headers["X-RACCOON-Session-ID"]
    assert len(session) == 36 and session.count("-") == 4
    assert headers["X-RACCOON-Turn-ID"] == f"{session}-turn-2"

    # 同一账号 + 同一首条用户消息 → 稳定；换首条消息 → 新会话
    _url, headers2, _p, _m = openai_compat._prepare(account, body, "tok")
    assert headers2["X-RACCOON-Session-ID"] == session
    body2 = {"messages": [{"role": "user", "content": "换个话题"}]}
    _url, headers3, _p, _m = openai_compat._prepare(account, body2, "tok")
    assert headers3["X-RACCOON-Session-ID"] != session


# ---------------------------------------------------------------------------
# Trae 输出上限
# ---------------------------------------------------------------------------
def test_trae_clamps_max_tokens_to_model_cap():
    out = prepare_body({"model": "m", "max_tokens": 99999, "messages": []},
                       {"max_tokens": 8192})
    assert out["max_tokens"] == 8192

    out = prepare_body({"model": "m", "max_tokens": 1024, "messages": []},
                       {"max_tokens": 8192})
    assert out["max_tokens"] == 1024

    out = prepare_body({"model": "m", "messages": []}, {"max_tokens": 8192})
    assert out["max_tokens"] == 8192


def test_trae_defaults_no_model_to_2000():
    out = prepare_body({"max_tokens": 99999, "messages": []}, {})
    assert out["max_tokens"] == 2000


# ---------------------------------------------------------------------------
# AutoClaw 远程目录
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clear_autoclaw_cache():
    with autoclaw._REMOTE_LOCK:
        autoclaw._MODEL_CACHE.clear()
        autoclaw._REMOTE_ROUTES.clear()
    yield
    with autoclaw._REMOTE_LOCK:
        autoclaw._MODEL_CACHE.clear()
        autoclaw._REMOTE_ROUTES.clear()


def test_autoclaw_remote_catalog_and_route(monkeypatch):
    monkeypatch.setattr(autoclaw, "http_request", lambda *a, **k: {"models": [
        {"id": "glm-5.3", "name": "GLM-5.3",
         "routeId": "zaicoding_glm-5.3", "creditConsumptionLevel": "中",
         "maxTokens": 8192, "input": {"image": True}, "reasoning": True},
        "auto",
    ]})
    client = AutoClawClient({"accessToken": "tok"})
    models = client.fetch_models()
    assert [m["id"] for m in models] == ["glm-5.3", "auto"]
    assert models[0]["creditConsumptionLevel"] == "中"
    assert models[0]["max_tokens"] == 8192
    assert resolve_route("glm-5.3") == ("zaicoding_glm-5.3", "glm-5.3")


def test_autoclaw_catalog_falls_back_to_static(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(autoclaw, "http_request", boom)
    models = AutoClawClient({"accessToken": "tok"}).fetch_models()
    assert [m["id"] for m in models] == ["auto", "glm-5.3", "glm-5.3-flash"]


# ---------------------------------------------------------------------------
# Qoder 排队租约释放
# ---------------------------------------------------------------------------
def test_qoder_release_queue_body(monkeypatch):
    captured = {}

    class _Client:
        async def post(self, url, content=None, headers=None, timeout=None):
            captured.update(url=url, content=content, headers=headers, timeout=timeout)
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(qoder_proxy.http, "get_client", lambda: _Client())
    monkeypatch.setattr(qoder_proxy, "_sign_headers", lambda *a, **k: {"sig": "s"})
    # 生产里 cosy.encode 会做字符混淆；单测只关心外层 JSON 结构
    monkeypatch.setattr(qoder_proxy.cosy, "encode",
                        lambda raw: raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    session = SimpleNamespace(identity=SimpleNamespace(uid="u1"))
    payload = {"request_set_id": "rid-1",
               "model_config": {"source": "system"}}
    asyncio.run(qoder_proxy._release_queue(
        {}, session, "auto", payload, qoder_proxy.time.monotonic()))

    assert captured["url"].endswith("/algo/api/v2/service/ask/finish?Encode=1")
    assert captured["timeout"] == 3.0
    outer = json.loads(captured["content"].decode("utf-8"))
    inner = json.loads(outer["payload"])
    assert outer["encodeVersion"] == "1"
    assert inner["request_set_id"] == "rid-1"
    assert inner["model_key"] == "auto"
    assert inner["user_id"] == "u1"
    assert isinstance(inner["time_consumed"], int)
