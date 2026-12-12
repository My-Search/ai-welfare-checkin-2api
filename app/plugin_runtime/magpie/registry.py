"""Magpie 插件的安装登记表（``registry.json``）。

市场安装器写、运行时与市场适配器读。落盘位置与旧版保持一致，升级不丢记录。
"""
import threading

from ... import plugin_paths
from ...core.jsonfile import read_json, write_json

_LOCK = threading.RLock()


def load_registry() -> dict:
    data = read_json(plugin_paths.magpie_registry_path(), {})
    if not isinstance(data, dict):
        data = {}
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
    return {"version": 1, "plugins": plugins}


def save_registry(data: dict) -> None:
    with _LOCK:
        write_json(plugin_paths.magpie_registry_path(), data)


def list_installed() -> list[dict]:
    plugins = load_registry().get("plugins") or {}
    out = [record for record in plugins.values() if isinstance(record, dict)]
    out.sort(key=lambda r: str(r.get("name") or "").lower())
    return out


def get_installed(entry_id: str) -> dict | None:
    record = (load_registry().get("plugins") or {}).get(entry_id)
    return record if isinstance(record, dict) else None


def put_installed(entry_id: str, record: dict) -> None:
    with _LOCK:
        data = load_registry()
        data["plugins"][entry_id] = record
        write_json(plugin_paths.magpie_registry_path(), data)


def remove_installed(entry_id: str) -> None:
    with _LOCK:
        data = load_registry()
        data["plugins"].pop(entry_id, None)
        write_json(plugin_paths.magpie_registry_path(), data)