"""外部平台插件的安装来源记录（``DATA_DIR/plugin_sources.json``）。

安装时记下来源（本地 zip 文件名 / GitHub 地址），插件中心据此展示来源，
并在「从来源更新」时按记录的 GitHub 地址重新拉取覆盖安装。记录只是辅助
信息：读取失败/损坏按「无记录」处理，绝不阻塞插件加载与卸载。
"""
import threading
import time

from .. import config
from ..core.jsonfile import read_json, write_json

_LOCK = threading.RLock()


def _path():
    return config.DATA_DIR / "plugin_sources.json"


def load() -> dict[str, dict]:
    data = read_json(_path(), {})
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def get(key: str) -> dict | None:
    rec = load().get(str(key or ""))
    return dict(rec) if rec else None


def record(key: str, *, kind: str, version: str, url: str = "",
           filename: str = "") -> dict:
    """记录/覆盖一个外部插件的安装来源，返回写入的记录。"""
    key = str(key or "").strip()
    rec = {
        "kind": kind,
        "version": str(version or ""),
        "installedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if url:
        rec["url"] = url
    if filename:
        rec["filename"] = filename
    with _LOCK:
        data = load()
        data[key] = rec
        write_json(_path(), data)
    return rec


def remove(key: str) -> None:
    key = str(key or "").strip()
    with _LOCK:
        data = load()
        if key in data:
            data.pop(key, None)
            write_json(_path(), data)