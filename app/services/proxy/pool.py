"""反代账号池：按平台选号 + 模型级冷却状态机 + 会话粘性。

- 候选账号来自 ``accounts`` 表（enabled=1 且 proxy_enabled=1）。
- 按额度剩余（quota_json）参与评分，但**额度快照不触发冷却**：额度可能是
  过期快照、或只对某个模型/套餐维度生效，不能用它代替真实调用结果。
- **冷却只有一条来源：真实调用失败**，且粒度是 ``(账号, 通道, 模型)``：
  - 某模型在账号 A 上失败 → 只冷却 A×该模型；A 的其它模型、其它账号的同
    模型都不受影响。
  - 权益不足 / 限流 / 上游 5xx / 请求侧 4xx：模型级冷却，连续失败按
    30s→60s→…→4min 递增（成功清零该模型的连击）。
  - ``ERR_CLIENT`` / ``ERR_NOT_FOUND``：仍按累计阈值/短冷却，但同样落在
    模型级条目上。
  - 401/403 → 账号登录失效（硬禁用，需重新授权），与模型无关。
  - 账号级风控（403 + 11140 等）→ 账号级 2h 冷却，等上游解封；重新授权无用。
- **冷却解除**：自然到期（``recheck_expired_cooldowns`` 只做内存清理）、
  页面「手动恢复」``reset(aid)``、平台全部冷却时的显式自动解冷却。反代请求
  成功、额度刷新都不会提前清冷却。
- 会话粘性（``X-Session-ID`` 等）优先复用同一账号；但该账号对当前模型冷却
  时会自动换号。
- **账号级「优先使用该账号」**（``accounts.use_first``，见 ``_prefer_first``）：
  勾选后该账号在所属平台内优先；勾选账号对**当前模型**全部不可用（停用 /
  不反代 / 冷却中 / 凭证失效）才回落到未勾选账号。额度快照不参与分层。

**Trae 双通道（solo / work）**：Trae 账号的积分分「通用」与「Work」两池，
互不通用。选号时按额度快照给账号定通道（``_channel_prefs``）：通用积分优先
走 solo，work 作为兜底；返回的账号 dict 上带 ``_channel`` 供 service 选择模块。
冷却状态同样按通道独立：solo 的失败不影响同账号 work 通道的调度（反之亦然）；
``reset(aid)`` / ``account_state(aid)`` 等对外接口默认合并两通道（手动恢复
一键清干净、状态展示给出模型级明细）。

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
# Trae CN 4011 + ``access_rejected``：2026-12-26 起它对所有账号回这个拒绝，
# 自家 App 照常可用（magpie 0.2.97，plugins#2998）。**不是限流**——等待、
# 重新登录、换号都不会好，是「请求不是自家 App 发的」这一层拒绝。与
# ERR_RESTRICTED 一样属「账号没坏但要等上游」，区别在它只影响该模型且
# 上游口径是 30 分钟（Retry-After 1800），不是账号级风控的 2h 封禁。
ERR_APP_REFUSED = "app_refused"
ERR_SESSION_DEAD = "session_dead"  # 登录失效（401/403、Trae 1001、WorkBuddy 12153）
ERR_NOT_FOUND = "not_found"        # 404
ERR_SERVER = "server"              # 5xx
ERR_CLIENT = "client"              # 其它 4xx
# 账号级风控限制（WorkBuddy 403 + code 11140「账号存在异常行为，已被限制使用」）。
# 与 ERR_SESSION_DEAD 必须分开：凭证没坏，重新授权/刷新 token 都救不了；也与
# ERR_SOFT_RATE 不同——它不是等几十秒就能恢复的限流，而是等上游解封。
ERR_RESTRICTED = "restricted"

SOFT_COOLDOWN = 60              # 模型级 404：短暂冷却，避免同一坏请求反复落到同一账号
# 模型侧失败（权益不足 / 限流 / 上游 5xx）的短冷却：**立即**让该模型退出调度，
# 而不是被并发请求反复选中；同一模型连续失败则翻倍递增（上限 FAIL_COOLDOWN_MAX），
# 避免它被每 30s 空打一次。
FAIL_COOLDOWN = 30
FAIL_COOLDOWN_MAX = 4 * 60
# Trae CN access_rejected 的冷却：上游 Retry-After 1800（magpie 0.2.97）。
# 30s 起翻倍上限 4 分钟的口径不适用——那是「可能马上好」的失败，这个是
# 「请求不是自家 App 发的」确定性拒绝，等 30 分钟才有意义，也免得 30s
# 一轮把同账号反复空打。
APP_REFUSED_COOLDOWN = 30 * 60
ERR_THRESHOLD = 3               # 请求侧错误（模型名/参数类 4xx）连续多少次才冷却该模型
ERR_COOLDOWN = 10 * 60
# 账号级风控限制（11140）的冷却时长：参考实现 wb_proxy.RESTRICTED_403_COOLDOWN
# 的 2h。取「等上游自动解除」的量级，而不是普通失败的 30s 重试节奏——风控期间
# 反复探测只会加重判定。解封后自愈（自然到期清理放行）。
RESTRICTED_COOLDOWN = 2 * 3600

# 失败原因文案：前端「冷却中：<reason>，约 X 后自动恢复」直接展示（见 app.js）
FAIL_REASONS = {
    ERR_PLAN_LIMIT: "权益不足（短冷却重试）",
    ERR_SOFT_RATE: "限流",
    # Trae CN access_rejected：上游自家 App 之外不发，不是限流（magpie 0.2.97）。
    ERR_APP_REFUSED: "Trae CN 应用外请求被拒（access_rejected，非限流；重新登录或换号无用）",
    ERR_SERVER: "上游 5xx",
    # 账号级风控：措辞要让人「别换号、别高频重试、去申诉」，否则用户会以为
    # 重新授权能解决，反复重试反而把同设备的其它账号一起送走。
    ERR_RESTRICTED: "上游风控限制（账号存在异常行为，请勿换号重试，等解封或申诉）",
}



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
_entries: dict[str, dict] = {}        # 账号级状态（默认通道 solo / WorkBuddy）
_work_entries: dict[str, dict] = {}   # 账号级状态（Trae Work 通道）
# 模型级冷却状态：channel -> (账号id, 模型名) -> 条目。
# 只有**真实调用失败**才会写入；额度快照为 0 不再直接冻结任何账号。
_model_entries: dict[str, dict[tuple[str, str], dict]] = {
    CH_SOLO: {}, CH_WORK: {},
}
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
            "fail_streak": 0}


def _entry(aid: str, channel: str = CH_SOLO) -> dict:
    """取（或建）某账号在某通道的**账号级**状态条目。

    账号级条目只承载登录失效、账号级风控与并发/统计；模型级冷却另存
    ``_model_entries``，见 ``_model_entry``。
    """
    store = _store(channel)
    e = store.get(aid)
    if e is None:
        e = _blank_entry()
        store[aid] = e
    return e


def _model_store(channel: str) -> dict[tuple[str, str], dict]:
    return _model_entries[CH_WORK if channel == CH_WORK else CH_SOLO]


def _blank_model_entry() -> dict:
    """一条「该账号该模型未冷却」的状态条目。"""
    return {"until": 0.0, "reason": "", "kind": "",
            "fail_streak": 0, "err_count": 0}


def _model_entry(aid: str, channel: str, model: str) -> dict:
    """取（或建）某账号某通道某模型的冷却条目。

    ``model`` 为空表示调用方没有模型上下文（如底层鉴权失败）；这类失败按
    「账号级」处理，避免冷却信息丢失。
    """
    key = (aid, str(model or "").strip())
    store = _model_store(channel)
    e = store.get(key)
    if e is None:
        e = _blank_model_entry()
        store[key] = e
    return e


def _model_cooling(aid: str, channel: str, model: str,
                   now: float) -> dict | None:
    """该 (账号, 通道, 模型) 是否在冷却中；是则返回条目（须持锁）。"""
    if not model:
        return None
    e = _model_store(channel).get((aid, str(model).strip()))
    if e is not None and e["until"] > now:
        return e
    return None


def _is_restricted_entry(e: dict) -> bool:
    """该账号级状态条目是否处于账号级风控冷却（``ERR_RESTRICTED``）。"""
    return bool(e) and e.get("kind") == ERR_RESTRICTED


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


def _platform_all_cooling(candidates: list[dict], now: float,
                          model: str = "") -> bool:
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
        if _app_refused_locked(a["id"]):
            continue
        if _resolve_channel(a, now, model=model) is not None:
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


def _app_refused_locked(aid: str) -> bool:
    """该账号是否处在 ``ERR_APP_REFUSED``（Trae CN access_rejected）冷却中。

    与 ``_restricted_locked`` 同样是「等也无用、别自动解除」的一类：自动解
    冷却只会在下一个请求立刻再挨一次同样的确定性拒绝（magpie 0.2.97）。
    """
    for channel in _CHANNELS:
        if any(k[0] == aid and e.get("kind") == ERR_APP_REFUSED
               for k, e in _model_store(channel).items()):
            return True
        e = _store(channel).get(aid)
        if e is not None and e.get("kind") == ERR_APP_REFUSED:
            return True
    return False


def maybe_clear_platform_cooldowns(platform: str, user_id: str,
                                   model: str = "") -> list[str]:
    """该平台冷却消除模式**非关闭**、且账号**全部冷却**时，解冷却。

    触发点放在「账号刚被打冷却」之后（``note_error``），即在冷却发生的那一刻
    就判断，而不是等请求进来发现选不出号——这样下一个请求到来时平台已恢复
    可用，不会先失败一次。

    触发条件与模式无关：参与反代的账号（含登录失效排除后的口径，见
    ``_platform_all_cooling``）**全部**不可用才动作；**清除范围**按模式分流：

    - ``any``（无差别消除）：候选账号全部解除（含额度快照为 0 的）。
    - ``balance``（有余额消除）：**逐账号**判定，只解除快照**确凿有余额**
      （任一通道余额 > 0）的账号；余额为 0、无快照/查不到额度的保持冷却。
      这是管理员显式选择的恢复口径，不会反过来触发冷却。

    清除动作本身：只清**冷却**（账号级 + 模型级），**不动 ``disabled``**
    （登录失效是凭证问题，清了也不可用，还会掩盖真实故障）。disabled 与
    账号级风控（``ERR_RESTRICTED``）账号**始终不参与清除**——它们的正确恢复
    方式是重新授权/等上游解封，自动解冷却只会让它们继续挨打。

    ⚠️ 同样不参与清除的还有 ``ERR_APP_REFUSED``（Trae CN access_rejected）：
    那是「请求不是自家 App 发的」确定性拒绝（magpie 0.2.97），自愈靠的不是
    时间而是换平台；清了冷却只会让同账号立刻再打一发，把 30 分钟冷却变成
    「每请求一发」的空转（trae 的消除模式是 balance，恰好会触发）。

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
        if not candidates or not _platform_all_cooling(candidates, now, model):
            return []
        # 只清真正「可被冷却消除恢复」的账号：disabled / 风控不属于冷却问题；
        # access_rejected 是确定性拒绝，清了只会立刻再挨一发（见 docstring）。
        eligible = [a for a in candidates
                    if not _disabled_locked(a["id"])
                    and not _restricted_locked(a["id"])
                    and not _app_refused_locked(a["id"])]
        if mode == runtime_settings.COOLDOWN_MODE_BALANCE:
            eligible = [a for a in eligible if _has_balance(a)]
        if not eligible:
            return []
        cleared: list[str] = []
        for a in eligible:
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
            # 模型级冷却一并清除：这是「整平台恢复可用」的显式动作。
            for channel in _CHANNELS:
                store = _model_store(channel)
                for key in [k for k in store if k[0] == a["id"]]:
                    store.pop(key, None)
                    touched = True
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
                     skip_full: bool = False, model: str = "") -> str | None:
    """账号当前该走哪个通道；全部不可用返回 None（须在持锁上下文中调用）。

    ``exclude`` 可含 ``(账号id, 通道)`` 对（本次请求已尝试过的组合）；
    ``prefer``（如请求显式指定 Work 模型）只调整候选通道的优先级。
    ``skip_full``：跳过并发槽位已满（``max_concurrency`` 声明上限）的通道——
    选号主链路开着它，让「本账号满载」自动溢到其它账号/平台；忽略满载的
    口径（``ignore_cooldown``）留给模型清单拉取等不吃额度的旁路。

    健康判据分两层：账号级（登录失效 / 风控）与**模型级**（该模型真实调用
    失败后的冷却）。``ignore_cooldown`` 仍排除登录失效与风控，但忽略模型级
    冷却（拉模型清单不是一次模型调用）。
    """
    prefs = _channel_prefs(account)
    if prefer and prefer in prefs:
        prefs = [prefer] + [c for c in prefs if c != prefer]
    for channel in prefs:
        if exclude and (account["id"], channel) in exclude:
            continue
        e = _entry(account["id"], channel)
        if e["disabled"]:
            continue
        if _is_restricted_entry(e):
            continue
        if not ignore_cooldown:
            if not _healthy(e, now):
                continue
            if _model_cooling(account["id"], channel, model, now) is not None:
                continue
        if skip_full and _at_concurrency_limit(account, channel):
            continue
        return channel
    return None


def _at_concurrency_limit(account: dict, channel: str) -> bool:
    """账号在该通道上的在途请求数是否已达生效上限（须持锁；0 = 不限）。

    上限 = 生效值（账号级配置优先，否则插件 spec 声明），被忙码收窄
    （``_narrow_limit_locked``）下调后取小者。
    """
    now = time.time()
    limit = _narrow_limit_locked(account["id"], channel,
                                 _limit_of_account(account), now)
    if limit <= 0:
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


def _account_ready_locked(account: dict, now: float,
                          model: str = "") -> bool:
    """账号是否至少有一个通道当前可被选中（须在持锁上下文中调用）。

    这里只做只读判断，不使用 ``_entry`` 懒建状态：平台可用性检查会在每个
    聚合请求和管理页加载时调用，不能为了探测把“从未使用”写成一条状态记录。

    **并发满载与额度快照都不算不可用**：满载只是槽位被其它请求暂时占着；
    额度快照可能是过期/模型维度的。聚合路由的平台剔除只看登录失效、风控
    与**本次模型**的真实失败冷却，满载由 ``platforms_overloaded`` 单独表达。
    """
    aid = account["id"]
    if _disabled_locked(aid) or _restricted_locked(aid):
        return False
    for channel in _channel_prefs(account):
        if model and _model_cooling(aid, channel, model, now) is not None:
            continue
        e = _store(channel).get(aid)
        if e is not None and not _healthy(e, now):
            continue
        return True
    return False


def _platform_reason_locked(candidates: list[dict], now: float,
                            model: str = "") -> str:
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
        aid = account["id"]
        if _disabled_locked(aid):
            disabled = True
        if _restricted_locked(aid):
            kinds.add(ERR_RESTRICTED)
        for channel in _channel_prefs(account):
            e = _store(channel).get(aid)
            if e is not None:
                if e["until"] > now:
                    cooling = True
                if e.get("kind"):
                    kinds.add(e["kind"])
            if model:
                me = _model_cooling(aid, channel, model, now)
                if me is not None:
                    cooling = True
                    if me.get("kind"):
                        kinds.add(me["kind"])
    if ERR_RESTRICTED in kinds:
        return "平台账号被上游风控限制，等待解封或申诉"
    if ERR_PLAN_LIMIT in kinds:
        return "平台账号在该模型上额度/权益不足"
    if ERR_APP_REFUSED in kinds:
        return ("Trae CN 对非官方 App 的请求回 access_rejected（不是限流，"
                "等待/重新登录/换号都无用，请改用其它平台的模型）")
    if ERR_SOFT_RATE in kinds:
        return "平台账号在该模型上触发限流"
    if disabled:
        return "平台账号登录已失效，请重新授权"
    if ERR_SERVER in kinds:
        return "平台账号均处于上游故障冷却中"
    if cooling:
        return "平台账号均在冷却中"
    return "平台账号均不可用"


def _platform_availability_locked(platform: str, accounts: list[dict],
                                  now: float, model: str = "") -> dict:
    """构造单个平台的可用性快照（须在持锁上下文中调用）。"""
    if platform in VIRTUAL_ACCOUNTS:
        template = VIRTUAL_ACCOUNTS[platform]
        e = _entries.get(template["id"])
        me = (_model_cooling(template["id"], CH_SOLO, model, now)
              if model else None)
        ready = (e is None or _healthy(e, now)) and me is None
        # 并发满载不算不可用（与真实账号同口径）：满载只是暂态，平台仍参与
        # 聚合路由，由 platforms_overloaded 决定尝试顺序。
        reason = "" if ready else (
            FAIL_REASONS.get((me or e or {}).get("kind") or "")
            or "上游通道冷却或不可用")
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
    ready_accounts = [a for a in candidates
                      if _account_ready_locked(a, now, model)]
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
    cooldown_until = None
    for account in candidates:
        aid = account["id"]
        for channel in _channel_prefs(account):
            e = _store(channel).get(aid)
            if e is not None and e["until"] > now:
                cooldown_until = max(cooldown_until or 0.0, e["until"])
            me = _model_cooling(aid, channel, model, now) if model else None
            if me is not None:
                cooldown_until = max(cooldown_until or 0.0, me["until"])
    return {
        "platform": platform,
        "state": PLATFORM_CIRCUIT_OPEN,
        "reason": _platform_reason_locked(candidates, now, model),
        "accounts": len(candidates),
        "ready_accounts": 0,
        "cooldown_until": cooldown_until,
    }


def platform_availability_map(user_id: str, platforms,
                              model: str = "") -> dict[str, dict]:
    """一次读取账号表，返回若干平台的**只读**可用性快照。

    聚合路由在尝试成员前用它整平台跳过熔断成员；管理页用同一快照展示
    「熔断中」。判定口径与 ``pick`` 一致：至少一个候选账号有一个未登录失效、
    未风控的通道才算平台可用。**并发满载不算不可用**（由
    ``platforms_overloaded`` 单独表达）；传了 ``model`` 时还要求该模型未在
    真实调用失败后的冷却中。完全没有账号的平台不判熔断（由原链路给「无可用
    账号」），但「有账号却全部停用 / 未参与反代」属于确定性不可用，判熔断，
    避免每轮空跑。
    """
    wanted = {str(p).strip() for p in (platforms or ()) if str(p).strip()}
    if not user_id or not wanted:
        return {}
    accounts = db.list_accounts(user_id)
    now = time.time()
    with _lock:
        return {platform: _platform_availability_locked(platform, accounts, now,
                                                    model)
                for platform in sorted(wanted)}


def member_availability_map(user_id: str, members) -> dict[str, dict]:
    """按入口成员返回「平台 + 该成员模型」维度的可用性快照（key = member_id）。

    与 ``platform_availability_map`` 的区别：同一平台可能配置多个模型，某模型
    在所有账号上都进入冷却时，只跳过使用该模型的成员；同平台其它模型的成员
    仍然可用。聚合路由排序/门禁与管理页成员徽章共用这条口径。
    """
    targets: dict[str, tuple[str, str]] = {}
    for m in members or ():
        mid = str(m.get("id") or "").strip()
        platform = str(m.get("platform") or "").strip()
        if not mid or not platform:
            continue
        targets[mid] = (platform, str(m.get("model") or "").strip())
    if not user_id or not targets:
        return {}
    accounts = db.list_accounts(user_id)
    now = time.time()
    with _lock:
        cache: dict[tuple[str, str], dict] = {}
        out: dict[str, dict] = {}
        for mid, (platform, model) in targets.items():
            key = (platform, model)
            snap = cache.get(key)
            if snap is None:
                snap = _platform_availability_locked(platform, accounts, now,
                                                     model)
                cache[key] = snap
            item = dict(snap)
            item["model"] = model
            out[mid] = item
        return out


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
    spec 声明。登录失效 / 账号级风控的账号跳过（它们不会被选中，等不来空位）；
    模型级冷却不影响并发满载口径——账号在其它模型上仍会占用槽位。无账号平台
    （虚拟账号）按平台级在途数判定。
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
        if _disabled_locked(a["id"]) or _restricted_locked(a["id"]):
            continue
        saw = True
        for channel in _channel_prefs(a):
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


def _prefer_first(all_accounts: list[dict], cands: list[dict]) -> list[dict]:
    """账号级「优先使用该账号」硬分层：返回本轮真正参与评分的候选集。

    语义（按平台独立，且是**账号级**而非平台级）：

    1. 该平台**没有任何**账号勾选 ``use_first`` → 原样返回；
    2. 有勾选 → 只保留勾选账号；勾选账号全部不可用（已在**本次模型**的冷却 /
       停用 / 不反代 / 凭证失效）才回落到其它账号；
    3. 勾选账号恢复可用后，下一次选号自动切回。

    分层是**硬过滤**而不是评分加分：评分里的额度占比会让高额度普通账号压过
    优先账号，「先把勾选账号用完」就失效了。

    ``all_accounts`` 用**未过滤**的参与账号（``_candidates`` 结果），这样「勾选
    账号正在冷却」也算「该平台配置了优先级」，从而仍按两层语义回落。

    额度快照不参与分层：模型级冷却已经来自真实调用失败，快照 0 不再提前
    排除账号（快照可能是过期或模型维度的）。
    """
    if not any(a.get("use_first") for a in all_accounts):
        return cands
    preferred = [a for a in cands if a.get("use_first")]
    return preferred or cands


def _virtual_pick(platform: str, user_id: str, exclude: set,
                  ignore_cooldown: bool, model: str = "") -> dict | None:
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
        if e["disabled"] or _is_restricted_entry(e):
            return None
        if not ignore_cooldown:
            if not _healthy(e, now):
                return None
            if _model_cooling(tmpl["id"], CH_SOLO, model, now) is not None:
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
         prefer_channel: str = "", model: str = "") -> dict | None:
    """从**该用户**的可用账号里选一个。exclude 为本次已尝试过的账号 id 或
    ``(账号id, 通道)`` 对。返回账号 dict 上带 ``_channel`` 供 service 选择模块。

    Trae 双通道：候选账号按额度快照决定通道（见 ``_channel_prefs``）；同一个
    账号的两个通道可分别尝试（solo 失败换号重试时，仍可再试它的 work 通道）。

    **并发槽位**：spec 声明 ``max_concurrency``（>0）的平台按 (账号, 通道) 的
    全局在途数调度——满载账号本轮跳过，其余账号有空位则自动溢过去；所有账号
    都满载时**回落为选一个满载账号**（不返回 None：上游没有硬性 429 时多打
    一路只是慢一点，返回 None 会把平台判成熔断、请求直接失败）。回落账号带
    ``_overloaded=True`` 标注供调用方观察。

    ``ignore_cooldown=True`` 供模型列表拉取使用：拉清单不是一次模型调用，
    忽略模型级冷却；登录失效（disabled）与账号级风控仍会被排除。
    """
    if not user_id:
        return None
    exclude = exclude or set()
    if platform in VIRTUAL_ACCOUNTS:
        # 无账号平台：不查库，直接返回虚拟账号（仍尊重 exclude/冷却/并发满载）
        return _virtual_pick(platform, user_id, exclude, ignore_cooldown,
                             model)
    now = time.time()
    with _lock:
        all_accounts = _candidates(platform, user_id)
        cands = []
        for a in all_accounts:
            if a["id"] in exclude:
                continue
            if ignore_cooldown and (_disabled_locked(a["id"])
                                    or _restricted_locked(a["id"])):
                continue
            channel = _resolve_channel(a, now, ignore_cooldown=ignore_cooldown,
                                       prefer=prefer_channel, exclude=exclude,
                                       skip_full=not ignore_cooldown,
                                       model=model)
            if channel is None:
                continue
            a["_channel"] = channel
            cands.append(a)
        # 账号级「优先使用该账号」：只在勾选账号里挑，全不可用才回落（见 _prefer_first）。
        # 放在粘性之前——优先账号可用时，已绑定普通账号的会话也要改绑过去，
        # 否则「先用完勾选账号」会被既有粘性绕过。
        cands = _prefer_first(all_accounts, cands)
        if not cands:
            # 并发维度全部满载 → 回落选一个满载账号（软上限，见 docstring）。
            # 登录失效 / 风控 / 本模型冷却中的账号不参与回落。
            fallback = []
            for a in all_accounts:
                if a["id"] in exclude or _disabled_locked(a["id"]):
                    continue
                channel = _resolve_channel(a, now, prefer=prefer_channel,
                                           exclude=exclude, skip_full=False,
                                           model=model)
                if channel is not None:
                    a["_channel"] = channel
                    fallback.append(a)
            preferred = _prefer_first(all_accounts, fallback)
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


def note_success(aid: str, channel: str = CH_SOLO, model: str = "") -> None:
    """记一次成功：只清失败连击与请求侧错误计数（统计/选号评分用）。

    **不清冷却**：模型级冷却只可自然到期、手动 ``reset``（或平台全部冷却的
    显式自动解冷却）解除。一次成功不代表上游已经完全恢复，尤其不能把
    **其它模型**的失败冷却顺手清掉。

    忙码收窄也不因成功提前解除（见下）。
    """
    with _lock:
        e = _entry(aid, channel)
        e["success"] += 1
        e["err_count"] = 0
        e["fail_streak"] = 0
        if model:
            me = _model_entry(aid, channel, model)
            me["err_count"] = 0
            me["fail_streak"] = 0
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
    「上游按日/按模型限额」这类账号级快照查不出的失败，避免同一个模型被
    每 30s 空打一次。该模型任一次成功即清零（``note_success``）。
    """
    if streak <= 1:
        return FAIL_COOLDOWN
    return float(min(FAIL_COOLDOWN * (2 ** (streak - 1)), FAIL_COOLDOWN_MAX))


def recheck_expired_cooldowns() -> int:
    """清掉自然到期的冷却痕迹（不再刷新额度、不因快照 0 回溯冻结）。

    冷却只来自真实调用失败，且是**模型级**：``until`` 到期即恢复。这里由
    调度线程周期性调用，只做内存清理，返回清理的条目数（供日志）。
    """
    now = time.time()
    removed = 0
    with _lock:
        for channel in _CHANNELS:
            store = _model_store(channel)
            for key, e in list(store.items()):
                if e["until"] and e["until"] <= now:
                    store.pop(key, None)
                    removed += 1
            for e in _store(channel).values():
                if e["kind"] and e["until"] and e["until"] <= now:
                    e["until"] = 0.0
                    e["reason"] = ""
                    e["kind"] = ""
                    e["fail_streak"] = 0
                    removed += 1
    return removed


def note_error(aid: str, kind: str, channel: str = CH_SOLO,
               platform: str = "", user_id: str = "",
               model: str = "") -> None:
    """按错误类别更新冷却状态（**模型级**，账号级仅承载登录失效/风控）。

    只有**真实调用失败**才会调用这里；额度快照（``quota_json``）不再直接
    冻结账号——额度是账号/模型/套餐多维度的，不能用一份账号级快照代替真实
    调用结果。冷却键是 ``(账号, 通道, 模型)``，某模型失败不封锁同账号的其它
    模型，也不封锁其它账号的同模型。

    ``ERR_NONE``（未知业务码/无状态信息）不计入：多半是请求本身的问题，
    不该让账号背锅被冷却。

    - **模型侧失败**（权益不足 / 限流 / 上游 5xx / 请求侧 4xx）：写入该模型
      的冷却条目，串行失败按 30s→60s→… 递增；``ERR_CLIENT``/``ERR_NOT_FOUND``
      仍沿用累计阈值/短冷却（换号无用，但同一模型不应被反复空打）。
    - **登录失效**（``ERR_SESSION_DEAD``）与通道、模型无关：账号级硬禁用。
    - **账号级风控**（``ERR_RESTRICTED``）：账号级 2h 冷却，等上游解封；
      它不是「某个模型坏了」，重新授权也救不了。
    - ``model`` 为空表示调用方没有模型上下文（如底层鉴权失败），此时退回
      账号级短冷却，避免失败信息丢失；正常的对话/向量请求都必须传模型名。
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
    model = str(model or "").strip()
    if kind == ERR_RESTRICTED:
        # 账号级风控：固定 2h 冷却，等上游解封；不判登录失效，也不做额度复检。
        with _lock:
            for ch in _CHANNELS:
                e = _entry(aid, ch)
                e["err"] += 1
                e["kind"] = kind
                e["until"] = max(e["until"], now + RESTRICTED_COOLDOWN)
                e["reason"] = FAIL_REASONS[kind]
                e["fail_streak"] = 0
        cooled = True
    elif kind in FAIL_REASONS:
        # 账号侧失败：只冷却该模型
        with _lock:
            _entry(aid, channel)["err"] += 1
            e = _model_entry(aid, channel, model) if model \
                else _entry(aid, channel)
            e["kind"] = kind
            if e["until"] > now:
                return              # 该模型已在冷却：不重置、不递增
            e["fail_streak"] += 1
            # access_rejected 是确定性拒绝，固定 30 分钟（上游 Retry-After
            # 1800），不按 30s 翻倍递增空打（magpie 0.2.97）。
            wait = (APP_REFUSED_COOLDOWN if kind == ERR_APP_REFUSED
                    else _fail_cooldown(e["fail_streak"]))
            e["until"] = now + wait
            e["reason"] = FAIL_REASONS[kind]
        cooled = True
    else:
        with _lock:
            _entry(aid, channel)["err"] += 1
            e = _model_entry(aid, channel, model) if model \
                else _entry(aid, channel)
            e["kind"] = kind
            if kind == ERR_NOT_FOUND:
                # max：请求侧短冷却不能把已有的失败长冷却缩短
                e["until"] = max(e["until"], now + SOFT_COOLDOWN)
                e["reason"] = "资源不存在"
                cooled = True
            else:
                # 其它请求侧错误（4xx）累计到阈值才冷却
                e["err_count"] += 1
                if e["err_count"] >= ERR_THRESHOLD:
                    e["until"] = max(e["until"], now + ERR_COOLDOWN)
                    e["reason"] = "连续错误"
                    e["err_count"] = 0
                    cooled = True
    # 本次确实造成了冷却 → 判断该平台是否已「全部冷却」，是则整体解冷却
    if cooled:
        _maybe_clear_and_log(platform, user_id, model)


def _maybe_clear_and_log(platform: str, user_id: str,
                         model: str = "") -> None:
    """执行「平台全部冷却即自动解冷却」并记一行日志（供面板/排障看到确实发生过）。"""
    if not platform or not user_id:
        return
    cleared = maybe_clear_platform_cooldowns(platform, user_id, model)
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
        # 模型级冷却一并清除（任何模型都要恢复）
        for channel in _CHANNELS:
            store = _model_store(channel)
            for key in [k for k in store if k[0] == aid]:
                found = True
                abnormal = True
                store.pop(key, None)
        # 忙码收窄一并清除（两通道）：手动恢复的语义是「回到出厂可用态」
        narrowed = [k for k in _narrow if k[0] == aid]
        for k in narrowed:
            _narrow.pop(k, None)
        return found and abnormal


def blocking_reason(platform: str, user_id: str,
                    exclude: set | None = None, model: str = "") -> str:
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
            aid = VIRTUAL_ACCOUNTS[platform]["id"]
            e = _entries.get(aid) or {}
            me = _model_store(CH_SOLO).get((aid, str(model or "").strip())) \
                if model else None
            kind = (me or {}).get("kind") or e.get("kind") or ""
            # 按 kind 判定（与下方真实账号分支同语义）：连续错误等其它冷却
            # 返回 ERR_NONE → 调用方给通用 502，不要一律误报成限流 429。
            if kind == ERR_RESTRICTED:
                return ERR_RESTRICTED
            if kind == ERR_PLAN_LIMIT:
                return ERR_PLAN_LIMIT
            if kind == ERR_APP_REFUSED:
                return ERR_APP_REFUSED
            if kind == ERR_SOFT_RATE:
                return ERR_SOFT_RATE
            if e.get("disabled"):
                return ERR_SESSION_DEAD
            return ERR_NONE if kind else ""
    with _lock:
        cands = [a for a in _candidates(platform, user_id) if a["id"] not in exclude]
        if not cands:
            return ""
        kinds = set()
        any_disabled = False
        for a in cands:
            aid = a["id"]
            if _disabled_locked(aid):
                any_disabled = True
            if _restricted_locked(aid):
                kinds.add(ERR_RESTRICTED)
            for channel in _CHANNELS:
                e = _store(channel).get(aid)
                if e is not None and e.get("kind"):
                    kinds.add(e["kind"])
                if model:
                    me = _model_cooling(aid, channel, model, time.time())
                    if me is not None and me.get("kind"):
                        kinds.add(me["kind"])
        if ERR_RESTRICTED in kinds:
            return ERR_RESTRICTED
        if ERR_PLAN_LIMIT in kinds:
            return ERR_PLAN_LIMIT
        if ERR_APP_REFUSED in kinds:
            return ERR_APP_REFUSED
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
        # Trae 4011：默认是限流，但文案带 access_rejected 时**不是**限流
        # （magpie 0.2.97，plugins#2998）——那是 Trae CN 对「非自家 App 请求」
        # 的确定性拒绝，等待/重登/换号都无用。必须在 4011→soft_rate 之前摘出。
        if code == 4011 and "access_rejected" in lower:
            return ERR_APP_REFUSED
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
        # （请求侧错误按 note_error 的 ERR_CLIENT 分支累计到阈值才冷却该模型，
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
    # 属账号侧失败 → 该模型短冷却。若漏判会落到下面的 ERR_CLIENT，
    # 于是「不换号、要累计 3 次才冷却该模型」，额度耗尽的账号会被反复空打。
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
            "cooling_channels": [], "usable_channels": [], "partial": False,
            "cooling_models": []}


def _model_state_rows(aid: str, channels, now: float) -> list[dict]:
    """该账号当前仍在冷却的模型条目（展示用；须持锁）。"""
    rows = []
    for channel in channels:
        for (owner, model), e in _model_store(channel).items():
            if owner != aid or not e["until"] or e["until"] <= now:
                continue
            rows.append({
                "model": model or "(未标注模型)",
                "channel": channel,
                "cooldown_until": e["until"],
                "reason": e["reason"],
                "kind": e["kind"],
            })
    return rows

def _merge_state(states: list[dict]) -> dict:
    """合并多通道状态：disabled / 冷却取更严重者，冷却截止取最晚。

    另给出**按通道**的明细（``cooling_channels`` / ``usable_channels`` /
    ``partial``）：Trae 的 solo 与 work 是两套独立积分池与冷却，一侧冷却时
    另一侧仍能服务请求。只报「冷却中」会让用户以为账号整体不可用（余额明明
    还在），故单列「部分通道冷却」这个状态供前端区分文案。
    """
    current = {"healthy": True, "cooling": False, "cooldown_until": None,
               "reason": "", "disabled": False, "in_flight": 0,
               "cooling_channels": [], "usable_channels": [], "partial": False,
               "cooling_models": []}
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
        merged = _merge_state(states)
        models = _model_state_rows(aid, channels, now)
        if models:
            merged["cooling_models"] = sorted({m["model"] for m in models})
            merged["cooldown_until"] = max(
                merged["cooldown_until"] or 0.0,
                max(m["cooldown_until"] for m in models))
            merged["cooling"] = True
            merged["reason"] = merged["reason"] or models[0]["reason"]
            channels_cooling = {m["channel"] for m in models}
            merged["cooling_channels"] = list(dict.fromkeys(
                [*merged["cooling_channels"], *channels_cooling]))
            # 模型级冷却只封锁该模型；账号对其它模型仍可服务。但若账号已被
            # 登录失效/风控/账号级冷却封住所有通道，模型明细不能把它洗成部分可用。
            partially_usable = bool(merged["usable_channels"])
            merged["partial"] = not merged["disabled"] and partially_usable
            merged["healthy"] = not merged["disabled"] and partially_usable
        return merged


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
