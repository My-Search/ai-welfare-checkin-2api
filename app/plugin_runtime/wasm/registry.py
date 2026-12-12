"""WASM provider 插件的安装登记表（``wasm/plugins.json``）。"""
import threading

from ... import plugin_paths
from ...core.jsonfile import read_json, write_json

_LOCK = threading.RLock()


def load_registry() -> dict:
    raw = read_json(plugin_paths.wasm_registry_path(), {})
    return raw if isinstance(raw, dict) else {}


def save_registry(data: dict) -> None:
    with _LOCK:
        write_json(plugin_paths.wasm_registry_path(), data or {})


def list_installed() -> list[dict]:
    items = load_registry().get("plugins")
    out = [item for item in (items if isinstance(items, list) else [])
           if isinstance(item, dict) and item.get("provider")]
    return out


def get_installed(plugin_id: str) -> dict | None:
    for item in list_installed():
        if str(item.get("id") or "") == str(plugin_id or ""):
            return item
    return None


def put_installed(record: dict) -> None:
    with _LOCK:
        data = load_registry()
        items = data.get("plugins")
        if not isinstance(items, list):
            items = []
        pid = str(record.get("id") or "")
        for index, item in enumerate(items):
            if isinstance(item, dict) and str(item.get("id") or "") == pid:
                items[index] = record
                break
        else:
            items.append(record)
        data["plugins"] = items
        write_json(plugin_paths.wasm_registry_path(), data)


def remove_installed(plugin_id: str) -> bool:
    with _LOCK:
        data = load_registry()
        items = data.get("plugins")
        if not isinstance(items, list):
            return False
        before = len(items)
        data["plugins"] = [
            item for item in items
            if not (isinstance(item, dict)
                    and str(item.get("id") or "") == str(plugin_id or ""))
        ]
        if len(data["plugins"]) == before:
            return False
        write_json(plugin_paths.wasm_registry_path(), data)
        return True


def set_enabled(plugin_id: str, enabled: bool) -> dict | None:
    with _LOCK:
        record = get_installed(plugin_id)
        if record is None:
            return None
        record = dict(record)
        record["enabled"] = bool(enabled)
        put_installed(record)
        return record


def adopted() -> bool:
    return bool(load_registry().get("localAdopted"))


def mark_adopted() -> None:
    with _LOCK:
        data = load_registry()
        data["localAdopted"] = True
        write_json(plugin_paths.wasm_registry_path(), data)