"""市场动作到运行时的适配器：native / magpie / wasm 同一套 install/启停/卸载。

市场服务只按 ``MarketEntry.runtime`` 查表分派，不再按 ``source`` 写 if/elif，
也不在新运行时进来时改三处安装函数。

卸载/停用只有这一套实现（``ensure_no_accounts`` + 各适配器的 ``uninstall``）：
插件中心、插件市场、WASM 面板、一键清理都经 ``service`` 走到这里，账号守卫
与级联删除的规则不会因入口不同而不同。
"""
import re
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

_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


def ensure_no_accounts(keys: list[str], action: str, *,
                       force: bool = False) -> int:
    """卸载/停用前的账号守卫：插件会从**所有用户**的树里消失。

    任一用户仍有账号就拒绝；``force=True`` 则级联删除这些平台上全部用户的
    账号、签到日志与分组（不可恢复），返回删除的账号数。安装状态是全局的，
    所以这里数的是全部用户，而不是当前操作者自己名下的。
    """
    if not keys:
        return 0
    count = 0
    for user in db.list_users():
        count += sum(1 for a in db.list_accounts(user["id"])
                     if a.get("platform") in keys)
    if not count:
        return 0
    if not force:
        raise MarketError(f"该插件下仍有 {count} 个账号，请先删除账号再{action}")
    return sum(db.delete_platform_data(key) for key in keys)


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

    def entry_id_of(self, plugin_id: str) -> str:
        """插件 id → 市场条目 id（与 ``plugin_id_of`` 互逆）。"""
        raise NotImplementedError

    def platform_keys_for(self, entry: model.MarketEntry) -> list[str]:
        return self.platform_keys(self.plugin_id_of(entry))

    def base_key(self, provider: str) -> str:
        """provider → 平台 key 的推算值；本仓库平台没有 provider，返回空。"""
        return ""

    def owned_keys(self, entry: model.MarketEntry) -> list[str]:
        """插件名下的平台 key，**不论当前是否启用**。

        平台映射只列已启用的插件；已停用的插件映射不出来，账号守卫若只看
        映射就会拿到空清单直接放行。所以映射之外再按 provider 推算一遍——
        账号落在哪个平台上才是守卫真正要数的。
        """
        keys = list(self.platform_keys_for(entry))
        for provider in entry.providers:
            key = self.base_key(str(provider))
            if key and key not in keys:
                keys.append(key)
        return keys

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
    def uninstall(self, entry: model.MarketEntry, user_id: str,
                  *, force: bool = False) -> dict:
        """卸载；``force=True`` 时连同全部用户的账号一起删（见 ``ensure_no_accounts``）。"""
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

    def entry_id_of(self, plugin_id: str) -> str:
        return f"native:{plugin_id}"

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

    def uninstall(self, entry: model.MarketEntry, user_id: str,
                  *, force: bool = False) -> dict:
        key = self.plugin_id_of(entry)
        p = platform_registry.available(key)
        if p is None:
            raise MarketError("平台插件不存在")
        if platform_registry.get(key) is None:
            return {"ok": True, "id": entry.id, "installed": False}
        ensure_no_accounts([key], "卸载", force=force)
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

    def entry_id_of(self, plugin_id: str) -> str:
        return plugin_id

    def base_key(self, provider: str) -> str:
        from ..plugin_runtime.magpie.dynamic import platform_key

        return platform_key(provider)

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

    def uninstall(self, entry: model.MarketEntry, user_id: str,
                  *, force: bool = False) -> dict:
        if not magpie_registry.get_installed(entry.id):
            return {"ok": True, "id": entry.id, "installed": False}
        ensure_no_accounts(self.owned_keys(entry), "卸载", force=force)
        installer.uninstall(entry.id)
        if magpie_runtime.status().get("running"):
            magpie_runtime.reload()
        return {"ok": True, "id": entry.id, "installed": False,
                "platforms": []}

    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str) -> dict:
        if not enabled:
            # 与卸载同一套守卫：按 provider 推算名下平台，不看当前映射。
            ensure_no_accounts(self.owned_keys(entry), "停用")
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

    def entry_id_of(self, plugin_id: str) -> str:
        return f"agent2api-wasm:{plugin_id}"

    def base_key(self, provider: str) -> str:
        from ..plugin_runtime.wasm.dynamic import platform_key

        return platform_key(provider)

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
                id=self.entry_id_of(pid),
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
        """目录给的摘要是十六进制串，或是旁挂 ``.sha256`` 校验文件的地址。"""
        ref = str(ref or "").strip()
        if _SHA256_RE.fullmatch(ref):
            return ref.lower()
        raw = security.download_package(
            ref, label="插件校验值", max_bytes=64 * 1024)
        text = raw.decode("utf-8", errors="replace").strip()
        token = text.split()[0] if text else ""
        token = token.removeprefix("sha256:").removeprefix("sha256-").lower()
        if not _SHA256_RE.fullmatch(token):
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
        # 官方目录标了 requireSigned 的包必须带官方签名：更新时新版本签名
        # 无效就整次失败，旧版本原样保留。
        record = wasm_runtime.install_from_zip(
            data, require_signed=bool(entry.source_ref.get("requireSigned")))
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

    def uninstall(self, entry: model.MarketEntry, user_id: str,
                  *, force: bool = False) -> dict:
        pid = self.plugin_id_of(entry)
        ensure_no_accounts(self.owned_keys(entry), "卸载", force=force)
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
        if not enabled:
            ensure_no_accounts(self.owned_keys(entry), "停用")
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