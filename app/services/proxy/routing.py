"""聚合路由（入口模型）：把多个「平台/模型」聚合成一个对外模型名。

语义与参考项目（my-ai-api 的入口模型）对齐，但只保留最小可用的一套：

- **对外模型名**：客户端填入口模型名（不含 ``/``），反代把它解析成一条成员队列；
  客户端填 ``平台/模型`` 时仍是**直连**，不经过入口模型。
- **路由方式（routing_mode）**：
  - ``ordered``（顺序，默认）：严格按成员 ``sort_order`` 从上到下尝试，某个成员
    失败才换下一个（纯故障转移，权重不影响顺序）；只把「并发满载」（健康但
    暂时没槽位）的成员挪到队尾，轮到它们时照常尝试；
  - ``sticky``（粘性）：整条尝试顺序都由会话上下文哈希算出（加权 HRW 全成员
    降序），会话固定先命中同一个成员，回退链也随会话分散（日志标注
    ``sticky / sticky_fallback``）；满载不重排；
  - ``health``（健康值）：按成员最近 30 次请求样本排序——成功率高优先，
    其次首字节耗时短优先，再次输出 tps 高优先；暂无样本的成员按
    100% / 0ms / 0 tok/s 参与排序并优先采样一次；成功率未满 100% 且
    超过冷却复检间隔没有新样本的成员，也会优先获得一次复检机会。
  三种方式都保留「失败继续试下一个成员」的语义，只改变**先试谁**。
- **回退（failover）**：某个成员的所有**当前可用**账号都失败才换下一个成员；
  该成员「平台 + 模型」维度下所有账号都不可用（登录失效 / 账号级风控或冷却 /
  该模型冷却 / 全部停用）时，该成员在排序前直接跳过；同平台其它模型不受影响。
  额度快照与并发满载不参与该判定。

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
from . import pool

STRATEGY_FAILOVER = "failover"

# 路由方式（入口模型级）：顺序 / 粘性 / 健康值。
ROUTING_ORDERED = "ordered"
ROUTING_STICKY = "sticky"
ROUTING_HEALTH = "health"
ROUTING_MODES = (ROUTING_ORDERED, ROUTING_STICKY, ROUTING_HEALTH)
ROUTING_LABELS = {
    ROUTING_ORDERED: "顺序",
    ROUTING_STICKY: "粘性",
    ROUTING_HEALTH: "健康值",
}
# v1.0.9 曾提供过的最小首字节 / 最大输出速度：已下线，读旧数据时回落为顺序。
LEGACY_PERF_MODES = ("latency", "speed")

# 健康值路由：成功率未满 100% 的成员，距上次尝试超过该间隔（秒）后
# 会优先复检一次，避免一次失败后在 30 样本窗口里长期垫底、永不被重试。
HEALTH_PROBE_INTERVAL = 300.0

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
ROUTE_CIRCUIT_OPEN = "circuit_open"

# flow 成员槽位的「并发满载」状态（前端 entries.js 有对应渲染；熔断/风控之外
# 的第三种请求内跳过态——满载是暂态，等空位或换平台，不进冷却）
STATE_OVERLOADED = "overloaded"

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


def _sticky_score(member: dict, key: str) -> float:
    """成员在粘性哈希里的得分：``-w / ln(u)``（u 为 key+成员 映射到 (0,1)）。"""
    u = (_u64(f"{key}\x00{_member_key(member)}") + 1) / float(1 << 64)
    return -_weight(member) / math.log(u)


def sticky_pick(members: list[dict], key: str) -> dict:
    """加权一致性哈希（rendezvous / HRW）：成员增删只影响少量会话。

    每个成员的得分 ``-w / ln(u)``，取最大者。权重越大越容易命中；权重相同
    即退化为普通 HRW。
    """
    return max(members, key=lambda m: _sticky_score(m, key))


def sticky_order(members: list[dict], key: str) -> list[dict]:
    """按粘性得分降序给出**完整**成员顺序（队头即 ``sticky_pick`` 的命中者）。

    同一会话顺序稳定、不同会话互相区分；回退时不会让所有会话都砸向同一个
    次选成员（只有队头固定、其余也随会话变化）。
    """
    return sorted(members, key=lambda m: _sticky_score(m, key), reverse=True)


def _health_sort_key(member: dict, stats: dict, now: float | None = None) -> tuple:
    """健康值路由的成员排序键（升序即优先级从高到低）。

    1. 窗口内暂无样本的成员视作「成功率 100%、首字节 0ms、速度 0」，
       优先采样一次（多个未采样成员保持原顺序）；
    2. 成功率未满 100% 且距上次尝试超过 ``HEALTH_PROBE_INTERVAL`` 的成员
       优先复检一次，避免失败成员长期垫底、永不被重试（多个待复检成员
       保持原顺序，试完一个刷新 last_at 后轮到下一个）；
    3. 其余成员按 成功率从高到低 → 首字节均值从短到长（无有效数值视为
       最慢）→ 输出 tps 均值从高到低（无有效数值视为 0）排序。
    """
    row = stats.get(member.get("id") or "") or {}
    if int(row.get("recent_samples") or 0) <= 0:
        return (0, 0.0, 0.0, 0.0)
    rate = row.get("recent_success_rate")
    rate = float(rate) if rate is not None else 0.0
    ttfb = row.get("recent_ttfb_ms")
    ttfb = float(ttfb) if ttfb is not None else float("inf")
    tps = row.get("recent_speed_tps")
    tps = float(tps) if tps is not None else 0.0
    last_at = row.get("last_at")
    if rate < 1.0 and last_at is not None:
        try:
            stale = (time.time() if now is None else now) - float(last_at)
        except (TypeError, ValueError):
            stale = 0.0
        if stale >= HEALTH_PROBE_INTERVAL:
            return (0, 1.0, 0.0, 0.0)
    return (1, -rate, ttfb, -tps)


def order_members(entry: dict, sticky_key: str = "",
                  stats: dict | None = None,
                  availability: dict[str, dict] | None = None,
                  user_id: str = "",
                  overloaded: set[str] | None = None) -> list[tuple[dict, str]]:
    """返回成员的尝试顺序 ``[(member, route_source)]``。

    - ``ordered``：严格按 ``sort_order`` 从上到下（纯故障转移；权重不影响顺序），
      仅把「并发满载」的成员整体挪到队尾（健康但暂时没槽位，让有空位的先走）；
    - ``sticky``：整条顺序都由会话哈希算出（加权 HRW 全成员降序），队头标
      ``sticky``，其后标 ``sticky_fallback``。会话固定命中同一个队头，回退链
      也随会话分散；满载不做让位（严格按算出的顺序走）；
    - ``health``：按成员最近 30 次请求样本排序（成功率 → 首字节 → tps）；
      暂无样本的成员按 100% / 0ms / 0 tok/s 优先采样，成功率未满 100%
      且超过复检间隔的成员优先复检；同样支持满载让位（把满载成员挪到队尾）。

    ``availability`` 为**按成员**的可用性快照（``pool.member_availability_map``，
    key = member_id）。某成员的「平台 + 模型」下所有账号都不可用（登录失效 /
    账号级风控或冷却 / 该模型真实失败冷却 / 全部停用）时在排序前直接剔除；
    同平台其它模型不受影响。额度快照与并发满载不参与剔除。未传时根据
    ``user_id`` 读取一次；``user_id`` 也为空则不做成员过滤（纯排序）。

    ``stats`` 为成员统计快照（``member_stats.snapshot``）；健康值模式会用它
    排序，未传且有 ``user_id`` 时自动读取一次。其它模式不使用统计。

    ``overloaded`` 为并发满载平台集合（``pool.platforms_overloaded``）：
    **满载不是不可用**，账号本身健康，只是槽位被其它请求占着。非粘性模式下把
    满载成员整体排到队尾（保持组内相对顺序），轮到它们时照常硬尝试；若全部
    成员都满载则保持原顺序。粘性模式不重排——会话顺序优先。
    """
    members = enabled_members(entry)
    if not members:
        return []
    if availability is None and user_id:
        availability = pool.member_availability_map(user_id, members)
    if availability:
        members = [
            m for m in members
            if (availability.get(m.get("id") or "") or {}).get("state")
            != pool.PLATFORM_CIRCUIT_OPEN
        ]
        if not members:
            return []
    mode = routing_mode_of(entry)
    if mode == ROUTING_STICKY and sticky_key:
        ranked = sticky_order(members, sticky_key)
        return ([(ranked[0], ROUTE_STICKY)]
                + [(m, ROUTE_STICKY_FALLBACK) for m in ranked[1:]])
    if mode == ROUTING_HEALTH:
        if stats is None and user_id:
            from . import member_stats
            stats = member_stats.snapshot(user_id, entry["id"])
        stats = stats or {}
        now = time.time()
        members = sorted(members, key=lambda m: _health_sort_key(m, stats, now))
    if overloaded:
        busy = [m for m in members if m["platform"] in overloaded]
        free = [m for m in members if m["platform"] not in overloaded]
        # 只有存在空载成员时才重排：全员满载保持原顺序（硬尝试）
        if free:
            members = free + busy
    return [(m, "") for m in members]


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
    """入口模型实际生效的路由方式（兼容旧数据）。

    - ``sticky`` 直接采用；
    - v1.0.9 的 ``latency`` / ``speed`` 已下线，回落为 ``ordered``
      （升级迁移 v1.0.10 会把库里的值改掉，这里再兜一层）；
    - ``routing_mode`` 为默认 ordered 但 ``sticky=1`` 时（旧 API 只改了
      sticky 列）仍按粘性处理。
    """
    mode = (entry.get("routing_mode") or "").strip().lower()
    if mode in (ROUTING_STICKY, ROUTING_HEALTH):
        return mode
    if mode in LEGACY_PERF_MODES:
        return ROUTING_ORDERED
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
