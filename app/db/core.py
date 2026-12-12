"""SQLite 数据层的引擎与公共底座：版本账本建表迁移 + 轻量访问函数（sqlite3 标准库，线程安全模式）。

表结构变更统一走 app/update.sql 账本（``-- VERSION:x.y.z`` 分块，启动时按
版本号升序应用，见 init_db）；改表结构只追加账本块，不改建表逻辑。

本文件还负责连接缓存与凭据编解码（落盘加密的 seal/open）——所有
表读写模块都只依赖这里，避免它们互相成环。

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

from .. import config
from ..core import sync_keys
from ..core import secrets as secret_store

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
LEDGER_PATH = Path(__file__).resolve().parents[1] / "update.sql"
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
# accounts（全部按用户隔离）
# ---------------------------------------------------------------------------
# 凭据落盘一律加密（core/secrets.py）：数据库里只存密文，读出来一律是明文。
# 全库统一口径——凡是从这里拿到的账号行，``credentials`` 都是明文 JSON 文本，
# 调用方不需要知道加密存在；写入时由下面三个写入口统一加密。
def _seal_credentials(value) -> str:
    """dict / JSON 文本 → 密文文本（已是密文的原样保留）。"""
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False)
    return secret_store.encrypt_text(text)


def _open_credentials(value) -> str:
    """库里的值 → 明文文本（历史明文原样返回，密文解密）。"""
    return secret_store.decrypt_text(value if isinstance(value, str) else "")


def _account_row(row) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    if "credentials" in out:
        out["credentials"] = _open_credentials(out.get("credentials"))
    return out


def migrate_credentials() -> int:
    """把存量明文凭据原地改成密文；返回改动行数（幂等，启动时调一次）。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, credentials FROM accounts "
            "WHERE COALESCE(credentials,'')<>'' "
            "AND credentials NOT LIKE ?", (secret_store.PREFIX + "%",)
        ).fetchall()
        changed = 0
        for row in rows:
            raw = row["credentials"]
            sealed = secret_store.encrypt_text(raw)
            if sealed == raw:
                continue
            conn.execute("UPDATE accounts SET credentials=? WHERE id=?",
                         (sealed, row["id"]))
            changed += 1
    return changed




def reset_connections() -> None:
    """丢弃当前线程的连接缓存（测试切换 DATA_DIR / DB_PATH 时用）。

    直接替换 ``_local`` 不会关闭旧连接（Windows 上文件仍被占用），也容易
    让调用方误以为换库成功；统一从这里重置。
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _local.conn = None
