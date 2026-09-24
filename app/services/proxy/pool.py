"""反代账号池：按平台选号 + 冷却状态机 + 会话粘性。

- 候选账号来自 ``accounts`` 表（enabled=1 且 proxy_enabled=1）。
- 按额度剩余（quota_json）降序、其次最久未用，做加权选择。
- 错误分类驱动冷却：401→硬禁用；4008/14018/1005→1min（快照仍有额度）/6h（无额度快照或额度为 0）；4011/429→60s；连续错误→10min。
- 会话粘性（``X-Session-ID`` 等）优先复用同一账号，提升上游缓存命中。
- ``reset(aid)`` 手动清除某账号的冷却/禁用状态（页面「手动恢复」按钮）；
  状态在内存中，服务重启即全部复位。

**Trae 双通道（solo / work）**：Trae 账号的积分分「通用」（general，SOLO
``llm_utils_chat`` 通道消耗）与「Work」（work，``create_agent_task`` 通道消耗）
两池，互不通用。选号时按额度快照给账号定通道（``_channel_prefs``）：通用积分
优先走 solo，work 作为兜底——通用积分耗尽或 solo 冷却时改走 work，让 work
积分与通用积分一样被反代透明消耗。返回的账号 dict 上带 ``_channel`` 供
service 选择对应模块。冷却状态**按 (账号, 通道) 独立**（solo 状态在
``_entries``、work 状态在 ``_work_entries``）：solo 因 4008 冷却不影响同账号
work 通道的调度（反之亦然）；``reset(aid)`` / ``account_state(aid)`` 等对外
接口默认合并两通道（手动恢复一键清干净、状态展示取更严重者）。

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

# Trae 通道标记：solo = 通用积分（llm_utils_chat），work = Work 积分（create_agent_task）
CH_SOLO = "solo"
CH_WORK = "work"
_CHANNELS = (CH_SOLO, CH_WORK)

# 无账号平台（OpenCode Zen）：上游按客户端指纹校验放行免费模型，不需要也不
# 允许添加账号（accounts_router 不收该平台）。选号时返回这里的虚拟模板，冷却
# 状态仍按虚拟 id 记录在 _entries，与普通账号同一套状态机。
# id 前缀 ``virtual:`` 是「非真实账号」的判据：note_error 对它禁用登录失效
# （403 指纹变化会被 classify 成 session_dead，禁用会永久卡死唯一通道）。
VIRTUAL_ACCOUNTS: dict[str, dict] = {
    "opencode-zen": {
        "id": "virtual:opencode-zen",
        "platform": "opencode-zen",
        "name": "OpenCode Zen",
        "enabled": 1,
        "proxy_enabled": 1,
        "credentials": "{}",
        "quota_json": "",
        "_virtual": True,
        "_channel": CH_SOLO,
    },
}

_lock = threading.Lock()
_entries: dict[str, dict] = {}        # 默认通道（solo / WorkBuddy）状态
_work_entries: dict[str, dict] = {}   # Trae Work 通道状态（仅 work 通道用过才有）
_affinity: dict[str, tuple[str, float]] = {}  # session_key -> (account_id, ts)


def _store(channel: str) -> dict:
    return _work_entries if channel == CH_WORK else _entries


def _entry(aid: str, channel: str = CH_SOLO) -> dict:
    store = _store(channel)
    e = store.get(aid)
    if e is None:
        e = {"until": 0.0, "reason": "", "err_count": 0,
             "in_flight": 0, "last_used": 0.0,
             "success": 0, "err": 0, "disabled": False, "kind": ""}
        store[aid] = e
    return e


def _num(value):
    """把值安全转 float；不可转返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _quota(account: dict) -> dict | None:
    """账号额度快照；无快照 / 无效 / 不限量返回 None。"""
    raw = account.get("quota_json")
    if not raw:
        return None
    try:
        q = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(q, dict) or not q.get("ok") or q.get("unlimited"):
        return None
    return q


def _remaining(account: dict) -> float:
    q = _quota(account)
    if q is None:
        return 0.0
    return max(0.0, _num(q.get("remaining")) or 0.0)


def balance_for(account: dict, channel: str = CH_SOLO) -> float:
    """指定通道的快照余额：work → work 积分；solo → 通用积分（旧快照回退总量）。

    Trae 快照里 ``general`` / ``work`` 为 None 表示旧格式（或非 Trae），
    回退到总量 ``remaining``，避免新逻辑误伤旧数据。
    """
    q = _quota(account)
    if q is None:
        return 0.0
    if account.get("platform") == "trae":
        if channel == CH_WORK:
            return max(0.0, _num(q.get("work")) or 0.0)
        general = _num(q.get("general"))
        if general is not None:
            return max(0.0, general)
    return max(0.0, _num(q.get("remaining")) or 0.0)


def _channel_prefs(account: dict) -> list[str]:
    """账号的通道尝试顺序（Trae 双池透明消耗的核心）。

    - 通用积分可用/未知（无快照、旧快照）：``[solo, work]``——solo 优先，
      work 兜底。solo 因额度/限流失败时，**同一请求内**会继续尝试该账号的
      work 通道（快照过期也能自动落到 work，等价参考实现的「4008 自动降级」）。
    - 通用积分已明确耗尽（快照 general=0）：``[work, solo]``——work 先试，
      solo 仅作兜底（快照可能过期，重充后自动恢复）。

    非 Trae：只有 solo。
    """
    if account.get("platform") != "trae":
        return [CH_SOLO]
    q = _quota(account)
    general = _num(q.get("general")) if q else None
    if general is not None and general <= 0:
        return [CH_WORK, CH_SOLO]
    return [CH_SOLO, CH_WORK]


def _healthy(e: dict, now: float) -> bool:
    return not e["disabled"] and e["until"] <= now


def _disabled_locked(aid: str) -> bool:
    """账号是否已在任一通道被标记登录失效（须在持锁上下文中调用）。"""
    for channel in _CHANNELS:
        e = _store(channel).get(aid)
        if e is not None and e["disabled"]:
            return True
    return False


def _resolve_channel(account: dict, now: float, ignore_cooldown: bool = False,
                     prefer: str = "", exclude: set | None = None) -> str | None:
    """账号当前该走哪个通道；全部不可用返回 None（须在持锁上下文中调用）。

    ``exclude`` 可含 ``(账号id, 通道)`` 对（本次请求已尝试过的组合）；
    ``prefer``（如请求显式指定 Work 模型）只调整候选通道的优先级。
    """
    prefs = _channel_prefs(account)
    if prefer and prefer in prefs:
        prefs = [prefer] + [c for c in prefs if c != prefer]
    for channel in prefs:
        if exclude and (account["id"], channel) in exclude:
            continue
        e = _entry(account["id"], channel)
        if ignore_cooldown:
            if not e["disabled"]:
                return channel
        elif _healthy(e, now):
            return channel
    return None


def _candidates(platform: str, user_id: str) -> list[dict]:
    out = []
    for a in db.list_accounts(user_id):
        if a["platform"] != platform or not a["enabled"]:
            continue
        if not a.get("proxy_enabled", 1):
            continue
        out.append(a)
    return out


def _virtual_pick(platform: str, user_id: str, exclude: set,
                  ignore_cooldown: bool) -> dict | None:
    """无账号平台的「选号」：返回虚拟账号模板（冷却态仍生效）。"""
    tmpl = VIRTUAL_ACCOUNTS[platform]
    if tmpl["id"] in exclude:
        return None
    now = time.time()
    with _lock:
        e = _entry(tmpl["id"], CH_SOLO)
        if ignore_cooldown:
            if e["disabled"]:
                return None
        elif not _healthy(e, now):
            return None
        e["last_used"] = now
    acc = dict(tmpl)
    acc["user_id"] = user_id
    return acc


def pick(platform: str, session_key: str = "", user_id: str = "",
         exclude: set | None = None, ignore_cooldown: bool = False,
         prefer_channel: str = "") -> dict | None:
    """从**该用户**的可用账号里选一个。exclude 为本次已尝试过的账号 id 或
    ``(账号id, 通道)`` 对。返回账号 dict 上带 ``_channel`` 供 service 选择模块。

    Trae 双通道：候选账号按额度快照决定通道（见 ``_channel_prefs``）；同一个
    账号的两个通道可分别尝试（solo 失败换号重试时，仍可再试它的 work 通道）。

    ``ignore_cooldown=True`` 供模型列表拉取使用：拉清单不吃额度，账号即使
    因额度耗尽在冷却中也能返回真实模型表（否则会静默回退静态表）。
    登录失效（disabled）的账号仍会被排除。
    """
    if not user_id:
        return None
    exclude = exclude or set()
    if platform in VIRTUAL_ACCOUNTS:
        # 无账号平台：不查库，直接返回虚拟账号（仍尊重 exclude/冷却）
        return _virtual_pick(platform, user_id, exclude, ignore_cooldown)
    now = time.time()
    with _lock:
        cands = []
        for a in _candidates(platform, user_id):
            if a["id"] in exclude:
                continue
            if ignore_cooldown and _disabled_locked(a["id"]):
                continue
            channel = _resolve_channel(a, now, ignore_cooldown=ignore_cooldown,
                                       prefer=prefer_channel, exclude=exclude)
            if channel is None:
                continue
            a["_channel"] = channel
            cands.append(a)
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
                            _entry(aid, a["_channel"])["last_used"] = now
                            return a
                else:
                    _affinity.pop(session_key, None)

        # 评分：通道优先（solo 优先、work 兜底 / 显式要求 work 时反之）
        #       + 额度占比 *10 + 闲置补偿（最多 5）+ 成功率 *3
        max_rem = max([_remaining(a) for a in cands] + [1.0]) or 1.0
        def score(a):
            e = _entry(a["id"], a["_channel"])
            idle_h = (now - e["last_used"]) / 3600 if e["last_used"] else 999
            total = e["success"] + e["err"]
            rate = e["success"] / total if total else 1.0
            if prefer_channel == CH_WORK:
                bonus = 100.0 if a["_channel"] == CH_WORK else 0.0
            else:
                # 普通请求：有通用积分的账号优先走 solo，work 仅作兜底
                bonus = 30.0 if a["_channel"] == CH_SOLO else 0.0
            return (bonus + (_remaining(a) / max_rem) * 10
                    + min(idle_h * 0.5, 5.0) + rate * 3)

        cands.sort(key=score, reverse=True)
        chosen = cands[0]
        _entry(chosen["id"], chosen["_channel"])["last_used"] = now
        if session_key:
            if len(_affinity) >= AFFINITY_MAX:
                # 惰性清理最旧的一半
                for k, _ in sorted(_affinity.items(), key=lambda kv: kv[1][1])[:AFFINITY_MAX // 2]:
                    _affinity.pop(k, None)
            _affinity[session_key] = (chosen["id"], now)
        return chosen


def acquire(aid: str, channel: str = CH_SOLO) -> None:
    with _lock:
        _entry(aid, channel)["in_flight"] += 1


def release(aid: str, channel: str = CH_SOLO) -> None:
    with _lock:
        e = _entry(aid, channel)
        e["in_flight"] = max(0, e["in_flight"] - 1)


def note_success(aid: str, channel: str = CH_SOLO) -> None:
    with _lock:
        e = _entry(aid, channel)
        e["success"] += 1
        e["err_count"] = 0
        e["until"] = 0.0
        e["reason"] = ""
        e["kind"] = ""


def note_session_dead(aid: str) -> None:
    """标记账号登录失效：两个通道一起禁用（token 两通道共用）。"""
    with _lock:
        for channel in _CHANNELS:
            e = _entry(aid, channel)
            e["disabled"] = True
            e["reason"] = "登录已失效"


def note_error(aid: str, kind: str, channel: str = CH_SOLO) -> None:
    """按错误类别更新冷却状态（按通道独立）。

    ``ERR_NONE``（未知业务码/无状态信息）不计入：多半是请求本身的问题，
    不该让账号背锅被冷却。

    权益不足（``ERR_PLAN_LIMIT``）时按**该通道**的额度快照分支：仍有余额→
    短冷却（``PLAN_COOLDOWN_SHORT``，尽快自动重试）；余额为 0 或无快照→长
    冷却（``PLAN_COOLDOWN_LONG``），避免反复空打上游。

    登录失效（``ERR_SESSION_DEAD``）与通道无关：两个通道一起禁用。
    """
    if not kind or kind == ERR_NONE:
        return
    if aid.startswith("virtual:"):
        # 无账号平台（虚拟账号）特判：全站共享唯一通道，冷却打击面是整个平台。
        if kind == ERR_SESSION_DEAD:
            # 没有登录态可失效：403 是上游指纹/校验策略变化，
            # 禁用会永久卡死唯一通道，降级为短冷却等上游策略恢复。
            kind = ERR_SOFT_RATE
        elif kind in (ERR_NOT_FOUND, ERR_CLIENT):
            # 请求本身的问题（模型名拼错/参数错误）：换「账号」无意义，
            # 真实账号这里冷却单个账号，虚拟账号会误伤全站，直接不冷却。
            return
    if kind == ERR_SESSION_DEAD:
        with _lock:
            e = _entry(aid, channel)
            e["err"] += 1
            e["kind"] = kind
        note_session_dead(aid)
        return
    if kind == ERR_PLAN_LIMIT:
        if aid.startswith("virtual:"):
            # 虚拟账号不在 accounts 表、无快照可查：按「仍有余额」走短冷却，
            # 否则会落到 6h 长冷却、把全站唯一通道冻结一整个下午。
            has_balance = True
        else:
            # 锁外读库（db 有自己的锁），按通道判断快照是否仍有余额
            acct = db.get_account_by_id(aid)
            has_balance = acct is not None and balance_for(acct, channel) > 0
    now = time.time()
    with _lock:
        e = _entry(aid, channel)
        e["err"] += 1
        e["kind"] = kind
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
    solo / work 两个通道一起清除。
    注意：登录失效清标后，若凭证真的已过期，下次上游 401 会再次禁用——
    应在使用者重新授权后或确信是误判时再恢复。累计的 success/err 统计
    保留不动（仅供选号评分）。
    """
    now = time.time()
    with _lock:
        found = False
        abnormal = False
        for store in (_entries, _work_entries):
            e = store.get(aid)
            if e is None:
                continue
            found = True
            if e["disabled"] or e["until"] > now:
                abnormal = True
            e["until"] = 0.0
            e["reason"] = ""
            e["kind"] = ""
            e["disabled"] = False
            e["err_count"] = 0
        return found and abnormal


def blocking_reason(platform: str, user_id: str,
                    exclude: set | None = None) -> str:
    """池中选不出账号时，返回主要阻塞类别（供 service 映射准确的错误码）。

    - 所有候选都在冷却：取优先级最高的类别（权益不足 > 限流 > 连续错误），
      让「额度用尽」返回 429 而不是笼统的 502。类别从 solo / work 两通道合并。
    - 无候选（未启用/未勾选反代）或全部登录失效：返回 ``""``（由调用方给通用错误）。
    - 无账号平台（VIRTUAL_ACCOUNTS）：候选不在库里，直接读虚拟账号的状态条目。
    """
    exclude = exclude or set()
    if platform in VIRTUAL_ACCOUNTS:
        with _lock:
            e = _entries.get(VIRTUAL_ACCOUNTS[platform]["id"])
            if e is None:
                return ""
            # 按 kind 判定（与下方真实账号分支同语义）：连续错误等其它冷却
            # 返回 ERR_NONE → 调用方给通用 502，不要一律误报成限流 429。
            if e.get("kind") == ERR_PLAN_LIMIT:
                return ERR_PLAN_LIMIT
            if e.get("kind") == ERR_SOFT_RATE:
                return ERR_SOFT_RATE
            if e.get("disabled"):
                return ERR_SESSION_DEAD
            return ERR_NONE if e.get("kind") else ""
    with _lock:
        cands = [a for a in _candidates(platform, user_id) if a["id"] not in exclude]
        if not cands:
            return ""
        kinds = set()
        any_disabled = False
        for a in cands:
            for channel in _CHANNELS:
                e = _store(channel).get(a["id"])
                if e is None:
                    continue
                if e.get("kind"):
                    kinds.add(e["kind"])
                if e["disabled"]:
                    any_disabled = True
        if ERR_PLAN_LIMIT in kinds:
            return ERR_PLAN_LIMIT
        if ERR_SOFT_RATE in kinds:
            return ERR_SOFT_RATE
        if any_disabled:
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
    if ("quota" in lower and "exceed" in lower
            or "isquotaexceeded" in lower
            or "insufficient" in lower
            or "额度已用尽" in body or "额度不足" in body):
        return ERR_PLAN_LIMIT
    # Qoder 业务侧额度不足（cosy 信封 body 内的文案）
    if ("credit" in lower and ("insufficient" in lower or "not enough" in lower)
            or "积分不足" in body or "余额不足" in body):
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


def _state_of(e: dict, now: float) -> dict:
    return {
        "healthy": _healthy(e, now),
        "cooling": e["until"] > now,
        "cooldown_until": e["until"] or None,
        "reason": e["reason"],
        "disabled": e["disabled"],
        "in_flight": e["in_flight"],
    }


def _merge_state(states: list[dict]) -> dict:
    """合并多通道状态：disabled / 冷却取更严重者，冷却截止取最晚。"""
    current = {"healthy": True, "cooling": False, "cooldown_until": None,
               "reason": "", "disabled": False, "in_flight": 0}
    for st in states:
        current["in_flight"] += st["in_flight"]
        if st["disabled"]:
            current["disabled"] = True
            current["reason"] = current["reason"] or st["reason"]
        if st["cooling"]:
            current["cooling"] = True
            if (current["cooldown_until"] or 0) < (st["cooldown_until"] or 0):
                current["cooldown_until"] = st["cooldown_until"]
            current["reason"] = current["reason"] or st["reason"]
    current["healthy"] = not current["disabled"] and not current["cooling"]
    if not current["cooling"]:
        current["cooldown_until"] = None
    return current


def account_state(aid: str, now: float | None = None) -> dict:
    """单个账号的反代运行态（树视图等使用）；无请求记录的账号返回默认空闲态。

    solo / work 两通道状态合并展示（disabled / 冷却取更严重者）。
    """
    now = now if now is not None else time.time()
    with _lock:
        states = []
        for channel in _CHANNELS:
            e = _store(channel).get(aid)
            if e is not None:
                states.append(_state_of(e, now))
        if not states:
            return {"healthy": True, "cooling": False, "cooldown_until": None,
                    "reason": "", "disabled": False, "in_flight": 0}
        return _merge_state(states)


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
