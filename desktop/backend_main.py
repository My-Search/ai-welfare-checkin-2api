"""桌面版后端入口（PyInstaller 冻结后由 Tauri 启动）。

与 ``run.py`` / Docker 的 ``uvicorn app.main:app`` **完全独立**：桌面安装包只调用
这个入口，服务器部署继续走原有 ``Dockerfile`` 与 ``docker-compose.yml``，两条
链路互不影响。

桌面模式与容器模式的差异只有三处，全部通过环境变量注入，不改应用代码：

1. **数据目录**：不写安装目录（macOS 的 .app 是只读的），默认落到各平台的
   用户数据目录；Tauri 会把 ``DATA_DIR`` / ``AUTHS_DIR`` / ``LOG_DIR``
   显式传进来，这里只做兜底。
2. **监听地址**：只绑 ``127.0.0.1``，端口由 Tauri 选空闲端口注入，绝不对外。
3. **插件运行时**：Tauri 把随包携带的 Node 可执行文件通过
   ``MAGPIE_RUNTIME_BIN`` / ``WASM_RUNTIME_BIN`` / ``ZCODE_NODE_PATH`` 传入，
   插件行为与 Docker 内的 Node 运行时一致。

优雅退出：Tauri 关闭窗口时关闭子进程 stdin，``_watch_stdin`` 读到 EOF 后
设置 ``server.should_exit``，uvicorn 走正常 lifespan shutdown（停调度线程、
停 sidecar、落库）。POSIX 上的 SIGTERM 仍由 uvicorn 自己处理。
"""
import os
import sys
import threading
from pathlib import Path

# 非冻结的本地调试：允许 `python desktop/backend_main.py` 以仓库根为导入根
if not getattr(sys, "frozen", False):
    _ROOT = Path(__file__).resolve().parent.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))


def default_data_dir(system: str | None = None,
                     env: dict | None = None,
                     home: Path | None = None) -> Path:
    """各平台的默认数据目录（仅在 Tauri 未显式传 ``DATA_DIR`` 时使用）。

    目录名固定为 ASCII ``AI-Welfare-Checkin``：升级/备份/排障时路径稳定，
    不随中文产品名或桌面壳版本漂移。
    """
    env = os.environ if env is None else env
    system = sys.platform if system is None else system
    home = Path.home() if home is None else home
    if system == "win32":
        base = Path(env.get("APPDATA") or home / "AppData" / "Roaming")
    elif system == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")
    return base / "AI-Welfare-Checkin"


def _rotate_log(path: Path, max_bytes: int = 5 * 1024 * 1024) -> None:
    """启动时把超过 5MB 的日志挪成 ``.1``（只保留一份），避免无限增长。"""
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            target = path.with_suffix(path.suffix + ".1")
            try:
                target.unlink()
            except OSError:
                pass
            path.replace(target)
    except OSError:
        pass


def _redirect_stdio_if_needed(log_dir: Path) -> None:
    """PyInstaller ``console=False`` 时 stdout/stderr 为 None，转写日志文件。

    uvicorn 默认给 stderr 挂 StreamHandler；不接管会在写日志时抛
    ``AttributeError: 'NoneType' object has no attribute 'write'``，表现为
    进程启动即退出。桌面模式下把两个流都指到日志文件。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "desktop-backend.log"
    _rotate_log(log_path)
    stream = open(log_path, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _watch_stdin(server) -> None:
    """父进程关闭 stdin（Tauri 退出）→ 通知 uvicorn 正常收尾。"""
    try:
        sys.stdin.buffer.read(1)
    except Exception:
        pass
    print("[桌面] stdin 已关闭，开始退出", flush=True)
    server.should_exit = True


def _port() -> int:
    raw = os.environ.get("PORT", "8765")
    try:
        port = int(raw)
    except ValueError:
        port = 8765
    return port if 1 <= port <= 65535 else 8765


def main() -> None:
    desktop = os.environ.get("AWC_DESKTOP") == "1"
    if desktop:
        data_dir = Path(os.environ.get("DATA_DIR") or default_data_dir())
    else:
        # 开发者直接运行本文件时保持与容器一致的仓库内 data/ 语义
        from app import config as _config
        data_dir = Path(os.environ.get("DATA_DIR") or _config.DATA_DIR)
    os.environ.setdefault("DATA_DIR", str(data_dir))
    os.environ.setdefault("AUTHS_DIR", str(data_dir / "auths"))
    os.environ.setdefault("LOG_DIR", str(data_dir / "logs"))
    os.environ.setdefault("TRAE_CALLBACK_HOST", "127.0.0.1")
    os.environ.setdefault("PYTHONUTF8", "1")

    _redirect_stdio_if_needed(Path(os.environ["LOG_DIR"]))

    import uvicorn

    from app.main import app

    host = "127.0.0.1"
    port = _port()
    config = uvicorn.Config(app, host=host, port=port, log_level="info",
                            access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    if desktop and sys.stdin is not None:
        threading.Thread(target=_watch_stdin, args=(server,),
                         name="desktop-stdin-watch", daemon=True).start()
    print(f"[桌面] 监听 http://{host}:{port}，数据目录 {data_dir}", flush=True)
    server.run()


if __name__ == "__main__":
    main()