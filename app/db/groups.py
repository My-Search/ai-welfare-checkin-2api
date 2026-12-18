"""数据层：账号分组。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
from ..core import sync_keys
from .core import db, new_id, now_ts
from .sync import _clear_deletes, _record_deletes, provider_slug_map


# ---------------------------------------------------------------------------
# groups（全部按用户隔离）
# ---------------------------------------------------------------------------
def list_groups(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM groups_ WHERE user_id=? ORDER BY sort_order, created_at",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_group(gid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM groups_ WHERE id=? AND user_id=?",
                         (gid, user_id)).fetchone()
        return dict(r) if r else None


def create_group(user_id: str, name: str, parent_id: str | None,
                 platform: str = "group", gid: str | None = None,
                 sort_order: int = 0) -> dict:
    gid = gid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO groups_(id, user_id, parent_id, name, platform, "
            "sort_order, created_at) VALUES(?,?,?,?,?,?,?)",
            (gid, user_id, parent_id, name, platform, sort_order, now_ts()),
        )
    # 分组复活：清掉同名路径的旧删除意图（删除后重建不应再被当成待删）
    groups = list_groups(user_id)
    g = next((x for x in groups if x["id"] == gid), None)
    if g:
        slug_by_pid = provider_slug_map(user_id)
        _clear_deletes(user_id, [sync_keys.group_key(
            g, {x["id"]: x for x in groups}, slug_by_pid=slug_by_pid)])
    return get_group(gid, user_id)


def _group_key_of(gid: str, user_id: str) -> str | None:
    groups = list_groups(user_id)
    g = next((x for x in groups if x["id"] == gid), None)
    if not g:
        return None
    return sync_keys.group_key(
        g, {x["id"]: x for x in groups},
        slug_by_pid=provider_slug_map(user_id))


def rename_group(gid: str, user_id: str, name: str) -> None:
    old_key = _group_key_of(gid, user_id)
    with db() as conn:
        conn.execute("UPDATE groups_ SET name=? WHERE id=? AND user_id=?",
                     (name, gid, user_id))
    # 分组按路径对齐：改名 = 旧路径删除 + 新路径新增，旧路径记意图便于同步传播
    new_key = _group_key_of(gid, user_id)
    if old_key and old_key != new_key:
        _record_deletes(user_id, [old_key])
        if new_key:
            _clear_deletes(user_id, [new_key])


def move_group(gid: str, user_id: str, parent_id: str | None) -> None:
    old_key = _group_key_of(gid, user_id)
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE id=? AND user_id=?",
                     (parent_id, gid, user_id))
    new_key = _group_key_of(gid, user_id)
    if old_key and old_key != new_key:
        _record_deletes(user_id, [old_key])
        if new_key:
            _clear_deletes(user_id, [new_key])


def delete_group(gid: str, user_id: str) -> None:
    """删除分组；子分组提升到其父级，账号移到其父级。"""
    g = get_group(gid, user_id)
    if not g:
        return
    # 删除意图：分组按路径对齐，记录被删分组（含已随树变化的路径语义）
    groups = list_groups(user_id)
    _record_deletes(user_id, [sync_keys.group_key(
        g, {x["id"]: x for x in groups},
        slug_by_pid=provider_slug_map(user_id))])
    parent = g["parent_id"]
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE parent_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("UPDATE accounts SET group_id=? WHERE group_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("DELETE FROM groups_ WHERE id=? AND user_id=?", (gid, user_id))


