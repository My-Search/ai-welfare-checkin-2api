"""每日定时签到调度器：每 20 秒检查一次是否到达计划时间，避免重复触发。

支持标准 5 字段 cron（分 时 日 月 周），自带一个极简实现。
支持「随机偏移」：在 cron 命中时间基础上随机提前（负数）/延后（正数）若干分钟；
随机数按 (日期, 表达式, 偏移) 确定性生成，同一天内结果固定，容器重启不会改变
当天已定的时刻；随机结果跨天时截断到当天边界，保证每天最多执行一次。
状态存 meta 表，重启不重复跑；当天已过计划时间仍未执行（如服务停机）会补跑一次。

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
from . import checkin_service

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


def first_hit_of_day(expr: str, day: date) -> datetime | None:
    """某天 cron 的第一个命中时刻；当天无命中返回 None。"""
    fields = expr.split()
    if len(fields) != 5:
        return None
    probe = datetime(day.year, day.month, day.day, 0, 0)
    if not _date_fields_match(fields[2], fields[3], fields[4], probe):
        return None
    for hour in range(24):
        if not _cron_field_match(fields[1], hour, 0, 23):
            continue
        for minute in range(60):
            if _cron_field_match(fields[0], minute, 0, 59):
                return probe.replace(hour=hour, minute=minute)
    return None


def _random_shift_minutes(day: date, expr: str, offset_min: int) -> int:
    """按 (日期, 表达式, 偏移) 确定性生成偏移量：方向随符号，幅度 ∈ [0, |offset|]。"""
    key = f"{day.isoformat()}|{expr}|{offset_min}"
    seed = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")
    magnitude = random.Random(seed).randint(0, abs(offset_min))
    return -magnitude if offset_min < 0 else magnitude


def daily_target(expr: str, day: date, offset_min: int = 0) -> datetime | None:
    """某天的实际执行时刻 = 当天第一个 cron 命中点 + 当日随机偏移。

    offset_min 为负 → 提前，为正 → 延后（0 表示不随机，直接返回命中点）。
    随机结果跨出当天时截断到 00:00 / 23:59，保证「每天一次」的语义不被破坏。
    """
    base = first_hit_of_day(expr, day)
    if base is None:
        return None
    if not offset_min:
        return base
    target = base + timedelta(minutes=_random_shift_minutes(day, expr, offset_min))
    day_start = datetime(day.year, day.month, day.day)
    day_end = day_start + timedelta(hours=23, minutes=59)
    return min(max(target, day_start), day_end)


def next_run(expr: str, offset_min: int, now: datetime,
             ran_today: bool = False) -> datetime | None:
    """下一次预计执行时刻（设置页展示用）。

    今天计划时间已过且今天未执行时返回今天的时间（表示将补跑）；
    今天已执行则直接看后续命中日（即使把时间改到今晚更晚，今天也不会再跑），
    最多找 366 天，覆盖 2 月 29 日等极端表达式。
    """
    for i in range(366):
        day = now.date() + timedelta(days=i)
        if i == 0 and ran_today:
            continue  # 今天已执行，明天再见
        target = daily_target(expr, day, offset_min)
        if target is None:
            continue
        return target
    return None


def preview(expr: str, offset_min: int, now: datetime,
            ran_today: bool = False) -> dict:
    """设置页预览：下次执行时刻 + 当日随机偏移（用于直观看到生效效果）。"""
    nr = next_run(expr, offset_min, now, ran_today)
    today_base = first_hit_of_day(expr, now.date())
    today_target = daily_target(expr, now.date(), offset_min)
    tmrw_date = now.date() + timedelta(days=1)
    tmrw_base = first_hit_of_day(expr, tmrw_date)
    tomorrow = daily_target(expr, tmrw_date, offset_min)
    today_shift = _shift_minutes(today_base, today_target)
    return {
        "next_run": nr.timestamp() if nr else None,
        # 今天已到计划点但还没执行（如服务停机后恢复）→ 调度线程约 20 秒内补跑
        "pending": bool(nr and nr <= now),
        "ran_today": ran_today,
        "today_target": today_target.timestamp() if today_target else None,
        "today_shift": today_shift,
        "tomorrow": tomorrow.timestamp() if tomorrow else None,
        "tomorrow_shift": _shift_minutes(tmrw_base, tomorrow),
    }


def _shift_minutes(base: datetime | None, target: datetime | None) -> int | None:
    """实际计划时刻相对 cron 原始时刻的偏移分钟数（±）。"""
    if base is None or target is None:
        return None
    return int(round((target - base).total_seconds() / 60))


def today_key() -> str:
    return time.strftime("%Y-%m-%d")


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
    """遍历所有用户：到各自（cron + 随机偏移）时刻且当天未跑过时执行其账号签到。

    返回是否触发了至少一个用户的签到。抽成独立函数便于单测，异常由调用方处理。
    若此刻已有签到任务在执行（全局锁被占），先不标记当天已跑，
    下轮（约 20 秒后）再试，避免"错过唯一触发点导致当天漏签"。
    """
    triggered = False
    today = today_key()
    for user in db.list_users():
        expr, offset_min = user_schedule(user)
        if validate_cron(expr):
            _warn_bad_cron(expr)
            continue
        target = daily_target(expr, now.date(), offset_min)
        if target is None or now < target:
            continue
        if user.get("last_auto_checkin_date") == today:
            continue
        accounts = [a for a in db.list_accounts(user["id"]) if a["enabled"]]
        # 无启用账号时先不标记：同一分钟内新增账号后仍可触发
        if not accounts:
            continue
        if not checkin_service.try_acquire():
            print("[scheduler] 已有签到任务在执行，稍后重试自动签到", flush=True)
            return triggered
        try:
            db.set_user_last_run(user["id"], today)  # 取得执行权后再标记，防止重入
            shift = f" 偏移={offset_min}分" if offset_min else ""
            print(f"[scheduler] 触发每日签到 user={user['username']} "
                  f"(cron={expr!r}{shift} 实际={target:%H:%M})，"
                  f"共 {len(accounts)} 个账号", flush=True)
            checkin_service.run_checkin_all_locked(user["id"])
            triggered = True
        except Exception as e:
            print(f"[scheduler] 签到执行失败: {e}", flush=True)
        finally:
            checkin_service.release()
    return triggered


def _quota_expired(account: dict) -> bool:
    """账号的持久化额度快照是否已标记「登录已失效」。

    ``_refresh_rejected`` 标志只在客户端实例内存里（to_cred 会剥掉下划线键），
    跨轮识别死号必须靠落库的快照 expired 标志；重新授权会清空快照，巡检随之恢复。
    """
    try:
        data = json.loads(account.get("quota_json") or "{}")
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and bool(data.get("expired"))


def _mark_account_expired(account: dict) -> None:
    """把「登录已失效」写进账号的额度快照（与 quota_service 的失效标记同格式），
    页面即可提示重新授权，后续巡检轮也据此跳过、不再空打刷新接口。"""
    try:
        result = credit_parse.error_result("登录已失效，请重新授权", expired=True)
        result["updated_at"] = db.now_ts()
        db.set_account_quota(account["id"], json.dumps(result, ensure_ascii=False),
                             result["updated_at"])
    except Exception as e:
        print(f"[keepalive] 标记失效快照失败 id={account.get('id')}: {e}", flush=True)


def run_token_keepalive() -> tuple[int, int]:
    """Token 保活巡检：遍历**全部**账号（含禁用、未勾选反代），临期即刷新并落库。

    禁用账号不参与签到/额度刷新/反代，此前其 accessToken 一旦过期只能重新授权；
    本巡检用 refreshToken 定期换新，保证之后重新启用时登录状态仍然有效。
    只有进入 REFRESH_MARGIN 临期窗口才发网络请求，健康账号零开销。

    refreshToken 被平台明确拒绝时把额度快照标记为「登录已失效」并停止后续刷新
    （重新授权清空快照后自动恢复）；纯网络失败只记日志，下轮重试。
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
                if not client.needs_refresh():
                    continue
                if _quota_expired(account):
                    dead += 1  # 已确认失效：等重新授权，不再每轮空打刷新接口
                    continue
                try:
                    ok = client.refresh()
                except Exception as e:
                    print(f"[keepalive] ⚠ 「{account['name']}」刷新异常: {e}", flush=True)
                    ok = False
                rejected = bool(client.cred.get("_refresh_rejected")) \
                    or getattr(client, "refresh_rejected", False)
                if ok:
                    client._persist()
                    refreshed += 1
                    print(f"[keepalive] ✓ 「{account['name']}」token 已续期，"
                          f"新过期时间 {client._fmt_ts(client.expires_at)}", flush=True)
                elif rejected:
                    dead += 1
                    _mark_account_expired(account)
                    print(f"[keepalive] ⚠ 「{account['name']}」refreshToken 已被平台"
                          f"拒绝，已标记「登录已失效」，请重新授权", flush=True)
                else:
                    print(f"[keepalive] ⚠ 「{account['name']}」token 刷新未成功"
                          f"（网络/平台异常），下轮重试", flush=True)
    finally:
        checkin_service.release()
    return refreshed, dead


def keepalive_loop() -> None:
    """后台保活线程：启动先跑一轮兜底（找回停机期间临期的账号），之后按间隔巡检。"""
    while True:
        try:
            refreshed, dead = run_token_keepalive()
            if refreshed or dead:
                print(f"[keepalive] 本轮续期 {refreshed} 个账号，"
                      f"{dead} 个需重新授权", flush=True)
        except Exception as e:
            print(f"[keepalive] 巡检异常: {e}", flush=True)
        time.sleep(max(1, config.TOKEN_KEEPALIVE_HOURS) * 3600)


def scheduler_loop() -> None:
    """后台调度线程：每 20 秒检查一次是否到达计划时刻。"""
    last_purge = 0.0  # 按时间戳计时：签到补跑拖慢本轮也不会漏掉清理或重复执行
    while True:
        try:
            run_due_checkin(datetime.now())
            # 每半小时清理一次过期会话、OAuth 流程与过期日志（按各用户保留期）
            if time.time() - last_purge >= 1800:
                last_purge = time.time()
                db.purge_expired_sessions()
                db.purge_expired_flows()
                removed = purge_expired_logs()
                if removed:
                    print(f"[scheduler] 已清理过期日志 {removed} 条", flush=True)
        except Exception as e:
            print(f"[scheduler] 调度异常: {e}", flush=True)
        time.sleep(20)


def start_scheduler() -> None:
    threading.Thread(target=scheduler_loop, daemon=True, name="checkin-scheduler").start()
    if config.TOKEN_KEEPALIVE_HOURS > 0:
        threading.Thread(target=keepalive_loop, daemon=True,
                         name="token-keepalive").start()
