"""SQLite 数据层：版本账本建表迁移 + 轻量访问函数（sqlite3 标准库，线程安全模式）。

表结构变更统一走 app/update.sql 账本（``-- VERSION:x.y.z`` 分块，启动时按
版本号升序应用，见 init_db）；改表结构只追加账本块，不改本文件的建表逻辑。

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
from pathlib import Path

from . import config
from .core import sync_keys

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


# ---------------------------------------------------------------------------
# 结构变更账本（app/update.sql）
# ---------------------------------------------------------------------------
LEDGER_PATH = Path(__file__).with_name("update.sql")
_BASELINE_VERSION = "v1.0.0"    # 基线块（全 IF NOT EXISTS，账本完整性校验用）
_VERSION_MARKER = "-- VERSION:"


def _version_key(version: str) -> tuple:
    try:
        return tuple(int(p) for p in version.lstrip("vV").split("."))
    except ValueError:
        raise RuntimeError(f"update.sql 版本号格式非法：{version!r}") from None


def _parse_ledger() -> list[dict]:
    """解析账本 → [{'version', 'description', 'sql'}]，按版本号升序。

    版本号排序而不是按文件位置执行：块之间有依赖（先加列、后建索引）时，
    追加顺序写错也不至于在全新库上炸。
    """
    if not LEDGER_PATH.exists():
        raise RuntimeError(f"找不到结构变更账本：{LEDGER_PATH}")
    blocks: list[dict] = []
    cur: dict | None = None
    for raw in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith(_VERSION_MARKER):
            if cur:
                blocks.append(cur)
            cur = {"version": line[len(_VERSION_MARKER):].strip(),
                   "description": "", "sql": []}
        elif cur is None:
            continue                                # 文件头说明
        elif line.startswith("--"):
            desc = line[2:].strip()
            if desc and set(desc) != {"="} and not cur["description"]:
                cur["description"] = desc           # VERSION 后第一条非分隔线注释
        elif line:
            cur["sql"].append(raw)
    if cur:
        blocks.append(cur)
    versions = [b["version"] for b in blocks]
    if not versions:
        raise RuntimeError("update.sql 中没有任何 VERSION 块")
    if len(set(versions)) != len(versions):
        dupes = sorted({v for v in versions if versions.count(v) > 1})
        raise RuntimeError(f"update.sql 存在重复版本块：{dupes}")
    if _BASELINE_VERSION not in versions:
        raise RuntimeError(f"update.sql 缺少基线块 {_BASELINE_VERSION}")
    blocks.sort(key=lambda b: _version_key(b["version"]))
    for b in blocks:
        b["sql"] = "\n".join(b["sql"])
    return blocks


def _split_statements(sql: str) -> list[str]:
    """按分号切分语句，跳过纯注释/空白片段（块尾注释会切进独立片段）。"""
    out = []
    for piece in sql.split(";"):
        if any(l.strip() and not l.strip().startswith("--")
               for l in piece.splitlines()):
            out.append(piece.strip())
    return out


def _apply_block(conn: sqlite3.Connection, block: dict) -> None:
    """在一个显式事务里执行整个版本块；真失败带语句上下文抛出，由调用方回滚。

    ADD COLUMN / CREATE 命中已存在结构（旧库重放、新库从基线整本回放）属于
    预期，按 duplicate column / already exists 容忍跳过；其余错误中断启动。
    """
    conn.commit()                       # 收掉残留的隐式事务，保证从干净状态 BEGIN
    conn.execute("BEGIN")
    for stmt in _split_statements(block["sql"]):
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as e:
            if "duplicate column name" in str(e).lower() or "already exists" in str(e).lower():
                continue
            raise RuntimeError(
                f"迁移块 {block['version']} 语句失败：{e}\n语句：{stmt[:200]}") from e
    conn.commit()


def init_db() -> None:
    """建库/迁移入口：解析账本 → 按版本号升序应用未应用块。

    已应用块记录在 db_schema_version，自动跳过；每块单独提交，失败只回滚
    该块且不记版本，下次启动重试。存量旧库（含账本启用前的任何版本）与
    新库一样整本回放：基线块全 IF NOT EXISTS 等价旧版 executescript(SCHEMA)，
    v1.0.1 幂等重放等价旧版 _migrate_user_isolation，最终收敛到同一结构。
    """
    blocks = _parse_ledger()
    with db() as conn:
        # 版本表是 runner 自管的基础设施（类比 Alembic 的 alembic_version），不进账本
        conn.execute(
            "CREATE TABLE IF NOT EXISTS db_schema_version ("
            "version TEXT PRIMARY KEY, applied_at REAL NOT NULL, description TEXT)")
        applied = {r["version"] for r in
                   conn.execute("SELECT version FROM db_schema_version")}
        for b in blocks:
            if b["version"] in applied:
                continue
            try:
                _apply_block(conn, b)
                conn.execute(
                    "INSERT OR IGNORE INTO db_schema_version(version, applied_at, description) "
                    "VALUES(?,?,?)", (b["version"], now_ts(), b["description"]))
                conn.commit()
            except Exception as e:
                conn.rollback()
                raise RuntimeError(f"迁移块 {b['version']} 失败，已回滚：{e}") from e
            print(f"[数据库] 已应用迁移块 {b['version']}"
                  + (f"（{b['description']}）" if b["description"] else ""))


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
    """全部用户（含各自签到/日志设置；调度器按用户分派用）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username, is_admin, created_at, checkin_schedule, "
            "checkin_schedule_offset, last_auto_checkin_date, "
            "auto_checkin_done_slots, log_retention_days "
            "FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_schedule(uid: str) -> dict:
    """用户的签到设置：{schedule, offset, last_run_date, done_slots}（NULL 表示未设置）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT checkin_schedule, checkin_schedule_offset, "
            "last_auto_checkin_date, auto_checkin_done_slots "
            "FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            return {"schedule": None, "offset": None, "last_run_date": None,
                    "done_slots": None}
        return {
            "schedule": row["checkin_schedule"],
            "offset": row["checkin_schedule_offset"],
            "last_run_date": row["last_auto_checkin_date"],
            "done_slots": row["auto_checkin_done_slots"],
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


def set_user_done_slots(uid: str, date_str: str, slots_json: str) -> None:
    """落库「当天已完成时段」标记（last_auto_checkin_date 与 slots 同源写入）。

    slots_json 为 scheduler.dump_done_slots 的产物，只含当天；跨天自动失效，
    无需清理任务。两者必须一起写：只改日期会把过期的 slots 留下，
    造成「当天已跑」与「哪些时段已跑」不一致。
    """
    with db() as conn:
        conn.execute(
            "UPDATE users SET last_auto_checkin_date=?, auto_checkin_done_slots=? "
            "WHERE id=?", (date_str, slots_json, uid))


def set_user_log_retention(uid: str, days: int) -> None:
    with db() as conn:
        conn.execute("UPDATE users SET log_retention_days=? WHERE id=?", (days, uid))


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
        conn.execute("DELETE FROM user_platform_order WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM groups_ WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM oauth_flows WHERE user_id=?", (uid,))
        # 聚合路由：成员统计先于入口模型清，避免留下孤儿统计行
        conn.execute("DELETE FROM entry_member_stats WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM entry_model_members WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM entry_models WHERE user_id=?", (uid,))
        # WebDAV 同步配置与水位（含加密后的远端口令，随用户一并清除）
        conn.execute("DELETE FROM sync_settings WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM sync_state WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE id=? AND is_admin=0", (uid,))


# ---------------------------------------------------------------------------
# 平台优先级（账号管理页拖拽平台根重排；越靠上优先级越高）
# ---------------------------------------------------------------------------
def list_user_platform_order(user_id: str) -> list[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT platform FROM user_platform_order WHERE user_id=? "
            "ORDER BY sort_order", (user_id,)).fetchall()
        return [r["platform"] for r in rows]


def reorder_user_platforms(user_id: str, platforms: list[str]) -> None:
    """整份替换该用户的平台优先级；未列出的平台在读取侧自然排到末尾。"""
    with db() as conn:
        conn.execute("DELETE FROM user_platform_order WHERE user_id=?", (user_id,))
        for idx, platform in enumerate(platforms):
            conn.execute(
                "INSERT INTO user_platform_order(user_id, platform, sort_order) "
                "VALUES(?,?,?)", (user_id, platform, idx))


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
        _clear_deletes(user_id, [sync_keys.group_key(g, {x["id"]: x for x in groups})])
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
    # 删除意图：分组按路径对齐，记录被删分组（含已随树变化的路径语义）
    groups = list_groups(user_id)
    _record_deletes(user_id, [sync_keys.group_key(g, {x["id"]: x for x in groups})])
    parent = g["parent_id"]
    with db() as conn:
        conn.execute("UPDATE groups_ SET parent_id=? WHERE parent_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("UPDATE accounts SET group_id=? WHERE group_id=? AND user_id=?",
                     (parent, gid, user_id))
        conn.execute("DELETE FROM groups_ WHERE id=? AND user_id=?", (gid, user_id))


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
    keys = [sync_keys.provider_key({"id": pid,
                                    "slug": (get_custom_provider(pid, user_id)
                                             or {}).get("slug")})]
    with db() as conn:
        for r in conn.execute("SELECT * FROM accounts WHERE user_id=? AND platform=?",
                              (user_id, platform)).fetchall():
            keys.append(_account_row_key(dict(r)))
    groups = [g for g in list_groups(user_id) if g.get("platform") == platform]
    by_id = {g["id"]: g for g in groups}
    keys.extend(sync_keys.group_key(g, by_id) for g in groups)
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


def get_account_by_id(aid: str):
    """按全局唯一 id 取账号行（不按 user_id 作用域）。

    供反代账号池在冷却判定等内部路径读账号（如余额快照），不做跨用户暴露。
    """
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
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
                   enabled: int = 1,
                   max_concurrency: int | None = None) -> str:
    """新增账号。``max_concurrency``：None=跟随平台插件默认，0=不限，>0=硬上限。"""
    aid = aid or new_id()
    with db() as conn:
        conn.execute(
            "INSERT INTO accounts(id, user_id, platform, group_id, name, uid, "
            "credentials, created_at, enabled, max_concurrency) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, user_id, platform, group_id, name, uid,
             json.dumps(credentials, ensure_ascii=False),
             created_at if created_at is not None else now_ts(),
             enabled, max_concurrency),
        )
    # 账号复活（重新添加 / 同步拉回 / 撤销快照）：作废同键的旧删除意图
    _clear_deletes(user_id, [_account_row_key({"id": aid, "platform": platform,
                                               "uid": uid, "credentials": credentials})])
    return aid


def wipe_accounts_and_groups(user_id: str) -> None:
    """清空**该用户**的全部账号与分组（不含签到日志、用户等）。用于覆盖导入。

    覆盖导入是有意图的整体替换：被清掉的记录全部写入删除意图日志（origin
    取当前上下文——覆盖导入时为 ``restore``），同步据此把删除传播到远端。
    """
    groups = list_groups(user_id)
    keys = _group_keys_of(user_id, groups)
    for a in list_accounts(user_id):
        keys.append(_account_row_key(a))
    _record_deletes(user_id, keys)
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


def update_account_credentials_if_current(aid: str, user_id: str, credentials,
                                         expected: str) -> str | None:
    """比较-再写凭证：库里仍是 ``expected`` 时才写入。

    返回实际写入的字符串；不匹配（其它线程/进程已轮换）返回 None。
    防的是「拿着被取代的旧 refreshToken 刷新失败后，把旧凭证原样写回，
    覆盖掉刚轮换成功的新凭证」这类 last-writer-wins 事故。
    """
    text = credentials if isinstance(credentials, str) else json.dumps(
        credentials, ensure_ascii=False)
    if not isinstance(expected, str):
        expected = json.dumps(expected, ensure_ascii=False) if expected else ""
    with db() as conn:
        cur = conn.execute(
            "UPDATE accounts SET credentials=? "
            "WHERE id=? AND user_id=? AND COALESCE(credentials,'')=?",
            (text, aid, user_id, expected))
        if cur.rowcount != 1:
            return None
        return text


def delete_account(aid: str, user_id: str) -> None:
    """删除账号（含签到日志）。删除意图记入日志，同步据此传播到远端。"""
    row = None
    with db() as conn:
        r = conn.execute("SELECT * FROM accounts WHERE id=? AND user_id=?",
                         (aid, user_id)).fetchone()
        row = dict(r) if r else None
    if row is None:
        return
    _record_deletes(user_id, [_account_row_key(row)])
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (aid, user_id))
        conn.execute("DELETE FROM checkin_logs WHERE account_id=? AND user_id=?",
                     (aid, user_id))


def list_orphan_accounts(user_id: str, supported: tuple[str, ...]) -> list:
    """该用户下「不会出现在账号管理树里」的账号（孤儿账号）。

    账号管理树只渲染 ``supported`` 这些平台，并且只从每个平台根
    （``root:<platform>``）出发、沿已有分组的 parent 链向下遍历。因此一个账号
    只要满足下面任一条件，就永远不可见、用户也无法在界面上删除它：

    1. 所属 ``platform`` 不在 ``supported`` 里 —— 例如平台下线后残留的行
       （``workbuddy-intl`` 这类历史平台）。这类行通常挂在
       ``root:workbuddy-intl`` 这样已不存在的平台根下，树根本不会读取该根。
    2. ``group_id`` 指向的分组已被删除（悬空引用），使得账号不可达。

    这里逐条判断可达性，判定规则与 ``tree_router._build_platform_tree`` 保持一致，
    避免数据库层重复维护一份会与树漂移的规则。
    """
    if not supported:
        return []
    supported = tuple(supported)
    groups = {g["id"]: g for g in list_groups(user_id)}

    def reachable(acct: dict) -> bool:
        platform = acct.get("platform")
        if platform not in supported:
            return False
        gid = acct.get("group_id")
        if gid in (None, ""):
            return False
        # 顶层账号必须挂在「受支持平台」的虚拟根下
        if str(gid).startswith("root:"):
            return gid == f"root:{platform}"
        # 分组账号：沿 parent 链上溯，必须能走到 root:<platform>
        seen = set()
        cur = gid
        while True:
            if cur in seen:      # 分组数据有环 → 不可达
                return False
            seen.add(cur)
            g = groups.get(cur)
            if not g:
                return False     # 分组已被删除 → 悬空引用
            parent = g.get("parent_id")
            if parent in (None, ""):
                return False
            if str(parent).startswith("root:"):
                return parent == f"root:{platform}"
            cur = parent

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY platform, created_at",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows if not reachable(dict(r))]


def delete_orphan_accounts(user_id: str, supported: tuple[str, ...]) -> list[dict]:
    """删除该用户下的全部孤儿账号（含签到日志），返回被删账号的行。

    与 ``delete_account`` 一致：账号行与其签到日志一并清除；分组不动。
    清理孤儿账号是显式操作，同样记入删除意图日志。
    """
    orphans = list_orphan_accounts(user_id, supported)
    if not orphans:
        return []
    _record_deletes(user_id, [_account_row_key(a) for a in orphans])
    ids = [a["id"] for a in orphans]
    marks = ",".join("?" * len(ids))
    with db() as conn:
        conn.execute(f"DELETE FROM checkin_logs WHERE user_id=? AND account_id IN ({marks})",
                     (user_id, *ids))
        conn.execute(f"DELETE FROM accounts WHERE user_id=? AND id IN ({marks})",
                     (user_id, *ids))
    return orphans


def delete_platform_data(platform: str) -> int:
    """删除**全部用户**在某平台上的账号（含签到日志）与分组，返回删除账号数。

    插件强制卸载用：安装状态是全局的，卸载时残留账号对所有用户不可见，
    由管理员显式选择一并删除。分组挂在 root:<platform> 下，随账号一并清除。

    删除意图按受影响用户逐个记录（各用户的同步独立判定）。
    """
    with db() as conn:
        acct_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM accounts WHERE platform=?", (platform,)).fetchall()]
        group_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM groups_ WHERE platform=?", (platform,)).fetchall()]
        ids = [r["id"] for r in acct_rows]
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"DELETE FROM checkin_logs WHERE account_id IN ({marks})", ids)
        conn.execute("DELETE FROM accounts WHERE platform=?", (platform,))
        conn.execute("DELETE FROM groups_ WHERE platform=?", (platform,))
    keys_by_user: dict[str, list[str]] = {}
    for a in acct_rows:
        keys_by_user.setdefault(a["user_id"], []).append(_account_row_key(a))
    for user_id in {g["user_id"] for g in group_rows}:
        keys_by_user.setdefault(user_id, []).extend(_group_keys_of(
            user_id, [g for g in group_rows if g["user_id"] == user_id]))
    for uid, keys in keys_by_user.items():
        _record_deletes(uid, keys)
    return len(ids)


def set_account_result(aid: str, ok: bool, status: str, credits: str) -> None:
    """落最近一次签到结果（last_ok 为真实布尔，供状态接口直接读取，
    避免前端用 last_status 文案关键字猜成败——ZCode 成功文案不含关键字）。"""
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET last_checkin_at=?, last_status=?, last_credits=?, "
            "last_ok=? WHERE id=?",
            (now_ts(), status, credits, 1 if ok else 0, aid),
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
                  account_name: str, platform: str, model: str, status: str,
                  stream: bool,
                  prompt_tokens: int | None = None,
                  completion_tokens: int | None = None,
                  error: str = "", route_source: str = "",
                  member_model: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO proxy_logs(user_id, api_key_id, key_name, account_id, "
            "account_name, platform, model, status, stream, prompt_tokens, "
            "completion_tokens, error, route_source, member_model, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, api_key_id, key_name, account_id, account_name, platform,
             model, status, 1 if stream else 0, prompt_tokens, completion_tokens,
             error, route_source or None, member_model or None, now_ts()),
        )
        # 每个用户只保留最近 500 条，避免无限增长（按天清理见 purge_expired_logs）
        conn.execute(
            "DELETE FROM proxy_logs WHERE user_id=? AND id NOT IN "
            "(SELECT id FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT 500)", (user_id, user_id))


def _fill_proxy_log_names(rows: list[dict]) -> list[dict]:
    """旧日志没有 account_name 列值，读时用账号表现名补齐（账号已删则留空）。"""
    missing = {r["account_id"] for r in rows
               if not (r.get("account_name") or "") and r.get("account_id")}
    if missing:
        with db() as conn:
            marks = ",".join("?" * len(missing))
            names = {r["id"]: r["name"] for r in conn.execute(
                f"SELECT id, name FROM accounts WHERE id IN ({marks})",
                tuple(missing)).fetchall()}
        for r in rows:
            if not (r.get("account_name") or ""):
                r["account_name"] = names.get(r["account_id"]) or ""
    return rows


def list_proxy_logs(user_id: str, limit: int = 100) -> list:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM proxy_logs WHERE user_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
        return _fill_proxy_log_names([dict(r) for r in rows])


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
        return _fill_proxy_log_names([dict(r) for r in rows])


def clear_proxy_logs(user_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM proxy_logs WHERE user_id=?", (user_id,))


def purge_expired_logs(default_days: int) -> int:
    """按每用户的日志保留期删除过期日志（签到日志 + 反代调用日志）。

    保留期 NULL/未设置回退 default_days（环境变量，默认 1 天）；0 表示永不清理。
    返回删除的总行数。
    """
    deleted = 0
    cutoff_base = now_ts()
    for user in list_users():
        days = default_days if user["log_retention_days"] is None \
            else user["log_retention_days"]
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = default_days
        if days <= 0:
            continue
        cutoff = cutoff_base - days * 86400
        with db() as conn:
            cur = conn.execute(
                "DELETE FROM checkin_logs WHERE user_id=? AND created_at < ?",
                (user["id"], cutoff))
            deleted += cur.rowcount
            cur = conn.execute(
                "DELETE FROM proxy_logs WHERE user_id=? AND created_at < ?",
                (user["id"], cutoff))
            deleted += cur.rowcount
    return deleted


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
                  "last_speed_tps", "last_error", "last_at")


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
        vals.append(v)
    with db() as conn:
        conn.execute(
            "INSERT INTO entry_member_stats(user_id, entry_id, member_id, "
            + ", ".join(_STATS_COLUMNS) + ", updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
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


def _account_row_key(row: dict) -> str:
    return sync_keys.account_key(
        row.get("platform"), row.get("uid"),
        sync_keys.credentials_of(row.get("credentials")),
        fallback_id=row.get("id"))


def _group_keys_of(user_id: str, groups: list) -> list[str]:
    by_id = {g["id"]: g for g in groups}
    return [sync_keys.group_key(g, by_id) for g in groups]
