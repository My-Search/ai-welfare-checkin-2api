"""OfficeAce 订阅/奖励账本的只读解析与汇总。

上游事实来源：``Agent2Providers`` 的 ``wasm/officeace/src/subscription.rs``。
``bonus_skus`` 是**已到账**账本而不是待领任务；数字与数字字符串都接受，
缺读数不伪装成零，可用积分只聚合未过期项并向下取整。
"""
import math
from datetime import datetime, timedelta, timezone


def text(row: dict, keys) -> str:
    if not isinstance(row, dict):
        return ""
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def parse_ms(value) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    raw = str(value or "").strip()
    if not raw:
        return 0
    try:
        return int(float(raw))
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(parsed.timestamp() * 1000)


def day_of(ms: int) -> str:
    if ms <= 0:
        return ""
    return datetime.fromtimestamp(
        ms / 1000 + 8 * 3600, tz=timezone.utc).strftime("%Y-%m-%d")


def bonuses(snapshot: dict) -> list[dict]:
    rows = snapshot.get("bonus_skus") if isinstance(snapshot, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        ident = text(row, ("activity_id", "cbc_resource_id", "activity_name"))
        if not ident:
            continue
        total = number(row.get("points"))
        used = number(row.get("current_value"))
        total = total if total is not None and total >= 0 else None
        used = used if used is not None and used >= 0 else None
        remaining = None
        if total is not None and used is not None:
            remaining = max(total - used, 0.0)
        out.append({
            "id": ident,
            "name": text(row, ("activity_name",)) or ident,
            "total": total,
            "used": used,
            "remaining": remaining,
            "expires": parse_ms(row.get("expired_time")),
        })
    return out


def checked_in_today(snapshot: dict, now_ms: int | None = None) -> bool:
    now = int(now_ms or datetime.now(timezone.utc).timestamp() * 1000)
    today = day_of(now)
    rows = snapshot.get("bonus_skus") if isinstance(snapshot, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        resource = text(row, ("cbc_resource_id",)).lower()
        name = text(row, ("activity_name",))
        effective = parse_ms(row.get("effective_time"))
        expiry = parse_ms(row.get("expired_time"))
        if (("daily" in resource or "签到" in name or "每日" in name)
                and effective > 0 and day_of(effective) == today
                and (expiry <= 0 or expiry > now)):
            return True
    return False


def _whole(value):
    return 0.0 if value is None or not math.isfinite(value) or value <= 0 \
        else math.floor(value)


def _add(target, value):
    if target is None or value is None:
        return None
    return target + value


def _remaining(total, used):
    if total is None or used is None:
        return None
    return _whole(total - used)


def _row(name, total, used, remain, expires, unit=None):
    row = {"name": name}
    if total is not None:
        row["total"] = total
    if used is not None:
        row["used"] = used
    if remain is not None:
        row["remain"] = remain
    if expires > 0:
        row["expireAt"] = expires
    if unit:
        row["unit"] = unit
    return row


def summarize(snapshot, now_ms: int | None = None) -> dict:
    """把订阅快照归一成钱包/明细/套餐摘要（插件 ``subscription::summarize``）。"""
    if not isinstance(snapshot, dict):
        snapshot = {}
    now = int(now_ms or datetime.now(timezone.utc).timestamp() * 1000)
    skus = snapshot.get("skus")
    plan_total = 0.0 if isinstance(skus, list) else None
    plan_used = plan_total
    search_total = plan_total
    search_used = plan_total
    plan_name = ""
    expiry = 0
    rows = []

    for sku in skus if isinstance(skus, list) else []:
        if not isinstance(sku, dict):
            continue
        sku_name = text(sku, ("sku_name",))
        sku_expires = parse_ms(sku.get("expired_time"))
        if sku_expires > 0 and sku_expires <= now:
            continue
        if not plan_name:
            plan_name = sku_name
        if sku_expires > 0 and (expiry == 0 or sku_expires < expiry):
            expiry = sku_expires
        quotas = sku.get("quotas")
        if not isinstance(quotas, list):
            plan_total = plan_used = search_total = search_used = None
            continue
        for quota in quotas:
            if not isinstance(quota, dict):
                continue
            quota_expires = parse_ms(quota.get("expired_time"))
            expires = (quota_expires if quota_expires <= 0 and sku_expires <= 0
                       else sku_expires if quota_expires <= 0
                       else quota_expires if sku_expires <= 0
                       else min(quota_expires, sku_expires))
            if expires > 0 and expires <= now:
                continue
            total = number(quota.get("sku_value"))
            used = number(quota.get("current_value"))
            total = total if total is not None and total >= 0 else None
            used = used if used is not None and used >= 0 else None
            code = quota.get("sku_attr_code")
            if code == "officeace_points":
                plan_total = _add(plan_total, total)
                plan_used = _add(plan_used, used)
                rows.append(_row(sku_name or "套餐积分", total, used,
                                 _remaining(total, used), expires))
            elif code == "online_search_count":
                search_total = _add(search_total, total)
                search_used = _add(search_used, used)

    bonus_rows = bonuses(snapshot)
    valid = _valid_bonuses(snapshot, len(bonus_rows))
    bonus_total = 0.0 if valid else None
    bonus_used = bonus_total
    for bonus in bonus_rows:
        if bonus["expires"] <= 0 or bonus["expires"] > now:
            bonus_total = _add(bonus_total, bonus["total"])
            bonus_used = _add(bonus_used, bonus["used"])
        rows.append(_row(bonus["name"], bonus["total"], bonus["used"],
                         _whole(bonus["remaining"]) if bonus["remaining"] is not None else None,
                         bonus["expires"]))

    if search_total is not None and search_total > 0:
        rows.append(_row("联网搜索", search_total, search_used,
                         _remaining(search_total, search_used), 0, "次"))

    rows.sort(key=lambda row: (row.get("expireAt") or 2 ** 62,
                                row.get("name") or ""))
    plan = _remaining(plan_total, plan_used)
    bonus = _remaining(bonus_total, bonus_used)
    available = None if plan is None or bonus is None else plan + bonus
    report = {
        "available": available,
        "unit": "积分",
        "wallets": [
            {"type": "plan", "displayName": plan_name or "OfficeAce 果办",
             "balance": plan},
            {"type": "bonus", "displayName": "奖励积分", "balance": bonus},
        ],
        "subscription": {
            "planName": plan_name or "OfficeAce 果办",
            "status": snapshot.get("subscribe_status"),
            "expireAt": expiry,
            "remainQuota": plan,
            "totalQuota": plan_total,
        },
        "raw": snapshot,
    }
    if search_total is not None and search_total > 0:
        report["subscription"]["searches"] = {
            "remaining": _remaining(search_total, search_used),
            "total": search_total,
        }
    if rows:
        report["credits"] = rows
    return report


def _valid_bonuses(snapshot: dict, parsed: int) -> bool:
    value = snapshot.get("bonus_skus", "__missing__")
    if value == "__missing__" or value is None:
        return isinstance(snapshot.get("skus"), list)
    if isinstance(value, list):
        return len(value) == parsed
    return False


def expiry_cutoff(days: int = 7) -> int:
    return int((datetime.now(timezone.utc) + timedelta(days=days)).timestamp() * 1000)