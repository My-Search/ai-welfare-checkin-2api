"""签到执行服务：对单个/全部账号执行签到并记录结果（按用户隔离）。"""
import json
import threading
import time

from .. import db, platforms
from ..platforms.base import BaseClient
from ..clients.custom_provider import CustomProviderClient

# 同一时间只允许一个签到任务在跑（避免定时任务与手动触发叠加）。
# 全局锁：所有用户共用，跨用户串行以降低平台风控风险。
_lock = threading.Lock()

# 正在执行签到/最近完成的账号：account_id -> {"checking": bool, "ts": float}
_account_states: dict[str, dict] = {}
_state_lock = threading.Lock()

def _client_class(platform: str):
    """平台 → 客户端类（唯一来源：平台注册表）。"""
    p = platforms.get(platform)
    if p is None or p.spec.virtual:
        raise KeyError(platform)
    return p.client_cls


def account_checking(account_id: str) -> bool:
    with _state_lock:
        st = _account_states.get(account_id)
        return bool(st and st.get("checking"))


def make_client(account: dict) -> BaseClient:
    """根据账号构造客户端；凭证刷新时自动写回数据库。

    写回走**比较-再写**：只有库里还是本客户端读到的那份凭证时才落库，
    避免并发路径把陈旧凭证覆盖到新凭证上。另注入 ``reload``，让等刷新锁
    期间能重读其它线程刚轮换好的凭证。
    """
    aid = account["id"]
    uid = account["user_id"]
    state = {"expected": account.get("credentials") or ""}

    def on_change(cred: dict):
        written = db.update_account_credentials_if_current(
            aid, uid, cred, state["expected"])
        if written is not None:
            state["expected"] = written

    def reload(client: BaseClient) -> bool:
        fresh = db.get_account(aid, uid)
        if not fresh:
            return False
        try:
            latest = json.loads(fresh.get("credentials") or "{}")
        except (ValueError, TypeError):
            return False
        if not isinstance(latest, dict):
            return False
        # 只关心库里的值是否变化：客户端可能补过 uid/name 等派生字段，
        # 它们不在库中或值相同，不应触发重载。
        if all(client.cred.get(k) == v for k, v in latest.items()):
            return False
        client.cred = dict(latest)
        # 后续若本客户端基于最新凭证再刷新，比较-再写的基线也要跟着更新。
        state["expected"] = fresh.get("credentials") or ""
        return True

    platform = account["platform"]
    if platform.startswith("custom:"):
        # 自定义提供商：API Key 不过期，统一客户端（模型清单/one-api 余额查询）
        client = CustomProviderClient(json.loads(account["credentials"]), on_change)
    else:
        client = _client_class(platform)(json.loads(account["credentials"]), on_change)
    client.account_id = aid
    client.reload = reload
    return client


def checkin_account(account: dict) -> dict:
    """对单个账号执行签到，返回 {ok, status, credits}。

    「签到中」状态覆盖到额度快照刷新完成：前端轮询到 checking=false 时，
    最近签到时间与额度快照均已落库，直接重拉即可展示最新数据。
    """
    if str(account.get("platform") or "").startswith("custom:"):
        # 自定义提供商无签到概念：静默返回，不写状态/日志（批量入口已过滤，
        # 这里兜底直连调用）。
        return {"ok": True, "status": "自定义提供商无需签到", "credits": ""}
    with _state_lock:
        _account_states[account["id"]] = {"checking": True, "ts": time.time()}
    try:
        try:
            client = make_client(account)
            res = client.run_checkin()
        except Exception as e:
            res = {"ok": False, "status": f"执行异常: {e}", "credits": ""}

        # ZCode「无可领/1004/1005」当日复读：本函数是所有签到路径（定时/手动/
        # 复读自身）的唯一漏斗，在这里把原始结果交给复读计划维护（标记与判定
        # 见 scheduler.note_zcode_recheck；延迟导入避免与 scheduler 循环依赖）。
        if account.get("platform") == "zcode":
            try:
                from . import scheduler as _scheduler
                _scheduler.note_zcode_recheck(account, res)
            except Exception:
                pass

        ok = bool(res.get("ok"))
        status = str(res.get("status", "未知"))
        credits = str(res.get("credits") or "")
        db.set_account_result(account["id"], ok, status, credits)
        db.add_log(account["user_id"], account["id"], account["name"],
                   account["platform"], status, credits, ok, detail="")
        # 签到**完成即刷新额度**（无论成败）：一是让「签到中」状态覆盖到快照落库、
        # 前端轮询到 checking=false 时额度已是最新；二是签到是反代冷却的提前解冻入口
        # ——只要刷出积分（该通道余额 > 0）就解除该账号冷却、恢复可用。刷新失败/仍为 0
        # 则保持原冷却（`unfreeze_on_refill` 内部按 `_channel_remaining` 逐通道判定）。
        try:
            from . import quota_service  # 延迟导入避免循环依赖
            from .proxy import pool as proxy_pool
            # 签到过程中可能已刷新并落库新凭证；必须重读，不能把调用方手里
            # 的旧 account 传给额度刷新（否则会拿被取代的旧 accessToken 再打
            # 一次，401 被误判成「登录已失效」）。
            latest = db.get_account(account["id"], account["user_id"]) or account
            result = quota_service.refresh_account_quota(latest)
            proxy_pool.unfreeze_on_refill(account["id"],
                                          account.get("platform") or "", result)
            _recheck_pending_quota(account["id"], account["user_id"], result)
        except Exception:
            pass
        return {"ok": ok, "status": status, "credits": credits}
    finally:
        with _state_lock:
            _account_states[account["id"]] = {"checking": False, "ts": time.time()}


#: 平台签到积分入账有延迟（MiniMax 国际站实测 ~10-20 秒）：签到后立即刷的
#: 额度快照可能拿到「账本还没入账」。此时短暂等待后补刷一次，避免把
#: 「没有积分」的错误快照缓存住。
_QUOTA_PENDING_RECHECK_DELAY = 20
_QUOTA_PENDING_FLAG = "credit_ledger_pending"


def _recheck_pending_quota(account_id: str, user_id: str, result: dict) -> None:
    """签到后的额度刷新若标记「积分待入账」，延迟补刷一次（后台线程）。

    只认 credit_parse.parse_minimax 打的 ``credit_ledger_pending`` 标记
    （账本读到了但一条批次都没有，多半是刚签到入账未到）；其它失败原因
    （读取失败/登录失效）不补刷。补刷期间账号快照仍是「待入账」错误，
    下一轮手动/自动刷新即可覆盖。
    """
    if not result.get(_QUOTA_PENDING_FLAG):
        return

    def _worker():
        try:
            time.sleep(_QUOTA_PENDING_RECHECK_DELAY)
            latest = db.get_account(account_id, user_id)
            if latest is None or not latest.get("enabled"):
                return
            from . import quota_service  # 延迟导入避免循环依赖
            quota_service.refresh_account_quota(latest)
        except Exception:
            pass

    threading.Thread(target=_worker, name="quota-pending-recheck",
                     daemon=True).start()


def try_acquire() -> bool:
    """尝试取得签到执行权（非阻塞）。调度器用：占用中则本轮不触发、稍后重试。"""
    return _lock.acquire(blocking=False)


def release() -> None:
    """释放签到执行权（与 try_acquire 配对使用）。"""
    _lock.release()


def run_checkin_all_locked(user_id: str,
                           account_ids: list[str] | None = None) -> list[dict]:
    """串行签到**该用户**全部（或指定）账号。**调用方须已持有执行权**。

    停用（enabled=0）账号同样签到：停用只表示不参与 API 反代调度，
    定时签到 / token 续期 / 额度刷新都不受停用影响。
    自定义提供商（custom:<id>）无签到概念，跳过——不产生签到日志噪音。

    时效敏感平台**优先**（稳定排序，不打乱组内原序）：ZCode 的活动套餐
    名额按场次投放、开放后几分钟内即被抢空（2026-11-02 实证 23:00 场次
    ~23:20 抢完），排在队列前部才能赶在名额耗尽前完成 preview → claim。
    """
    accounts = []
    for a in db.list_accounts(user_id):
        if account_ids is not None and a["id"] not in account_ids:
            continue
        if a["platform"].startswith("custom:"):
            continue
        accounts.append(a)
    accounts.sort(key=lambda a: 0 if a["platform"] == "zcode" else 1)
    results = []
    for a in accounts:
        r = checkin_account(a)
        results.append({"id": a["id"], "name": a["name"],
                        "platform": a["platform"], **r})
        # 账号间稍微错开，降低风控风险
        time.sleep(1)
    return results


def run_checkin_all(account_ids: list[str] | None = None,
                    user_id: str = "") -> list[dict]:
    """串行签到该用户全部（或指定）账号（含停用账号）。"""
    if not user_id:
        raise RuntimeError("缺少用户上下文")
    if not _lock.acquire(blocking=False):
        raise RuntimeError("已有签到任务在执行中，请稍后再试")
    try:
        return run_checkin_all_locked(user_id, account_ids)
    finally:
        _lock.release()


def run_account_async(account_id: str, user_id: str) -> None:
    """后台线程执行单个账号签到（仅当账号属于该用户）。

    与「全部签到」/保活巡检共用同一把执行权：等待期间不标记「签到中」，
    排到自己才开始，避免同账号 token 刷新与保活巡检并发轮换 refreshToken。
    """
    def _worker():
        a = db.get_account(account_id, user_id)
        if not a:
            return
        with _lock:
            checkin_account(a)
    threading.Thread(target=_worker, daemon=True).start()
