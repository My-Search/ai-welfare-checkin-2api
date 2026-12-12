"""WASM 插件运行时（本仓库自研的 Node 宿主，``host.mjs``）。

插件是 ``wasm32-unknown-unknown`` 模块，宿主只实现核心 ABI 子集（账号 / 模型 /
额度 / 签到 / HTTP / 存储），不提供读本机凭据、拉进程、协议互转等高危能力。
这里负责插件包落盘、宿主进程生命周期与管理接口；Python 不执行 wasm。
"""
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from ... import config, plugin_paths
from ...core.archive import atomic_replace_dir, extract_zip, package_root
from ...core.jsonfile import read_json
from ..sidecar import Sidecar
from . import registry

_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")


class WasmRuntime(Sidecar):
    name = "WASM"
    key_prefix = "wsm-"

    def host_script(self) -> Path:
        return Path(__file__).with_name("host.mjs")

    def gateway_path(self) -> Path:
        return plugin_paths.wasm_gateway_path()

    def log_path(self) -> Path:
        return plugin_paths.wasm_log_path()

    def work_dir(self) -> Path:
        return plugin_paths.wasm_dir()

    def default_port(self) -> int:
        return int(config.WASM_RUNTIME_PORT or 0)

    def autostart(self) -> bool:
        return bool(config.WASM_RUNTIME_AUTOSTART)

    def runtime_bin_override(self) -> str:
        return config.WASM_RUNTIME_BIN

    def runtime_bin_names(self) -> tuple[str, ...]:
        return ("node",)

    def no_plugin_error(self) -> str:
        return "没有已启用的 wasm 插件"

    def prepare(self) -> None:
        # 登记表为空时先采纳本机官方插件库，否则「启动」永远报没有插件。
        try:
            self.adopt_local_library()
        except Exception:  # noqa: BLE001 - 采纳失败不该阻塞启动流程
            pass

    # ------------------------------------------------------------------
    # host 配置
    # ------------------------------------------------------------------
    def _enabled_plugins(self) -> list[dict]:
        out = []
        for record in registry.list_installed():
            if not record.get("enabled", True):
                continue
            wasm_path = Path(str(record.get("wasmPath") or ""))
            if not wasm_path.is_file():
                continue
            out.append({
                "id": record.get("id"),
                "provider": record.get("provider"),
                "label": record.get("label"),
                "wasmPath": str(wasm_path),
                "origins": list(record.get("origins") or []),
                # 账号委托来源（http.account-origin.v1）按包内 wasm.json 实时
                # 读取：老登记记录里没有这个字段，不能因为装得早就不给宿主声明。
                "accountOrigin": self._account_origin(record),
            })
        return out

    def _declared_account_origin(self, spec: dict,
                                 requires: list[str] | None = None) -> dict | None:
        """账号委托来源必须同时声明能力与规则，和官方清单校验一致。"""
        needs = requires if requires is not None else [
            str(r) for r in (spec.get("requires") or []) if isinstance(r, str)]
        if "http.account-origin.v1" not in needs:
            return None
        origin = spec.get("account_origin")
        return origin if isinstance(origin, dict) else None

    def _account_origin(self, record: dict) -> dict | None:
        """读取插件声明的账号来源规则；旧登记记录从包内 wasm.json 补齐。"""
        origin = record.get("accountOrigin")
        if isinstance(origin, dict):
            return origin
        directory = Path(str(record.get("directory") or ""))
        if not directory.is_dir():
            return None
        spec = read_json(directory / "wasm.json", None)
        if not isinstance(spec, dict):
            return None
        return self._declared_account_origin(spec)

    def host_config(self) -> dict:
        meta = self.gateway_meta()
        return {
            "port": meta["port"],
            "host": "127.0.0.1",
            "key": meta["key"],
            "dataDir": str(plugin_paths.wasm_dir()),
            "accountsPath": str(plugin_paths.wasm_accounts_path()),
            "statePath": str(plugin_paths.wasm_state_path()),
            "settingsPath": str(plugin_paths.wasm_settings_path()),
            "ledgerPath": str(plugin_paths.wasm_ledger_path()),
            "plugins": self._enabled_plugins(),
            "debugHostcalls": bool(getattr(config, "WASM_RUNTIME_DEBUG", False)),
        }

    def status_extra(self, health: dict | None) -> dict:
        return {"ready": (health or {}).get("ready", 0)}

    # ------------------------------------------------------------------
    # 插件包解析 / 安装
    # ------------------------------------------------------------------
    def read_pack(self, package_root: Path) -> dict | None:
        manifest = read_json(package_root / "pack.json", None)
        if not isinstance(manifest, dict):
            return None
        entry = manifest.get("entry")
        if not isinstance(entry, dict):
            return None
        wasm_name = str(entry.get("wasm32-unknown-unknown") or "").strip()
        if not wasm_name:
            return None
        wasm_path = (package_root / wasm_name).resolve()
        try:
            wasm_path.relative_to(package_root.resolve())
        except ValueError:
            return None
        if not wasm_path.is_file():
            return None
        providers = manifest.get("providers")
        if not isinstance(providers, list) or not providers:
            return None
        first = providers[0] if isinstance(providers[0], dict) else {}
        provider = str(first.get("id") or "").strip()
        if not provider:
            return None
        spec = read_json(package_root / "wasm.json", {})
        spec = spec if isinstance(spec, dict) else {}
        origins = [str(o).strip() for o in (spec.get("origins") or [])
                   if isinstance(o, str) and o.strip()]
        requires = [str(r) for r in (spec.get("requires") or [])
                    if isinstance(r, str)]
        return {
            "id": str(manifest.get("id") or provider),
            "provider": provider,
            "label": str(first.get("label") or manifest.get("name") or provider),
            "name": str(manifest.get("name") or provider),
            "version": str(manifest.get("version") or ""),
            "description": str(manifest.get("description") or ""),
            "homepage": str(manifest.get("homepage") or ""),
            "order": int(first.get("order") or 100),
            "wasmPath": str(wasm_path),
            "origins": origins,
            "accountOrigin": self._declared_account_origin(spec, requires),
            "requires": requires,
            "memoryMiB": int(spec.get("memory_mib") or 128),
            "abi": int(spec.get("abi") or 1),
            "directory": str(package_root),
        }

    def discover_packages(self, root: Path | None = None) -> list[dict]:
        base = Path(root) if root else plugin_paths.wasm_plugins_dir()
        out: list[dict] = []
        if not base.is_dir():
            return out
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if (child / "pack.json").is_file():
                pack = self.read_pack(child)
                if pack:
                    out.append(pack)
                continue
            for version_dir in sorted(child.iterdir(), reverse=True):
                if (version_dir.is_dir() and not version_dir.name.startswith(".")
                        and (version_dir / "pack.json").is_file()):
                    pack = self.read_pack(version_dir)
                    if pack:
                        out.append(pack)
                    break
        return out

    def install_from_dir(self, source: Path) -> dict:
        source = Path(source).resolve()
        pack = self.read_pack(source)
        if pack is None:
            raise ValueError(
                "不是可用的 wasm provider 插件包（缺 pack.json/wasm.json/入口）")
        plugin_id = pack["id"]
        if not _SAFE_ID.match(plugin_id):
            raise ValueError(f"插件 id 非法：{plugin_id!r}")
        target = plugin_paths.wasm_plugins_dir() / plugin_id
        # 源目录可能跨盘（用户从 ~/.agent2api 导入）；先复制到同盘 staging。
        staging = plugin_paths.wasm_dir() / "_staging" / uuid.uuid4().hex
        staging.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(source, staging)
            atomic_replace_dir(staging, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        wasm_rel = Path(pack["wasmPath"]).resolve().relative_to(source)
        record = {**pack, "directory": str(target),
                  "wasmPath": str(target / wasm_rel),
                  "enabled": True, "installedAt": time.time()}
        registry.put_installed(record)
        return record

    def install_from_zip(self, data: bytes) -> dict:
        staging = plugin_paths.wasm_dir() / "_staging" / f"z-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=True)
        try:
            extract_zip(data, staging)
            root = package_root(staging, "pack.json")
            return self.install_from_dir(root)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def uninstall(self, plugin_id: str) -> bool:
        record = registry.get_installed(plugin_id)
        if record is None:
            return False
        rel = str(record.get("directory") or "").strip()
        if rel:
            target = Path(rel).resolve()
            root = plugin_paths.wasm_plugins_dir().resolve()
            if str(target).startswith(str(root) + os.sep):
                shutil.rmtree(target, ignore_errors=True)
        return registry.remove_installed(plugin_id)

    def import_library(self, source: Path) -> dict:
        installed = {str(r.get("id") or "") for r in registry.list_installed()}
        added: list[str] = []
        skipped: list[str] = []
        failed: list[dict] = []
        for pack in self.discover_packages(Path(source)):
            pid = str(pack.get("id") or "")
            if not pid:
                continue
            if pid in installed:
                skipped.append(pid)
                continue
            try:
                self.install_from_dir(Path(pack["directory"]))
                installed.add(pid)
                added.append(pid)
            except Exception as exc:  # noqa: BLE001 - 单个坏包不拖垮启动
                failed.append({"id": pid, "error": str(exc)})
        return {"added": added, "skipped": skipped, "failed": failed}

    def adopt_local_library(self, force: bool = False) -> dict:
        """首次启动把本机官方插件库复制进数据卷；卸载后不复活。"""
        source = Path(config.WASM_LOCAL_PLUGIN_DIR)
        if not source.is_dir():
            return {"source": str(source), "added": [], "skipped": [],
                    "failed": [], "reason": "missing"}
        if registry.adopted() and not force:
            return {"source": str(source), "added": [], "skipped": [],
                    "failed": [], "reason": "adopted"}
        result = self.import_library(source)
        registry.mark_adopted()
        return {"source": str(source), **result}

    # ------------------------------------------------------------------
    # 运行时视图 / 管理接口
    # ------------------------------------------------------------------
    def runtime_capabilities(self) -> dict[str, set[str]]:
        """已启动时向插件握手要一次能力位；未起时保守返回空表。"""
        try:
            if not self.status().get("running"):
                return {}
            out: dict[str, set[str]] = {}
            for item in self.providers():
                pid = str(item.get("id") or "")
                if pid:
                    out[pid] = {str(c) for c in (item.get("capabilities") or [])}
            return out
        except Exception:  # noqa: BLE001 - 运行时异常不影响平台清单
            return {}

    def providers(self) -> list[dict]:
        data = self.request("GET", "/api/providers")
        items = data.get("providers") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def provider(self, provider_id: str) -> dict | None:
        for item in self.providers():
            if item.get("id") == provider_id:
                return item
        return None

    def invoke(self, provider_id: str, method: str,
               params: dict | None = None) -> dict:
        """原样调用插件方法（不注入任何字段，插件对 params 存在性敏感）。

        宿主对单次插件调用有 60s 硬期限（超时会杀掉卡住的 worker），这里给
        65s：让宿主先返回结构化的「插件调用超时」错误，而不是 Python 侧先
        断成 transport timeout 把仍在运行的调用留在后台继续占锁。
        """
        data = self.request("POST", f"/api/providers/{provider_id}/invoke",
                            {"method": method, "params": params or {}},
                            timeout=65.0)
        return data.get("reply", data) if isinstance(data, dict) else {}

    def hostcall(self, provider_id: str, method: str,
                 params: dict | None = None) -> dict:
        """直接调用宿主方法（绕过插件），供调试自检。"""
        data = self.request("POST", f"/api/providers/{provider_id}/hostcall",
                            {"method": method, "params": params or {}})
        if not isinstance(data, dict):
            return {}
        if data.get("error"):
            return {"error": data["error"]}
        return {"result": data.get("result")}

    # ------------------------------------------------------------------
    # 托管登录 / 账号
    # ------------------------------------------------------------------
    def managed_open(self, provider_id: str, flow: str, interaction: str,
                     method_index: int, expires_at: int,
                     variant: str = "solo") -> dict:
        return self.request("POST", "/api/login/managed/open", {
            "provider": provider_id, "flow": flow,
            "interaction": interaction, "methodIndex": method_index,
            "expiresAt": expires_at, "variant": variant,
        })

    def managed_status(self, flow: str) -> dict:
        from urllib.parse import urlencode
        data = self.request(
            "GET", f"/api/login/managed/status?{urlencode({'flow': flow})}",
            timeout=10.0)
        return data if isinstance(data, dict) else {}

    def managed_callback(self, flow: str, url: str) -> dict:
        return self.request("POST", "/api/login/managed/callback",
                            {"flow": flow, "url": url}, timeout=10.0)

    def managed_close(self, flow: str) -> None:
        try:
            self.request("POST", "/api/login/managed/close",
                         {"flow": flow}, timeout=10.0)
        except Exception:  # noqa: BLE001 - 取消失败无需打扰用户
            pass

    def set_account(self, provider_id: str, account: str, secret,
                    public: dict | None = None) -> dict:
        return self.request("POST", f"/api/accounts/{provider_id}",
                            {"account": account, "secret": secret,
                             "public": public})

    def get_accounts(self, provider_id: str) -> list[dict]:
        data = self.request("GET", f"/api/accounts/{provider_id}")
        items = data.get("accounts") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []


runtime = WasmRuntime()