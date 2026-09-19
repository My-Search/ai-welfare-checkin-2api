"""反代账号池：按平台选号 + 冷却状态机 + 会话粘性。

- 候选账号来自 ``accounts`` 表（enabled=1 且 proxy_enabled=1）。
- 按额度剩余（quota_json）降序、其次最久未用，做加权选择。
- 错误分类驱动冷却：401→硬禁用；4008/14018/1005→1min（快照仍有额度）/6h（无额度快照或额度为 0）；4011/429→60s；连续错误→10min。
- 会话粘性（``X-Session-ID`` 等）优先复用同一账号，提升上游缓存命中。
- ``reset(aid)`` 手动清除某账号的冷却/禁用状态（页面「手动恢复」按钮）；
  状态在内存中，服务重启即全部复位。

注意：**流内业务错误**（HTTP 200 + ``event: error`` / 错误 JSON）也走
``classify(200, body)`` 判定，Trae 的 4008、WorkBuddy 的 14018 必须能识别，
否则额度耗尽账号会被当成健康账号反复选中。
"""
import json
import re
import threading
import time

from ... import db

# 错误类别
ERR_NONE = "none"
ERR_PLAN_LIMIT = "plan_limit"      # 权益不足（Trae 1005/4008、WorkBuddy 14018）
ERR_SOFT_RATE = "soft_rate"        # 限流（Trae 4011 / HTTP 429）
ERR_SESSION_DEAD = "session_dead"  # 登录失效（401/403、Trae 1001、WorkBuddy 12153）
ERR_NOT_FOUND = "not_found"        # 404
ERR_SERVER = "server"              # 5xx
ERR_CLIENT = "client"              # 其它 4xx

PLAN_COOLDOWN_SHORT = 60        # 权益不足但额度快照仍有余额：短冷却，尽快自动重试
PLAN_COOLDOWN_LONG = 6 * 3600   # 权益不足且额度用尽/无快照：长冷却，避免反复空打上游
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
             "success": 0, "err": 0, "disabled": False, "kind": ""}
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


def _candidates(platform: str, user_id: str) -> list[dict]:
    out = []
    for a in db.list_accounts(user_id):
        if a["platform"] != platform or not a["enabled"]:
            continue
        if not a.get("proxy_enabled", 1):
            continue
        out.append(a)
    return out


def _healthy(e: dict, now: float) -> bool:
    return not e["disabled"] and e["until"] <= now


def pick(platform: str, session_key: str = "", user_id: str = "",
         exclude: set | None = None, ignore_cooldown: bool = False) -> dict | None:
    """从**该用户**的可用账号里选一个。exclude 为本次请求已尝试过的账号 id。

    ``ignore_cooldown=True`` 供模型列表拉取使用：拉清单不吃额度，账号即使
    因额度耗尽在冷却中也能返回真实模型表（否则会静默回退静态表）。
    登录失效（disabled）的账号仍会被排除。
    """
    if not user_id:
        return None
    exclude = exclude or set()
    now = time.time()
    with _lock:
        if ignore_cooldown:
            cands = [a for a in _candidates(platform, user_id)
                     if a["id"] not in exclude and not _entry(a["id"])["disabled"]]
        else:
            cands = [a for a in _candidates(platform, user_id)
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
        e["kind"] = ""


def note_error(aid: str, kind: str) -> None:
    """按错误类别更新冷却状态。

    ``ERR_NONE``（未知业务码/无状态信息）不计入：多半是请求本身的问题，
    不该让账号背锅被冷却。

    权益不足（``ERR_PLAN_LIMIT``）时按额度快照分支：仍有余额→短冷却
    （``PLAN_COOLDOWN_SHORT``，尽快自动重试）；余额为 0 或无快照→长冷却
    （``PLAN_COOLDOWN_LONG``），避免反复空打上游。
    """
    if not kind or kind == ERR_NONE:
        return
    now = time.time()
    if kind == ERR_PLAN_LIMIT:
        # 锁外读库（db 有自己的锁），快照判断是否仍有额度
        acct = db.get_account_by_id(aid)
        has_balance = acct is not None and _remaining(acct) > 0
    with _lock:
        e = _entry(aid)
        e["err"] += 1
        e["kind"] = kind
        if kind == ERR_SESSION_DEAD:
            e["disabled"] = True
            e["reason"] = "登录已失效"
            return
        if kind == ERR_PLAN_LIMIT:
            if has_balance:
                e["until"] = now + PLAN_COOLDOWN_SHORT
                e["reason"] = "权益不足（额度快照仍有余额，短冷却重试）"
            else:
                e["until"] = now + PLAN_COOLDOWN_LONG
                e["reason"] = "权益不足（额度已用尽）"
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


def reset(aid: str) -> bool:
    """手动恢复：清除该账号的反代异常态（冷却期 / 登录失效标记）。

    由页面「手动恢复」按钮调用。返回是否确实清除了异常状态。
    注意：登录失效清标后，若凭证真的已过期，下次上游 401 会再次禁用——
    应在使用者重新授权后或确信是误判时再恢复。累计的 success/err 统计
    保留不动（仅供选号评分）。
    """
    now = time.time()
    with _lock:
        e = _entries.get(aid)
        if e is None:
            return False
        abnormal = e["disabled"] or e["until"] > now
        e["until"] = 0.0
        e["reason"] = ""
        e["kind"] = ""
        e["disabled"] = False
        e["err_count"] = 0
        return abnormal


def blocking_reason(platform: str, user_id: str,
                    exclude: set | None = None) -> str:
    """池中选不出账号时，返回主要阻塞类别（供 service 映射准确的错误码）。

    - 所有候选都在冷却：取优先级最高的类别（权益不足 > 限流 > 连续错误），
      让「额度用尽」返回 429 而不是笼统的 502。
    - 无候选（未启用/未勾选反代）或全部登录失效：返回 ``""``（由调用方给通用错误）。
    """
    exclude = exclude or set()
    with _lock:
        cands = [a for a in _candidates(platform, user_id) if a["id"] not in exclude]
        if not cands:
            return ""
        kinds = {_entry(a["id"]).get("kind") or "" for a in cands}
        if ERR_PLAN_LIMIT in kinds:
            return ERR_PLAN_LIMIT
        if ERR_SOFT_RATE in kinds:
            return ERR_SOFT_RATE
        if any(_entry(a["id"])["disabled"] for a in cands):
            return ERR_SESSION_DEAD
        return ERR_NONE if kinds else ""


def classify(status: int, body: str = "") -> str:
    """按 HTTP 状态码 + 响应体判定错误类别。

    响应体可能是：
    - HTTP 错误体（4xx/5xx 的 JSON）；
    - **HTTP 200 的流内业务错误**（SOLO ``event: error`` 的 data、
      CodeBuddy SSE 里的错误帧），此时只能靠业务码判定。

    业务码对齐上游：Trae ``1005/4008`` 权益不足、``4011`` 限流、``1001`` 认证失败；
    WorkBuddy ``14018`` 额度用尽（可能包在 ``error.data.code``）、``12153`` 会话失效。
    """
    lower = (body or "").lower()
    # 1) 业务码优先（可能嵌在 error.data.code 等任意层级，用正则宽松提取所有 code 值）
    for m in re.finditer(r'"code"\s*:\s*"?(\d{3,5})"?', body or ""):
        code = int(m.group(1))
        if code in (1005, 4008, 14018):
            return ERR_PLAN_LIMIT
        if code == 4011:
            return ERR_SOFT_RATE
        if code in (1001, 12153):
            return ERR_SESSION_DEAD
    # 兼容无引号/嵌套写法兜底（旧实现只认 1005 的 JSON 文本）
    if '"code":1005' in body or '"code": 1005' in body or ("1005" in body and "plan" in lower):
        return ERR_PLAN_LIMIT
    # 2) 文本兜底：额度类文案
    if "exceeded the quota" in lower or "额度已用尽" in body or "额度不足" in body:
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


def account_state(aid: str, now: float | None = None) -> dict:
    """单个账号的反代运行态（树视图等使用）；无请求记录的账号返回默认空闲态。"""
    now = now if now is not None else time.time()
    with _lock:
        e = _entries.get(aid)
        if e is None:
            return {"healthy": True, "cooling": False, "cooldown_until": None,
                    "reason": "", "disabled": False, "in_flight": 0}
        return {
            "healthy": _healthy(e, now),
            "cooling": e["until"] > now,
            "cooldown_until": e["until"] or None,
            "reason": e["reason"],
            "disabled": e["disabled"],
            "in_flight": e["in_flight"],
        }


def status(user_id: str) -> list[dict]:
    """该用户的账号池状态（供反代页展示）。"""
    now = time.time()
    out = []
    for a in db.list_accounts(user_id):
        if not a.get("proxy_enabled", 1):
            continue
        st = account_state(a["id"], now)
        st["healthy"] = st["healthy"] and bool(a["enabled"])
        out.append({
            "id": a["id"], "name": a["name"], "platform": a["platform"],
            "enabled": bool(a["enabled"]),
            **st,
            "remaining": _remaining(a),
        })
    return out
