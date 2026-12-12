"""一次性 refreshToken 的「继任者」缓存回归（minimax / codearts）。

上游轮换语义：旧 refreshToken 换一次即作废。若换回来的新凭证**没落库**
（Windows 上库文件被占用、写盘失败），下一个请求读到的还是旧 token，再刷一次
就会 invalid_grant / `the refresh token has been used`，账号被登出。
本文件锁住「不重复花同一个 token」这条行为。
"""
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms import base  # noqa: E402
from app.platforms.base import PlatformError  # noqa: E402
from app.platforms.codearts import client as ca_client  # noqa: E402
from app.platforms.codearts import oauth as ca_oauth  # noqa: E402
from app.platforms.minimax import client as mm_client  # noqa: E402
from app.platforms.minimax import oauth as mm_oauth  # noqa: E402
from app.platforms.minimax import constants as mm_const  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_rotations():
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()
    yield
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()


def _mm_creds():
    return {"accessToken": "A0", "refreshToken": "R0", "expiresAt": 0}


def test_minimax_reuses_rotation_after_lost_write(monkeypatch):
    """刷新成功但新凭证没落库：同进程后续请求直接接班，不再花旧 token。"""
    spent = []

    def fake_refresh(site, token):
        spent.append(token)
        return {"accessToken": "A1", "refreshToken": "R1",
                "expiresAt": time.time() + 3600, "subject": "s"}

    monkeypatch.setattr(mm_oauth, "refresh_access", fake_refresh)

    c1 = mm_client.MiniMaxClient(dict(_mm_creds()))
    assert c1.refresh() is True
    assert c1.cred["refreshToken"] == "R1"

    # 第二个客户端读到的仍是旧凭证（模拟落库失败 / 另一处没读到新值）
    c2 = mm_client.MiniMaxClient(dict(_mm_creds()))
    assert c2.refresh() is True
    assert c2.cred["refreshToken"] == "R1"
    assert c2.cred["accessToken"] == "A1"
    assert c2.cred.get("_refresh_rejected") is False
    assert spent == ["R0"]


def test_minimax_dead_refresh_forgets_rotation(monkeypatch):
    """被上游明确拒绝（invalid_grant）时丢掉继任者，并标登录失效。"""
    def dead(site, token):
        raise PlatformError(
            f"MiniMax 刷新失败：{mm_const.DEAD_REFRESH_ERROR}（请重新登录）")

    monkeypatch.setattr(mm_oauth, "refresh_access", dead)
    creds = _mm_creds()
    c = mm_client.MiniMaxClient(dict(creds))
    key = c._rotation_key(creds["refreshToken"])
    assert c.refresh() is False
    assert c.cred.get("_refresh_rejected") is True
    assert base.recall_rotation(key) is None


def test_minimax_transient_error_keeps_rotation(monkeypatch):
    """瞬时失败不写进缓存，也不清掉已有继任者。"""
    base.remember_rotation(
        f"minimax:{mm_const.site_of('minimax')['id']}\nR0",
        {"accessToken": "A1", "refreshToken": "R1",
         "expiresAt": time.time() + 60},
    )

    def boom(site, token):
        raise PlatformError("MiniMax 刷新失败：HTTP 502")

    monkeypatch.setattr(mm_oauth, "refresh_access", boom)
    c = mm_client.MiniMaxClient(dict(_mm_creds()))
    assert c.refresh() is True          # 直接接班，不走网络
    assert c.cred["accessToken"] == "A1"


def _ca_creds():
    return {"accessToken": "A0", "refreshToken": "R0",
            "code_verifier": "V0", "expiresAt": 0}


def test_codearts_reuses_rotation_after_lost_write(monkeypatch):
    spent = []

    def fake_refresh(cred):
        spent.append(cred.get("refreshToken"))
        nxt = dict(cred)
        nxt.update({"accessToken": "A1", "refreshToken": "R1",
                    "code_verifier": "V1", "expiresAt": time.time() + 3600})
        return nxt

    monkeypatch.setattr(ca_oauth, "refresh_credential", fake_refresh)

    c1 = ca_client.CodeArtsClient(dict(_ca_creds()))
    assert c1.refresh() is True
    assert c1.cred["refreshToken"] == "R1"

    c2 = ca_client.CodeArtsClient(dict(_ca_creds()))
    assert c2.refresh() is True
    assert c2.cred["refreshToken"] == "R1"
    assert spent == ["R0"]


def test_codearts_used_token_error_forgets(monkeypatch):
    def used(cred):
        raise PlatformError(
            "CodeArts token 请求失败: HTTP 400 "
            '{"error_code": "STS5.1806", '
            '"error_msg": "invalid refresh token: \'the refresh token has been used\'"}'
            "（请重新登录）")

    monkeypatch.setattr(ca_oauth, "refresh_credential", used)
    c = ca_client.CodeArtsClient(dict(_ca_creds()))
    key = c._rotation_key(_ca_creds())
    assert c.refresh() is False
    assert c.cred.get("_refresh_rejected") is True
    assert base.recall_rotation(key) is None


# ── 通用层：BaseClient.ensure_token 对所有平台生效 ─────────────────────────
class _DummyClient(base.BaseClient):
    """最小可刷新客户端：refresh 一次就把 accessToken 前进一格。"""

    platform = "dummy"
    refresh_margin = 60

    def __init__(self, creds, on_change=None):
        super().__init__(creds, on_change)
        self.calls = 0

    def refresh(self) -> bool:
        self.calls += 1
        self.cred.update({"accessToken": f"A{self.calls}",
                          "expiresAt": time.time() + 3600})
        return True


def _old_creds():
    return {"accessToken": "A0", "refreshToken": "R0", "expiresAt": 0}


def test_base_adopts_rotation_when_write_failed():
    """落库抛异常也不炸请求；下一个客户端直接接班，不再花一次 refreshToken。"""
    def boom(_cred):
        raise RuntimeError("database is locked")

    c1 = _DummyClient(_old_creds(), boom)
    c1.account_id = "acc-1"
    assert c1.ensure_token() is True
    assert c1.cred["accessToken"] == "A1"
    assert c1.calls == 1

    # 模拟进程内下一个请求读到库里的旧凭证
    c2 = _DummyClient(_old_creds(), boom)
    c2.account_id = "acc-1"
    assert c2.ensure_token() is True
    assert c2.cred["accessToken"] == "A1"
    assert c2.calls == 0


def test_base_persist_failure_is_logged_not_raised():
    calls = []

    def boom(cred):
        calls.append(cred)
        raise RuntimeError("disk full")

    c = _DummyClient(_old_creds(), boom)
    c.account_id = "acc-2"
    assert c.ensure_token() is True       # 不抛
    assert len(calls) == 3                # 短退避重试 3 次后认输
    assert c.cred["accessToken"] == "A1"


def test_loomy_marks_refresh_rejected():
    """Loomy 无续期接口：过期后应报「请重新授权」，不是无限重试。"""
    from app.platforms.loomy.client import LoomyClient
    c = LoomyClient({"accessToken": "sess", "expiresAt": 0})
    assert c.refresh() is False
    assert c.cred.get("_refresh_rejected") is True


# ── refresh_now：401 后的强制刷新（与 ensure_token 同一套保护） ──────────────
class _ReloadingClient(_DummyClient):
    """第一次 reload 时拿到「别的线程刚换好的」token，之后没有新值。"""

    def __init__(self, creds, fresh=None, on_change=None):
        super().__init__(creds, on_change)
        self._fresh = fresh

    def reload_credentials(self) -> bool:
        if self._fresh is None:
            return False
        self.cred.update(self._fresh)
        self._fresh = None
        return True


def test_refresh_now_forces_even_when_not_expiring():
    """上游 401 拒绝时 token 可能还没到 expiresAt：强制刷新必须真的去刷。"""
    c = _DummyClient({"accessToken": "A0", "refreshToken": "R0",
                      "expiresAt": time.time() + 3600})
    c.account_id = "acc-now-1"
    assert c.ensure_token() is True
    assert c.calls == 0                    # 未临期，ensure_token 不动
    assert c.refresh_now() is True
    assert c.calls == 1
    assert c.cred["accessToken"] == "A1"


def test_refresh_now_adopts_token_rotated_by_other_thread():
    """401 时别的线程/进程刚换过 token：直接接班，不再消费一次 refreshToken。"""
    c = _ReloadingClient({"accessToken": "A0", "refreshToken": "R0",
                          "expiresAt": 0},
                         fresh={"accessToken": "A9",
                                "expiresAt": time.time() + 3600})
    c.account_id = "acc-now-2"
    assert c.refresh_now() is True
    assert c.cred["accessToken"] == "A9"
    assert c.calls == 0


def test_refresh_now_persists_and_feeds_rotation_cache():
    """强制刷新同样落库、同样进继任者缓存：后续读到的旧凭证直接接班。"""
    written = []
    c = _DummyClient(_old_creds(), written.append)
    c.account_id = "acc-now-3"
    assert c.refresh_now() is True
    assert written and written[-1]["accessToken"] == "A1"

    c2 = _DummyClient(_old_creds(), written.append)
    c2.account_id = "acc-now-3"
    assert c2.refresh_now() is True
    assert c2.cred["accessToken"] == "A1"
    assert c2.calls == 0


def test_workbuddy_retry_uses_shared_forced_refresh(monkeypatch):
    """workbuddy 的 401 重发走 refresh_now（不再直接调 refresh 绕开保护）。"""
    from app.platforms.workbuddy import proxy as wb_proxy

    class FakeClient:
        def __init__(self):
            self.cred = {"accessToken": "A0", "refreshToken": "R0"}
            self.calls = 0

        def refresh_now(self) -> bool:
            self.calls += 1
            self.cred = {"accessToken": "A1", "refreshToken": "R1"}
            return True

    fake = FakeClient()
    monkeypatch.setattr("app.services.checkin_service.make_client",
                        lambda account: fake)
    account = {"platform": "workbuddy",
               "_cred": {"accessToken": "A0", "refreshToken": "R0"}}
    assert wb_proxy._refresh_for_retry(account) == "A1"
    assert fake.calls == 1
    assert account["_cred"]["accessToken"] == "A1"


def test_workbuddy_retry_failure_keeps_credentials(monkeypatch):
    from app.platforms.workbuddy import proxy as wb_proxy

    class FakeClient:
        cred = {"accessToken": "A0", "refreshToken": "R0"}

        def refresh_now(self) -> bool:
            return False

    monkeypatch.setattr("app.services.checkin_service.make_client",
                        lambda account: FakeClient())
    account = {"platform": "workbuddy",
               "_cred": {"accessToken": "A0", "refreshToken": "R0"}}
    assert wb_proxy._refresh_for_retry(account) == ""
    assert account["_cred"]["accessToken"] == "A0"
