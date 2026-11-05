"""WorkBuddy 国内版客户端头族回归（不联网）。

背景（2026-11-05，magpie workbuddy 0.2.20 实证）：billing/meter 族（签到/
额度/活动状态）官方客户端与聊天同主机、同样带身份与归因头族
（X-User-Id/X-Domain/X-Product: SaaS/X-IDE-Type: WorkBuddy）；此前只发
UA/Authorization 也可用，但比官方形态少四个头。
"""
from app.platforms.workbuddy.client import WorkBuddyClient


def _client():
    return WorkBuddyClient({"accessToken": "acc-x", "refreshToken": "ref-x",
                            "uid": "u-123", "domain": "codebuddy.cn"})


def test_billing_headers_carry_identity_family():
    """签到/额度头族对齐 magpie meterAsked：身份 + SaaS 归因四件套。"""
    headers = _client()._auth_headers()
    assert headers["Authorization"] == "Bearer acc-x"
    assert headers["X-User-Id"] == "u-123"
    assert headers["X-Domain"] == "codebuddy.cn"
    assert headers["X-Product"] == "SaaS"
    assert headers["X-IDE-Type"] == "WorkBuddy"


def test_billing_headers_without_uid_skip_user_header():
    """凭证缺 uid 时不发空的 X-User-Id（对齐官方：空值头不发）。"""
    client = WorkBuddyClient({"accessToken": "acc-x", "refreshToken": "ref-x"})
    headers = client._auth_headers()
    assert "X-User-Id" not in headers
    assert headers["X-Domain"] == "codebuddy.cn"     # domain 缺省走兜底


def test_refresh_headers_keep_wire_form(monkeypatch):
    """刷新链路维持 2026-10-23 实测的头形态（X-Refresh-Token + Source + Domain）。"""
    import app.platforms.workbuddy.client as wb

    captured: dict = {}

    def fake_request(method, url, headers, body=None, **kwargs):
        captured.update(headers)
        return {"code": 0, "data": {"accessToken": "acc-new", "expiresIn": 3600}}

    monkeypatch.setattr(wb, "http_request", fake_request)
    client = _client()
    assert client.refresh() is True
    assert captured["X-Refresh-Token"] == "ref-x"
    assert captured["X-Auth-Refresh-Source"] == "plugin"
    assert captured["X-Domain"] == "codebuddy.cn"
