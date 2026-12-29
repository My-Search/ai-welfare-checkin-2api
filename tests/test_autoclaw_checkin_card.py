"""AutoClaw 2.6 连续签到卡片（旧 task-complete 接口下线后的签到链路）。"""
import json

from app.platforms.autoclaw import client as ac


def _client(monkeypatch, region="cn"):
    cls = ac.AutoClawIntlClient if region == "intl" else ac.AutoClawClient
    c = cls({"accessToken": "tok", "uid": "u1", "deviceId": "dev"})
    monkeypatch.setattr(c, "ensure_token", lambda: True)
    monkeypatch.setattr(c, "query_credits_detail", lambda: {
        "code": 0, "data": {"total_balance": 3800}})
    return c


def _resolver(calls, card, claim=None, claim_code=0):
    def fake(method, url, headers, body=None, timeout=30):
        calls.append((method, url, body, headers))
        if url.endswith(ac.CHECKIN_CARD_PATH):
            return card
        if url.endswith(ac.CHECKIN_CLAIM_PATH):
            return {"code": claim_code, "msg": "ok" if claim_code == 0 else "already",
                    "data": claim or {}}
        if url.endswith("/userapi/v1/user-info"):
            return {"code": 0, "data": {}}
        raise AssertionError(url)
    return fake


def test_checkin_card_claims_unclaimed_and_uses_26_headers(monkeypatch):
    calls = []
    c = _client(monkeypatch)
    fake = _resolver(
        calls,
        {"code": 0, "data": {"biz_date": "2026-12-30", "card_visible": True,
                             "claim_status": "unclaimed", "claimed_amount": 0,
                             "daily": {"streak": {"current_streak_days": 0}}}},
        {"result": "success", "claimed_amount": 300,
         "items": [{"amount": 300, "replayed": False}],
         "streak": {"current_streak_days": 1}})
    monkeypatch.setattr(ac, "http_request", fake)

    out = c.run_checkin()

    assert out["ok"] is True
    assert "获得 300 积分" in out["status"] and "连续 1 天" in out["status"]
    assert out["credits"] == "当前积分: 3800"
    claim = next(x for x in calls if x[0] == "POST" and x[1].endswith(ac.CHECKIN_CLAIM_PATH))
    assert "client_request_id" in claim[2]
    assert claim[3]["X-Version"] == "2.6.0"
    assert claim[3]["X-Request-ID"]
    assert claim[1].startswith("https://autoglm-acceleration-api.zhipuai.cn")


def test_checkin_card_already_claimed_is_done(monkeypatch):
    calls = []
    c = _client(monkeypatch)
    monkeypatch.setattr(ac, "http_request", _resolver(
        calls,
        {"code": 0, "data": {"card_visible": True, "claim_status": "claimed",
                             "claimed_amount": 300}}))
    out = c.run_checkin()
    assert out["ok"] is True and out["status"] == "今天已签到（+300 积分）"
    assert not any(x[1].endswith(ac.CHECKIN_CLAIM_PATH) for x in calls)


def test_checkin_card_hidden_is_not_a_failure(monkeypatch):
    calls = []
    c = _client(monkeypatch)
    monkeypatch.setattr(ac, "http_request", _resolver(
        calls, {"code": 0, "data": {"card_visible": False}}))
    out = c.run_checkin()
    assert out["ok"] is True and out["status"] == "当前没有签到活动"


def test_checkin_card_falls_back_to_cn_host_when_primary_fails(monkeypatch):
    calls = []
    c = _client(monkeypatch)

    def fake(method, url, headers, body=None, timeout=30):
        calls.append(url)
        if url.startswith(ac.CHECKIN_CN_FALLBACK_BASE):
            return {"code": 0, "data": {"card_visible": True,
                                        "claim_status": "claimed",
                                        "claimed_amount": 200}}
        raise ac.PlatformError("primary down")

    monkeypatch.setattr(ac, "http_request", fake)
    out = c.run_checkin()
    assert out["ok"] is True and "+200" in out["status"]
    assert calls[0].startswith("https://autoglm-acceleration-api.zhipuai.cn")
    assert calls[1].startswith(ac.CHECKIN_CN_FALLBACK_BASE)


def test_checkin_claim_already_claimed_code_is_done(monkeypatch):
    calls = []
    c = _client(monkeypatch)
    monkeypatch.setattr(ac, "http_request", _resolver(
        calls,
        {"code": 0, "data": {"card_visible": True, "claim_status": "unclaimed"}},
        claim_code=650304))
    out = c.run_checkin()
    assert out["ok"] is True and out["status"] == "今天已签到"


def test_checkin_expired_token_is_reported(monkeypatch):
    calls = []
    c = _client(monkeypatch)
    monkeypatch.setattr(ac, "http_request", _resolver(
        calls, {"_status": 401, "code": 410000, "msg": "unauthorized"}))
    out = c.run_checkin()
    assert out["ok"] is False and "登录态已过期" in out["status"]


def test_checkin_intl_uses_global_host_and_version(monkeypatch):
    calls = []
    c = _client(monkeypatch, region="intl")
    monkeypatch.setattr(ac, "http_request", _resolver(
        calls,
        {"code": 0, "data": {"card_visible": True, "claim_status": "claimed",
                             "claimed_amount": 100}}))
    out = c.run_checkin()
    assert out["ok"] is True
    card = calls[0]
    assert card[1].startswith("https://autoglm-api.autoglm.ai")
    assert card[3]["X-Version"] == "2.6.1"
