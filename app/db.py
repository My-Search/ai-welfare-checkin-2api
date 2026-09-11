"""SQLite 数据层：建表 + 轻量访问函数（sqlite3 标准库，线程安全模式）。"""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config

_local = threading.local()


def _connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        _local.conn = conn
    return conn


@contextmanager
def db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def now_ts() -> float:
    return time.time()


def new_id() -> str:
    return uuid.uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    username    TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS groups_ (
    id          TEXT PRIMARY KEY,
    parent_id   TEXT,
    name        TEXT NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'group',  -- group | workbuddy | trae
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    UNIQUE(parent_id, name)
);

CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    platform    TEXT NOT NULL,              -- workbuddy | trae
    group_id    TEXT,                       -- 所属分组（树节点），NULL 表示根
    name        TEXT NOT NULL,              -- 用户自定义命名/标记
    uid         TEXT,                       -- 平台用户标识（展示用）
    credentials TEXT NOT NULL,              -- JSON: accessToken/refreshToken/expiresAt/...
    created_at  REAL NOT NULL,
    last_checkin_at REAL,
    last_status TEXT,
    last_credits TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS checkin_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  TEXT,
    account_name TEXT,
    platform    TEXT,
    status      TEXT,
    credits     TEXT,
    ok          INTEGER,
    detail      TEXT,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_flows (
    state       TEXT PRIMARY KEY,
    platform    TEXT NOT NULL,
    flow_id     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | done | failed | expired
    result      TEXT,
    device_id   TEXT,
    machine_id  TEXT,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS api_keys (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    key         TEXT UNIQUE NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    last_used_at REAL,
    request_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS proxy_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    api_key_id  TEXT,
    key_name    TEXT,
    account_id  TEXT,
    platform    TEXT,
    model       TEXT,
    status      TEXT,
    stream      INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    error       TEXT,
    created_at  REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_group ON accounts(group_id);
CREATE INDEX IF NOT EXISTS idx_groups_parent ON groups_(parent_id);
CREATE INDEX IF NOT EXISTS idx_logs_created ON checkin_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_logs_account ON checkin_logs(account_id);
CREATE INDEX IF NOT EXISTS idx_proxy_logs_created ON proxy_logs(created_at);
"""


def _ensure_columns() -> None:
    """幂等迁移：给已有库补建新增列（SQLite 不支持 ADD COLUMN IF NOT EXISTS）。"""
    migrations = {
        "accounts": {
            "quota_json": "TEXT",
            "quota_updated_at": "REAL",
            "proxy_enabled": "INTEGER NOT NULL DEFAULT 1",
        },
    }
    with db() as conn:
        for table, columns in migrations.items():
            existing = {r["name"] for r in
                        conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not existing:
                continue
            for name, decl in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
    _ensure_columns()


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------
def meta_get(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def meta_set(key: str, value: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ---------------------------------------------------------------------------
# users / sessions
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
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username, is_admin, created_at FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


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
    """删除用户及其全部会话（管理员账号不允许删除）。"""
    with db() as conn:
        conn.execute(
            "DELETE FROM sessions WHERE user_id=? AND token IN "
            "(SELECT token FROM sessions WHERE user_id=?)", (uid, uid))
        conn.execute("DELETE FROM users WHERE id=? AND is_admin=0", (uid,))


# ---------------------------------------------------------------------------
# groups
# ---------------------------------------------------------------------------
def list_groups() -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM groups_ ORDER BY sort_order, created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def get_group(gid: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM groups_ WHERE id=?", (gid,)).fetchone()
        return dict(r) if r else None


def create_group(name: str, parent_id: str | None, platform: str = "group",
                 gid: str | None = None, sort_order: int = 0) -> dict:
    gid = gid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO groups_(id, parent_id, name, platform, sort_order, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (gid, parent_id, name, platform, sort_order, now_ts()),
        )
    return get_group(gid)


def rename_group(gid: str, name: str) -> None:
    with db() as conn:
        conn.execute("UPDATE groups_ SET name=? WHERE id=?", (name, gid))


def move_group(gid: str, parent_id: str | None) -> None:
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE id=?", (parent_id, gid))


def delete_group(gid: str) -> None:
    """删除分组；子分组提升到其父级，账号移到其父级。"""
    g = get_group(gid)
    if not g:
        return
    parent = g["parent_id"]
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE parent_id=?", (parent, gid))
        conn.execute("UPDATE accounts SET group_id=? WHERE group_id=?", (parent, gid))
        conn.execute("DELETE FROM groups_ WHERE id=?", (gid,))


# ---------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------
def list_accounts() -> list:
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]


def get_account(aid: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
        return dict(r) if r else None


def find_account_by_uid(platform: str, uid: str):
    """按 平台+用户ID 查已有账号（用于 OAuth 重复添加去重）。"""
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM accounts WHERE platform=? AND uid=? "
            "ORDER BY created_at LIMIT 1", (platform, uid)).fetchone()
        return dict(r) if r else None


def create_account(platform: str, name: str, uid: str, credentials: dict,
                   group_id: str | None, aid: str | None = None,
                   created_at: float | None = None,
                   enabled: int = 1) -> str:
    aid = aid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(id, platform, group_id, name, uid, credentials, "
            "created_at, enabled) VALUES(?,?,?,?,?,?,?,?)",
            (aid, platform, group_id, name, uid,
             json.dumps(credentials, ensure_ascii=False),
             created_at if created_at is not None else now_ts(),
             enabled),
        )
    return aid


def wipe_accounts_and_groups() -> None:
    """清空全部账号与分组（不含签到日志、用户等）。用于导入「覆盖」模式。"""
    with db() as conn:
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM groups_")


def update_account(aid: str, **fields) -> None:
    if not fields:
        return
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        if k == "credentials" and not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False)
        vals.append(v)
    vals.append(aid)
    with db() as conn:
        conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id=?", vals)


def delete_account(aid: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (aid,))
        conn.execute("DELETE FROM checkin_logs WHERE account_id=?", (aid,))


def set_account_result(aid: str, ok: bool, status: str, credits: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET last_checkin_at=?, last_status=?, last_credits=? "
            "WHERE id=?",
            (now_ts(), status, credits, aid),
        )


def set_account_quota(aid: str, quota_json: str, updated_at: float | None = None) -> None:
    """写入账号额度快照（JSON 字符串）。"""
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET quota_json=?, quota_updated_at=? WHERE id=?",
            (quota_json, updated_at if updated_at is not None else now_ts(), aid),
        )


# ---------------------------------------------------------------------------
# api keys / proxy logs（OpenAI 兼容反代）
# ---------------------------------------------------------------------------
def list_api_keys() -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM api_keys ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def get_api_key(kid: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE id=?", (kid,)).fetchone()
        return dict(r) if r else None


def find_api_key_by_value(key: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None


def create_api_key(name: str, key: str, kid: str | None = None) -> str:
    kid = kid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO api_keys(id, name, key, enabled, created_at) "
            "VALUES(?,?,?,1,?)",
            (kid, name, key, now_ts()),
        )
    return kid


def update_api_key(kid: str, name: str | None = None,
                   enabled: int | None = None) -> None:
    sets, vals = [], []
    if name is not None:
        sets.append("name=?")
        vals.append(name)
    if enabled is not None:
        sets.append("enabled=?")
        vals.append(1 if enabled else 0)
    if not sets:
        return
    vals.append(kid)
    with db() as conn:
        conn.execute(f"UPDATE api_keys SET {', '.join(sets)} WHERE id=?", vals)


def delete_api_key(kid: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM api_keys WHERE id=?", (kid,))


def touch_api_key(kid: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE api_keys SET last_used_at=?, request_count=request_count+1 "
            "WHERE id=?",
            (now_ts(), kid),
        )


def add_proxy_log(api_key_id: str, key_name: str, account_id: str,
                  platform: str, model: str, status: str, stream: bool,
                  prompt_tokens: int | None = None,
                  completion_tokens: int | None = None,
                  error: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO proxy_logs(api_key_id, key_name, account_id, platform, "
            "model, status, stream, prompt_tokens, completion_tokens, error, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (api_key_id, key_name, account_id, platform, model, status,
             1 if stream else 0, prompt_tokens, completion_tokens, error, now_ts()),
        )
        # 只保留最近 500 条，避免无限增长
        conn.execute(
            "DELETE FROM proxy_logs WHERE id NOT IN "
            "(SELECT id FROM proxy_logs ORDER BY created_at DESC LIMIT 500)")


def list_proxy_logs(limit: int = 100) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        ).fetchall()
        return [dict(r) for r in rows]


def count_proxy_logs() -> int:
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM proxy_logs").fetchone()[0]


def list_proxy_logs_page(page: int, page_size: int) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (page_size, (page - 1) * page_size),
        ).fetchall()
        return [dict(r) for r in rows]


def clear_proxy_logs() -> None:
    with db() as conn:
        conn.execute("DELETE FROM proxy_logs")


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------
def add_log(account_id: str, account_name: str, platform: str,
            status: str, credits: str, ok: bool, detail: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO checkin_logs(account_id, account_name, platform, status, "
            "credits, ok, detail, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (account_id, account_name, platform, status, credits,
             1 if ok else 0, detail, now_ts()),
        )
        # 只保留最近 500 条，避免无限增长
        conn.execute(
            "DELETE FROM checkin_logs WHERE id NOT IN "
            "(SELECT id FROM checkin_logs ORDER BY created_at DESC LIMIT 500)")


def list_logs(limit: int = 200, account_id: str | None = None,
              platform: str | None = None) -> list:
    q = "SELECT * FROM checkin_logs"
    conds, vals = [], []
    if account_id:
        conds.append("account_id=?")
        vals.append(account_id)
    if platform:
        conds.append("platform=?")
        vals.append(platform)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY created_at DESC LIMIT ?"
    vals.append(limit)
    with db() as conn:
        rows = conn.execute(q, vals).fetchall()
        return [dict(r) for r in rows]


def clear_logs() -> None:
    with db() as conn:
        conn.execute("DELETE FROM checkin_logs")


# ---------------------------------------------------------------------------
# oauth flows
# ---------------------------------------------------------------------------
def create_oauth_flow(platform: str, state: str, flow_id: str,
                      device_id: str = "", machine_id: str = "",
                      ttl_seconds: int = 600) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO oauth_flows(state, platform, flow_id, status, device_id, "
            "machine_id, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?)",
            (state, platform, flow_id, "pending", device_id, machine_id,
             now_ts(), now_ts() + ttl_seconds),
        )


def get_oauth_flow(state: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM oauth_flows WHERE state=?", (state,)).fetchone()
        return dict(r) if r else None


def get_oauth_flow_by_flow_id(flow_id: str):
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM oauth_flows WHERE flow_id=? ORDER BY created_at DESC LIMIT 1",
            (flow_id,),
        ).fetchone()
        return dict(r) if r else None


def finish_oauth_flow(state: str, status: str, result: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE oauth_flows SET status=?, result=? WHERE state=?",
            (status, result, state),
        )


def purge_expired_flows() -> None:
    with db() as conn:
        conn.execute("DELETE FROM oauth_flows WHERE expires_at < ?", (now_ts() - 3600,))
