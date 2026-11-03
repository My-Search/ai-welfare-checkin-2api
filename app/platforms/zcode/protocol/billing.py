"""ZCode 额度查询与活动套餐领取。

额度（``billing/balance``）与领取（``billing/preview`` + ``billing/claim``）
两个族共用同一套 billing 身份头；区别是 claim 必须携带阿里云无痕验证参数。

上游响应的包裹层级不统一（实测三种约定），解析一律宽容下钻：

- ``billing/balance``：``data.balances[]``，但先剥最多 4 层 ``data``/``result``
- ``billing/preview``：固定 ``data.plans[]``
- ``client/configs``：``data.configs.captcha``

数值字段同时接受 JSON 数字与**带千分位的数字字符串**；时间戳同时接受
秒/毫秒/ISO8601。
"""
import re
import time

import httpx

from . import constants, identity
from .fingerprint import DeviceProfile

# 一次查询要打的上游端点（billing/balance 是主数据源）
TIMEOUT = 25


class ZCodeBillingError(Exception):
    """billing 调用失败（面向用户；``code`` 为上游业务码，缺失为 -1）。"""

    def __init__(self, message: str, code: int = -1, expired: bool = False,
                 next_at: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.expired = expired          # 凭证失效（须重新授权）
        self.next_at = next_at          # 仅 1005：名额恢复时间（毫秒）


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
    """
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
        # ``preview_plans`` 直接快速失败，不再逐版本候选硬撞加重 WAF 判定。
        _mark_rate_limited()
        raise ZCodeBillingError("上游限流（HTTP 429），已进入冷却，稍后自动恢复",
                                code=429)
    if res.status_code >= 400:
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
            code=code, expired=expired)
    return body


def fetch_balance(token: str, profile: DeviceProfile | None = None,
                  api_key: str = "") -> dict:
    """拉取额度明细：``billing/balance``。

    返回 ``{items, plan_slots, plan_expire, total, used, remaining}``；
    ``items`` 为逐条额度（余额桶），``plan_slots`` 为套餐档位。

    凭证可用 JWT（Plan 通道）或 API Key（回退通道，``api_key`` 非空时优先）。
    """
    headers = (identity.api_key_headers(api_key, profile) if api_key
               else identity.billing_headers(token, profile))
    body = _request("GET", f"{constants.BILLING_BASE}{constants.BILLING_BALANCE_PATH}",
                    headers,
                    params={"app_version": constants.CLIENT_APP_VERSION})
    root = unwrap(body)
    return normalize_balance(root if isinstance(root, dict) else {})


def normalize_balance(root: dict) -> dict:
    """把 billing/balance 的响应体归一化为前端可渲染的额度结构。

    - ``balances[]`` 每条 = 一个额度桶（``total_units`` / ``used_units`` /
      ``remaining_units``，缺列时按 total-used 兜底）；
    - ``plans[]`` 里 ``status == active`` 的条目 = 套餐档位（带到期时间）；
    - 余额条目用 ``plan_id`` 与套餐档位配对；配不上的归入「其他额度」。

    另输出 ``quota_parsed``：**``balances`` 键是否真实存在**（list，可为空）。
    这是「结构合法的额度响应」与「上游字段漂移/解析降级」的唯一可区分点：
    账号真的没有额度时上游正常回 ``balances: []``（或全 0 的桶），而字段漂移时
    该键整个缺失、被兜底成空列表——两者算出的 total/remaining 都是 0，但语义
    完全不同。反代侧据此判断「确凿 0 额度」能否成立（见
    ``credit_parse.parse_zcode`` 与 ``pool._has_quota_evidence``）。
    """
    balances = root.get("balances")
    plans = root.get("plans")
    quota_parsed = isinstance(balances, list)
    balances = balances if isinstance(balances, list) else []
    plans = plans if isinstance(plans, list) else []

    slots: list[dict] = []
    slot_by_pid: dict[str, dict] = {}
    for raw in plans:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("status") or "").lower() not in ("active", ""):
            continue
        pid = str(raw.get("plan_id") or raw.get("planId") or "").strip()
        slot = {
            "name": str(raw.get("name") or pid or "套餐").strip(),
            "plan_id": pid,
            "expires_at": extract_expire(raw),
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
        expires = extract_expire(raw)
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
    1005: "今日领取名额已用完",
    3001: "领取参数错误，请刷新后重试",
    3007: "验证码校验失败，请重试",
    401: "请先登录后再领取",
}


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


def latest_client_version(profile: DeviceProfile | None = None) -> str | None:
    """官方最新桌面端版本号，取自官方检查更新端点（免鉴权）。

    ``GET /api/v1/releases/electron/manifest?platform=windows-x86_64&channel=1``
    响应 YAML 首行 ``version: x.y.z``（与官方桌面端「检查更新」同一来源，
    app.asar 实证）。preview 活动可见性按版本门槛过滤，用它跟随官方新版，
    避免钉死版本再度落后。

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
    version = None
    try:
        with httpx.Client(timeout=_LATEST_TIMEOUT, trust_env=False) as client:
            res = client.get(constants.RELEASES_MANIFEST_URL,
                             params={"platform": _manifest_platform(profile),
                                     "channel": "1"})
        if res.status_code < 400:
            m = re.search(r"^version:\s*[\"']?(\d+(?:\.\d+){1,3})", res.text,
                          re.MULTILINE)
            if m:
                parts = m.group(1).split(".")
                # 服务端只认三段版本号（TraeSign 实证四段返回空活动）
                version = ".".join(parts[:3])
    except (httpx.HTTPError, OSError):
        pass
    cache.update({"at": now, "ok": version is not None, "value": version})
    return version


# preview 活动可见性按 app_version 门槛过滤（2026-10-24 实证 3.14.4 看不到
# 1024 活动），钉死的 CLIENT_APP_VERSION 迟早再落后。策略：官方最新版优先
# （``latest_client_version``，自动跟随），命中即缓存；钉定版本与高版本兜底
# 仅作 manifest 不可达时的降级。无活动是稳态，代价只是稳态下多 3-4 次轻量
# GET（签到频率低，可接受）。
_version_cache: dict = {"working": ""}

# WAF 限流冷却（模块级，跨账号共享——429 是 WAF 对出口的判定，不限账号）。
# 冷却内 preview/claim 直接快速失败，等冷却结束再恢复真实请求。
_rate_limit_until: list = [0.0]
_RATE_LIMIT_COOLDOWN = 30 * 60       # 30 分钟冷却（时段性限流的观察值）


def _mark_rate_limited() -> None:
    """记录一次 429：冷却起点从现在起算（连续 429 会顺延）。"""
    _rate_limit_until[0] = time.time() + _RATE_LIMIT_COOLDOWN


def is_rate_limited() -> bool:
    """当前是否处于 WAF 限流冷却期（供签到/反代侧提前短路）。"""
    return time.time() < _rate_limit_until[0]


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


def preview_plans(token: str, profile: DeviceProfile | None = None) -> list[dict]:
    """拉取当前可领套餐（**免验证码**），按优先级降序。

    活动可见性按 app_version 门槛过滤：候选依次为**官方最新版**（自动跟随）
    → 上次命中版本（缓存）→ 钉定版本，返回首个非空结果并缓存该版本。

    请求预算控制（2026-11-02 实证稳态下逐版本候选会撞 WAF 429）：

    - 冷却期（``is_rate_limited()``）内直接抛 429 错误，不发真实请求；
    - 高版本兜底列表（``APP_VERSION_FALLBACKS``）不再逐个硬试——只有
      ``latest_client_version`` 失败时才取兜底列表的**第一个**作为候选，
      单轮 preview 至多 2 次真实请求（最新版 + 缓存/钉定版）。
    """
    if is_rate_limited():
        raise ZCodeBillingError("上游限流冷却中，跳过本轮检查", code=429)
    candidates: list[str] = []
    latest = None
    try:
        latest = latest_client_version(profile)
    except Exception:   # 防御：版本解析永远不阻断签到
        latest = None
    if latest is None:
        # manifest 不可达：只补一个高版本兜底，不再逐个硬试（见 docstring）
        latest = constants.APP_VERSION_FALLBACKS[0]
    for v in (latest, _version_cache["working"], constants.CLIENT_APP_VERSION):
        if v and v not in candidates:
            candidates.append(v)
    for v in candidates:
        plans = _preview_once(token, profile, v)
        if plans:
            _version_cache["working"] = v
            return plans
    return []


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
               verify_region: str = "", profile: DeviceProfile | None = None) -> dict:
    """提交领取（**必须携带验证码参数**），返回生效窗口等结果。

    ``verify_param`` 为空时直接拒绝（上游缺该头即使验证码有效也回 3007）。
    """
    param = (verify_param or "").strip()
    if not param:
        raise ZCodeBillingError("缺少验证码参数，请先完成人机验证")
    extra = {constants.CAPTCHA_HEADER: param}
    if verify_region and verify_region.strip():
        region = verify_region.strip()
        # 两个 region 头名都带：zcode2api / zcode-switch 实证主名，TraeSign
        # （2026-10-23）用备用名 ``Verify-Region`` 且实测可用——上游读哪个都对上
        extra[constants.CAPTCHA_REGION_HEADER] = region
        extra[constants.CAPTCHA_REGION_HEADER_ALT] = region
    body = _request("POST", f"{constants.BILLING_BASE}{constants.BILLING_CLAIM_PATH}",
                    identity.billing_headers(token, profile, extra=extra),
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
    return {"plan_id": plan_id, "ok": False, "code": exc.code,
            "message": message, "next_at": next_at, "expired": exc.expired}


# ── 验证码配置 ──────────────────────────────────────────────────────────────
_config_cache: dict = {"at": 0.0, "value": None}
_CONFIG_TTL = 600


def captcha_config(timeout: float = 15) -> dict:
    """拉取验证码配置（``client/configs`` → ``data.configs.captcha``，免鉴权）。

    失败回退内置默认值。结果缓存 10 分钟（该端点是公开静态配置）。
    """
    now = time.time()
    if _config_cache["value"] and now - _config_cache["at"] < _CONFIG_TTL:
        return dict(_config_cache["value"])
    value = dict(constants.CAPTCHA_DEFAULTS)
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            res = client.get(constants.CLIENT_CONFIGS_URL,
                             params={"app_version": constants.CLIENT_APP_VERSION})
        if res.status_code < 400:
            body = res.json()
            node = ((body.get("data") or {}).get("configs") or {}).get("captcha")
            if isinstance(node, dict) and node.get("sceneId"):
                value.update({k: node[k] for k in node if k in
                              ("enabled", "prefix", "region", "sceneId")})
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    _config_cache.update({"at": now, "value": value})
    return dict(value)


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
        "app_version": constants.CLIENT_APP_VERSION,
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
