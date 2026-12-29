"""额度（积分）响应解析。

统一把 WorkBuddy / Trae 各平台的额度接口响应解析成同一结构，供前端可视化：

    {
      "ok": bool,
      "expired": bool,               # token 失效（不伪造 0）
      "unlimited": bool,             # 企业不限量
      "remaining": float,            # 剩余总量
      "capacity": float,             # 总额（可为 0 表示未知）
      "used": float,                 # 已用（可为 0 表示未知）
      "general": float | None,       # Trae：通用积分
      "work": float | None,          # Trae：Work 积分
      "general_parsed": bool|None,   # Trae：本次响应里是否有「通用积分」额度包
      "work_parsed": bool|None,      # Trae：本次响应里是否有「Work 积分」额度包
      "segments": [ {remaining,total,expires_at,source,kind,package_code} ],
      "membership_expire": float|None,
      "membership_next_billing": float|None,
      "reset_at": float|None,        # 企业周期重置时间
      "quota_parsed": bool,          # 额度结构是否成功解析（见 _base_result）
      "error": str
    }

`expires_at` / `reset_at` / `membership_*` 统一为 **Unix 秒**（float），None 表示长期有效/未知。

解析全部采用「字段候选 + 宽容下钻」，官方字段漂移或响应包裹层级变化时降级而非崩溃。
参考：WorkDaddy scripts/credit-segments.js、TraeWorkAssistant accounts.rs。
"""
import time

# ---------------------------------------------------------------------------
# 通用：宽容下钻
# ---------------------------------------------------------------------------
_ENVELOPE_KEYS = ("data", "result", "resp", "response", "info")
_DIG_MAX_DEPTH = 8


def dig(obj, keys, depth: int = 0):
    """沿对象/数组递归查找首个命中的键（兼容 data/result 等包裹层级）。"""
    if depth > _DIG_MAX_DEPTH:
        return None
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] is not None:
                return obj[k]
        for child in obj.values():
            hit = dig(child, keys, depth + 1)
            if hit is not None:
                return hit
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            hit = dig(item, keys, depth + 1)
            if hit is not None:
                return hit
    return None


def _num(value):
    """把值安全转 float；不可转返回 None。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def _first_num(obj, fields):
    for f in fields:
        n = _num(obj.get(f) if isinstance(obj, dict) else None)
        if n is not None:
            return n
    return None


def parse_ts(value):
    """解析时间戳为 Unix 秒。

    支持：秒/毫秒数字或数字字符串、``YYYY-MM-DD HH:mm:ss`` / ISO-8601 字符串。
    返回 float（秒）或 None。
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = float(value)
    else:
        s = str(value).strip()
        if not s:
            return None
        # 纯数字（可能是秒或毫秒）
        try:
            n = float(s)
        except ValueError:
            # 日期字符串
            s2 = s.replace("/", "-")
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                        "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    return time.mktime(time.strptime(s2[:len(fmt) + 4].strip(), fmt))
                except (ValueError, OverflowError):
                    continue
            # 末位尝试 ISO（带毫秒/时区）
            try:
                from datetime import datetime
                return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError):
                return None
    if n != n:
        return None
    # 毫秒（~1.7e12）与秒（~1.7e9）区分
    return n / 1000.0 if abs(n) > 1e11 else n


def _r2(v):
    """保留 2 位小数；-0 归一为 0.0。"""
    r = round(float(v or 0) * 100) / 100
    return 0.0 if r == 0 else r


def _base_result(**kw) -> dict:
    out = {
        "ok": True, "expired": False, "unlimited": False,
        "remaining": 0.0, "capacity": 0.0, "used": 0.0,
        "general": None, "work": None,
        # Trae 双积分池的「结构证据」：本次响应里是否真的下发了该池的额度包。
        # None = 非 Trae / 旧结果（不表态，由调用方保守处理）。
        # 为什么必须有：不带 credits_limit 的包会被跳过，于是「Work 池没有包」
        # 与「Work 池有包但已用尽」算出来都是 work=0，靠数值无法区分。而
        # Trae 免费账号本来就只有通用积分包、**从不下发 Work 池**——若把
        # work=0 当成「该通道确凿耗尽」，每次额度刷新都会把 work 通道冻 6h，
        # 界面就显示「权益不足（额度已用尽）」但余额明明还有（用户报障根因）。
        "general_parsed": None, "work_parsed": None,
        "segments": [],
        "membership_expire": None, "membership_next_billing": None,
        "reset_at": None, "error": "",
        # 额度结构是否**成功解析**（默认 False）。用于区分「上游正常回空额度」
        # 与「字段漂移/解析降级」——两者 remaining 都是 0，但前者是确凿的 0 额度，
        # 后者是「查不到」。反代侧据此判断能否按 0 额度冻结账号（见
        # pool._has_quota_evidence）；只有 ZCode 目前会置位。
        "quota_parsed": False,
    }
    out.update(kw)
    return out


def error_result(msg: str, expired: bool = False) -> dict:
    return _base_result(ok=False, expired=expired, error=str(msg))


# ---------------------------------------------------------------------------
# WorkBuddy（CodeBuddy 国内版）
# ---------------------------------------------------------------------------
# 官方字段名历史上多次漂移，按优先级探测。
_REMAINING_FIELDS = (
    "SlicePeriodCapacityRemainPrecise", "SlicePeriodCapacityRemain",
    "CycleCapacityRemainPrecise", "CycleCapacityRemain",
    "CapacityRemainPrecise", "CapacityRemain",
    "RemainPrecise", "Remain", "Remaining", "Balance",
)
_TOTAL_FIELDS = (
    "SlicePeriodCapacitySizePrecise", "SlicePeriodCapacitySize",
    "CycleCapacitySizePrecise", "CycleCapacitySize",
    "CycleCapacityPrecise", "CycleCapacity",
    "CapacityPrecise", "Capacity",
    "TotalCapacityPrecise", "TotalCapacity",
    "PackageCapacity", "Quota", "Amount",
)
_EXPIRY_FIELDS = (
    "DeductionEndTime", "ExpiredTime", "SlicePeriodEndTime", "PackageEndTime",
    "EndTime", "CycleEndTime", "ExpireTime", "ExpirationTime",
    "ValidEndTime", "ValidPeriodEndTime", "EndAt", "ExpireAt",
)
_LABEL_FIELDS = (
    "PackageName", "PackageTypeName", "AccountName", "ProductName",
    "Name", "RuleName", "Description",
)

# 求和时优先「周期剩余」：月度包用完时 CapacityRemainPrecise 仍显示满额。
_SUM_REMAIN_FIELDS = (
    "CycleCapacityRemainPrecise", "CycleCapacityRemain",
    "CapacityRemainPrecise", "CapacityRemain",
)


def _first_text(obj, fields):
    for f in fields:
        v = obj.get(f) if isinstance(obj, dict) else None
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _first_ts(obj, fields):
    for f in fields:
        ts = parse_ts(obj.get(f) if isinstance(obj, dict) else None)
        if ts is not None:
            return ts
    return None


def _extract_wb_segments(accounts, source=""):
    """展开账号列表为额度分片（含 SlicePeriodUsageDetails 切片）。"""
    segs = []
    for acc in accounts or []:
        if not isinstance(acc, dict):
            continue
        details = acc.get("SlicePeriodUsageDetails")
        items = ([dict(acc, **d) for d in details if isinstance(d, dict)]
                 if isinstance(details, list) and details else [acc])
        for item in items:
            remaining = _first_num(item, _REMAINING_FIELDS)
            if remaining is None or remaining <= 0:
                continue
            total = _first_num(item, _TOTAL_FIELDS)
            segs.append({
                "remaining": _r2(remaining),
                "total": _r2(max(total, remaining) if total is not None else remaining),
                "expires_at": _first_ts(item, _EXPIRY_FIELDS),
                "source": _first_text(item, _LABEL_FIELDS) or source or "积分",
                "kind": "",
                "package_code": str(item.get("PackageCode") or ""),
            })
    return segs


def _sort_segments(segs):
    """按到期时间升序；未知到期排最后。"""
    def key(s):
        exp = s.get("expires_at")
        return (1, 0.0) if exp is None else (0, float(exp))
    return sorted([s for s in segs if _num(s.get("remaining")) and s["remaining"] > 0], key=key)


def merge_segments(segs):
    """合并同一来源+到期的多笔记录（例如 10×500 → 5000 赠送包）。"""
    merged: dict = {}
    for s in segs or []:
        if not s or (_num(s.get("remaining")) or 0) <= 0:
            continue
        key = (s.get("package_code") or s.get("source") or "积分",
               s.get("expires_at") if s.get("expires_at") is not None else "unknown")
        cur = merged.get(key)
        if cur:
            cur["remaining"] = _r2(cur["remaining"] + (_num(s.get("remaining")) or 0))
            cur["total"] = _r2(cur["total"] + (_num(s.get("total")) or _num(s.get("remaining")) or 0))
        else:
            merged[key] = {
                "remaining": _r2(s.get("remaining")),
                "total": _r2(s.get("total") if s.get("total") is not None else s.get("remaining")),
                "expires_at": s.get("expires_at"),
                "source": str(s.get("source") or "积分"),
                "kind": str(s.get("kind") or ""),
                "package_code": str(s.get("package_code") or ""),
            }
    return _sort_segments(list(merged.values()))


#: 上游业务码 → 可读原因。这些码在**额度**与**对话**接口上都会出现，故放在共用层。
UPSTREAM_HINTS = {
    # 国际版新账号：试用版未激活时，对话接口回 429 且额度接口查不到权益包。
    # 激活发生在官方侧（官方客户端/网页端完成登录与开通），三方接口没有对应的
    # 激活端点——参考实现 wb-proxy 同样没有处理，所以这里只能如实告知用户。
    14017: "试用版尚未激活：请先用官方客户端或网页端登录该账号一次，"
           "开通试用后再刷新额度",
    # AutoClaw 的付费墙/免费额度类业务码（6 位，别和 410000/400000 的登录失效
    # 码混淆）。额度接口与反代都会遇到；提示里给出可执行的换模型动作。
    810000: "AutoClaw 该模型的免费额度已用完：请改用 glm-5.3-flash / auto，"
            "或开通连续包月会员",
    810001: "AutoClaw 当前账号无权使用该模型（pay-view）：请改用其它模型"
            "或开通会员",
}

#: 账号级风控限制（WorkBuddy HTTP 403 + ``code 11140``「账号存在异常行为，已被
#: 限制使用」）。与「登录失效」必须分开：凭证是好的，重新授权救不了，只有等上游
#: 解封/申诉；混判会让用户反复重登，反而加重判定。
#: 反代（``pool.classify``）与客户端（``workbuddy_intl``）都复用这里的判据，
#: 避免同一个结论在各链路各写一套。
RESTRICTED_HINT = ("账号被上游风控限制（11140 账号存在异常行为），"
                   "请勿反复重试，按官方渠道申诉，通常 1-3 个工作日自动解除")

#: AutoClaw 账号级封禁提示（410004 / 封禁词表；magpie BANNED_CODES 口径：
#: 统一转 403 permission_error、signIn=kept）。与「登录失效」必须分开：
#: 封禁重登无用（拿到的是同一个账号与同一个拒绝）。
AUTOCLAW_BANNED_HINT = ("AutoClaw 账号已被封禁（410004）：重新授权无用，"
                        "请勿反复重试，按官方渠道申诉")
#: 实测到的限制用语（对齐参考实现 wb-proxy 的 ``_RESTRICTION_403_MARKERS``），
#: 只收实测措辞、不猜，避免把普通错误误判成风控。反代侧对**文本 body** 做兜底
#: 时也复用这份清单（见 ``pool.classify``）。
RESTRICTED_MARKERS = ("账号存在异常行为", "已被限制",
                      "account has been restricted",
                      "restricted due to unusual activity",
                      "blocked due to unusual activity")
_RESTRICTED_TEXT_KEYS = ("msg", "message", "displayMsg", "displayTips", "error")

#: AutoClaw 的额度/会员类业务码：免费额度用完（810000）/ 无权使用该模型
#: （810001，pay-view）。**不是**登录失效；反代与额度链路都要按「换模型/开通
#: 会员」处理。注意它们是 6 位码——解析时必须整段匹配，不能截成 5 位。
AUTOCLAW_PLAN_LIMIT_CODES = (810000, 810001)

#: AutoClaw 账号级封禁：HTTP 403 ``{"code":410004,"message":"The account has
#: been banned"}``，**每条路由**都同样拒绝（小八/Discord 2026-10-23；magpie
#: packages/autoclaw/index.mjs BANNED_CODES/BANNED_WORDS L279-280）。这不是
#: 登录失效：重新授权拿到的是同一个账号与同一个拒绝；判过期会丢 token 且
#: 用户看不到真实原因。上游统一转 403 permission_error、signIn=kept。
AUTOCLAW_BANNED_CODES = (410004,)
#: 封禁词表：上游 BANNED_WORDS 正则拆成字面清单（匹配时对文本**小写化后
#: contains**）。对应上游 ``\bbanned\b``、封禁/封号/账号异常/账户异常、
#: ``account (has been |is |was )?(suspended|frozen|disabled|blocked|
#: restricted)``、``账[号户](已|已被|被)?(冻结|停用|禁用)``（含可省略
#: 「has been/is/was」的短形）。
AUTOCLAW_BANNED_MARKERS = (
    "banned", "封禁", "封号", "账号异常", "账户异常",
    "账号已冻结", "账号被冻结", "账号冻结", "账户已冻结", "账户被冻结", "账户冻结",
    "账号已停用", "账号被停用", "账号停用", "账户已停用", "账户被停用", "账户停用",
    "账号已禁用", "账号被禁用", "账号禁用", "账户已禁用", "账户被禁用", "账户禁用",
    "account suspended", "account has been suspended", "account is suspended",
    "account was suspended",
    "account frozen", "account has been frozen", "account is frozen",
    "account was frozen",
    "account disabled", "account has been disabled", "account is disabled",
    "account was disabled",
    "account blocked", "account has been blocked", "account is blocked",
    "account was blocked",
    "account restricted", "account has been restricted", "account is restricted",
    "account was restricted",
)


#: 错误信封的常见层级。**不做全量递归下钻**——`dig` 会误命中 Accounts 等对象里
#: 的同名键（如某个包里恰好有 ``code`` 字段），把正常响应判成错误。
_ENVELOPE_PATHS = ((), ("data",), ("error",), ("error", "data"), ("data", "error"))


def _envelope_get(payload, key: str):
    for path in _ENVELOPE_PATHS:
        node = payload
        for k in path:
            node = node.get(k) if isinstance(node, dict) else None
            if node is None:
                break
        if isinstance(node, dict):
            val = node.get(key)
            if val not in (None, ""):
                return val
    return None


def _code_num(payload) -> int | None:
    try:
        return int(_envelope_get(payload, "code"))
    except (TypeError, ValueError):
        return None


def is_restricted(payload) -> bool:
    """响应是否表示**账号级风控限制**（WorkBuddy 403 + ``code 11140``）。

    先认业务码（走 ``_envelope_get`` 的固定层级，不用正则——避免撞上 hex
    requestId 里的裸 ``11140``），再认实测文案（文案可能挂在 ``displayMsg``
    对象里，故对容器值取 ``str`` 后再匹配）。
    """
    if not isinstance(payload, dict):
        return False
    if _code_num(payload) == 11140:
        return True
    for key in _RESTRICTED_TEXT_KEYS:
        text = str(_envelope_get(payload, key) or "")
        if text and any(m in text or m in text.lower()
                        for m in RESTRICTED_MARKERS):
            return True
    return False


def is_plan_limit(payload) -> bool:
    """响应是否为 AutoClaw 的额度/会员限制（不是登录失效）。

    额度接口在免费额度耗尽时也可能以 403 下发 ``code 810000``；若按 HTTP
    状态直接判失效，会把只是「该模型没额度」的账号标成「登录已失效」。
    """
    return isinstance(payload, dict) and _code_num(payload) in AUTOCLAW_PLAN_LIMIT_CODES


def is_autoclaw_banned(payload) -> bool:
    """响应是否为 AutoClaw 账号级封禁（410004 / 封禁词表；上游 bannedSaid）。

    只读 body 的 ``code`` 与 ``message``/``msg`` 字段（上游 bannedSaid 的口径，
    绝不整包扫文本——避免把 hex requestId 之类误判），词表对 message 小写化
    后 contains。
    """
    if not isinstance(payload, dict):
        return False
    if _code_num(payload) in AUTOCLAW_BANNED_CODES:
        return True
    message = str(_envelope_get(payload, "message")
                  or _envelope_get(payload, "msg") or "")
    lowered = message.lower()
    return bool(lowered) and any(m in lowered for m in AUTOCLAW_BANNED_MARKERS)


def upstream_hint(payload) -> str:
    """已知上游业务码对应的可读原因；不认识返回空串。"""
    if not isinstance(payload, dict):
        return ""
    # 账号级风控（11140）：额度接口同样会被拒，且必须说清「不是登录失效」，
    # 否则额度卡片显示「登录已失效」，用户重新授权也是白做。
    if is_restricted(payload):
        return RESTRICTED_HINT
    # AutoClaw 账号级封禁（410004/封禁词表）：同理，重登无用，如实说原因。
    if is_autoclaw_banned(payload):
        return AUTOCLAW_BANNED_HINT
    num = _code_num(payload)
    if num in UPSTREAM_HINTS:
        return UPSTREAM_HINTS[num]
    msg = _envelope_get(payload, "msg") or _envelope_get(payload, "message") or ""
    if isinstance(msg, str) and "trial version is not yet" in msg.lower():
        return UPSTREAM_HINTS[14017]
    return ""


def wb_error_hint(payload) -> str:
    """WorkBuddy 额度响应「取不到 Accounts」时的失败原因；无法判定为错误则返回空串。

    严格区分两种「没有 Accounts」：
      - 上游正常回了空权益包（无错误字段、业务码 0/200）→ 空串 = 真的是 0 额度；
      - 上游报错（非 2xx / error 信封 / 非零业务码）→ 可读原因，绝不当成成功。
    """
    if not isinstance(payload, dict):
        return ""
    hint = upstream_hint(payload)
    if hint:
        return hint

    detail = _envelope_get(payload, "msg") or _envelope_get(payload, "message") or ""
    if not isinstance(detail, str):
        detail = ""
    detail = detail.strip()
    err_field = payload.get("error")
    has_error = bool(err_field) and isinstance(err_field, (dict, str))
    if not detail and has_error:
        detail = str(err_field)[:120]

    status = payload.get("_status")
    try:
        status_num = int(status)
    except (TypeError, ValueError):
        status_num = None
    if status_num is not None and status_num >= 400:
        return f"上游返回 HTTP {status_num}" + (f"：{detail}" if detail else "")

    code = _envelope_get(payload, "code")
    code_num = _code_num(payload)
    if has_error or (code_num is not None and code_num not in (0, 200)):
        shown = code if code is not None else "?"
        return f"上游返回错误 code={shown}" + (f"：{detail}" if detail else "")
    return ""


def _wb_accounts(payload) -> tuple[list, dict]:
    """从 WorkBuddy 响应中取出 Accounts 列表与可能的 TotalDosage 所在 data。"""
    for path in (("data", "Response", "Data"),
                 ("data", "data", "Response", "Data")):
        node = payload
        ok = True
        for k in path:
            if isinstance(node, dict) and k in node:
                node = node[k]
            else:
                ok = False
                break
        if ok and isinstance(node, dict) and isinstance(node.get("Accounts"), list):
            return node["Accounts"], node
    # 宽松兜底
    accounts = dig(payload, ["Accounts"])
    if isinstance(accounts, list):
        return accounts, {}
    accounts = dig(payload, ["accounts"])
    if isinstance(accounts, list):
        return accounts, {}
    return [], {}


def _workbuddy_is_enterprise(payload) -> bool:
    """判断是否为 WorkBuddy 企业版响应（``get-enterprise-user-usage``）。"""
    if not isinstance(payload, dict):
        return False
    return (dig(payload, ["limitNum"]) is not None
            or dig(payload, ["limit_num"]) is not None)


def parse_workbuddy(payload) -> dict:
    """解析个人/企业版 WorkBuddy 响应（国内版 / 国际版同构）。

    - 个人版 ``get-user-resource``：data.Response.Data.Accounts；
    - 企业版 ``get-enterprise-user-usage``：data 里的 limitNum / credit。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if _workbuddy_is_enterprise(payload):
        return parse_workbuddy_enterprise(payload)

    accounts, node = _wb_accounts(payload)
    if not accounts:
        # 取不到 Accounts 时必须区分「确实没有权益包」与「上游报错」：
        # 后者若当成功处理，界面会显示「剩余 0」——真实原因被吞掉，用户只会觉得
        # 「余额查不出来」。国际版未激活试用时上游回的就是错误信封（code 14017）。
        hint = wb_error_hint(payload)
        if hint:
            return error_result(hint)

    credits = 0.0
    for a in accounts:
        if not isinstance(a, dict):
            continue
        v = _first_num(a, _SUM_REMAIN_FIELDS)
        if v is not None:
            credits += v
    credits = _r2(credits)

    segments = merge_segments(_extract_wb_segments(accounts, source="积分"))

    # 兜底补差：数字与进度条保持一致
    seg_sum = _r2(sum(s["remaining"] for s in segments))
    if credits > seg_sum + 0.01:
        segments.append({
            "remaining": _r2(credits - seg_sum), "total": _r2(credits - seg_sum),
            "expires_at": None, "source": "其他积分", "kind": "", "package_code": "",
        })
        segments = _sort_segments(segments)

    total_dosage = _num(node.get("TotalDosage")) if isinstance(node, dict) else None
    capacity = _r2(seg_sum + max(0.0, credits - seg_sum))
    used = _r2(total_dosage - credits) if (total_dosage is not None and total_dosage >= credits) else 0.0

    return _base_result(
        remaining=credits,
        capacity=capacity if capacity else _r2(sum(s["total"] for s in segments)),
        used=used,
        segments=segments,
    )


def parse_workbuddy_enterprise(payload) -> dict:
    """解析企业版 ``get-enterprise-user-usage`` 响应。

    ``limitNum == -1`` 表示不限量；否则剩余 = limitNum - credit。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    data = payload
    if isinstance(payload.get("data"), dict):
        if "limitNum" in payload["data"]:
            data = payload["data"]
        elif isinstance(payload["data"].get("data"), dict):
            data = payload["data"]["data"]

    # 宽松兜底：响应可能被 result/resp 等包裹，直接下钻取字段
    limit = _num(data.get("limitNum"))
    if limit is None:
        limit = _num(dig(payload, ["limitNum"]))
    if limit is None:
        return error_result("企业额度响应缺少 limitNum")

    reset = _first_ts(data, ("CycleResetTime", "cycleResetTime", "CycleResetTimeMs"))
    if limit == -1:
        return _base_result(unlimited=True, remaining=0.0, reset_at=reset)

    credit = _num(data.get("credit"))
    if credit is None:
        credit = _num(dig(payload, ["credit"]))
    credit = credit or 0.0
    remaining = _r2(max(0.0, limit - credit))
    segments = _sort_segments([{
        "remaining": remaining, "total": _r2(limit), "expires_at": reset,
        "source": "企业配额", "kind": "", "package_code": "",
    }]) if remaining > 0 else []
    return _base_result(
        remaining=remaining, capacity=_r2(limit), used=_r2(credit),
        segments=segments, reset_at=reset,
    )


# ---------------------------------------------------------------------------
# Trae
# ---------------------------------------------------------------------------
_LONG_TERM_SENTINEL = 4102444800.0  # 2100-01-01，无到期时间的包视为长期有效
_TRAE_WORK_PRODUCT_ID = 209


def _classify_trae_source(pack: dict) -> str:
    """归一化积分包来源标签（优先级：付费 > 关键词 > 原名回退）。"""
    base = pack.get("entitlement_base_info") or {}
    charge = _num(base.get("charge_amount")) or 0
    group_name = str(pack.get("group_name") or "")
    display_desc = str(pack.get("display_desc") or "")
    combined = f"{group_name}{display_desc}"
    if charge > 0:
        return "会员/购买"
    if "签到" in combined:
        return "每日签到"
    if "登录" in combined:
        return "每月登录"
    if "兑换" in combined or "redeem" in combined.lower():
        return "兑换"
    return group_name or display_desc or "积分包"


def parse_trae(payload) -> dict:
    """解析 ``ide_user_ent_usage`` 响应（user_entitlement_pack_list）。

    注意：``usage`` / ``expire_time`` / ``group_name`` / ``display_desc`` /
    ``next_billing_time`` 均在 pack 顶层，不在 entitlement_base_info 内。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("code") not in (0, None):
        code = payload.get("code")
        return error_result(payload.get("message") or f"额度接口返回 code={code}")

    packs = dig(payload, ["user_entitlement_pack_list"])
    if not isinstance(packs, list):
        return error_result("响应中缺少 user_entitlement_pack_list")

    now = time.time()
    total = general = work = 0.0
    # 各池是否**真的**下发了额度包（见 general_parsed 的说明）。只有见到该池的
    # 包，"剩余 0" 才是「用尽了」而不是「本来就没有这个池」。
    saw_general = saw_work = False
    used_sum = 0.0
    earliest_expire = None
    membership_expire = None
    membership_next = None
    raw_segments = []

    for pack in packs:
        if not isinstance(pack, dict):
            continue
        base = pack.get("entitlement_base_info") or {}
        group_name = str(pack.get("group_name") or "")
        display_desc = str(pack.get("display_desc") or "")

        # 会员套餐到期 / 下次续费（扫描所有权益包，不限积分包）
        if "会员" in group_name or "会员" in display_desc:
            end = _num(base.get("end_time"))
            if end is None:
                end = _num(pack.get("expire_time"))
            if end is not None and (membership_expire is None or end > membership_expire):
                membership_expire = end
                nb = _num(pack.get("next_billing_time")) or 0
                membership_next = nb if nb > 86400 else None

        quota = base.get("quota") or {}
        limit = _num(quota.get("credits_limit"))
        if limit is None:
            continue  # 仅统计带 credits_limit 的包

        used = _num((pack.get("usage") or {}).get("credits_amount")) or 0.0
        remaining = max(0.0, limit - used)
        total += remaining
        used_sum += used
        product_id = _num(base.get("product_id")) or 0
        if int(product_id) == _TRAE_WORK_PRODUCT_ID:
            work += remaining
            saw_work = True      # 该池确实下发了额度包（0 也是「用尽」而非「没有」）
            kind = "Work"
        else:
            general += remaining
            saw_general = True
            kind = "通用"

        expire = _num(pack.get("expire_time"))
        if expire is not None and expire > now and remaining > 0:
            earliest_expire = expire if earliest_expire is None else min(earliest_expire, expire)

        # 明细：仅保留仍有剩余且未过期的包（无到期时间 → 长期有效哨兵）
        if remaining > 0 and (expire is None or expire > now):
            raw_segments.append({
                "remaining": _r2(remaining),
                "total": _r2(limit),
                "expires_at": expire if expire is not None else _LONG_TERM_SENTINEL,
                "source": _classify_trae_source(pack),
                "kind": kind,
                "package_code": str(pack.get("package_id") or pack.get("id") or ""),
                "long_term": expire is None,
            })

    segments = _sort_segments(raw_segments)

    # 兜底补差：若剩余总量大于明细之和（例如已过期但仍计入的包），补「其他积分」段
    seg_sum = _r2(sum(s["remaining"] for s in segments))
    if total > seg_sum + 0.01:
        segments.append({
            "remaining": _r2(total - seg_sum), "total": _r2(total - seg_sum),
            "expires_at": None, "source": "其他积分", "kind": "", "package_code": "",
        })
        segments = _sort_segments(segments)

    return _base_result(
        remaining=_r2(total), capacity=_r2(total + used_sum), used=_r2(used_sum),
        general=_r2(general), work=_r2(work),
        general_parsed=saw_general, work_parsed=saw_work,
        segments=segments,
        membership_expire=membership_expire,
        membership_next_billing=membership_next,
    )


# ---------------------------------------------------------------------------
# Qoder
# ---------------------------------------------------------------------------
# 注意大小写：上游（及 qoder2api account/oauth.go）下发的是 ``addOnQuota``（大写 O），
# 小写 ``addonQuota`` 仅为兼容旧抓包样本；两种都收，避免拓展包额度被漏算。
# orgResourcePackage：团队共享加量包（上游 SPENT_IN_TURN 的 "Shared credits"，
# magpie qoder index.mjs L2757-2765）。
_QODER_BUCKETS = (
    ("userQuota", "套餐额度"),
    ("addOnQuota", "拓展包"),
    ("addonQuota", "拓展包"),
    ("orgResourcePackage", "团队共享"),
    ("org_resource_package", "团队共享"),
)
# dedicatedResourcePackages：专属包（**数组**，可多张，逐张入池）
_QODER_DEDICATED_KEYS = ("dedicatedResourcePackages", "dedicated_resource_packages")
# Qoder 对「长期有效/免费」账号的会员到期下发 9999 年（253402214400000 ms），
# 超过此阈值即视为长期有效（展示为「长期」而非一个荒谬的远期日期）。
_QODER_LONG_TERM_SENTINEL = 4102444800.0  # 2100-01-01


def _qoder_bucket(obj) -> dict | None:
    """解析 Qoder 额度桶 ``{used,total/cap,remaining,resetTime}``。

    ``cap`` 是新端点（sash v2 usage）的总量别名（上游 add()：total ?? cap，
    magpie qoder index.mjs L2785）。"""
    if not isinstance(obj, dict):
        return None
    used = _num(obj.get("used"))
    total = _num(obj.get("total"))
    if total is None:
        total = _num(obj.get("cap"))
    remaining = _num(obj.get("remaining"))
    if used is None and total is None and remaining is None:
        return None
    total = total or 0.0
    used = used or 0.0
    if remaining is None:
        remaining = max(0.0, total - used)
    return {"used": used, "total": total, "remaining": remaining,
            "reset": parse_ts(obj.get("resetTime") or obj.get("reset_time"))}


def parse_qoder(payload) -> dict:
    """解析 Qoder 额度响应（旧 ``/api/v2/quota/usage`` 与新 sash v2 usage 双形态）。

    旧结构（参考 qoder2api account.QuotaInfo）：``{isQuotaExceeded, expiresAt,
    userQuota:{used,total,remaining,resetTime}, addonQuota:{...}}``。
    新结构（上游 fetchUsage 信封，magpie qoder index.mjs L2479-2500）：
    ``{displayMode, qoderUsage:{userQuota, addOnQuota, orgResourcePackage,
    dedicatedResourcePackages:[…], expiresAt, …}}``。

    四个池全算（套餐 + 加量包 + 团队共享 + 专属包）：套餐用尽但加量包有余
    **不算耗尽**（plugins#454），耗尽判定按所有池之和。可能被 data/result
    包裹，故用宽松下钻兜底。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效", expired=True)

    # 新信封把池子包在 qoderUsage 里：先下钻，旧形态原样读
    src = payload.get("qoderUsage")
    if not isinstance(src, dict):
        src = payload

    remaining = capacity = used = 0.0
    segments = []
    found = False

    def take(bucket, label):
        nonlocal remaining, capacity, used, found
        if bucket is None:
            return
        found = True
        capacity += bucket["total"]
        used += bucket["used"]
        remaining += bucket["remaining"]
        if bucket["remaining"] > 0:
            segments.append({
                "remaining": _r2(bucket["remaining"]),
                "total": _r2(bucket["total"] or bucket["remaining"]),
                "expires_at": bucket["reset"],
                "source": label, "kind": "", "package_code": "",
            })

    for key, label in _QODER_BUCKETS:
        raw = src.get(key)
        if raw is None:
            raw = dig(src, [key])
        take(_qoder_bucket(raw), label)
    # 专属包：数组逐张（缺字段/非数组跳过）
    for key in _QODER_DEDICATED_KEYS:
        raw = src.get(key)
        if isinstance(raw, list):
            for item in raw:
                take(_qoder_bucket(item), "专属包")

    if not found:
        return error_result("额度响应缺少 userQuota/addOnQuota")

    # 会员到期：Qoder 对 Free/长期有效账号下发 9999 年（ms），归一为 None（长期）。
    expires = parse_ts(payload.get("expiresAt") or src.get("expiresAt"))
    if expires is not None and expires > _QODER_LONG_TERM_SENTINEL:
        expires = None
    return _base_result(
        remaining=_r2(remaining),
        capacity=_r2(capacity) if capacity else _r2(remaining),
        used=_r2(used),
        segments=_sort_segments(segments),
        membership_expire=expires,
    )


# ---------------------------------------------------------------------------
# ZCode（zcode.z.ai / Z.AI）
# ---------------------------------------------------------------------------
# ZCode 的额度由 ``billing/balance`` 下发（解析见 ``clients/zcode/billing.py``），
# 那里已归一化为 ``{items, plan_slots, plan_expire, total, used, remaining}``。
# 本函数把该结构翻译成项目通用的额度视图（segments 分片 + 到期分布）。

# 套餐档位名 → 分片来源标签（未命中的用原套餐名）
_ZCODE_TIER_LABEL = (
    ("max", "Max 套餐"), ("pro", "Pro 套餐"), ("lite", "Lite 套餐"),
    ("start", "Start Plan"), ("trial", "体验套餐"),
)


def _zcode_tier_label(slot: dict) -> str:
    """按套餐 id / 名称判定档位标签（对齐参考实现的 plan_tier_from_id）。"""
    text = f"{slot.get('plan_id') or ''} {slot.get('name') or ''}".lower()
    for key, label in _ZCODE_TIER_LABEL:
        if key in text:
            return label
    return str(slot.get("name") or "额度").strip() or "额度"


def parse_zcode(payload) -> dict:
    """把 ZCode 额度结构翻译为通用额度视图。

    ``payload`` 可以是 ``ZCodeClient.query_credits_detail()`` 的返回（已归一化
    的 dict，带 ``items``/``plan_slots``），也可以是原始的 ``billing/balance``
    响应体。两者按有无 ``items`` 键区分。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新授权", expired=True)

    from ..platforms.zcode.protocol import billing as zcode_billing

    if "items" in payload and "plan_slots" in payload:
        data = payload
    else:
        body = payload
        if isinstance(body.get("_status"), int) and body["_status"] >= 400:
            return error_result(str(body.get("msg") or "额度接口返回错误"))
        data = zcode_billing.normalize_balance(zcode_billing.unwrap(body))

    segments = []
    for slot in data.get("plan_slots") or []:
        label = _zcode_tier_label(slot)
        for seg in slot.get("segments") or []:
            segments.append({**seg, "source": f"{label} · {seg.get('source') or ''}".strip(" ·"),
                             "kind": "套餐"})
    for seg in data.get("items") or []:
        # 已归入套餐的分片不再重复计入（plan_slots 的分片是同一批对象的引用副本）
        if any(s.get("package_code") and s.get("package_code") == seg.get("package_code")
               and s.get("source", "").endswith(str(seg.get("source") or ""))
               for s in segments):
            continue
        segments.append({**seg, "source": str(seg.get("source") or "额度"),
                         "kind": str(seg.get("kind") or "额度")})

    segments = merge_segments(segments)
    # remaining 保留**原始精度**（不 _r2）：前端展示走 fmtCredits/
    # zcodeTokensToCredits，自有一套取整；这里保留精确读数便于诊断，也不因
    # 四舍五入把微小余额抹成 0。
    remaining = _num(data.get("remaining")) or 0.0
    capacity = _r2(data.get("total") or 0)
    used = _r2(data.get("used") or 0)
    quota_parsed = bool(data.get("quota_parsed"))

    # 兜底补差：剩余总量大于明细分片之和（套餐未配对等）时补「其他额度」
    seg_sum = _r2(sum(s["remaining"] for s in segments))
    if remaining > seg_sum + 0.01:
        segments.append({
            "remaining": _r2(remaining - seg_sum), "total": _r2(remaining - seg_sum),
            "expires_at": None, "source": "其他额度", "kind": "", "package_code": "",
        })
        segments = _sort_segments(segments)

    return _base_result(
        remaining=remaining,
        capacity=capacity if capacity else _r2(sum(s["total"] for s in segments)),
        used=used,
        segments=segments,
        membership_expire=data.get("plan_expire"),
        quota_parsed=quota_parsed,
    )


# ---------------------------------------------------------------------------
# 自定义提供商（one-api / new-api 风格余额接口）
# ---------------------------------------------------------------------------
def parse_oneapi(payload) -> dict:
    """解析自定义提供商的余额组合响应。

    ``payload`` 由客户端组装：``{"subscription": {...}, "usage": {...}}``。
    - ``GET /dashboard/billing/subscription`` → ``hard_limit_usd`` /
      ``system_hard_limit_usd``（总额度，美元；后者是按用户配额的口径，优先）。
    - ``GET /dashboard/billing/usage?start_date&end_date`` →
      ``total_usage``（**美分**，即 0.01 美元单位）。
    剩余 = 总额度 − 已用（美元）。任一端点缺失/不支持时返回 ok:false，
    前端显示「—」，不影响反代。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("API Key 已失效或无权限查询余额", expired=True)
    subscription = payload.get("subscription")
    usage = payload.get("usage")
    if not isinstance(subscription, dict):
        return error_result("该上游未提供 one-api 风格余额接口（/dashboard/billing/subscription）")
    limit = _num(subscription.get("system_hard_limit_usd"))
    if limit is None:
        limit = _num(subscription.get("hard_limit_usd"))
    if limit is None:
        return error_result("余额响应缺少 hard_limit_usd（上游可能不支持余额查询）")
    used = 0.0
    if isinstance(usage, dict):
        cents = _num(usage.get("total_usage"))
        if cents is not None:
            used = cents / 100.0
    remaining = max(0.0, limit - used)
    return _base_result(
        remaining=_r2(remaining),
        capacity=_r2(limit),
        used=_r2(max(0.0, used)),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# Doubao Work（豆包工作 doubao.com）
# ---------------------------------------------------------------------------
#: 三窗口来源（summary 顶层 key → 展示名），参考仓库 quota.mjs SECTIONS。
#: window_limit_groups[].window_limits[] 每项带 used_amount/total_amount/
#: used_percent/end_time/less_than_one_percent。
_DOUBAO_SECTIONS = (
    ("window_limit_section", "订阅额度"),
    ("incentive_quota_section", "活动赠送"),
    ("enterprise_window_limit_section", "企业额度"),
)
_DOUBAO_AUTH_CODES = (710012000, 710012001)   # user invalid / login invalid


def _doubao_iso(ms) -> str | None:
    """毫秒/秒时间戳 → ISO 文本；非正数返回 None。"""
    n = _num(ms)
    if not n or n <= 0:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(n if n > 1e12 else n * 1000))


def parse_doubao(payload) -> dict:
    """解析豆包工作额度（client 已组合 summary + overview + 签到状态）。

    客户端把三路响应装进 ``{"_summary": ..., "_overview": ..., "_checkin": ...}``
    后交过来：summary 是唯一计数源（窗口 amount/limit 真实积分计数），overview
    只提供套餐名（缺失用 summary.current_subscription 兜底）；签到是**只读**
    状态展示（Web 侧领取被 710010702 拒绝，绝不代领）。

    另一类额度池还有余量时，耗尽的本池不判账号不可用（aside 语义：冻结判定
    只看非 aside 段之和）。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新授权", expired=True)
    for key in ("_summary", "_overview"):
        node = payload.get(key)
        if isinstance(node, dict) and node.get("_error"):
            code = node.get("_code")
            if code in _DOUBAO_AUTH_CODES:
                return error_result("登录已失效，请重新授权", expired=True)
            if node.get("_fatal"):
                return error_result(str(node.get("_error")))
    summary = payload.get("_summary")
    if not isinstance(summary, dict):
        return error_result("额度响应缺少 summary")

    overview = payload.get("_overview") if isinstance(payload.get("_overview"), dict) else {}
    subscription = overview.get("current_subscription") \
        or summary.get("current_subscription") or {}
    plan_name = ""
    display = subscription.get("display") if isinstance(subscription.get("display"), dict) else {}
    plan_name = str(display.get("short_name") or display.get("product_name")
                    or "豆包工作")

    segments = []
    exhausted_alt = False
    for key, label in _DOUBAO_SECTIONS:
        section = summary.get(key)
        if not isinstance(section, dict):
            continue
        if section.get("usage_exhausted") is False:
            exhausted_alt = True
        groups = section.get("window_limit_groups")
        if not isinstance(groups, list):
            continue
        for gi, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            limits = group.get("window_limits")
            if not isinstance(limits, list):
                continue
            gname = str(group.get("feature_group_name") or label)
            for wi, win in enumerate(limits):
                if not isinstance(win, dict):
                    continue
                amount = _num(win.get("used_amount"))
                limit = _num(win.get("total_amount"))
                if amount is None and limit is None:
                    # 服务端没给计数就如实缺省，不编 0
                    continue
                remain = max(0.0, (limit or 0.0) - (amount or 0.0))
                suffix = f" · 窗口{win.get('window_type') or wi + 1}" if len(limits) > 1 else ""
                segments.append({
                    "remaining": _r2(remain),
                    "total": _r2(max(0.0, limit or 0.0)),
                    "expires_at": _doubao_iso(win.get("end_time")),
                    "source": f"{gname}{suffix}",
                    "kind": "incentive" if key == "incentive_quota_section" else "",
                    "package_code": f"doubao_{key}_{gi}_{wi}",
                    # 本池耗尽但其它池有余量 → 明细展示不参与冻结判定
                    "aside": section.get("usage_exhausted") is True and exhausted_alt,
                    "used_note": "不足 1%" if win.get("less_than_one_percent") is True else "",
                })

    if not segments:
        return error_result("该账号无积分额度（服务端未下发可用窗口）")

    core = [s for s in segments if not s.get("aside")]
    remaining = _r2(sum(s["remaining"] for s in core) if core
                    else sum(s["remaining"] for s in segments))
    capacity = _r2(max(remaining, max((s["total"] for s in core), default=0.0)))
    return _base_result(
        remaining=remaining,
        capacity=capacity,
        used=_r2(max(0.0, capacity - remaining)),
        segments=_sort_segments(segments),
        quota_parsed=True,
        plan=plan_name,
    )


# ---------------------------------------------------------------------------
# Loomy（讯飞 loomyad.xunfei.cn）
# ---------------------------------------------------------------------------
_LOOMY_AUTH_CODES = ("020002", "100002")   # 账号域 / 积分网关两套失效口径


def parse_loomy(payload) -> dict:
    """解析 ``GET /api/v2/points/records``（records 载荷捎带双钱包余额）。

    双钱包：每日赠送积分 = ``dailyLimitPoints/dailyRemainingPoints`` 数对
    （limit-remaining 即已用）；缺数对时 ``dailyBalance`` 是无上限余额。
    永久积分 = ``balance``。记录列表类端点**不回余额字段是真实场景**——
    缺失时返回错误（「查不到」），绝不把未知读成确凿的 0。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新登录", expired=True)
    code = str(payload.get("code") or "").strip()
    if code in _LOOMY_AUTH_CODES:
        return error_result("登录已失效，请重新登录", expired=True)
    if code not in ("", "000000"):
        return error_result(str(payload.get("desc") or payload.get("message")
                                or f"额度接口返回 code={code}"))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(inner, dict):
        return error_result("额度响应格式异常")

    daily_limit = _num(inner.get("dailyLimitPoints"))
    daily_left = _num(inner.get("dailyRemainingPoints"))
    daily_balance = _num(inner.get("dailyBalance"))
    permanent = _num(inner.get("balance"))

    segments = []
    if daily_limit is not None and daily_left is not None:
        segments.append({
            "remaining": _r2(max(0.0, daily_left)),
            "total": _r2(max(0.0, daily_limit)),
            "expires_at": None, "source": "每日赠送积分", "kind": "daily",
            "package_code": "daily",
        })
    if daily_balance is not None and daily_limit is None and daily_left is None:
        segments.append({
            "remaining": _r2(max(0.0, daily_balance)),
            "total": _r2(max(0.0, daily_balance)),
            "expires_at": None, "source": "每日赠送积分", "kind": "daily",
            "package_code": "daily",
        })
    if permanent is not None:
        segments.append({
            "remaining": _r2(max(0.0, permanent)),
            "total": _r2(max(0.0, permanent)),
            "expires_at": None, "source": "永久积分", "kind": "",
            "package_code": "permanent",
        })
    if not segments:
        return error_result(
            f"积分响应没有返回余额字段（{str(inner)[:120]}）")

    remaining = _r2(sum(seg["remaining"] for seg in segments))
    capacity = _r2(sum(seg["total"] for seg in segments))
    return _base_result(
        remaining=remaining,
        capacity=capacity,
        used=_r2(max(0.0, capacity - remaining)),
        segments=_sort_segments(segments),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# 百度搭子（DuMate）
# ---------------------------------------------------------------------------
def parse_dumate(payload) -> dict:
    """解析百度搭子额度（``quota_overview`` + ``loginBonusInfo``）。

    载荷形状（:meth:`DuMateClient.query_credits_detail` 组装）::

        {"_overview": {...}, "_bonus": {...}}

    - **积分总量**来自 ``quota_overview``：``totalPoints``（总额）/
      ``usedPoints``（已用），剩余 = 总额 - 已用；两者都缺则**不编 0**，
      返回「查不到」；
    - **积分包**（``subscription`` + ``incremental``）只有 ``status == active``
      的计入明细；``expireDate`` 是**秒级**时间戳（可空 = 永不过期）；
    - **签到天数**来自 ``loginBonusInfo.totalTimes``，只作展示。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新登录", expired=True)
    error = payload.get("_error")
    if error:
        message = str(error)
        if "登录态已失效" in message:
            return error_result("登录已失效，请重新登录", expired=True)
        return error_result(message)

    overview = payload.get("_overview")
    if not isinstance(overview, dict) or not overview:
        return error_result("额度响应缺少 quota_overview")

    total = _num(overview.get("totalPoints"))
    used = _num(overview.get("usedPoints"))
    if total is None or used is None:
        return error_result("百度搭子额度响应里没有可计数的数据")

    remaining = _r2(max(0.0, total - used))
    segments = []
    packs = []
    for key in ("subscription", "incremental"):
        items = overview.get(key)
        if isinstance(items, list):
            packs.extend(items)
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        if str(pack.get("status") or "") != "active":
            continue
        pack_total = _num(pack.get("totalPoints"))
        pack_left = _num(pack.get("remainingPoints"))
        if pack_left is None:
            pack_left = pack_total
        if pack_total is None and pack_left is None:
            continue
        expire = _num(pack.get("expireDate"))
        segments.append({
            "remaining": _r2(max(0.0, pack_left or 0.0)),
            "total": _r2(max(0.0, pack_total or 0.0)),
            # expireDate 是秒级时间戳；空 = 永不过期
            "expires_at": expire if expire and expire > 0 else None,
            "source": str(pack.get("name") or pack.get("type") or "积分包"),
            "kind": "points",
            "package_code": f"dumate_{str(pack.get('code') or pack.get('id') or len(segments))}",
        })

    bonus = payload.get("_bonus") if isinstance(payload.get("_bonus"), dict) else {}
    days = _num(bonus.get("totalTimes"))
    plan = f"已签到 {int(days)} 天" if days else ""
    return _base_result(
        remaining=remaining,
        capacity=_r2(max(0.0, total)),
        used=_r2(max(0.0, used)),
        segments=_sort_segments(segments),
        plan_name=plan,
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# MiniMax Code（mcode）
# ---------------------------------------------------------------------------
def parse_minimax(payload) -> dict:
    """解析 MiniMax Code 额度（client 已组合会员 + 积分账本 + 计划窗口）。

    载荷形状（:meth:`MiniMaxClient.query_credits_detail` 组装）::

        {"_membership": {...}, "_batches": [...], "_windows": [...],
         "_title": "TokenPlanMax-年度会员", "<段>_error": "..."}

    三段各司其职：

    - **积分账本**（``_batches``）：MiniMax 自己客户端「积分明细」的分批积分，
      未过期的批次求和是「credits 还剩多少」——**主计数源**（签到积分也在这）；
      读不完整（``_batches`` 缺失）时退到会员的 ``balance`` 字符串，再缺就报
      「查不到」，绝不编 0；
    - **M Plan 窗口**（``_windows``）：百分比/条数的窗口展示（5h/7d），仅
      ``general`` 窗口计入账号可用性，模型组窗口一律 aside（该模型组用尽不
      代表账号不可用，与豆包 aside 语义同源）；
    - **会员**（``_membership``）：套餐名 / hasTokenPlan / 到期时间。

    ``used`` 按主计数源计算：credits 窗口是「已用积分」，plan 窗口的
    ``used`` 是百分比（只作展示，不并入积分余额）。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新授权", expired=True)

    membership = payload.get("_membership") if isinstance(payload.get("_membership"), dict) else {}
    if membership.get("unknown") is True:
        membership = {}                      # 国际站没有会员接口：只看积分
    segments: list[dict] = []

    # —— 主计数源：积分账本（未过期批次）——
    remaining = None
    batches = payload.get("_batches")
    if isinstance(batches, list) and batches:
        total, left, soonest = 0.0, 0.0, None
        broken = False
        now = time.time() * 1000
        for batch in batches:
            if not isinstance(batch, dict):
                continue
            credit_type = _num(batch.get("credit_type"))
            if credit_type not in (1, 2):
                continue
            # 金额是十进制字符串（实测带千分位 "1,200.5"；magpie amountOf 同样剥逗号）
            granted = _num(str(batch.get("granted_amount") or "").replace(",", ""))
            rest = _num(str(batch.get("remaining_amount") or "").replace(",", ""))
            expire = _num(batch.get("expire_at_ms"))
            if granted is None or rest is None or expire is None:
                broken = True
                break
            if expire <= now:
                continue
            rest = max(0.0, rest)
            total += granted
            left += min(rest, granted)
            if rest > 0 and (soonest is None or expire < soonest):
                soonest = expire
        if broken:
            return error_result("积分明细响应字段不完整，无法可靠计数")
        if total > 0:
            remaining = max(0.0, total - max(0.0, total - left))
            segments.append({
                "remaining": _r2(left),
                "total": _r2(total),
                # expires_at 是 Unix 秒（_sort_segments 直接 float 排序）
                "expires_at": _minimax_ts(soonest) if soonest else None,
                "source": "Credits",
                "kind": "credits",
                "package_code": "credits",
            })

    # —— 余额兜底：会员应答里的 balance 字符串 ——
    if remaining is None and membership.get("balance") is not None:
        balance = _num(membership.get("balance"))
        if balance is not None and balance >= 0:
            remaining = balance
            segments.append({
                "remaining": _r2(balance), "total": _r2(balance),
                "expires_at": None, "source": "余额", "kind": "",
                "package_code": "balance",
            })

    # —— M Plan 窗口（展示层；general 计入可用性、模型组 aside）——
    windows = payload.get("_windows")
    if isinstance(windows, list):
        for window in windows:
            if not isinstance(window, dict):
                continue
            used_pct = _num(window.get("used"))
            limit = _num(window.get("limit"))
            amount = _num(window.get("amount"))
            aside = bool(window.get("aside"))
            if window.get("display") == "Unlimited":
                segments.append({
                    "remaining": None, "total": None,
                    "expires_at": None,
                    "source": f"M Plan · {window.get('name') or '不限量'}",
                    "kind": "plan", "package_code": "plan_unlimited",
                    "unlimited": True, "aside": True,
                })
                continue
            if limit is None or amount is None:
                # 纯百分比窗口（没有条数/积分计数）：展示用
                if used_pct is not None:
                    segments.append({
                        "remaining": None, "total": None,
                        "expires_at": _minimax_ts(window.get("expires_at")),
                        "source": f"M Plan · {window.get('name') or '窗口'}",
                        "kind": "plan", "package_code": "plan_window",
                        "used_percent": _r2(used_pct),
                        "aside": True,
                    })
                continue
            left_value = max(0.0, limit - amount)
            unit = str(window.get("unit") or "%")
            segments.append({
                "remaining": _r2(left_value), "total": _r2(limit),
                "expires_at": _minimax_ts(window.get("expires_at")),
                "source": f"M Plan · {window.get('name') or '窗口'}",
                "kind": "plan", "package_code": f"plan_{unit}",
                "aside": True if aside else (unit == "%" and limit == 100),
            })

    core = [s for s in segments if not s.get("aside") and not s.get("unlimited")]
    if remaining is None and not core:
        error = payload.get("_batches_error") or payload.get("_membership_error")
        result = error_result(str(error or "MiniMax 额度响应里没有可计数的数据"))
        # 账本「读到了但一条批次都没有」≠「读不到账本」：多半是刚签到、上游
        # 积分入账有延迟（国际站实测 ~10-20 秒）。打上标记让调用方（签到后的
        # 额度刷新）延迟补拉一次，而不是把空账本错误缓存住。
        if error is None and batches is not None:
            result["credit_ledger_pending"] = True
        return result

    # remaining/capacity/used 只反映**主计数源**（积分账本/余额兜底）——积分与
    # M Plan 窗口是两个独立维度（magpie：credits 是 aside beside an M Plan），
    # 窗口的「% 总量」与积分不可通约，混进 capacity 会让 used 变成无意义加和。
    # aside 段耗尽不影响账号可用性：冻结判定只看主计数源。
    remaining_value = _r2(remaining if remaining is not None
                          else sum(s["remaining"] or 0.0 for s in core))
    capacity_value = _r2(max(
        remaining_value,
        max((s["total"] or 0.0 for s in core if s.get("package_code") == "credits"),
            default=0.0),
        max((s["total"] or 0.0 for s in core), default=0.0),
    ))
    expires = membership.get("expiresAt")
    return _base_result(
        remaining=remaining_value,
        capacity=capacity_value,
        used=_r2(max(0.0, capacity_value - remaining_value)),
        segments=_sort_segments(segments),
        membership_expire=_minimax_ts(expires),
        plan_name=str(payload.get("_title") or membership.get("tier") or ""),
        quota_parsed=bool(batches) or bool(core),
    )


def _minimax_ts(value) -> float | None:
    """MiniMax 毫秒/秒时间戳 → Unix 秒（segments.expires_at 的项目口径）；非正数 None。"""
    n = _num(value)
    if not n or n <= 0:
        return None
    return _r2(n if n > 1e12 else n * 1000)


# ---------------------------------------------------------------------------
# CodeArts（华为云码道 snap-access）
# ---------------------------------------------------------------------------
_CODEARTS_METRIC_LABELS = {
    "usageTotalPackageCredit": "总积分",
    "usageBasicPackageCredit": "基础积分包",
    "usageOnDemandPackageCredit": "按需积分包",
    "usageBonusPackageCredit": "赠送积分包",
}
_CODEARTS_TOTAL = "usageTotalPackageCredit"


def parse_codearts(payload) -> dict:
    """解析 ``GET /snap-manager/v1/statistics/plugin``（分桶积分）+ 免费池。

    - 分桶在 ``data.metrics[]``（name/package_credit_amount/
      package_credit_remain）；「总积分」= 账号可用额（决定是否冻结），
      其余分桶只是明细，segments 展示。
    - ``_benefit``（可选）：每日免费 token 池
      ``result.daily_token_limit / daily_tokens_used``。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新授权", expired=True)
    if payload.get("code") not in (None, 0, "0"):
        return error_result(str(payload.get("message") or payload.get("msg")
                                or f"额度接口返回 code={payload.get('code')}"))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return error_result("额度响应格式异常")
    metrics = data.get("metrics")
    if not isinstance(metrics, list):
        return error_result("额度响应缺少 metrics")

    segments = []
    total_remaining = None
    for item in metrics:
        if not isinstance(item, dict):
            continue
        label = _CODEARTS_METRIC_LABELS.get(str(item.get("name") or ""))
        if not label:
            continue
        # 字段缺失/空值按 0 读（真实响应里见过 null）：_num 的 None 不能直接
        # 参与比较（None <= 0 会 TypeError）
        limit = _num(item.get("package_credit_amount")) or 0.0
        remain = _num(item.get("package_credit_remain")) or 0.0
        if limit <= 0 and remain <= 0:
            continue
        if str(item.get("name")) == _CODEARTS_TOTAL:
            total_remaining = remain
        segments.append({
            "remaining": _r2(max(0.0, remain)),
            "total": _r2(max(0.0, limit)),
            "expires_at": None, "source": label, "kind": "",
            "package_code": str(item.get("name") or ""),
        })
    if not segments:
        return error_result("该账号无积分额度")

    # 每日免费 token 池（best effort，缺失不编造）。上游对「该账号无福利数据」
    # 是显式状态而非 0（Agent2API balance.rs 的 wallets/benefitAbsent/benefitError
    # 三态）：result 缺失或 daily_token_limit 非数值都按「没有免费池」处理，
    # 绝不让 None 参与 > 比较（曾致「查询异常: '>' not supported…」）
    benefit = payload.get("_benefit")
    if isinstance(benefit, dict):
        rec = benefit.get("result") if isinstance(benefit.get("result"), dict) \
            else (benefit.get("data") if isinstance(benefit.get("data"), dict) else benefit)
        pool_limit = _num(rec.get("daily_token_limit")) if isinstance(rec, dict) else None
        pool_used = _num(rec.get("daily_tokens_used")) if isinstance(rec, dict) else None
        if pool_limit and pool_limit > 0:
            used = pool_used if pool_used is not None else 0.0
            left = max(0.0, pool_limit - min(used, pool_limit))
            segments.append({
                "remaining": _r2(left), "total": _r2(pool_limit),
                "expires_at": None, "source": "每日免费额度", "kind": "daily",
                "package_code": "benefit_tokens",
            })

    remaining = _r2(total_remaining if total_remaining is not None
                    else sum(seg["remaining"] for seg in segments
                             if seg["package_code"] != "benefit_tokens"))
    capacity = _r2(max(remaining, max((seg["total"] for seg in segments
                                       if seg["package_code"] != "benefit_tokens"),
                                      default=0.0)))
    return _base_result(
        remaining=remaining,
        capacity=capacity,
        used=_r2(max(0.0, capacity - remaining)),
        segments=_sort_segments(segments),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# 商汤小浣熊（xiaohuanxiong.com）
# ---------------------------------------------------------------------------
_RACCOON_WALLETS = (("daily_points", "每日积分"), ("monthly_points", "每月会员积分"),
                    ("reward_points", "奖励积分"), ("topup_points", "充值积分"))


def parse_raccoon(payload) -> dict:
    """解析 ``GET /api/web/points/v1/balance``（``{code, data:{...}}``）。"""
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    # 登录失效口径：HTTP 401，或业务码 200001/200003（桌面客户端登录第二个
    # 账号会吊销第一个的 session；上游 apiGetJson L590-596 归 signIn=expired）。
    if payload.get("_status") == 401 or str(payload.get("code")) in ("200001", "200003"):
        return error_result("登录已失效，请重新授权", expired=True)
    if payload.get("code") not in (None, 0, "0"):
        return error_result(str(payload.get("message") or payload.get("msg")
                                or f"额度接口返回 code={payload.get('code')}"))
    # 其余 403 **不判失效**（R1）：balance 连官方网页也会被拒（magpie
    # plugins#520，availablePoints 注释），client 侧已回退 setting_info 兜底；
    # 走到这里的 403 只有 data 里带 available_points 才照常出数，否则如实
    # 报错、账号不标失效。
    if payload.get("_status") == 403:
        data403 = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if data403.get("available_points") is None:
            return error_result(str(payload.get("message") or payload.get("msg")
                                    or "额度接口返回 HTTP 403"))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return error_result("额度响应格式异常")

    available = _num(data.get("available_points"))
    segments, wallet_sum, seen_any = [], 0.0, False
    for key, label in _RACCOON_WALLETS:
        balance = _num(data.get(key))
        if balance is None:
            continue
        seen_any = True
        wallet_sum += balance
        if balance > 0:
            segments.append({
                "remaining": _r2(balance), "total": _r2(balance),
                "expires_at": None, "source": label, "kind": "",
                "package_code": key,
            })
    if available is None and not seen_any:
        return error_result("额度响应缺少 available_points")

    remaining = _r2(available if available is not None else wallet_sum)
    capacity = _r2(max(wallet_sum, remaining))
    return _base_result(
        remaining=remaining,
        capacity=capacity,
        used=_r2(max(0.0, capacity - remaining)),
        segments=_sort_segments(segments),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# AutoClaw（智谱 autoglm，国内版 / 国际版）
# ---------------------------------------------------------------------------
_AUTOCLAW_AUTH_CODES = (410000, 400000)
_AUTOCLAW_SCOPE_LABELS = {"daily": "赠送积分", "monthly": "订阅积分",
                          "long_term": "通用积分", "annual": "通用积分",
                          "campaign": "活动积分"}


def _autoclaw_v2_wallets(data: dict) -> tuple[float, list[dict]]:
    wallets = data.get("wallets")
    if not isinstance(wallets, list):
        return 0.0, []
    rows = []
    for wallet in wallets:
        if not isinstance(wallet, dict) or not wallet.get("display"):
            continue
        try:
            priority = int(wallet.get("priority"))
        except (TypeError, ValueError):
            priority = 1 << 62
        balance = _num(wallet.get("balance"))
        name = str(wallet.get("display_name") or "").strip() \
            or str(wallet.get("public_wallet_type") or "").strip() or "积分"
        rows.append((priority, name, wallet.get("public_wallet_type"), balance))
    rows.sort(key=lambda r: r[0])
    segments, total = [], 0.0
    for _priority, name, kind, balance in rows:
        if balance is not None:
            total += balance
        if balance is not None and balance > 0:
            segments.append({
                "remaining": _r2(balance), "total": _r2(balance),
                "expires_at": None, "source": name,
                "kind": str(kind or ""), "package_code": "",
            })
    return total, segments


def _autoclaw_v1_wallets(data: dict) -> tuple[float, list[dict]]:
    instances = data.get("wallet_instances")
    if not isinstance(instances, list):
        return 0.0, []
    merged: dict[str, float] = {}
    for instance in instances:
        if not isinstance(instance, dict):
            continue
        status = str(instance.get("status") or "").lower()
        if status != "active" or not instance.get("display"):
            continue
        scope = str(instance.get("wallet_scope") or "").lower()
        scope = scope.replace("wallet_scope_", "") or "other"
        balance = _num(instance.get("balance")) or 0.0
        merged[scope] = merged.get(scope, 0.0) + balance
    segments, total = [], 0.0
    for scope, balance in merged.items():
        total += balance
        if balance > 0:
            segments.append({
                "remaining": _r2(balance), "total": _r2(balance),
                "expires_at": None,
                "source": _AUTOCLAW_SCOPE_LABELS.get(scope, "其他积分"),
                "kind": scope, "package_code": "",
            })
    return total, segments


def parse_autoclaw(payload) -> dict:
    """解析 AutoClaw 积分钱包（v2 ``wallets`` / v1 ``wallet_instances``）。"""
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    code = payload.get("code")
    try:
        code_num = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_num = None
    # 额度/会员类 403 必须先于「401/403 = 登录失效」判定：免费额度用完时
    # 上游同样用 403 下发，误判会让账号被标成要重新授权。
    if code_num in AUTOCLAW_PLAN_LIMIT_CODES:
        return error_result(upstream_hint(payload)
                            or str(payload.get("msg") or payload.get("message")
                                   or f"额度接口返回 code={code}"))
    # 账号级封禁（410004/封禁词表）同样先于「401/403 = 登录失效」：封禁是
    # 账号侧问题，每条路由都同样拒绝，重新授权无用（magpie accountRefusal：
    # 403 permission_error、signIn=kept）。expired=False → 不标登录失效。
    if is_autoclaw_banned(payload):
        return error_result(upstream_hint(payload)
                            or str(payload.get("msg") or payload.get("message")
                                   or f"额度接口返回 code={code}"))
    if payload.get("_status") in (401, 403):
        return error_result("登录已失效，请重新授权", expired=True)
    if code_num in _AUTOCLAW_AUTH_CODES:
        return error_result("登录已失效，请重新授权", expired=True)
    if code_num not in (None, 0):
        return error_result(str(payload.get("msg") or payload.get("message")
                                or f"额度接口返回 code={code}"))

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return error_result("额度响应格式异常")

    total, segments = _autoclaw_v2_wallets(data)
    raw_total = _num(data.get("total_balance"))
    if not segments and isinstance(data.get("wallet_instances"), list):
        total, segments = _autoclaw_v1_wallets(data)
        raw_total = _num(data.get("total_balance")) or raw_total
    if not segments and raw_total is None:
        return error_result("额度响应缺少 wallets/wallet_instances")

    # 「即将过期」是附加信息：非正数不写（没有可写的读数）
    expiring = payload.get("_expiring")
    if isinstance(expiring, dict):
        exp_data = expiring.get("data") if isinstance(expiring.get("data"), dict) else {}
        points_left = _num(exp_data.get("expiring_points"))
        if points_left is not None and points_left > 0:
            segments.append({
                "remaining": _r2(points_left), "total": _r2(points_left),
                "expires_at": None, "source": "即将过期", "kind": "",
                "package_code": str(exp_data.get("expiring_points_text") or ""),
            })

    remaining = _r2(raw_total if raw_total is not None else total)
    capacity = _r2(max(total, remaining))
    return _base_result(
        remaining=remaining,
        capacity=capacity,
        used=_r2(max(0.0, capacity - remaining)),
        segments=_sort_segments(segments),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# OfficeAce 果办
# ---------------------------------------------------------------------------
def parse_officeace(payload) -> dict:
    """解析果办 ``GET /v1/subscription`` 快照（套餐 + 奖励账本）。"""
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    status = payload.get("_status")
    code = str(payload.get("error_code") or payload.get("code") or "")
    detail = str(payload.get("error_msg") or payload.get("error_message")
                 or payload.get("message") or "")
    if status in (401, 403) and code == "APIG.1009":
        return error_result("果办剩余可用积分为 0 或套餐已失效（APIG.1009）")
    if status == 401 or code in ("APIG.0307", "APIG.0301", "APIG.1002",
                                 "APIG.0602"):
        return error_result("登录已失效，请重新授权", expired=True)
    if status == 403:
        return error_result(detail or "果办额度接口拒绝访问（套餐/权限/实名）")
    if payload.get("error") or code not in ("", "0", "200", None):
        return error_result(detail or f"额度接口返回 code={code}")

    from ..platforms.officeace.subscription import summarize
    report = summarize(payload)
    available = report.get("available")
    if not isinstance(available, (int, float)):
        return error_result("额度响应缺少可用积分")

    segments, totals = [], []
    for row in report.get("credits") or []:
        if not isinstance(row, dict):
            continue
        remaining = _num(row.get("remain"))
        if remaining is None:
            continue
        total = _num(row.get("total"))
        if total is not None:
            totals.append(total)
        segments.append({
            "remaining": _r2(remaining),
            "total": _r2(total if total is not None else remaining),
            "expires_at": parse_ts(row.get("expireAt")) or None,
            "source": str(row.get("name") or "积分"),
            "kind": "",
            "package_code": "",
        })
    capacity = sum(totals) if totals else float(available)
    subscription = report.get("subscription") or {}
    return _base_result(
        remaining=_r2(available),
        capacity=_r2(max(capacity, float(available))),
        used=_r2(max(0.0, capacity - float(available))),
        segments=_sort_segments(segments),
        membership_expire=parse_ts(subscription.get("expireAt")) or None,
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# DevEco Code（华为）：client.query_credits_detail 的包装载荷
# ---------------------------------------------------------------------------
def _deveco_code_is(code, n) -> bool:
    return _num(code) == float(n)


def parse_deveco(payload, enterprise: bool = False) -> dict:
    """解析 DevEco Code 额度（Credits 积分优先，未开通回退用量窗口）。

    payload 由 ``DevEcoClient.query_credits_detail`` 组装：
    ``{"_deveco_usage": True, "credits": {status, body, text}, "quota": {...}}``；
    已记录停用时为 ``{"_deveco_usage": True, "_suspended": {said, until}}``。
    """
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    hold = payload.get("_suspended")
    if isinstance(hold, dict):
        from ..platforms.deveco.protocol import suspended_words
        return error_result(suspended_words(hold))
    credits = payload.get("credits")
    if not isinstance(credits, dict):
        return error_result("DevEco Code 额度响应格式异常")
    raw_status = credits.get("status", 200)
    status = (int(raw_status)
              if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool)
              else 200)
    body = credits.get("body") if isinstance(credits.get("body"), dict) else {}
    code = body.get("code")
    # 登录失效：华为账号 token 过期/被拒（与「积分未开通」124002 区分）
    if (_deveco_code_is(code, 401)
            or _deveco_code_is(body.get("errorCode"), 4016)
            or _deveco_code_is(body.get("errorCode"), 5002)
            or (status == 401 and not _deveco_code_is(code, 124002))):
        return error_result("华为账号登录已失效，请重新登录", expired=True)
    not_built = (status in (404, 501)
                 or (status == 401 and _deveco_code_is(code, 124002)))
    disabled = status == 200 and _deveco_code_is(code, 409)
    if not (not_built or disabled):
        if status != 200 or not _deveco_code_is(code, 200):
            message = body.get("message")
            return error_result(
                message if isinstance(message, str) and message.strip()
                else f"DevEco Code 积分接口返回 HTTP {status}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        balance = _num(data.get("availableCredit"))
        if balance is None:
            return error_result("DevEco Code 未返回可用积分余额")
        used = _num(data.get("totalUsedCredit"))
        total = _num(data.get("totalGrantedCredit"))
        has_total = used is not None and total is not None and total > 0
        cap = total if has_total else max(balance, 0.0)
        remaining = max(0.0, balance)
        segments = [{
            "remaining": _r2(remaining),
            "total": _r2(cap),
            "expires_at": None,
            "source": "Credits 积分",
            "kind": "",
            "package_code": "credits",
        }]
        return _base_result(
            remaining=_r2(remaining),
            capacity=_r2(cap),
            used=_r2(used if has_total else max(0.0, cap - remaining)),
            segments=_sort_segments(segments),
            quota_parsed=True,
        )
    # Credits 未开通：改读小时/周/月用量窗口（queryUsageQuota）
    quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
    q_status_raw = quota.get("status", 0)
    q_status = (int(q_status_raw)
                if isinstance(q_status_raw, (int, float))
                and not isinstance(q_status_raw, bool) else 0)
    if q_status < 200 or q_status >= 300:
        return error_result(f"DevEco Code 额度接口返回 HTTP {q_status}")
    q_body = quota.get("body") if isinstance(quota.get("body"), dict) else {}
    data = q_body.get("data") if isinstance(q_body.get("data"), dict) else {}
    segments = []
    total_remaining = total_capacity = total_used = 0.0
    for key, name in (("userHourly", "小时额度"),
                      ("userWeekly", "周额度"),
                      ("userMonthly", "月额度")):
        window = data.get(key)
        if not isinstance(window, dict) or not window.get("enabled"):
            continue
        usage = window.get("usage")
        if not isinstance(usage, dict):
            continue
        used_row = next(iter(usage.values()), None)
        if not isinstance(used_row, dict):
            continue
        total = _num(used_row.get("total"))
        if total is None or total <= 0:
            continue
        used = _num(used_row.get("used")) or 0.0
        remaining = max(0.0, total - used)
        segments.append({
            "remaining": _r2(remaining),
            "total": _r2(total),
            "expires_at": parse_ts(window.get("nextResetTime")) or None,
            "source": name,
            "kind": "",
            "package_code": f"deveco_{key}",
        })
        total_remaining += remaining
        total_capacity += total
        total_used += used
    if not segments:
        return error_result("DevEco Code 未返回任何用量窗口")
    return _base_result(
        remaining=_r2(total_remaining),
        capacity=_r2(total_capacity),
        used=_r2(total_used),
        segments=_sort_segments(segments),
        quota_parsed=True,
    )


# ---------------------------------------------------------------------------
# 路由分发
# ---------------------------------------------------------------------------
def parse(platform: str, payload, enterprise: bool = False) -> dict:
    if platform == "trae":
        return parse_trae(payload)
    if platform in ("workbuddy", "workbuddy-intl"):
        # 国际版与国内版的 get-user-resource 响应同构（data.Response.Data.Accounts）
        return parse_workbuddy_enterprise(payload) if enterprise else parse_workbuddy(payload)
    if platform == "qoder":
        return parse_qoder(payload)
    if platform == "zcode":
        return parse_zcode(payload)
    if platform == "raccoon":
        return parse_raccoon(payload)
    if platform == "loomy":
        return parse_loomy(payload)
    if platform == "dumate":
        return parse_dumate(payload)
    if platform in ("minimax", "minimax-global"):
        return parse_minimax(payload)
    if platform == "doubao":
        return parse_doubao(payload)
    if platform == "codearts":
        return parse_codearts(payload)
    if platform == "deveco":
        return parse_deveco(payload)
    if platform in ("autoclaw", "autoclaw-intl"):
        return parse_autoclaw(payload)
    if platform == "officeace":
        return parse_officeace(payload)
    if platform.startswith("custom:"):
        # 自定义提供商统一走 one-api 风格余额解析（客户端已组合 subscription+usage）
        return parse_oneapi(payload)
    return error_result(f"未知平台: {platform}")
