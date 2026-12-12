"""平台插件安装状态（持久化在 ``DATA_DIR/installed_platforms.json``）。

设计：
- **可用**平台 = 仓库自带的全部分平台包（``app/platforms/*``，注册表扫描）；
- **已安装**平台 = 用户在「插件中心」勾选的子集，落盘为 key 数组；
- 文件不存在 = 尚未初始化（首次启动由 ``ensure_baseline`` 按「有账号的平台」
  生成——全新实例得到空列表，即「默认没有平台」；老实例保留在用的平台）。

安装是**启用**而非复制：平台包代码随仓库分发，安装/卸载只切换注册表过滤。

读写规则：
- 读走进程内缓存（按文件的 inode / 修改时间 / 大小命中）：平台清单每次请求
  都要读上几遍，没必要每次都碰磁盘；任何进程改写了文件，缓存自动失效。
- 写是原子的（临时文件 + 替换），不会留下半份 JSON。
- 「读失败」绝不当作「没装」：调用方是按读到的内容决定下一次写什么的，把
  读不了当成空清单，下一次保存就会把用户装好的平台全抹掉。读不了就抛错，
  让这次操作失败，文件原样保留。
"""
import json
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from .. import config
from ..core.jsonfile import read_text, write_json

_FILENAME = "installed_platforms.json"
_LOCK = threading.Lock()
_CACHE: dict = {}


class InstalledStateError(OSError):
    """平台启用清单读不了（信息可直接展示）。"""


def _path() -> Path:
    return config.DATA_DIR / _FILENAME


def _stamp(path: Path) -> tuple:
    """缓存键：路径 + inode + 修改时间 + 大小。

    原子替换会换 inode，所以同一时刻内的两次替换也区分得开；文件不存在
    时后三项为 None（「未初始化」同样可以缓存）。
    """
    try:
        stat = path.stat()
    except OSError:
        return (str(path), None, None, None)
    return (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size)


def _quarantine(path: Path) -> None:
    """内容损坏的清单挪开留底，不让它被下一次保存直接覆盖掉。"""
    backup = path.with_name(
        f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        path.replace(backup)
    except OSError:
        backup = None
    print(f"[平台清单] {path.name} 不是合法的平台清单"
          + (f"，已挪到 {backup.name}" if backup else "")
          + "；将按已有账号重新生成", file=sys.stderr)


def _parse(path: Path) -> list[str] | None:
    """读文件并解析：不存在返回 None；读不了抛错；内容损坏则挪开留底。"""
    try:
        raw = read_text(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstalledStateError(
            f"平台启用清单读取失败：{path}（{exc}）") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, list):
        _quarantine(path)
        return None
    return [k for k in data if isinstance(k, str)]


def _load(path: Path) -> list[str] | None:
    """读清单（调用方持锁）；命中缓存就不碰文件。"""
    stamp = _stamp(path)
    if _CACHE.get("stamp") != stamp:
        _CACHE.update(stamp=stamp, keys=_parse(path))
    return _CACHE["keys"]


def _save(path: Path, data: list[str]) -> None:
    """原子落盘并刷新缓存（调用方持锁）：同进程内下一次读取立即可见。"""
    write_json(path, data)
    _CACHE.update(stamp=_stamp(path), keys=data)


def load_installed() -> list[str] | None:
    """已安装平台 key 列表；文件不存在返回 None（未初始化）。"""
    with _LOCK:
        keys = _load(_path())
        return None if keys is None else list(keys)


def save_installed(keys: Iterable[str]) -> None:
    """整体覆盖启用清单。"""
    with _LOCK:
        _save(_path(), sorted(set(keys)))


def add(key: str) -> bool:
    """把平台加入启用清单；返回是否有变化。"""
    with _LOCK:
        path = _path()
        keys = _load(path) or []
        if key in keys:
            return False
        _save(path, sorted({*keys, key}))
        return True


def remove(key: str) -> bool:
    """把平台移出启用清单；返回是否有变化。"""
    with _LOCK:
        path = _path()
        keys = _load(path)
        if not keys or key not in keys:
            return False
        _save(path, [k for k in keys if k != key])
        return True


def sync(keep: Callable[[str], bool], added: Iterable[str]) -> set[str]:
    """保留满足 ``keep`` 的现有平台并并入 ``added``，返回同步后的清单。

    「读—改—写」在同一把锁里完成：并与另一次安装/卸载同时发生时，两边的结果
    都不会丢。
    """
    with _LOCK:
        path = _path()
        before = set(_load(path) or [])
        after = {k for k in before if keep(k)} | set(added)
        if after != before:
            _save(path, sorted(after))
        return set(after)


def ensure_baseline() -> list[str]:
    """首次启动初始化：按「已有账号的平台」生成安装清单并落盘。

    - 全新实例（无任何账号）→ 空清单（默认没有平台，去插件中心安装）；
    - 老实例升级 → 保留在用的平台，行为与升级前一致。
    已初始化过的直接返回现状。
    """
    current = load_installed()
    if current is not None:
        return current
    from .. import db
    keys: set[str] = set()
    from .. import platforms as registry
    known = {p.key for p in registry.available_platforms()}
    for user in db.list_users():
        for a in db.list_accounts(user["id"]):
            if a.get("platform") in known:
                keys.add(a["platform"])
    save_installed(sorted(keys))
    return sorted(keys)
