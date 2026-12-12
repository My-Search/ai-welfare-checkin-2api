"""WASM 插件运行时（本仓库自研的 Node 宿主，``host.mjs``）。

插件是 ``wasm32-unknown-unknown`` 模块，宿主只实现核心 ABI 子集（账号 / 模型 /
额度 / 签到 / HTTP / 存储），不提供读本机凭据、拉进程、协议互转等高危能力。
这里负责插件包落盘、宿主进程生命周期与管理接口；Python 不执行 wasm。

安装期按官方规则把关：清单不合法、签名验不过的包直接拒绝，不让问题拖到
运行期才以「未知宿主方法」暴露。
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
from ...core.version import version_key
from ..sidecar import Sidecar
from . import capabilities, registry, signature

_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
_TARGET = capabilities.TARGET
_TASK_MARKER = b"@agent2api-task-plugin"


class PluginPackError(ValueError):
    """插件包不可安装（类型不支持 / 清单不合法 / 签名验不过），信息直接展示。"""


#: 官方目录里与提供商并列、但本系统不执行的包类型 → 用户可读的原因。
_UNSUPPORTED_PACKS = {
    "collector": "这是本机采集插件（local_collector）：它读取本机 IDE / CLI 的用量"
                 "数据库，不是提供商插件，本系统不支持安装。",
    "task": "这是定时任务脚本插件（scheduled_task）：它运行在官方的脚本沙箱里，"
            "本系统不支持安装。",
    "native": "这是旧版原生提供商插件（平台二进制）：官方已停止支持，本系统只执行"
              " WASM 插件，请安装对应的 WASM 版本。",
}


def inspect_pack(package_root: Path) -> str | None:
    """识别一个已解包目录是哪类 Agent2API 插件；不是它的包返回 None。

    与官方上传分流同口径：先看 ``pack.json`` 的 ``category`` / ``target``，再按
    入口平台区分 WASM 与原生；没有 ``pack.json`` 的单脚本包看头部标记。
    """
    manifest = read_json(Path(package_root) / "pack.json", None)
    if not isinstance(manifest, dict):
        return "task" if _is_task_script(Path(package_root)) else None
    category = str(manifest.get("category") or "")
    if category == "local_collector":
        return "collector"
    if category == "scheduled_task" or manifest.get("target") == "task-script":
        return "task"
    entry = manifest.get("entry")
    if isinstance(entry, dict) and _TARGET in entry:
        return "provider"
    return "native"


def _is_task_script(package_root: Path) -> bool:
    for name in ("script.js", "plugin.js"):
        try:
            head = (package_root / name).read_bytes()[:16 * 1024]
        except OSError:
            continue
        if _TASK_MARKER in head:
            return True
    return False


def _only_directory(staging: Path) -> Path:
    """解压后只含一个目录时返回它，否则返回暂存根（给无清单的包定位入口）。"""
    entries = [p for p in staging.iterdir() if not p.name.startswith("__MACOSX")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return staging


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
                # 宿主权限闸的依据：插件声明了什么，才允许它调什么。
                "requires": self._requires(record),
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

    @staticmethod
    def _requires(record: dict) -> list[str]:
        """插件声明的能力；旧登记记录没存这个字段，从包内 wasm.json 补齐。"""
        requires = record.get("requires")
        if not isinstance(requires, list):
            spec = read_json(Path(str(record.get("directory") or ""))
                             / "wasm.json", {})
            requires = spec.get("requires") if isinstance(spec, dict) else None
        return [str(item) for item in (requires or []) if isinstance(item, str)]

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
        """WASM 提供商包 → 登记记录；不是这类包返回 None。

        清单不合法或签名验不过直接抛 ``PluginPackError``。只有 sha256 只能证明
        「下载没坏」，证不了「是谁发的」，所以签名要单独验：带了签名但验不过
        的包一律拒绝，没带签名的如实登记为未签名。
        """
        package_root = Path(package_root)
        if inspect_pack(package_root) != "provider":
            return None
        manifest = read_json(package_root / "pack.json", {})
        spec_path = package_root / "wasm.json"
        spec = read_json(spec_path, None)
        if not isinstance(spec, dict):
            raise PluginPackError("WASM 插件缺少 wasm.json 权限清单")
        if (package_root / "ui").exists():
            raise PluginPackError("WASM 插件不能携带可执行网页（ui/ 目录）")
        try:
            capabilities.check_manifest_size(spec_path.stat().st_size)
            requires = capabilities.validate_manifest(manifest, spec)
        except (capabilities.ManifestError, OSError) as exc:
            raise PluginPackError(f"插件清单无效：{exc}") from exc

        wasm_name = str(manifest["entry"][_TARGET] or "").strip()
        wasm_path = (package_root / wasm_name).resolve()
        try:
            wasm_path.relative_to(package_root.resolve())
        except ValueError as exc:
            raise PluginPackError("WASM 入口必须是包内的普通文件") from exc
        if not wasm_path.is_file():
            raise PluginPackError(f"WASM 入口文件不存在：{wasm_name}")

        state, reason = signature.verify_signature(package_root, manifest)
        if state == signature.INVALID:
            raise PluginPackError(f"插件签名校验失败：{reason}")
        provider = manifest["providers"][0]
        return {
            "id": str(manifest.get("id") or provider["id"]),
            "provider": str(provider["id"]),
            "label": str(provider.get("label") or manifest.get("name")
                         or provider["id"]),
            "name": str(manifest.get("name") or provider["id"]),
            "version": str(manifest.get("version") or ""),
            "description": str(manifest.get("description") or ""),
            "homepage": str(manifest.get("homepage") or ""),
            "order": int(provider.get("order") or 0),
            "wasmPath": str(wasm_path),
            "origins": [str(o).strip() for o in (spec.get("origins") or [])
                        if isinstance(o, str) and o.strip()],
            "accountOrigin": self._declared_account_origin(spec, requires),
            "requires": requires,
            "memoryMiB": int(spec.get("memory_mib") or 128),
            "abi": int(spec.get("abi") or 1),
            "signature": state,
            "directory": str(package_root),
        }

    def _scan(self, root: Path) -> list[dict]:
        """扫描插件库目录，每项 ``{"id", "directory", "pack", "reason", "unsupported"}``。

        官方布局是 ``<id>/<版本>/pack.json``（取版本号最大的那个），也兼容包
        直接放在一层目录下。``pack`` 只在是可安装的 WASM 提供商包时有值；
        ``reason`` 是不装的原因，``unsupported`` 区分「这一类插件本系统不执行」
        与「清单不合法」——前者是设计如此，后者是包有问题。
        """
        out: list[dict] = []
        if not root.is_dir():
            return out
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            candidates = [child] if (child / "pack.json").is_file() else []
            if not candidates:
                versions = [v for v in child.iterdir()
                            if v.is_dir() and not v.name.startswith(".")
                            and (v / "pack.json").is_file()]
                # 按版本号比，不按目录名的字典序（0.1.10 < 0.1.9 是字典序的坑）。
                candidates = [max(versions, key=lambda v: version_key(v.name))] \
                    if versions else []
            for directory in candidates:
                row = {"id": child.name, "directory": str(directory)}
                kind = inspect_pack(directory)
                if kind != "provider":
                    row["reason"] = _UNSUPPORTED_PACKS.get(
                        kind, _UNSUPPORTED_PACKS["native"])
                    row["unsupported"] = True
                else:
                    try:
                        row["pack"] = self.read_pack(directory)
                    except PluginPackError as exc:
                        row["reason"] = str(exc)
                out.append(row)
        return out

    def discover_packages(self, root: Path | None = None) -> list[dict]:
        base = Path(root) if root else plugin_paths.wasm_plugins_dir()
        return [row["pack"] for row in self._scan(base) if row.get("pack")]

    def install_from_dir(self, source: Path, *,
                         require_signed: bool = False) -> dict:
        source = Path(source).resolve()
        kind = inspect_pack(source)
        if kind != "provider":
            raise PluginPackError(_UNSUPPORTED_PACKS.get(
                kind, "不是 WASM 提供商插件包（需要 pack.json、wasm.json 与 "
                      "wasm32-unknown-unknown 入口）"))
        pack = self.read_pack(source)
        if require_signed and pack["signature"] != signature.VERIFIED:
            raise PluginPackError("该插件没有可验证的官方签名，拒绝安装")
        plugin_id = pack["id"]
        if not _SAFE_ID.match(plugin_id):
            raise PluginPackError(f"插件 id 非法：{plugin_id!r}")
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

    def install_from_zip(self, data: bytes, *,
                         require_signed: bool = False) -> dict:
        staging = plugin_paths.wasm_dir() / "_staging" / f"z-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=True)
        try:
            extract_zip(data, staging)
            root = package_root(staging, "pack.json")
            return self.install_from_dir(root, require_signed=require_signed)
        except ValueError as exc:
            if isinstance(exc, PluginPackError):
                raise
            # 压缩包里连 pack.json 都没有：可能是不带清单的定时任务脚本包。
            if _is_task_script(_only_directory(staging)):
                raise PluginPackError(_UNSUPPORTED_PACKS["task"]) from exc
            raise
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
        """把一个官方布局的插件库目录导入进来；不装的包逐个说明原因。"""
        installed = {str(r.get("id") or "") for r in registry.list_installed()}
        added: list[str] = []
        skipped: list[str] = []
        unsupported: list[dict] = []
        failed: list[dict] = []
        for row in self._scan(Path(source)):
            pack = row.get("pack")
            # 可装的包以清单里的 id 为准；不装的只能用目录名报。
            pid = str((pack or {}).get("id") or row.get("id") or "")
            if not pid:
                continue
            if pid in installed:
                skipped.append(pid)
                continue
            if row.get("unsupported"):
                unsupported.append({"id": pid, "reason": row.get("reason")})
                continue
            if not pack:
                failed.append({"id": pid,
                               "error": row.get("reason") or "插件清单无效"})
                continue
            try:
                self.install_from_dir(Path(pack["directory"]))
                installed.add(pid)
                added.append(pid)
            except Exception as exc:  # noqa: BLE001 - 单个坏包不拖垮启动
                failed.append({"id": pid, "error": str(exc)})
        return {"added": added, "skipped": skipped,
                "unsupported": unsupported, "failed": failed}

    def adopt_local_library(self, force: bool = False) -> dict:
        """首次启动把本机官方插件库复制进数据卷；卸载后不复活。"""
        source = Path(config.WASM_LOCAL_PLUGIN_DIR)
        if not source.is_dir():
            return {"source": str(source), "added": [], "skipped": [],
                    "unsupported": [], "failed": [], "reason": "missing"}
        if registry.adopted() and not force:
            return {"source": str(source), "added": [], "skipped": [],
                    "unsupported": [], "failed": [], "reason": "adopted"}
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