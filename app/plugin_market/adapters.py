"""市场动作到运行时的适配器：native / magpie / wasm 同一套 install/启停/卸载。

市场服务只按 ``MarketEntry.runtime`` 查表分派，不再按 ``source`` 写 if/elif，
也不在新运行时进来时改三处安装函数。
"""
from abc import ABC, abstractmethod

from .. import db
from .. import platforms as platform_registry
from ..core import archive
from ..plugin_runtime.kinds import (
    RUNTIME_MAGPIE, RUNTIME_NATIVE, RUNTIME_WASM, SIDECAR_RUNTIMES,
)
from ..plugin_runtime.magpie import accounts as magpie_accounts
from ..plugin_runtime.magpie import registry as magpie_registry
from ..plugin_runtime.magpie.runtime import runtime as magpie_runtime
from ..plugin_runtime.wasm import registry as wasm_registry
from ..plugin_runtime.wasm.runtime import runtime as wasm_runtime
from . import installer, model, security, store
from .errors import MarketError


def ensure_no_accounts(keys: list[str], action: str) -> None:
    """插件会从所有用户的树里消失：任一用户仍有账号就拒绝。"""
    if not keys:
        return
    count = 0
    for user in db.list_users():
        count += sum(1 for a in db.list_accounts(user["id"])
                     if a.get("platform") in keys)
    if count:
        raise MarketError(f"该插件下仍有 {count} 个账号，请先删除账号再{action}")


class RuntimeAdapter(ABC):
    key = ""
    platform_prefix = ""

    # ---- 平台映射 ---------------------------------------------------------
    def platform_map(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for p in platform_registry.available_platforms():
            extra = p.spec.extra or {}
            if extra.get("pluginRuntime") != self.key:
                continue
            pid = str(extra.get("pluginId") or "")
            if pid:
                out.setdefault(pid, []).append(p.key)
        return out

    def provider_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in platform_registry.available_platforms():
            extra = p.spec.extra or {}
            if extra.get("pluginRuntime") != self.key:
                continue
            provider = str(extra.get("pluginProvider") or "")
            if provider:
                out[provider] = p.key
        return out

    def platform_keys(self, plugin_id: str = "", *,
                      fresh: bool = False) -> list[str]:
        if fresh:
            platform_registry.reset_cache()
        mapping = self.platform_map()
        if plugin_id:
            return mapping.get(str(plugin_id), [])
        return [key for keys in mapping.values() for key in keys]

    @abstractmethod
    def plugin_id_of(self, entry: model.MarketEntry) -> str:
        raise NotImplementedError

    def platform_keys_for(self, entry: model.MarketEntry) -> list[str]:
        return self.platform_keys(self.plugin_id_of(entry))

    # ---- 目录叠加 ---------------------------------------------------------
    def annotate(self, entries: list[model.MarketEntry]) -> None:
        pass

    def local_entries(self) -> list[model.MarketEntry]:
        return []

    # ---- 市场动作 ---------------------------------------------------------
    @abstractmethod
    def install(self, entry: model.MarketEntry, version: str,
                user_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def uninstall(self, entry: model.MarketEntry, user_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str) -> dict:
        raise NotImplementedError

    # ---- 启动期对齐 -------------------------------------------------------
    def reconcile_keys(self) -> set[str]:
        return set(self.platform_keys())

    def status(self) -> dict:
        return {}


class NativeAdapter(RuntimeAdapter):
    """本仓库平台包：安装 = 写启用清单；代码随进程加载。"""

    key = RUNTIME_NATIVE
    platform_prefix = ""

    def plugin_id_of(self, entry: model.MarketEntry) -> str:
        return str(entry.source_ref.get("key") or "")

    def platform_keys_for(self, entry: model.MarketEntry) -> list[str]:
        return [self.plugin_id_of(entry)]

    def install(self, entry: model.MarketEntry, version: str,
                user_id: str) -> dict:
        key = self.plugin_id_of(entry)
        if not platform_registry.install(key):
            raise MarketError("平台插件不存在")
        platform_registry.reset_cache()
        return {"ok": True, "id": entry.id, "installed": True,
                "platforms": [key], "mount": [key]}

    def uninstall(self, entry: model.MarketEntry, user_id: str) -> dict:
        key = self.plugin_id_of(entry)
        p = platform_registry.available(key)
        if p is None:
            raise MarketError("平台插件不存在")
        if platform_registry.get(key) is None:
            return {"ok": True, "id": entry.id, "installed": False}
        ensure_no_accounts([key], "卸载")
        external = bool(getattr(p, "external", False))
        platform_registry.uninstall(key)
        if external:
            from ..platforms import ext_install
            ext_install.remove_external(key)
        platform_registry.reset_cache()
        return {"ok": True, "id": entry.id, "installed": False}

    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str) -> dict:
        if not enabled:
            raise MarketError("本仓库平台请用「卸载」停用（需要账号占用检查）")
        return self.install(entry, "", user_id)


class MagpieAdapter(RuntimeAdapter):
    key = RUNTIME_MAGPIE
    platform_prefix = "magpie-"

    def plugin_id_of(self, entry: model.MarketEntry) -> str:
        return entry.id

    def annotate(self, entries: list[model.MarketEntry]) -> None:
        records = {str(r.get("id")): r for r in magpie_registry.list_installed()}
        for entry in entries:
            if entry.runtime != self.key:
                continue
            record = records.get(entry.id)
            if record is None:
                continue
            entry.installed = True
            entry.installed_version = str(record.get("version") or "")
            entry.enabled = bool(record.get("enabled", True))
            if entry.source == "github":
                # GitHub 目录的 version 是 pushed_at 日期，不能与包内版本比大小；
                # 用安装时记下的完整 pushedAt 判断仓库是否有新推送。
                latest = str((entry.source_ref or {}).get("pushedAt") or "")
                installed_at = str((record.get("sourceRef") or {}).get("pushedAt") or "")
                entry.update_available = bool(latest) and latest != installed_at
            else:
                entry.update_available = store.is_newer(
                    entry.version, entry.installed_version) or store.integrity_changed(
                    str((entry.source_ref or {}).get("integrity") or ""),
                    str((record.get("sourceRef") or {}).get("integrity") or ""))
            entry.external = True

    def local_entries(self) -> list[model.MarketEntry]:
        return installer.installed_manifest_entries()

    def install(self, entry: model.MarketEntry, version: str,
                user_id: str) -> dict:
        record = installer.install(entry, expected_version=version)
        keys = self.platform_keys(entry.id, fresh=True)
        if user_id:
            for provider in record.get("providers") or []:
                magpie_accounts.import_provider(str(provider), user_id)
        if magpie_runtime.status().get("running"):
            magpie_runtime.reload()
        return {"ok": True, "id": entry.id, "installed": True,
                "version": record.get("version"),
                "providers": record.get("providers"),
                "platforms": keys}

    def uninstall(self, entry: model.MarketEntry, user_id: str) -> dict:
        keys = self.platform_keys(entry.id)
        if not magpie_registry.get_installed(entry.id):
            return {"ok": True, "id": entry.id, "installed": False}
        ensure_no_accounts(keys, "卸载")
        installer.uninstall(entry.id)
        if magpie_runtime.status().get("running"):
            magpie_runtime.reload()
        return {"ok": True, "id": entry.id, "installed": False,
                "platforms": []}

    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str) -> dict:
        keys = self.platform_keys(entry.id)
        if not enabled:
            ensure_no_accounts(keys, "停用")
        record = installer.set_enabled(entry.id, enabled)
        if enabled:
            keys = self.platform_keys(entry.id, fresh=True)
            if user_id:
                for provider in record.get("providers") or []:
                    magpie_accounts.import_provider(str(provider), user_id)
        else:
            keys = []
        if magpie_runtime.status().get("running"):
            magpie_runtime.reload()
        return {"ok": True, "id": entry.id,
                "enabled": bool(record.get("enabled")),
                "platforms": keys if enabled else []}

    def status(self) -> dict:
        return magpie_runtime.status()


class WasmAdapter(RuntimeAdapter):
    key = RUNTIME_WASM
    platform_prefix = "wasm-"

    def plugin_id_of(self, entry: model.MarketEntry) -> str:
        return str(entry.source_ref.get("plugin") or "")

    def annotate(self, entries: list[model.MarketEntry]) -> None:
        records = {str(r.get("id")): r for r in wasm_registry.list_installed()}
        for entry in entries:
            if entry.runtime != self.key:
                continue
            pid = self.plugin_id_of(entry)
            record = records.get(pid)
            if record is None:
                continue
            entry.installed = True
            entry.installed_version = str(record.get("version") or "")
            entry.enabled = bool(record.get("enabled", True))
            entry.update_available = store.is_newer(
                entry.version, entry.installed_version) or store.integrity_changed(
                str((entry.source_ref or {}).get("sha256") or ""),
                str((record.get("sourceRef") or {}).get("sha256") or ""))
            entry.external = True

    def local_entries(self) -> list[model.MarketEntry]:
        out = []
        for record in wasm_registry.list_installed():
            pid = str(record.get("id") or "")
            provider = str(record.get("provider") or "")
            entry = model.MarketEntry(
                id=f"agent2api-wasm:{pid}",
                name=pid,
                title=str(record.get("label") or record.get("name") or provider),
                version=str(record.get("version") or ""),
                source="agent2api-wasm",
                runtime=RUNTIME_WASM,
                kind="provider",
                description="本地已装 WASM 插件（当前目录源未列出）",
                publisher="official",
                providers=[provider] if provider else [],
                capabilities=[],
                permissions=["network"],
                compatibility=model.COMPAT_PARTIAL,
                compatibility_note="本地已装；当前目录源未列出，可直接卸载。",
                installable=False,
                icon=str(record.get("icon") or ""),
                source_ref={"kind": "agent2api-wasm", "plugin": pid,
                            "version": str(record.get("version") or "")},
                meta={"installedOnly": True},
            )
            entry.installed = True
            entry.enabled = bool(record.get("enabled", True))
            entry.installed_version = entry.version
            entry.external = True
            out.append(entry)
        return out

    def _sha256_of(self, ref: str) -> str:
        import re

        ref = str(ref or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", ref):
            return ref.lower()
        raw = security.download_package(
            ref, label="插件校验值", max_bytes=64 * 1024)
        text = raw.decode("utf-8", errors="replace").strip()
        token = text.split()[0] if text else ""
        token = token.removeprefix("sha256:").removeprefix("sha256-").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise MarketError("插件 sha256 校验文件格式无效")
        return token

    def install(self, entry: model.MarketEntry, version: str,
                user_id: str) -> dict:
        if not entry.installable:
            raise MarketError(
                entry.compatibility_note or "该条目没有 wasm32 发行包")
        url = str(entry.source_ref.get("asset") or "").strip()
        if not url:
            raise MarketError("目录里没有该版本的下载地址")
        data = security.download_package(url, label="Agent2Providers 插件")
        digest_ref = str(entry.source_ref.get("sha256") or "").strip()
        verified = False
        if digest_ref:
            archive.verify_sha256(
                data, self._sha256_of(digest_ref), label="Agent2Providers 插件")
            verified = True
        record = wasm_runtime.install_from_zip(data)
        record = dict(record)
        record["integrityVerified"] = verified
        # 记下安装时的来源（含 sha256）：将来版本号没变但发行内容变了，
        # 自动更新才能对比出差异；老记录没有该字段，退化为只按版本判断。
        record["sourceRef"] = dict(entry.source_ref or {})
        if entry.icon:
            record["icon"] = str(entry.icon)
        # 更新已停用的插件时保持停用，别让自动更新把它悄悄重新启用。
        existing = wasm_registry.get_installed(record["id"])
        if existing is not None:
            record["enabled"] = bool(existing.get("enabled", True))
        wasm_registry.put_installed(record)
        keys = self.platform_keys(record["id"], fresh=True)
        wasm_runtime.reload()
        return {"ok": True, "id": entry.id, "installed": True,
                "version": record.get("version"),
                "providers": [record.get("provider")],
                "platforms": keys}

    def uninstall(self, entry: model.MarketEntry, user_id: str) -> dict:
        pid = self.plugin_id_of(entry)
        keys = self.platform_keys(pid)
        ensure_no_accounts(keys, "卸载")
        removed = wasm_runtime.uninstall(pid) if pid else False
        if wasm_runtime.status().get("running"):
            wasm_runtime.reload()
        return {"ok": bool(removed), "id": entry.id, "installed": False,
                "platforms": []}

    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str) -> dict:
        pid = self.plugin_id_of(entry)
        if not pid:
            raise MarketError("插件 id 缺失")
        keys = self.platform_keys(pid)
        if not enabled:
            ensure_no_accounts(keys, "停用")
        record = wasm_registry.set_enabled(pid, enabled)
        if record is None:
            raise MarketError("插件未安装")
        if enabled or wasm_runtime.status().get("running"):
            wasm_runtime.reload()
        if enabled:
            keys = self.platform_keys(pid, fresh=True)
        else:
            keys = []
        return {"ok": True, "id": entry.id,
                "enabled": bool(record.get("enabled")),
                "platforms": keys if enabled else []}

    def status(self) -> dict:
        return wasm_runtime.status()


_ADAPTERS: dict[str, RuntimeAdapter] = {
    adapter.key: adapter
    for adapter in (NativeAdapter(), MagpieAdapter(), WasmAdapter())
}


def get(runtime: str) -> RuntimeAdapter | None:
    return _ADAPTERS.get(str(runtime or ""))


def all_adapters() -> dict[str, RuntimeAdapter]:
    return dict(_ADAPTERS)


def annotate(entries: list[model.MarketEntry]) -> list[model.MarketEntry]:
    """把已装状态/平台 key 叠加到目录条目，并补上目录源未列出的本地包。"""
    for adapter in _ADAPTERS.values():
        adapter.annotate(entries)
    known = {entry.id for entry in entries}
    for runtime in SIDECAR_RUNTIMES:
        adapter = _ADAPTERS[runtime]
        for entry in adapter.local_entries():
            if entry.id not in known:
                entries.append(entry)
                known.add(entry.id)
    maps = {key: adapter.platform_map() for key, adapter in _ADAPTERS.items()}
    for entry in entries:
        adapter = _ADAPTERS.get(entry.runtime)
        if adapter is None:
            continue
        if entry.runtime == RUNTIME_NATIVE:
            entry.meta["platformKeys"] = adapter.platform_keys_for(entry)
            continue
        pid = adapter.plugin_id_of(entry)
        entry.meta["platformKeys"] = list(maps[entry.runtime].get(pid, []))
    return entries


def statuses() -> dict[str, dict]:
    return {key: _ADAPTERS[key].status() for key in SIDECAR_RUNTIMES}


def reconcile_keys() -> set[str]:
    keys: set[str] = set()
    for runtime in SIDECAR_RUNTIMES:
        keys.update(_ADAPTERS[runtime].reconcile_keys())
    return keys