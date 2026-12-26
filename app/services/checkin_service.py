"""签到执行服务：对单个/全部账号执行签到并记录结果（按用户隔离）。"""
import json
import threading
import time

from .. import config, db, platforms
from ..platforms.base import BaseClient
from ..clients.custom_provider import CustomProviderClient

# 批量签到执行权：同一时间只允许一个**批量**签到任务（手动全部 / 定时 /
# ZCode 复读）在跑，避免定时任务与手动触发叠加。全局一把、跨用户串行以降低
# 平台风控风险。单账号签到不排这把锁（见 _account_lock），否则几百个账号的
# 批量任务会把单账号签到堵上数分钟，前端只看到「已有签到任务在执行中」。
_lock = threading.Lock()

# 单账号执行锁：同一账号的签到串行（防重复领取与凭证刷新竞态），不同账号
# 互不影响；批量签到、单账号签到共用这把锁。
_account_locks: dict[str, threading.Lock] = {}
_account_locks_guard = threading.Lock()

# 当前批量签到进度（供 409 提示与前端进度轮询）：空 dict = 无批量任务。
_batch_state: dict = {}
_batch_state_lock = threading.Lock()

# 正在执行签到/最近完成的账号：account_id -> {"checking": bool, "ts": float}
_account_states: dict[str, dict] = {}
_state_lock = threading.Lock()

#: 同一个批量任务内账号间的错峰间隔（秒），降低平台风控风险。
_ACCOUNT_INTERVAL_SECONDS = 1.0


def _account_lock(account_id: str) -> threading.Lock:
    with _account_locks_guard:
        lock = _account_locks.get(account_id)
        if lock is None:
            lock = _account_locks[account_id] = threading.Lock()
        return lock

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


def checkin_account(account: dict, *, wait: bool = True) -> dict:
    """对单个账号执行签到，返回 {ok, status, credits}。

    「签到中」状态覆盖到额度快照刷新完成：前端轮询到 checking=false 时，
    最近签到时间与额度快照均已落库，直接重拉即可展示最新数据。

    ``wait=False`` 时若同一账号已有签到在执行（批量任务与单账号/保活撞上），
    立即返回带 ``skipped`` 标记的结果，不阻塞也不重复落库。
    """
    platform = str(account.get("platform") or "")
    if platform.startswith("custom:"):
        # 自定义提供商无签到概念：静默返回，不写状态/日志（批量入口已过滤，
        # 这里兜底直连调用）。
        return {"ok": True, "status": "自定义提供商无需签到", "credits": "",
                "skipped": True}
    p = platforms.get(platform)
    if p is None or p.spec.virtual:
        # 平台已从本仓库移除/未安装（例如历史遗留的 wasm-*、agent2api-local-*）：
        # 之前会抛 KeyError 被记成「执行异常: 'wasm-officeace'」，现在给明确提示。
        return {"ok": False,
                "status": f"平台已移除或未安装（{platform}），请删除该账号",
                "credits": "", "skipped": True}
    if not p.spec.has_checkin:
        # 三方网关 / 无签到能力的插件平台：不写状态与日志，避免每日刷「签到成功」
        return {"ok": True, "status": "该平台无签到能力", "credits": "",
                "skipped": True}

    aid = account["id"]
    lock = _account_lock(aid)
    if wait:
        lock.acquire()
    elif not lock.acquire(blocking=False):
        return {"ok": False, "status": "该账号签到正在执行中", "credits": "",
                "skipped": True}
    try:
        with _state_lock:
            _account_states[aid] = {"checking": True, "ts": time.time()}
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
            db.set_account_result(aid, ok, status, credits)
            db.add_log(account["user_id"], aid, account["name"],
                       account["platform"], status, credits, ok, detail="")
            # 签到**完成即刷新额度**（无论成败）：让「签到中」状态覆盖到快照落库、
            # 前端轮询到 checking=false 时额度已是最新。反代冷却只来自真实调用失败、
            # 且是模型级；签到/额度刷新不会提前解除任何模型的冷却。
            try:
                from . import quota_service  # 延迟导入避免循环依赖
                # 签到过程中可能已刷新并落库新凭证；必须重读，不能把调用方手里
                # 的旧 account 传给额度刷新（否则会拿被取代的旧 accessToken 再打
                # 一次，401 被误判成「登录已失效」）。
                latest = db.get_account(aid, account["user_id"]) or account
                result = quota_service.refresh_account_quota(latest)
                _recheck_pending_quota(aid, account["user_id"], result)
            except Exception:
                pass
            extra: dict = {}
            for key in ("claimed", "failed"):
                values = res.get(key)
                if isinstance(values, list):
                    extra[key] = values
            return {"ok": ok, "status": status, "credits": credits, **extra}
        finally:
            with _state_lock:
                _account_states[aid] = {"checking": False, "ts": time.time()}
    finally:
        lock.release()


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
    """尝试取得批量签到执行权（非阻塞）。调度器用：占用中则本轮不触发、稍后重试。"""
    return _lock.acquire(blocking=False)


def release() -> None:
    """释放批量签到执行权（与 try_acquire 配对使用）。"""
    _lock.release()


def batch_progress() -> dict:
    """当前批量签到进度快照；无批量任务时返回 {"running": False}。"""
    with _batch_state_lock:
        st = dict(_batch_state)
    if not st:
        return {"running": False}
    started = float(st.get("started_at") or time.time())
    return {
        "running": True,
        "user_id": str(st.get("user_id") or ""),
        "done": int(st.get("done") or 0),
        "total": int(st.get("total") or 0),
        "elapsed": max(0, int(time.time() - started)),
        "current": str(st.get("current") or ""),
    }


def _busy_message() -> str:
    st = batch_progress()
    if not st.get("running") or not st.get("total"):
        return "已有签到任务在执行中，请稍后再试"
    return (f"已有签到任务在执行中（进行中 {st['done']}/{st['total']}，"
            f"已用 {st['elapsed'] // 60} 分 {st['elapsed'] % 60} 秒），请稍后再试")


def _safe_checkin(account: dict) -> dict:
    """单账号签到兜底：任何异常都转成结果，别让批量 worker 少记一条。"""
    try:
        return checkin_account(account, wait=False)
    except Exception as e:
        return {"ok": False, "status": f"执行异常: {e}", "credits": ""}


def run_checkin_all_locked(user_id: str,
                           account_ids: list[str] | None = None) -> list[dict]:
    """批量签到**该用户**全部（或指定）账号。**调用方须已持有批量执行权**。

    停用（enabled=0）账号同样签到：停用只表示不参与 API 反代调度，
    定时签到 / token 续期 / 额度刷新都不受停用影响。
    自定义提供商（custom:<id>）无签到概念；已移除/未安装平台（历史遗留的
    wasm-*、agent2api-local-*）无法再解析客户端；无签到能力的平台也不参与——
    都跳过，不产生签到日志噪音，也不占用队列/错峰时间。

    时效敏感平台**优先**（稳定排序，不打乱组内原序）：ZCode 的活动套餐
    名额按场次投放、开放后几分钟内即被抢空（2026-11-02 实证 23:00 场次
    ~23:20 抢完），排在最前且先串行跑完（其出口对并发敏感，见 zcode/spec.py）；
    其余账号按 ``config.CHECKIN_WORKERS`` 小并发执行，缩短大批量账号的整轮耗时。
    每个 worker 内账号间仍错开 1 秒。
    """
    accounts = []
    for a in db.list_accounts(user_id):
        if account_ids is not None and a["id"] not in account_ids:
            continue
        platform = str(a.get("platform") or "")
        if platform.startswith("custom:"):
            continue
        p = platforms.get(platform)
        if p is None or p.spec.virtual or not p.spec.has_checkin:
            continue
        accounts.append(a)
    accounts.sort(key=lambda a: 0 if a["platform"] == "zcode" else 1)

    results: list[dict] = []
    out_lock = threading.Lock()
    done = [0]
    with _batch_state_lock:
        _batch_state.clear()
        _batch_state.update({"user_id": user_id, "started_at": time.time(),
                             "total": len(accounts), "done": 0, "current": ""})
    try:
        def _record(a: dict, r: dict) -> bool:
            item = dict(r)
            skipped = bool(item.pop("skipped", False))
            item = {"id": a["id"], "name": a["name"],
                    "platform": a["platform"], **item}
            with out_lock:
                results.append(item)
                done[0] += 1
                with _batch_state_lock:
                    if _batch_state:
                        _batch_state.update(done=done[0], current=a["name"])
            return skipped

        zcode = [a for a in accounts if a["platform"] == "zcode"]
        rest = [a for a in accounts if a["platform"] != "zcode"]

        # ZCode 先串行（抢名额 + 出口限流严）
        for i, a in enumerate(zcode):
            skipped = _record(a, _safe_checkin(a))
            if not skipped and (i < len(zcode) - 1 or rest):
                time.sleep(_ACCOUNT_INTERVAL_SECONDS)

        if rest:
            workers = max(1, min(max(1, int(config.CHECKIN_WORKERS)), len(rest)))
            queue = list(rest)
            qlock = threading.Lock()

            def _worker() -> None:
                while True:
                    with qlock:
                        if not queue:
                            return
                        a = queue.pop(0)
                    skipped = _record(a, _safe_checkin(a))
                    if not skipped:
                        with qlock:
                            more = bool(queue)
                        if more:
                            # 账号间稍微错开，降低风控风险
                            time.sleep(_ACCOUNT_INTERVAL_SECONDS)

            threads = [threading.Thread(target=_worker, daemon=True,
                                        name=f"checkin-worker-{i}")
                       for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        with _batch_state_lock:
            _batch_state.clear()

    order = {a["id"]: i for i, a in enumerate(accounts)}
    results.sort(key=lambda r: order.get(r["id"], 0))
    return results


def run_checkin_all(account_ids: list[str] | None = None,
                    user_id: str = "") -> list[dict]:
    """批量签到该用户全部（或指定）账号（含停用账号）。"""
    if not user_id:
        raise RuntimeError("缺少用户上下文")
    if not _lock.acquire(blocking=False):
        raise RuntimeError(_busy_message())
    try:
        return run_checkin_all_locked(user_id, account_ids)
    finally:
        _lock.release()


def run_account_async(account_id: str, user_id: str) -> None:
    """后台线程执行单个账号签到（仅当账号属于该用户）。

    只取该账号自己的执行锁，不排批量签到锁：几百个账号的批量任务执行期间，
    单账号签到 / 新账号首次签到仍能立即执行。同一账号已有签到在执行时直接
    让路（``wait=False``），不重复领取、不并发轮换 refreshToken。
    """
    def _worker():
        a = db.get_account(account_id, user_id)
        if not a:
            return
        checkin_account(a, wait=False)
    threading.Thread(target=_worker, daemon=True).start()
