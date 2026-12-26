"""上游对齐回归（magpie 2026-12-26：workbuddy 0.2.90 renewedRefused）。

0.2.90（2c5da1e）：「续期刚换来的 token 又被 401（invalid_token）拒绝」不再
立刻判登录失效——
- 先保留账号（``auth_kept`` → 池层短冷却换号），等 1/2/4/8/16 分钟后再续期；
- 等待期内不再续期（不白花 refreshToken）；同一等待期内的并发拒绝只计一次；
- 连续 6 次（``RENEWED_REFUSED_MOST``）才「需要重新登录」（不再续期→判死）；
- 一次正常回答清零；重新登录换了 accessToken 从头计；
- 裸 401（无 invalid_token 挑战）与 0.2.89 口径一致：不计数、只保留账号。
"""
import asyncio
import json
import time

import pytest

from app.platforms.workbuddy import proxy as wproxy
from app.services.proxy import pool

_INVALID_CHALLENGE = 'Bearer realm="copilot", error="invalid_token"'
_BODY = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}


class _Resp:
    def __init__(self, status_code=200, text="", lines=(), headers=None):
        self.status_code = status_code
        self._text = text
        self._lines = list(lines)
        self.headers = headers or {}

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def stream(self, method, url, timeout=None, **kwargs):
        self.requests.append({"url": url, "headers": kwargs.get("headers")})
        return self.responses.pop(0)


def _sse(text="hi"):
    chunk = json.dumps({"choices": [{"delta": {"content": text}}]},
                       ensure_ascii=False)
    return [f"data: {chunk}", "", "data: [DONE]", ""]


def _challenge():
    return _Resp(401, text="x", headers={"www-authenticate": _INVALID_CHALLENGE})


def _account(aid: str) -> dict:
    return {"id": aid, "user_id": "u", "platform": "workbuddy",
            "_cred": {"accessToken": "old", "refreshToken": "rt"}}


def _call_stream(account: dict, token: str = "old") -> None:
    async def run():
        async for _ in wproxy.stream_chat(account, _BODY, token):
            pass
    asyncio.run(run())


@pytest.fixture(autouse=True)
def _clean_renewed_refused():
    wproxy._renewed_refused.clear()
    yield
    wproxy._renewed_refused.clear()


def test_wait_schedule_matches_upstream():
    """等待 1/2/4/8/16 分钟（60s·2^(n-1)），上限 30 分钟。"""
    assert [wproxy._renewed_refused_wait(n) for n in range(1, 6)] == \
        [60, 120, 240, 480, 960]
    assert wproxy.RENEWED_REFUSED_MOST == 6
    assert wproxy.RENEWED_REFUSED_WAIT_MAX == 30 * 60
    assert wproxy._renewed_refused_wait(9) == 30 * 60


def test_first_refusal_after_renewal_keeps_account(monkeypatch):
    """续期重发后仍带 invalid_token 挑战：首次保留账号（auth_kept）并计数 1。"""
    account = _account("wb-rr-first")
    calls = []

    def fake_refresh(acc):
        calls.append(acc["id"])
        return "new-tok"

    monkeypatch.setattr(wproxy, "_refresh_for_retry", fake_refresh)
    monkeypatch.setattr(wproxy.http, "get_client",
                        lambda: _FakeClient([_challenge(), _challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account)
    assert ei.value.status == 401
    assert ei.value.auth_kept is True
    assert calls == ["wb-rr-first"]
    h = wproxy._renewed_refused["wb-rr-first"]
    assert h["n"] == 1 and h["ended"] is False
    assert h["access"] == "new-tok"
    assert h["asked"] == {"a chat"}
    assert h["until"] == pytest.approx(time.time() + 60, abs=5)


def test_wait_window_does_not_renew_again(monkeypatch):
    """等待期内再遇 401：不再续期（不白花 refreshToken），仍保留账号、不计数。"""
    account = _account("wb-rr-held")
    wproxy._renewed_refused["wb-rr-held"] = {
        "n": 1, "ended": False, "access": "new-tok",
        "asked": {"a chat"}, "until": time.time() + 60,
    }
    calls = []
    monkeypatch.setattr(wproxy, "_refresh_for_retry",
                        lambda acc: calls.append(1) or "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _FakeClient([_challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account, "new-tok")
    assert ei.value.auth_kept is True
    assert calls == []
    assert wproxy._renewed_refused["wb-rr-held"]["n"] == 1


def test_wait_elapsed_renews_again_and_counts_second(monkeypatch):
    """等待期满后再续期；又 401 → 第 2 次，等待翻倍到 120s。"""
    account = _account("wb-rr-second")
    wproxy._renewed_refused["wb-rr-second"] = {
        "n": 1, "ended": False, "access": "new-tok",
        "asked": {"a chat"}, "until": time.time() - 1,
    }
    calls = []
    monkeypatch.setattr(wproxy, "_refresh_for_retry",
                        lambda acc: calls.append(1) or "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client",
                        lambda: _FakeClient([_challenge(), _challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account, "new-tok")
    assert ei.value.auth_kept is True
    assert calls == [1]
    h = wproxy._renewed_refused["wb-rr-second"]
    assert h["n"] == 2 and h["ended"] is False
    assert h["until"] == pytest.approx(time.time() + 120, abs=5)


def test_six_in_a_row_need_sign_in(monkeypatch):
    """连续 6 次续期后仍被拒 → 第 6 次判登录失效（auth_kept=False），记录 ended。"""
    account = _account("wb-rr-six")
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    for n in range(1, 7):
        monkeypatch.setattr(wproxy.http, "get_client",
                            lambda: _FakeClient([_challenge(), _challenge()]))
        if n > 1:
            wproxy._renewed_refused["wb-rr-six"]["until"] = time.time() - 1
        with pytest.raises(wproxy.UpstreamError) as ei:
            _call_stream(account, "new-tok")
        assert ei.value.auth_kept is (n < 6)
    h = wproxy._renewed_refused["wb-rr-six"]
    assert h["n"] == 6 and h["ended"] is True
    assert h["until"] == float("inf")


def test_ended_account_is_not_renewed_any_more(monkeypatch):
    """已判需重新登录：后续 401 直接判死，不再续期。"""
    account = _account("wb-rr-ended")
    wproxy._renewed_refused["wb-rr-ended"] = {
        "n": 6, "ended": True, "access": "old",
        "asked": {"a chat"}, "until": float("inf"),
    }
    calls = []
    monkeypatch.setattr(wproxy, "_refresh_for_retry",
                        lambda acc: calls.append(1) or "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _FakeClient([_challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account)
    assert ei.value.auth_kept is False
    assert calls == []


def test_new_sign_in_starts_count_afresh(monkeypatch):
    """重新登录换了 accessToken：旧计数作废，从第 1 次重新计（上游 anewHeld）。"""
    account = _account("wb-rr-relogin")
    wproxy._renewed_refused["wb-rr-relogin"] = {
        "n": 6, "ended": True, "access": "old",
        "asked": {"a chat"}, "until": float("inf"),
    }
    account["_cred"]["accessToken"] = "again"
    calls = []
    monkeypatch.setattr(wproxy, "_refresh_for_retry",
                        lambda acc: calls.append(1) or "newer-tok")
    monkeypatch.setattr(wproxy.http, "get_client",
                        lambda: _FakeClient([_challenge(), _challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account, "again")
    assert ei.value.auth_kept is True
    assert calls == [1]
    h = wproxy._renewed_refused["wb-rr-relogin"]
    assert h["n"] == 1 and h["ended"] is False and h["access"] == "newer-tok"


def test_good_answer_clears_refusal_count(monkeypatch):
    """一次正常回答（res.ok）：清掉拒绝记录（上游 accepted）。"""
    account = _account("wb-rr-ok")
    wproxy._renewed_refused["wb-rr-ok"] = {
        "n": 2, "ended": False, "access": "old",
        "asked": {"a chat"}, "until": time.time() + 60,
    }
    monkeypatch.setattr(wproxy.http, "get_client",
                        lambda: _FakeClient([_Resp(200, lines=_sse("hi"))]))

    _call_stream(account)
    assert "wb-rr-ok" not in wproxy._renewed_refused


def test_bare_401_does_not_count(monkeypatch):
    """裸 401（无 invalid_token 挑战）：维持 0.2.89 口径——不计数、只保留账号。"""
    account = _account("wb-rr-bare")
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client", lambda: _FakeClient([
        _Resp(401, text="bare"), _Resp(401, text="bare"),
    ]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        _call_stream(account)
    assert ei.value.auth_kept is True
    assert wproxy._renewed_refused == {}


def test_simultaneous_refusals_count_once():
    """同一等待期内的并发拒绝只计一次（不会瞬间刷满 6 次）。"""
    account = _account("wb-rr-burst")
    v1 = wproxy.note_refused_after_renewal(account, "new-tok")
    v2 = wproxy.note_refused_after_renewal(account, "new-tok")
    v3 = wproxy.note_refused_after_renewal(account, "new-tok")
    assert (v1["n"], v2["n"], v3["n"]) == (1, 1, 1)
    assert wproxy._renewed_refused["wb-rr-burst"]["n"] == 1


def test_collect_chat_has_same_semantics(monkeypatch):
    """非流式聚合路径同语义：首次续期后被拒保留账号、计数 1。"""
    account = _account("wb-rr-collect")
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")
    monkeypatch.setattr(wproxy.http, "get_client",
                        lambda: _FakeClient([_challenge(), _challenge()]))

    with pytest.raises(wproxy.UpstreamError) as ei:
        asyncio.run(wproxy.collect_chat(account, _BODY, "old"))
    assert ei.value.auth_kept is True
    assert wproxy._renewed_refused["wb-rr-collect"]["n"] == 1


def test_service_soft_rate_until_six_then_session_dead(monkeypatch, tmp_path):
    """service 落地：前 5 次续期后被拒 → 短冷却不禁用；第 6 次 → 硬禁用。"""
    from app import config
    from app.platforms import available_platforms, installed
    from app.services.proxy import service

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    installed.save_installed([p.key for p in available_platforms()])

    aid = "wb-rr-svc"
    account = {
        "id": aid, "user_id": "u-rr", "platform": "workbuddy",
        "credentials": json.dumps({
            "accessToken": "acc-x", "refreshToken": "ref-x", "uid": "u-123",
            "domain": "codebuddy.cn", "expiresAt": time.time() + 3 * 86400}),
        "enabled": 1, "proxy_enabled": 1,
    }
    monkeypatch.setattr(wproxy, "_refresh_for_retry", lambda acc: "new-tok")

    async def run():
        return await service._run_once("workbuddy", account, dict(_BODY),
                                       stream=True, user_id="u-rr")

    try:
        for n in range(1, 7):
            monkeypatch.setattr(wproxy.http, "get_client",
                                lambda: _FakeClient([_challenge(), _challenge()]))
            if n > 1:
                wproxy._renewed_refused[aid]["until"] = time.time() - 1
            result = asyncio.run(run())
            if n < 6:
                assert result["kind"] == pool.ERR_SOFT_RATE
                assert pool.account_state(aid)["disabled"] is False
            else:
                assert result["kind"] == pool.ERR_SESSION_DEAD
                assert pool.account_state(aid)["disabled"] is True
    finally:
        wproxy._renewed_refused.pop(aid, None)
        with pool._lock:
            pool._entries.pop(aid, None)