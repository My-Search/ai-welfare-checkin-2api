"""WASM 平台模型目录：refresh 才是拉远程目录，list 只是账号缓存。"""
import pytest

from app.platforms.base import PlatformError
from app.plugin_runtime.wasm import bridge


def _client(monkeypatch, invoke):
    monkeypatch.setattr(bridge.runtime, "invoke", invoke)
    monkeypatch.setattr(bridge.WasmClient, "_preflight", lambda self: None)
    return bridge.WasmClient({
        "wasmProvider": "officeace",
        "wasmAccount": "acc",
        "wasmSecret": {"modelAppKey": "k", "modelAppSecret": "s"},
    })


def test_fetch_models_uses_models_refresh(monkeypatch):
    calls = []

    def invoke(_provider, method, _params):
        calls.append(method)
        return {"result": {
            "models": [{"id": "glm-5.3", "name": "GLM-5.3"}],
            "refreshed": True,
            "count": 1,
            "meta": {"remote": True, "refreshed_at": 1},
        }}

    models = _client(monkeypatch, invoke).fetch_models()
    assert calls == ["models.refresh"]
    assert models == [{"id": "glm-5.3", "name": "GLM-5.3"}]


def test_fetch_models_falls_back_to_list_without_refresh(monkeypatch):
    calls = []

    def invoke(_provider, method, _params):
        calls.append(method)
        if method == "models.refresh":
            return {"error": {"code": "unsupported", "message": "插件不支持此操作"}}
        return {"result": {"models": [{"id": "m1", "name": "M1"}]}}

    models = _client(monkeypatch, invoke).fetch_models()
    assert calls == ["models.refresh", "models.list"]
    assert models == [{"id": "m1", "name": "M1"}]


def test_fetch_models_surfaces_refresh_business_error(monkeypatch):
    def invoke(_provider, method, _params):
        assert method == "models.refresh"
        return {"result": {
            "models": [],
            "refreshed": False,
            "count": 0,
            "message": "果办套餐未开通、已到期或被冻结，模型网关密钥已失效",
        }}

    with pytest.raises(PlatformError, match="果办套餐未开通"):
        _client(monkeypatch, invoke).fetch_models()


def test_fetch_models_officeace_apig_1009_uses_control_plane_catalog(monkeypatch):
    """模型密钥被停用（APIG.1009）时，目录改由控制面倍率接口提供。

    用户侧事实：模型列表与剩余积分无关；``/v1/model-token-rates`` 在 0 积分、
    模型密钥被网关拒绝时仍能返回模型与倍率。
    """
    from app.platforms.officeace import client as oa

    monkeypatch.setattr(oa, "gateway_call", lambda *a, **k: {"models": [
        {"model_name": "glm-5.3", "cost_coefficient": 0.79},
        {"model_name": "not-in-official-whitelist", "cost_coefficient": 1.0},
    ]})

    def invoke(_provider, method, _params):
        assert method == "models.refresh"
        return {"result": {
            "models": [],
            "refreshed": False,
            "count": 0,
            "message": "上游返回 401：{\"error_code\":\"APIG.1009\"}",
        }}

    models = _client(monkeypatch, invoke).fetch_models()
    assert models == [{"id": "glm-5.3", "name": "glm-5.3", "rate": 0.79}]


def test_fetch_models_officeace_apig_1009_without_control_plane_still_raises(monkeypatch):
    """控制面也失败时保留真实错误，不把列表硬编码成静态白名单。"""
    from app.platforms.officeace import client as oa

    def boom(*_a, **_k):
        raise RuntimeError("control plane down")

    monkeypatch.setattr(oa, "gateway_call", boom)

    def invoke(_provider, method, _params):
        assert method == "models.refresh"
        return {"result": {
            "models": [],
            "refreshed": False,
            "message": "果办模型网关拒绝当前密钥（APIG.1009）",
        }}

    with pytest.raises(PlatformError, match="APIG.1009"):
        _client(monkeypatch, invoke).fetch_models()


def test_fetch_models_passes_through_rate(monkeypatch):
    """插件返回的 rate 经 _model_rows 透传；缺失时不写键。"""
    def invoke(_provider, method, _params):
        assert method == "models.refresh"
        return {"result": {
            "models": [
                {"id": "glm-5.3", "name": "GLM-5.3", "rate": 1.2},
                {"id": "glm-5.3-flash", "name": "GLM-5.3 Flash"},
            ],
            "refreshed": True,
        }}

    models = _client(monkeypatch, invoke).fetch_models()
    assert models == [
        {"id": "glm-5.3", "name": "GLM-5.3", "rate": 1.2},
        {"id": "glm-5.3-flash", "name": "GLM-5.3 Flash"},
    ]