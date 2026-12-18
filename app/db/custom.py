"""数据层：自定义提供商。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from ..core import sync_keys
from .core import _account_row, db, new_id, now_ts
from .groups import list_groups
from .sync import (_account_row_key, _clear_deletes, _record_deletes,
                   provider_slug_map)


# ---------------------------------------------------------------------------
# custom_providers（自定义提供商，按用户隔离）
# ---------------------------------------------------------------------------
def list_custom_providers(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM custom_providers WHERE user_id=? ORDER BY created_at",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_custom_provider(pid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM custom_providers WHERE id=? AND user_id=?",
                         (pid, user_id)).fetchone()
        return dict(r) if r else None


def find_custom_provider_by_slug(user_id: str, slug: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM custom_providers WHERE user_id=? AND slug=?",
                         (user_id, slug)).fetchone()
        return dict(r) if r else None


def create_custom_provider(user_id: str, name: str, base_url: str, slug: str,
                           static_models: str = "[]",
                           pid: str | None = None,
                           created_at: float | None = None) -> dict:
    pid = pid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO custom_providers(id, user_id, name, base_url, slug, "
            "static_models, enabled, created_at) VALUES(?,?,?,?,?,?,1,?)",
            (pid, user_id, name, base_url, slug, static_models,
             created_at if created_at is not None else now_ts()),
        )
    # 提供商复活（同名 slug 重建 / 同步拉回）：作废旧删除意图
    _clear_deletes(user_id, [sync_keys.provider_key({"slug": slug, "id": pid})])
    return get_custom_provider(pid, user_id)


def update_custom_provider(pid: str, user_id: str, **fields) -> None:
    if not fields:
        return
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        vals.append(v)
    vals.extend([pid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE custom_providers SET {', '.join(sets)} "
            f"WHERE id=? AND user_id=?", vals)


def delete_custom_provider(pid: str, user_id: str) -> None:
    """删除提供商并级联清理其平台数据：分组、账号（含签到日志）。

    账号的 platform 为 ``custom:<pid>``，日志按账号 id 清除（与 delete_account
    同口径），proxy_logs 保留（历史审计按平台串展示）。

    删除意图：提供商与其名下账号、分组全部记入日志（一次删除是一个意图），
    同步据此把整棵提供商子树传播到远端。
    """
    platform = f"custom:{pid}"
    slug_by_pid = provider_slug_map(user_id)
    keys = [sync_keys.provider_key({"id": pid,
                                    "slug": (get_custom_provider(pid, user_id)
                                             or {}).get("slug")})]
    with db() as conn:
        for r in conn.execute("SELECT * FROM accounts WHERE user_id=? AND platform=?",
                              (user_id, platform)).fetchall():
            keys.append(_account_row_key(_account_row(r), user_id, slug_by_pid))
    groups = [g for g in list_groups(user_id) if g.get("platform") == platform]
    by_id = {g["id"]: g for g in groups}
    keys.extend(sync_keys.group_key(g, by_id, slug_by_pid=slug_by_pid)
                for g in groups)
    _record_deletes(user_id, keys)
    with db() as conn:
        acc_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM accounts WHERE user_id=? AND platform=?",
            (user_id, platform)).fetchall()]
        if acc_ids:
            marks = ",".join("?" * len(acc_ids))
            conn.execute(
                f"DELETE FROM checkin_logs WHERE user_id=? AND account_id IN ({marks})",
                (user_id, *acc_ids))
        conn.execute("DELETE FROM accounts WHERE user_id=? AND platform=?",
                     (user_id, platform))
        conn.execute("DELETE FROM groups_ WHERE user_id=? AND platform=?",
                     (user_id, platform))
        conn.execute("DELETE FROM custom_providers WHERE id=? AND user_id=?",
                     (pid, user_id))


