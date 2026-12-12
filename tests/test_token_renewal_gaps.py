"""续期链路缺口回归（2026-11-27 审计，对齐上游 provider 插件的续期口径）。

审计出的四处缺口：
1. ``access_expired``：到期时间未知（expiresAt=0）不能当过期；
2. 保活巡检等**主动刷新入口**必须走 ``refresh_with_cache``：上一轮刷新成功但
   落库失败时，库里还是被花掉的旧 refreshToken，直接 ``refresh()`` 会二次消费；
3. 反代侧：token 已过期但刷新只是暂时失败（网络/5xx）→ 503 ``token_stale``
   走软冷却，而不是 401 把账号硬禁用到「重新授权」；
4. 额度侧：同一情形不能标「登录已失效」。
"""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms import base  # noqa: E402
from app.platforms.base import BaseClient  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_rotations():
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()
    yield
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()


def _creds():
    return {"accessToken": "A0", "refreshToken": "R0", "expiresAt": 0}


class _Stub(BaseClient):
    platform = "stub"

    def __init__(self, creds, impl=None):
        super().__init__(creds)
        self.refresh_calls = 0
        self._impl = impl

    def refresh(self):  # pragma: no cover - 由用例注入
        self.refresh_calls += 1
        if self._impl:
            return self._impl(self)
        return False


def _rotate(c):
    c.cred.update({"accessToken": "A1", "refreshToken": "R1",
                   "expiresAt": time.time() + 3600})
    return True


def test_access_expired_distinguishes_unknown_expiry():
    assert _Stub({"accessToken": "A"}).access_expired is False
    assert _Stub({"accessToken": "A", "expiresAt": time.time() + 60}).access_expired is False
    assert _Stub({"accessToken": "A", "expiresAt": time.time() - 1}).access_expired is True


def test_refresh_with_cache_adopts_successor_without_respending():
    """刷新成功但没落库：另一个客户端再刷时必须接班，不能第二次花旧 token。"""
    spent = []

    def impl(c):
        spent.append(c.cred["refreshToken"])
        return _rotate(c)

    c1 = _Stub(dict(_creds()), impl)
    c1.account_id = "acc-1"
    assert c1.refresh_with_cache() is True
    assert spent == ["R0"]

    c2 = _Stub(dict(_creds()), impl)
    c2.account_id = "acc-1"
    assert c2.refresh_with_cache() is True
    assert c2.cred["refreshToken"] == "R1"
    assert c2.refresh_calls == 0
    assert spent == ["R0"]


def test_ensure_token_never_respends_rotation():
    spent = []

    def impl(c):
        spent.append(c.cred["refreshToken"])
        return _rotate(c)

    c1 = _Stub(dict(_creds()), impl)
    c1.account_id = "acc-1"
    assert c1.ensure_token() is True

    c2 = _Stub(dict(_creds()), impl)
    c2.account_id = "acc-1"
    assert c2.ensure_token() is True
    assert c2.cred["accessToken"] == "A1"
    assert spent == ["R0"]


def test_persist_safely_retries_transient_failure():
    attempts = []

    def boom(cred):
        attempts.append(1)
        if len(attempts) < 2:
            raise OSError("database is locked")
        return "written"

    c = _Stub(dict(_creds()))
    c.on_credentials_change = boom
    c._persist_safely()
    assert len(attempts) == 2  # 第二次成功，不再重试


def test_proxy_prepare_maps_stale_token_to_soft_error(monkeypatch):
    from app.services.proxy import dispatch as svc

    class C:
        access_expired = True

        def ensure_token(self):
            return True

        def token_dead(self):
            return False

    monkeypatch.setattr(svc, "make_client", lambda acct: C())
    with pytest.raises(svc.ProxyError) as ei:
        svc._prepare_account({"id": "a", "platform": "minimax", "credentials": "{}"})
    assert ei.value.status == 503
    assert ei.value.code == "token_stale"


def test_proxy_prepare_still_hard_fails_when_credential_rejected(monkeypatch):
    from app.services.proxy import dispatch as svc

    class C:
        access_expired = True

        def ensure_token(self):
            return False

        def token_dead(self):
            return True

    monkeypatch.setattr(svc, "make_client", lambda acct: C())
    with pytest.raises(svc.ProxyError) as ei:
        svc._prepare_account({"id": "a", "platform": "minimax", "credentials": "{}"})
    assert ei.value.status == 401
    assert ei.value.code == "account_expired"


def test_quota_reports_transient_refresh_instead_of_expired(monkeypatch):
    from app.services import quota_service

    class C:
        access_expired = True

        def ensure_token(self):
            return True

        def token_dead(self):
            return False

    monkeypatch.setattr(quota_service, "make_client", lambda acct: C())
    account = {"id": "a", "platform": "minimax", "credentials": "{}"}
    result, auth_failed = quota_service._query_quota(account)
    assert auth_failed is False
    assert not result.get("expired")
    assert "续期暂未成功" in str(result.get("error") or "")


def test_keepalive_uses_rotation_cache(monkeypatch):
    """保活巡检遇到「库里仍是旧凭证」时必须接班，不能把旧 token 再花一次。"""
    from app.services import scheduler

    creds = _creds()
    base.remember_rotation(
        f"stub:acc-1:{base.credential_fingerprint(creds)}",
        {"accessToken": "A1", "refreshToken": "R1",
         "expiresAt": time.time() + 3600})

    def must_not_refresh(c):
        raise AssertionError("保活巡检不应再次花掉旧 refreshToken")

    client = _Stub(dict(creds), must_not_refresh)
    client.account_id = "acc-1"
    monkeypatch.setattr(scheduler.checkin_service, "make_client", lambda a: client)
    monkeypatch.setattr(scheduler.checkin_service, "try_acquire", lambda: True)
    monkeypatch.setattr(scheduler.checkin_service, "release", lambda: None)
    monkeypatch.setattr(scheduler.db, "list_users", lambda: [{"id": "u1"}])
    monkeypatch.setattr(scheduler.db, "list_accounts", lambda uid: [{"id": "acc-1"}])
    monkeypatch.setattr(
        scheduler.db, "get_account",
        lambda aid, uid="": {"id": "acc-1", "name": "stub", "user_id": "u1",
                             "platform": "stub", "credentials": json.dumps(creds)})
    monkeypatch.setattr(scheduler, "_quota_expired", lambda a: False)

    refreshed, dead = scheduler.run_token_keepalive()
    assert refreshed == 1
    assert dead == 0
    assert client.cred["refreshToken"] == "R1"
