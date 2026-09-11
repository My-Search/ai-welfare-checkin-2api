"""反代账号池：按平台选号 + 冷却状态机 + 会话粘性。

- 候选账号来自 ``accounts`` 表（enabled=1 且 proxy_enabled=1）。
- 按额度剩余（quota_json）降序、其次最久未用，做加权选择。
- 错误分类驱动冷却：401→硬禁用；1005→12h；429→60s；连续错误→10min。
- 会话粘性（``X-Session-ID`` 等）优先复用同一账号，提升上游缓存命中。
"""
import json
import threading
import time

from ... import db

# 错误类别
ERR_NONE = "none"
ERR_PLAN_LIMIT = "plan_limit"      # 权益不足（1005/4008）
ERR_SOFT_RATE = "soft_rate"        # 限流（429）
ERR_SESSION_DEAD = "session_dead"  # 登录失效（401/403）
ERR_NOT_FOUND = "not_found"        # 404
ERR_SERVER = "server"              # 5xx
ERR_CLIENT = "client"              # 其它 4xx

PLAN_COOLDOWN = 12 * 3600
SOFT_COOLDOWN = 60
ERR_THRESHOLD = 3
ERR_COOLDOWN = 10 * 60
AFFINITY_TTL = 30 * 60
AFFINITY_MAX = 500

_lock = threading.Lock()
_entries: dict[str, dict] = {}
_affinity: dict[str, tuple[str, float]] = {}  # session_key -> (account_id, ts)


def _entry(aid: str) -> dict:
    e = _entries.get(aid)
    if e is None:
        e = {"until": 0.0, "reason": "", "err_count": 0,
             "in_flight": 0, "last_used": 0.0,
             "success": 0, "err": 0, "disabled": False}
        _entries[aid] = e
    return e


def _remaining(account: dict) -> float:
    raw = account.get("quota_json")
    if not raw:
        return 0.0
    try:
        q = json.loads(raw)
    except (ValueError, TypeError):
        return 0.0
    if not isinstance(q, dict) or not q.get("ok") or q.get("unlimited"):
        return 0.0
    try:
        return float(q.get("remaining") or 0)
    except (TypeError, ValueError):
        return 0.0


def _candidates(platform: str) -> list[dict]:
    out = []
    for a in db.list_accounts():
        if a["platform"] != platform or not a["enabled"]:
            continue
        if not a.get("proxy_enabled", 1):
            continue
        out.append(a)
    return out


def _healthy(e: dict, now: float) -> bool:
    return not e["disabled"] and e["until"] <= now


def pick(platform: str, session_key: str = "", exclude: set | None = None) -> dict | None:
    """选一个可用账号。exclude 为本次请求已尝试过的账号 id。"""
    exclude = exclude or set()
    now = time.time()
    with _lock:
        cands = [a for a in _candidates(platform)
                 if a["id"] not in exclude and _healthy(_entry(a["id"]), now)]
        if not cands:
            return None

        # 会话粘性：命中且仍健康则复用
        if session_key:
            hit = _affinity.get(session_key)
            if hit:
                aid, ts = hit
                if now - ts < AFFINITY_TTL:
                    for a in cands:
                        if a["id"] == aid:
                            _entry(aid)["last_used"] = now
                            return a
                else:
                    _affinity.pop(session_key, None)

        # 评分：额度占比 *10 + 闲置补偿（最多 5）+ 成功率 *3
        max_rem = max([_remaining(a) for a in cands] + [1.0]) or 1.0
        def score(a):
            e = _entry(a["id"])
            idle_h = (now - e["last_used"]) / 3600 if e["last_used"] else 999
            total = e["success"] + e["err"]
            rate = e["success"] / total if total else 1.0
            return (_remaining(a) / max_rem) * 10 + min(idle_h * 0.5, 5.0) + rate * 3

        cands.sort(key=score, reverse=True)
        chosen = cands[0]
        _entry(chosen["id"])["last_used"] = now
        if session_key:
            if len(_affinity) >= AFFINITY_MAX:
                # 惰性清理最旧的一半
                for k, _ in sorted(_affinity.items(), key=lambda kv: kv[1][1])[:AFFINITY_MAX // 2]:
                    _affinity.pop(k, None)
            _affinity[session_key] = (chosen["id"], now)
        return chosen


def acquire(aid: str) -> None:
    with _lock:
        _entry(aid)["in_flight"] += 1


def release(aid: str) -> None:
    with _lock:
        e = _entry(aid)
        e["in_flight"] = max(0, e["in_flight"] - 1)


def note_success(aid: str) -> None:
    with _lock:
        e = _entry(aid)
        e["success"] += 1
        e["err_count"] = 0
        e["until"] = 0.0
        e["reason"] = ""


def note_error(aid: str, kind: str) -> None:
    """按错误类别更新冷却状态。"""
    now = time.time()
    with _lock:
        e = _entry(aid)
        e["err"] += 1
        if kind == ERR_SESSION_DEAD:
            e["disabled"] = True
            e["reason"] = "登录已失效"
            return
        if kind == ERR_PLAN_LIMIT:
            e["until"] = now + PLAN_COOLDOWN
            e["reason"] = "权益不足"
            return
        if kind == ERR_SOFT_RATE:
            e["until"] = now + SOFT_COOLDOWN
            e["reason"] = "限流"
            return
        if kind == ERR_NOT_FOUND:
            e["until"] = now + SOFT_COOLDOWN
            e["reason"] = "资源不存在"
            return
        # 其它错误累计到阈值才冷却
        e["err_count"] += 1
        if e["err_count"] >= ERR_THRESHOLD:
            e["until"] = now + ERR_COOLDOWN
            e["reason"] = "连续错误"
            e["err_count"] = 0


def classify(status: int, body: str = "") -> str:
    """按 HTTP 状态码 + 响应体判定错误类别。"""
    lower = (body or "").lower()
    if '"code":1005' in body or '"code": 1005' in body or ("1005" in body and "plan" in lower):
        return ERR_PLAN_LIMIT
    if status in (401, 403):
        return ERR_SESSION_DEAD
    if status == 429:
        return ERR_SOFT_RATE
    if status == 404:
        return ERR_NOT_FOUND
    if status >= 500:
        return ERR_SERVER
    if status >= 400:
        return ERR_CLIENT
    return ERR_NONE


def status() -> list[dict]:
    """账号池状态（供管理页展示）。"""
    now = time.time()
    out = []
    for a in db.list_accounts():
        if not a.get("proxy_enabled", 1):
            continue
        e = _entry(a["id"])
        out.append({
            "id": a["id"], "name": a["name"], "platform": a["platform"],
            "enabled": bool(a["enabled"]),
            "healthy": _healthy(e, now) and bool(a["enabled"]),
            "cooling": e["until"] > now,
            "cooldown_until": e["until"] or None,
            "reason": e["reason"],
            "disabled": e["disabled"],
            "in_flight": e["in_flight"],
            "remaining": _remaining(a),
        })
    return out
