"""数据层：签到日志。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from .core import db, now_ts


# ---------------------------------------------------------------------------
# logs（签到日志，按用户隔离）
# ---------------------------------------------------------------------------
def add_log(user_id: str, account_id: str, account_name: str, platform: str,
            status: str, credits: str, ok: bool, detail: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO checkin_logs(user_id, account_id, account_name, platform, "
            "status, credits, ok, detail, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, account_id, account_name, platform, status, credits,
             1 if ok else 0, detail, now_ts()),
        )
        # 每个用户只保留最近 500 条，避免无限增长
        conn.execute(
            "DELETE FROM checkin_logs WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM checkin_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT 500)", (user_id, user_id))


def list_logs(user_id: str, limit: int = 200, account_id: str | None = None,
              platform: str | None = None) -> list:
    q = "SELECT * FROM checkin_logs WHERE user_id=?"
    vals = [user_id]
    if account_id:
        q += " AND account_id=?"
        vals.append(account_id)
    if platform:
        q += " AND platform=?"
        vals.append(platform)
    q += " ORDER BY created_at DESC LIMIT ?"
    vals.append(limit)
    with db() as conn:
        rows = conn.execute(q, vals).fetchall()
        return [dict(r) for r in rows]


def clear_logs(user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM checkin_logs WHERE user_id=?", (user_id,))


