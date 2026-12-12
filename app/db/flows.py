"""数据层：OAuth 流程（state / flow_id 双查，单次 claim）。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from .core import db, now_ts


# ---------------------------------------------------------------------------
# oauth flows（按发起用户隔离）
# ---------------------------------------------------------------------------
def create_oauth_flow(user_id: str, platform: str, state: str, flow_id: str,
                      device_id: str = "", machine_id: str = "",
                      ttl_seconds: int = 600, context: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO oauth_flows(user_id, state, platform, flow_id, status, "
            "device_id, machine_id, context, created_at, expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (user_id, state, platform, flow_id, "pending", device_id, machine_id,
             context or None, now_ts(), now_ts() + ttl_seconds),
        )


def get_oauth_flow(state: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM oauth_flows WHERE state=?", (state,)).fetchone()
        return dict(r) if r else None


def get_oauth_flow_by_flow_id(flow_id: str, user_id: str):
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM oauth_flows WHERE flow_id=? AND user_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (flow_id, user_id),
        ).fetchone()
        return dict(r) if r else None


def count_active_flows(platform: str) -> int:
    """仍可认领回调的活跃流程数（pending 且未过期）。"""
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM oauth_flows WHERE platform=? AND status='pending' "
            "AND expires_at >= ?", (platform, now_ts())).fetchone()["c"]


def finish_oauth_flow(state: str, status: str, result: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE oauth_flows SET status=?, result=? WHERE state=?",
            (status, result, state),
        )


def update_oauth_flow_context(state: str, context: str) -> None:
    """更新流程上下文（轮询退避等）；不改变流程状态。"""
    with db() as conn:
        conn.execute(
            "UPDATE oauth_flows SET context=? WHERE state=?",
            (context or None, state),
        )


def claim_oauth_flow(state: str) -> bool:
    """原子抢占一个 pending 流程（换一次性授权码前调用）。

    轮询与手动回调可能同时到达；授权码是一次性的，两边都去换会让后到的一方
    得到「授权码无效或已过期」。这里用 `UPDATE ... WHERE status='pending'`
    的 rowcount 做抢占，只有一个执行者能真正换码。
    """
    with db() as conn:
        cur = conn.execute(
            "UPDATE oauth_flows SET status='processing' WHERE state=? AND status='pending'",
            (state,),
        )
        return cur.rowcount == 1


def purge_expired_flows() -> None:
    with db() as conn:
        conn.execute("DELETE FROM oauth_flows WHERE expires_at < ?", (now_ts() - 3600,))


