"""上游对齐修复回归（magpie 2026-12-26：workbuddy 0.2.89 / trae 0.2.97）。

- workbuddy 0.2.89（plugins#2156）：12153 是**所有**刷新失败的通用码，只有
  文案明确 invalid_grant / revoked 才算登录态结束，其余保留凭证等重试。
- trae 0.2.97（plugins#2998）：Trae CN 4011 + access_rejected 不是限流，
  是「非官方 App 请求」的确定性拒绝——不按限流短冷却、文案要说明
  等待/重登/换号都无用。
"""
import json
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from app import config as _config
from app import db
from app.db import core as _db_core
from app.services.proxy import delivery, pool

TMP = Path(tempfile.mkdtemp(prefix="upsync-test-"))


def _close_thread_conn():
    conn = getattr(_db_core._local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _db_core._local.conn = None


def _reset_pool():
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()


@pytest.fixture(autouse=True)
def _temp_db(monkeypatch):
    """独立临时 SQLite + 干净状态机：这些用例要造真实账号（blocking_reason
    走 db.list_accounts），必须在临时库里做，不能碰 data/checkin.db。"""
    monkeypatch.setattr(_config, "DATA_DIR", TMP)
    monkeypatch.setattr(_config, "DB_PATH", TMP / "t.db")
    monkeypatch.setattr(_config, "AUTHS_DIR", TMP / "auths")
    monkeypatch.setattr(_config, "LOG_DIR", TMP / "logs")
    _close_thread_conn()
    db.init_db()
    _reset_pool()
    yield
    _reset_pool()
    _close_thread_conn()


@pytest.fixture()
def uid():
    name = f"ups-{uuid.uuid4().hex[:8]}"
    db.create_user(name, "x", is_admin=1)
    with db.db() as c:
        return c.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]


def _trae_account(uid_, name="trae-ups"):
    return db.create_account(uid_, "trae", name, name,
                             {"accessToken": "t"}, None, enabled=1)


# ---------------------------------------------------------------------------
# Trae 4011 + access_rejected（magpie 0.2.97，plugins#2998）
# ---------------------------------------------------------------------------
def test_trae_access_rejected_is_not_soft_rate():
    body = json.dumps({"code": 4011, "message": "access_rejected [U002]"})
    assert pool.classify(200, body, "trae") == pool.ERR_APP_REFUSED
    # 不带 access_rejected 的 4011 仍按限流（语义不变，别误伤真限流）
    plain = json.dumps({"code": 4011, "message": "too many requests"})
    assert pool.classify(200, plain, "trae") == pool.ERR_SOFT_RATE
    # 文案大小写无关
    mixed = json.dumps({"code": 4011, "message": "ACCESS_REJECTED [U002]"})
    assert pool.classify(200, mixed, "trae") == pool.ERR_APP_REFUSED


def test_access_rejected_cooldown_is_30min(uid):
    """确定性拒绝按 30 分钟冷却（上游 Retry-After 1800），不按 30s 翻倍空打。"""
    aid = _trae_account(uid)
    pool.note_error(aid, pool.ERR_APP_REFUSED, platform="trae",
                    user_id=uid, model="seed-code-pro-0430")
    me = pool._model_store(pool.CH_SOLO).get((aid, "seed-code-pro-0430"))
    assert me is not None
    assert 25 * 60 < me["until"] - time.time() <= 31 * 60
    assert me["kind"] == pool.ERR_APP_REFUSED
    # 普通限流仍是短冷却（30s 起），口径未被带偏
    pool.note_error(aid, pool.ERR_SOFT_RATE, platform="trae",
                    user_id=uid, model="other-model")
    me2 = pool._model_store(pool.CH_SOLO).get((aid, "other-model"))
    assert me2["until"] - time.time() <= 2 * 60


def test_access_rejected_reason_explains_not_rate_limit():
    reason = pool.FAIL_REASONS[pool.ERR_APP_REFUSED]
    assert "access_rejected" in reason
    assert "不是限流" in reason or "非限流" in reason


def test_blocking_reason_surfaces_app_refused(uid):
    """整池都是 access_rejected 时，报的是 app_refused 而不是「限流」。"""
    aid = _trae_account(uid)
    pool.note_error(aid, pool.ERR_APP_REFUSED, platform="trae",
                    user_id=uid, model="m-x")
    assert pool.blocking_reason("trae", uid, model="m-x") == pool.ERR_APP_REFUSED
    # 同账号的其它模型不受影响（模型级冷却）
    assert pool.blocking_reason("trae", uid, model="other") in ("", pool.ERR_NONE)


def test_access_rejected_verdict_message_and_status():
    """投递口径：429 + 专门的 code，文案同时否掉「限流/重登/换号」三个误解。"""
    reason, code, status = delivery._failure_verdict(
        {"kind": pool.ERR_APP_REFUSED, "platform": "trae",
         "account": {"id": "x"}, "error": "access_rejected"}, user_id="u-ar3")
    assert status == 429
    assert code == "app_access_refused"
    assert "不是限流" in reason
    assert "重新登录" in reason and "换" in reason


def test_access_rejected_is_model_level_not_account_disabled(uid):
    """账号本身是好的：绝不能落到「登录已失效」（硬禁用）。"""
    aid = _trae_account(uid)
    pool.note_error(aid, pool.ERR_APP_REFUSED, platform="trae",
                    user_id=uid, model="m-x")
    state = pool.account_state(aid)
    assert state.get("disabled") in (False, None)


def test_access_rejected_survives_cooldown_clear(uid):
    """access_rejected 的 30 分钟冷却不被「整平台自动解冷却」抹掉。

    trae 的冷却消除模式是 balance：整池都 access_rejected 时若照常清除，
    每个请求都会立刻再挨一发确定性拒绝，30 分钟冷却形同虚设（magpie 0.2.97
    口径是 Retry-After 1800，等时间过去即可）。
    """
    from app import runtime_settings

    aid = _trae_account(uid)
    saved = runtime_settings.cooldown_clear_modes
    try:
        runtime_settings.cooldown_clear_modes = lambda: {"trae": "any"}
        pool.note_error(aid, pool.ERR_APP_REFUSED, platform="trae",
                        user_id=uid, model="m-x")
        # 冷却仍在（未被 note_error 内部触发的自动清除抹掉）
        me = pool._model_store(pool.CH_SOLO).get((aid, "m-x"))
        assert me is not None and me["until"] - time.time() > 25 * 60
        # 直接调清除也不动它
        assert pool.maybe_clear_platform_cooldowns("trae", uid, "m-x") == []
        me = pool._model_store(pool.CH_SOLO).get((aid, "m-x"))
        assert me["until"] - time.time() > 25 * 60
    finally:
        runtime_settings.cooldown_clear_modes = saved


# ---------------------------------------------------------------------------
# WorkBuddy 刷新被拒判定（magpie 0.2.89，plugins#2156）
# ---------------------------------------------------------------------------
def test_workbuddy_refresh_gone_table():
    """signInGone：码本身不算，文案才算。"""
    from app.platforms.workbuddy.client import refresh_gone

    # 明确失效
    assert refresh_gone({"code": 10000}, "invalid_grant") is True
    assert refresh_gone({"code": 12153}, "refresh token revoked") is True
    assert refresh_gone({"_status": 401}, "token revoked") is True
    # 不判失效：只有码 / 瞬时文案 / 5xx / 429
    assert refresh_gone({"code": 12153}, "token format error") is False
    assert refresh_gone({"code": 12153}, "") is False
    assert refresh_gone({"code": 10000}, "server busy") is False
    assert refresh_gone({"_status": 500}, "revoked") is False
    assert refresh_gone({"_status": 429}, "revoked") is False
    assert refresh_gone({}, "") is False
