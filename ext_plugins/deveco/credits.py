"""DevEco Code 额度解析（外部插件自包含；不依赖主体的平台分发表）。

输入由 ``DevEcoClient.query_credits_detail`` 组装：
``{"_deveco_usage": True, "credits": {status, body, text}, "quota": {...}}``；
已记录停用时为 ``{"_deveco_usage": True, "_suspended": {said, until}}``。

输出遵循宿主统一额度契约（ok/expired/remaining/capacity/used/segments[]），
Credits 积分优先，未开通时回退小时/周/月用量窗口。
"""
from app.clients.credit_parse import error_result, parse_ts

from .protocol import suspended_words


def _num(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n and abs(n) != float("inf") else None


def _r2(v):
    r = round(float(v or 0) * 100) / 100
    return 0.0 if r == 0 else r


def _base_result(**kw) -> dict:
    out = {
        "ok": True, "expired": False, "unlimited": False,
        "remaining": 0.0, "capacity": 0.0, "used": 0.0,
        "general": None, "work": None,
        "general_parsed": None, "work_parsed": None,
        "segments": [],
        "membership_expire": None, "membership_next_billing": None,
        "reset_at": None, "error": "",
        "quota_parsed": False,
    }
    out.update(kw)
    return out


def _sort_segments(segs):
    """按到期时间升序；未知到期排最后，并过滤剩余为 0 的分片。"""
    def key(s):
        exp = s.get("expires_at")
        return (1, 0.0) if exp is None else (0, float(exp))
    return sorted([s for s in segs if _num(s.get("remaining")) and s["remaining"] > 0],
                  key=key)


def _code_is(code, n) -> bool:
    return _num(code) == float(n)


def parse_deveco(payload, enterprise: bool = False) -> dict:
    """解析 DevEco Code 额度（Credits 积分优先，未开通回退用量窗口）。"""
    if not isinstance(payload, dict):
        return error_result("响应格式异常")
    hold = payload.get("_suspended")
    if isinstance(hold, dict):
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
    if (_code_is(code, 401)
            or _code_is(body.get("errorCode"), 4016)
            or _code_is(body.get("errorCode"), 5002)
            or (status == 401 and not _code_is(code, 124002))):
        return error_result("华为账号登录已失效，请重新登录", expired=True)
    not_built = (status in (404, 501)
                 or (status == 401 and _code_is(code, 124002)))
    disabled = status == 200 and _code_is(code, 409)
    if not (not_built or disabled):
        if status != 200 or not _code_is(code, 200):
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