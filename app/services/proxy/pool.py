"""反代账号池：按平台选号 + 冷却状态机 + 会话粘性。

- 候选账号来自 ``accounts`` 表（enabled=1 且 proxy_enabled=1）。
- 按额度剩余（quota_json）降序、其次最久未用，做加权选择。
- 错误分类驱动冷却：
  - **账号侧失败**（权益不足 4008/14018/1005、限流 4011/429、上游 5xx）→ 立即
    打 ``FAIL_COOLDOWN``（30s）短冷却，并**异步复检额度**：确认该通道余额为 0
    就升级 ``PLAN_COOLDOWN_LONG``（6h）。已在冷却中则原样跳过（不重置时长、
    不再复检），否则一次滞后失败会把 6h 覆盖回 30s。连续失败按 30s→60s→…→4min
    递增（成功清零），收敛「上游按日/按模型限额、快照却显示有余额」的账号。
  - **请求侧错误**（模型名/参数类 4xx）与账号无关：404 短冷却，其余累计 3 次后 10min。
  - 401/403 → 账号登录失效（硬禁用，需重新授权）。例外：403 带明确的额度/计费
    签名（Qoder `110 Billing daily count exceeded`、ZCode 验证码挑战）属账号侧
    限制而非凭证问题，按各自类别冷却，不硬禁用。
- 会话粘性（``X-Session-ID`` 等）优先复用同一账号，提升上游缓存命中。
- **账号级「优先使用该账号」**（``accounts.use_first``，见 ``_prefer_first``）：勾选后
  该账号在**所属平台内**优先被使用——选号先只在「勾选且可用」的账号里挑，
  勾选账号全部不可用（停用 / 不反代 / 冷却中 / 凭证失效 / 额度**确凿**为 0）
  才回落到未勾选账号，勾选账号恢复可用后自动切回。这是**账号级**而非平台级
  语义：勾的是「这个账号先用完」，不是「整个平台先用完」。一个平台下没有
  任何账号勾选时行为与历史完全一致（``_prefer_first`` 原样返回候选集）。
  多个勾选账号之间沿用下面的评分。分层是**硬过滤**而非评分加分：否则高额度
  的普通账号会抢走优先账号，「先把勾选账号用完」的目标就废了。
- **额度刷新后置**（``note_quota``）：每次额度刷新（页面手动/自动、导入补齐、
  失败复检、到期复核内部的刷新）落库后，若检查到**该通道额度确凿为 0** 且平台
  模式**不是「无差别消除」**，直接把该通道推进 ``PLAN_COOLDOWN_LONG``
  （6h）长冷却——不必再等一次空打上游的失败。这是「额度顺序」上额度刷新的
  后置动作，由 ``quota_service.refresh_account_quota`` 调用（见下「冷却的解除」）。
  平台模式为**无差别消除**时跳过（0 额度账号稍后会被整平台清除，先冻结没有
  意义）；**有余额消除**时照常冻结（0 额度账号本就不在该模式的清除范围内，
  保持长冷却正是它的语义）。「确凿为 0」的判据见 ``_snapshot_zero``：
  **不超过该平台耗尽阈值** + 有额度结构证据（``_has_quota_evidence``：
  ``capacity``/``used`` 非 0，或解析器报告 ``quota_parsed``）。ZCode 上游按
  token 计量、账号真耗尽时下发全 0 的 ``balances``，与「字段漂移的空壳」数值
  完全相同，靠 ``quota_parsed`` 区分。
- **冷却的解除只有四条出路**：① 自然到期（到期时由 ``recheck_expired_cooldowns``
  刷新额度复核：仍为 0 且平台模式为**关闭或有余额消除**则**继续长冷却**
  （有余额模式下 0 额度账号本就不该被放出来空打），模式为**无差别消除**或
  已有额度则放行——复核只作用于**已到期**的冷却，不会提前解冻）；② 签到成功且
  额度刷新**刷出积分**（``unfreeze_on_refill``）；③ 页面「手动恢复」``reset(aid)``；
  ④ **平台全部冷却时的自动解冷却**（``maybe_clear_platform_cooldowns``，需管理员
  在面板为该平台选**无差别消除**或**有余额消除**，见 runtime_settings：
  无差别=整平台清；有余额=只清快照确凿有余额的账号，0 额度/无快照的保持冷却）。
  反代请求成功（``note_success``）、页面/定时的普通额度刷新、选号过程都**不会**
  把冷却中的账号重置回可用——否则并发在途请求的成功、刷新时序差异都会让
  「额度冷却还没到期就恢复」。状态在内存中，服务重启即全部复位。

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

from ... import db, runtime_settings
from ...clients.credit_parse import (RESTRICTED_MARKERS as _RESTRICTED_MARKERS,
                                     AUTOCLAW_BANNED_MARKERS as _AUTOCLAW_BANNED_MARKERS)

# 错误类别
ERR_NONE = "none"
ERR_PLAN_LIMIT = "plan_limit"      # 权益不足（Trae 1005/4008、WorkBuddy 14018）
ERR_SOFT_RATE = "soft_rate"        # 限流（Trae 4011 / HTTP 429）
ERR_SESSION_DEAD = "session_dead"  # 登录失效（401/403、Trae 1001、WorkBuddy 12153）
ERR_NOT_FOUND = "not_found"        # 404
ERR_SERVER = "server"              # 5xx
ERR_CLIENT = "client"              # 其它 4xx
# 账号级风控限制（WorkBuddy 403 + code 11140「账号存在异常行为，已被限制使用」）。
# 与 ERR_SESSION_DEAD 必须分开：凭证没坏，重新授权/刷新 token 都救不了；也与
# ERR_SOFT_RATE 不同——它不是等几十秒就能恢复的限流，而是等上游解封。
ERR_RESTRICTED = "restricted"

PLAN_COOLDOWN_LONG = 6 * 3600   # 额度复检确认该通道余额为 0：长冷却，避免反复空打上游
SOFT_COOLDOWN = 60              # 请求侧 404：短暂冷却，避免同一坏请求反复落到同一账号
# 账号侧失败（权益不足 / 限流 / 上游 5xx）的短冷却：**立即**让坏账号退出调度，
# 而不是被并发请求反复选中；同一账号连续失败则翻倍递增（上限 FAIL_COOLDOWN_MAX），
# 避免「快照仍有余额、上游却按日/按模型拒绝」的账号被每 30s 空打一次。
FAIL_COOLDOWN = 30
FAIL_COOLDOWN_MAX = 4 * 60
ERR_THRESHOLD = 3               # 请求侧错误（模型名/参数类 4xx）连续多少次才冷却账号
ERR_COOLDOWN = 10 * 60
# 账号级风控限制（11140）的冷却时长：参考实现 wb_proxy.RESTRICTED_403_COOLDOWN
# 的 2h。取「等上游自动解除」的量级，而不是普通失败的 30s 重试节奏——风控期间
# 反复探测只会加重判定。解封后自愈（自然到期 + 到期复核放行）。
RESTRICTED_COOLDOWN = 2 * 3600

# 失败原因文案：前端「冷却中：<reason>，约 X 后自动恢复」直接展示（见 app.js）
FAIL_REASONS = {
    ERR_PLAN_LIMIT: "权益不足（短冷却重试）",
    ERR_SOFT_RATE: "限流",
    ERR_SERVER: "上游 5xx",
    # 账号级风控：措辞要让人「别换号、别高频重试、去申诉」，否则用户会以为
    # 重新授权能解决，反复重试反而把同设备的其它账号一起送走。
    ERR_RESTRICTED: "上游风控限制（账号存在异常行为，请勿换号重试，等解封或申诉）",
}

# 失败后的异步额度复检：全站并发上限 + 同一账号最小间隔 + 在途去重。
# 上游风控敏感，失败风暴下不能把额度接口打爆。
RECHECK_WORKERS = 4
RECHECK_MIN_INTERVAL = 60
_recheck_lock = threading.Lock()
_recheck_inflight: set[str] = set()
_recheck_last: dict[str, float] = {}
_recheck_sem = threading.Semaphore(RECHECK_WORKERS)

# ---------------------------------------------------------------------------
# 账号并发槽位（``max_concurrency`` 声明式上限的调度侧）
# ---------------------------------------------------------------------------
# 平台在 spec 里声明单账号最大并发（``PlatformSpec.max_concurrency``，0 = 不限）。
# 计数键是 (账号id, 通道)：Trae solo/work 是两套独立上游积分池，各自的在途数
# 单独算（与冷却状态机同粒度）；其余平台只有 solo。计数是**全局**的：聚合路由
# 的成员、直连、模型清单拉取（catalog）共用同一份 ``in_use``，满足阿杰任务的
# 「并发数统计是全局性的而不是某个聚合路由这种」。
# acquire/release 由调用方（service._run_member / catalog / test_entry_members /
# embeddings）成对调用，异常路径由 finally 兜底；计数在内存里，重启归零。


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

# 平台级可用性快照（只读，供聚合路由过滤与管理页展示）。
PLATFORM_AVAILABLE = "available"
PLATFORM_CIRCUIT_OPEN = "circuit_open"

_lock = threading.Lock()
_entries: dict[str, dict] = {}        # 默认通道（solo / WorkBuddy）状态
_work_entries: dict[str, dict] = {}   # Trae Work 通道状态（仅 work 通道用过才有）
_affinity: dict[str, tuple[str, float]] = {}  # session_key -> (account_id, ts)
_in_use: dict[tuple[str, str], int] = {}      # (账号id, 通道) → 全局在途请求数
# 平台级在途（跨聚合路由/直连的全局计数，含虚拟账号）：并发上限平台的成员
# 满载判定用它，避免每个成员都逐账号求和。
_platform_in_use: dict[str, int] = {}


def _store(channel: str) -> dict:
    return _work_entries if channel == CH_WORK else _entries


def _blank_entry() -> dict:
    """一条「空闲、健康」的状态条目（字段与 ``_entry`` 新建时一致）。"""
    return {"until": 0.0, "reason": "", "err_count": 0,
            "in_flight": 0, "last_used": 0.0,
            "success": 0, "err": 0, "disabled": False, "kind": "",
            "fail_streak": 0, "epoch": 0}


def _entry(aid: str, channel: str = CH_SOLO) -> dict:
    """取（或建）某账号在某通道的状态条目。

    ``fail_streak``：账号侧失败连击数，成功即清零，用于冷却时长递增；
    ``epoch``：状态「被清除」的次数（签到刷出积分解冻 / 手动恢复 / 自动解冷却），
    后台复检据此作废——复检是异步的，回来时账号可能已被解冻，不能拿旧结论再冻结它。
    """
    store = _store(channel)
    e = store.get(aid)
    if e is None:
        e = _blank_entry()
        store[aid] = e
    return e


def _cooldown_clear_mode(platform: str) -> str:
    """该平台的冷却消除模式（面板配置；默认 off=关闭）。

    返回 ``off``（关闭）/ ``any``（无差别消除）/ ``balance``（有余额消除）。
    """
    if not platform:
        return runtime_settings.COOLDOWN_MODE_OFF
    try:
        return runtime_settings.cooldown_clear_mode(platform)
    except Exception:
        # 配置层异常不该影响反代主链路：按「关闭」处理（保守）
        return runtime_settings.COOLDOWN_MODE_OFF


def _platform_all_cooling(candidates: list[dict], now: float) -> bool:
    """给定候选账号是否**全部**不可用（须在持锁上下文中调用）。

    用 ``_resolve_channel`` 判定「该账号现在能不能被选中」——它是选号的权威口径
    （已含 Trae 双通道、通道优先级）。不用「逐通道看 until」那种写法：某账号只有
    solo 条目在冷却、没有 work 条目时，那种写法会把缺失的 work 当成健康而误判。

    登录失效（disabled）的账号**不计入**：那是凭证问题，清冷却也依然不可用，
    算进来会让「全部冷却」永远不成立，自动解冷却形同虚设。
    账号级风控（``ERR_RESTRICTED``）冷却中的账号同样**不计入**：它要等上游解封，
    自动解冷却会把它立刻送回上游继续挨打（参考实现 wb-proxy #422 的连坐放大）。
    若整池都在风控，这里返回 False（不触发自动解冷却），由选号/报错文案给出
    「等解封或申诉」的准确结论。
    有任一账号可用 → False；一个可用账号都没有 → True。
    """
    saw_cooling = False
    for a in candidates:
        if _disabled_locked(a["id"]):
            continue
        if _restricted_locked(a["id"]):
            continue
        if _resolve_channel(a, now) is not None:
            return False
        saw_cooling = True
    return saw_cooling


def _restricted_locked(aid: str) -> bool:
    """该账号是否正处于**账号级风控冷却**中（须在持锁上下文中调用）。

    只看 ``kind``，不看 ``until``：风控的价值在于「等上游解封」，到期前即使
    ``until`` 被别处写短，也应继续按风控对待（保守）。
    """
    for channel in _CHANNELS:
        e = _store(channel).get(aid)
        if e is not None and e.get("kind") == ERR_RESTRICTED:
            return True
    return False


def maybe_clear_platform_cooldowns(platform: str, user_id: str) -> list[str]:
    """该平台冷却消除模式**非关闭**、且账号**全部冷却**时，解冷却。

    触发点放在「账号刚被打冷却」之后（``note_error`` 与长冷却升级），即在冷却
    发生的那一刻就判断，而不是等请求进来发现选不出号——这样下一个请求到来时
    平台已恢复可用，不会先失败一次。

    触发条件与模式无关：参与反代的账号（含登录失效排除后的口径，见
    ``_platform_all_cooling``）**全部**不可用才动作；**清除范围**按模式分流：

    - ``any``（无差别消除）：候选账号全部解除——含额度确凿为 0 的（管理员明知
      「上游真故障会冷却→清除→再冷却反复重试」仍选择恢复可用）。
    - ``balance``（有余额消除）：**逐账号**判定，只解除快照**确凿有余额**
      （任一通道余额 > 0）的账号；余额为 0、无快照/查不到额度的保持冷却——
      宁可保守，别把确凿 0 额度的账号放出来反复空打上游。

    清除动作本身：只清**冷却**（``until``/原因/连击/错误计数），**不动
    ``disabled``**（登录失效是凭证问题，清了也不可用，还会掩盖真实故障）；
    ``epoch`` 自增作废在途的额度复检，否则复检回来会把刚解冷却的账号又冻成
    6h 长冷却。

    ⚠️ 上游真全平台故障时会出现「冷却→清除→再冷却」循环——这是用户显式为该
    平台打开消除时选择的取舍（宁可反复重试，也不让整平台长时间不可用）。

    返回被清除的账号 id（供调用方记日志）。
    """
    mode = _cooldown_clear_mode(platform)
    if not user_id or mode == runtime_settings.COOLDOWN_MODE_OFF:
        return []
    now = time.time()
    with _lock:
        candidates = [a for a in db.list_accounts(user_id)
                      if a["platform"] == platform and a["enabled"]
                      and a.get("proxy_enabled", 1)]
        if not candidates or not _platform_all_cooling(candidates, now):
            return []
        if mode == runtime_settings.COOLDOWN_MODE_BALANCE:
            candidates = [a for a in candidates if _has_balance(a)]
        if not candidates:
            return []
        cleared: list[str] = []
        for a in candidates:
            touched = False
            for channel in _CHANNELS:
                e = _store(channel).get(a["id"])
                if e is None:
                    continue
                if e["until"] > now or e["reason"] or e["kind"] or e["fail_streak"]:
                    touched = True
                e["until"] = 0.0
                e["reason"] = ""
                e["kind"] = ""
                e["err_count"] = 0
                e["fail_streak"] = 0
                e["epoch"] += 1     # 作废在途额度复检：别把刚解冷却的账号又冻 6h
            if touched:
                cleared.append(a["id"])
        return cleared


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


def _has_balance(account: dict) -> bool:
    """快照里**任一通道**是否确凿还有余额（「有余额消除」的逐账号判据）。

    只读账号 dict 的 ``quota_json``，不碰状态机，无需持锁。无快照 /
    ``ok != True`` / 解析失败都按「无余额」处理——宁可保守，别把查不到额度的
    账号当成有余额放出来空打上游；``unlimited``（不限量）当然算有余额。
    """
    q = _quota(account)
    if q is None:
        raw = account.get("quota_json")
        try:
            parsed = json.loads(raw) if raw else None
        except (ValueError, TypeError):
            parsed = None
        return bool(isinstance(parsed, dict) and parsed.get("ok")
                    and parsed.get("unlimited"))
    return (balance_for(account, CH_SOLO) > 0.0
            or balance_for(account, CH_WORK) > 0.0)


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
                     prefer: str = "", exclude: set | None = None,
                     skip_full: bool = False) -> str | None:
    """账号当前该走哪个通道；全部不可用返回 None（须在持锁上下文中调用）。

    ``exclude`` 可含 ``(账号id, 通道)`` 对（本次请求已尝试过的组合）；
    ``prefer``（如请求显式指定 Work 模型）只调整候选通道的优先级。
    ``skip_full``：跳过并发槽位已满（``max_concurrency`` 声明上限）的通道——
    选号主链路开着它，让「本账号满载」自动溢到其它账号/平台；忽略满载的
    口径（``ignore_cooldown``）留给模型清单拉取等不吃额度的旁路。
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
        elif not _healthy(e, now):
            continue
        if skip_full and _at_concurrency_limit(account, channel):
            continue
        return channel
    return None


def _at_concurrency_limit(account: dict, channel: str) -> bool:
    """账号在该通道上的在途请求数是否已达生效上限（须持锁；0 = 不限）。

    上限 = 生效值（账号级配置优先，否则插件 spec 声明），被忙码收窄
    （``_narrow_limit_locked``）下调后取小者。
    判据与冷却消除的「有账号可用」口径同构：额度确凿为 0 的账号**不计入**
    满载集合（它们卡在额度冷却里，不是被并发占住，等等也不会腾出槽位）。
    """
    now = time.time()
    limit = _narrow_limit_locked(account["id"], channel,
                                 _limit_of_account(account), now)
    if limit <= 0:
        return False
    if _quota_exhausted(account, channel):
        return False
    return _in_use.get((account["id"], channel), 0) >= limit


def _candidates(platform: str, user_id: str) -> list[dict]:
    out = []
    for a in db.list_accounts(user_id):
        if a["platform"] != platform or not a["enabled"]:
            continue
        if not a.get("proxy_enabled", 1):
            continue
        out.append(a)
    return out


def _account_ready_locked(account: dict, now: float) -> bool:
    """账号是否至少有一个通道当前可被选中（须在持锁上下文中调用）。

    这里只做只读判断，不使用 ``_entry`` 懒建状态：平台可用性检查会在每个
    聚合请求和管理页加载时调用，不能为了探测把“从未使用”写成一条状态记录。

    **并发满载不算不可用**：满载只是槽位被其它请求暂时占着，账号本身健康
    （没冷却没失效没耗尽额度）。聚合路由的平台剔除只看「账号不可用」，
    满载由 ``platforms_overloaded`` 单独表达（仅影响尝试顺序，不跳过成员）。
    """
    for channel in _channel_prefs(account):
        e = _store(channel).get(account["id"])
        if e is None:
            if not _quota_exhausted(account, channel):
                return True
            continue
        if _healthy(e, now) and not _quota_exhausted(account, channel):
            return True
    return False


def _platform_reason_locked(candidates: list[dict], now: float) -> str:
    """全部候选都不可用时给出一条面向用户的平台级原因。"""
    # 并发满载优先：账号本身健康（没冷却没失效），只是槽位被其它请求占满——
    # 按「冷却/失效」给文案会误导用户去重新授权或等额度。
    if candidates and _platform_full_locked(candidates[0].get("platform") or "",
                                            candidates):
        return platform_full_reason(candidates[0].get("platform") or "")
    kinds: set[str] = set()
    disabled = False
    cooling = False
    for account in candidates:
        for channel in _channel_prefs(account):
            e = _store(channel).get(account["id"])
            if e is None:
                continue
            if e["disabled"]:
                disabled = True
            if e["until"] > now:
                cooling = True
            if e.get("kind"):
                kinds.add(e["kind"])
    if ERR_RESTRICTED in kinds:
        return "平台账号被上游风控限制，等待解封或申诉"
    if ERR_PLAN_LIMIT in kinds:
        return "平台账号额度/权益不足"
    if ERR_SOFT_RATE in kinds:
        return "平台账号触发限流"
    if disabled:
        return "平台账号登录已失效，请重新授权"
    if ERR_SERVER in kinds:
        return "平台账号均处于上游故障冷却中"
    if cooling:
        return "平台账号均在冷却中"
    return "平台账号均不可用"


def _platform_availability_locked(platform: str, accounts: list[dict],
                                  now: float) -> dict:
    """构造单个平台的可用性快照（须在持锁上下文中调用）。"""
    if platform in VIRTUAL_ACCOUNTS:
        template = VIRTUAL_ACCOUNTS[platform]
        e = _entries.get(template["id"])
        ready = e is None or _healthy(e, now)
        # 并发满载不算不可用（与真实账号同口径）：满载只是暂态，平台仍参与
        # 聚合路由，由 platforms_overloaded 决定尝试顺序。
        reason = "" if ready else (
            FAIL_REASONS.get(e.get("kind") or "") or "上游通道冷却或不可用")
        return {
            "platform": platform,
            "state": PLATFORM_AVAILABLE if ready else PLATFORM_CIRCUIT_OPEN,
            "reason": reason,
            "accounts": 1,
            "ready_accounts": 1 if ready else 0,
            "cooldown_until": (e.get("until") or None) if not ready else None,
        }

    platform_accounts = [a for a in accounts if a["platform"] == platform]
    candidates = [a for a in platform_accounts
                  if a["enabled"] and a.get("proxy_enabled", 1)]
    ready_accounts = [a for a in candidates if _account_ready_locked(a, now)]
    if not platform_accounts:
        return {
            "platform": platform,
            "state": PLATFORM_AVAILABLE,
            "reason": "平台未配置账号",
            "accounts": 0,
            "ready_accounts": 0,
            "cooldown_until": None,
        }
    if not candidates:
        return {
            "platform": platform,
            "state": PLATFORM_CIRCUIT_OPEN,
            "reason": "平台账号均已停用或未参与反代",
            "accounts": len(platform_accounts),
            "ready_accounts": 0,
            "cooldown_until": None,
        }
    if ready_accounts:
        return {
            "platform": platform,
            "state": PLATFORM_AVAILABLE,
            "reason": "",
            "accounts": len(candidates),
            "ready_accounts": len(ready_accounts),
            "cooldown_until": None,
        }
    # 每个账号至少有一个通道被额度确凿耗尽，才算平台额度耗尽。
    # 非 Trae 账号只有一个通道；Trae 可能 solo 0 / work 有余额，不能误判。
    quota_exhausted = all(
        any(_quota_exhausted(account, channel)
            for channel in _channel_prefs(account))
        for account in candidates
    )
    cooldown_until = None
    for account in candidates:
        for channel in _channel_prefs(account):
            e = _store(channel).get(account["id"])
            if e is not None and e["until"] > now:
                cooldown_until = max(cooldown_until or 0.0, e["until"])
    return {
        "platform": platform,
        "state": PLATFORM_CIRCUIT_OPEN,
        "reason": ("平台账号额度已确认耗尽"
                   if quota_exhausted
                   else _platform_reason_locked(candidates, now)),
        "accounts": len(candidates),
        "ready_accounts": 0,
        "cooldown_until": cooldown_until,
    }


def platform_availability_map(user_id: str, platforms) -> dict[str, dict]:
    """一次读取账号表，返回若干平台的**只读**可用性快照。

    聚合路由在尝试成员前用它整平台跳过熔断成员；管理页用同一快照展示
    「熔断中」。判定口径与 ``pick`` 一致：至少一个候选账号有一个健康**且未满载**
    的通道才算平台可用；冷却、登录失效、风控、额度长冷却与并发满载都在状态机
    里体现。完全没有账号的平台不判熔断（由原链路给「无可用账号」），但「有账号却
    全部停用 / 未参与反代」属于确定性不可用，判熔断，避免每轮空跑。
    """
    wanted = {str(p).strip() for p in (platforms or ()) if str(p).strip()}
    if not user_id or not wanted:
        return {}
    accounts = db.list_accounts(user_id)
    now = time.time()
    with _lock:
        return {platform: _platform_availability_locked(platform, accounts, now)
                for platform in sorted(wanted)}


def platform_circuit_reason(user_id: str, platforms) -> str:
    """平台全部熔断时返回可读原因；任一平台可用或平台未熔断则返回空串。"""
    availability = platform_availability_map(user_id, platforms)
    states = list(availability.values())
    if not states or any(a.get("state") != PLATFORM_CIRCUIT_OPEN
                         for a in states):
        return ""
    names = "、".join(sorted(a["platform"] for a in states))
    reason = next((a.get("reason") for a in states if a.get("reason")),
                  "账号均不可用")
    return f"平台 {names} 熔断中（{reason}）"


# ---------------------------------------------------------------------------
# 平台级并发满载（max_concurrency 声明式上限的平台维度）
# ---------------------------------------------------------------------------
def _platform_full_locked(platform: str, accounts: list[dict]) -> bool:
    """给定参与账号是否全部满载（须持锁；任一账号不限并发 → False）。

    上限口径与 ``pick`` 一致：账号级配置优先（``_limit_of_account``），否则
    spec 声明；额度确凿为 0 的账号不计入（它们卡在额度冷却里，等不来空位）；
    登录失效的账号跳过。无账号平台（虚拟账号）按平台级在途数判定。
    """
    if platform in VIRTUAL_ACCOUNTS:
        limit = _limit_of(platform)
        return limit > 0 and _platform_in_use.get(platform, 0) >= limit
    now = time.time()
    saw = False
    checked = False
    for a in accounts:
        if a["platform"] != platform or not a["enabled"] \
                or not a.get("proxy_enabled", 1):
            continue
        if _disabled_locked(a["id"]):
            continue
        saw = True
        for channel in _channel_prefs(a):
            if _quota_exhausted(a, channel):
                continue        # 额度耗尽账号等不来空位，不计入
            limit = _narrow_limit_locked(a["id"], channel,
                                         _limit_of_account(a), now)
            if limit <= 0:
                return False    # 该账号显式不限并发 → 平台不可能“全满载”
            checked = True
            if _in_use.get((a["id"], channel), 0) < limit:
                return False    # 有空位：未满载
    return saw and checked


def platforms_overloaded(platforms, user_id: str = "") -> set[str]:
    """一批平台里当前**并发满载**的集合（聚合路由排队用）。

    并发计数是全局的（``_in_use``），因此「某入口模型把 zcode 3 路占满」对
    其它入口模型/直连同样成立——这正是阿杰任务里「并发数统计是全局性的而不是
    某个聚合路由这种」的平台维度出口。
    """
    from ... import db as _db
    wanted = {str(p).strip() for p in (platforms or ()) if str(p).strip()}
    if not wanted or not user_id:
        return set()
    accounts = _db.list_accounts(user_id)
    with _lock:
        return {p for p in wanted if _platform_full_locked(p, accounts)}


def platform_full_reason(platform: str) -> str:
    """平台并发满载时给成员槽位/日志的可读原因。"""
    limit = _limit_of(platform)
    if limit <= 0:
        return ""
    return f"平台并发已满（单账号上限 {limit} 路），等待空位或由其它平台承接"


def _quota_exhausted(account: dict, channel: str) -> bool:
    """该账号在 ``channel`` 上是否**确凿**已把额度用完（「优先使用该账号」的回落判据）。

    与 ``note_quota`` 升级长冷却同口径（``_snapshot_zero``）：剩余不超过该平台
    耗尽阈值 + 存在额度结构证据。**查不到额度**（无快照 / ``ok`` 非真 / 登录
    失效 / 不限量）一律返回 False —— 「不知道」不等于「用完」，优先账号仍应
    先被尝试（推荐口径：0=不可用，未知=可用）。

    为什么要单独判一次而不是只靠冷却：冷却状态在内存里，**服务重启即全部
    复位**，而 ``quota_json`` 是落库的。重启后一个已耗尽的优先账号没有冷却
    记录，只靠冷却会让它再空打一次上游。
    """
    q = _quota(account)
    if q is None:
        return False
    return _snapshot_zero(q, account.get("platform") or "", channel)


def _prefer_first(all_accounts: list[dict], cands: list[dict],
                  check_quota: bool = True) -> list[dict]:
    """账号级「优先使用该账号」硬分层：返回本轮真正参与评分的候选集。

    语义（按平台独立，且是**账号级**而非平台级）：

    1. 该平台**没有任何**账号勾选 ``use_first`` → 原样返回，行为与历史完全一致；
    2. 有勾选 → 只保留勾选账号；勾选账号全部不可用（已在冷却 / 停用 / 不反代 /
       凭证失效 / 额度确凿为 0，这些在 ``cands`` 里本就被过滤掉或在这里被滤掉）
       才回落到其它账号；
    3. 勾选账号恢复可用后，下一次选号自动切回。

    分层是**硬过滤**而不是评分加分：评分里的额度占比会让高额度普通账号压过
    优先账号，「先把勾选账号用完」就失效了。

    ``all_accounts`` 用**未过滤**的参与账号（``_candidates`` 结果），这样「勾选
    账号正在冷却」也算「该平台配置了优先级」，从而仍按两层语义回落；若只看
    过滤后的候选集，勾选账号冷却时会被误判成「没有勾选」，与普通账号混排。

    额度确凿为 0 的账号两层都剔除（它们已经「用完了」，再选只是空打上游）；
    但若剔除后一个都不剩，则退回未剔除集合（快照可能过期，上游也许已回充，
    宁可多试一次也别让平台彻底不可用）。``check_quota=False`` 供模型清单拉取
    使用——拉清单不吃额度，0 额度账号也该能返回真实模型表。
    """
    if not any(a.get("use_first") for a in all_accounts):
        return cands
    usable = ([a for a in cands if not _quota_exhausted(a, a["_channel"])]
              if check_quota else cands)
    pool_ = usable or cands
    preferred = [a for a in pool_ if a.get("use_first")]
    return preferred or pool_


def _virtual_pick(platform: str, user_id: str, exclude: set,
                  ignore_cooldown: bool) -> dict | None:
    """无账号平台的「选号」：返回虚拟账号模板（冷却态仍生效）。

    并发满载**不返回 None**（与真实账号同口径）：满载只是暂态，返回 None 会把
    平台判成不可用、让聚合路由的最后一个成员根本试不到。满载时带
    ``_overloaded`` 标注，请求照常发出，上游真拒绝就按忙码正常记冷却/收窄。
    拉清单（``ignore_cooldown``）不看冷却/并发。
    """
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
        limit = _limit_of(platform)
        overloaded = (not ignore_cooldown and limit > 0
                      and _platform_in_use.get(platform, 0) >= limit)
        e["last_used"] = now
    acc = dict(tmpl)
    acc["user_id"] = user_id
    if overloaded:
        acc["_overloaded"] = True
    return acc


def pick(platform: str, session_key: str = "", user_id: str = "",
         exclude: set | None = None, ignore_cooldown: bool = False,
         prefer_channel: str = "") -> dict | None:
    """从**该用户**的可用账号里选一个。exclude 为本次已尝试过的账号 id 或
    ``(账号id, 通道)`` 对。返回账号 dict 上带 ``_channel`` 供 service 选择模块。

    Trae 双通道：候选账号按额度快照决定通道（见 ``_channel_prefs``）；同一个
    账号的两个通道可分别尝试（solo 失败换号重试时，仍可再试它的 work 通道）。

    **并发槽位**：spec 声明 ``max_concurrency``（>0）的平台按 (账号, 通道) 的
    全局在途数调度——满载账号本轮跳过，其余账号有空位则自动溢过去；所有账号
    都满载时**回落为选一个满载账号**（不返回 None：上游没有硬性 429 时多打
    一路只是慢一点，返回 None 会把平台判成熔断、请求直接失败）。回落账号带
    ``_overloaded=True`` 标注供调用方观察。

    ``ignore_cooldown=True`` 供模型列表拉取使用：拉清单不吃额度，账号即使
    因额度耗尽在冷却中也能返回真实模型表（否则会静默回退静态表）。
    登录失效（disabled）的账号仍会被排除。
    """
    if not user_id:
        return None
    exclude = exclude or set()
    if platform in VIRTUAL_ACCOUNTS:
        # 无账号平台：不查库，直接返回虚拟账号（仍尊重 exclude/冷却/并发满载）
        return _virtual_pick(platform, user_id, exclude, ignore_cooldown)
    now = time.time()
    with _lock:
        all_accounts = _candidates(platform, user_id)
        cands = []
        for a in all_accounts:
            if a["id"] in exclude:
                continue
            if ignore_cooldown and _disabled_locked(a["id"]):
                continue
            channel = _resolve_channel(a, now, ignore_cooldown=ignore_cooldown,
                                       prefer=prefer_channel, exclude=exclude,
                                       skip_full=not ignore_cooldown)
            if channel is None:
                continue
            a["_channel"] = channel
            cands.append(a)
        # 账号级「优先使用该账号」：只在勾选账号里挑，全不可用才回落（见 _prefer_first）。
        # 放在粘性之前——优先账号可用时，已绑定普通账号的会话也要改绑过去，
        # 否则「先用完勾选账号」会被既有粘性绕过。拉清单（ignore_cooldown）不看
        # 额度：不吃额度的请求不该因「快照 0」把一个账号从清单里抹掉。
        cands = _prefer_first(all_accounts, cands,
                              check_quota=not ignore_cooldown)
        if (not ignore_cooldown and cands
                and all(_quota_exhausted(a, a["_channel"]) for a in cands)
                and any(_at_concurrency_limit(a, _channel_prefs(a)[0])
                        for a in all_accounts)):
            # `_prefer_first` 在「额度剔除后为空」时会退回未剔除集合——那是
            # 「一个账号都不剩」场景的兜底。这里不是：平台还有**满载健康账号**
            # （等一等就腾出槽位），比确凿 0 额度账号（必然空打上游）更值得等，
            # 清空让下面的满载回落接管。
            cands = []
        if not cands:
            # 并发维度全部满载 → 回落选一个满载账号（软上限，见 docstring）。
            # 额度确凿为 0 的账号不参与回落：它们卡在额度冷却里，选了也空打。
            fallback = []
            for a in all_accounts:
                if a["id"] in exclude or _disabled_locked(a["id"]):
                    continue
                channel = _resolve_channel(a, now, prefer=prefer_channel,
                                           exclude=exclude, skip_full=False)
                if channel is not None and not _quota_exhausted(a, channel):
                    a["_channel"] = channel
                    fallback.append(a)
            preferred = _prefer_first(all_accounts, fallback,
                                      check_quota=True)
            if not preferred:
                return None
            chosen = min(preferred,
                         key=lambda a: _in_use.get((a["id"], a["_channel"]), 0))
            chosen["_overloaded"] = True
            _entry(chosen["id"], chosen["_channel"])["last_used"] = now
            return chosen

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
        #       + 额度占比 *10 + 闲置补偿（最多 5）+ 成功率 *3 + 并发余量 *2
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
            limit = _narrow_limit_locked(a["id"], a["_channel"],
                                         _limit_of_account(a), now)
            headroom = max(0, limit
                           - _in_use.get((a["id"], a["_channel"]), 0)) \
                if limit > 0 else 1
            return (bonus + (_remaining(a) / max_rem) * 10
                    + min(idle_h * 0.5, 5.0) + rate * 3
                    + (headroom / max(limit, 1)) * 2)

        cands.sort(key=score, reverse=True)
        chosen = cands[0]
        chosen.pop("_overloaded", None)
        _entry(chosen["id"], chosen["_channel"])["last_used"] = now
        if session_key:
            if len(_affinity) >= AFFINITY_MAX:
                # 惰性清理最旧的一半
                for k, _ in sorted(_affinity.items(), key=lambda kv: kv[1][1])[:AFFINITY_MAX // 2]:
                    _affinity.pop(k, None)
            _affinity[session_key] = (chosen["id"], now)
        return chosen


def acquire(aid: str, channel: str = CH_SOLO, platform: str = "") -> None:
    """占用一个并发槽位（选号成功后、发上游请求前调用；与 ``release`` 成对）。

    ``platform`` 为空时自动按账号 id 反查（虚拟账号按平台 key）；只用于日志
    与平台级计数，查不到按空串处理不影响主链路。
    """
    with _lock:
        _entry(aid, channel)["in_flight"] += 1
        key = (aid, channel)
        _in_use[key] = _in_use.get(key, 0) + 1
        if platform:
            plat = platform
        else:
            plat = (aid.split(":", 1)[1]
                    if aid.startswith("virtual:") else "")
        if plat:
            _platform_in_use[plat] = _platform_in_use.get(plat, 0) + 1


def release(aid: str, channel: str = CH_SOLO, platform: str = "") -> None:
    """归还并发槽位（请求结束/失败/异常时由 finally 调用；与 ``acquire`` 成对）。"""
    with _lock:
        e = _entry(aid, channel)
        e["in_flight"] = max(0, e["in_flight"] - 1)
        key = (aid, channel)
        left = _in_use.get(key, 0) - 1
        if left > 0:
            _in_use[key] = left
        else:
            _in_use.pop(key, None)
        if platform:
            plat = platform
        else:
            plat = (aid.split(":", 1)[1]
                    if aid.startswith("virtual:") else "")
        if plat:
            left_p = _platform_in_use.get(plat, 0) - 1
            if left_p > 0:
                _platform_in_use[plat] = left_p
            else:
                _platform_in_use.pop(plat, None)


def account_in_use(aid: str, channel: str = CH_SOLO) -> int:
    """账号在指定通道上的全局在途请求数（诊断/测试用，选号内部走 ``_entry``）。"""
    with _lock:
        return _in_use.get((aid, channel), 0)


def platform_in_use(platform: str) -> int:
    """平台的全局在途请求数（含虚拟账号与该平台全部通道）。"""
    with _lock:
        return _platform_in_use.get(platform, 0)


def _limit_of(platform: str) -> int:
    """该平台的单账号并发上限（spec 声明；缺省/未安装/异常 → 0 = 不限）。"""
    if not platform:
        return 0
    try:
        from ... import platforms as _platforms
        p = _platforms.available(platform)
        if p is None:
            return 0
        return max(0, int(p.spec.max_concurrency or 0))
    except Exception:
        return 0


def max_concurrency_of(platform: str) -> int:
    """公开版：平台单账号并发上限（插件声明的默认值；0 = 不限）。

    账号实际生效值见 ``account_concurrency_of(aid)``：账号级配置优先。
    """
    return _limit_of(platform)


def _limit_of_account(account: dict) -> int:
    """该账号生效的单通道并发上限：账号级配置优先，否则用平台插件声明。

    ``accounts.max_concurrency``：NULL / 字段缺失 = 跟随插件
    （``spec.max_concurrency``，0 = 不限）；0 = 该账号显式不限；>0 = 硬上限。
    """
    value = account.get("max_concurrency")
    if value is None:
        return _limit_of(account.get("platform") or "")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return _limit_of(account.get("platform") or "")


def _limit_of_account_id(aid: str, platform: str = "") -> int:
    """按账号 id 查生效并发上限（虚拟账号 / 查不到时回落插件默认）。"""
    try:
        row = db.get_account_by_id(aid)
    except Exception:
        row = None
    if row is not None:
        return _limit_of_account(row)
    return _limit_of(platform)


def account_concurrency_of(aid: str, platform: str = "") -> int:
    """公开版：按账号 id 查实际生效的单通道并发上限（0 = 不限）。"""
    return _limit_of_account_id(aid, platform)


def max_concurrency_of_account(account: dict) -> int:
    """公开版：账号 dict（含 ``max_concurrency`` 列）的实际生效并发上限。"""
    return _limit_of_account(account)


# 账号级并发上限的合法范围（前端输入与接口共用；0 = 不限）
MAX_ACCOUNT_CONCURRENCY = 64


def parse_account_concurrency(raw) -> int | None:
    """解析账号级并发配置：None/空串 = 跟随插件默认，0 = 不限，1..MAX = 硬上限。

    非法输入抛 ``ValueError``（文案给前端/接口直接用）。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool) or isinstance(raw, float) and not raw.is_integer():
        raise ValueError("并发上限必须是整数（留空 = 跟随平台默认，0 = 不限）")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("并发上限必须是整数（留空 = 跟随平台默认，0 = 不限）") from None
    if value < 0 or value > MAX_ACCOUNT_CONCURRENCY:
        raise ValueError(f"并发上限需在 0..{MAX_ACCOUNT_CONCURRENCY} 之间")
    return value


# ---------------------------------------------------------------------------
# 账号级动态收窄（narrow，上游 magpie zcode startGate.narrow 同语义）
# ---------------------------------------------------------------------------
# 静态上限（spec.max_concurrency）是「上游对该账号的一般并发位」；个别账号会被
# 上游按更细的维度限得更死（plugins#438 实证：一个账号只服务 1 路在途、第 2 路
# 就被拒）。判据：该账号在**有其它请求在途**（在途 ≥2）时，忙码重问打满仍被拒
# ——单发请求被拒不算本机过载（可能是别的客户端占了位）。收窄到「当时在途数 −1」
# （至少 1），持续 NARROW_FOR 5 分钟后自动恢复静态上限；收窄期间再被拒则按当下
# 在途数继续下调。收窄后的槽位由本网关自己守住，不再向上游发送会被拒的请求。
NARROW_FOR = 5 * 60

_narrow: dict[tuple[str, str], dict] = {}   # (账号id, 通道) → {limit, until}


def _narrow_limit_locked(aid: str, channel: str, static_limit: int,
                         now: float) -> int:
    """该 (账号, 通道) 当前生效的并发上限：收窄中取收窄值，到期恢复静态值。

    ``static_limit <= 0``（不限并发）的平台没有收窄语义，原样返回。
    """
    if static_limit <= 0:
        return static_limit
    n = _narrow.get((aid, channel))
    if n is None:
        return static_limit
    if now >= n["until"]:
        _narrow.pop((aid, channel), None)
        return static_limit
    return min(static_limit, n["limit"])


def note_busy_narrow(aid: str, channel: str, platform: str) -> bool:
    """忙码拒绝打满重问后的收窄判定（由 zcode proxy 忙码放弃时调用）。

    在途 ≥2 才收窄（单发被拒不是本机过载）；收窄值 = max(1, 在途数−1)，
    既有收窄则按当下在途继续下调，并顺延 NARROW_FOR。返回是否确实收窄
    （供调用方记日志）。平台无并发上限时不做任何事。
    """
    static_limit = _limit_of_account_id(aid, platform)
    if static_limit <= 0:
        return False
    now = time.time()
    with _lock:
        busy = _in_use.get((aid, channel), 0)
        if busy < 2:
            return False
        limit = max(1, min(static_limit, busy - 1))
        key = (aid, channel)
        prev = _narrow.get(key)
        if prev is not None:
            limit = min(prev["limit"], limit)
        _narrow[key] = {"limit": limit, "until": now + NARROW_FOR}
    print(f"[pool] 忙码收窄 id={aid} channel={channel} "
          f"limit={limit}/{static_limit} for={NARROW_FOR // 60}min", flush=True)
    return True


def note_success(aid: str, channel: str = CH_SOLO) -> None:
    """记一次成功：只清失败连击与请求侧错误计数（统计/选号评分用）。

    **不清冷却、不递增 ``epoch``**：冷却中的账号不允许被一次成功重置回可用
    ——并发在途请求的成功、换模型/免费模型的成功都可能落在额度冷却期间，
    清了就会「额度冷却还没到期却自动恢复」。冷却只许四条出路：自然到期、
    签到刷出积分（``unfreeze_on_refill``）、手动 ``reset``、平台全部冷却时的
    自动解冷却（``maybe_clear_platform_cooldowns``）。同样，成功不是
    额度证据，不能作废在途的额度复检（否则复检确认的 6h 冻结会被并发成功
    拦掉，账号在余额 0 的情况下反复进出调度）。
    """
    with _lock:
        e = _entry(aid, channel)
        e["success"] += 1
        e["err_count"] = 0
        e["fail_streak"] = 0
        # ⚠️ 忙码收窄**不**因成功提前解除：收窄账号在降档内成功是常态，一次
        # 成功证明不了上游上限已恢复（提前解除会「收窄→成功→解除→再撞」震荡）。
        # 恢复只有两条路：NARROW_FOR 到期（_narrow_limit_locked 自动清）或手动
        # reset（与冷却同款语义）。


def note_session_dead(aid: str) -> None:
    """标记账号登录失效：两个通道一起禁用（token 两通道共用）。"""
    with _lock:
        for channel in _CHANNELS:
            e = _entry(aid, channel)
            e["disabled"] = True
            e["reason"] = "登录已失效"


def _fail_cooldown(streak: int) -> float:
    """连续失败第 streak 次的冷却时长：30s 起翻倍递增，上限 ``FAIL_COOLDOWN_MAX``。

    单次失败恒为 30s（满足「立即冷却 30 秒」）；递增只为收敛
    「上游按日/按模型限额、而额度快照显示仍有余额」这类查不出余额 0 的账号，
    避免它被每 30s 空打一次。任一次成功即清零（``note_success``）。
    """
    if streak <= 1:
        return FAIL_COOLDOWN
    return float(min(FAIL_COOLDOWN * (2 ** (streak - 1)), FAIL_COOLDOWN_MAX))


def _channel_remaining(result, platform: str, channel: str) -> float | None:
    """从额度结果里取**该通道**的剩余量；**无法确认该通道存在额度**时返回 None。

    Trae 双通道各取各的池（通用 / Work）；其余平台用总量 ``remaining``。
    与 ``balance_for`` 的区别：这里对 ``unlimited`` / 解析失败返回 None
    （「不限量」不等于 0，不能拿它去做「额度耗尽」的判定）。

    ⚠️ Trae 还要看「该池本次是否真的下发了额度包」（``general_parsed`` /
    ``work_parsed``）：Trae 免费账号只有通用积分包、**从不下发 Work 池**，
    算出来的 ``work`` 同样是 0，与「Work 池有包、已用尽」数值完全相同。
    只看数值会把前者判成「Work 通道确凿耗尽」→ 每次额度刷新都冻 work 通道
    6h，界面显示「权益不足（额度已用尽）」而余额明明还在（用户报障根因）。
    故该池没有包时返回 None（查不到 = 不参与耗尽判定）。

    ``parsed`` 标记为 None 表示旧格式/非本解析器产出（历史快照）：通用池回退
    总量 ``remaining``（历史行为），Work 池按「无法确认」处理——保守方向是
    **不冻结**，宁可多试一次也不误伤有余额的账号。
    """
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    if result.get("expired") or result.get("unlimited"):
        return None
    if platform == "trae":
        if channel == CH_WORK:
            v = _num(result.get("work"))
            if v is None or result.get("work_parsed") is not True:
                return None     # 没有 Work 池（或旧格式）：不是「用尽」
            return max(0.0, v)
        v = _num(result.get("general"))
        if v is None:
            v = _num(result.get("remaining"))    # 旧格式快照无 general
            return None if v is None else max(0.0, v)
        if result.get("general_parsed") is False:
            return None         # 本次没有通用池：不是「用尽」
        return max(0.0, v)
    v = _num(result.get("remaining"))
    return None if v is None else max(0.0, v)


def _has_quota_evidence(result) -> bool:
    """额度结果是否带「额度结构证据」。

    三种证据任一成立即可：

    1. ``capacity`` / ``used`` 至少一个非 0——上游字段漂移或解析降级时解析器会
       给出 ``ok=True, remaining=0, capacity=0, used=0`` 的空壳结果，只看
       ``remaining`` 会把「查不到额度」误判成「额度耗尽」。真实耗尽账号是
       ``remaining=0, used=500``（WorkBuddy）或 ``general=0, work=0``（Trae），
       故 ``used>0`` 能覆盖。
    2. ``quota_parsed`` 为真——解析器明确报告「额度结构已成功解析」（ZCode：
       ``balances`` 键真实存在）。ZCode 上游按 token 计量，账号真耗尽时下发
       ``balances: []`` 或全 0 的桶，算出的 total/remaining 都是 0，与字段漂移
       的空壳数值完全相同，**只能靠这个标记区分**（见
       ``zcode.billing.normalize_balance``）。
    """
    if result.get("quota_parsed"):
        return True
    return bool((_num(result.get("capacity")) or 0.0) > 0
                or (_num(result.get("used")) or 0.0) > 0)


def _zero_threshold(platform: str) -> float:
    """该平台「剩余 ≤ 此值即算耗尽」的阈值（token 量纲）；未配置返回 0。

    只对 ZCode 生效（上游按 token 计量）。其它平台返回 0 = 「必须精确为 0」，
    行为与历史上完全一致——阈值是 ZCode 专项，不借道改变其它平台的判据。
    """
    if platform != "zcode":
        return 0.0
    try:
        from ... import runtime_settings
        return max(0.0, runtime_settings.zcode_zero_tokens())
    except Exception:
        # 配置层异常不该影响反代主链路：按「精确为 0」处理（保守）
        return 0.0


def _snapshot_zero(result, platform: str, channel: str) -> bool:
    """额度结果是否**确凿**表明该通道余额为 0（可用于升级长冷却）。

    要求「剩余不超过该平台的耗尽阈值」且「有额度结构证据」：上游字段漂移或
    解析降级时解析器会给出 ``ok=True, remaining=0`` 的空壳结果，只看剩余会把
    「查不到额度」误判成「额度耗尽」，把好账号冻结 6 小时。

    ZCode 的阈值默认可配（``_zero_threshold``）：上游按 token 计量，账户真耗尽
    时下发 0，「还剩几百分之一 token」的账号通常也调不通，故留可调余量；
    其它平台恒为「精确为 0」。
    """
    rem = _channel_remaining(result, platform, channel)
    if rem is None or rem > _zero_threshold(platform):
        return False
    return _has_quota_evidence(result)


def _is_restricted_entry(e: dict) -> bool:
    """该状态条目是否正处于账号级风控冷却（``ERR_RESTRICTED``）。

    风控冷却只能由「自然到期」或「手动恢复」结束：上游按设备指纹关联，提前放回
    调度等于继续挨打（参考实现 wb-proxy #422 的连坐放大）。所有「提前解冻/改写
    冷却」的入口都要先问这一句。
    """
    return bool(e) and e.get("kind") == ERR_RESTRICTED


def _apply_long_cooldown(aid: str, channel: str, epoch: int) -> bool:
    """把该通道升级为 6h 长冷却（不缩短既有冷却）；``epoch`` 不符则放弃。

    额度复检是异步的，回来时账号可能已被签到解冻或手动恢复——那种情况下
    不能再拿旧结论冻结它（``unfreeze_on_refill`` / ``reset`` 会递增 ``epoch``）。
    反代请求成功（``note_success``）**不**递增：成功不是额度证据，拦不掉
    复检确认的「余额为 0」结论。
    """
    now = time.time()
    with _lock:
        e = _store(channel).get(aid)
        if e is None or e.get("epoch") != epoch or e["disabled"]:
            return False
        if _is_restricted_entry(e):
            return False        # 风控冷却：不升级、也不改写（等解封/手动恢复）
        e["until"] = max(e["until"], now + PLAN_COOLDOWN_LONG)
        e["reason"] = "权益不足（额度已用尽，长冷却）"
        e["kind"] = ERR_PLAN_LIMIT
        return True


def unfreeze_on_refill(aid: str, platform: str, result: dict) -> list[str]:
    """签到完成刷出积分后解除该账号的冷却——**唯一允许的提前解冻入口**。

    由 ``checkin_service.checkin_account`` 在「签到**完成**（无论成败）+ 额度刷新」
    后调用。刷新结果 ``ok`` 且**该通道**余额 > 0 才解除该通道的冷却（``epoch`` +1
    作废在途复检——复检可能正拿着刷新前「余额为 0」的旧结论）；余额没变
    （刷新失败 / 仍是 0）就保持原冷却。登录失效（disabled）不在此列：那是
    凭证问题，等重新授权。

    其余场景一律**不**提前解除：反代请求成功（``note_success``）、页面手动/
    自动额度刷新、选号过程都不会重置冷却中的账号；冷却只能自然到期，或由本
    函数 / ``reset`` / ``maybe_clear_platform_cooldowns`` 解除。与冻结判定对称，
    用 ``_channel_remaining``（余额 > 0 才放行），
    不看快照时间戳——时间戳比的是时钟，挡不住并发刷新「先查询后落库」。

    **账号级风控（``ERR_RESTRICTED``）例外**：签到刷出积分不代表上游解封（风控与
    额度无关），提前放回调度只会继续挨打，故风控冷却保持到自然到期或手动恢复。

    ⚠️ 只要该通道**刷出积分**就递增 ``epoch``（即便该通道当前已到期、不在冷却）：
    到期复核（``_expiry_worker``）与失败复检都可能在途，刷新出积分的结论必须
    作废它们手里「余额为 0」的旧结论，否则刚恢复的账号会被回溯冻成 6h。
    """
    if not isinstance(result, dict) or not result.get("ok"):
        return []
    now = time.time()
    unfrozen: list[str] = []
    with _lock:
        for channel in _CHANNELS:
            e = _store(channel).get(aid)
            if e is None or e["disabled"]:
                continue
            if _is_restricted_entry(e):
                continue        # 风控冷却：与额度无关，保持到自然到期/手动恢复
            if (_channel_remaining(result, platform, channel) or 0.0) <= 0:
                continue        # 该通道仍没有积分：保持冷却
            if e["until"] > now:            # 正在冷却：清除并解冻
                e["until"] = 0.0
                e["reason"] = ""
                e["kind"] = ""
                e["fail_streak"] = 0
                unfrozen.append(channel)
            # 无论是否在冷却，刷出积分都作废在途复检（见 docstring）
            e["epoch"] += 1
    if unfrozen:
        print(f"[pool] 签到刷出积分，解除冷却 id={aid} "
              f"channels={','.join(unfrozen)}", flush=True)
    return unfrozen


def note_quota(aid: str, platform: str, result: dict) -> list[str]:
    """额度刷新**后置**：检查到该账号额度为 0 时，按平台冷却消除模式决定是否
    直接把该通道推进 ``PLAN_COOLDOWN_LONG``（6h）长冷却。

    模式分流（见 ``_cooldown_clear_mode``）：**关闭** / **有余额消除** → 照常
    推进长冷却（有余额模式下 0 额度账号本就不在清除范围内，冻结正是它的语义）；
    **无差别消除** → 跳过（0 额度账号稍后会被整平台无差别清除，先冻结没有
    意义）。

    由 ``quota_service.refresh_account_quota`` 在每次额度刷新（含页面手动/自动、
    导入补齐、失败复检与到期复核内部的刷新）**落库之后**调用——即「额度顺序」
    上额度刷新的后置动作。判据与 ``_snapshot_zero`` 完全一致：该通道余额不超过
    耗尽阈值、且有额度结构证据（``capacity``/``used`` 非 0，或解析器报告
    ``quota_parsed``）才算数，「查不到额度」的空壳结果不冻结。

    ``unlimited`` / ``expired``（不限量、登录失效）与虚拟账号（无账号平台，
    不在库中）都不处理：前者不是 0，后者本就走短冷却。

    与其它冷却入口的两点差异：
    - **可覆盖既有冷却**：普通短冷却（30s/60s…）升级为 6h 是这里的目的，
      故不走 ``_apply_long_cooldown`` 的 ``epoch`` 守卫、也不提前 return；
      但**已 disabled（登录失效）的账号不动**——凭证问题清了也不可用。
    - **清掉失败连击**：既然已确认额度为 0，连击递增失去意义（避免下次
      额度恢复后仍从更高的短冷却起步）。

    清除范围仅冷却本身：``disabled`` 不动、``epoch`` 自增作废在途的失败复检
    与到期复核（否则它们手里的旧结论会把刚恢复的账号回溯冻成 6h）。
    返回被推进长冷却的通道（供调用方记日志）。
    """
    if not aid or aid.startswith("virtual:"):
        return []
    if not isinstance(result, dict) or not result.get("ok"):
        return []
    if result.get("expired") or result.get("unlimited"):
        return []
    if _cooldown_clear_mode(platform) == runtime_settings.COOLDOWN_MODE_ANY:
        return []       # 无差别消除：0 额度账号会被整平台清除，先冻结没有意义
    now = time.time()
    cooled: list[str] = []
    with _lock:
        for channel in _CHANNELS:
            # work 是 Trae 专属通道；其它平台只走 solo，别把无关通道也冻上
            # （account_state 合并两通道，误冻会让状态展示凭空多出一段冷却）
            if channel == CH_WORK and platform != "trae":
                continue
            if not _snapshot_zero(result, platform, channel):
                continue
            e = _entry(aid, channel)
            if e["disabled"]:
                continue        # 登录失效：凭证问题，等重新授权
            e["until"] = max(e["until"], now + PLAN_COOLDOWN_LONG)
            e["reason"] = "权益不足（额度已用尽，长冷却）"
            e["kind"] = ERR_PLAN_LIMIT
            e["fail_streak"] = 0
            e["epoch"] += 1     # 作废在途复检/到期复核的旧结论
            cooled.append(channel)
    if cooled:
        print(f"[pool] 额度刷新后置：额度为 0 → 长冷却 id={aid} "
              f"channels={','.join(cooled)}", flush=True)
    return cooled


def _recheck_worker(aid: str, channel: str, epoch: int,
                    platform: str = "", user_id: str = "") -> None:
    """失败后的额度复检：刷新账户额度快照；确认该通道余额为 0 则升级长冷却。

    与签到/保活巡检互斥：额度刷新里 ``ensure_token`` 可能轮换 refreshToken，
    与巡检并发会互相作废凭证（见 ``scheduler.run_token_keepalive``）。取不到
    锁就跳过本轮——账号已被短冷却兜住，下次失败再复检。

    升级长冷却后同样走一次「该平台是否已全部冷却」判断：复检是**延后**生效的，
    升级那一刻可能正是最后一个账号被冻住的时点，不在这里判就漏掉了。
    """
    try:
        from .. import checkin_service   # 延迟导入，避免循环依赖
        from .. import quota_service
        if not checkin_service.try_acquire():
            return
        try:
            acct = db.get_account_by_id(aid)
            if not acct:
                return
            result = quota_service.refresh_account_quota(acct)
            if _snapshot_zero(result, acct.get("platform") or "", channel):
                if _apply_long_cooldown(aid, channel, epoch):
                    _maybe_clear_and_log(platform or (acct.get("platform") or ""),
                                         user_id)
        finally:
            checkin_service.release()
    except Exception as e:  # 复检失败不影响调度（账号已被短冷却）
        print(f"[pool] 额度复检失败 id={aid}: {e}", flush=True)
    finally:
        with _recheck_lock:
            _recheck_inflight.discard(aid)
        _recheck_sem.release()


def _spawn_recheck(aid: str, channel: str, epoch: int,
                   platform: str = "", user_id: str = "",
                   worker=None) -> bool:
    """异步额度复检的去重/限流闸门：同账号在途去重 + 最小间隔 + 全局并发上限。

    取不到并发额度（复检太多）时本轮不排队：账号已被短冷却兜住，下次失败再试。
    ``worker`` 缺省为失败复检 ``_recheck_worker``；冷却到期复核传
    ``_expiry_worker``（同样的闸门与槽位归还，只是决策不同）。
    返回是否真的投递了一个复核线程（被去重/限流拦下时 False）。
    """
    now = time.time()
    with _recheck_lock:
        if aid in _recheck_inflight:
            return False
        if now - _recheck_last.get(aid, 0.0) < RECHECK_MIN_INTERVAL:
            return False
        if not _recheck_sem.acquire(blocking=False):
            return False
        _recheck_inflight.add(aid)
        _recheck_last[aid] = now
    try:
        threading.Thread(target=worker or _recheck_worker,
                         args=(aid, channel, epoch, platform, user_id),
                         daemon=True, name="quota-recheck").start()
    except Exception:   # 线程起不来：归还额度，别把并发槽位泄漏掉
        with _recheck_lock:
            _recheck_inflight.discard(aid)
        _recheck_sem.release()
        raise
    return True


def _settle_expired(aid: str, channel: str, epoch: int) -> bool:
    """冷却自然到期、复核判定可放行后：清掉残留冷却痕迹（判定见 ``_expiry_worker``）。

    ``epoch`` 不符（期间被签到解冻 / 手动恢复 / 又被冷却）或该通道重新进入冷却
    （``until`` 已推到未来）则放弃，避免覆盖并发写入。只清冷却与连击，不动
    ``disabled``（登录失效是凭证问题）。返回是否确实清理。
    """
    with _lock:
        e = _store(channel).get(aid)
        if e is None or e.get("epoch") != epoch:
            return False
        if e["until"] > time.time():
            return False        # 复核期间又被冷却：保持
        e["until"] = 0.0
        e["reason"] = ""
        e["kind"] = ""
        e["fail_streak"] = 0
        return True


def _expiry_worker(aid: str, channel: str, epoch: int,
                   platform: str = "", user_id: str = "") -> None:
    """**冷却自然到期**时的额度复核（由 ``recheck_expired_cooldowns`` 触发）。

    与失败复检（``_recheck_worker``）同一道闸门与互斥（``checkin_service`` 执行权），
    区别只在决策：冷却已经到期、账号本可重新入池，这里刷新一次额度**确认它是否真的
    恢复了**——
      - 仍为 0（``_snapshot_zero``）且平台模式为**关闭或有余额消除** → 继续 6h
        长冷却（避免刚到期就被选中、再空打上游一次；有余额模式下 0 额度账号
        本就不在清除范围内，冻结正是它的语义）；
      - 否则（有额度 / 模式为**无差别消除** / 无法确认）→ 清理残留冷却痕迹、放行。
    登录失效（disabled）不在此列：凭证问题，等重新授权。
    """
    try:
        from .. import checkin_service   # 延迟导入，避免循环依赖
        from .. import quota_service
        if not checkin_service.try_acquire():
            return      # 签到/保活占用：本轮跳过，下轮再复核（保留待复核状态）
        try:
            acct = db.get_account_by_id(aid)
            if not acct:
                _settle_expired(aid, channel, epoch)   # 账号已删：清掉残留
                return
            plat = platform or (acct.get("platform") or "")
            result = quota_service.refresh_account_quota(acct)
            mode = _cooldown_clear_mode(plat)
            if (_snapshot_zero(result, plat, channel)
                    and mode != runtime_settings.COOLDOWN_MODE_ANY):
                # 仍为 0 且非「无差别消除」→ 继续长冷却
                if not _apply_long_cooldown(aid, channel, epoch):
                    _settle_expired(aid, channel, epoch)
            else:
                _settle_expired(aid, channel, epoch)
        finally:
            checkin_service.release()
    except Exception as e:  # 复核失败不影响调度（账号已自然到期可用）
        print(f"[pool] 冷却到期复核失败 id={aid}: {e}", flush=True)
    finally:
        with _recheck_lock:
            _recheck_inflight.discard(aid)
        _recheck_sem.release()


def recheck_expired_cooldowns() -> int:
    """扫描「冷却刚到期」的 (账号, 通道)，异步刷新额度复核是否真的恢复。

    由调度线程周期性调用（见 scheduler.scheduler_loop）。只挑 ``until`` 已到期
    （``0 < until <= now``）的条目——**已到期**才复核，绝不提前解冻；复核完成前
    该账号本就已可被选中，故不影响可用性，只决定「是否要再冻回去」。

    跳过登录失效（disabled）与虚拟账号（无账号平台，不在 accounts 表）。
    返回本轮投递的复核数量（供日志）。
    """
    now = time.time()
    jobs: list[tuple[str, str, int]] = []
    with _lock:
        for channel in _CHANNELS:
            for aid, e in list(_store(channel).items()):
                if aid.startswith("virtual:") or e["disabled"]:
                    continue
                if 0 < e["until"] <= now:
                    jobs.append((aid, channel, e["epoch"]))
    delivered = 0
    for aid, channel, epoch in jobs:
        acct = db.get_account_by_id(aid)
        if not acct:
            _settle_expired(aid, channel, epoch)   # 账号已删：直接清残留
            continue
        plat = acct.get("platform") or ""
        uid = acct.get("user_id") or ""
        if _spawn_recheck(aid, channel, epoch, plat, uid, worker=_expiry_worker):
            delivered += 1
    return delivered


def note_error(aid: str, kind: str, channel: str = CH_SOLO,
               platform: str = "", user_id: str = "") -> None:
    """按错误类别更新冷却状态（按通道独立）。

    ``platform`` / ``user_id`` 可选：带上时，若该平台冷却消除模式**非关闭**
    （面板配置），在**本次冷却生效后**判断并执行（见
    ``maybe_clear_platform_cooldowns``）。不带则只做冷却，不做自动清除——旧调用
    点不传也不会出错，只是少了自动恢复。

    **账号侧失败**（权益不足 / 限流 / 上游 5xx）：
    1. 立即打 ``FAIL_COOLDOWN``（30s）并把账号移出调度——失败当下就止损，
       而不是等累计 3 次（旧行为）期间继续被并发请求选中；
    2. **已在冷却中则原样跳过**：不重置时长、不递增连击、不触发复检，
       否则一次滞后失败会把刚升级的 6h 长冷却覆盖回 30s；
    3. 同时异步触发额度复检（``_spawn_recheck``）：复检确认**该通道**余额为 0
       就把冷却升级为 ``PLAN_COOLDOWN_LONG``（6h），治「快照过期显示有余额、
       上游实际已耗尽」的账号。虚拟账号（无账号平台）不在库中，跳过复检。

    ``ERR_NONE``（未知业务码/无状态信息）不计入：多半是请求本身的问题，
    不该让账号背锅被冷却。

    **请求侧错误**（``ERR_CLIENT`` / ``ERR_NOT_FOUND``）与账号无关，沿用旧行为
    （累计阈值 / 短冷却），换号也不会好。

    登录失效（``ERR_SESSION_DEAD``）与通道无关：两个通道一起禁用。

    账号级风控（``ERR_RESTRICTED``，403 + 11140）单独一类：固定
    ``RESTRICTED_COOLDOWN``（2h）冷却、不额度复检、不判登录失效——凭证是好的，
    重新授权救不了，只有等上游解封。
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

    now = time.time()
    cooled = False
    if kind == ERR_RESTRICTED:
        # 账号级风控（11140）：固定 2h 冷却，等上游解封，**不做额度复检**。
        # 复检会立刻再打一次上游（额度接口同样在该账号身份下发出），风控期间
        # 每一次请求都在加重判定，而这本身也查不出「解封」——解封由时间/申诉
        # 决定，与额度无关。不缩短既有冷却（可能已是更长的冻结），也不累加连击
        # （风控不是「同一条请求的连续失败」，让它把后续短冷却抬高没有意义）。
        with _lock:
            e = _entry(aid, channel)
            e["err"] += 1
            e["kind"] = kind
            e["until"] = max(e["until"], now + RESTRICTED_COOLDOWN)
            e["reason"] = FAIL_REASONS[kind]
            e["fail_streak"] = 0
        cooled = True
    elif kind in FAIL_REASONS:
        # 账号侧失败：立即短冷却 + 异步额度复检
        with _lock:
            e = _entry(aid, channel)
            e["err"] += 1
            e["kind"] = kind
            if e["until"] > now:
                return              # 已在冷却：跳过（不重置、不复检）
            e["fail_streak"] += 1
            e["until"] = now + _fail_cooldown(e["fail_streak"])
            e["reason"] = FAIL_REASONS[kind]
            epoch = e["epoch"]
        cooled = True
        if not aid.startswith("virtual:"):
            _spawn_recheck(aid, channel, epoch, platform, user_id)
    else:
        with _lock:
            e = _entry(aid, channel)
            e["err"] += 1
            e["kind"] = kind
            if kind == ERR_NOT_FOUND:
                e["until"] = now + SOFT_COOLDOWN
                e["reason"] = "资源不存在"
                cooled = True
            else:
                # 其它请求侧错误（4xx）累计到阈值才冷却
                e["err_count"] += 1
                if e["err_count"] >= ERR_THRESHOLD:
                    e["until"] = now + ERR_COOLDOWN
                    e["reason"] = "连续错误"
                    e["err_count"] = 0
                    cooled = True
    # 本次确实造成了冷却 → 判断该平台是否已「全部冷却」，是则整体解冷却
    if cooled:
        _maybe_clear_and_log(platform, user_id)


def _maybe_clear_and_log(platform: str, user_id: str) -> None:
    """执行「平台全部冷却即自动解冷却」并记一行日志（供面板/排障看到确实发生过）。"""
    if not platform or not user_id:
        return
    cleared = maybe_clear_platform_cooldowns(platform, user_id)
    if cleared:
        print(f"[pool] 平台全部冷却 → 自动解冷却 platform={platform} "
              f"mode={_cooldown_clear_mode(platform)} accounts={len(cleared)}",
              flush=True)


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
            e["fail_streak"] = 0
            e["epoch"] += 1     # 作废在途的额度复检：别把刚恢复的账号又冻结 6h
        # 忙码收窄一并清除（两通道）：手动恢复的语义是「回到出厂可用态」
        narrowed = [k for k in _narrow if k[0] == aid]
        for k in narrowed:
            _narrow.pop(k, None)
        return found and abnormal


def blocking_reason(platform: str, user_id: str,
                    exclude: set | None = None) -> str:
    """池中选不出账号时，返回主要阻塞类别（供 service 映射准确的错误码）。

    - 所有候选都在冷却：取优先级最高的类别（风控限制 > 权益不足 > 限流 > 连续
      错误），让「额度用尽」返回 429 而不是笼统的 502。类别从 solo / work 两通道
      合并。**风控优先**：整池被风控若报「权益不足/限流」，用户会去充值或反复重试，
      而正确动作是停手等解封/申诉。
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
            if e.get("kind") == ERR_RESTRICTED:
                return ERR_RESTRICTED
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
        if ERR_RESTRICTED in kinds:
            return ERR_RESTRICTED
        if ERR_PLAN_LIMIT in kinds:
            return ERR_PLAN_LIMIT
        if ERR_SOFT_RATE in kinds:
            return ERR_SOFT_RATE
        if any_disabled:
            return ERR_SESSION_DEAD
        return ERR_NONE if kinds else ""


_extra_classifiers: dict[str, callable] = {}


def classify(status: int, body: str = "", platform: str = "") -> str:
    """按 HTTP 状态码 + 响应体判定错误类别。

    响应体可能是：
    - HTTP 错误体（4xx/5xx 的 JSON）；
    - **HTTP 200 的流内业务错误**（SOLO ``event: error`` 的 data、
      CodeBuddy SSE 里的错误帧），此时只能靠业务码判定。

    业务码对齐上游：Trae ``1005/4008`` 权益不足、``4011`` 限流、``1001`` 认证失败；
    WorkBuddy ``14018`` 额度用尽（可能包在 ``error.data.code``）、``12153`` 会话失效、
    ``11148`` 工具调用配对断裂（请求侧，换号无用）、``11140`` 账号级风控限制
    （403，凭证没坏，等解封/申诉，**不**当登录失效）；
    Qoder ``112/115`` 额度耗尽、``10605`` 队列限流（另有 ``pricingUrl`` 字段标识
    账单拦截）——Qoder 把这些包在 SSE 信封 ``statusCodeValue`` 里，HTTP 仍是 200，
    只能靠 body 判定，漏判会让额度耗尽的账号永远「可用」。
    AutoClaw ``810000/810001`` 是免费额度用完/无权使用该模型（**不是**登录失效，
    换 flash/auto 或开会员即可）；``410004`` 与封禁词表是账号级封禁（**不是**
    登录失效，重登无用，等解封/申诉）；``410000/400000`` 才是登录失效。
    小浣熊的 200 错误帧 ``user_model_rate_limited`` 属限流。
    """
    lower = (body or "").lower()
    # 平台私有业务码钩子（spec.classify_extra）：新平台无需改本函数即可
    # 注册自己的判定；命中（返回非 None）直接采用。存量平台的已知业务码
    # 表保留在下方中央实现里（回归覆盖），不迁移。
    try:
        extra = _extra_classifiers.get(platform or "")
        if extra is None:
            # ⚠️ 必须是三级相对导入（app.platforms）：二级（app.services）没有
            # platforms 模块，ImportError 会被下面的 except 吞掉，钩子就永远
            # 不生效（曾是静默 bug：注册了 classify_extra 的平台从未被调用）。
            from ... import platforms as _platforms
            _p = _platforms.get(platform or "")
            if _p is not None and _p.spec.classify_extra:
                extra = _p.resolve(_p.spec.classify_extra)
        if extra is not None:
            verdict = extra(status, body or "")
            if verdict is not None:
                return verdict
    except Exception:
        pass
    # ⚠️ code 必须在循环外初始化：下面的文本兜底分支还会引用它。body 里没有数字
    # 业务码时（HTTP 403/429 空体、纯文本 HTML 错误页）曾在循环体内赋值 →
    # UnboundLocalError → classify 自身炸掉 → 异常冒到客户端变 500，
    # 且账号既不冷却也不复检。
    code = None
    # 1) 业务码优先（可能嵌在 error.data.code 等任意层级，用正则宽松提取所有 code 值）
    # ⚠️ 长度要覆盖到 6 位：AutoClaw 的 810000/810001/410000/400000 都是 6 位，
    # 旧正则 \d{3,5} 会把它们截成 81000/41000，导致永远匹配不到已知分支。
    for m in re.finditer(r'"code"\s*:\s*"?(\d{3,6})"?', body or ""):
        code = int(m.group(1))
        if code in (1005, 4008, 14018):
            return ERR_PLAN_LIMIT
        if code == 4011:
            return ERR_SOFT_RATE
        if code in (1001, 12153):
            return ERR_SESSION_DEAD
        # AutoClaw：810000 = 该模型免费额度用完（实测 HTTP 403，换 flash/auto
        # 即可）；810001 = pay-view/无权使用该模型。两者都不是凭证失效，
        # 归 session_dead 会把账号硬禁用，表现为「登录已失效」而 token 明明有效。
        if code in (810000, 810001):
            return ERR_PLAN_LIMIT
        # AutoClaw 410004 = 账号级封禁（HTTP 403「The account has been banned」，
        # 每条路由都同样拒绝；小八/Discord 2026-10-23）。不是登录失效——重新
        # 授权拿到的是同一个账号与同一个拒绝，归 session_dead 会硬禁用账号并
        # 引导用户做无用功。归 ERR_RESTRICTED（长冷却 +「等解封/申诉」文案）。
        if code == 410004:
            return ERR_RESTRICTED
        if code in (410000, 400000):
            return ERR_SESSION_DEAD
        # Qoder：110 = 当日计费次数上限（Billing daily count exceeded，实测
        # 以 **HTTP 403** 下发）、112/115 = 额度耗尽（QUOTA_EXHAUSTED）；
        # 10605 = 队列限流。
        # ⚠️ 110 必须在下面 `status in (401, 403) → session_dead` **之前**摘出来：
        # 该 403 是账号侧的额度/计费限制（换号有用、次日会重置），不是凭证失效，
        # 落到 session_dead 会把账号硬禁用（disabled，只有手动恢复才能回池）。
        # 三家平台都不产出 3 位业务码（Trae/ZCode 4 位、WorkBuddy 5 位），不撞码。
        if code in (110, 112, 115):
            return ERR_PLAN_LIMIT
        if code == 10605:
            return ERR_SOFT_RATE
        # ZCode：1005 额度用尽、1006/401 凭证失效；
        # 3007 验证码被拒（非账号故障，按限流短冷却等前端重新过码）；
        # 3002/3008/3009/3010 限流。
        if code == 1005:
            return ERR_PLAN_LIMIT
        if code in (1006, 401):
            return ERR_SESSION_DEAD
        if code == 3007:
            return ERR_SOFT_RATE
        if code in (3002, 3008, 3009, 3010):
            return ERR_SOFT_RATE
        # WorkBuddy 11148 = tool_call_sequence_broken：请求历史里 tool_call 与
        # tool_result 没配对（拆散批次 / 结果被中间消息隔开 / 有调用没结果）。
        # 这是**请求侧**问题：同一段坏历史换个账号重放照样被拒，换号只会白跑
        # 整个账号池，最后报 502 no_healthy_account，客户端拿不到可行动的结论。
        # 归 ERR_CLIENT → 立即停止换号、透传 4xx。
        # （请求侧错误按 note_error 的 ERR_CLIENT 分支累计到阈值才冷却账号，
        # 不会立刻惩罚健康账号。）
        if code == 11148:
            return ERR_CLIENT
        # WorkBuddy 11140 = 账号级风控限制（HTTP 403，正文
        # ``{"code":11140,"msg":"request illegal","displayMsg":{... "账号存在异常行为，
        # 已被限制使用"}}``）。**必须**在下面 `status in (401, 403) → session_dead`
        # 之前摘出来：凭证本身是好的，落到 session_dead 会硬禁用账号（界面显示
        # 「登录已失效」，用户以为要重新授权，实际重新授权也没用），而且掩盖了
        # 「上游风控」这个真实原因——参考实现 wb-proxy 的 #422 复盘就是这条。
        if code == 11140:
            return ERR_RESTRICTED
        # ZCode 3012 = 账号级风控「unusual activity」（HTTP 405 承载；2026-10-24
        # 实证：领取活动套餐后的账号在 messages 通道被拦，billing 不受影响）。
        # 凭证是好的，重新授权也没用，等上游解封 → ERR_RESTRICTED。此前没有
        # 专门分支，落到 ERR_CLIENT（不冷却、继续选中该账号），每个请求都白跑。
        if code == 3012:
            return ERR_RESTRICTED
    # 兼容无引号/嵌套写法兜底（旧实现只认 1005 的 JSON 文本）
    if '"code":1005' in body or '"code": 1005' in body or ("1005" in body and "plan" in lower):
        return ERR_PLAN_LIMIT
    # 2) 文本兜底：额度类文案
    if ("quota" in lower and "exceed" in lower
            or "isquotaexceeded" in lower
            or "insufficient" in lower
            or "额度已用尽" in body or "额度不足" in body):
        return ERR_PLAN_LIMIT
    # AutoClaw：免费额度用完（HTTP 403 + code 810000）的固定中文文案。
    # 和登录失效分开，否则账号会被硬禁用；换 flash/auto 就能继续用。
    if "免费额度已用完" in body or "开通连续包月会员" in body:
        return ERR_PLAN_LIMIT
    # 小浣熊：HTTP 200 的流内错误帧，``code`` 是字符串（``user_model_rate_limited``），
    # 数字正则抓不到；不摘出来会落 ERR_NONE，账号不冷却、持续被重试。
    if ("user_model_rate_limited" in lower or "rate_limit_error" in lower
            or "请求频率超限" in body):
        return ERR_SOFT_RATE
    # Qoder 业务侧额度不足（cosy 信封 body 内的文案）
    if ("credit" in lower and ("insufficient" in lower or "not enough" in lower)
            or "积分不足" in body or "余额不足" in body):
        return ERR_PLAN_LIMIT
    # Qoder 账单拦截的稳定标识：额度耗尽的响应会带 pricingUrl（引导去充值页）
    if "pricingurl" in lower:
        return ERR_PLAN_LIMIT
    # Qoder 模型 key 不被当前区域接受：信封 ``code: invalid_model_error`` /
    # ``message: Unsupported model "x"``（HTTP 200 信封，业务码是字符串，上面的
    # 数字正则抓不到）。这是**请求侧**问题（模型名不对/区域独占档位），换号不会好，
    # 必须归 client 让调用链立即终止并透传 4xx；否则会落 ERR_NONE，被当成可换号的
    # 普通失败，把整池账号逐个试一遍再报 502。
    if "invalid_model_error" in lower or "unsupported model" in lower:
        return ERR_CLIENT
    # Qoder 当日计费次数上限：实测 403 + ``{"code":"110","message":"Billing
    # daily count exceeded"}``（code 已在上面按业务码识别，这里兜底报文变形）。
    # 与 pricingUrl 同一层级，必须在 403→session_dead 之前判定。
    if "billing daily count exceeded" in lower or "daily count exceeded" in lower:
        return ERR_PLAN_LIMIT
    # Qoder 登录失效（业务码在 body、HTTP 可能仍是 200）：TOKEN_EXPIRE /
    # TOKEN_INVALID、token is not active / user not authenticated / login required。
    # 漏判会让凭证失效的账号不按登录失效处理（既不禁用也不换号），同样表现为
    # 「一直可用」。**只匹配明确的鉴权文案**，不用裸 "unauthorized"：流内错误帧
    # 一旦被误判成 session_dead 会硬禁用账号（需人工恢复），措辞需足够收敛。
    if ("token_expire" in lower or "token_invalid" in lower
            or "token is not active" in lower
            or "user not authenticated" in lower
            or "login required" in lower):
        return ERR_SESSION_DEAD
    # Qoder 队列限流（10605）可能以 HTTP 403 下发，必须在 403→session_dead 之前
    # 摘出：这是模型级排队，不是凭证失效，误判会硬禁用健康账号。
    if code == 10605 or "retryafterseconds" in lower or "resource_limit" in lower:
        return ERR_SOFT_RATE
    # WorkBuddy 11148 的文本兜底：报文变形（code 不是引号形式 / 被嵌套改写）时，
    # 上游的固定文案仍然稳定。措辞与上游一致，命中即按请求侧错误处理。
    if "tool calls and tool results do not match" in lower:
        return ERR_CLIENT
    # WorkBuddy 11140 的文本兜底：措辞只收实测到的限制用语（清单在共用层
    # `credit_parse.RESTRICTED_MARKERS`，额度/签到链路同源），不猜。
    # 必须在 403→session_dead 之前。
    if any(m in (body or "") or m in lower
           for m in _RESTRICTED_MARKERS):
        return ERR_RESTRICTED
    # AutoClaw 账号级封禁的文本兜底（封禁词表 = credit_parse.AUTOCLAW_BANNED_
    # MARKERS，上游 magpie BANNED_WORDS）：410004 报文变形时靠措辞识别。
    # **只在 autoclaw 平台生效**——词表是宽口径 contains（"banned"/"账号异常"
    # 等），对其它平台的 403 做全文匹配会误伤。与 11140 兜底一样必须在
    # 403→session_dead 之前（封禁不是登录失效，重登无用）。
    if platform in ("autoclaw", "autoclaw-intl") and (
            any(m in lower for m in _AUTOCLAW_BANNED_MARKERS)):
        return ERR_RESTRICTED
    if status in (401, 403):
        return ERR_SESSION_DEAD
    if status == 429:
        return ERR_SOFT_RATE
    # 402 Payment Required：额度/账单不足（Qoder 等可能用它表示积分耗尽），
    # 属账号侧失败 → 短冷却 + 额度复检。若漏判会落到下面的 ERR_CLIENT，
    # 于是「不换号、不冷却、不复检」，额度耗尽的账号就永远显示可用。
    if status == 402:
        return ERR_PLAN_LIMIT
    # 418：上游把自身 provider 故障/额度故障包成 418（见 qoder2api IsTransientUpstream）。
    # 但客户端参数/内容审核类问题也会用它，那种换号无意义 → ERR_CLIENT。
    # 先看 body 的客户端故障标记再决定。⚠️ 内容审核是**确定性拒绝**（重试无效），
    # 必须归 client，别当瞬时故障反复重试。
    if status == 418:
        if any(k in lower for k in (
                "invalid_parameter_error", "invalid_request_error",
                "authentication_error", "permission_error",
                "datainspectionfailed", "inappropriate content",
                "input text data may contain", "contentfilter",
                "sensitivecontent", "range of ")):
            return ERR_CLIENT
        return ERR_SERVER
    if status == 404:
        return ERR_NOT_FOUND
    if status >= 500:
        return ERR_SERVER
    if status >= 400:
        return ERR_CLIENT
    return ERR_NONE


def _state_of(e: dict, now: float, channel: str = CH_SOLO) -> dict:
    return {
        "channel": channel,
        "healthy": _healthy(e, now),
        "cooling": e["until"] > now,
        "cooldown_until": e["until"] or None,
        "reason": e["reason"],
        "disabled": e["disabled"],
        "in_flight": e["in_flight"],
    }


def _idle_state() -> dict:
    """无状态条目的账号：空闲可用（字段与 ``_merge_state`` 输出保持一致）。"""
    return {"healthy": True, "cooling": False, "cooldown_until": None,
            "reason": "", "disabled": False, "in_flight": 0,
            "cooling_channels": [], "usable_channels": [], "partial": False}

def _merge_state(states: list[dict]) -> dict:
    """合并多通道状态：disabled / 冷却取更严重者，冷却截止取最晚。

    另给出**按通道**的明细（``cooling_channels`` / ``usable_channels`` /
    ``partial``）：Trae 的 solo 与 work 是两套独立积分池与冷却，一侧冷却时
    另一侧仍能服务请求。只报「冷却中」会让用户以为账号整体不可用（余额明明
    还在），故单列「部分通道冷却」这个状态供前端区分文案。
    """
    current = {"healthy": True, "cooling": False, "cooldown_until": None,
               "reason": "", "disabled": False, "in_flight": 0,
               "cooling_channels": [], "usable_channels": [], "partial": False}
    for st in states:
        current["in_flight"] += st["in_flight"]
        if st["disabled"]:
            current["disabled"] = True
            current["reason"] = current["reason"] or st["reason"]
            continue        # 登录失效：两通道都不可用，不算「可服务通道」
        if st["cooling"]:
            current["cooling"] = True
            if (current["cooldown_until"] or 0) < (st["cooldown_until"] or 0):
                current["cooldown_until"] = st["cooldown_until"]
            current["reason"] = current["reason"] or st["reason"]
            current["cooling_channels"].append(st["channel"])
        else:
            current["usable_channels"].append(st["channel"])
    current["healthy"] = not current["disabled"] and not current["cooling"]
    if not current["cooling"]:
        current["cooldown_until"] = None
    # 部分通道冷却 = 有通道在冷却、但仍有通道可服务（仅 Trae 双池可能出现）
    current["partial"] = bool(current["cooling_channels"]
                              and current["usable_channels"])
    return current


def account_state(aid: str, now: float | None = None, platform: str = "") -> dict:
    """单个账号的反代运行态（树视图等使用）；无请求记录的账号返回默认空闲态。

    solo / work 两通道状态合并展示（disabled / 冷却取更严重者），并给出按通道
    的明细（``cooling_channels`` / ``usable_channels`` / ``partial``）。

    ``platform`` 用于确定**该账号实际有几个通道**：Trae 有 solo + work 两池，
    其余平台只有 solo。不传时按「已有状态条目的通道」推断（保守、与旧行为一致）；
    传了 ``trae`` 才会把**尚无状态条目**的 work 通道也算作「可服务」——调度器
    视缺失条目为健康（``_entry`` 懒建即空闲），状态展示必须同口径，否则会出现
    「只有一个池枯竭」却被报成整个账号不可用（用户报障的观感问题）。
    """
    now = now if now is not None else time.time()
    if platform:
        channels = _CHANNELS if platform == "trae" else (CH_SOLO,)
    else:
        channels = _CHANNELS
    with _lock:
        states = []
        for channel in channels:
            e = _store(channel).get(aid)
            if e is None:
                if not platform:
                    continue        # 平台未知：不对缺失通道表态
                e = _blank_entry()  # 缺失条目 = 空闲健康（与 _entry 懒建同口径）
            states.append(_state_of(e, now, channel))
        if not states:
            return _idle_state()
        return _merge_state(states)


def status(user_id: str) -> list[dict]:
    """该用户的账号池状态（供反代页展示）。"""
    now = time.time()
    out = []
    for a in db.list_accounts(user_id):
        if not a.get("proxy_enabled", 1):
            continue
        st = account_state(a["id"], now, a.get("platform") or "")
        st["healthy"] = st["healthy"] and bool(a["enabled"])
        out.append({
            "id": a["id"], "name": a["name"], "platform": a["platform"],
            "enabled": bool(a["enabled"]),
            **st,
            "remaining": _remaining(a),
            # 并发槽位展示：limit 为账号生效上限（账号级配置 > 插件默认，0=不限）
            "max_concurrency": _limit_of_account(a),
        })
    return out
