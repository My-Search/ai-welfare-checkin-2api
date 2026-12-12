"""本机 sidecar 进程基类：端口/Key、健康检查、启停、鉴权请求。

Magpie（ESM 插件）与 WASM（wasm32 provider）各有自己的宿主脚本与插件登记表，
但对外都是同一套契约：``127.0.0.1:<port>`` 上跑一个 HTTP 服务，``/health``
返回当前插件集的 ``configHash``，其余管理接口要网关 Key。

这里只抽象控制面，不碰执行格式；两个运行时子类只提供：
- 宿主脚本、端口、日志与配置落盘位置；
- ``host_config()``（插件清单与宿主参数）和 ``status_extra()``（运行时特有指标）。
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from ..core.jsonfile import read_json, write_json
from ..core import secrets as secret_store
from .errors import PluginRuntimeError


class Sidecar:
    """本地 sidecar 生命周期与网关客户端。子类须实现抽象方法。"""

    #: 展示名与网关 Key 前缀
    name = "sidecar"
    key_prefix = "sdk-"

    def __init__(self):
        self._process: subprocess.Popen | None = None
        self._last_error = ""
        self._lock = threading.RLock()
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()

    # ---- 子类必须提供 ------------------------------------------------------
    def host_script(self) -> Path:
        raise NotImplementedError

    def gateway_path(self) -> Path:
        raise NotImplementedError

    def log_path(self) -> Path:
        raise NotImplementedError

    def work_dir(self) -> Path:
        return self.gateway_path().parent

    def default_port(self) -> int:
        raise NotImplementedError

    def autostart(self) -> bool:
        raise NotImplementedError

    def runtime_bin_override(self) -> str:
        return ""

    def runtime_bin_names(self) -> tuple[str, ...]:
        return ("node",)

    def no_plugin_error(self) -> str:
        return "没有已启用的插件"

    def host_config(self) -> dict:
        raise NotImplementedError

    def prepare(self) -> None:
        """启动前钩子（如首次采纳本机插件库）；默认无操作。"""

    def status_extra(self, health: dict | None) -> dict:
        return {}

    # ---- 通用工具 ----------------------------------------------------------
    def _client(self) -> httpx.Client:
        if self._http is None:
            with self._http_lock:
                if self._http is None:
                    # trust_env=False：Windows 系统代理会拦截 127.0.0.1 并回 502。
                    self._http = httpx.Client(trust_env=False, timeout=30.0)
        return self._http

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def runtime_bin(self) -> str:
        explicit = (self.runtime_bin_override() or "").strip()
        if explicit:
            return explicit if Path(explicit).exists() or shutil.which(explicit) else ""
        for name in self.runtime_bin_names():
            found = shutil.which(name)
            if not found:
                continue
            # Windows 上 npm 的 .cmd/.bat shim 不能被 CreateProcess 直接执行。
            if found.lower().endswith((".cmd", ".bat")):
                continue
            return found
        return ""

    def gateway_meta(self) -> dict:
        """网关地址与访问 Key（持久化；Key 只给服务端用）。"""
        meta = read_json(self.gateway_path(), {})
        if not isinstance(meta, dict):
            meta = {}
        changed = False
        port = meta.get("port")
        if not isinstance(port, int) or not (1024 <= port <= 65535):
            port = int(self.default_port() or 0) or self._free_port()
            meta["port"] = port
            changed = True
        if not meta.get("key"):
            import secrets
            meta["key"] = self.key_prefix + secrets.token_urlsafe(32)
            changed = True
        if not meta.get("createdAt"):
            meta["createdAt"] = time.time()
            changed = True
        if changed:
            write_json(self.gateway_path(), meta)
        return meta

    def gateway_key(self) -> str:
        return str(self.gateway_meta()["key"])

    def proxy_base_url(self) -> str:
        return f"http://127.0.0.1:{self.gateway_meta()['port']}/v1"

    def _config_hash(self, payload: dict) -> str:
        import hashlib
        raw = json.dumps(
            {k: payload.get(k) for k in ("plugins", "port", "key")},
            sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    # ---- 健康 / 状态 --------------------------------------------------------
    def _health(self, port: int | None = None, timeout: float = 1.5) -> dict | None:
        meta = self.gateway_meta()
        port = port or meta["port"]
        try:
            resp = self._client().get(
                f"http://127.0.0.1:{port}/health", timeout=timeout)
            if resp.status_code != 200:
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def status(self) -> dict:
        meta = self.gateway_meta()
        health = self._health(meta["port"])
        plugins = self.host_config().get("plugins") or []
        return {
            "available": bool(self.runtime_bin()),
            "bin": self.runtime_bin(),
            "running": bool(health),
            "port": meta["port"],
            "baseUrl": f"http://127.0.0.1:{meta['port']}/v1",
            "plugins": len(plugins),
            "providers": (health or {}).get("providers", 0),
            "version": (health or {}).get("version", ""),
            "errors": (health or {}).get("errors") or [],
            "error": self._last_error or ((health or {}).get("error") or ""),
            **self.status_extra(health),
        }

    def _log_tail(self, max_chars: int = 2000) -> str:
        try:
            raw = self.log_path().read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return raw[-max_chars:]

    # ---- 启停 --------------------------------------------------------------
    def start(self, force: bool = False) -> dict:
        """启动 sidecar；已有健康进程且配置一致时直接复用。"""
        with self._lock:
            self.prepare()
            payload = self.host_config()
            if not payload.get("plugins"):
                self.stop()
                self._last_error = self.no_plugin_error()
                return self.status()
            if not force:
                health = self._health(payload["port"])
                if health and health.get("configHash") == self._config_hash(payload):
                    self._last_error = ""
                    return self.status()

            local_bin = self.runtime_bin()
            if not local_bin:
                self._last_error = f"未找到运行 {self.name} 的可执行文件（Node/Bun）"
                return self.status()
            if not self.host_script().is_file():
                self._last_error = f"运行时脚本缺失：{self.host_script()}"
                return self.status()

            # 端口已被占用：先尝试关掉自己的旧进程；不是本插件宿主则明确报因。
            if self._health(payload["port"], timeout=0.4):
                self.stop()
                if self._health(payload["port"], timeout=0.4):
                    self._last_error = (
                        f"端口 {payload['port']} 已被另一个进程占用（不是本插件的宿主），"
                        "请改端口或先释放该端口")
                    return self.status()

            write_json(self.gateway_path(), {
                **self.gateway_meta(), **payload,
                "configHash": self._config_hash(payload),
            })
            self.log_path().parent.mkdir(parents=True, exist_ok=True)
            log = open(self.log_path(), "a", encoding="utf-8")
            log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start "
                      f"{local_bin} {self.host_script()} =====\n")
            log.flush()
            flags = 0
            if sys.platform == "win32":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self._process = subprocess.Popen(
                    [local_bin, str(self.host_script()), str(self.gateway_path())],
                    cwd=str(self.work_dir()),
                    stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, creationflags=flags,
                    env=self._spawn_env(),
                )
            except Exception as exc:
                log.close()
                self._last_error = f"启动运行时失败：{exc}"
                return self.status()
            deadline = time.time() + 25
            while time.time() < deadline:
                if self._process.poll() is not None:
                    self._last_error = (
                        f"运行时启动即退出（code={self._process.returncode}）："
                        f"{self._log_tail()}")
                    log.close()
                    self._process = None
                    return self.status()
                health = self._health(payload["port"], timeout=0.8)
                if health:
                    self._last_error = ""
                    log.close()
                    return self.status()
                time.sleep(0.3)
            self.stop()
            log.close()
            self._last_error = f"运行时启动超时，日志：{self._log_tail()}"
            return self.status()

    def stop(self) -> None:
        """停掉本进程启动的 sidecar；没有句柄但端口仍健康时发 ``/shutdown``。"""
        with self._lock:
            proc = self._process
            self._process = None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return
            meta = self.gateway_meta()
            if not self._health(meta["port"], timeout=0.6):
                return
            try:
                self._client().post(
                    f"http://127.0.0.1:{meta['port']}/shutdown",
                    headers={"Authorization": f"Bearer {meta['key']}"},
                    timeout=2.0)
            except Exception:
                return
            deadline = time.time() + 3
            while time.time() < deadline and self._health(meta["port"], timeout=0.5):
                time.sleep(0.2)

    def ensure_started(self) -> dict:
        return self.start()

    def ensure_started_if_installed(self, background: bool = True,
                                    on_ready=None) -> None:
        """应用启动钩子：只在「自启 + 有已启用插件」时拉起，默认不阻塞就绪。

        ``on_ready`` 在启动流程结束后调用（成功或失败），用于刷新依赖运行时
        握手结果的派生状态（如 WASM provider 的能力位 → 平台 spec）。
        """
        if not self.autostart() or not self.host_config().get("plugins"):
            return

        def _run():
            try:
                self.ensure_started()
            except Exception:
                pass
            if on_ready is not None:
                try:
                    on_ready()
                except Exception:
                    pass

        if background:
            threading.Thread(target=_run, name=f"{self.name}-runtime-start",
                             daemon=True).start()
        else:
            _run()

    def reload(self) -> dict:
        return self.start(force=True)

    def _spawn_env(self) -> dict:
        """子进程环境：把本机主密钥注入，宿主据此解密/加密凭据缓存。

        密钥只走进程环境，不写进 gateway.json 之类的配置文件——配置文件跟数据
        卷放在一起，密钥不能跟着一起去。取不到密钥时直接报错（不静默以明文
        启动）：那意味着密钥文件损坏或被换掉了，继续跑只会写坏数据。
        """
        return {**os.environ, secret_store.ENV_KEY: secret_store.master_key()}

    # ---- 管理请求 -----------------------------------------------------------
    def request(self, method: str, path: str, body=None, timeout: float = 60.0):
        meta = self.gateway_meta()
        url = f"http://127.0.0.1:{meta['port']}{path}"
        headers = {"Authorization": f"Bearer {meta['key']}"}
        try:
            resp = self._client().request(
                method, url, json=body, headers=headers, timeout=timeout)
        except Exception as exc:
            raise PluginRuntimeError(
                f"{self.name} 运行时不可达：{exc}") from exc
        try:
            data = resp.json()
        except ValueError:
            data = {"error": resp.text[:500]}
        if resp.status_code >= 400:
            message = ""
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    message = str(err.get("message") or "")
                elif err is not None:
                    message = str(err)
                message = message or str(data.get("message") or "")
            raise PluginRuntimeError(message or f"运行时 HTTP {resp.status_code}")
        return data

    def reset_for_tests(self) -> None:
        with self._lock:
            self._process = None
            self._last_error = ""