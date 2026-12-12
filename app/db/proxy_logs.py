"""数据层：反代调用日志。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from .core import db, now_ts
from .users import list_users


def add_proxy_log(user_id: str, api_key_id: str, key_name: str, account_id: str,
                  account_name: str, platform: str, model: str, status: str,
                  stream: bool,
                  prompt_tokens: int | None = None,
                  completion_tokens: int | None = None,
                  error: str = "", route_source: str = "",
                  member_model: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO proxy_logs(user_id, api_key_id, key_name, account_id, "
            "account_name, platform, model, status, stream, prompt_tokens, "
            "completion_tokens, error, route_source, member_model, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, api_key_id, key_name, account_id, account_name, platform,
             model, status, 1 if stream else 0, prompt_tokens, completion_tokens,
             error, route_source or None, member_model or None, now_ts()),
        )
        # 每个用户只保留最近 500 条，避免无限增长（按天清理见 purge_expired_logs）
        conn.execute(
            "DELETE FROM proxy_logs WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT 500)", (user_id, user_id))


def _fill_proxy_log_names(rows: list[dict]) -> list[dict]:
    """旧日志没有 account_name 列值，读时用账号表现名补齐（账号已删则留空）。"""
    missing = {r["account_id"] for r in rows
               if not (r.get("account_name") or "") and r.get("account_id")}
    if missing:
        with db() as conn:
            marks = ",".join("?" * len(missing))
            names = {r["id"]: r["name"] for r in conn.execute(
                f"SELECT id, name FROM accounts WHERE id IN ({marks})",
                tuple(missing)).fetchall()}
        for r in rows:
            if not (r.get("account_name") or ""):
                r["account_name"] = names.get(r["account_id"]) or ""
    return rows


def list_proxy_logs(user_id: str, limit: int = 100) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
        return _fill_proxy_log_names([dict(r) for r in rows])


def count_proxy_logs(user_id: str) -> int:
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM proxy_logs WHERE user_id=?",
                            (user_id,)).fetchone()[0]


def list_proxy_logs_page(user_id: str, page: int, page_size: int) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (user_id, page_size, (page - 1) * page_size),
        ).fetchall()
        return _fill_proxy_log_names([dict(r) for r in rows])


def clear_proxy_logs(user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM proxy_logs WHERE user_id=?", (user_id,))


def purge_expired_logs(default_days: int) -> int:
    """按每用户的日志保留期删除过期日志（签到日志 + 反代调用日志）。

    保留期 NULL/未设置回退 default_days（环境变量，默认 1 天）；0 表示永不清理。
    返回删除的总行数。
    """
    deleted = 0
    cutoff_base = now_ts()
    for user in list_users():
        days = default_days if user["log_retention_days"] is None \
            else user["log_retention_days"]
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = default_days
        if days <= 0:
            continue
        cutoff = cutoff_base - days * 86400
        with db() as conn:
            cur = conn.execute(
                "DELETE FROM checkin_logs WHERE user_id=? AND created_at < ?",
                (user["id"], cutoff))
            deleted += cur.rowcount
            cur = conn.execute(
                "DELETE FROM proxy_logs WHERE user_id=? AND created_at < ?",
                (user["id"], cutoff))
            deleted += cur.rowcount
    return deleted


