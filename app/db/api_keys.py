"""数据层：反代 API Key（密文 + 哈希索引）。

连接与凭据编解码见 ``core.py``；本模块只做该领域的 SQL，不反向依赖
上层（``app.db`` 包在 ``__init__`` 汇总导出）。
"""
import hashlib
import threading

from ..core import secrets as secret_store
from .core import db, new_id, now_ts


# ---------------------------------------------------------------------------
# api keys / proxy logs（OpenAI 兼容反代）
# ---------------------------------------------------------------------------
# Key 落盘加密 + 哈希索引：``key`` 列是密文（界面显示时解密），``key_hash`` 是
# sha256（唯一索引），反代鉴权按哈希反查——热路径只做一次哈希，不必解密全表。
def _api_key_hash(key: str) -> str:
    import hashlib

    return hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()


def _seal_api_key(key: str) -> str:
    return secret_store.encrypt_text(key, secret_store.API_KEY_PURPOSE)


def _open_api_key(value: str) -> str:
    return secret_store.decrypt_text(value if isinstance(value, str) else "",
                                     secret_store.API_KEY_PURPOSE)


def _api_key_row(row) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    if "key" in out:
        out["key"] = _open_api_key(out.get("key"))
    return out


def migrate_api_keys() -> int:
    """把存量明文 Key 改成「密文 + 哈希」；幂等（启动时调一次）。"""
    changed = 0
    with db() as conn:
        rows = conn.execute("SELECT id, key, key_hash FROM api_keys").fetchall()
        for row in rows:
            plain = _open_api_key(row["key"])
            digest = _api_key_hash(plain)
            # 加密带随机 nonce，每写一次都不同：已经「密文 + 正确哈希」就别再写，
            # 否则每次启动都会把所有行重写一遍。
            if secret_store.is_encrypted(row["key"]) and row["key_hash"] == digest:
                continue
            conn.execute("UPDATE api_keys SET key=?, key_hash=? WHERE id=?",
                         (_seal_api_key(plain), digest, row["id"]))
            changed += 1
    return changed


def list_api_keys(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM api_keys WHERE user_id=? ORDER BY created_at DESC",
            (user_id,)
        ).fetchall()
        return [_api_key_row(r) for r in rows]


def get_api_key(kid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE id=? AND user_id=?",
                         (kid, user_id)).fetchone()
        return _api_key_row(r)


def find_api_key_by_value(key: str):
    """按 Key 值反查（全局，反代鉴权入口；返回值含 user_id 以确定账号归属）。"""
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE key_hash=?",
                         (_api_key_hash(key),)).fetchone()
        if r is None:
            # 迁移执行前的极端窗口：退回按旧明文列查，命中后照常解密返回。
            r = conn.execute("SELECT * FROM api_keys WHERE key=?",
                             (key,)).fetchone()
        return _api_key_row(r)


def create_api_key(user_id: str, name: str, key: str,
                   kid: str | None = None) -> str:
    kid = kid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO api_keys(id, user_id, name, key, key_hash, enabled, "
            "created_at) VALUES(?,?,?,?,?,1,?)",
            (kid, user_id, name, _seal_api_key(key), _api_key_hash(key), now_ts()),
        )
    return kid


def update_api_key(kid: str, user_id: str, name: str | None = None,
                   enabled: int | None = None) -> None:
    sets, vals = [], []
    if name is not None:
        sets.append("name=?")
        vals.append(name)
    if enabled is not None:
        sets.append("enabled=?")
        vals.append(enabled)
    if not sets:
        return
    vals.extend([kid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE api_keys SET {', '.join(sets)} WHERE id=? AND user_id=?", vals)


def delete_api_key(kid: str, user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM api_keys WHERE id=? AND user_id=?", (kid, user_id))


# 热路径用量回写节流：反代每个请求都调 touch_api_key，若每次都同步写库，
# SQLite 写锁会被高频请求串成瓶颈。这里按 key 在内存累计，最多每 2 秒刷一次盘；
# 首次使用（无缓存记录）立即写，进程退出时最多丢失最后 2 秒的计数（仅供展示）。
_TOUCH_INTERVAL = 2.0
_TOUCH_STATE: dict[str, tuple[float, int]] = {}
_TOUCH_LOCK = threading.Lock()


def touch_api_key(kid: str) -> None:
    now = now_ts()
    state = _TOUCH_STATE.get(kid)
    if state is not None and now - state[0] < _TOUCH_INTERVAL:
        _TOUCH_STATE[kid] = (state[0], state[1] + 1)
        return
    pending = (state[1] if state is not None else 0) + 1
    _TOUCH_STATE[kid] = (now, 0)
    with _TOUCH_LOCK:
        try:
            with db() as conn:
                conn.execute(
                    "UPDATE api_keys SET last_used_at=?, request_count=request_count+? "
                    "WHERE id=?",
                    (now, pending, kid),
                )
        except Exception:  # noqa: BLE001 - 统计回写失败不影响鉴权/转发
            _TOUCH_STATE[kid] = (now, pending - 1)



