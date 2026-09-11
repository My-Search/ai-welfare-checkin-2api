"""SQLite 数据层：建表 + 轻量访问函数（sqlite3 标准库，线程安全模式）。

多用户隔离：账号 / 分组 / 签到日志 / API Key / 反代日志 / OAuth 流程全部按
``user_id`` 归属；除鉴权（find_api_key_by_value）与调度（list_users）所需的
全局查询外，所有读写都必须带 user_id（fail-closed，NULL 归属对任何人不可见）。
"""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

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
    created_at  REAL NOT NULL,
    checkin_schedule TEXT,              -- 每用户签到 cron；NULL 用环境变量默认
    checkin_schedule_offset TEXT,       -- 每用户随机偏移（分钟）
    last_auto_checkin_date TEXT         -- 当日自动签到已执行标记（每用户）
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS groups_ (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
    parent_id   TEXT,
    name        TEXT NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'group',  -- group | workbuddy | trae
    sort_order  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    UNIQUE(user_id, parent_id, name)
);

CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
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
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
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
    user_id     TEXT NOT NULL,          -- 发起授权的用户（隔离维度）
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
    user_id     TEXT NOT NULL,          -- Key 归属用户：反代只用该用户的账号
    name        TEXT NOT NULL,
    key         TEXT UNIQUE NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL,
    last_used_at REAL,
    request_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS proxy_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,          -- 归属用户（隔离维度）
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


def _migrate_user_isolation() -> None:
    """旧库一次性迁移：补 user_id 列、重建 groups_ 唯一约束、存量数据归第一个管理员。

    自本版本起不再兼容旧结构：存量行（user_id 为 NULL）统一回填给创建最早的
    管理员；无管理员时保持 NULL（对任何人不可见，fail-closed）。可安全重复执行。
    """
    with db() as conn:
        # 1) 补列（含更早版本缺的账号额度列）
        migrations = {
            "accounts": {
                "quota_json": "TEXT",
                "quota_updated_at": "REAL",
                "proxy_enabled": "INTEGER NOT NULL DEFAULT 1",
                "user_id": "TEXT",
            },
            "checkin_logs": {"user_id": "TEXT"},
            "api_keys": {"user_id": "TEXT"},
            "proxy_logs": {"user_id": "TEXT"},
            "oauth_flows": {"user_id": "TEXT"},
            "users": {
                "checkin_schedule": "TEXT",
                "checkin_schedule_offset": "TEXT",
                "last_auto_checkin_date": "TEXT",
            },
        }
        for table, columns in migrations.items():
            existing = {r["name"] for r in
                        conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not existing:
                continue
            for name, decl in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

        # 2) groups_ 唯一约束重建（保留原行；旧库为 UNIQUE(parent_id, name)）
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(groups_)").fetchall()}
        if cols and "user_id" not in cols:
            conn.execute("ALTER TABLE groups_ RENAME TO groups_legacy")
            conn.execute("""
                CREATE TABLE groups_ (
                    id          TEXT PRIMARY KEY,
                    user_id     TEXT,
                    parent_id   TEXT,
                    name        TEXT NOT NULL,
                    platform    TEXT NOT NULL DEFAULT 'group',
                    sort_order  INTEGER NOT NULL DEFAULT 0,
                    created_at  REAL NOT NULL,
                    UNIQUE(user_id, parent_id, name)
                )""")
            conn.execute(
                "INSERT INTO groups_(id, user_id, parent_id, name, platform, "
                "sort_order, created_at) "
                "SELECT id, NULL, parent_id, name, platform, sort_order, created_at "
                "FROM groups_legacy")
            conn.execute("DROP TABLE groups_legacy")

        # 3) 归属索引（放在补列之后，旧库执行时才不会因缺列报错）
        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_groups_user ON groups_(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_groups_parent ON groups_(parent_id)",
            "CREATE INDEX IF NOT EXISTS idx_logs_user ON checkin_logs(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_proxy_logs_user ON proxy_logs(user_id)",
        ):
            conn.execute(stmt)

        # 4) 存量数据归第一个管理员
        admin = conn.execute(
            "SELECT id FROM users WHERE is_admin=1 ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not admin:
            return
        uid = admin["id"]
        for table in ("accounts", "groups_", "checkin_logs", "api_keys",
                      "proxy_logs", "oauth_flows"):
            conn.execute(
                f"UPDATE {table} SET user_id=? WHERE user_id IS NULL OR user_id=''",
                (uid,))
        # 旧全局签到设置（meta）一次性搬给该管理员：不搬时间会静默变回默认值，
        # 不搬「当天已跑」标记则升级当天会对已签过的账号补跑一次
        row = conn.execute(
            "SELECT checkin_schedule, last_auto_checkin_date FROM users WHERE id=?",
            (uid,)).fetchone()
        if row:
            def _meta(key: str):
                r = conn.execute("SELECT value FROM meta WHERE key=?",
                                 (key,)).fetchone()
                return r["value"] if r else None
            if not row["checkin_schedule"]:
                sch, off = _meta("checkin_schedule"), _meta("checkin_schedule_offset")
                if sch or off:
                    conn.execute(
                        "UPDATE users SET checkin_schedule=?, checkin_schedule_offset=? "
                        "WHERE id=?", (sch or None, off or None, uid))
            if not row["last_auto_checkin_date"]:
                last = _meta("last_auto_checkin_date")
                if last:
                    conn.execute(
                        "UPDATE users SET last_auto_checkin_date=? WHERE id=?",
                        (last, uid))


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
    _migrate_user_isolation()


# ---------------------------------------------------------------------------
# meta（全局 KV：SECRET_KEY 等；签到时间已改为每用户，见 users 表）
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
    """全部用户（含各自签到设置；调度器按用户分派用）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username, is_admin, created_at, checkin_schedule, "
            "checkin_schedule_offset, last_auto_checkin_date "
            "FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_schedule(uid: str) -> dict:
    """用户的签到设置：{schedule, offset, last_run_date}（NULL 表示未设置）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT checkin_schedule, checkin_schedule_offset, "
            "last_auto_checkin_date FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            return {"schedule": None, "offset": None, "last_run_date": None}
        return {
            "schedule": row["checkin_schedule"],
            "offset": row["checkin_schedule_offset"],
            "last_run_date": row["last_auto_checkin_date"],
        }


def set_user_schedule(uid: str, schedule: str | None = None,
                      offset: str | None = None) -> None:
    sets, vals = [], []
    if schedule is not None:
        sets.append("checkin_schedule=?")
        vals.append(str(schedule))
    if offset is not None:
        sets.append("checkin_schedule_offset=?")
        vals.append(str(offset))
    if not sets:
        return
    vals.append(uid)
    with db() as conn:
        conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)


def set_user_last_run(uid: str, date_str: str) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET last_auto_checkin_date=? WHERE id=?",
                     (date_str, uid))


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
    """删除用户及其全部数据（会话/账号/分组/日志/Key/OAuth 流程）。

    管理员账号不允许删除（is_admin=0 条件兜底）。
    """
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM checkin_logs WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM proxy_logs WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM accounts WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM groups_ WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM oauth_flows WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE id=? AND is_admin=0", (uid,))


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
    return get_group(gid, user_id)


def rename_group(gid: str, user_id: str, name: str) -> None:
    with db() as conn:
        conn.execute("UPDATE groups_ SET name=? WHERE id=? AND user_id=?",
                     (name, gid, user_id))


def move_group(gid: str, user_id: str, parent_id: str | None) -> None:
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE id=? AND user_id=?",
                     (parent_id, gid, user_id))


def delete_group(gid: str, user_id: str) -> None:
    """删除分组；子分组提升到其父级，账号移到其父级。"""
    g = get_group(gid, user_id)
    if not g:
        return
    parent = g["parent_id"]
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE parent_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("UPDATE accounts SET group_id=? WHERE group_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("DELETE FROM groups_ WHERE id=? AND user_id=?", (gid, user_id))


# ---------------------------------------------------------------------------
# accounts（全部按用户隔离）
# ---------------------------------------------------------------------------
def list_accounts(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY created_at",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_account(aid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=? AND user_id=?",
                         (aid, user_id)).fetchone()
        return dict(r) if r else None


def find_account_by_uid(platform: str, uid: str, user_id: str):
    """按 平台+用户ID 查**该用户**已有账号（用于 OAuth 重复添加去重）。"""
    with db() as conn:
        r = conn.execute(
            "SELECT * FROM accounts WHERE platform=? AND uid=? AND user_id=? "
            "ORDER BY created_at LIMIT 1", (platform, uid, user_id)).fetchone()
        return dict(r) if r else None


def create_account(user_id: str, platform: str, name: str, uid: str,
                   credentials: dict, group_id: str | None,
                   aid: str | None = None,
                   created_at: float | None = None,
                   enabled: int = 1) -> str:
    aid = aid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(id, user_id, platform, group_id, name, uid, "
            "credentials, created_at, enabled) VALUES(?,?,?,?,?,?,?,?,?)",
            (aid, user_id, platform, group_id, name, uid,
             json.dumps(credentials, ensure_ascii=False),
             created_at if created_at is not None else now_ts(),
             enabled),
        )
    return aid


def wipe_accounts_and_groups(user_id: str) -> None:
    """清空**该用户**的全部账号与分组（不含签到日志、用户等）。用于覆盖导入。"""
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM groups_ WHERE user_id=?", (user_id,))


def update_account(aid: str, user_id: str, **fields) -> None:
    if not fields:
        return
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        if k == "credentials" and not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False)
        vals.append(v)
    vals.extend([aid, user_id])
    with db() as conn:
        conn.execute(
            f"UPDATE accounts SET {', '.join(sets)} WHERE id=? AND user_id=?", vals)


def delete_account(aid: str, user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (aid, user_id))
        conn.execute("DELETE FROM checkin_logs WHERE account_id=? AND user_id=?",
                     (aid, user_id))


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
def list_api_keys(user_id: str) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM api_keys WHERE user_id=? ORDER BY created_at DESC",
            (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_api_key(kid: str, user_id: str):
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE id=? AND user_id=?",
                         (kid, user_id)).fetchone()
        return dict(r) if r else None


def find_api_key_by_value(key: str):
    """按 Key 值反查（全局，反代鉴权入口；返回值含 user_id 以确定账号归属）。"""
    with db() as conn:
        r = conn.execute("SELECT * FROM api_keys WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None


def create_api_key(user_id: str, name: str, key: str,
                   kid: str | None = None) -> str:
    kid = kid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO api_keys(id, user_id, name, key, enabled, created_at) "
            "VALUES(?,?,?,?,1,?)",
            (kid, user_id, name, key, now_ts()),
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


def touch_api_key(kid: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE api_keys SET last_used_at=?, request_count=request_count+1 "
            "WHERE id=?",
            (now_ts(), kid),
        )


def add_proxy_log(user_id: str, api_key_id: str, key_name: str, account_id: str,
                  platform: str, model: str, status: str, stream: bool,
                  prompt_tokens: int | None = None,
                  completion_tokens: int | None = None,
                  error: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO proxy_logs(user_id, api_key_id, key_name, account_id, "
            "platform, model, status, stream, prompt_tokens, completion_tokens, "
            "error, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, api_key_id, key_name, account_id, platform, model, status,
             1 if stream else 0, prompt_tokens, completion_tokens, error, now_ts()),
        )
        # 每个用户只保留最近 500 条，避免无限增长
        conn.execute(
            "DELETE FROM proxy_logs WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT 500)", (user_id, user_id))


def list_proxy_logs(user_id: str, limit: int = 100) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
        return [dict(r) for r in rows]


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
        return [dict(r) for r in rows]


def clear_proxy_logs(user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM proxy_logs WHERE user_id=?", (user_id,))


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


# ---------------------------------------------------------------------------
# oauth flows（按发起用户隔离）
# ---------------------------------------------------------------------------
def create_oauth_flow(user_id: str, platform: str, state: str, flow_id: str,
                      device_id: str = "", machine_id: str = "",
                      ttl_seconds: int = 600) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO oauth_flows(user_id, state, platform, flow_id, status, "
            "device_id, machine_id, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, state, platform, flow_id, "pending", device_id, machine_id,
             now_ts(), now_ts() + ttl_seconds),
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


def purge_expired_flows() -> None:
    with db() as conn:
        conn.execute("DELETE FROM oauth_flows WHERE expires_at < ?", (now_ts() - 3600,))
