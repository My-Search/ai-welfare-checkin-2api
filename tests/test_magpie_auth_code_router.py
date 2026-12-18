"""Magpie OAuth method=code（短信验证码 / 回调链接）路由回归。

host.mjs 对 method=code 的流程把 callback 留到用户提交后调用（AutoClaw/Loomy
短信验证码、Raccoon 粘贴回调），但路由层之前既没把 method/acceptsCode 透传给
前端，也没有转发 ``/api/oauth/:flow/code`` 的接口，导致页面只显示「请输入收到
的验证码」却没有输入框。
"""
import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.routers import magpie_accounts_router as r  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_flows(monkeypatch):
    with r._FLOWS_LOCK:
        r._FLOWS.clear()

    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(r, "run_in_threadpool", _direct)
    monkeypatch.setattr(r, "_platform", lambda platform, uid: (object(), "autoclaw-cn"))
    monkeypatch.setattr(r, "_runtime_ready", lambda: {"running": True})
    # 默认桩掉 runtime.provider：不依赖本机 Magpie 网关是否在运行。
    monkeypatch.setattr(
        r.runtime, "provider",
        lambda provider, account="default": {
            "id": provider,
            "auth": {"methods": [{"index": 0, "type": "oauth",
                                  "label": "手机验证码登录"}]},
        })
    yield
    with r._FLOWS_LOCK:
        r._FLOWS.clear()


def test_auth_response_exposes_code_method_and_accepts_code(monkeypatch):
    monkeypatch.setattr(
        r.runtime, "provider",
        lambda provider, account="default": {
            "id": provider,
            "auth": {"methods": [{"index": 0, "type": "oauth",
                                  "label": "手机验证码登录"}]},
        })
    monkeypatch.setattr(
        r.runtime, "auth_method",
        lambda provider, index, inputs, account="default": {
            "flowId": "flow-code-1", "status": "pending",
            "url": "", "instructions": "验证码已发送到 184****5640，请输入验证码",
            "method": "code",
        })
    user = {"id": "u1"}
    out = asyncio.run(r.platform_auth(
        "magpie-autoclaw-cn", {"index": 0, "inputs": {"phone": "18400005640"}}, user))
    assert out["oauth"] is True
    assert out["method"] == "code"
    assert out["acceptsCode"] is True
    assert "flow-code-1" in r._FLOWS

    # 轮询 pending 时也带 method/acceptsCode，刷新页面后仍能重新显示输入框
    monkeypatch.setattr(
        r.runtime, "flow",
        lambda flow_id, include_auth=False: {
            "status": "pending", "method": "code", "acceptsCode": True,
            "instructions": "请输入收到的验证码",
        })
    pending = asyncio.run(r.platform_flow("flow-code-1", user))
    assert pending["status"] == "pending"
    assert pending["acceptsCode"] is True
    assert pending["method"] == "code"


def test_auto_method_does_not_ask_for_code(monkeypatch):
    monkeypatch.setattr(
        r.runtime, "auth_method",
        lambda provider, index, inputs, account="default": {
            "flowId": "flow-auto-1", "status": "pending",
            "url": "https://example.com/auth", "instructions": "",
            "method": "auto",
        })
    out = asyncio.run(r.platform_auth(
        "magpie-autoclaw-cn", {"index": 0, "inputs": {}}, {"id": "u1"}))
    assert out["method"] == "auto"
    assert out["acceptsCode"] is False


def _seed_flow(flow_id="flow-code-2", user_id="u1"):
    with r._FLOWS_LOCK:
        r._FLOWS[flow_id] = {
            "user_id": user_id,
            "platform": "magpie-autoclaw-cn",
            "provider": "autoclaw-cn",
            "account": "slot-1",
            "at": time.time(),
        }


def test_submit_code_success_finishes_flow_with_credentials(monkeypatch):
    _seed_flow()
    monkeypatch.setattr(
        r.runtime, "oauth_code",
        lambda flow_id, code: {"status": "success", "auth": {"type": "oauth"}})
    monkeypatch.setattr(
        r.runtime, "flow",
        lambda flow_id, include_auth=False: {
            "status": "success", "method": "code",
            "authFull": {"type": "oauth", "access": "tok-1", "uid": "uid-1"},
        })
    out = asyncio.run(r.platform_flow_code(
        "flow-code-2", {"code": "654321"}, {"id": "u1"}))
    assert out["status"] == "done"
    assert out["credentials"]["magpieUid"] == "uid-1"
    assert out["credentials"]["magpieAccount"] == "slot-1"
    assert "flow-code-2" not in r._FLOWS


def test_submit_code_failure_reports_error_and_closes_flow(monkeypatch):
    _seed_flow("flow-code-bad")
    monkeypatch.setattr(
        r.runtime, "oauth_code",
        lambda flow_id, code: {"status": "failed", "error": "验证码错误"})
    out = asyncio.run(r.platform_flow_code(
        "flow-code-bad", {"code": "000000"}, {"id": "u1"}))
    assert out["status"] == "failed"
    assert "验证码错误" in out["error"]
    assert "flow-code-bad" not in r._FLOWS


def test_submit_code_requires_value(monkeypatch):
    _seed_flow("flow-code-empty")
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        asyncio.run(r.platform_flow_code("flow-code-empty", {"code": "  "}, {"id": "u1"}))
    assert ei.value.status_code == 400


def test_submit_code_rejects_other_users_flow(monkeypatch):
    _seed_flow("flow-code-other", user_id="someone-else")
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        asyncio.run(r.platform_flow_code("flow-code-other", {"code": "654321"}, {"id": "u1"}))
    assert ei.value.status_code == 404


def test_api_method_with_custom_authorize_is_validated_by_plugin(monkeypatch):
    """DevEco 的「粘贴 JWT」声明为 api 方式但带自定义 authorize：不能按 API Key 入库。"""
    monkeypatch.setattr(
        r.runtime, "provider",
        lambda provider, account="default": {
            "id": provider,
            "auth": {"methods": [{
                "index": 1, "type": "api", "label": "Paste a JWT token (headless / remote)",
                "customAuthorize": True,
                "prompts": [{"type": "password", "key": "jwt", "message": "JWT"}],
            }]},
        })
    called = {}

    def fake_auth_method(provider, index, inputs, account="default"):
        called.update(provider=provider, index=index, inputs=inputs, account=account)
        return {"ok": True, "provider": provider, "account": account,
                "auth": {"type": "oauth", "hasKey": True}}

    monkeypatch.setattr(r.runtime, "auth_method", fake_auth_method)
    monkeypatch.setattr(r.runtime, "models", lambda provider, account="default": {"models": []})
    monkeypatch.setattr(r.accounts, "auth_slots", lambda provider: {
        "slot-1": {"type": "oauth", "access": "tok-1", "refresh": "jwt-1", "uid": "uid-1"},
    })
    out = asyncio.run(r.platform_auth(
        "magpie-deveco", {"index": 1, "inputs": {"jwt": "a.b.c"}, "account_id": "slot-1"}, {"id": "u1"}))
    assert called["index"] == 1
    assert called["inputs"] == {"jwt": "a.b.c"}  # 没有强塞 API Key
    assert called["account"] == "slot-1"
    assert out["oauth"] is False
    assert out["credentials"]["accessToken"] == "tok-1"
    assert out["credentials"]["magpieUid"] == "uid-1"
    assert out["credentials"]["magpieAccount"] == "slot-1"


def test_oauth_method_runtime_error_maps_to_502_with_message(monkeypatch):
    from fastapi import HTTPException
    from app.plugin_runtime.errors import PluginRuntimeError

    monkeypatch.setattr(
        r.runtime, "auth_method",
        lambda *a, **k: (_ for _ in ()).throw(PluginRuntimeError(
            "Open DevEco Code on this computer, sign in and accept its product agreements")))

    with pytest.raises(HTTPException) as ei:
        asyncio.run(r.platform_auth("magpie-deveco", {"index": 0, "inputs": {}}, {"id": "u1"}))
    assert ei.value.status_code == 502
    assert "product agreements" in str(ei.value.detail)