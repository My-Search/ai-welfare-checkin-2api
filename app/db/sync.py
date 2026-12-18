"""数据层：WebDAV 同步设置 / 删除意图日志。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
import json
import threading
from contextlib import contextmanager

from ..core import sync_keys
from .core import _open_credentials, db, now_ts


# ---------------------------------------------------------------------------
# WebDAV 同步（设置 + 水位；按用户隔离）
# ---------------------------------------------------------------------------
# 设计说明：同步不靠给 accounts/groups_ 加 changed_at 列来追踪改动（写入路径
# 有十几处，漏一处就是永久不同步），而是把「上次成功同步时每条记录的内容摘要」
# 存进 sync_state.meta_json。当前内容算摘要与它比较 → 得出本地改动；远端文件
# 与它比较 → 得出远端改动。这样任何写入路径（含直接改库、脚本导入）都天然被
# 覆盖，也天然得到三方合并所需的共同祖先（base）。
SYNC_SETTING_FIELDS = (
    "enabled", "url", "username", "password_enc", "passphrase_enc", "directory",
    "filename", "auth_type", "ca_bundle", "allow_plain_http",
    "allow_insecure_tls", "interval_minutes", "last_run_at", "last_ok_at",
    "last_error", "updated_at",
)


def get_sync_settings(user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM sync_settings WHERE user_id=?",
                         (user_id,)).fetchone()
        return dict(r) if r else None


def list_sync_settings() -> list:
    """全部用户的同步配置（后台同步线程遍历用）。"""
    with db() as conn:
        rows = conn.execute("SELECT * FROM sync_settings WHERE enabled=1").fetchall()
        return [dict(r) for r in rows]


def save_sync_settings(user_id: str, **fields) -> None:
    """写入同步配置（只接受白名单字段，缺省补默认值后 upsert）。"""
    clean = {k: v for k, v in fields.items() if k in SYNC_SETTING_FIELDS}
    clean["updated_at"] = now_ts()
    existing = get_sync_settings(user_id)
    if existing is None:
        cols = ["user_id", *clean.keys()]
        marks = ",".join("?" * len(cols))
        with db() as conn:
            conn.execute(
                f"INSERT INTO sync_settings({', '.join(cols)}) VALUES({marks})",
                [user_id, *clean.values()])
        return
    sets = ", ".join(f"{k}=?" for k in clean)
    with db() as conn:
        conn.execute(f"UPDATE sync_settings SET {sets} WHERE user_id=?",
                     [*clean.values(), user_id])


def get_sync_state(user_id: str) -> dict:
    """同步水位：``{etag, last_sync_at, meta}``（无记录返回空骨架）。"""
    with db() as conn:
        r = conn.execute("SELECT * FROM sync_state WHERE user_id=?",
                         (user_id,)).fetchone()
    if not r:
        return {"etag": None, "last_sync_at": None, "meta": {}}
    try:
        meta = json.loads(r["meta_json"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    return {"etag": r["etag"], "last_sync_at": r["last_sync_at"],
            "meta": meta if isinstance(meta, dict) else {}}


def save_sync_state(user_id: str, etag: str | None, meta: dict,
                    last_sync_at: float | None = None) -> None:
    payload = json.dumps(meta or {}, ensure_ascii=False)
    ts = now_ts()
    with db() as conn:
        conn.execute(
            "INSERT INTO sync_state(user_id, etag, last_sync_at, meta_json, updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "etag=excluded.etag, last_sync_at=excluded.last_sync_at, "
            "meta_json=excluded.meta_json, updated_at=excluded.updated_at",
            (user_id, etag, last_sync_at if last_sync_at is not None else ts,
             payload, ts))


def delete_sync_data(user_id: str) -> None:
    """删除同步配置与水位（远端文件不动：那是另一台机器共享的）。"""
    with db() as conn:
        conn.execute("DELETE FROM sync_settings WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM sync_state WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM sync_delete_journal WHERE user_id=?", (user_id,))


# ---------------------------------------------------------------------------
# sync_delete_journal（删除意图日志：智能同步的意图证据，见 update.sql v1.4.0）
#
# 三方合并只能从「base 有、本地无」**推断**删除，推不断真删与误清库；有了
# 删除发生时记下的意图，同步才能自动做对的事：真删传播、误删自愈（见
# webdav_sync.run_sync）。所有删除路径都经由 db 层挂钩自动记录，调用方无需
# 关心；唯一要显式标来源的是覆盖导入（restore）与同步自身（sync，不记录）。
# ---------------------------------------------------------------------------
_delete_origin = threading.local()


@contextmanager
def deletion_origin(origin: str):
    """标记当前线程随后发生的记录删除的来源。

    ``user``（默认）：界面/管理员操作，按「有意图」传播；
    ``restore``：覆盖导入连带的清空，同样视为有意图；
    ``sync``：同步自身应用远端墓碑/自愈写回——**不记录**，否则会把同步
    产生的删除误当成本机新意图，一层层自我放大。
    """
    prev = getattr(_delete_origin, "v", None)
    _delete_origin.v = origin
    try:
        yield
    finally:
        _delete_origin.v = prev


def _record_deletes(user_id: str, keys) -> None:
    """按当前 origin 记录删除意图（同键覆盖保留最近一次）；sync 来源跳过。"""
    origin = getattr(_delete_origin, "v", None) or "user"
    keys = [k for k in keys if k]
    if origin == "sync" or not keys:
        return
    ts = now_ts()
    with db() as conn:
        conn.executemany(
            "INSERT INTO sync_delete_journal(user_id, key, deleted_at, origin) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id, key) DO UPDATE SET "
            "deleted_at=excluded.deleted_at, origin=excluded.origin",
            [(user_id, k, ts, origin) for k in set(keys)])


def _clear_deletes(user_id: str, keys) -> None:
    keys = [k for k in keys if k]
    if not keys:
        return
    marks = ",".join("?" * len(keys))
    with db() as conn:
        conn.execute(
            f"DELETE FROM sync_delete_journal WHERE user_id=? AND key IN ({marks})",
            (user_id, *keys))


def get_sync_delete_keys(user_id: str) -> set[str]:
    """本机尚未传播的删除意图（自然键集合）。"""
    with db() as conn:
        rows = conn.execute("SELECT key FROM sync_delete_journal WHERE user_id=?",
                            (user_id,)).fetchall()
        return {r["key"] for r in rows}


def clear_sync_deletes(user_id: str, keys) -> None:
    """清除已消费（墓碑已传播）或已作废（记录复活）的删除意图。"""
    _clear_deletes(user_id, keys)


def prune_sync_deletes(user_id: str, older_than: float) -> None:
    """清理超期删除意图（与墓碑 TTL 同窗口，防止日志无限增长）。"""
    with db() as conn:
        conn.execute("DELETE FROM sync_delete_journal "
                     "WHERE user_id=? AND deleted_at<?", (user_id, older_than))


def provider_slug_map(user_id: str) -> dict[str, str]:
    """本用户自定义提供商的 ``本机 id → slug`` 映射（同步平台串归一化用）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, slug FROM custom_providers WHERE user_id=?",
            (user_id,)).fetchall()
    return {str(r["id"]): str(r["slug"] or "") for r in rows if r["slug"]}


def _account_row_key(row: dict, user_id: str = "",
                     slug_by_pid: dict[str, str] | None = None) -> str:
    # 防御：万一有调用方递进来的是原始库行（密文），也按明文算自然键——
    # 密文每次写入都不同，拿它当身份会让删除意图和同步对不上号。
    if slug_by_pid is None and user_id:
        slug_by_pid = provider_slug_map(user_id)
    return sync_keys.account_key(
        row.get("platform"), row.get("uid"),
        sync_keys.credentials_of(_open_credentials(row.get("credentials"))),
        fallback_id=row.get("id"), slug_by_pid=slug_by_pid)


def _group_keys_of(user_id: str, groups: list, slug_by_pid=None) -> list[str]:
    if slug_by_pid is None:
        slug_by_pid = provider_slug_map(user_id)
    by_id = {g["id"]: g for g in groups}
    return [sync_keys.group_key(g, by_id, slug_by_pid=slug_by_pid) for g in groups]
