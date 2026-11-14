"""ZCode 额度查询与活动套餐领取。

额度（``billing/balance``）与领取（``marketing/touch`` 发现 +
``billing/claim``）两个族共用同一套 billing 身份头；区别是 claim 必须携带
阿里云无痕验证参数。桌面端 v3.17 起可领套餐只出现在 banner feed，
``billing/preview`` 仅作 feed 故障时的兜底（见 ``discover_plans``）。

上游响应的包裹层级不统一（实测三种约定），解析一律宽容下钻：

- ``billing/balance``：``data.balances[]``，但先剥最多 4 层 ``data``/``result``
- ``marketing/touch``：``data.deliveries[]``（内嵌 ``claim_zcode_plan`` 动作）
- ``billing/preview``：固定 ``data.plans[]``
- ``client/configs``：``data.configs.captcha``

数值字段同时接受 JSON 数字与**带千分位的数字字符串**；时间戳同时接受
秒/毫秒/ISO8601。
"""
import re
import time

import httpx

from .. import spec as zcode_spec
from . import constants, identity
from .fingerprint import DeviceProfile

# 一次查询要打的上游端点（billing/balance 是主数据源）
TIMEOUT = 25


class ZCodeBillingError(Exception):
    """billing 调用失败（面向用户；``code`` 为上游业务码，缺失为 -1）。

    ``body`` 为业务错误时的原始响应体：1005（场次名额抢空）时上游把**下一
    投放窗口**放在 ``data.plan.ends_at``（秒），这里顺手解析进 ``next_at``
    （毫秒），供 ``quota_exhausted_text`` / ``claim_error_from`` 出文案。
    """

    def __init__(self, message: str, code: int = -1, expired: bool = False,
                 next_at: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.expired = expired          # 凭证失效（须重新授权）
        self.next_at = next_at          # 仅 1005：名额恢复时间（毫秒）
        if self.next_at is None and code == 1005:
            self.next_at = _quota_window_from_body(body)


def _quota_window_from_body(body: dict | None) -> int | None:
    """1005 响应体 → 下一投放窗口毫秒（``data.plan.ends_at``，秒）；缺失 None。

    2026-11-03 实证：场次名额抢空时上游随 1005 带回 ``data.plan``（含下一场
    ``ends_at``）。层级不统一老问题，照旧宽容下钻。
    """
    if not isinstance(body, dict):
        return None
    node = unwrap(body)
    plan = node.get("plan") if isinstance(node, dict) else None
    if not isinstance(plan, dict):
        return None
    ends = parse_ts(plan.get("ends_at"))
    return int(round(ends * 1000)) if ends else None


# ── 解析工具 ────────────────────────────────────────────────────────────────
def unwrap(data, depth: int = 4):
    """剥掉最多 ``depth`` 层 ``data`` / ``result`` 包裹（优先 data）。"""
    cur = data
    for _ in range(depth):
        if not isinstance(cur, dict):
            return cur
        if isinstance(cur.get("data"), (dict, list)):
            cur = cur["data"]
            continue
        if isinstance(cur.get("result"), (dict, list)):
            cur = cur["result"]
            continue
        break
    return cur


def to_number(value):
    """转 float；接受数字字符串（含千分位逗号）；不可转返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def parse_ts(value):
    """解析时间为 Unix 秒；支持秒/毫秒数字、数字字符串、ISO8601。"""
    if value is None or isinstance(value, bool):
        return None
    num = None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return _parse_iso(text)
    if num is None or num != num:
        return None
    if num > 1e12:            # 毫秒
        return num / 1000.0
    if num > 1e9:             # 秒
        return num
    return None


def _parse_iso(text: str):
    iso = text.replace("Z", "+00:00")
    if "T" in iso:
        try:
            from datetime import datetime
            return datetime.fromisoformat(iso).timestamp()
        except (ValueError, OverflowError):
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(text[:len(fmt) + 4].strip(), fmt))
        except (ValueError, OverflowError):
            continue
    return None


# 到期字段候选（顺序即优先级，与参考实现一致）
_EXPIRE_KEYS = ("nextRenewTime", "expireTime", "expire_time", "endTime",
                "end_time", "expireAt", "expiredTime", "validEndTime",
                "expires_at", "expiresAt", "expired_at", "period_end")


def extract_expire(obj) -> float | None:
    """按候选顺序取第一个可解析的到期时间（Unix 秒）。"""
    if not isinstance(obj, dict):
        return None
    for key in _EXPIRE_KEYS:
        if key not in obj:
            continue
        ts = parse_ts(obj.get(key))
        if ts is not None:
            return ts
    return None


# ── 上游调用 ────────────────────────────────────────────────────────────────
def _request(method: str, url: str, headers: dict, *, params=None,
             json_body=None) -> dict:
    """发一次 billing 请求，返回业务体（``code == 0``）；否则抛异常。

    直连（``trust_env=False``）：参考实现实测 claim 走代理出口会被上游以
    「unusual activity」拒绝，直连才稳定。

    **Edge WAF 封锁 hold**（标记见 ``zcode.spec.classify_extra``）：封锁期内
    本层直接快速失败，不发网络请求——签到/领取/额度全走这里，与反代发送前
    的 service 层检查同一口径（上游把 zcode.z.ai 的 gift/start 请求一并停打，
    index.mjs edgeHeld/edgeHeldAnswer）。
    """
    if zcode_spec.edge_held():
        raise ZCodeBillingError(zcode_spec.edge_hold_message())
    try:
        with httpx.Client(timeout=TIMEOUT, trust_env=False) as client:
            res = client.request(method, url, headers=headers, params=params,
                                 json=json_body)
    except httpx.HTTPError as e:
        raise ZCodeBillingError(f"上游网络错误: {e}") from e
    if res.status_code in (401, 403):
        text = (res.text or "").lower()
        # 403 可能是验证码挑战而非凭证失效：先排除再判失效
        if "captcha" not in text and "verify" not in text:
            raise ZCodeBillingError("登录已失效，请重新授权", code=res.status_code,
                                    expired=True)
    if res.status_code == 429:
        # WAF 时段性限流（响应体为空，2026-11-02 实证）。记录冷却期：冷却内
        # ``discover_plans`` / ``preview_plans`` 直接快速失败，不再逐版本候选
        # 硬撞加重 WAF 判定。
        _mark_rate_limited()
        raise ZCodeBillingError("上游限流（HTTP 429），已进入冷却，稍后自动恢复",
                                code=429)
    if res.status_code >= 400:
        # 上游把业务码放在 HTTP 4xx 的 JSON body 里（如 claim 的 1004 不符合
        # 资格、3007 验证码失败，均为 HTTP 400）。先解 body 的 code 再抛，
        # 否则下游 1004/3007 分支与 claim_error_from 全部落空（magpie
        # claimOne 亦按 body code 判定，不看 HTTP 状态）。非 JSON 才退回通用
        # HTTP 错误。
        try:
            err_body = res.json()
        except ValueError:
            err_body = None
        if isinstance(err_body, dict) and err_body.get("code") not in (None, ""):
            code = err_body.get("code")
            # 上游有时把 code 写成字符串（"1004"）；下游 _CLAIM_FAIL /
            # BIZ_AUTH_FAIL 用 int 键，字符串数字统一归一为 int。
            if isinstance(code, str) and code.strip().isdigit():
                code = int(code.strip())
            msg = (err_body.get("msg") or err_body.get("message")
                   or err_body.get("error") or "")
            raise ZCodeBillingError(
                f"上游业务错误 code={code}{(' ' + str(msg)) if msg else ''}"
                f"（HTTP {res.status_code}）",
                code=code, expired=code in constants.BIZ_AUTH_FAIL,
                body=err_body)
        # Edge WAF 封锁页（405 + 空洞 HTML 等，无业务码可解）：签到/领取路径
        # 在这里同样能触发平台级 3 分钟停打（判定与 spec.classify_extra 一致，
        # 上游对封锁页的处理不分端点，见 index.mjs:2721）。
        if zcode_spec.is_edge_block_page(res.status_code, res.text or ""):
            zcode_spec.mark_edge_blocked()
        raise ZCodeBillingError(f"上游 HTTP {res.status_code}: {res.text[:160]}")
    try:
        body = res.json()
    except ValueError:
        raise ZCodeBillingError(f"上游响应非 JSON（HTTP {res.status_code}）") from None
    if not isinstance(body, dict):
        raise ZCodeBillingError("上游响应格式异常")
    code = body.get("code")
    if not constants.business_ok(code):
        msg = body.get("msg") or body.get("message") or body.get("error") or ""
        expired = code in constants.BIZ_AUTH_FAIL
        raise ZCodeBillingError(
            f"上游业务错误 code={code}{(' ' + str(msg)) if msg else ''}",
            code=code, expired=expired, body=body)
    return body


def fetch_balance(token: str, profile: DeviceProfile | None = None,
                  api_key: str = "") -> dict:
    """拉取额度明细：``billing/balance``。

    返回 ``{items, plan_slots, plan_expire, total, used, remaining}``；
    ``items`` 为逐条额度（余额桶），``plan_slots`` 为套餐档位。

    凭证可用 JWT（Plan 通道）或 API Key（回退通道，``api_key`` 非空时优先）。
    """
    # 版本头/UA/URL 参数三处同号（官方客户端同款一致性）
    app_version = billing_app_version(profile)
    headers = (identity.api_key_headers(api_key, profile) if api_key
               else identity.billing_headers(token, profile,
                                             app_version=app_version))
    body = _request("GET", f"{constants.BILLING_BASE}{constants.BILLING_BALANCE_PATH}",
                    headers,
                    params={"app_version": app_version})
    root = unwrap(body)
    return normalize_balance(root if isinstance(root, dict) else {})


def normalize_balance(root: dict, now: float | None = None) -> dict:
    """把 billing/balance 的响应体归一化为前端可渲染的额度结构。

    - ``balances[]`` 每条 = 一个额度桶（``total_units`` / ``used_units`` /
      ``remaining_units``，缺列时按 total-used 兜底）；
    - ``plans[]`` 里 ``status == active`` 的条目 = 套餐档位（带到期时间）；
    - 余额条目用 ``plan_id`` 与套餐档位配对；配不上的归入「其他额度」。

    **时间过滤**（上游 index.mjs:189-225 startPlan / 599-688 giftOf，以
    ``server_time`` 为基准；场次制活动下不过滤会把已结束/未开始场次的桶都
    计入 total/remaining，快照虚高，反代据此漏判零额度）：

    - plan ``ends_at <= now`` 或 ``status == expired`` → 整组剔除（该组
      balances 一并不计；上游 giftOf:609 把 end<=now 的 active 直接标 expired）；
    - 桶 ``expires_at <= now`` → 跳过（桶过了自己的期，giftOf:654）；
    - plan ``starts_at > now``（未开始的场次；上游 notStarted:578-581 除
      expired 外都算未开始）→ 桶不计入 total/remaining，plan 单列 ``pending``。

    ``now`` 缺省时优先取 root 的 ``server_time``（服务端时钟，本地漂移时才是
    真相，startPlan:193 同口径），无则用本机时间。``quota_parsed`` 语义不变。
    """
    balances = root.get("balances")
    plans = root.get("plans")
    quota_parsed = isinstance(balances, list)
    balances = balances if isinstance(balances, list) else []
    plans = plans if isinstance(plans, list) else []

    # 时间基准：优先上游 server_time，兜底本机时间（显式传参供测试与调用方钉定）
    if now is None:
        now = parse_ts(root.get("server_time")) or time.time()

    def _plan_id(raw: dict) -> str:
        return str(raw.get("plan_id") or raw.get("planId") or "").strip()

    def _user_plan_id(raw: dict) -> str:
        return str(raw.get("user_plan_id") or raw.get("userPlanId") or "").strip()

    def _same(x: dict, p: dict) -> bool:
        # 上游 same()（index.mjs:194/612）：优先 user_plan_id 配对，缺了才看 plan_id
        ux, px = _user_plan_id(x), _user_plan_id(p)
        if ux and px:
            return ux == px
        return _plan_id(x) == _plan_id(p)

    # 场次状态分类：over（已结束，整组剔除）/ pending（未开始）/ live（在场）
    plan_states: list[tuple[dict, str]] = []
    for raw in plans:
        if not isinstance(raw, dict):
            continue
        st = str(raw.get("status") or "").strip().lower()
        end = parse_ts(raw.get("ends_at"))
        start = parse_ts(raw.get("starts_at"))
        if st == "expired" or (end is not None and end <= now):
            state = "over"
        elif start is not None and start > now:
            state = "pending"
        else:
            state = "live"
        plan_states.append((raw, state))

    # 未开始的场次单独列出（按开场时间升序；giftOf:627-629），桶先不计——
    # 反代零额度判定只看在场场次，等待开场由签到复读（scheduler）跟进。
    pending = sorted(
        ({"name": str(raw.get("name") or _plan_id(raw) or "套餐").strip(),
          "starts_at": parse_ts(raw.get("starts_at"))}
         for raw, state in plan_states if state == "pending"),
        key=lambda p: p["starts_at"] or 0.0)

    slots: list[dict] = []
    slot_by_pid: dict[str, dict] = {}
    for raw, state in plan_states:
        if state != "live":
            continue
        # 与旧口径一致：档位只收 active/空 status（未知状态不建档位，其桶仍按
        # 原样计入 loose，不在本次过滤范围内）
        if str(raw.get("status") or "").lower() not in ("active", ""):
            continue
        pid = _plan_id(raw)
        ends = parse_ts(raw.get("ends_at"))
        slot = {
            "name": str(raw.get("name") or pid or "套餐").strip(),
            "plan_id": pid,
            "expires_at": ends or extract_expire(raw),
            "total": 0.0, "used": 0.0, "remaining": 0.0,
            "segments": [],
        }
        slots.append(slot)
        if pid:
            slot_by_pid[pid] = slot

    loose: list[dict] = []
    total = used = remaining = 0.0
    for raw in balances:
        if not isinstance(raw, dict):
            continue
        expires = extract_expire(raw)
        if expires is not None and expires <= now:
            continue    # 桶已过期（自己的期已过）：跳过，不计数不展示
        # 桶归属的场次已结束/未开始：整组不计入（上游 giftOf:615-623/651-654）
        owner = next((state for plan, state in plan_states if _same(raw, plan)),
                     None)
        if owner is not None and owner != "live":
            continue
        item_total = to_number(raw.get("total_units")) or 0.0
        item_used = to_number(raw.get("used_units")) or 0.0
        item_remaining = to_number(raw.get("remaining_units"))
        if item_remaining is None:
            item_remaining = to_number(raw.get("available_units"))
        if item_remaining is None:
            item_remaining = max(0.0, item_total - item_used)
        name = (raw.get("show_name") or raw.get("name") or raw.get("model")
                or raw.get("entitlement_id") or raw.get("plan_id") or "额度")
        unit = str(raw.get("unit_type") or raw.get("meter") or "quota")
        segment = {
            "remaining": item_remaining, "total": item_total, "used": item_used,
            "expires_at": expires, "source": str(name), "kind": unit,
            "package_code": str(raw.get("plan_id") or raw.get("entitlement_id") or ""),
        }
        total += item_total
        used += item_used
        remaining += item_remaining
        pid = str(raw.get("plan_id") or raw.get("planId")
                  or raw.get("entitlement_id") or "").strip()
        slot = slot_by_pid.get(pid)
        if slot is None:
            loose.append(segment)
        else:
            slot["segments"].append(segment)

    for slot in slots:
        slot["total"] = round(sum(s["total"] for s in slot["segments"]), 4)
        slot["used"] = round(sum(s["used"] for s in slot["segments"]), 4)
        slot["remaining"] = round(sum(s["remaining"] for s in slot["segments"]), 4)

    plan_expire = None
    for slot in slots:
        if slot["expires_at"] and (plan_expire is None
                                   or slot["expires_at"] > plan_expire):
            plan_expire = slot["expires_at"]

    return {
        "items": [s for slot in slots for s in slot["segments"]] + loose,
        "plan_slots": slots,
        "plan_expire": plan_expire,
        "quota_parsed": quota_parsed,
        # 未开始的场次（starts_at 在未来）：不计额度，供展示/排障参考
        "pending": pending,
        # 总量保留**原始浮点精度**（不 round）：反代侧要按「剩余 token ≤ 阈值」
        # 判定确凿耗尽，四舍五入会把 0.00005 这类微小余额抹成 0 造成误冻结。
        # 展示层（credit_parse.parse_zcode）自己会 _r2，这里不替它决定精度。
        "total": total,
        "used": used,
        "remaining": remaining,
    }


# ── 活动套餐领取 ────────────────────────────────────────────────────────────
_CLAIM_FAIL = {
    1001: "套餐不存在",
    1002: "活动已结束或套餐暂不可领取",
    1003: "该套餐已经领取过",
    1004: "不符合领取条件",
    # 场次名额抢空（"The claim quota for this plan has run out."）：整场名额池
    # 几分钟内被抢空（2026-11-03 实证 23:00 场 ~23:20 抢完），不是当日额度
    1005: "本期名额已被抢完",
    3001: "领取参数错误，请刷新后重试",
    3007: "验证码校验失败，请重试",
    401: "请先登录后再领取",
}


def _next_window_text(next_at: int) -> str:
    """1005 带窗口时的补充文案：下一投放窗口的本地时间。"""
    ts = time.strftime("%m-%d %H:%M", time.localtime(next_at / 1000))
    return f"{_CLAIM_FAIL[1005]}，下一窗口 {ts}"


def quota_exhausted_text(name: str, exc: ZCodeBillingError) -> str:
    """签到失败条目的 1005 文案：名额按场次投放，抢空后带下一窗口。"""
    if exc.next_at:
        return f"{name}（{_next_window_text(exc.next_at)}）"
    return f"{name}（{_CLAIM_FAIL[1005]}）"


# ── 官方最新版本号（自动跟随，防版本门槛再杀）───────────────────────────────
_LATEST_TIMEOUT = 10
_latest_version_cache: dict = {"at": 0.0, "ok": False, "value": None}
_LATEST_TTL = 6 * 3600        # 成功缓存 6 小时（版本一天至多变几次，足够新鲜）
_LATEST_FAIL_TTL = 600        # 失败短缓存 10 分钟：端点抖动时不每轮签到都重打

_PLATFORM_MAP = {"win32": "windows", "windows": "windows", "darwin": "darwin",
                 "macos": "darwin", "linux": "linux"}
_ARCH_MAP = {"x64": "x86_64", "x86_64": "x86_64", "amd64": "x86_64",
             "arm64": "aarch64", "aarch64": "aarch64", "ia32": "x86", "x86": "x86"}


def _manifest_platform(profile: DeviceProfile | None) -> str:
    """DeviceProfile → 官方 manifest 的 platform 参数（客户端同款映射）。"""
    plat, arch = ((profile.platform, profile.arch) if profile
                  else ("win32", "x64"))
    return (f"{_PLATFORM_MAP.get(plat, 'windows')}-"
            f"{_ARCH_MAP.get(arch, 'x86_64')}")


def _manifest_version(profile: DeviceProfile | None, channel: str) -> str | None:
    """拉一个更新通道的 manifest 并解析 ``version:``（失败/异常返回 None）。"""
    try:
        with httpx.Client(timeout=_LATEST_TIMEOUT, trust_env=False) as client:
            res = client.get(constants.RELEASES_MANIFEST_URL,
                             params={"platform": _manifest_platform(profile),
                                     "channel": channel})
        if res.status_code < 400:
            m = re.search(r"^version:\s*[\"']?(\d+(?:\.\d+){1,3})", res.text,
                          re.MULTILINE)
            if m:
                parts = m.group(1).split(".")
                # 服务端只认三段版本号（TraeSign 实证四段返回空活动）
                return ".".join(parts[:3])
    except (httpx.HTTPError, OSError):
        pass
    return None


def _max_semver(versions: list[str]) -> str | None:
    """按数值段取最高版本号（空列表返回 None）。"""
    if not versions:
        return None
    return max(versions, key=lambda v: tuple(int(p) for p in v.split(".")))


def latest_client_version(profile: DeviceProfile | None = None) -> str | None:
    """官方最新桌面端版本号，取自官方检查更新端点（免鉴权）。

    ``GET /api/v1/releases/electron/manifest``（与官方桌面端「检查更新」同一
    来源，app.asar 实证）响应 YAML 首行 ``version: x.y.z``。preview 活动可见
    性按版本门槛过滤，用它跟随官方新版，避免钉死版本再度落后。

    **双通道取最大**（2026-11-03 实证：stable=3.16.3 时 preview=3.17.2，preview
    通道恒领先）：同时查 stable（channel=1）与 preview（channel=3），取 semver
    最高——版本门槛抬到 preview 档时不再落后；单通道失败回退另一通道结果。

    成功缓存 6 小时，失败返回 None 并短缓存 10 分钟；**任何异常都不上抛**，
    调用方（``preview_plans``）自然回退钉定版本。⚠️ GitHub 仓库 tags 落后于
    闭源桌面端，不要改用 GitHub 当版本源。
    """
    now = time.time()
    cache = _latest_version_cache
    if cache["ok"] and now - cache["at"] < _LATEST_TTL:
        return cache["value"]
    if not cache["ok"] and now - cache["at"] < _LATEST_FAIL_TTL:
        return None
    versions = [v for v in (_manifest_version(profile, "1"),
                            _manifest_version(profile, "3")) if v]
    version = _max_semver(versions)
    cache.update({"at": now, "ok": version is not None, "value": version})
    return version


# preview 活动可见性按 app_version 门槛过滤（2026-10-24 实证 3.14.4 看不到
# 1024 活动），钉死的 CLIENT_APP_VERSION 迟早再落后。策略：官方最新版优先
# （``latest_client_version``，双通道自动跟随），命中即缓存；钉定版本与高版本
# 兜底仅作 manifest 不可达时的降级。
_version_cache: dict = {"working": ""}

# preview 结论按轮共享（2026-11-02 实证：版本梯子逐账号各打一遍，4 账号 5 秒
# 内 ~16 发 preview 触发 WAF 429，惩罚窗口小时级）。一轮内首个账号打满版本
# 梯子，结论（命中版本 / 全空）共享给后续账号——它们只补一发复核；TTL 过期
# 后重新打满（活动按场次投放，窗口不能太长）。
_preview_round_cache: dict = {"at": 0.0, "ok_version": ""}
_ROUND_TTL = 600
_CANDIDATE_PACING = 1.5              # 完整梯子候选间节流（防 WAF 429）

# WAF 限流冷却（模块级，跨账号共享——429 是 WAF 对出口的判定，不限账号）。
# 冷却内 preview/claim 直接快速失败，等冷却结束再恢复真实请求。
_rate_limit_until: list = [0.0]
_RATE_LIMIT_COOLDOWN = 30 * 60       # 30 分钟冷却（时段性限流的观察值）


def _mark_rate_limited() -> None:
    """记录一次 429：冷却起点从现在起算（连续 429 会顺延）。"""
    _rate_limit_until[0] = time.time() + _RATE_LIMIT_COOLDOWN


def is_rate_limited() -> bool:
    """当前是否处于 WAF 限流冷却期（供签到/反代侧提前短路）。

    feed（v3.17 主发现源）与 preview 兜底共用这一冷却，避免 429 后继续
    发真实请求加深出口级惩罚。
    """
    return time.time() < _rate_limit_until[0]


def billing_app_version(profile: DeviceProfile | None = None) -> str:
    """billing 族（feed/preview/claim/balance/configs/activation）应发送的版本。

    **官方 manifest 最新版优先**（``latest_client_version``，双通道、6 小时
    缓存），不可达时回退钉定 ``CLIENT_APP_VERSION``。官方客户端升级后领取
    门槛会跟着抬（1004 全员拒绝形态，11-04 六账号实证；2026-11-14 实测官方
    最新 3.18.2 时钉死 3.17.2 领取被拒），bill 族必须跟版而非钉死。聊天着装
    路径不跟版（3.17.2 校准，勿动）。
    """
    try:
        latest = latest_client_version(profile)
    except Exception:   # 防御：版本解析永远不阻断签到
        latest = None
    return latest or constants.CLIENT_APP_VERSION


def _preview_once(token: str, profile: DeviceProfile | None,
                  app_version: str) -> list[dict]:
    body = _request(
        "GET", f"{constants.BILLING_BASE}{constants.BILLING_PREVIEW_PATH}",
        identity.billing_headers(token, profile, app_version=app_version),
        params={"app_version": app_version,
                "platform": profile.platform_full if profile else constants.CLIENT_PLATFORM})
    data = body.get("data")
    raw_plans = (data or {}).get("plans") if isinstance(data, dict) else None
    if not isinstance(raw_plans, list):
        raw_plans = unwrap(body).get("plans") if isinstance(unwrap(body), dict) else []
    plans = [p for p in (parse_plan(r) for r in (raw_plans or [])) if p]
    plans.sort(key=lambda p: (-p["priority"], p["plan_id"]))
    return plans


def _ladder_candidates(profile: DeviceProfile | None) -> list[str]:
    """完整版本梯子：官方最新版 → 上轮命中 → 钉定版本 → 高版本兜底（去重）。"""
    try:
        latest = latest_client_version(profile)
    except Exception:   # 防御：版本解析永远不阻断签到
        latest = None
    candidates: list[str] = []
    for v in (latest, _version_cache["working"], constants.CLIENT_APP_VERSION,
              *constants.APP_VERSION_FALLBACKS):
        if v and v not in candidates:
            candidates.append(v)
    return candidates


def preview_plans(token: str, profile: DeviceProfile | None = None) -> list[dict]:
    """拉取当前可领套餐（**免验证码**），按优先级降序。

    活动可见性按 app_version 门槛过滤，候选为完整版本梯子（``_ladder_candidates``）。
    请求预算控制（2026-11-02 实证逐账号打满梯子会撞 WAF 429）：

    - 冷却期（``is_rate_limited()``）内直接抛 429 错误，不发真实请求；
    - **结论按轮共享**（``_preview_round_cache``，TTL ``_ROUND_TTL``）：一轮内
      首个账号打满梯子（候选间 ``_CANDIDATE_PACING`` 节流），后续账号只补一发
      复核（命中版本直接复验，全空结论用梯子首候选探新场次）；TTL 过期重新
      打满——活动按场次投放，窗口不能太长。
    """
    if is_rate_limited():
        raise ZCodeBillingError("上游限流冷却中，跳过本轮检查", code=429)
    now = time.time()
    if now - _preview_round_cache["at"] < _ROUND_TTL:
        # 同轮：只补一发。命中版本直接复验；全空结论用首候选探新场次。
        version = (_preview_round_cache["ok_version"]
                   or _ladder_candidates(profile)[0])
        plans = _preview_once(token, profile, version)
        if plans:
            _version_cache["working"] = version
            _preview_round_cache.update({"at": time.time(), "ok_version": version})
        return plans
    # 新一轮：打满版本梯子，结论入轮缓存
    hit_version, plans = "", []
    for i, v in enumerate(_ladder_candidates(profile)):
        if i:
            time.sleep(_CANDIDATE_PACING)
        plans = _preview_once(token, profile, v)
        if plans:
            hit_version = v
            break
    if hit_version:
        _version_cache["working"] = hit_version
    _preview_round_cache.update({"at": now, "ok_version": hit_version})
    return plans


# ── v3.17 marketing/touch 发现源 ────────────────────────────────────────────
# 桌面端 v3.17 起可领套餐只出现在 banner feed，preview 恒空。feed 的 seq 只
# 用于服务端日志定位（不改变投放判断），按客户端形态每个进程从 0 自增；一轮
# 签到只问一次（magpie packages/zcode 0.1.50 index.mjs:771、#676）。
_touch_seq: list = [0]


def _walk_claim_actions(node, ids: list[str], plans: list[dict],
                        depth: int = 0) -> None:
    """递归从 feed 节点收集 ``claim_zcode_plan`` 的 plan_id 与套餐详情。

    banner 结构层级不固定（按钮可能嵌在 banner 内层），故按 magpie 同款做
    深度优先遍历（深度上限 12），不依赖具体路径。``zcode_plan`` 若带
    entitlements（官方 fixture 有完整授权项），复用 ``parse_plan`` 解析，
    让签到日志能显示实际领取额度。
    """
    if depth > 12:
        return
    if isinstance(node, list):
        for item in node:
            _walk_claim_actions(item, ids, plans, depth + 1)
        return
    if not isinstance(node, dict):
        return
    if node.get("type") == constants.CLAIM_ACTION:
        args = node.get("args")
        plan_id = str(args.get("plan_id") or "").strip() if isinstance(args, dict) else ""
        if plan_id:
            ids.append(plan_id)
    plan = node.get("zcode_plan")
    if isinstance(plan, dict):
        parsed = parse_plan(plan)
        if parsed:
            plans.append(parsed)
    for value in node.values():
        if isinstance(value, (dict, list)):
            _walk_claim_actions(value, ids, plans, depth + 1)


def touch_plans(body: dict) -> list[dict] | None:
    """解析 feed 响应 → 可领套餐列表（形状与 ``parse_plan`` 一致）。

    - ``[]``：feed 读到了但当前无投放（``deliveries`` 缺失或为空）；
    - ``None``：feed 不可读（响应非 dict / ``deliveries`` 非列表）——调用方
      可据此决定是否回退旧链路，不能当成「无可领套餐」。
    """
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    deliveries = data.get("deliveries") if isinstance(data, dict) else None
    if deliveries is None:
        deliveries = body.get("deliveries")  # 兼容无 data 包裹
    if deliveries is None:
        return []
    if not isinstance(deliveries, list):
        return None
    out: list[dict] = []
    for delivery in deliveries:
        ids: list[str] = []
        details: list[dict] = []
        _walk_claim_actions(delivery, ids, details)
        by_id = {p["plan_id"]: p for p in details}
        for plan_id in ids:
            if any(p["plan_id"] == plan_id for p in out):
                continue
            # 优先用 banner 自带的 zcode_plan 详情（含授权项）；缺失时
            # 至少保留 plan_id，让签到仍能发起领取。
            out.append(by_id.get(plan_id)
                       or {"plan_id": plan_id, "name": plan_id,
                           "description": "", "priority": 0, "grants": []})
    return out


def _touch_once(token: str, profile: DeviceProfile | None) -> list[dict] | None:
    """打一次 marketing/touch feed（v3.17 官方形态头），返回可领套餐。

    ``None`` 表示 feed 响应不可读（区别于「读到了但无投放」的空列表）。
    """
    seq = _touch_seq[0]
    _touch_seq[0] += 1
    # feed 的语言只认官方客户端的两个 UI 语言 zh-CN / en-US（magpie
    # clientLanguage 实证），本机 profile 的 zh-Hans-CN 之类需先归一。
    raw_lang = (profile.language if profile else "") or "zh-CN"
    language = "zh-CN" if str(raw_lang).lower().startswith("zh") else "en-US"
    headers = identity.billing_headers(
        token, profile,
        extra={"Accept": "application/json",
               "X-Client-Language": language},
        # feed 按客户端版本卡投放：跟官方最新版（官方客户端升级即跟随）
        app_version=billing_app_version(profile))
    body = _request("GET", constants.ZCODE_ORIGIN + constants.MARKETING_TOUCH_PATH,
                    headers, params={"seq": seq})
    return touch_plans(body)


def discover_plans(token: str, profile: DeviceProfile | None = None) -> list[dict]:
    """当前可领套餐的统一入口：**v3.17 feed 独任，preview 仅故障兜底**。

    桌面端 v3.17 起可领套餐只出现在 marketing/touch feed（banner 专属
    WEEKEND / GLOBAL BUILD 等），preview 已不再返回这些活动。故：

    - feed 正常读到（含「无投放」的空结果）即定案，**不再打 preview**——
      每账号每轮只发一发请求，正是避免旧版逐账号版本梯子撞 WAF 429 的关键；
    - 仅当 feed 请求失败 / 响应不可读时回退 ``preview_plans``（保留按轮共享、
      版本梯子与 429 冷却），保证旧形态客户端下签到不至于完全失效。

    WAF 冷却期内直接快速失败；429 / 凭证失效等业务异常原样上抛，由调用方
    按既有语义处理。
    """
    if is_rate_limited():
        raise ZCodeBillingError("上游限流冷却中，跳过本轮检查", code=429)
    try:
        plans = _touch_once(token, profile)
    except ZCodeBillingError:
        raise                       # 429 / 凭证失效：不掩盖，交调用方处理
    except Exception:
        plans = None                # 防御：解析异常按「不可读」处理
    if plans is not None:
        return plans
    return preview_plans(token, profile)


def parse_plan(raw) -> dict | None:
    """提取可领取套餐（plan_id / 名称 / 描述 / 优先级 / 授权项）。"""
    if not isinstance(raw, dict):
        return None
    plan_id = str(raw.get("plan_id") or raw.get("planId") or "").strip()
    if not plan_id:
        return None
    grants = []
    for ent in raw.get("entitlements") or []:
        if not isinstance(ent, dict):
            continue
        if ent.get("meter") != "model_usage" or ent.get("unit_type") != "token":
            continue
        name = str(ent.get("show_name") or ent.get("showName") or "").strip()
        if not name:
            continue
        grants.append({
            "name": name,
            "units": to_number(ent.get("grant_units") or ent.get("grantUnits")) or 0.0,
            "period": str(ent.get("period") or "one_time"),
        })
    return {
        "plan_id": plan_id,
        "name": str(raw.get("name") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "priority": int(to_number(raw.get("priority")) or 0),
        "grants": grants,
    }


def claim_plan(token: str, plan_id: str, verify_param: str,
               verify_region: str = "", profile: DeviceProfile | None = None,
               skip_captcha: bool = False) -> dict:
    """提交领取（**必须携带验证码参数**），返回生效窗口等结果。

    ``verify_param`` 为空时直接拒绝（上游缺该头即使验证码有效也回 3007）。
    例外：``skip_captcha=True``（claim 门禁判定 ``configs.captcha`` 缺失 =
    无校验，上游 0.1.61 ``claimNeedsCaptcha`` false 分支——官方读到 null 就
    不带验签头直发）。
    """
    param = (verify_param or "").strip()
    if not param and not skip_captcha:
        raise ZCodeBillingError("缺少验证码参数，请先完成人机验证")
    extra = {constants.CAPTCHA_HEADER: param} if param else {}
    if param and verify_region and verify_region.strip():
        region = verify_region.strip()
        # 两个 region 头名都带：zcode2api / zcode-switch 实证主名，TraeSign
        # （2026-10-23）用备用名 ``Verify-Region`` 且实测可用——上游读哪个都对上
        extra[constants.CAPTCHA_REGION_HEADER] = region
        extra[constants.CAPTCHA_REGION_HEADER_ALT] = region
    body = _request("POST", f"{constants.BILLING_BASE}{constants.BILLING_CLAIM_PATH}",
                    identity.billing_headers(token, profile, extra=extra,
                                             app_version=billing_app_version(profile)),
                    json_body={"plan_id": plan_id})
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
    return {
        "plan_id": plan_id,
        "starts_at": parse_ts(plan.get("starts_at")),
        "ends_at": parse_ts(plan.get("ends_at")),
        "server_time": parse_ts(data.get("server_time")),
    }


def claim_error_from(exc: ZCodeBillingError, plan_id: str = "") -> dict:
    """把 billing 异常翻译成前端可用的领取失败回执。"""
    message = _CLAIM_FAIL.get(exc.code, exc.message)
    next_at = None
    if exc.code == 1005 and exc.next_at:
        next_at = exc.next_at
        message = _next_window_text(exc.next_at)
    return {"plan_id": plan_id, "ok": False, "code": exc.code,
            "message": message, "next_at": next_at, "expired": exc.expired}


# ── 验证码配置 ──────────────────────────────────────────────────────────────
_config_cache: dict = {"at": 0.0, "value": None}
_CONFIG_TTL = 600


def client_configs(timeout: float = 15) -> dict | None:
    """拉取客户端配置（``client/configs`` → ``data.configs``），原样返回。

    对齐上游 ``clientConfigs``（0.1.61 L1957-1973）：带 ``app_version`` 与
    ``platform`` 参数（官方按平台发不同配置）；结果缓存 10 分钟。读取失败
    **不缓存不兜底**，返回 None——「读不到」与「读到没有」是两回事，
    claim 门禁（``claim_guard_state``）靠这个区分三态。
    """
    now = time.time()
    if _config_cache["value"] is not None and now - _config_cache["at"] < _CONFIG_TTL:
        return _config_cache["value"]
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            res = client.get(constants.CLIENT_CONFIGS_URL,
                             params={"app_version": billing_app_version(),
                                     "platform": constants.CLIENT_PLATFORM})
            if res.status_code >= 400:
                return None
            node = ((res.json().get("data") or {}).get("configs"))
        if not isinstance(node, dict):
            return None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    _config_cache.update({"at": now, "value": node})
    return node


def captcha_config(timeout: float = 15) -> dict:
    """拉取验证码配置（``client/configs`` → ``data.configs.captcha``，免鉴权）。

    失败回退内置默认值（验证码求解器需要 scene/region 现货，读不到也得有
    可用参数——这与 claim 门禁的保守语义不同，见 ``claim_guard_state``）。
    缓存复用 ``client_configs`` 的 10 分钟 TTL。
    """
    value = dict(constants.CAPTCHA_DEFAULTS)
    captcha = (client_configs(timeout=timeout) or {}).get("captcha")
    if isinstance(captcha, dict) and captcha.get("sceneId"):
        value.update({k: captcha[k] for k in captcha
                      if k in ("enabled", "prefix", "region", "sceneId")})
    return value


def claim_guard_state(timeout: float = 8) -> bool | None:
    """ZCode 是否对 claim 开着安全校验——**三态**（对齐上游 0.1.61
    ``claimNeedsCaptcha`` L793-818 的判据与后果）。

    - ``False``：``configs.captcha`` 缺失/null —— 无校验，领取**不带验签头**
      直发（官方读到 null 就这么发）；
    - ``None``：配置端点读不到 / captcha 形态看不懂 —— 未知，**不提交领取**
      （官方把整轮标为「校验读不到」，下轮再问）；
    - ``True``：``enabled !== false`` —— 有校验，只有官方 App 能隐式过验，
      外部求解器两区都过不了（11-03/11-07 多账号实证：每天问、天天 3007）。

    误判「无校验」会天天空撞 3007；误判「有校验」只损失领取机会——但上游
    0.1.61 把「读不到」从保守判有改成显式报错（下轮重试）、「缺失」改成
    直领，本实现按上游口径走。
    """
    try:
        configs = client_configs(timeout=timeout)
    except Exception:
        return None
    if configs is None:
        return None
    k = configs.get("captcha")
    if k is None:
        return False
    if not isinstance(k, dict) or isinstance(k, list):
        return None
    return k.get("enabled") is not False


# ── 激活上报（活动套餐投放资格信号）────────────────────────────────────────
def report_activation(user_id: str, profile: DeviceProfile, element: str,
                      timeout: float = 10) -> None:
    """上报官方客户端激活事件（``app_launch`` / ``app_daily_active``）。

    上游事件端点不校验登录态（无需 Authorization）。失败抛异常，调用方决定
    是否阻断（本服务一律 best-effort，不阻断领取）。
    """
    import uuid as _uuid
    body = {
        "event_id": str(_uuid.uuid4()),
        "client_timezone": profile.timezone,
        "client_language": profile.language,
        "element_name": element,
        "event_region": "app",
        "event_type": "view",
        "event_text": "",
        "event_extra_detail": {},
        "user_id": user_id,
        "screen_resolution": profile.screen,
        "app_version": billing_app_version(profile),
        "device_os_category": profile.os_category,
        "device_os_version": profile.os_version,
        "device_mid": profile.device_mid,
        "mac_id": "",
        "marketing_params": "{}",
    }
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        res = client.post(constants.EVENT_REPORT_URL,
                          headers={"Content-Type": "application/json"}, json=body)
    if res.status_code >= 400:
        raise ZCodeBillingError(f"激活上报 HTTP {res.status_code}")
    payload = _safe_json(res.text) or {}
    if payload.get("code") not in (None, 0):
        raise ZCodeBillingError(f"激活上报业务码异常（code={payload.get('code')}）")


def _safe_json(text: str):
    import json
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None
