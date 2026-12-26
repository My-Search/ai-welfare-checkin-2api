"""插件市场服务门面：目录聚合、安装/卸载、一键清理。

本仓库平台包与外部 Python 插件都是进程内 ``native-python`` 平台：
安装 = 写平台启用清单，卸载 = 摘掉启用清单（外部插件同时删除安装目录）。
"""
import threading

from .. import db
from .. import platforms as platform_registry
from ..platforms import installed as installed_store
from ..plugin_runtime.kinds import RUNTIME_NATIVE
from ..services.proxy import entry_sync
from . import adapters, model, sources
from .errors import MarketError

# 安装/卸载与清理串行：同一时刻只允许一个插件变更动作。
_ACTION_LOCK = threading.RLock()


def _sort(entries: list[model.MarketEntry]) -> list[model.MarketEntry]:
    publisher_rank = {"official": 0, "local": 1, "third-party": 2}
    return sorted(entries, key=lambda e: (
        0 if e.installed else 1,
        publisher_rank.get(e.publisher, 3),
        int(e.meta.get("order", 500)),
        e.title.lower(),
    ))


def catalog(force: bool = False, query: str = "", source: str = "") -> dict:
    """列出全部平台插件（内置平台 + 外部已安装插件）及安装状态。"""
    entries = adapters.annotate(sources.native_entries())
    q = (query or "").strip().lower()
    if q:
        entries = [e for e in entries if q in " ".join((
            e.id, e.name, e.title, e.description,
            " ".join(e.providers))).lower()]
    if source:
        entries = [e for e in entries if e.source == source]
    entries = _sort(entries)
    return {
        "entries": [e.public() for e in entries],
        "warnings": [],
        "sources": sources.source_labels(),
        "counts": {
            "total": len(entries),
            "installed": sum(1 for e in entries if e.installed),
        },
    }


def _find_entry(entry_id: str) -> model.MarketEntry:
    entries = adapters.annotate(sources.native_entries())
    for entry in entries:
        if entry.id == entry_id:
            return entry
    raise MarketError(f"目录里没有插件 {entry_id}")


def _installed_entry(entry_id: str) -> model.MarketEntry:
    """卸载用的条目：只读本地登记表与启用清单，不依赖目录刷新。

    卸载是「收拾现场」的动作：插件目录文件损坏或已下架时也必须做得了。
    """
    if entry_id.startswith("native:"):
        key = entry_id[len("native:"):]
        if key:
            return model.MarketEntry(
                id=entry_id, name=key, title=key, source="native",
                runtime=RUNTIME_NATIVE,
                source_ref={"kind": "native", "key": key})
    raise MarketError(f"插件 {entry_id} 未安装")


def _adapter_for(entry: model.MarketEntry):
    adapter = adapters.get(entry.runtime)
    if adapter is None:
        raise MarketError("该插件不属于本地运行时支持的类型")
    return adapter


def _after_install(result: dict, mount_app=None) -> dict:
    """安装/重新启用后的统一收尾：挂平台路由 + 对齐各用户规则入口。"""
    platforms = [str(k) for k in (result.get("platforms") or []) if k]
    if mount_app is not None:
        for key in platforms:
            p = platform_registry.available(key)
            if p is not None:
                platform_registry.mount_routers(mount_app, p)
    for key in platforms:
        entry_sync.platform_installed(key)
    return result


def install(entry_id: str, version: str = "", user_id: str = "",
            mount_app=None) -> dict:
    entry = _find_entry(entry_id)
    with _ACTION_LOCK:
        result = _adapter_for(entry).install(entry, version, user_id)
        return _after_install(result, mount_app)


def install_native_key(key: str, user_id: str = "", mount_app=None) -> dict:
    """按平台 key 启用插件（插件中心与外部插件安装共用的唯一入口）。"""
    key = str(key or "").strip()
    p = platform_registry.available(key)
    if p is None:
        raise MarketError("平台插件不存在")
    entry = model.MarketEntry(
        id=f"native:{key}", name=key, title=p.label, source="native",
        runtime=RUNTIME_NATIVE, source_ref={"kind": "native", "key": key})
    with _ACTION_LOCK:
        result = _adapter_for(entry).install(entry, "", user_id)
        return _after_install(result, mount_app)


def _uninstall(entry: model.MarketEntry, user_id: str, force: bool) -> dict:
    """卸载的唯一实现：适配器账号守卫 + 卸载 → 摘掉反代入口。

    调用方须持有 ``_ACTION_LOCK``。
    """
    adapter = _adapter_for(entry)
    keys = adapter.owned_keys(entry)
    result = adapter.uninstall(entry, user_id, force=force)
    if keys:
        entry_sync.platform_removed(keys)
    return result


def uninstall(entry_id: str, user_id: str, force: bool = False) -> dict:
    """按市场条目卸载；``force=True`` 连同全部用户在该插件下的账号一起删。"""
    with _ACTION_LOCK:
        return _uninstall(_installed_entry(entry_id), user_id, force)


def uninstall_native(key: str, user_id: str, force: bool = False) -> dict:
    """插件中心卸载平台插件：与市场卸载同一条路径（同一套账号守卫与级联规则）。"""
    with _ACTION_LOCK:
        result = _uninstall(_installed_entry(f"native:{key}"), user_id, force)
        return {**result, "installed": platform_registry.keys()}


def set_enabled(entry_id: str, enabled: bool, user_id: str = "",
                mount_app=None) -> dict:
    with _ACTION_LOCK:
        entry = _installed_entry(entry_id)
        result = _adapter_for(entry).set_enabled(entry, enabled, user_id)
        # 重新启用也是「新平台加入」：挂路由并后台按规则补齐各用户的入口成员。
        return _after_install(result, mount_app)


def account_counts() -> dict[str, int]:
    """全用户账号按平台计数：卸载守卫与清理动作的「在用」判定基准。"""
    counts: dict[str, int] = {}
    for user in db.list_users():
        for account in db.list_accounts(user["id"]):
            key = str(account.get("platform") or "")
            counts[key] = counts.get(key, 0) + 1
    return counts


def _installed_entries() -> list[model.MarketEntry]:
    """已安装插件的本地清单：只读启用清单，不执行插件代码。"""
    entries: list[model.MarketEntry] = []
    chosen = set(installed_store.load_installed() or [])
    for p in platform_registry.available_platforms():
        spec = p.spec
        if spec.key not in chosen:
            continue
        entry = model.MarketEntry(
            id=f"native:{spec.key}",
            name=spec.key,
            title=spec.label,
            source="native",
            runtime=RUNTIME_NATIVE,
            providers=[spec.key],
            source_ref={"kind": "native", "key": spec.key},
        )
        entry.installed = True
        entry.enabled = True
        entries.append(entry)
    return entries


def _plugin_idle(entry: model.MarketEntry, counts: dict[str, int]) -> bool:
    """插件在用 = 名下平台有账号。virtual 平台（如 zen）无账号运行，恒豁免。"""
    for key in _adapter_for(entry).owned_keys(entry):
        if counts.get(key):
            return False
        p = platform_registry.available(key)
        if p is not None and p.spec.virtual:
            return False
    return True


def cleanup_unused(dry_run: bool = False) -> dict:
    """卸载所有没有任何账号的已安装平台插件。

    ``dry_run=True`` 只返回候选清单不落盘；执行时重新计算候选，预览与执行
    之间账号/插件的变化自动被吸收。单个失败保留现场并继续下一个；卸载走
    与手动卸载同一条路径，卸载前还会按 ``ensure_no_accounts`` 复核一次。
    """
    with _ACTION_LOCK:
        counts = account_counts()
        installed = _installed_entries()
        targets = [entry for entry in installed
                   if _plugin_idle(entry, counts)]
        candidates = [{"id": e.id, "title": e.title, "runtime": e.runtime}
                      for e in targets]
        if dry_run:
            return {"candidates": candidates,
                    "kept": len(installed) - len(candidates)}
        removed: list[dict] = []
        failed: list[dict] = []
        for entry in targets:
            info = {"id": entry.id, "title": entry.title,
                    "runtime": entry.runtime}
            try:
                _uninstall(entry, "", force=False)
                removed.append(info)
            except Exception as exc:  # noqa: BLE001 - 单个失败不打断整批
                failed.append({**info, "error": str(exc)})
        return {"removed": removed, "failed": failed,
                "kept": len(installed) - len(removed)}