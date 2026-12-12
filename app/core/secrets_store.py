"""服务端主密钥管理：环境变量优先，否则用 ``data/secret.key``。

密钥的存放位置决定它挡得住什么：

- **环境变量** ``SECRET_KEY``：密钥完全不在数据卷里（Docker/K8s 用 Secret 注入），
  数据卷被整份拷走也解不开凭据。
- **``data/secret.key``**（默认）：与数据库**分开**的两个文件。只拷走
  ``checkin.db``（备份脚本、SQL 导出、误提交）的人拿不到钥匙；只有整份数据卷
  一起泄露时才会同时拿到两者。
- **旧位置 ``meta`` 表**（升级兼容）：历史版本的密钥就存在数据库里，等于没有
  上面那层分离。首次启动会把这段密钥**搬到文件**（值不变，已加密的 WebDAV
  设置因此仍可解），并从 meta 里移除——不搬走的话，数据库单独泄露仍然带着钥匙。
"""
import os
import sqlite3
from pathlib import Path

from .. import config, db

_FILENAME = "secret.key"


def key_path() -> Path:
    return Path(config.DATA_DIR) / _FILENAME


def _read_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise ValueError(f"主密钥文件读取失败：{path}（{exc}）") from exc


def _write_file(path: Path, value: str) -> None:
    """独占创建 + 0600，再回读确认；并发启动时两个进程写的是同一个值。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
    except OSError:
        path.unlink(missing_ok=True)
        raise
    try:
        os.chmod(path, 0o600)   # Windows 上尽力而为；POSIX 上是硬要求
    except OSError:
        pass


def _legacy_key() -> str:
    """旧位置的密钥（meta 表）；库还没建表时当作没有（文件是主路径）。"""
    try:
        return db.meta_get("secret_key")
    except sqlite3.OperationalError:
        return ""


def get_secret_key() -> str:
    if config.SECRET_KEY:
        return config.SECRET_KEY
    path = key_path()
    value = _read_file(path)
    if value:
        return value
    # 升级兼容：密钥在旧位置（meta 表）。搬到文件后从库里删掉，让「数据库单独
    # 泄露」不再等于「连钥匙一起泄露」。搬沿用同一个值，旧密文仍可解。
    legacy = _legacy_key()
    if legacy:
        _write_file(path, legacy)
        if _read_file(path) == legacy:
            try:
                with db.db() as conn:
                    conn.execute("DELETE FROM meta WHERE key=?", ("secret_key",))
            except sqlite3.OperationalError:
                pass
        return legacy
    from .security import new_token

    value = new_token(32)
    _write_file(path, value)
    return _read_file(path) or value