"""WorkBuddy 模型清单错误判定回归（不联网）。

背景（2026-12-09）：账号 token 已失效但 ``expiresAt`` 仍为未来时，上游模型
接口回 401。旧实现直接解析 ``data``，把登录失效误报成「模型接口响应缺少
data」；这里锁住「先按 HTTP 状态判登录失效，再解析数据」的顺序。
"""
import pytest

from app.platforms.base import PlatformError
from app.platforms.workbuddy.client import WorkBuddyClient


def _client():
    return WorkBuddyClient({"accessToken": "acc-x", "refreshToken": "ref-x",
                            "uid": "u-123", "domain": "codebuddy.cn"})


def _stub(monkeypatch, response):
    import app.platforms.workbuddy.client as wb

    monkeypatch.setattr(wb, "http_request", lambda *args, **kwargs: response)


def test_fetch_models_401_reports_login_invalid(monkeypatch):
    """401 先报登录失效，不能被后续的 data 结构检查掩盖。"""
    _stub(monkeypatch, {"_status": 401, "msg": "Invalid session"})

    with pytest.raises(PlatformError, match="登录已失效"):
        _client().fetch_models()


def test_fetch_models_http_error_carries_upstream_text(monkeypatch):
    """非鉴权类 HTTP 错误保留状态码与上游文本，便于定位。"""
    _stub(monkeypatch, {"_status": 503, "message": "upstream busy"})

    with pytest.raises(PlatformError, match="HTTP 503.*upstream busy"):
        _client().fetch_models()


def test_fetch_models_missing_data_keeps_upstream_text(monkeypatch):
    """2xx 但结构异常时仍报缺少 data，同时带上游说明。"""
    _stub(monkeypatch, {"code": 0, "message": "models moved"})

    with pytest.raises(PlatformError, match="缺少 data.*models moved"):
        _client().fetch_models()


def test_fetch_models_returns_normalized_entries(monkeypatch):
    _stub(monkeypatch, {"code": 0, "data": {"models": [
        {"id": "glm-5.2", "name": "GLM-5.2", "maxInputTokens": 200000,
         "credits": "x0.79 credits"},
    ]}})

    models = _client().fetch_models()
    assert models[0]["id"] == "glm-5.2"
    assert models[0]["max_input_tokens"] == 200000
    assert models[0]["rate"] == 0.79