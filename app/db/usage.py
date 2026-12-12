"""数据层：模型用量按日聚合。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
import time
import uuid

from .core import db, now_ts


# ---------------------------------------------------------------------------
# usage daily（模型用量统计：账号级日聚合，默认保留 7 天）
# ---------------------------------------------------------------------------
USAGE_RETENTION_DAYS = 7     # 统计数据默认保留天数（issue #2 口径）

_usage_daily_id_seq = [0]


def bump_usage_daily(user_id: str, platform: str, account_id: str,
                     account_name: str, model: str,
                     prompt_tokens: int, completion_tokens: int,
                     day: str | None = None) -> None:
    """累加一次反代调用的用量（与 proxy_logs 落库同事务口 _log 调用）。

    day 为本地日期（YYYY-MM-DD），None 时按当前时间取——与
    date(created_at,'localtime') 口径一致，受 TZ 环境变量控制。
    token 缺失（上游没回 usage）时只累计请求数，不虚构 token。
    """
    if not user_id or not model:
        return
    if not day:
        day = time.strftime("%Y-%m-%d")
    # 主键用 uuid + 序列后缀：同一毫秒内多次调用也不会撞 id
    _usage_daily_id_seq[0] = (_usage_daily_id_seq[0] + 1) % 4096
    row_id = f"{uuid.uuid4().hex}{_usage_daily_id_seq[0]:03x}"
    with db() as conn:
        row = conn.execute(
            "SELECT id FROM usage_daily WHERE user_id=? AND platform=? AND "
            "account_id=? AND model=? AND day=?",
            (user_id, platform, account_id, model, day)).fetchone()
        if row:
            conn.execute(
                "UPDATE usage_daily SET requests=requests+1, "
                "prompt_tokens=prompt_tokens+?, "
                "completion_tokens=completion_tokens+?, account_name=?, "
                "updated_at=? WHERE id=?",
                (prompt_tokens, completion_tokens, account_name, now_ts(),
                 row["id"]))
        else:
            conn.execute(
                "INSERT INTO usage_daily(id, user_id, platform, account_id, "
                "account_name, model, day, requests, prompt_tokens, "
                "completion_tokens, updated_at) VALUES(?,?,?,?,?,?,?,1,?,?,?)",
                (row_id, user_id, platform, account_id, account_name, model,
                 day, prompt_tokens, completion_tokens, now_ts()))


def list_usage_daily(user_id: str, days: int = USAGE_RETENTION_DAYS,
                     platform: str = "", account_id: str = "") -> list:
    """最近 N 天（含今天）的账号级模型用量明细行（按天升序）。

    可选按 platform / account_id 过滤；account_name 已按账号表现名补齐
    （账号删除后历史统计仍可读）。
    """
    cutoff = time.strftime("%Y-%m-%d", time.localtime(now_ts() - (days - 1) * 86400))
    q = ("SELECT u.*, a.name AS live_name FROM usage_daily u "
         "LEFT JOIN accounts a ON a.id = u.account_id "
         "WHERE u.user_id=? AND u.day >= ?")
    vals: list = [user_id, cutoff]
    if platform:
        q += " AND u.platform=?"
        vals.append(platform)
    if account_id:
        q += " AND u.account_id=?"
        vals.append(account_id)
    q += " ORDER BY u.day, u.platform, u.account_id, u.model"
    with db() as conn:
        rows = conn.execute(q, vals).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if not (d.get("account_name") or ""):
            d["account_name"] = d.pop("live_name", None) or ""
        else:
            d.pop("live_name", None)
        out.append(d)
    return out


def purge_expired_usage(retention_days: int = USAGE_RETENTION_DAYS) -> int:
    """删除超过保留期的用量统计行（随日志清理同线程每 30 分钟跑一次）。"""
    if retention_days <= 0:
        return 0
    cutoff = time.strftime(
        "%Y-%m-%d", time.localtime(now_ts() - retention_days * 86400))
    with db() as conn:
        cur = conn.execute("DELETE FROM usage_daily WHERE day < ?", (cutoff,))
        return cur.rowcount


