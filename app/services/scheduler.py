"""每日定时签到调度器：每分钟检查一次是否到达 cron 时间点，避免重复触发。

支持标准 5 字段 cron（分 时 日 月 周），自带一个极简实现，
匹配当天/当分钟则触发。状态存 meta 表，重启不重复跑。
"""
import calendar
import threading
import time
from datetime import datetime

from .. import config, db
from . import checkin_service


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


def cron_matches(expr: str, dt: datetime) -> bool:
    fields = expr.split()
    if len(fields) != 5:
        return False
    minute, hour, day, month, weekday = fields
    if not _cron_field_match(minute, dt.minute, 0, 59):
        return False
    if not _cron_field_match(hour, dt.hour, 0, 23):
        return False
    if not _cron_field_match(month, dt.month, 1, 12):
        return False
    # cron 的 weekday: 0=周日（这里转为 Python: 0=周一）
    day_ok = _cron_field_match(day, dt.day, 1, 31)
    wd_ok = _cron_field_match(weekday, (dt.weekday() + 1) % 7, 0, 6)
    day_limited = day != "*"
    wd_limited = weekday != "*"
    # 日/周 同时受限时：任一匹配即触发（cron 标准语义）；单独受限则必须匹配
    if day_limited and wd_limited:
        if not (day_ok or wd_ok):
            return False
    elif day_limited:
        if not day_ok:
            return False
    elif wd_limited:
        if not wd_ok:
            return False
    return True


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


def _today_key() -> str:
    return time.strftime("%Y-%m-%d")


def _last_run_date() -> str:
    return db.meta_get("last_auto_checkin_date")


def _mark_run() -> None:
    db.meta_set("last_auto_checkin_date", _today_key())


_last_bad_expr = ""


def _warn_bad_cron(expr: str) -> None:
    """表达式不可解析时打印一次告警（只对变化后的表达式告警，避免刷屏）。"""
    global _last_bad_expr
    if _last_bad_expr != expr:
        _last_bad_expr = expr
        print(f"[scheduler] ⚠ 签到 cron 表达式无法解析: {expr!r}，"
              f"自动签到已暂停，请在「设置」中修正（格式: 分 时 日 月 周）", flush=True)


def scheduler_loop() -> None:
    """后台调度线程：每分钟检查 cron，命中且当天未跑过则执行。"""
    while True:
        try:
            now = datetime.now()
            expr = db.meta_get("checkin_schedule", config.CHECKIN_SCHEDULE)
            if validate_cron(expr):
                _warn_bad_cron(expr)
            elif cron_matches(expr, now) and _last_run_date() != _today_key():
                accounts = [a for a in db.list_accounts() if a["enabled"]]
                # 无启用账号时先不标记：同一分钟内新增账号后仍可触发
                if accounts:
                    _mark_run()  # 先标记防止重入
                    print(f"[scheduler] 触发每日签到 ({expr})，共 {len(accounts)} 个账号",
                          flush=True)
                    try:
                        checkin_service.run_checkin_all()
                    except Exception as e:
                        print(f"[scheduler] 签到执行失败: {e}", flush=True)
            # 清理过期会话与 OAuth 流程
            if now.minute % 30 == 0 and now.second < 60:
                db.purge_expired_sessions()
                db.purge_expired_flows()
        except Exception as e:
            print(f"[scheduler] 调度异常: {e}", flush=True)
        time.sleep(20)


def start_scheduler() -> None:
    threading.Thread(target=scheduler_loop, daemon=True, name="checkin-scheduler").start()
