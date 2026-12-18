"""OfficeAce 免费体验套餐的查询 / 开通路由（仅本仓库原生账号）。"""
import pytest
from fastapi import HTTPException

from app.platforms.officeace import router


class _Client:
    def __init__(self, account):
        self.account = account
        self.persisted = 0

    def _persist_safely(self):
        self.persisted += 1


def _account(platform: str = "officeace") -> dict:
    return {"id": "aid", "user_id": "uid", "platform": platform,
            "credentials": "{}"}


def test_account_rejects_non_officeace_platform(monkeypatch):
    monkeypatch.setattr(router.db, "get_account", lambda aid, uid: _account("workbuddy"))
    with pytest.raises(HTTPException) as exc:
        router._account("aid", {"id": "uid"})
    assert exc.value.status_code == 404


def test_prepare_uses_native_preview(monkeypatch):
    calls = []
    client = _Client(_account())
    monkeypatch.setattr(
        "app.services.checkin_service.make_client", lambda account: client)
    monkeypatch.setattr(router.activation, "preview",
                        lambda current, aid: calls.append((current, aid))
                        or {"status": "inactive"})

    result = router._prepare(_account(), "aid")

    assert result == {"status": "inactive"}
    assert calls == [(client, "aid")]


def test_activate_uses_native_ensure(monkeypatch):
    calls = []
    client = _Client(_account())
    monkeypatch.setattr(
        "app.services.checkin_service.make_client", lambda account: client)
    monkeypatch.setattr(router.activation, "ensure",
                        lambda current, aid, consent: calls.append(
                            (current, aid, consent)) or {"status": "activated"})

    result = router._activate(_account(), "aid", True)

    assert result == {"status": "activated"}
    assert calls == [(client, "aid", True)]