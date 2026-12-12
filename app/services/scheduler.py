"""每日定时签到调度器：每 20 秒检查一次是否到达计划时间，避免重复触发。

支持标准 5 字段 cron（分 时 日 月 周），自带一个极简实现。
**一条表达式可含多个时间点**（如默认的 ``0 7,14,18 * * *`` = 每天 7:00/14:00/18:00），
每个命中点是一个「时段」，各自执行一次签到、互不影响。
支持「随机偏移」：在每个时段的 cron 命中时间基础上随机提前（负数）/延后（正数）
若干分钟；随机数按 (日期, 表达式, 偏移, 时段) 确定性生成，同一时段当天结果固定，
容器重启不会改变当天已定的时刻；随机结果跨出当天时截断到当天边界，保证
「每个时段每天至多执行一次」。已完成时段记在 users.auto_checkin_done_slots
（JSON，只含当天，跨天自然失效）；当天已过时段仍未执行（如服务停机）会补跑一次，
同时到期的多个时段合并为一次执行（签到本身按天幂等）。

另含 Token 保活线程（keepalive_loop）：定期遍历全部账号（含禁用），
accessToken 临期即用 refreshToken 换新，保证禁用账号重新启用时登录仍有效。

调度线程每半小时顺带按各用户的日志保留期清理过期的签到/反代日志
（purge_expired_logs；保留期在「设置 → 日志清理」按用户配置，默认 1 天）。
"""
import hashlib
import json
import random
import threading
import time
from datetime import date, datetime, timedelta

from .. import config, db
from ..clients import credit_parse
from .. import platforms as platform_registry
from ..platforms.base import refresh_lock
from . import checkin_service
from .proxy import pool

# 随机偏移上限（分钟）：±12 小时
MAX_OFFSET_MINUTES = 720


def _cron_field_match(field: str, value: int, lo: int, hi: int) -> bool:
    """匹配单个 cron 字段：支持 * , - / 数字。"""
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                return False
        if part == "*" or part == "":
            start, end = lo, hi
        elif "-" in part:
            try:
                start, end = (int(x) for x in part.split("-", 1))
            except ValueError:
                return False
        else:
            try:
                start = int(part)
            except ValueError:
                return False
            end = start if step == 1 else hi
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def _date_fields_match(day: str, month: str, weekday: str, dt: datetime) -> bool:
    """匹配 日/月/周 字段。

    日/周 同时受限时：任一匹配即触发（cron 标准语义）；单独受限则必须匹配。
    """
    if not _cron_field_match(month, dt.month, 1, 12):
        return False
    # cron 的 weekday: 0=周日（这里转为 Python: 0=周一）
    day_ok = _cron_field_match(day, dt.day, 1, 31)
    wd_ok = _cron_field_match(weekday, (dt.weekday() + 1) % 7, 0, 6)
    day_limited = day != "*"
    wd_limited = weekday != "*"
    if day_limited and wd_limited:
        return day_ok or wd_ok
    if day_limited:
        return day_ok
    if wd_limited:
        return wd_ok
    return True


def cron_matches(expr: str, dt: datetime) -> bool:
    fields = expr.split()
    if len(fields) != 5:
        return False
    minute, hour, day, month, weekday = fields
    if not _cron_field_match(minute, dt.minute, 0, 59):
        return False
    if not _cron_field_match(hour, dt.hour, 0, 23):
        return False
    return _date_fields_match(day, month, weekday, dt)


def validate_cron(expr: str) -> str | None:
    """严格校验 5 字段 cron。合法返回 None，非法返回错误提示。

    与 _cron_field_match 不同，这里逐字段检查格式与取值范围，
    避免非法表达式被保存后导致自动签到静默失效。
    """
    if not expr:
        return "cron 表达式不能为空"
    fields = expr.split()
    if len(fields) != 5:
        return "cron 表达式应为 5 个字段: 分 时 日 月 周"
    specs = ((fields[0], "分钟", 0, 59), (fields[1], "小时", 0, 23),
             (fields[2], "日", 1, 31), (fields[3], "月", 1, 12),
             (fields[4], "星期", 0, 6))
    for raw, name, lo, hi in specs:
        for part in raw.split(","):
            part = part.strip()
            if not part:
                return f"「{name}」字段存在空项: {raw}"
            if "/" in part:
                head, _, step_s = part.partition("/")
                part = head
                if not step_s.isdigit() or int(step_s) < 1:
                    return f"「{name}」字段步长无效: {raw}"
            if part == "*":
                continue
            if "-" in part:
                a_s, _, b_s = part.partition("-")
                if not (a_s.isdigit() and b_s.isdigit()):
                    return f"「{name}」字段格式错误: {raw}"
                a, b = int(a_s), int(b_s)
                if not (lo <= a <= b <= hi):
                    return f"「{name}」字段范围应为 {lo}-{hi}: {raw}"
            else:
                if not part.isdigit():
                    return f"「{name}」字段包含非数字字符: {raw}"
                v = int(part)
                if not (lo <= v <= hi):
                    return f"「{name}」字段应为 {lo}-{hi}: {raw}"
    return None


def parse_offset(value) -> int:
    """把偏移设置解析为整数分钟。

    非法值（空/非数字）回退 0（即不随机），超界值夹取到 ±MAX_OFFSET_MINUTES，
    保证调度线程读到的总是可用值。
    """
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return max(-MAX_OFFSET_MINUTES, min(MAX_OFFSET_MINUTES, v))


def validate_offset(value) -> str | None:
    """校验随机偏移输入（空串视为 0）。合法返回 None，非法返回错误提示。"""
    s = str(value if value is not None else "").strip()
    if s == "":
        return None
    try:
        v = int(s)
    except ValueError:
        return "随机偏移应为整数分钟，例如 -60（提前）或 60（延后）"
    if abs(v) > MAX_OFFSET_MINUTES:
        return f"随机偏移超出范围（±{MAX_OFFSET_MINUTES} 分钟以内）"
    return None


MAX_RETENTION_DAYS = 3650


def parse_retention_days(value, default: int | None = None) -> int:
    """把日志保留期设置解析为整数天。

    None/空串/非法值回退 default（未传 default 则用环境变量配置），
    超界值夹取到 [0, MAX_RETENTION_DAYS]，0 表示永不清理。
    """
    if default is None:
        default = config.LOG_RETENTION_DAYS
    s = str(value if value is not None else "").strip()
    try:
        v = int(s)
    except (TypeError, ValueError):
        return default
    return max(0, min(MAX_RETENTION_DAYS, v))


def validate_retention_days(value) -> str | None:
    """校验日志保留期输入（空串视为回退默认值）。合法返回 None。"""
    s = str(value if value is not None else "").strip()
    if s == "":
        return None
    if not s.isdigit():
        return "日志保留期应为非负整数天，0 表示永不清理"
    if int(s) > MAX_RETENTION_DAYS:
        return f"日志保留期不能超过 {MAX_RETENTION_DAYS} 天"
    return None


def purge_expired_logs() -> int:
    """按每用户保留期清理过期日志；返回删除行数（供调度线程打印）。"""
    return db.purge_expired_logs(config.LOG_RETENTION_DAYS)


def hits_of_day(expr: str, day: date) -> list[datetime]:
    """某天 cron 的全部命中时刻（升序）；格式非法或当天无命中返回空列表。

    一条表达式可以含多个时间点（``0 7,14,18 * * *`` → 3 个），
    每个命中时刻在调度中是一个独立的「时段」。
    """
    fields = expr.split()
    if len(fields) != 5:
        return []
    probe = datetime(day.year, day.month, day.day, 0, 0)
    if not _date_fields_match(fields[2], fields[3], fields[4], probe):
        return []
    out = []
    for hour in range(24):
        if not _cron_field_match(fields[1], hour, 0, 23):
            continue
        for minute in range(60):
            if _cron_field_match(fields[0], minute, 0, 59):
                out.append(probe.replace(hour=hour, minute=minute))
    return out


def first_hit_of_day(expr: str, day: date) -> datetime | None:
    """某天 cron 的第一个命中时刻；当天无命中返回 None。"""
    hits = hits_of_day(expr, day)
    return hits[0] if hits else None


def slot_key(base: datetime) -> int:
    """时段的稳定标识：命中时刻的「当日分钟数」（0~1439）。

    完成标记与随机种子都用它，而不是数组下标：用户改了时间点后，同一个时刻
    仍是同一个时段——不会因为下标复用把新时间点误判成「今天已执行」，
    随机量也不会因为时间点增删而整体变化。
    """
    return base.hour * 60 + base.minute


def _random_shift_minutes(day: date, expr: str, offset_min: int,
                          key: int = 0) -> int:
    """按 (日期, 表达式, 偏移, 时段标识) 确定性生成偏移量：方向随符号，幅度 ∈ [0, |offset|]。

    时段标识参与种子，使同一天的多个时间点各随机各的（不会整体平移）。
    """
    seed_key = f"{day.isoformat()}|{expr}|{offset_min}|{key}"
    seed = int.from_bytes(hashlib.sha256(seed_key.encode("utf-8")).digest()[:8], "big")
    magnitude = random.Random(seed).randint(0, abs(offset_min))
    return -magnitude if offset_min < 0 else magnitude


def slot_targets(expr: str, day: date, offset_min: int = 0) -> list[dict]:
    """某天全部时段：[{key, base, target}]，按 cron 命中时刻升序。

    每个时段在各自的命中时刻上**独立**随机：offset_min 为负 → 提前，为正 → 延后，
    0 表示不随机（target 即 base）。随机结果跨出当天时截断到 00:00 / 23:59，
    保证「每个时段每天至多执行一次」。
    """
    day_start = datetime(day.year, day.month, day.day)
    day_end = day_start + timedelta(hours=23, minutes=59)
    out = []
    for base in hits_of_day(expr, day):
        key = slot_key(base)
        target = base
        if offset_min:
            target = base + timedelta(
                minutes=_random_shift_minutes(day, expr, offset_min, key))
            target = min(max(target, day_start), day_end)
        out.append({"key": key, "base": base, "target": target})
    return out


def daily_target(expr: str, day: date, offset_min: int = 0) -> datetime | None:
    """某天第一个时段的实际执行时刻（单时间点表达式的便捷入口）。"""
    slots = slot_targets(expr, day, offset_min)
    return slots[0]["target"] if slots else None


# 「当天全部时段已完成」哨兵：升级迁移用（见 update.sql v1.0.3），
# 出现在已完成集合里表示当天不再执行任何时段（当日分钟数不可能取到该值）。
ALL_SLOTS = -1


def parse_done_slots(raw, day: date) -> set[int]:
    """解析「当天已完成时段」标记，返回时段标识集合（见 slot_key）。

    存储格式 ``{"date": "YYYY-MM-DD", "slots": [420, 1080], "all": false}``；
    ``all=true``（升级迁移写入）返回 ``{ALL_SLOTS}`` 表示当天全部时段均已完成。
    日期不是 day（跨天）、字段缺失或 JSON 损坏都按空集合处理：跨天自然失效，
    不需要任何清理任务。
    """
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("date") != day.isoformat():
        return set()
    if data.get("all"):
        return {ALL_SLOTS}
    slots = data.get("slots")
    if not isinstance(slots, list):
        return set()
    return {s for s in slots if isinstance(s, int)}


def dump_done_slots(day: date, slots) -> str:
    """序列化「当天已完成时段」标记（与 parse_done_slots 对称）。"""
    return json.dumps(
        {"date": day.isoformat(), "slots": sorted({int(s) for s in slots})},
        ensure_ascii=False)


def slot_done(done: set[int], key: int) -> bool:
    """时段是否已完成（含「当天全部完成」哨兵）。"""
    return ALL_SLOTS in done or key in done


def next_run(expr: str, offset_min: int, now: datetime,
             done_slots: set[int] | None = None) -> datetime | None:
    """下一次预计执行时刻（设置页展示用）。

    今天尚未完成的时段里最早的那个；时间已过则表示将补跑（合并到一次执行）。
    今天所有时段都已完成则看后续命中日（即使把时间改到今晚更晚，今天也不会再跑），
    最多找 366 天，覆盖 2 月 29 日等极端表达式。

    取「最早的目标时刻」而不是「第一个未完成时段」：偏移很大时后一个时段的
    目标可能早于前一个，按目标时刻取才是真正的下一次执行。
    """
    done = done_slots or set()
    for i in range(366):
        day = now.date() + timedelta(days=i)
        targets = [s["target"] for s in slot_targets(expr, day, offset_min)
                   if not (i == 0 and slot_done(done, s["key"]))]
        if targets:
            return min(targets)
    return None


def preview(expr: str, offset_min: int, now: datetime,
            done_slots: set[int] | None = None) -> dict:
    """设置页预览：下次执行时刻 + 今日各时段（实际时刻、随机量、是否已完成）。"""
    done = done_slots or set()
    nr = next_run(expr, offset_min, now, done)
    today_slots = slot_targets(expr, now.date(), offset_min)
    tmrw = slot_targets(expr, now.date() + timedelta(days=1), offset_min)
    return {
        "next_run": nr.timestamp() if nr else None,
        # 今天还有已到点却未执行的时段（如服务停机后恢复）→ 调度线程约 20 秒内补跑
        "pending": bool(nr and nr <= now),
        "ran_today": bool(today_slots)
        and all(slot_done(done, s["key"]) for s in today_slots),
        "today_slots": [
            {"base": s["base"].timestamp(),
             "target": s["target"].timestamp(),
             "shift": _shift_minutes(s["base"], s["target"]),
             "done": slot_done(done, s["key"])}
            for s in today_slots
        ],
        "tomorrow_first": tmrw[0]["target"].timestamp() if tmrw else None,
        "tomorrow_shift": (_shift_minutes(tmrw[0]["base"], tmrw[0]["target"])
                           if tmrw else None),
    }


def _shift_minutes(base: datetime | None, target: datetime | None) -> int | None:
    """实际计划时刻相对 cron 原始时刻的偏移分钟数（±）。"""
    if base is None or target is None:
        return None
    return int(round((target - base).total_seconds() / 60))


def user_schedule(user: dict) -> tuple[str, int]:
    """用户的 (cron, 偏移)：用户未设置时回退环境变量默认值。"""
    expr = (user.get("checkin_schedule") or "").strip() or config.CHECKIN_SCHEDULE
    raw_off = user.get("checkin_schedule_offset")
    if raw_off is None or str(raw_off).strip() == "":
        raw_off = config.CHECKIN_SCHEDULE_OFFSET
    return expr, parse_offset(raw_off)


_last_bad_expr = ""


def _warn_bad_cron(expr: str) -> None:
    """表达式不可解析时打印一次告警（只对变化后的表达式告警，避免刷屏）。"""
    global _last_bad_expr
    if _last_bad_expr != expr:
        _last_bad_expr = expr
        print(f"[scheduler] ⚠ 签到 cron 表达式无法解析: {expr!r}，"
              f"自动签到已暂停，请在「设置」中修正（格式: 分 时 日 月 周）", flush=True)


def run_due_checkin(now: datetime) -> bool:
    """遍历所有用户：到各自（cron + 随机偏移）时段的时刻且该时段当天未跑过时执行其账号签到。

    一条表达式可含多个时段（默认 7:00/14:00/18:00），各时段独立触发一次。
    停机恢复等导致多个时段同时到期时**合并为一次执行**（签到本身按天幂等，
    连跑多次只会被平台判为「今日已签到」并触发风控），执行后把这些时段一起标记完成。

    返回是否触发了至少一个用户的签到。抽成独立函数便于单测，异常由调用方处理。
    若此刻已有签到任务在执行（全局锁被占），先不标记已完成，
    下轮（约 20 秒后）再试，避免"错过唯一触发点导致当天漏签"。
    """
    triggered = False
    today = now.date()
    for user in db.list_users():
        expr, offset_min = user_schedule(user)
        if validate_cron(expr):
            _warn_bad_cron(expr)
            continue
        done = parse_done_slots(user.get("auto_checkin_done_slots"), today)
        if ALL_SLOTS in done:      # 升级迁移标记：当天不再执行任何时段
            continue
        due = [s for s in slot_targets(expr, today, offset_min)
               if not slot_done(done, s["key"]) and now >= s["target"]]
        if not due:
            continue
        accounts = db.list_accounts(user["id"])
        # 无账号时先不标记：同一分钟内新增账号后仍可触发
        if not accounts:
            continue
        if not checkin_service.try_acquire():
            print("[scheduler] 已有签到任务在执行，稍后重试自动签到", flush=True)
            return triggered
        try:
            # 取得执行权后再标记，防止重入；合并标记其余到期时段。
            # 日期取 now 的（与时段同一天），不要用 today_key() 的墙上时钟：
            # 两者不一致时「最后执行日期」会与实际完成时段对不上。
            merged = done | {s["key"] for s in due}
            db.set_user_done_slots(user["id"], today.isoformat(),
                                   dump_done_slots(today, merged))
            when = "/".join(f"{s['target']:%H:%M}" for s in due)
            shift = f" 偏移={offset_min}分" if offset_min else ""
            print(f"[scheduler] 触发每日签到 user={user['username']} "
                  f"(cron={expr!r}{shift} 实际={when} 到期时段={len(due)}个)，"
                  f"共 {len(accounts)} 个账号", flush=True)
            checkin_service.run_checkin_all_locked(user["id"])
            triggered = True
        except Exception as e:
            print(f"[scheduler] 签到执行失败: {e}", flush=True)
        finally:
            checkin_service.release()
    return triggered


# ── ZCode「无可领 / 1004 / 1005」当日 30 分钟复读 ──────────────────────────
# 上游 magpie index.mjs:916-933（RECHECK_MS = 30*60_000）与 README 291-325：
# ZCode 按自己节奏往 feed 投放套餐（周末套餐 19:00 才开场；11-04 实证 banner
# 比登录晚 28 分钟才出现），而本服务的当日 cron 时段（默认 7:00/14:00/18:00）
# 在 run_due_checkin 里执行前就被标记完成——19:00 投放的活动当天再也捞不到。
# 故 run_checkin 返回「无可领/1004/1005 终态」（client 里带 ``recheck`` 标记）
# 时，安排 now+30 分钟的当日复读；ok 且已领到的当天不再复读（上游：claimed/
# done 等 settled 答案 stand for the day）。状态放进程内存（与上游 hold 一致，
# 服务重启即复位）；只补当天，不跨天。
ZCODE_RECHECK_SECONDS = 30 * 60        # 上游 RECHECK_MS（index.mjs:932）
ZCODE_RECHECK_MAX_PER_DAY = 16         # 每账号当日复读次数封顶（防呆：30 分钟
                                       # 一档到 23:50 理论可 30+ 次，封顶足够覆盖）
ZCODE_RECHECK_DAY_END = (23, 50)       # 当日 23:50 之后不再排复读，避免跨天

_zcode_recheck: dict[str, dict] = {}   # account_id -> {"at": float, "day": str, "count": int}
_zcode_recheck_lock = threading.Lock()


def _zcode_recheck_due(now: datetime) -> datetime | None:
    """下一次复读时刻：now+30 分钟，封顶当日 23:50；已过线则当天不再排。"""
    limit = now.replace(hour=ZCODE_RECHECK_DAY_END[0],
                        minute=ZCODE_RECHECK_DAY_END[1], second=0, microsecond=0)
    if now >= limit:
        return None
    return min(now + timedelta(seconds=ZCODE_RECHECK_SECONDS), limit)


def note_zcode_recheck(account: dict, res: dict) -> None:
    """按 run_checkin 的结果维护该 zcode 账号的当日复读计划。

    由 ``checkin_service.checkin_account``（所有签到路径的唯一漏斗：定时、
    手动、复读自身）在拿到原始结果后调用：

    - 结果带 ``recheck`` 标记（无可领 / 全员 1004 / 全员 1005 终态）→ 排
      now+30 分钟的复读（当日次数封顶、23:50 封顶）；
    - ``ok`` 且不带标记（已领到 / 均已领过 / 发现可领等 settled 答案）→
      清掉未触发的复读（上游：这些答案 stand for the day）；
    - 其它失败（限流 / 网络 / 登录失效）→ 既有计划原样保留（瞬时失败不打断
      当天的复读链）；若该条目刚被复读执行摘除（见 ``run_zcode_recheck``），
      则当天自然终止，交给下一档 cron 兜底。
    """
    if (account.get("platform") != "zcode"
            or not res.get("recheck") and not res.get("ok")):
        return
    aid = str(account.get("id") or "")
    if not aid:
        return
    now = datetime.now()
    day = now.date().isoformat()
    with _zcode_recheck_lock:
        if res.get("recheck"):
            due = _zcode_recheck_due(now)
            if due is None:
                return
            entry = _zcode_recheck.get(aid) or {}
            # 跨天条目直接重置（昨天的投放窗已过，计数也随天重置）
            count = entry["count"] + 1 if entry.get("day") == day else 1
            if count > ZCODE_RECHECK_MAX_PER_DAY:
                return
            _zcode_recheck[aid] = {"at": due.timestamp(), "day": day,
                                   "count": count}
        else:
            _zcode_recheck.pop(aid, None)   # ok 且已领到：当天不再复读


def run_zcode_recheck(now: datetime) -> int:
    """执行到期的 zcode 当日复读：对到期账号补一轮签到检查。

    调度 tick（``scheduler_loop``，每 20 秒）调用；无到期账号时只做一次内存
    扫描即返回。与定时签到共用同一把执行权（``checkin_service.try_acquire``），
    取不到就本轮跳过、条目保留下轮再试——不与 ``run_checkin_all_locked`` 并发。
    执行前先摘除条目：结果是否续排完全交给 ``checkin_account`` →
    ``note_zcode_recheck``（仍是终态 → 续排 +30 分钟；已领到 → 清除；限流/
    网络等瞬时失败 → 当天终止复读链，交给下一档 cron 兜底——不搞「失败也
    每 20 秒重放」，避免故障账号被调度 tick 反复空打）。

    返回本轮实际执行的账号数（供日志）。
    """
    ts = time.time()
    day = now.date().isoformat()
    with _zcode_recheck_lock:
        due = [aid for aid, entry in _zcode_recheck.items()
               if entry.get("day") == day and entry.get("at", 0.0) <= ts]
    if not due:
        return 0
    if not checkin_service.try_acquire():
        return 0        # 已有签到任务在执行：条目保留，下轮（约 20 秒后）再试
    ran = 0
    try:
        for aid in due:
            with _zcode_recheck_lock:
                _zcode_recheck.pop(aid, None)   # 先摘除：续排/清除由结果决定
            account = db.get_account_by_id(aid)
            if account is None or account.get("platform") != "zcode":
                continue        # 账号已删/平台变动：条目已摘，自然终止
            try:
                checkin_service.checkin_account(account)
                ran += 1
            except Exception as e:      # 防御：单个账号失败不拖垮本轮
                print(f"[scheduler] ZCode 复读执行失败 id={aid}: {e}", flush=True)
    finally:
        checkin_service.release()
    return ran


def _snapshot(account: dict) -> dict:
    try:
        data = json.loads(account.get("quota_json") or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _quota_expired(account: dict) -> bool:
    """账号的持久化额度快照是否已标记「登录已失效」。

    ``_refresh_rejected`` 标志只在客户端实例内存里（to_cred 会剥掉下划线键），
    跨轮识别死号必须靠落库的快照 expired 标志；重新授权会清空快照，巡检随之恢复。
    """
    return bool(_snapshot(account).get("expired"))


# 失效快照的重试节流：同一份凭证确认被拒后，每小时才重新评估一次；
# 凭证指纹变化（重新授权/别的路径轮换成功）则立即重试。
_EXPIRED_RETRY_SECONDS = 3600
_expired_retry_at: dict[str, float] = {}
_expired_retry_lock = threading.Lock()


def _expired_retry_due(account: dict, now: float) -> bool:
    snapshot = _snapshot(account)
    rejected = str(snapshot.get("cred_fingerprint") or "")
    current = platform_registry.credential_fingerprint(
        account.get("platform"), account.get("credentials"))
    if rejected and rejected != current:
        return True  # 凭证已更新：之前的失效判定不再代表当前状态
    with _expired_retry_lock:
        last = _expired_retry_at.get(account["id"], 0.0)
    if last:
        return now - last >= _EXPIRED_RETRY_SECONDS
    # 没有本轮记忆（旧快照 / 服务刚启动）：按快照写入时间节流，避免刚标记完
    # 就立刻重试。缺失时间戳视为已过期，允许试一次。
    try:
        marked_at = float(account.get("quota_updated_at") or 0)
    except (TypeError, ValueError):
        marked_at = 0.0
    return not marked_at or now - marked_at >= _EXPIRED_RETRY_SECONDS


def _note_expired_attempt(account_id: str, now: float) -> None:
    with _expired_retry_lock:
        _expired_retry_at[account_id] = now


def _clear_expired_attempt(account_id: str) -> None:
    with _expired_retry_lock:
        _expired_retry_at.pop(account_id, None)


def _mark_account_expired(account: dict) -> None:
    """把「登录已失效」写进账号的额度快照（与 quota_service 的失效标记同格式），
    页面即可提示重新授权，后续巡检轮也据此跳过、不再空打刷新接口。

    快照同时记录当前凭证指纹：凭证后来被别的路径轮换成功时，巡检能识别出
    「这不再是当初被拒的那份凭证」，自动重试而不是一直跳过。
    """
    try:
        result = credit_parse.error_result("登录已失效，请重新授权", expired=True)
        fingerprint = platform_registry.credential_fingerprint(
            account.get("platform"), account.get("credentials"))
        if fingerprint:
            result["cred_fingerprint"] = fingerprint
        result["updated_at"] = db.now_ts()
        db.set_account_quota(account["id"], json.dumps(result, ensure_ascii=False),
                             result["updated_at"])
    except Exception as e:
        print(f"[keepalive] 标记失效快照失败 id={account.get('id')}: {e}", flush=True)


def _heal_expired_quota(account: dict) -> tuple[bool, bool]:
    """重刷额度以清掉失效快照。返回 (是否已恢复, 是否仍确认失效)。

    仅用于「当前凭证看起来健康/刚续期成功」的账号：之前标失效的是旧凭证，
    重查一次额度即可让页面从「登录已失效」恢复。
    """
    try:
        from . import quota_service  # 延迟导入避免循环依赖
        fresh = db.get_account(account["id"], account.get("user_id") or "") or account
        result = quota_service.refresh_account_quota(fresh)
        if result.get("expired"):
            return False, True
        return bool(result.get("ok")), False
    except Exception as e:
        print(f"[keepalive] 失效快照自愈失败 id={account.get('id')}: {e}", flush=True)
        return False, False


def run_token_keepalive() -> tuple[int, int]:
    """Token 保活巡检：遍历**全部**账号（含停用、未勾选反代），到期即刷新并落库。

    停用（enabled=0）只表示不参与 API 反代，签到与额度刷新照常执行，但仍可能
    长期拿不到新 accessToken；本巡检用 refreshToken 定期换新，
    保证任何账号的登录状态都持续有效、随时可重新参与反代。
    健康账号零网络请求：只有进入平台临期窗口、或到了平台强制刷新间隔
    （AutoClaw 每小时轮换一次 refreshToken）才发请求。

    refreshToken 被平台拒绝且 accessToken 已过期时，把额度快照标记为
    「登录已失效」并节流重试；token 仍有效则保留最后的可用窗口，不提前判死。
    同一份凭证每小时重评估一次，凭证指纹变化立即重试。
    纯网络失败只记日志，下轮重试。
    返回 (本轮续期成功数, 已确认失效需重新授权数)。
    """
    if not checkin_service.try_acquire():
        # 签到正在执行：避免同账号并发刷新造成 refreshToken 轮换竞态，本轮跳过
        print("[keepalive] 签到任务执行中，本轮巡检跳过", flush=True)
        return 0, 0
    refreshed = dead = 0
    try:
        for user in db.list_users():
            for row in db.list_accounts(user["id"]):
                # 逐个重读最新凭证，缩小与签到/额度刷新并发写凭证的竞态窗口
                account = db.get_account(row["id"], user["id"])
                if not account:
                    continue
                try:
                    client = checkin_service.make_client(account)
                except Exception:
                    continue
                if not client.cred.get("refreshToken"):
                    continue  # 无 refreshToken 的半套凭证，刷新必然被拒，跳过

                heal = False  # 仅需重刷额度（不需要换 token）来清掉失效快照
                # 与额度刷新/反代共用同账号刷新锁：等锁期间对方可能已换过 token
                with refresh_lock(account["id"]):
                    client.reload_credentials()
                    fresh = db.get_account(account["id"], user["id"])
                    if fresh:
                        account = fresh
                    now = time.time()
                    expired = _quota_expired(account)
                    if expired and not _expired_retry_due(account, now):
                        dead += 1  # 已确认失效：等重新授权，不再每轮空打接口
                        continue
                    if expired:
                        _note_expired_attempt(account["id"], now)
                    if not client.refresh_due():
                        heal = expired
                    else:
                        try:
                            # 必须走带继任者缓存的刷新：上一轮「刷新成功但落库失败」
                            # 时库里还是被花掉的旧 refreshToken，直接 refresh() 会
                            # 二次消费 → invalid_grant → 账号被误判失效。
                            ok = client.refresh_with_cache()
                        except Exception as e:
                            print(f"[keepalive] ⚠ 「{account['name']}」刷新异常: {e}",
                                  flush=True)
                            ok = False
                        rejected = bool(client.cred.get("_refresh_rejected")) \
                            or getattr(client, "refresh_rejected", False)
                        if ok:
                            # 落库失败（库被占用/写盘失败）只记日志，别让整轮巡检
                            # 在这里中断；新凭证已在内存，继任者缓存负责后续接力
                            client._persist_safely()
                            refreshed += 1
                            heal = expired
                            print(f"[keepalive] ✓ 「{account['name']}」token 已续期，"
                                  f"新过期时间 {client._fmt_ts(client.expires_at)}",
                                  flush=True)
                        elif rejected:
                            if client.expires_at > time.time():
                                # refreshToken 被拒但当前 accessToken 还能用：不判死，
                                # 保留最后的可用窗口，下一轮（或重新授权后）再试。
                                print(f"[keepalive] ⚠ 「{account['name']}」refreshToken "
                                      f"被拒，但 accessToken 尚未过期"
                                      f"（{client._fmt_ts(client.expires_at)}），暂不标记失效",
                                      flush=True)
                            else:
                                dead += 1
                                _mark_account_expired(account)
                                print(f"[keepalive] ⚠ 「{account['name']}」refreshToken 已被"
                                      f"平台拒绝且 token 已过期，已标记「登录已失效」，"
                                      f"请重新授权", flush=True)
                        else:
                            print(f"[keepalive] ⚠ 「{account['name']}」token 刷新未成功"
                                  f"（网络/平台异常），下轮重试", flush=True)

                if not heal:
                    continue
                # 当前凭证健康（或刚续期成功），但快照还停在旧凭证的失效判定：
                # 重查一次额度让页面恢复。放在刷新锁外，避免长时间阻塞反代。
                healed, still_expired = _heal_expired_quota(account)
                if healed:
                    _clear_expired_attempt(account["id"])
                    print(f"[keepalive] ✓ 「{account['name']}」失效快照已自愈", flush=True)
                elif still_expired:
                    dead += 1
                    print(f"[keepalive] ⚠ 「{account['name']}」重新核对后仍为登录失效",
                          flush=True)
                else:
                    print(f"[keepalive] ⚠ 「{account['name']}」失效快照自愈未成功"
                          f"（网络/平台异常），下轮重试", flush=True)
    finally:
        checkin_service.release()
    return refreshed, dead


def keepalive_loop() -> None:
    """后台保活线程：启动先跑一轮兜底（找回停机期间临期的账号），之后按间隔巡检。

    间隔取 ``min(TOKEN_KEEPALIVE_HOURS, TOKEN_KEEPALIVE_TICK_MINUTES)``：
    巡检本身对健康账号零网络请求，提高唤醒频率只是为了让 5 分钟临期窗口
    （AutoClaw）和每小时强制轮换不被 6 小时一轮的粗粒度漏掉。
    """
    interval = min(max(1, config.TOKEN_KEEPALIVE_HOURS) * 3600,
                   max(1, config.TOKEN_KEEPALIVE_TICK_MINUTES) * 60)
    while True:
        try:
            refreshed, dead = run_token_keepalive()
            if refreshed or dead:
                print(f"[keepalive] 本轮续期 {refreshed} 个账号，"
                      f"{dead} 个需重新授权", flush=True)
        except Exception as e:
            print(f"[keepalive] 巡检异常: {e}", flush=True)
        time.sleep(interval)


def scheduler_loop() -> None:
    """后台调度线程：每 20 秒检查一次是否到达计划时刻。"""
    last_purge = 0.0  # 按时间戳计时：签到补跑拖慢本轮也不会漏掉清理或重复执行
    while True:
        try:
            run_due_checkin(datetime.now())
            # ZCode「无可领/1004/1005」当日复读（见 run_zcode_recheck）：无到期
            # 账号时只有一次内存扫描，不查库不发请求
            try:
                rechecked = run_zcode_recheck(datetime.now())
                if rechecked:
                    print(f"[scheduler] ZCode 当日复读 {rechecked} 个账号", flush=True)
            except Exception as e:
                print(f"[scheduler] ZCode 当日复读异常: {e}", flush=True)
            # 过期冷却清理（纯内存，不再刷新额度/不再因快照 0 回溯冻结）
            try:
                delivered = pool.recheck_expired_cooldowns()
                if delivered:
                    print(f"[scheduler] 清理过期冷却 {delivered} 条", flush=True)
            except Exception as e:
                print(f"[scheduler] 清理过期冷却异常: {e}", flush=True)
            # 每半小时清理一次过期会话、OAuth 流程、过期日志（按各用户保留期）
            # 与模型用量统计（固定 7 天，issue #2 口径）
            if time.time() - last_purge >= 1800:
                last_purge = time.time()
                db.purge_expired_sessions()
                db.purge_expired_flows()
                removed = purge_expired_logs()
                if removed:
                    print(f"[scheduler] 已清理过期日志 {removed} 条", flush=True)
                try:
                    stale = db.purge_expired_usage()
                    if stale:
                        print(f"[scheduler] 已清理过期用量统计 {stale} 行",
                              flush=True)
                except Exception as e:
                    print(f"[scheduler] 用量统计清理异常: {e}", flush=True)
        except Exception as e:
            print(f"[scheduler] 调度异常: {e}", flush=True)
        time.sleep(20)


def start_scheduler() -> None:
    threading.Thread(target=scheduler_loop, daemon=True, name="checkin-scheduler").start()
    if config.TOKEN_KEEPALIVE_HOURS > 0:
        threading.Thread(target=keepalive_loop, daemon=True,
                         name="token-keepalive").start()
    threading.Thread(target=webdav_sync_loop, daemon=True,
                     name="webdav-sync").start()
    # 外部插件自动更新（Magpie / Agent2Providers WASM）：开关在设置页，
    # 默认全开。线程自己等应用就绪后再首检，失败只记录、不影响主服务。
    from ..plugin_market import autoupdate as plugin_autoupdate
    plugin_autoupdate.start()


# ---------------------------------------------------------------------------
# WebDAV 同步线程
# ---------------------------------------------------------------------------
# 每用户配置了各自的间隔（默认 5 分钟，最小 1 分钟）。线程统一按 60 秒 tick，
# 到期的用户才真正发请求——间隔再细也不需要更密的 tick，而 60 秒的唤醒代价
# 可以忽略（只读一次 sync_settings）。
#
# 与签到/保活的关系：同步写账号表，签到/保活也写账号表。同步落库走
# ``db.update_account``（逐条短事务），与它们的凭证比较-再写（CAS）不会互相
# 覆盖：CAS 用的是「凭证内容」而不是行版本号。真正需要互斥的是**同步自身**
# （手动「立即同步」与后台线程同时跑会把同一份 base 用两遍），锁在
# ``webdav_sync.user_lock`` 里按用户维度维护。
def run_due_webdav_sync(now: float | None = None) -> int:
    """对所有到期用户跑一轮同步，返回实际执行（并成功）的用户数。

    「到期」= 启用同步 + 距 ``last_run_at`` 已超过该用户的 ``interval_minutes``。
    失败不重排更短的重试间隔：``last_run_at`` 已由 run_sync/record_error 写入，
    下一轮仍按用户配置的间隔重试——避免配置错误时把远端打爆。
    """
    from . import webdav_sync
    ts = now if now is not None else time.time()
    ran = 0
    try:
        rows = db.list_sync_settings()
    except Exception as e:
        print(f"[sync] 读取同步配置失败: {e}", flush=True)
        return 0
    for row in rows:
        uid = row.get("user_id") or ""
        if not uid:
            continue
        try:
            interval = max(1, int(row.get("interval_minutes") or 5)) * 60
        except (TypeError, ValueError):
            interval = 300
        last = float(row.get("last_run_at") or 0)
        if last and ts - last < interval:
            continue
        try:
            webdav_sync.run_sync_locked(uid)
            ran += 1
            print(f"[sync] ✓ 同步完成 user={uid[:8]}", flush=True)
        except webdav_sync.SyncError as e:
            if "已有同步任务在执行" not in str(e):
                webdav_sync.record_error(uid, str(e))
                print(f"[sync] ⚠ 同步失败 user={uid[:8]}: {e}", flush=True)
        except Exception as e:
            try:
                webdav_sync.record_error(uid, str(e))
            except Exception:
                pass
            print(f"[sync] ⚠ 同步异常 user={uid[:8]}: {e}", flush=True)
    return ran


def webdav_sync_loop() -> None:
    """后台同步线程：每 60 秒检查一次哪些用户到期。"""
    time.sleep(15)      # 启动稍等：让建库/迁移/额度刷新先跑完
    while True:
        try:
            run_due_webdav_sync()
        except Exception as e:
            print(f"[sync] 同步线程异常: {e}", flush=True)
        time.sleep(60)
