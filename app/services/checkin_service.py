"""签到执行服务：对单个/全部账号执行签到并记录结果。"""
import json
import threading
import time

from .. import db
from ..clients.base import BaseClient
from ..clients.trae import TraeClient
from ..clients.workbuddy import WorkBuddyClient

# 同一时间只允许一个签到任务在跑（避免定时任务与手动触发叠加）
_lock = threading.Lock()

# 正在执行签到/最近完成的账号：account_id -> {"checking": bool, "ts": float}
_account_states: dict[str, dict] = {}
_state_lock = threading.Lock()

CLIENTS = {"workbuddy": WorkBuddyClient, "trae": TraeClient}


def account_checking(account_id: str) -> bool:
    with _state_lock:
        st = _account_states.get(account_id)
        return bool(st and st.get("checking"))


def make_client(account: dict) -> BaseClient:
    """根据账号构造客户端；凭证刷新时自动写回数据库。"""
    aid = account["id"]

    def on_change(cred: dict):
        db.update_account(aid, credentials=cred)

    return CLIENTS[account["platform"]](json.loads(account["credentials"]), on_change)


def checkin_account(account: dict) -> dict:
    """对单个账号执行签到，返回 {ok, status, credits}。"""
    with _state_lock:
        _account_states[account["id"]] = {"checking": True, "ts": time.time()}
    try:
        try:
            client = make_client(account)
            res = client.run_checkin()
        except Exception as e:
            res = {"ok": False, "status": f"执行异常: {e}", "credits": ""}
    finally:
        with _state_lock:
            _account_states[account["id"]] = {"checking": False, "ts": time.time()}

    ok = bool(res.get("ok"))
    status = str(res.get("status", "未知"))
    credits = str(res.get("credits") or "")
    db.set_account_result(account["id"], ok, status, credits)
    db.add_log(account["id"], account["name"], account["platform"],
               status, credits, ok, detail="")
    if ok:
        # 签到成功后顺带刷新额度快照（best-effort，失败不影响签到结果）
        try:
            from . import quota_service  # 延迟导入避免循环依赖
            quota_service.refresh_account_quota(db.get_account(account["id"]))
        except Exception:
            pass
    return {"ok": ok, "status": status, "credits": credits}


def run_checkin_all(account_ids: list[str] | None = None) -> list[dict]:
    """串行签到所有（或指定）启用的账号。"""
    if not _lock.acquire(blocking=False):
        raise RuntimeError("已有签到任务在执行中，请稍后再试")
    try:
        results = []
        for a in db.list_accounts():
            if account_ids is not None and a["id"] not in account_ids:
                continue
            if not a["enabled"]:
                continue
            r = checkin_account(a)
            results.append({"id": a["id"], "name": a["name"],
                            "platform": a["platform"], **r})
            # 账号间稍微错开，降低风控风险
            time.sleep(1)
        return results
    finally:
        _lock.release()


def run_account_async(account_id: str) -> None:
    """后台线程执行单个账号签到。"""
    def _worker():
        a = db.get_account(account_id)
        if a:
            checkin_account(a)
    threading.Thread(target=_worker, daemon=True).start()
