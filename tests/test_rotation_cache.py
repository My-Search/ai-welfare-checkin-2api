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
