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


def merge_capabilities(caps_by_provider: dict[str, list[str]]) -> bool:
    """把运行时代码实际探测到的 provider 能力并回安装记录（只增不减）。

    安装时登记的 capabilities 来自市场描述/README 的关键词推断，可能漏掉插件
    真实导出的钩子（例如 WorkBuddy 的 ``auth.checkin``）。平台能力位
    （has_checkin 等）依赖这里的数据，所以运行时启动后要以真实钩子为准补齐。

    ``caps_by_provider``：``{provider_id: [capability, ...]}``。返回是否有改动。
    """
    if not isinstance(caps_by_provider, dict) or not caps_by_provider:
        return False
    with _LOCK:
        data = load_registry()
        changed = False
        for record in (data.get("plugins") or {}).values():
            if not isinstance(record, dict):
                continue
            declared = record.get("capabilities")
            declared = [str(c) for c in declared] if isinstance(declared, list) else []
            merged = list(declared)
            for provider in record.get("providers") or []:
                for cap in caps_by_provider.get(str(provider)) or []:
                    cap = str(cap)
                    if cap and cap not in merged:
                        merged.append(cap)
            if merged != declared:
                record["capabilities"] = merged
                changed = True
        if changed:
            write_json(plugin_paths.magpie_registry_path(), data)
        return changed