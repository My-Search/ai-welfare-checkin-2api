"""数据层：用户 / 会话 / 用户级平台顺序。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from .core import db, new_id, now_ts


# ---------------------------------------------------------------------------
def user_count() -> int:
    with db() as conn:
        return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def get_user_by_name(username: str):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()


def get_user(uid: str):
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def create_user(username: str, password_hash: str, is_admin: int = 0):
    with db() as conn:
        conn.execute(
            "INSERT INTO users(id, username, password_hash, is_admin, created_at) "
            "VALUES(?,?,?,?,?)",
            (new_id(), username, password_hash, is_admin, now_ts()),
        )


def create_session(token: str, user_id: str, ttl_hours: float) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?,?,?,?)",
            (token, user_id, now_ts(), now_ts() + ttl_hours * 3600),
        )


def get_session(token: str):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM sessions WHERE token=?", (token,)
        ).fetchone()


def delete_session(token: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))


def purge_expired_sessions() -> None:
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_ts(),))


def list_users() -> list:
    """全部用户（含各自签到/日志设置；调度器按用户分派用）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username, is_admin, created_at, checkin_schedule, "
            "checkin_schedule_offset, last_auto_checkin_date, "
            "auto_checkin_done_slots, log_retention_days "
            "FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_schedule(uid: str) -> dict:
    """用户的签到设置：{schedule, offset, last_run_date, done_slots}（NULL 表示未设置）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT checkin_schedule, checkin_schedule_offset, "
            "last_auto_checkin_date, auto_checkin_done_slots "
            "FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            return {"schedule": None, "offset": None, "last_run_date": None,
                    "done_slots": None}
        return {
            "schedule": row["checkin_schedule"],
            "offset": row["checkin_schedule_offset"],
            "last_run_date": row["last_auto_checkin_date"],
            "done_slots": row["auto_checkin_done_slots"],
        }


def set_user_schedule(uid: str, schedule: str | None = None,
                      offset: str | None = None) -> None:
    sets, vals = [], []
    if schedule is not None:
        sets.append("checkin_schedule=?")
        vals.append(str(schedule))
    if offset is not None:
        sets.append("checkin_schedule_offset=?")
        vals.append(str(offset))
    if not sets:
        return
    vals.append(uid)
    with db() as conn:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)


def set_user_done_slots(uid: str, date_str: str, slots_json: str) -> None:
    """落库「当天已完成时段」标记（last_auto_checkin_date 与 slots 同源写入）。

    slots_json 为 scheduler.dump_done_slots 的产物，只含当天；跨天自动失效，
    无需清理任务。两者必须一起写：只改日期会把过期的 slots 留下，
    造成「当天已跑」与「哪些时段已跑」不一致。
    """
    with db() as conn:
        conn.execute(
            "UPDATE users SET last_auto_checkin_date=?, auto_checkin_done_slots=? "
            "WHERE id=?", (date_str, slots_json, uid))


def set_user_log_retention(uid: str, days: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET log_retention_days=? WHERE id=?", (days, uid))


def reset_first_admin_password(password_hash: str) -> str | None:
    """重置第一个管理员的密码，返回被重置的用户名；无管理员返回 None。"""
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                     (password_hash, row["id"]))
        return row["username"]


def update_user(uid: str, username: str | None = None,
                password_hash: str | None = None) -> None:
    sets, vals = [], []
    if username is not None:
        sets.append("username=?")
        vals.append(username)
    if password_hash is not None:
        sets.append("password_hash=?")
        vals.append(password_hash)
    if not sets:
        return
    vals.append(uid)
    with db() as conn:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)


def delete_user(uid: str) -> None:
    """删除用户及其全部数据（会话/账号/分组/日志/Key/OAuth 流程）。

    管理员账号不允许删除（is_admin=0 条件兜底）。
    """
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM checkin_logs WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM proxy_logs WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM accounts WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM user_platform_order WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM groups_ WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM oauth_flows WHERE user_id=?", (uid,))
        # 聚合路由：成员统计先于入口模型清，避免留下孤儿统计行
        conn.execute("DELETE FROM entry_member_stats WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM entry_model_members WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM entry_models WHERE user_id=?", (uid,))
        # WebDAV 同步配置与水位（含加密后的远端口令，随用户一并清除）
        conn.execute("DELETE FROM sync_settings WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM sync_state WHERE user_id=?", (uid,))
        # 自定义提供商 / 模型用量 / 同步删除意图日志（此前遗漏，删用户后会残留孤儿行）
        conn.execute("DELETE FROM custom_providers WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM usage_daily WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM sync_delete_journal WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE id=? AND is_admin=0", (uid,))


# ---------------------------------------------------------------------------
# 平台优先级（账号管理页拖拽平台根重排；越靠上优先级越高）
# ---------------------------------------------------------------------------
def list_user_platform_order(user_id: str) -> list[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT platform FROM user_platform_order WHERE user_id=? "
            "ORDER BY sort_order", (user_id,)).fetchall()
        return [r["platform"] for r in rows]


def reorder_user_platforms(user_id: str, platforms: list[str]) -> None:
    """整份替换该用户的平台优先级；未列出的平台在读取侧自然排到末尾。"""
    with db() as conn:
        conn.execute("DELETE FROM user_platform_order WHERE user_id=?", (user_id,))
        for idx, platform in enumerate(platforms):
            conn.execute(
                "INSERT INTO user_platform_order(user_id, platform, sort_order) "
                "VALUES(?,?,?)", (user_id, platform, idx))

