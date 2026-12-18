"""Magpie 额度归一与鉴权写回的回归测试（纯 Python，不启动 sidecar）。"""
import json

from app.plugin_runtime.bridge import normalize_usage
from app.plugin_runtime.magpie import accounts as magpie_accounts
from app.plugin_runtime.magpie import bridge as magpie_bridge


def test_normalize_usage_accepts_balance_only_window():
    """AutoClaw 只返回 ``balance`` 的预付余额窗口，不能因缺少 capacity 被丢掉。"""
    raw = {
        "balance": "6,300 积分",
        "windows": [
            {"name": "积分余额", "balance": 6300, "unit": "积分",
             "runsOutAt": "2026-12-17T16:02:37.000Z", "runsOut": 1100},
            {"name": "活动积分", "used": 0, "aside": True, "display": "剩 4,900"},
        ],
    }
    parsed = normalize_usage(raw, used_is_percent=True)
    assert parsed["ok"] is True and parsed["quota_parsed"] is True
    assert parsed["remaining"] == 6300.0
    assert parsed["capacity"] == 0.0
    assert parsed["error"] == ""
    assert parsed["segments"] == [
        {"remaining": 6300.0, "capacity": 0.0, "source": "积分余额"}]


def test_normalize_usage_parses_formatted_top_level_balance():
    parsed = normalize_usage({"balance": "1,234.5 积分", "windows": []},
                             used_is_percent=True)
    assert parsed["ok"] is True and parsed["quota_parsed"] is True
    assert parsed["remaining"] == 1234.5
    assert parsed["segments"][0]["source"] == "额度"


def test_magpie_parse_usage_unwraps_balance_payload():
    parsed = magpie_bridge.parse_usage(
        {"magpie": {"balance": "300 积分",
                    "windows": [{"name": "积分余额", "balance": 300}]}})
    assert parsed["ok"] is True and parsed["remaining"] == 300.0


def test_account_view_reports_token_expiry_from_auth_ms():
    cred = {
        "accessToken": "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "magpieProvider": "autoclaw-cn",
        "magpieAccount": "slot-1",
        "magpieUid": "uid-1",
        "magpieAuth": {"type": "oauth", "access": "token",
                       "expires": 1797601981000},
    }
    view = magpie_bridge.account_view({"credentials": cred})
    assert view["token_expires_at"] == 1797601981.0
    assert view["magpieProvider"] == "autoclaw-cn"
    assert "…" in view["token_masked"]


def test_sync_auth_from_runtime_writes_renewed_auth(monkeypatch):
    old_auth = {"type": "oauth", "access": "old-access", "refresh": "old-rt",
                "expires": 1797601980000, "uid": "uid-1"}
    new_auth = {"type": "oauth", "access": "new-access", "refresh": "new-rt",
                "expires": 1797601981000, "uid": "uid-1"}
    monkeypatch.setattr(
        magpie_accounts, "auth_slots",
        lambda provider: {"slot-1": new_auth} if provider == "autoclaw-cn" else {})
    saved = []
    client = magpie_bridge.MagpieClient({
        "accessToken": "old-access",
        "magpieProvider": "autoclaw-cn",
        "magpieAccount": "slot-1",
        "magpieUid": "uid-1",
        "magpieAuth": old_auth,
    }, on_credentials_change=lambda cred: saved.append(json.loads(json.dumps(cred))))

    client._sync_auth_from_runtime()

    assert saved and saved[-1]["accessToken"] == "new-access"
    assert saved[-1]["magpieAuth"] == new_auth
    assert saved[-1]["magpieUid"] == "uid-1"
    # 相同鉴权不重复写库
    client._sync_auth_from_runtime()
    assert len(saved) == 1