"""聚合路由（入口模型）：把多个「平台/模型」聚合成一个对外模型名。

语义与参考项目（my-ai-api 的入口模型）对齐，但只保留最小可用的一套：

- **对外模型名**：客户端填入口模型名（不含 ``/``），反代把它解析成一条成员队列；
  客户端填 ``平台/模型`` 时仍是**直连**，不经过入口模型。
- **路由方式（routing_mode）**：
  - ``ordered``（顺序，默认）：成员按 ``sort_order`` 依次尝试；
  - ``sticky``（粘性）：同一会话优先固定命中同一个成员（加权一致性哈希），
    命中成员失败时**回退到其余成员**（日志标注 ``sticky_fallback``）；
  - ``latency``（最小首字节）：按成员实测首字节耗时（EWMA）从短到长排序；
  - ``speed``（最大输出速度）：按成员实测输出速度（EWMA，token/s）从高到低排序。
  四种方式都保留「失败继续试下一个成员」的语义，只改变**先试谁**。
- **回退（failover）**：某个成员的所有账号都失败才换下一个成员。
- **统计**：latency / speed 依赖 ``member_stats`` 采集的成员级样本；没有
  样本的成员先试一次拿样本（探索），有失败但从未成功的成员排到最后。

粘性 key 的取法（与参考实现一致）：优先用客户端会话头，其次用「system prompt +
前 3 条消息」的文本前缀哈希——同一会话后续轮次只在末尾追加，前缀不变，因此 key
稳定；不同会话则互相区分。
"""
import hashlib
import json
import math
import threading
import time

from ... import db

STRATEGY_FAILOVER = "failover"

# 路由方式（入口模型级）
ROUTING_ORDERED = "ordered"
ROUTING_STICKY = "sticky"
ROUTING_LATENCY = "latency"
ROUTING_SPEED = "speed"
ROUTING_MODES = (ROUTING_ORDERED, ROUTING_STICKY, ROUTING_LATENCY, ROUTING_SPEED)
ROUTING_LABELS = {
    ROUTING_ORDERED: "顺序",
    ROUTING_STICKY: "粘性",
    ROUTING_LATENCY: "最小首字节",
    ROUTING_SPEED: "最大输出速度",
}

# 思考强度覆盖模式（入口模型级）：
# - off   不干预，客户端传什么就用什么（默认）
# - force 强制覆盖：无论客户端传了什么，一律用配置的强度
# - fill  仅在客户端没指定强度时补上配置值
EFFORT_OFF = "off"
EFFORT_FORCE = "force"
EFFORT_FILL = "fill"
EFFORT_MODES = (EFFORT_OFF, EFFORT_FORCE, EFFORT_FILL)

# 合法的思考强度档位。``none`` 表示「关掉思考」，映射为删除强度字段
# （上游对 none 的理解不一致：有的报 400，有的当 medium 处理）。
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_ALIASES = {"off": "none", "disabled": "none", "disable": "none",
                   "minimum": "minimal", "min": "minimal",
                   "med": "medium", "mid": "medium", "normal": "medium",
                   "hi": "high", "x-high": "xhigh", "extra-high": "xhigh",
                   "highest": "max", "maximum": "max"}

# 客户端可能用来表达「思考强度」的字段。覆盖时要一并处理，否则不同客户端
# 会从别的字段把强度又传回去（Cline 用 reasoning_effort，OpenAI Responses
# 风格用 reasoning.effort，Anthropic 风格用 thinking）。
_EFFORT_FIELDS = ("reasoning_effort", "reasoning", "thinking")

# 粘性命中 / 粘性回退 / 直连的日志标注（写入 proxy_logs.route_source）
ROUTE_STICKY = "sticky"
ROUTE_STICKY_FALLBACK = "sticky_fallback"
# 按性能排序时先试的成员 / 后备成员（同样写入 route_source，便于日志区分）
ROUTE_LATENCY = "latency"
ROUTE_LATENCY_FALLBACK = "latency_fallback"
ROUTE_SPEED = "speed"
ROUTE_SPEED_FALLBACK = "speed_fallback"
PERF_SOURCES = {
    ROUTING_LATENCY: (ROUTE_LATENCY, ROUTE_LATENCY_FALLBACK),
    ROUTING_SPEED: (ROUTE_SPEED, ROUTE_SPEED_FALLBACK),
}
# 冷启动探测：成员还没有样本时轮流把它排到第一，先测一次再回到实测排序
ROUTE_LATENCY_PROBE = "latency_probe"
ROUTE_SPEED_PROBE = "speed_probe"
PROBE_SOURCES = {
    ROUTING_LATENCY: ROUTE_LATENCY_PROBE,
    ROUTING_SPEED: ROUTE_SPEED_PROBE,
}

# 冷启动探测的调度状态（进程内）：
# - ``_explore_cursor[entry_id]``：轮询游标，保证每个无样本成员都能轮到一次；
# - ``_probe_blocked[(entry_id, member_id)]``：探测遇到「请求级错误」（成员
#   配置错误/模型名不存在等）时短暂拉黑，避免每条请求都在同一个坏成员上失败。
_EXPLORE_LOCK = threading.Lock()
_explore_cursor: dict[str, int] = {}
_probe_blocked: dict[tuple[str, str], float] = {}
# 探测失败后的冷却：到期后允许再探测一次，兼顾「上游恢复」与「不要反复撞墙」。
PROBE_BLOCK_SECONDS = 300.0
# 「成功过但该指标缺失」（例如上游一直不报 usage）的成员最多探测这么多次：
# 不能因为拿不到样本就每条请求都把它排第一。
PROBE_MAX_ATTEMPTS = 3

# 入口模型列表的短 TTL 缓存：反代请求路径每个请求都会查一次，避免每次都打库；
# 写操作（增删改/排序）立即失效，所以最长只会陈旧 3 秒。
_CACHE_TTL = 3.0
_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, list[dict]]] = {}


def invalidate(user_id: str = "") -> None:
    """清缓存（user_id 为空清全部）。"""
    with _cache_lock:
        if not user_id:
            _cache.clear()
            return
        _cache.pop(user_id, None)


def _entries(user_id: str) -> list[dict]:
    now = time.time()
    with _cache_lock:
        hit = _cache.get(user_id)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    entries = db.list_entry_models(user_id)
    for e in entries:
        e["members"] = db.list_entry_members(e["id"], user_id)
    with _cache_lock:
        _cache[user_id] = (time.time(), entries)
    return entries


def find_entry(user_id: str, model_name: str) -> dict | None:
    """按对外模型名找入口模型（只返回启用的）。"""
    name = (model_name or "").strip()
    if not name:
        return None
    for e in _entries(user_id):
        if e["name"] == name:
            return e if e.get("enabled") else None
    return None


def find_entry_any(user_id: str, model_name: str) -> dict | None:
    """按对外模型名找入口模型（**含已停用**），用于给出「已停用」而非「未知模型」的报错。"""
    name = (model_name or "").strip()
    if not name:
        return None
    for e in _entries(user_id):
        if e["name"] == name:
            return e
    return None


def entry_names(user_id: str) -> set[str]:
    return {e["name"] for e in _entries(user_id) if e.get("enabled")}


def enabled_members(entry: dict) -> list[dict]:
    return [m for m in entry.get("members") or [] if m.get("enabled")]


def _u64(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def _weight(member: dict) -> int:
    try:
        w = int(member.get("weight") or 1)
    except (TypeError, ValueError):
        w = 1
    return max(1, w)


def _member_key(member: dict) -> str:
    return f"{member.get('platform')}/{member.get('model')}"


def sticky_pick(members: list[dict], key: str) -> dict:
    """加权一致性哈希（rendezvous / HRW）：成员增删只影响少量会话。

    每个成员的得分 ``-w / ln(u)``（u 为 key+成员 的哈希映射到 (0,1)），取最大者。
    成员权重越大越容易命中；权重相同即退化为普通 HRW。
    """
    best, best_score = members[0], -math.inf
    for m in members:
        u = (_u64(f"{key}\x00{_member_key(m)}") + 1) / float(1 << 64)
        score = -_weight(m) / math.log(u)
        if score > best_score:
            best, best_score = m, score
    return best


def order_members(entry: dict, sticky_key: str = "",
                  stats: dict | None = None) -> list[tuple[dict, str]]:
    """返回成员的尝试顺序 ``[(member, route_source)]``。

    - ``ordered``：按 sort_order 原样（route_source 为空）；
    - ``sticky``：命中成员排第一（route_source=sticky），其余成员按 sort_order
      跟随（标 sticky_fallback），承接时由调用方决定日志口径——这里先标注好，
      调用方直接使用；
    - ``latency`` / ``speed``：按成员统计排序，首个成员标 ``latency`` /
      ``speed``，其余标 ``*_fallback``；没有样本的成员排在有样本的成员之后，
      但仍先于「失败过且从未成功」的成员（探索与避险兼顾）。
      **冷启动**（成员还没有该指标的样本）时，逐个轮询把无样本成员排到第一
      探测一次（标 ``*_probe``），否则请求总在第一个健康成员上成功，其余成员
      永远拿不到首个样本，性能排序也就永远学不出来。

    ``stats`` 为 ``{member_id: 统计快照}``（见 member_stats.snapshot），
    缺省时按无统计处理（等价全部成员同分，保持配置顺序）。
    """
    members = enabled_members(entry)
    if not members:
        return []
    mode = routing_mode_of(entry)
    if mode == ROUTING_STICKY and sticky_key:
        hit = sticky_pick(members, sticky_key)
        out = [(hit, ROUTE_STICKY)]
        out += [(m, ROUTE_STICKY_FALLBACK) for m in members if m is not hit]
        return out
    if mode in PERF_SOURCES:
        source, fallback = PERF_SOURCES[mode]
        stats = stats or {}
        ranked = rank_by_stats(members, stats, mode)
        # 冷启动 / 成员刚加入：还没有（或早已过期）的成员轮流排第一探测一次。
        # 只有主动探测才能拿到首个样本——请求一旦命中第一个成员成功就会结束，
        # 指望「先试最快的、失败再试无样本的」永远学不出数据。
        probe = _next_probe(entry["id"], ranked, stats, mode)
        if probe is not None:
            return ([(probe, PROBE_SOURCES[mode])]
                    + [(m, fallback) for m in ranked if m is not probe])
        return [(ranked[0], source)] + [(m, fallback) for m in ranked[1:]]
    return [(m, "") for m in members]


def _needs_sample(member: dict, row: dict, mode: str, now: float) -> bool:
    """该成员是否需要一次探测来取得/刷新样本。

    - 从未被尝试（``attempts == 0``）：需要样本，必须探一次；
    - 从未成功过：只在距最近一次尝试超过 ``_RETRY_PROBE_SECONDS`` 时再探
      （上游可能恢复；不给每条请求都撞同一个坏成员的机会）；
    - 成功过但**该项指标仍缺失**（上游不报 usage、或某次请求没有输出）：
      最多补探 ``PROBE_MAX_ATTEMPTS`` 次，避免永远拿不到样本的成员被反复优先。
    """
    attempts = int(row.get("attempts") or 0)
    if attempts <= 0:
        return True
    success = int(row.get("success") or 0)
    try:
        last = float(row.get("last_at") or 0)
    except (TypeError, ValueError):
        last = 0.0
    if success <= 0:
        return now - last > _RETRY_PROBE_SECONDS
    metric = row.get("ttfb_ms") if mode == ROUTING_LATENCY else row.get("speed_tps")
    if metric is None or float(metric or 0) <= 0:
        return attempts < PROBE_MAX_ATTEMPTS
    return False


def _next_probe(entry_id: str, ranked: list[dict],
                stats: dict[str, dict], mode: str) -> dict | None:
    """从需要样本的成员里按轮询挑一个；没有则返回 None（纯实测排序）。"""
    now = time.time()
    candidates = []
    with _EXPLORE_LOCK:
        for m in ranked:
            row = stats.get(m["id"]) or {}
            if not _needs_sample(m, row, mode, now):
                continue
            blocked_at = _probe_blocked.get((entry_id, m["id"]))
            if blocked_at and now - blocked_at < PROBE_BLOCK_SECONDS:
                continue
            candidates.append(m)
        if not candidates:
            return None
        # 轮询：游标只在前进一步时递增，成员增删不会让轮转卡死
        cursor = int(_explore_cursor.get(entry_id) or 0)
        pick = candidates[cursor % len(candidates)]
        _explore_cursor[entry_id] = (cursor + 1) % max(1, len(candidates))
    return pick


def mark_probe_failed(entry_id: str, member_id: str) -> None:
    """探测遇到请求级错误（如成员模型名配置错误）：短暂不再优先探测它。

    调用方在成员返回 ``stop``（换成员也不会好）时调用；只影响性能路由的
    冷启动探测顺序，不写入成员统计（那不是成员健康度问题）。
    """
    if not (entry_id and member_id):
        return
    with _EXPLORE_LOCK:
        _probe_blocked[(entry_id, member_id)] = time.time()


def forget_entry(entry_id: str) -> None:
    """入口模型被删除时清理探测调度状态，避免进程内字典无限增长。"""
    if not entry_id:
        return
    with _EXPLORE_LOCK:
        _explore_cursor.pop(entry_id, None)
        for key in [k for k in _probe_blocked if k[0] == entry_id]:
            _probe_blocked.pop(key, None)


# 可靠性惩罚的下限：成功率为 0 时用 5% 参与折算，避免除零并把「从未成功」
# 的成员直接排到最后（那一类由排序键的第一项处理）。
_RATE_FLOOR = 0.05
# 「失败且从未成功」的成员不是永久拉黑：距最近一次尝试超过这个时长就退回
# 「普通无样本」档（不再是最后一名）。它仍排在有样本的成员之后，所以不会
# 在健康成员可用时被优先选中，但上游恢复后一旦有一次请求回退到它，样本就会
# 重新建立，而不是被永久钉死在队尾。
_RETRY_PROBE_SECONDS = 300.0


def rank_by_stats(members: list[dict], stats: dict[str, dict],
                  mode: str) -> list[dict]:
    """按性能统计排序成员：``latency`` 越小越好，``speed`` 越大越好。

    排序键（升序）：
    1. 有失败但从未成功 → 最后（避免把请求继续压给坏成员）；
    2. 没有样本 → 中间（先探索一次拿数据；按配置顺序稳定排序）；
    3. 有样本 → 用**成功率折算后的有效指标**：
       - 首字节：``ttfb_ms / 成功率``（快但常失败会被拉低排名）；
       - 速度：``speed_tps * 成功率``（快但常失败同样被拉低）。

    只用原始指标会让「首字 100ms 但 9 成失败」的成员永远排第一，每条请求
    都先撞一次墙再回退；把成功率折进来之后，稳定成员优先，同时保留「同等
    可靠性下更快者优先」的语义。
    """
    def key(m: dict):
        row = stats.get(m["id"]) or {}
        attempts = int(row.get("attempts") or 0)
        success = int(row.get("success") or 0)
        failure = int(row.get("failure") or 0)
        metric = row.get("ttfb_ms") if mode == ROUTING_LATENCY else row.get("speed_tps")
        try:
            metric = float(metric) if metric is not None else None
        except (TypeError, ValueError):
            metric = None
        never_ok = 1 if (failure > 0 and success == 0) else 0
        if never_ok:
            try:
                stale = time.time() - float(row.get("last_at") or 0) > _RETRY_PROBE_SECONDS
            except (TypeError, ValueError):
                stale = False
            if stale:
                never_ok = 0                      # 过期失败：退回普通无样本档
        no_sample = 1 if (attempts <= 0 or metric is None or metric <= 0) else 0
        rate = max(success / attempts if attempts else 0.0, _RATE_FLOOR)
        if mode == ROUTING_LATENCY:
            value = metric / rate if metric else math.inf
        else:
            value = -((metric or 0.0) * rate)         # 速度越大越靠前
        order = int(m.get("sort_order") or 0)
        return (never_ok, no_sample, value, -rate, order)

    return sorted(members, key=key)


# ---------------------------------------------------------------------------
# 粘性 key
# ---------------------------------------------------------------------------
# 参与哈希的消息条数上限。**只取到第一条 user 消息为止**：客户端每轮都会重发
# 完整历史，若把「前 N 条」整体哈希，短会话在追加 assistant 回复后前缀会变
# （第 3 条从不存在变成 assistant），同一会话的 key 就漂移了。第一条 user 消息
# 之前的内容永不改变，因此 key 从第一轮起就稳定。
_MAX_PREFIX_MESSAGES = 3


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # 多模态分片只取文本：图片/音频的 URL 每次可能不同，纳入会打散粘性
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


def session_sticky_key(session_key: str, body: dict) -> str:
    """构造粘性 key：会话头优先，其次「system + 第一条 user 消息」。

    会话头（``x-session-id`` 等）由客户端显式给出，最精确；没有时退化为
    对话开头指纹——system prompt 与第一条 user 消息在整个会话生命周期内不变，
    所以后续每一轮都算出同一个 key，而不同会话（开头不同）会互相区分。
    两者都没有（极短请求）返回空串，调用方退化为非粘性顺序。
    """
    if session_key:
        return "sid:" + session_key
    if not isinstance(body, dict):
        return ""
    msgs = body.get("messages")
    system = ""
    first_user = ""
    if isinstance(msgs, list):
        for m in msgs[:_MAX_PREFIX_MESSAGES * 4]:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role in ("system", "developer") and not system:
                system = _text_of(m.get("content"))
            elif role == "user" and not first_user:
                first_user = _text_of(m.get("content"))
            if system and first_user:
                break
    if not system and isinstance(body.get("system"), str):
        system = body["system"]
    if not system and not first_user:
        return ""
    h = hashlib.sha256()
    h.update(b"system\x00")
    h.update(system.encode("utf-8", "ignore"))
    h.update(b"\x00user\x00")
    h.update(first_user.encode("utf-8", "ignore"))
    return "msg:" + h.hexdigest()[:16]


def routing_mode_of(entry: dict) -> str:
    """入口模型实际生效的路由方式（兼容旧数据的 ``sticky`` 开关）。

    旧版只有 ``sticky`` 布尔：新代码写路由方式时会同步维护 sticky 列，因此
    「routing_mode 是性能类/粘性」直接采用；routing_mode 为默认 ordered 但
    sticky=1 时（旧 API 只改了 sticky）仍按粘性处理，保证向后兼容。
    """
    mode = (entry.get("routing_mode") or "").strip().lower()
    if mode in (ROUTING_STICKY, ROUTING_LATENCY, ROUTING_SPEED):
        return mode
    return ROUTING_STICKY if entry.get("sticky") else ROUTING_ORDERED


def entry_summary(user_id: str) -> list[dict]:
    """管理页/模型清单用的入口模型摘要（含成员与是否可路由）。"""
    out = []
    for e in _entries(user_id):
        members = e.get("members") or []
        out.append({
            "id": e["id"],
            "name": e["name"],
            "description": e.get("description") or "",
            "strategy": e.get("strategy") or STRATEGY_FAILOVER,
            "routing_mode": routing_mode_of(e),
            "sticky": routing_mode_of(e) == ROUTING_STICKY,
            "enabled": bool(e.get("enabled")),
            "sort_order": e.get("sort_order") or 0,
            "reasoning_effort": e.get("reasoning_effort") or "",
            "effort_mode": e.get("effort_mode") or EFFORT_OFF,
            "members": [{
                "id": m["id"],
                "platform": m["platform"],
                "model": m["model"],
                "weight": m.get("weight") or 1,
                "sort_order": m.get("sort_order") or 0,
                "enabled": bool(m.get("enabled")),
            } for m in members],
        })
    return out


# ---------------------------------------------------------------------------
# 思考强度覆盖
# ---------------------------------------------------------------------------
def normalize_effort(value) -> str:
    """把各种写法归一到 ``EFFORT_LEVELS``；无法识别返回空串。"""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    text = _EFFORT_ALIASES.get(text, text)
    return text if text in EFFORT_LEVELS else ""


def _clear_effort(body: dict) -> None:
    """删掉客户端传入的所有思考强度表达。"""
    for key in _EFFORT_FIELDS:
        body.pop(key, None)
    # 有些客户端把强度塞进 extra_body / 自定义字段
    extra = body.get("extra_body")
    if isinstance(extra, dict):
        for key in _EFFORT_FIELDS:
            extra.pop(key, None)
        if not extra:
            body.pop("extra_body", None)


def _request_effort(body: dict) -> str:
    """读取客户端请求里的思考强度（兼容三种常见写法）。"""
    direct = normalize_effort(body.get("reasoning_effort"))
    if direct:
        return direct
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        # OpenAI Responses 风格：reasoning: {effort: "high"}
        level = normalize_effort(reasoning.get("effort"))
        if level:
            return level
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"):
        # Anthropic 风格：thinking: {type: enabled, budget_tokens: N}
        budget = thinking.get("budget_tokens")
        if isinstance(budget, (int, float)):
            if budget >= 24000:
                return "max"
            if budget >= 12000:
                return "high"
            if budget >= 4000:
                return "medium"
            return "low"
        return "medium"
    return ""


def apply_effort_override(entry: dict, body: dict) -> str:
    """按入口模型配置统一改写请求的思考强度。原地修改 ``body``。

    返回**实际生效**的强度（空串表示未干预），调用方用它做流向展示/日志。
    语义：
    - ``effort_mode=off`` 或没配强度 → 原样返回空串，一个字节都不动；
    - ``force`` → 无条件用配置值，忽略客户端传的一切强度；
    - ``fill``  → 只在客户端完全没传强度时补上，显式传了的尊重客户端。

    统一写回 ``reasoning_effort`` 这个最通用的字段，并清掉其它写法，
    避免同一请求里出现互相矛盾的强度声明。``none`` 直接删除该字段（关思考）。
    """
    mode = (entry.get("effort_mode") or EFFORT_OFF).lower()
    level = normalize_effort(entry.get("reasoning_effort"))
    if mode not in (EFFORT_FORCE, EFFORT_FILL) or not level:
        return ""
    if mode == EFFORT_FILL and _request_effort(body):
        return ""

    _clear_effort(body)
    if level != "none":
        body["reasoning_effort"] = level
    return level


def effort_label(value) -> str:
    """流向/日志里展示的强度文案。"""
    level = normalize_effort(value)
    if not level:
        return ""
    return "思考关闭" if level == "none" else f"思考 {level}"


def dump_members(members: list[dict]) -> str:
    """成员指纹（用于缓存/日志排障）。"""
    return json.dumps([_member_key(m) for m in members], ensure_ascii=False)
