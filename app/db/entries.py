"""数据层：聚合路由：entry 模型 / 成员 / 成员健康统计。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from .core import db, new_id, now_ts


# ---------------------------------------------------------------------------
# 聚合路由（入口模型）：全部按用户隔离
# ---------------------------------------------------------------------------
def list_entry_models(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM entry_models WHERE user_id=? ORDER BY sort_order, created_at",
            (user_id,)).fetchall()
        return [dict(r) for r in rows]


def get_entry_model(eid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM entry_models WHERE id=? AND user_id=?",
                         (eid, user_id)).fetchone()
        return dict(r) if r else None


def find_entry_model_by_name(user_id: str, name: str):
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM entry_models WHERE user_id=? AND name=?",
            (user_id, name)).fetchone()
        return dict(r) if r else None


def create_entry_model(user_id: str, name: str, description: str = "",
                       strategy: str = "failover", sticky: int = 0,
                       enabled: int = 1, sort_order: int = 0,
                       eid: str | None = None,
                       reasoning_effort: str = "",
                       effort_mode: str = "off",
                       routing_mode: str = "ordered") -> str:
    eid = eid or new_id()
    ts = now_ts()
    with db() as conn:
        conn.execute(
            "INSERT INTO entry_models(id, user_id, name, description, strategy, "
            "sticky, enabled, sort_order, created_at, updated_at, "
            "reasoning_effort, effort_mode, routing_mode) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, user_id, name, description, strategy, 1 if sticky else 0,
             1 if enabled else 0, sort_order, ts, ts,
             reasoning_effort or None, effort_mode or "off",
             routing_mode or "ordered"))
    return eid


def update_entry_model(eid: str, user_id: str, **fields) -> None:
    if not fields:
        return
    allowed = {"name", "description", "strategy", "sticky", "enabled",
               "sort_order", "reasoning_effort", "effort_mode", "routing_mode",
               "member_mode", "member_rules", "last_synced_at",
               "last_sync_summary"}
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k}=?")
        vals.append(v)
    if not sets:
        return
    sets.append("updated_at=?")
    vals.append(now_ts())
    vals.extend([eid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE entry_models SET {', '.join(sets)} WHERE id=? AND user_id=?", vals)


def delete_entry_model(eid: str, user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM entry_model_members WHERE entry_id=? AND user_id=?",
                     (eid, user_id))
        conn.execute("DELETE FROM entry_member_stats WHERE entry_id=? AND user_id=?",
                     (eid, user_id))
        conn.execute("DELETE FROM entry_models WHERE id=? AND user_id=?", (eid, user_id))


def list_entry_members(eid: str, user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM entry_model_members WHERE entry_id=? AND user_id=? "
            "ORDER BY sort_order, created_at", (eid, user_id)).fetchall()
        return [dict(r) for r in rows]


def add_entry_member(eid: str, user_id: str, platform: str, model: str,
                     weight: int = 1, sort_order: int | None = None,
                     enabled: int = 1, mid: str | None = None) -> str:
    """追加成员到入口模型末尾（sort_order 未指定时取当前最大值 +1）。"""
    mid = mid or new_id()
    with db() as conn:
        if sort_order is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) AS m FROM entry_model_members "
                "WHERE entry_id=? AND user_id=?", (eid, user_id)).fetchone()
            sort_order = int(row["m"]) + 1
        conn.execute(
            "INSERT INTO entry_model_members(id, entry_id, user_id, platform, model, "
            "weight, sort_order, enabled, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, eid, user_id, platform, model, max(1, int(weight or 1)),
             sort_order, 1 if enabled else 0, now_ts()))
    return mid


def update_entry_member(mid: str, user_id: str, **fields) -> None:
    allowed = {"weight", "sort_order", "enabled", "model", "platform"}
    sets, vals = [], []
    for k, v in fields.items():
        if k not in allowed:
            continue
        sets.append(f"{k}=?")
        vals.append(v)
    if not sets:
        return
    vals.extend([mid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE entry_model_members SET {', '.join(sets)} "
            f"WHERE id=? AND user_id=?", vals)


def delete_entry_member(mid: str, user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM entry_member_stats WHERE member_id=? AND user_id=?",
                     (mid, user_id))
        conn.execute("DELETE FROM entry_model_members WHERE id=? AND user_id=?",
                     (mid, user_id))


def reorder_entry_members(eid: str, user_id: str, ordered_ids: list[str]) -> None:
    """按给定 id 顺序重写 sort_order（不在列表里的成员保持相对顺序排在后面）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id FROM entry_model_members WHERE entry_id=? AND user_id=? "
            "ORDER BY sort_order, created_at", (eid, user_id)).fetchall()
        existing = [r["id"] for r in rows]
        ordered = [m for m in ordered_ids if m in existing]
        ordered += [m for m in existing if m not in ordered]
        for idx, mid in enumerate(ordered):
            conn.execute(
                "UPDATE entry_model_members SET sort_order=? WHERE id=? AND user_id=?",
                (idx, mid, user_id))


def reorder_entry_models(user_id: str, ordered_ids: list[str]) -> None:
    with db() as conn:
        rows = conn.execute(
            "SELECT id FROM entry_models WHERE user_id=? ORDER BY sort_order, created_at",
            (user_id,)).fetchall()
        existing = [r["id"] for r in rows]
        ordered = [m for m in ordered_ids if m in existing]
        ordered += [m for m in existing if m not in ordered]
        for idx, eid in enumerate(ordered):
            conn.execute("UPDATE entry_models SET sort_order=? WHERE id=? AND user_id=?",
                         (idx, eid, user_id))


# ---------------------------------------------------------------------------
# 入口模型成员性能统计（路由排序 + 管理页展示；按用户隔离）
# ---------------------------------------------------------------------------
_STATS_COLUMNS = ("attempts", "success", "failure", "ttfb_ms", "ttfb_samples",
                  "speed_tps", "speed_samples", "last_ttfb_ms",
                  "last_speed_tps", "last_error", "last_at", "recent_json")


def list_entry_member_stats(user_id: str, entry_id: str = "") -> list:
    sql = ("SELECT * FROM entry_member_stats WHERE user_id=?")
    args: list = [user_id]
    if entry_id:
        sql += " AND entry_id=?"
        args.append(entry_id)
    with db() as conn:
        rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]


def upsert_entry_member_stats(user_id: str, entry_id: str, member_id: str,
                              data: dict) -> None:
    """整行覆盖写（调用方已在内存里维护完整行，省掉 read-modify-write）。"""
    vals = []
    for key in _STATS_COLUMNS:
        v = data.get(key)
        if key == "last_error":
            v = (v or "")[:200] or None
        elif key == "recent_json":
            v = v if isinstance(v, str) and v else "[]"
        vals.append(v)
    with db() as conn:
        conn.execute(
            "INSERT INTO entry_member_stats(user_id, entry_id, member_id, "
            + ", ".join(_STATS_COLUMNS) + ", updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(entry_id, member_id) DO UPDATE SET "
            + ", ".join(f"{k}=excluded.{k}" for k in _STATS_COLUMNS)
            + ", user_id=excluded.user_id, updated_at=excluded.updated_at",
            [user_id, entry_id, member_id, *vals, now_ts()])


def delete_entry_member_stats(entry_id: str, user_id: str,
                              member_id: str = "") -> None:
    sql = "DELETE FROM entry_member_stats WHERE entry_id=? AND user_id=?"
    args: list = [entry_id, user_id]
    if member_id:
        sql += " AND member_id=?"
        args.append(member_id)
    with db() as conn:
        conn.execute(sql, args)


