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


def preview_plans(token: str, profile: DeviceProfile | None = None) -> list[dict]:
    """拉取当前可领套餐（**免验证码**），按优先级降序。"""
    body = _request(
        "GET", f"{constants.BILLING_BASE}{constants.BILLING_PREVIEW_PATH}",
        identity.billing_headers(token, profile),
        params={"app_version": constants.CLIENT_APP_VERSION,
                "platform": profile.platform_full if profile else constants.CLIENT_PLATFORM})
    data = body.get("data")
    raw_plans = (data or {}).get("plans") if isinstance(data, dict) else None
    if not isinstance(raw_plans, list):
        raw_plans = unwrap(body).get("plans") if isinstance(unwrap(body), dict) else []
    plans = [p for p in (parse_plan(r) for r in (raw_plans or [])) if p]
    plans.sort(key=lambda p: (-p["priority"], p["plan_id"]))
    return plans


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
        extra[constants.CAPTCHA_REGION_HEADER] = verify_region.strip()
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
