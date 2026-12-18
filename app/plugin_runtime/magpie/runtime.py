"""Magpie 运行时（Bun/Node sidecar）管理。

Magpie 插件是 OpenCode 的 ESM JS 包，由本机 ``host.mjs`` 加载；Python 进程不执行
JS，也不内嵌任何外部网关。这里只做进程生命周期与本地 HTTP 管理接口。
"""
import os
from pathlib import Path

from ... import config, plugin_paths
from ...core.jsonfile import read_json
from ..sidecar import Sidecar


class MagpieRuntime(Sidecar):
    name = "Magpie"
    key_prefix = "mg-"

    def host_script(self) -> Path:
        return Path(__file__).with_name("host.mjs")

    def gateway_path(self) -> Path:
        return plugin_paths.magpie_gateway_path()

    def log_path(self) -> Path:
        return plugin_paths.magpie_log_path()

    def work_dir(self) -> Path:
        return plugin_paths.root_dir()

    def default_port(self) -> int:
        return int(config.MAGPIE_RUNTIME_PORT or 0)

    def autostart(self) -> bool:
        return bool(config.MAGPIE_RUNTIME_AUTOSTART)

    def runtime_bin_override(self) -> str:
        return config.MAGPIE_RUNTIME_BIN

    def runtime_bin_names(self) -> tuple[str, ...]:
        # Windows 上 bun 常是 npm 的 .cmd shim，CreateProcess 不能直接执行；
        # 确有 Bun 专用插件时用 MAGPIE_RUNTIME_BIN 指到 bun.exe。
        return ("node", "bun")

    def no_plugin_error(self) -> str:
        return "没有已启用的 Magpie 插件"

    # ------------------------------------------------------------------
    # host 配置
    # ------------------------------------------------------------------
    def _enabled_plugins(self) -> list[dict]:
        from . import registry

        out = []
        plugins_root = plugin_paths.magpie_plugins_dir().resolve()
        for record in registry.list_installed():
            if not record.get("enabled", True):
                continue
            rel = str(record.get("path") or "").strip()
            if not rel:
                continue
            directory = (plugin_paths.root_dir() / rel).resolve()
            if not str(directory).startswith(str(plugins_root) + os.sep):
                continue
            manifest = record.get("manifest")
            manifest = manifest if isinstance(manifest, dict) else {}
            entries = manifest.get("entries")
            entries = entries if isinstance(entries, list) else []
            entry = ""
            for candidate in entries:
                if isinstance(candidate, str) and (directory / candidate).is_file():
                    entry = candidate
                    break
            if not entry:
                continue
            out.append({
                "id": record.get("id"),
                "name": record.get("name"),
                "directory": str(directory),
                "entry": entry,
                "providers": list(record.get("providers") or []),
            })
        return out

    def load_provider_options(self) -> dict:
        raw = read_json(plugin_paths.magpie_provider_options_path(), {})
        return raw if isinstance(raw, dict) else {}

    def host_config(self) -> dict:
        meta = self.gateway_meta()
        return {
            "port": meta["port"],
            "host": "127.0.0.1",
            "key": meta["key"],
            "plugins": self._enabled_plugins(),
            "authPath": str(plugin_paths.magpie_auth_path()),
            # sidecar 写回 provider 开关时落这个文件
            "providerOptionsPath": str(plugin_paths.magpie_provider_options_path()),
            "providerOptions": self.load_provider_options(),
            "logLevel": "info",
        }

    # ------------------------------------------------------------------
    # 管理接口
    # ------------------------------------------------------------------
    def providers(self, account: str = "default") -> list[dict]:
        data = self.request("GET", f"/api/providers?account={account}")
        items = data.get("providers") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def provider(self, provider: str, account: str = "default") -> dict | None:
        for item in self.providers(account):
            if item.get("id") == provider:
                return item
        return None

    def set_auth(self, provider: str, auth: dict, account: str = "default",
                 replace: bool = True) -> dict:
        return self.request("POST", f"/api/auth/{provider}",
                            {"auth": auth, "account": account,
                             "replace": bool(replace)})

    def auth_method(self, provider: str, index: int, inputs: dict,
                    account: str = "default", key: str = "") -> dict:
        payload = {"index": index, "inputs": inputs, "account": account}
        if key:
            payload["key"] = key
        return self.request("POST", f"/api/auth/{provider}/method", payload)

    def flow(self, flow_id: str, include_auth: bool = False) -> dict:
        suffix = "?includeAuth=1" if include_auth else ""
        return self.request("GET", f"/api/oauth/{flow_id}{suffix}")

    def usage(self, provider: str, account: str = "default") -> dict:
        return self.request("POST", f"/api/usage/{provider}",
                            {"account": account})

    def checkin(self, provider: str, account: str = "default") -> dict:
        return self.request("POST", f"/api/checkin/{provider}",
                            {"account": account})

    def models(self, provider: str, account: str = "default") -> dict:
        return self.request(
            "GET", f"/api/providers/{provider}/models?account={account}")

    def provider_options(self, provider: str) -> dict:
        return self.request("GET", f"/api/providers/{provider}/options")

    def set_provider_options(self, provider: str, options: dict) -> dict:
        return self.request("POST", f"/api/providers/{provider}/options",
                            {"options": options or {}})

    def oauth_code(self, flow_id: str, code: str) -> dict:
        return self.request("POST", f"/api/oauth/{flow_id}/code",
                            {"code": code})

    # ------------------------------------------------------------------
    # 运行时能力 → 平台能力位
    # ------------------------------------------------------------------
    def start(self, force: bool = False) -> dict:
        status = super().start(force=force)
        if status.get("running"):
            try:
                self.sync_capabilities()
            except Exception:  # noqa: BLE001 - 能力同步失败不影响启动
                pass
        return status

    def sync_capabilities(self) -> bool:
        """把运行时实际加载的 provider 能力并回安装记录并刷新平台缓存。

        不主动拉起 sidecar：进程没跑（拿不到健康响应）就直接跳过，等 ``start()``
        成功后再同步。返回安装记录是否发生变化。
        """
        try:
            meta = self.gateway_meta()
            if not self._health(meta["port"], timeout=0.5):
                return False
            items = self.providers()
        except Exception:  # noqa: BLE001 - 运行时不可达时保持旧能力位
            return False
        caps: dict[str, list[str]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            provider = str(item.get("id") or "").strip()
            values = item.get("capabilities")
            if provider and isinstance(values, list):
                caps[provider] = [str(v) for v in values]
        from . import registry
        changed = registry.merge_capabilities(caps)
        if changed:
            from ... import platforms as platform_registry
            platform_registry.reset_cache()
        return changed


runtime = MagpieRuntime()
