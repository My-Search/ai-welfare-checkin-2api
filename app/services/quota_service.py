"""额度刷新服务：查询并持久化各账号额度快照供前端可视化（按用户隔离）。

流程：make_client → ensure_token → query_credits_detail → credit_parse → 落库。
- 401 / token 失效：标记 ``expired``，**不伪造 0**。
- 其它失败：记录 ok=false 与错误信息，保留旧快照。
"""
import json
import threading
import time

from .. import config, db, platforms as platform_registry
from ..clients import credit_parse
from .checkin_service import make_client
from ..platforms.base import PlatformError, credential_fingerprint

# 账号刷新进度：account_id -> {"refreshing": bool, "ts": float}
_states: dict[str, dict] = {}
_state_lock = threading.Lock()

# 刷新执行权：每个用户一把锁（一个用户的刷新不该挡住另一个用户）
_refresh_locks_lock = threading.Lock()
_refresh_locks: dict[str, threading.Lock] = {}

# 自动刷新防抖：避免每次打开页面都触发全量刷新（按用户独立计时）
_AUTO_MIN_INTERVAL = 1800      # 全量刷新最短间隔 30 分钟（快照过期时）
_AUTO_MISSING_MIN_INTERVAL = 30  # 「缺失账号补齐」最短间隔 30 秒（仅防请求风暴）
_auto_lock = threading.Lock()
_auto_last: dict[str, float] = {}


def _user_lock(user_id: str) -> threading.Lock:
    with _refresh_locks_lock:
        lock = _refresh_locks.get(user_id)
        if lock is None:
            lock = _refresh_locks[user_id] = threading.Lock()
        return lock


def account_refreshing(account_id: str) -> bool:
    with _state_lock:
        st = _states.get(account_id)
        return bool(st and st.get("refreshing"))


def _set_state(account_id: str, refreshing: bool) -> None:
    with _state_lock:
        _states[account_id] = {"refreshing": refreshing, "ts": time.time()}


_AUTH_MESSAGE_HINTS = ("登录态已失效", "登录已失效", "请重新登录", "请重新授权",
                       "token invalid", "invalid token", "invalid_grant",
                       "unauthorized")


def _looks_like_auth_error(message: str) -> bool:
    """``PlatformError`` 文案是否属于「登录态失效」（响应没回来时的兜底）。

    有些客户端在 401/403 时直接 raise（如 Loomy 的 ``_token_request``），
    响应体到不了 :func:`_is_auth_error`；若不按失效落库，账号只会显示一次
    「网络请求失败」，用户永远看不到重新登录入口。
    """
    text = str(message or "").lower()
    return any(hint.lower() in text for hint in _AUTH_MESSAGE_HINTS)


def _is_auth_error(payload: dict) -> bool:
    """判断响应是否为登录/鉴权失效（避免把 token 失效误当成 0 额度）。"""
    if not isinstance(payload, dict):
        return False
    # 账号级风控（403 + 11140）的 HTTP 状态也是 403，但凭证没坏：判成失效会让
    # 额度卡片显示「登录已失效」并把用户引向重新授权（做了也没用）。必须在
    # `_status in (401, 403)` 之前摘出来。
    if credit_parse.is_restricted(payload):
        return False
    # AutoClaw 的免费额度/会员限制（810000/810001）同样用 403 下发，但只是
    # 该模型没额度，不是登录失效——否则换模型/开会员就能解决的账号会被标死。
    if credit_parse.is_plan_limit(payload):
        return False
    # AutoClaw 账号级封禁（410004/封禁词表）同样以 401/403 下发，但凭证没坏
    # （重新授权拿到的是同一个账号与同一个拒绝），不能判「登录失效」引用户
    # 重做无用功（magpie 口径：403 permission_error、signIn=kept）。
    if credit_parse.is_autoclaw_banned(payload):
        return False
    if payload.get("_status") in (401, 403):
        return True
    # 兼容 code 被 data/result 等包裹
    code = payload.get("code")
    if code is None:
        from ..clients.credit_parse import dig
        code = dig(payload, ["code"])
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    # Trae：1001 = 认证失败；WorkBuddy：12153 = 会话失效
    if code in (1001, 12153):
        return True
    msg = str(payload.get("message") or payload.get("msg") or "")
    if "Offline user session not found" in msg:
        return True
    # Qoder：401/403 已由上 _status 覆盖；这里兜底业务码/文案
    if str(payload.get("code") or "").upper() in ("TOKEN_INVALID", "UNAUTHORIZED"):
        return True
    if "invalid token" in msg.lower() or "token_invalid" in msg.lower():
        return True
    return False


def _latest_account(account: dict) -> dict:
    """重读账号最新一行。

    签到/反代/其它刷新线程可能刚轮换并落库了新凭证；调用方手里的 dict 可能
    还停留在旧 token 上，直接拿去刷新会 401，被误判成「登录已失效」。
    """
    aid = account.get("id")
    if not aid:
        return account
    uid = account.get("user_id") or ""
    fresh = db.get_account(aid, uid) if uid else db.get_account_by_id(aid)
    return fresh or account


def _creds_text(account: dict) -> str:
    return account.get("credentials") or ""


def _query_quota(account: dict) -> tuple[dict, bool]:
    """查一次额度，返回 (结果, 是否鉴权失败)。"""
    creds = json.loads(account.get("credentials") or "{}")
    client = make_client(account)
    if not client.ensure_token():
        return credit_parse.error_result("登录已失效，请重新授权", expired=True), True
    if client.access_expired and not client.token_dead():
        # 刷新只是暂时失败（网络/5xx/落库异常），token 已过期但不是「登录失效」：
        # 报过期会把账号标成需重新授权，用户白跑一趟重新登录。
        return credit_parse.error_result(
            "Token 续期暂未成功（网络或平台异常），稍后自动重试"), False
    raw = client.query_credits_detail()
    if _is_auth_error(raw):
        return credit_parse.error_result("登录已失效，请重新授权", expired=True), True
    enterprise = (account["platform"] == "workbuddy"
                  and bool(creds.get("enterpriseId")))
    result = credit_parse.parse(account["platform"], raw, enterprise=enterprise)
    if not result.get("ok") and _is_auth_error(raw):
        return credit_parse.error_result("登录已失效，请重新授权", expired=True), True
    return result, False


def refresh_account_quota(account: dict) -> dict:
    """刷新单个账号额度，落库并返回解析结果。"""
    account = _latest_account(account)
    aid = account["id"]
    _set_state(aid, True)
    try:
        try:
            result, auth_failed = _query_quota(account)
            # 一次自愈重试：鉴权失败可能只是本线程拿的是旧凭证（与刷新线程竞态）。
            # 库里凭证已变化 → 用最新凭证重试；没变才认定确实失效。
            if auth_failed:
                latest = _latest_account(account)
                if _creds_text(latest) != _creds_text(account):
                    account = latest
                    result, auth_failed = _query_quota(account)
            if auth_failed:
                result["cred_fingerprint"] = credential_fingerprint(
                    account.get("credentials"))
        except PlatformError as e:
            # 鉴权失败直接抛错的平台（Loomy 401/403 在 _token_request 里 raise）
            # 同样要落成「登录已失效」，否则账号不会被提示重新登录。
            expired = _looks_like_auth_error(str(e))
            result = credit_parse.error_result(
                str(e) if expired else f"网络请求失败: {e}", expired=expired)
        except Exception as e:  # 防御：任何异常都不应中断刷新循环
            result = credit_parse.error_result(f"查询异常: {e}")
    finally:
        _set_state(aid, False)

    result["updated_at"] = db.now_ts()
    try:
        db.set_account_quota(aid, json.dumps(result, ensure_ascii=False),
                             result["updated_at"])
    except Exception:
        pass
    # 额度刷新后置：检查到该账号额度为 0、且该平台冷却消除不是「无差别消除」时，
    # 直接推进 6h 长冷却（不再等一次空打上游的失败）。放在落库之后，任何刷新
    # 路径（页面手动/自动、导入补齐、失败复检、到期复核）都自动生效。模式分流
    # 的语义见 pool.note_quota。
    try:
        from .proxy import pool as proxy_pool   # 延迟导入，避免循环依赖
        proxy_pool.note_quota(aid, account.get("platform") or "", result)
    except Exception:
        pass
    return result


def refresh_all(account_ids: list[str] | None = None,
                user_id: str = "") -> list[dict]:
    """并发刷新**该用户**全部（或指定）账号（含停用账号：停用只影响反代）。

    原为串行 + 每账号 sleep 0.4s：账号多时单轮耗时 = 账号数 ×（请求耗时 + 0.4s），
    导入几十个账号后前端要等很久、看起来像"刷不出来"。改为小并发（默认 4）：
    总耗时约缩短到 1/4，同时并发数受限以避免触发平台风控。
    """
    if not user_id:
        raise RuntimeError("缺少用户上下文")
    refresh_lock = _user_lock(user_id)
    if not refresh_lock.acquire(blocking=False):
        raise RuntimeError("已有额度刷新任务在执行中")
    try:
        targets = [a for a in db.list_accounts(user_id)
                   if account_ids is None or a["id"] in account_ids]
        if not targets:
            return []

        workers = max(1, min(config.QUOTA_REFRESH_WORKERS, len(targets)))
        out: list[dict] = []
        queue_lock = threading.Lock()
        queue = list(targets)

        def _worker():
            while True:
                with queue_lock:
                    if not queue:
                        return
                    account = queue.pop(0)
                try:
                    res = refresh_account_quota(account)
                except Exception as e:  # 防御：单账号异常不应中断整轮
                    res = credit_parse.error_result(f"刷新异常: {e}")
                with queue_lock:
                    out.append({"id": account["id"], "name": account["name"],
                                "platform": account["platform"], **res})

        threads = [threading.Thread(target=_worker, daemon=True,
                                    name=f"quota-refresh-{i}") for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 保持与账号列表一致的稳定顺序，便于日志/调试对照
        order = {a["id"]: i for i, a in enumerate(targets)}
        out.sort(key=lambda r: order.get(r["id"], 0))
        return out
    finally:
        refresh_lock.release()


def refresh_all_async(account_ids: list[str] | None = None,
                      user_id: str = "") -> None:
    def _worker():
        try:
            refresh_all(account_ids, user_id)
        except Exception as e:
            print(f"[quota] 刷新失败: {e}", flush=True)
    threading.Thread(target=_worker, daemon=True, name="quota-refresh").start()


def refresh_account_async(account_id: str, user_id: str) -> None:
    def _worker():
        a = db.get_account(account_id, user_id)
        if a:
            refresh_account_quota(a)
    threading.Thread(target=_worker, daemon=True, name="quota-refresh-one").start()


def _parsed(account: dict) -> dict | None:
    raw = account.get("quota_json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def has_quota(account: dict) -> bool:
    """该账号是否已有额度快照（含「登录失效」等失败快照）。"""
    return _parsed(account) is not None


def account_quota_view(account: dict) -> dict:
    """账号的额度视图（含缓存数据与刷新状态）。"""
    return {
        "quota": _parsed(account),
        "quota_updated_at": account.get("quota_updated_at"),
        "refreshing": account_refreshing(account["id"]),
    }


def _needs_refresh(account: dict) -> bool:
    """是否需要自动刷新：从未查询过，或快照已过期。"""
    if not _parsed(account):
        return True
    ts = float(account.get("quota_updated_at") or 0)
    return bool(ts and time.time() - ts > _AUTO_MIN_INTERVAL)


def ensure_auto_refresh(user_id: str, force_missing: bool = False) -> bool:
    """额度自动刷新（按用户）：优先补齐「从未查询过」的账号，其次刷新过期快照。

    原实现的问题：只要有缺失账号就整轮刷新全部，且用 10 分钟防抖，导致导入后
    首次刷新若中途被打断（或账号很多、单轮耗时长），缺失账号要等到下一轮才补上，
    表现为"要刷新好几次才显示完整"。

    现在改为：
    1. 优先**只刷缺失账号**（精准补齐，代价小、见效快），且缺失补齐不受长时间防抖限制
       （仅 30 秒最小间隔，避免并发重复触发）；
    2. 没有缺失、只是快照过期时，才做全量刷新，并保留 30 分钟防抖。
    ``force_missing=True``：导入等场景显式要求立即补齐缺失账号。
    """
    with _auto_lock:
        accounts = db.list_accounts(user_id)
        if not accounts:
            return False
        missing = [a for a in accounts if not _parsed(a)]
        now = time.time()
        last = _auto_last.get(user_id, 0.0)

        if missing:
            # 缺失补齐不受 30 分钟防抖影响，只留 30 秒最小间隔防止请求风暴
            if not force_missing and now - last < _AUTO_MISSING_MIN_INTERVAL:
                return False
            _auto_last[user_id] = now
            ids = [a["id"] for a in missing]
        else:
            stale = [a for a in accounts if _needs_refresh(a)]
            if not stale:
                _auto_last[user_id] = now  # 记录检查时间，避免反复扫描
                return False
            if now - last < _AUTO_MIN_INTERVAL:
                return False
            _auto_last[user_id] = now
            ids = None  # None = 全量刷新
    refresh_all_async(ids, user_id)
    return True


def summary(user_id: str) -> dict:
    """聚合**该用户**账号额度：总剩余、按平台、通用/Work 拆分、最近到期。

    自定义提供商（``custom:<id>``）不占固定键：聚进 ``custom`` 字典
    （providerId → {label, credits}），由前端动态渲染卡片。
    """
    total = general = work = 0.0
    by_platform: dict[str, float] = {"workbuddy": 0.0, "workbuddy-intl": 0.0,
                                     "trae": 0.0,
                                     "qoder": 0.0, "zcode": 0.0,
                                     "raccoon": 0.0,
                                     "autoclaw": 0.0, "autoclaw-intl": 0.0}
    earliest = None
    unlimited_count = 0
    expired_count = 0
    missing = 0
    zcode_tokens = 0.0
    custom: dict[str, dict] = {}
    for a in db.list_accounts(user_id):
        data = _parsed(a)
        if not data:
            missing += 1
            continue
        if data.get("expired"):
            expired_count += 1
            continue
        if data.get("unlimited"):
            unlimited_count += 1
            continue
        if not data.get("ok"):
            continue
        remaining = float(data.get("remaining") or 0)
        # ZCode 上游以 token 计量：折算成**积分**后计入总积分，与其它平台同口径
        # （换算比唯一真相源 config.ZCODE_TOKENS_PER_CREDIT，前端经模板注入同值）。
        if a["platform"] == "zcode":
            zcode_tokens += remaining
            remaining = remaining / config.ZCODE_TOKENS_PER_CREDIT
        total += remaining
        platform = a["platform"] or ""
        if platform.startswith("custom:"):
            pid = platform.split(":", 1)[1]
            entry = custom.setdefault(pid, {"credits": 0.0})
            entry["credits"] += remaining
        else:
            by_platform[platform] = by_platform.get(platform, 0.0) + remaining
        if data.get("general") is not None:
            general += float(data.get("general") or 0)
        if data.get("work") is not None:
            work += float(data.get("work") or 0)
        for seg in data.get("segments") or []:
            exp = seg.get("expires_at")
            if exp:
                earliest = exp if earliest is None else min(earliest, exp)
    # 自定义提供商卡片标签：provider 名称（已删除的 provider 回退平台串）
    from .providers import label_of
    for pid, entry in custom.items():
        entry["label"] = label_of(user_id, f"custom:{pid}")
        entry["credits"] = round(entry["credits"], 2)
    # 按注册表序输出分平台额度（前端额度卡按 /api/platforms/meta 渲染）；
    # 旧顶层键保留一个版本周期，前端切换到 by_platform 后删除。
    by_platform_out = {p.key: round(by_platform.get(p.key, 0.0), 2)
                       for p in platform_registry.all_platforms()}
    return {
        "total": round(total, 2),
        "by_platform": by_platform_out,
        # —— 旧顶层键（遗留兼容）——
        "workbuddy": by_platform_out.get("workbuddy", 0.0),
        "workbuddy_intl": by_platform_out.get("workbuddy-intl", 0.0),
        "trae": by_platform_out.get("trae", 0.0),
        "qoder": by_platform_out.get("qoder", 0.0),
        "zcode": by_platform_out.get("zcode", 0.0),              # 已折算积分
        "zcode_tokens": round(zcode_tokens, 2),                    # 原始 token（副显）
        "raccoon": by_platform_out.get("raccoon", 0.0),
        "autoclaw": by_platform_out.get("autoclaw", 0.0),
        "autoclaw_intl": by_platform_out.get("autoclaw-intl", 0.0),
        "custom": custom,
        "general": round(general, 2),
        "work": round(work, 2),
        "earliest_expire": earliest,
        "unlimited_count": unlimited_count,
        "expired_count": expired_count,
        "missing": missing,
    }
