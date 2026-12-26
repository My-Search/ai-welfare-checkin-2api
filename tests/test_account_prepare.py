"""新增账号初始化（首次签到 + 额度刷新）准备态契约回归。"""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import account_prepare, checkin_service, quota_service


def _wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _clean_prepare_states():
    with account_prepare._lock:
        account_prepare._states.clear()
    yield
    with account_prepare._lock:
        account_prepare._states.clear()


def _checkin_platform(monkeypatch, account):
    monkeypatch.setattr(account_prepare.db, "get_account",
                        lambda aid, uid: account if aid == account["id"] else None)
    monkeypatch.setattr(
        account_prepare.platform_registry, "get",
        lambda key: SimpleNamespace(spec=SimpleNamespace(virtual=False, has_checkin=True)))


def test_prepare_is_observable_immediately_and_clears_after_checkin(monkeypatch):
    """start() 同步登记 preparing（无启动竞态），线程结束才清除。"""
    account = {"id": "a1", "user_id": "u1", "platform": "workbuddy", "name": "A"}
    _checkin_platform(monkeypatch, account)
    entered = threading.Event()
    release = threading.Event()
    calls: list[tuple[str, bool]] = []

    def fake_checkin(acc, *, wait=True):
        calls.append((acc["id"], wait))
        entered.set()
        release.wait(2)
        return {"ok": True, "status": "成功"}

    monkeypatch.setattr(checkin_service, "checkin_account", fake_checkin)
    monkeypatch.setattr(quota_service, "has_quota", lambda acc: True)
    monkeypatch.setattr(quota_service, "refresh_account_quota",
                        lambda acc: pytest.fail("签到已落库额度快照，不应重复刷新"))

    assert account_prepare.start("a1", "u1") is True
    assert account_prepare.is_preparing("a1") is True
    assert account_prepare.start("a1", "u1") is False  # 重复启动不重复执行
    assert entered.wait(2)
    assert account_prepare.is_preparing("a1") is True
    release.set()
    assert _wait_until(lambda: not account_prepare.is_preparing("a1"))
    assert calls == [("a1", True)]


def test_prepare_backfills_quota_when_checkin_leaves_no_snapshot(monkeypatch):
    account = {"id": "a2", "user_id": "u1", "platform": "trae", "name": "B"}
    _checkin_platform(monkeypatch, account)
    state = {"quota": False}
    refreshed: list[str] = []

    def fake_refresh(acc):
        refreshed.append(acc["id"])
        state["quota"] = True
        return {"ok": True}

    monkeypatch.setattr(checkin_service, "checkin_account",
                        lambda acc, *, wait=True: {"ok": True, "status": "成功"})
    monkeypatch.setattr(quota_service, "has_quota", lambda acc: state["quota"])
    monkeypatch.setattr(quota_service, "refresh_account_quota", fake_refresh)

    assert account_prepare.start("a2", "u1") is True
    assert _wait_until(lambda: not account_prepare.is_preparing("a2"))
    assert refreshed == ["a2"]


def test_prepare_without_checkin_only_refreshes_quota(monkeypatch):
    account = {"id": "a3", "user_id": "u1", "platform": "custom:p1", "name": "Key"}
    monkeypatch.setattr(account_prepare.db, "get_account",
                        lambda aid, uid: account if aid == "a3" else None)
    monkeypatch.setattr(checkin_service, "checkin_account",
                        lambda acc, *, wait=True: pytest.fail("自定义提供商不应签到"))
    refreshed: list[str] = []
    monkeypatch.setattr(quota_service, "refresh_account_quota",
                        lambda acc: refreshed.append(acc["id"]))

    assert account_prepare.start("a3", "u1") is True
    assert _wait_until(lambda: not account_prepare.is_preparing("a3"))
    assert refreshed == ["a3"]


def test_account_status_exposes_prepare_and_quota_fields(monkeypatch):
    from app.routers import checkin_router

    account = {"last_status": "成功", "last_ok": True, "last_credits": "10",
               "last_checkin_at": 123}
    monkeypatch.setattr(checkin_router.db, "get_account", lambda aid, uid: account)
    monkeypatch.setattr(checkin_router.account_prepare, "is_preparing", lambda aid: True)
    monkeypatch.setattr(checkin_router.quota_service, "account_refreshing", lambda aid: True)
    monkeypatch.setattr(checkin_router.checkin_service, "account_checking", lambda aid: False)

    res = asyncio.run(checkin_router.account_status("a1", user={"id": "u1"}))
    assert res["preparing"] is True
    assert res["quota_refreshing"] is True
    assert res["checking"] is False
    assert res["ok"] is True


def test_proxy_status_refresh_models_can_target_single_platform(monkeypatch):
    from app.routers import apikey_router
    from app.services.proxy import catalog, pool

    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(pool, "status", lambda uid: [])
    monkeypatch.setattr(catalog, "user_platforms", lambda uid: ("trae", "workbuddy"))
    monkeypatch.setattr(catalog, "refresh_platforms",
                        lambda uid, platforms: calls.append((uid, list(platforms))) or {})
    monkeypatch.setattr(catalog, "refresh_all", lambda uid: calls.append((uid, ["*"])) or {})
    monkeypatch.setattr(catalog, "openai_model_list", lambda uid: [])
    monkeypatch.setattr(catalog, "catalog_snapshot", lambda uid: [])

    res = asyncio.run(apikey_router.proxy_status(
        refresh_models=True, platform="trae", user={"id": "u1"}))
    assert res["models"] == []
    assert calls == [("u1", ["trae"])]

    calls.clear()
    asyncio.run(apikey_router.proxy_status(
        refresh_models=True, platform=None, user={"id": "u1"}))
    assert calls == [("u1", ["*"])]

    with pytest.raises(HTTPException) as exc:
        asyncio.run(apikey_router.proxy_status(
            refresh_models=True, platform="nope", user={"id": "u1"}))
    assert exc.value.status_code == 400