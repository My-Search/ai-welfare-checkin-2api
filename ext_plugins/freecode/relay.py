"""FreeCode 本机 relay 连接信息发现、模型目录、连接探测与桌面端自动拉起。

FreeCode 桌面端每次启动都会在 127.0.0.1 开一个本地 relay（端口与 relayKey 随机），
并把当前生效的地址写入：
  ~/.freecode/native/desktop/config/opencode/opencode.json
    plugins[].options.relayOrigin / relayKey
    providers.freecode.settings.baseURL / apiKey
    providers.freecode.models

每次请求前按 mtime/size 检查这份小 JSON，桌面端重启换了端口和密钥也能自动跟上。
安全约束：只向回环地址（127.0.0.1 / localhost / [::1]）转发 relayKey。
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from app.platforms.base import PlatformError, http_request

# FreeCode 内置的全部已知模型（包含账号当前目录里没有、但客户端代码里有的型号）。
KNOWN_MODELS = (
    {"id": "free", "name": "DeepSeek 4.1 Flash 12-14", "note": "FreeCode 默认模型"},
    {
        "id": "muse-ember",
        "name": "Muse Ember 1.1",
        "note": "需会话头；区域受限时上游会自动降级到 DeepSeek 4.1 Flash",
    },
    {"id": "gemini-neon", "name": "Gemini Helium", "note": "FreeCode 桌面端当前内置模型"},
    {
        "id": "gpt-astra",
        "name": "GPT-6.3 Astra",
        "note": "FreeCode 桌面端内置型号，是否可用取决于 FreeCode 账号权限",
    },
    {
        "id": "ergo",
        "name": "Ergo",
        "note": "FreeCode 桌面端内置型号，需激活 Premium Week（409）才能使用",
    },
)
KNOWN_BY_ID = {m["id"]: m for m in KNOWN_MODELS}
MODEL_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

# FreeCode 本地目录写的窗口偏保守（200k）；上游 DeepSeek 4.1 Flash 实际为 1M。
CONTEXT_WINDOW_FLOOR = 1_000_000
DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_MAX_TOKENS = 32768
PROBE_HTTP_TIMEOUT = 5
MONITOR_TCP_TIMEOUT = 3.0
RELAY_TCP_TIMEOUT = 1.5


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def is_valid_model_id(model_id) -> bool:
    """FreeCode runtime 的模型 id 校验规则。"""
    return isinstance(model_id, str) and bool(MODEL_ID_RE.match(model_id))


def stable_hex(value: str, length: int = 32) -> str:
    """稳定哈希（纯 hex，满足 FreeCode conversation id 与 prompt id 两种正则）。"""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:length]


def default_opencode_config_path() -> Path:
    return Path.home() / ".freecode" / "native" / "desktop" / "config" / "opencode" / "opencode.json"


def resolve_opencode_config_path(input_path: str = "") -> Path:
    """解析配置参数为具体 opencode.json 文件路径（支持 .json 文件或所在目录）。"""
    from_input = str(input_path or "").strip()
    candidate = from_input or os.environ.get("FREECODE_OPENCODE_CONFIG", "").strip()
    if candidate:
        path = Path(candidate).expanduser()
        if path.name.lower().endswith(".json"):
            return path
        return path / "opencode.json"
    return default_opencode_config_path()


def is_loopback_http_url(value: str) -> bool:
    """判断地址是否指向本机回环（防止 relayKey 被发往非本机地址）。"""
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "[::1]", "::1")


def strip_v1_suffix(base_url: str) -> str:
    text = str(base_url or "").rstrip("/")
    return text[:-3] if text.endswith("/v1") else text


def normalize_model_entry(model_id: str, entry, in_account_catalog: bool = True) -> dict:
    """把 opencode.json 里的一个模型条目规范化。"""
    known = KNOWN_BY_ID.get(model_id) or {}
    obj = entry if isinstance(entry, dict) else {}
    caps = obj.get("capabilities") if isinstance(obj.get("capabilities"), dict) else {}
    limits = obj.get("limit") if isinstance(obj.get("limit"), dict) else {}
    raw_input = caps.get("input") if isinstance(caps.get("input"), list) else ["text", "image"]
    inputs = [x for x in raw_input if x in ("text", "image")]
    context = limits.get("context")
    context_window = int(context) if _is_number(context) and context > 0 else DEFAULT_CONTEXT_WINDOW
    output = limits.get("output")
    max_tokens = int(output) if _is_number(output) and output > 0 else DEFAULT_MAX_TOKENS
    name = ""
    for key in ("name", "label"):
        raw = obj.get(key)
        if isinstance(raw, str) and raw:
            name = raw
            break
    if not name:
        name = str(known.get("name") or model_id)
    return {
        "id": model_id,
        "name": name,
        "context_window": context_window,
        "max_tokens": max_tokens,
        "input": inputs or ["text"],
        "in_account_catalog": bool(in_account_catalog),
        "note": str(known.get("note") or ""),
    }


def _empty_config(config_path: Path) -> dict:
    return {
        "ok": False,
        "error": "",
        "config_path": str(config_path),
        "base_url": "",
        "relay_origin": "",
        "relay_key": "",
        "account": None,
        "models": [],
        "raw_models": {},
    }


def parse_opencode_json(text: str) -> dict:
    """解析 opencode.json 文本为内部连接信息与模型目录。"""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("opencode.json 不是 JSON 对象")

    plugins = data.get("plugins") if isinstance(data.get("plugins"), list) else []
    fc_plugin = next(
        (p for p in plugins
         if isinstance(p, dict) and "@freecode" in str(p.get("package") or "")),
        None,
    )
    if fc_plugin is None:
        first = plugins[0] if plugins else {}
        fc_plugin = first if isinstance(first, dict) else {}
    opts = fc_plugin.get("options") if isinstance(fc_plugin.get("options"), dict) else {}

    providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    freecode_provider = providers.get("freecode") if isinstance(providers.get("freecode"), dict) else {}
    settings = freecode_provider.get("settings") if isinstance(freecode_provider.get("settings"), dict) else {}

    raw_base = settings.get("baseURL") if isinstance(settings.get("baseURL"), str) else ""
    raw_origin = opts.get("relayOrigin") if isinstance(opts.get("relayOrigin"), str) else ""
    origin_from_opts = raw_origin.rstrip("/")
    base_url = raw_base or (f"{origin_from_opts}/v1" if origin_from_opts else "")
    relay_origin = origin_from_opts or strip_v1_suffix(base_url)
    relay_key = str(settings.get("apiKey") or opts.get("relayKey") or "")

    raw_account = opts.get("account")
    if isinstance(raw_account, dict):
        account = {
            "name": raw_account.get("name") if isinstance(raw_account.get("name"), str) else "",
            "email": raw_account.get("email") if isinstance(raw_account.get("email"), str) else "",
        }
    else:
        account = None

    raw_models = freecode_provider.get("models")
    if not isinstance(raw_models, dict):
        raw_models = {}
    models = []
    for model_id, entry in raw_models.items():
        if is_valid_model_id(model_id):
            models.append(normalize_model_entry(model_id, entry, True))

    def result(ok: bool, error: str = "", **extra) -> dict:
        out = {
            "ok": ok,
            "error": error,
            "base_url": base_url,
            "relay_origin": relay_origin,
            "relay_key": relay_key,
            "account": account,
            "models": models,
            "raw_models": raw_models,
        }
        out.update(extra)
        return out

    if not base_url or not relay_key:
        return result(
            False,
            "opencode.json 中缺少 providers.freecode 的 baseURL 或 apiKey（请确认 FreeCode 已启动并登录）",
            relay_key="",
        )
    if not is_loopback_http_url(base_url):
        return result(
            False,
            f"relay baseURL 不是本机回环地址，已拒绝转发密钥：{base_url}",
            relay_key="",
        )
    return result(
        True,
        "",
        base_url=base_url.rstrip("/"),
        relay_origin=relay_origin or strip_v1_suffix(base_url),
    )


class RelayConfigReader:
    """带缓存的 relay 配置读取器：mtime/size 变化或 TTL 到期才重读。

    读取失败时回退到最近一次成功结果；只有第一次读取就失败才返回错误。
    """

    def __init__(self, ttl_ms: int = 1500):
        self._ttl = ttl_ms / 1000.0
        self._lock = threading.Lock()
        self._cached: dict | None = None
        self._cached_key = ""
        self._cached_at = 0.0

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None
            self._cached_key = ""
            self._cached_at = 0.0

    def read(self, *, force: bool = False, config_input: str = "") -> dict:
        file_path = resolve_opencode_config_path(config_input)
        path_str = str(file_path)
        with self._lock:
            cached = self._cached
            if cached is not None and cached.get("config_path") != path_str:
                cached = None
            try:
                stat = file_path.stat()
            except OSError:
                if cached and cached.get("ok"):
                    return {**cached, "stale": True, "config_path": path_str}
                out = _empty_config(file_path)
                out["error"] = f"找不到 FreeCode 配置文件（请确认 FreeCode 已启动过）：{path_str}"
                return out

            cache_key = f"{stat.st_mtime_ns}:{stat.st_size}"
            if (not force and cached and cached.get("ok")
                    and self._cached_key == cache_key
                    and (time.monotonic() - self._cached_at) < self._ttl
                    and cached.get("config_path") == path_str):
                return cached
            try:
                text = file_path.read_text(encoding="utf-8")
                parsed = parse_opencode_json(text)
                result = {
                    **parsed,
                    "config_path": path_str,
                    "mtime_ms": stat.st_mtime * 1000,
                    "read_at": time.time() * 1000,
                }
                if parsed.get("ok") or cached is None or cached.get("config_path") != path_str:
                    self._cached = result
                    self._cached_key = cache_key
                    self._cached_at = time.monotonic()
                    return result
                return cached
            except Exception as exc:  # noqa: BLE001 - 与参考实现一致：解析失败回退旧值
                if cached and cached.get("ok") and cached.get("config_path") == path_str:
                    return {**cached, "stale": True, "config_path": path_str}
                out = _empty_config(file_path)
                out["error"] = f"读取 FreeCode 配置失败：{exc}"
                return out

    def read_cached(self) -> dict | None:
        with self._lock:
            return self._cached


_READER = RelayConfigReader()
_READER_LOCK = threading.Lock()


def get_reader() -> RelayConfigReader:
    return _READER


def reset_reader() -> None:
    """测试用：换一个全新的读取器（丢弃缓存）。"""
    global _READER
    with _READER_LOCK:
        _READER = RelayConfigReader()


def model_max_tokens(model_id: str) -> int:
    """从当前配置的模型目录取该模型的 maxTokens 上限（缺省 32768）。"""
    cfg = get_reader().read()
    for model in cfg.get("models") or []:
        if model.get("id") == model_id:
            try:
                value = int(model.get("max_tokens") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
    return DEFAULT_MAX_TOKENS


def check_tcp(relay_origin: str, timeout: float = RELAY_TCP_TIMEOUT) -> dict:
    """探测本机 relay TCP 端口是否在监听（不消耗模型 token）。"""
    if not is_loopback_http_url(relay_origin):
        return {"alive": False, "error": "invalid relay origin", "port": 0}
    parsed = urlparse(relay_origin)
    host = parsed.hostname or ""
    if host == "localhost":
        host = "127.0.0.1"
    host = host.strip("[]")
    try:
        port = parsed.port or 80
    except ValueError:
        return {"alive": False, "error": "invalid relay origin", "port": 0}
    sock = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        return {"alive": True, "port": port}
    except OSError as exc:
        return {"alive": False, "error": str(exc) or "connect error", "port": port}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# FreeCode 桌面端主进程检测与按需拉起（仅 Windows；服务器/测试可通过环境变量关闭）
# ---------------------------------------------------------------------------
_PROC_CACHE = {"at": 0.0, "value": False}
_PROC_LOCK = threading.Lock()
_ENSURE_LOCK = threading.Lock()


def is_desktop_running(force: bool = False) -> bool:
    """检查 Windows 上 FreeCode 主进程是否已在运行（排除 --type= 子进程）。"""
    if os.name != "nt":
        return False
    now = time.monotonic()
    with _PROC_LOCK:
        if not force and now - _PROC_CACHE["at"] < 5:
            return bool(_PROC_CACHE["value"])
    script = (
        "$p = Get-CimInstance Win32_Process -Filter \"Name='freecode.exe'\" "
        "-ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -and "
        "$_.CommandLine -notmatch '--type=' }; "
        "if ($p) { Write-Output '1' } else { Write-Output '0' }"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001 - 查询失败保守当“在运行”
        return True
    if completed.returncode != 0:
        return True
    parts = (completed.stdout or "").strip().split()
    value = bool(parts and parts[-1] == "1")
    with _PROC_LOCK:
        _PROC_CACHE["at"] = now
        _PROC_CACHE["value"] = value
    return value


def reset_process_cache() -> None:
    """测试用：清掉主进程检测缓存。"""
    with _PROC_LOCK:
        _PROC_CACHE["at"] = 0.0
        _PROC_CACHE["value"] = False


def find_freecode_exe() -> str:
    """FreeCode 可执行文件候选路径。"""
    candidates = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "freecode" / "freecode.exe")
    home = Path.home()
    if home.name:
        candidates.append(Path("C:/Users") / home.name / "AppData" / "Local" / "Programs"
                          / "freecode" / "freecode.exe")
    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return str(candidates[0]) if candidates else ""


def autostart_enabled() -> bool:
    """是否允许在 relay 不可用时拉起 FreeCode 桌面端。

    非 Windows（服务器部署）、显式关闭（FREECODE_AUTOSTART=0）或指定了外部配置
    （FREECODE_OPENCODE_CONFIG）时都不拉起。
    """
    if os.name != "nt":
        return False
    flag = os.environ.get("FREECODE_AUTOSTART", "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if os.environ.get("FREECODE_OPENCODE_CONFIG", "").strip():
        return False
    return True


def probe_relay(reader: RelayConfigReader | None = None) -> tuple[bool, dict]:
    """读最新配置并探测 TCP 端口是否在监听。"""
    cfg = (reader or get_reader()).read(force=True)
    if not cfg.get("ok"):
        return False, cfg
    tcp = check_tcp(str(cfg.get("relay_origin") or ""), RELAY_TCP_TIMEOUT)
    return bool(tcp.get("alive")), cfg


def _wait_for_relay(reader: RelayConfigReader, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.5)
        alive, _cfg = probe_relay(reader)
        if alive:
            return True
    return False


def ensure_relay(reader: RelayConfigReader | None = None, *, wait_launch: float = 45.0) -> bool:
    """确保本机 relay 可用；必要时拉起 FreeCode 桌面端并等待其 opencode.json 就绪。

    同一时刻只允许一个拉起流程；已有桌面端进程时只等待它启动完成，不重复 spawn
    （FreeCode 是单实例应用，再 spawn 会把用户最小化的窗口弹到前台）。
    """
    r = reader or get_reader()
    alive, _cfg = probe_relay(r)
    if alive:
        return True
    if not autostart_enabled():
        return False
    with _ENSURE_LOCK:
        alive, _cfg = probe_relay(r)
        if alive:
            return True
        if is_desktop_running():
            return _wait_for_relay(r, min(10.0, wait_launch))
        exe = find_freecode_exe()
        if not exe or not Path(exe).is_file():
            return False
        try:
            env = dict(os.environ)
            env.pop("ELECTRON_RUN_AS_NODE", None)
            subprocess.Popen(
                ["explorer.exe", exe],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=(getattr(subprocess, "DETACHED_PROCESS", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
                close_fds=True,
            )
        except Exception:  # noqa: BLE001
            return False
        return _wait_for_relay(r, wait_launch)


def probe_connection(reader: RelayConfigReader | None = None) -> dict:
    """只读探测连接状态：配置文件 + 桌面端进程 + relay TCP + HTTP 响应。

    绝不触发 FreeCode 启动，也绝不向云端发送推理请求（零 token 消耗）。
    """
    started = time.monotonic()
    cfg = (reader or get_reader()).read(force=True)
    try:
        process_running = bool(is_desktop_running())
    except Exception:  # noqa: BLE001
        process_running = None

    if not cfg.get("ok"):
        detail = cfg.get("error") or "未找到 FreeCode 本地 relay 配置"
        message = f"未连接：{detail}（请打开并登录 Free Code 桌面端）"
        return {
            "ok": False,
            "state": "disconnected",
            "process_running": process_running,
            "config_ok": False,
            "relay_origin": cfg.get("relay_origin") or "",
            "tcp_alive": False,
            "http_ok": None,
            "http_status": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "message": message,
            "error": detail,
            "account": cfg.get("account"),
            "models_count": len(cfg.get("models") or []),
            "checked_at": int(time.time() * 1000),
        }

    relay_origin = str(cfg.get("relay_origin") or "").rstrip("/")
    host_port = re.sub(r"^https?://", "", relay_origin)
    tcp = check_tcp(relay_origin, MONITOR_TCP_TIMEOUT)
    tcp_alive = bool(tcp.get("alive"))
    tcp_error = str(tcp.get("error") or "")

    http_ok = None
    http_status = None
    if tcp_alive and cfg.get("relay_key"):
        try:
            resp = http_request(
                "GET",
                f"{relay_origin}/model-fallback?conversation=connection-check&turn=0",
                {"authorization": f"Bearer {cfg['relay_key']}"},
                timeout=PROBE_HTTP_TIMEOUT,
                include_status=True,
            )
            http_status = int(resp.get("_status") or 200)
            # /model-fallback 不存在（404）说明是旧版 relay，端口活着即可
            http_ok = (200 <= http_status < 300) or http_status == 404
        except PlatformError:
            http_ok = False

    ok = tcp_alive and http_ok is not False
    latency_ms = int((time.monotonic() - started) * 1000)
    if ok:
        via_http = http_ok is True
        message = (f"已连接：FreeCode relay {host_port} 正常"
                   f"（{'HTTP 已验证' if via_http else 'TCP 可达'}，耗时 {latency_ms}ms）")
        error = ""
    elif not tcp_alive:
        suffix = f"：{tcp_error}" if tcp_error else ""
        message = f"未连接：FreeCode relay 端口未响应（{host_port}{suffix}）"
        error = message
    else:
        message = (f"未连接：FreeCode relay 鉴权失败或异常（HTTP {http_status}，"
                   "可能是桌面端重启后密钥已轮换）")
        error = message

    return {
        "ok": ok,
        "state": "connected" if ok else "disconnected",
        "process_running": process_running,
        "config_ok": True,
        "relay_origin": relay_origin,
        "tcp_alive": tcp_alive,
        "http_ok": http_ok,
        "http_status": http_status,
        "latency_ms": latency_ms,
        "message": message,
        "error": error,
        "account": cfg.get("account"),
        "models_count": len(cfg.get("models") or []),
        "checked_at": int(time.time() * 1000),
    }
