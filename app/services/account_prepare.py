"""新添加账号的初始化：首次签到 + 额度刷新，并提供可轮询的「准备中」状态。

``POST /api/accounts`` 落库后调用 :func:`start`，在启动后台线程**之前**先把账号
登记为 preparing，保证前端拿到账号 id 后立刻轮询也不会错过准备态；后台线程在
``finally`` 中清除准备态（无论成功、失败或账号已被删除）。

- 有签到能力的平台：执行首次签到（``checkin_account`` 内部完成后会刷新额度）；
  若签到返回后额度快照仍缺失，再补刷一次额度，保证退出 preparing 时额度已落库。
- 无签到能力平台 / 自定义提供商：直接刷新额度。

准备态会随 ``/api/tree`` 的账号节点和 ``/api/accounts/{id}/status`` 暴露给前端：
前端据此在账号行显示「正在进行签到和刷新…」，完成后刷新账号列表、额度与模型列表。
"""
import threading
import time

from .. import db
from .. import platforms as platform_registry
from . import checkin_service, quota_service

_states: dict[str, dict] = {}
_lock = threading.Lock()


def is_preparing(account_id: str) -> bool:
    """该账号是否仍处于新增后的首次签到/额度刷新过程中。"""
    with _lock:
        return account_id in _states


def _clear(account_id: str) -> None:
    with _lock:
        _states.pop(account_id, None)


def _needs_checkin(platform_key: str) -> bool:
    if platform_key.startswith("custom:"):
        return False
    p = platform_registry.get(platform_key)
    return p is not None and not p.spec.virtual and bool(p.spec.has_checkin)


def start(account_id: str, user_id: str) -> bool:
    """登记 preparing 并启动后台初始化线程。

    返回是否成功启动线程；重复 start 同一账号返回 False（不重复执行）。
    """
    with _lock:
        if account_id in _states:
            return False
        _states[account_id] = {"started_at": time.time()}

    thread = threading.Thread(
        target=_worker, args=(account_id, user_id),
        name=f"account-prepare-{account_id[:8]}", daemon=True)
    try:
        thread.start()
    except Exception as e:  # pragma: no cover - 线程启动失败极罕见，清理状态兜底
        _clear(account_id)
        print(f"[account-prepare] 启动后台初始化失败: {e}", flush=True)
        return False
    return True


def _worker(account_id: str, user_id: str) -> None:
    try:
        account = db.get_account(account_id, user_id)
        if not account:
            return
        platform_key = str(account.get("platform") or "")
        if _needs_checkin(platform_key):
            try:
                checkin_service.checkin_account(account, wait=True)
            except Exception as e:  # noqa: BLE001 - 初始化失败不应留下 preparing
                print(f"[account-prepare] 首次签到异常 {account_id}: {e}", flush=True)
            latest = db.get_account(account_id, user_id) or account
            if not quota_service.has_quota(latest):
                try:
                    quota_service.refresh_account_quota(latest)
                except Exception as e:  # noqa: BLE001
                    print(f"[account-prepare] 补刷额度失败 {account_id}: {e}", flush=True)
        else:
            try:
                quota_service.refresh_account_quota(account)
            except Exception as e:  # noqa: BLE001
                print(f"[account-prepare] 刷新额度失败 {account_id}: {e}", flush=True)
    finally:
        _clear(account_id)