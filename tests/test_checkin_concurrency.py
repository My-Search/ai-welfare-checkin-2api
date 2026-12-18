"""签到执行锁回归（2026-12-17）：

线上现象：431 个账号（含历史 wasm-* / agent2api-local-* 遗留账号）的批量签到
串行 + 每账号 sleep(1) + 逐账号刷额度，一轮跑了 8 分 14 秒；期间全局锁被占，
再次「全部签到」直接 409「已有签到任务在执行中」，单账号签到线程也静默排队。
本文件锁住修复点：
- 单账号签到只取账号级锁，不被批量任务堵住；
- 批量签到跳过已移除/未安装/无签到能力的平台，按 CHECKIN_WORKERS 小并发，
  ZCode 仍先串行，结果顺序稳定；
- 批量执行权被占时提示带进度；保活巡检不再依赖批量锁。
"""
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import checkin_service, quota_service, scheduler  # noqa: E402


def _plat(has_checkin=True, virtual=False):
    return types.SimpleNamespace(
        spec=types.SimpleNamespace(has_checkin=has_checkin, virtual=virtual))


@pytest.fixture(autouse=True)
def _clean_state():
    with checkin_service._batch_state_lock:
        checkin_service._batch_state.clear()
    yield
    with checkin_service._batch_state_lock:
        checkin_service._batch_state.clear()
    # 用例异常时兜底释放批量锁，避免污染后续用例
    if checkin_service._lock.locked():
        checkin_service._lock.release()


class _StubClient:
    def run_checkin(self):
        return {"ok": True, "status": "签到成功", "credits": "+1"}


def _patch_single(monkeypatch, platform="stub"):
    monkeypatch.setattr(checkin_service.platforms, "get",
                        lambda key: _plat() if key == platform else None)
    monkeypatch.setattr(checkin_service, "make_client",
                        lambda account: _StubClient())
    monkeypatch.setattr(checkin_service.db, "set_account_result",
                        lambda *a, **k: None)
    monkeypatch.setattr(checkin_service.db, "add_log", lambda *a, **k: None)
    monkeypatch.setattr(checkin_service.db, "get_account",
                        lambda *a, **k: None)
    monkeypatch.setattr(quota_service, "refresh_account_quota",
                        lambda account: {"ok": True})


def _account(aid, platform="stub", name=None, user_id="u1"):
    return {"id": aid, "name": name or aid, "platform": platform,
            "user_id": user_id, "credentials": "{}", "enabled": 1}


def test_removed_platform_returns_clean_status(monkeypatch):
    """历史遗留的 wasm-* / agent2api-local-* 不再抛 KeyError 变成「执行异常」。"""
    monkeypatch.setattr(checkin_service.platforms, "get", lambda key: None)
    r = checkin_service.checkin_account(_account("acc-old", "wasm-officeace"))
    assert r["ok"] is False
    assert r["skipped"] is True
    assert "平台已移除" in r["status"]


def test_single_account_not_blocked_by_batch_lock(monkeypatch):
    """批量任务持锁期间，单账号签到（账号级锁空闲）仍能立即完成。"""
    _patch_single(monkeypatch)
    assert checkin_service.try_acquire()      # 模拟另一个批量任务持锁
    try:
        out = {}
        t = threading.Thread(
            target=lambda: out.setdefault(
                "r", checkin_service.checkin_account(_account("acc-single"))),
            daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive(), "单账号签到被批量锁阻塞"
        assert out["r"]["ok"] is True
        assert checkin_service.account_checking("acc-single") is False
    finally:
        checkin_service.release()


def test_same_account_concurrent_checkin_skips(monkeypatch):
    """同一账号已有签到执行（wait=False）时直接让路，不重复领取。"""
    _patch_single(monkeypatch)
    lock = checkin_service._account_lock("acc-busy")
    assert lock.acquire(blocking=False)
    try:
        r = checkin_service.checkin_account(_account("acc-busy"), wait=False)
        assert r["ok"] is False and r["skipped"] is True
        assert r["status"] == "该账号签到正在执行中"
    finally:
        lock.release()


def test_busy_message_includes_batch_progress():
    """批量锁被占时的报错带上进度与耗时，不再只有一句「稍后再试」。"""
    assert checkin_service.try_acquire()
    try:
        with checkin_service._batch_state_lock:
            checkin_service._batch_state.update({
                "user_id": "u1", "started_at": time.time() - 65,
                "total": 431, "done": 102, "current": "a1"})
        with pytest.raises(RuntimeError) as ei:
            checkin_service.run_checkin_all(None, "u1")
        msg = str(ei.value)
        assert "已有签到任务在执行中" in msg
        assert "102/431" in msg
        assert "已用 1 分 5 秒" in msg
        st = checkin_service.batch_progress()
        assert st["running"] is True and st["done"] == 102 and st["total"] == 431
    finally:
        checkin_service.release()
        with checkin_service._batch_state_lock:
            checkin_service._batch_state.clear()
    assert checkin_service.batch_progress() == {"running": False}


def test_bulk_filters_and_runs_concurrently_keeping_order(monkeypatch):
    """批量跳过已移除/无签到能力平台，按小并发执行，结果顺序稳定且 zcode 优先。"""
    monkeypatch.setattr(checkin_service.config, "CHECKIN_WORKERS", 4)
    monkeypatch.setattr(checkin_service, "_ACCOUNT_INTERVAL_SECONDS", 0)

    accounts = [
        _account("acc-removed", "wasm-trae"),
        _account("acc-custom", "custom:1"),
        _account("acc-nochk", "nochk"),
        _account("acc-z1", "zcode"),
        _account("acc-z2", "zcode"),
    ] + [_account(f"acc-{i}") for i in range(8)]

    monkeypatch.setattr(checkin_service.db, "list_accounts",
                        lambda uid: accounts)
    monkeypatch.setattr(
        checkin_service.platforms, "get",
        lambda key: (None if key.startswith(("wasm", "agent2api", "custom"))
                     else _plat(has_checkin=(key != "nochk"))))

    active = [0]
    max_active = [0]
    seen = []
    guard = threading.Lock()

    def fake_checkin(a, wait=True):
        with guard:
            seen.append(a["id"])
            active[0] += 1
            max_active[0] = max(max_active[0], active[0])
        threading.Event().wait(0.12)
        with guard:
            active[0] -= 1
        return {"ok": True, "status": "签到成功", "credits": ""}

    monkeypatch.setattr(checkin_service, "checkin_account", fake_checkin)

    res = checkin_service.run_checkin_all(None, "u1")

    ids = [r["id"] for r in res]
    assert "acc-removed" not in ids
    assert "acc-custom" not in ids
    assert "acc-nochk" not in ids
    # zcode 先跑，其余保持原序
    assert ids[:2] == ["acc-z1", "acc-z2"]
    assert ids[2:] == [f"acc-{i}" for i in range(8)]
    # 并发确实生效，且不超过配置的 4 路
    assert 2 <= max_active[0] <= 4
    # 整个批量任务结束后进度状态清空
    assert checkin_service.batch_progress() == {"running": False}


def test_keepalive_not_blocked_by_batch_lock(monkeypatch):
    """保活巡检不再等批量签到锁：批量任务持锁时仍能进入巡检逻辑。"""
    monkeypatch.setattr(scheduler.db, "list_users", lambda: [])
    assert checkin_service.try_acquire()
    try:
        out = {}
        t = threading.Thread(
            target=lambda: out.setdefault("r", scheduler.run_token_keepalive()),
            daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive(), "保活巡检被批量签到锁阻塞"
        assert out["r"] == (0, 0)
    finally:
        checkin_service.release()