"""ZCode 活动套餐领取接口契约：结构化结果、门禁语义与签到结果透传。"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.platforms.zcode import router
from app.platforms.zcode.client import ZCodeClient
from app.platforms.zcode.protocol import billing
from app.services import scheduler


def _account():
    return {
        "id": "a1", "user_id": "u1", "platform": "zcode", "name": "ZCode 测试号",
        "credentials": json.dumps({"zcodejwttoken": "jwt-x"}),
    }


def test_preview_auto_claim_only_when_guard_allows(monkeypatch):
    monkeypatch.setattr(router.db, "get_account",
                        lambda aid, uid: _account())
    monkeypatch.setattr(router.config, "ZCODE_ACTIVATION_REPORT", False)
    monkeypatch.setattr(router.config, "ZCODE_AUTO_CLAIM", True)
    monkeypatch.setattr(router.zcode_billing, "discover_plans",
                        lambda jwt, profile: [
                            {"plan_id": "p1", "name": "特别活动", "grants": []}])
    monkeypatch.setattr(router.zcode_billing, "captcha_config",
                        lambda: {"sceneId": "s1", "region": "sgp"})
    monkeypatch.setattr(router.zcode_captcha, "available", lambda: True)

    for guard, expected in ((False, True), (True, False), (None, False)):
        monkeypatch.setattr(router.zcode_billing, "claim_guard_state",
                            lambda timeout=8, g=guard: g)
        res = asyncio.run(router.claim_preview("a1", user={"id": "u1"}))
        assert res["auto_captcha"] is expected
        assert res["claim_guard"] is guard
        assert res["plans"][0]["name"] == "特别活动"


def test_claim_auto_rejects_when_guard_enabled(monkeypatch):
    monkeypatch.setattr(router.db, "get_account",
                        lambda aid, uid: _account())
    monkeypatch.setattr(router.config, "ZCODE_AUTO_CLAIM", True)
    monkeypatch.setattr(router.zcode_billing, "claim_guard_state",
                        lambda timeout=8: True)
    from app.services import checkin_service
    monkeypatch.setattr(
        checkin_service, "checkin_account",
        lambda account: pytest.fail("门禁开启时不应触发签到领取路径"))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(router.claim_auto({"account_id": "a1"},
                                      user={"id": "u1"}))
    assert exc.value.status_code == 400
    assert "安全校验" in exc.value.detail


def test_claim_auto_returns_structured_claimed_and_failed(monkeypatch):
    monkeypatch.setattr(router.db, "get_account",
                        lambda aid, uid: _account())
    monkeypatch.setattr(router.config, "ZCODE_AUTO_CLAIM", True)
    monkeypatch.setattr(router.zcode_billing, "claim_guard_state",
                        lambda timeout=8: False)
    from app.services import checkin_service
    monkeypatch.setattr(
        checkin_service, "checkin_account",
        lambda account: {
            "ok": True, "status": "领取 1 个活动套餐：活动A；1 个失败",
            "credits": "100", "claimed": ["活动A"],
            "failed": ["活动B（不符合领取条件）"],
        })

    res = asyncio.run(router.claim_auto({"account_id": "a1"},
                                        user={"id": "u1"}))
    assert res["claimed"] == ["活动A"]
    assert res["failed"] == ["活动B（不符合领取条件）"]
    assert res["credits"] == "100"


def test_checkin_result_carries_structured_claim_lists(monkeypatch):
    from app.platforms.zcode import protocol as _protocol  # noqa: F401
    from app.services import checkin_service, quota_service

    monkeypatch.setattr(router.config, "ZCODE_AUTO_CLAIM", True)
    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: [
                            {"plan_id": "p1", "name": "活动A", "priority": 1,
                             "grants": [{"name": "GLM", "units": 100.0,
                                         "period": "one_time"}]},
                            {"plan_id": "p2", "name": "活动B", "priority": 1,
                             "grants": []},
                        ])
    monkeypatch.setattr(billing, "claim_guard_state",
                        lambda timeout=8: False)

    def claim(token, plan_id, param, region, profile, skip_captcha=False):
        if plan_id == "p1":
            return {"plan_id": "p1"}
        raise billing.ZCodeBillingError("上游业务错误 code=1004", code=1004)

    monkeypatch.setattr(billing, "claim_plan", claim)
    monkeypatch.setattr(
        checkin_service.platforms, "get",
        lambda key: SimpleNamespace(
            spec=SimpleNamespace(has_checkin=True, virtual=False)))
    monkeypatch.setattr(
        checkin_service, "make_client",
        lambda account: ZCodeClient({"zcodejwttoken": "jwt-x"}))
    monkeypatch.setattr(checkin_service.db, "set_account_result",
                        lambda *a, **k: None)
    monkeypatch.setattr(checkin_service.db, "add_log",
                        lambda *a, **k: None)
    monkeypatch.setattr(checkin_service.db, "get_account",
                        lambda *a, **k: None)
    monkeypatch.setattr(quota_service, "refresh_account_quota",
                        lambda account: {})

    res = checkin_service.checkin_account(_account())
    assert res["ok"] is True
    assert res["claimed"] == ["活动A"]
    assert len(res["failed"]) == 1 and "活动B" in res["failed"][0]


def test_guarded_discovery_is_not_reported_as_success(monkeypatch):
    monkeypatch.setattr(router.config, "ZCODE_AUTO_CLAIM", True)
    monkeypatch.setattr(billing, "discover_plans",
                        lambda token, profile=None: [
                            {"plan_id": "p1", "name": "特别活动",
                             "priority": 1, "grants": []}])
    monkeypatch.setattr(billing, "claim_guard_state",
                        lambda timeout=8: True)
    monkeypatch.setattr(
        billing, "claim_plan",
        lambda *a, **k: pytest.fail("门禁开启时不应尝试领取"))

    res = ZCodeClient({"zcodejwttoken": "jwt-x"}).run_checkin()
    assert res["ok"] is False
    assert res["settled"] is True
    assert res["claimed"] == [] and res["failed"] == []
    assert "仅官方客户端" in res["status"]


def test_settled_result_clears_zcode_recheck():
    scheduler._zcode_recheck.clear()
    account = {"id": "zcode-a1", "platform": "zcode"}
    scheduler.note_zcode_recheck(
        account, {"ok": True, "status": "当前无可领活动套餐", "recheck": True})
    assert "zcode-a1" in scheduler._zcode_recheck
    scheduler.note_zcode_recheck(
        account, {"ok": False, "settled": True, "status": "仅官方客户端可领"})
    assert "zcode-a1" not in scheduler._zcode_recheck