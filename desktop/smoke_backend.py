"""CI 冒烟：直接运行 PyInstaller 后端，验证冻结包能启动、建库、出静态页。

不 import 应用代码（避免「在源码环境里能跑、冻结包缺资源」的假阳性），
只通过 HTTP 判断：
- ``/login`` 200 且返回 SPA 入口（含 ``window.__BOOT__`` 注入）；
- SPA 入口引用的 ``/app-assets/*.js`` 200（前端构建产物已打进冻结包）；
- 数据目录里生成 ``checkin.db`` 与 ``secret.key``。

退出方式与 Tauri 一致：关闭子进程 stdin → 后端优雅退出；超时才强杀。
退出码也必须为 0，确保 uvicorn 的 lifespan shutdown 真的走到了。
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "desktop" / "resources" / "awc-backend" / (
    "awc-backend.exe" if os.name == "nt" else "awc-backend")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def get(url: str, n: int = 512):
    with urllib.request.urlopen(url, timeout=2) as resp:
        return resp.status, resp.read(n)


def wait_ready(port: int, proc: subprocess.Popen, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"后端启动即退出（code={proc.returncode}）")
        try:
            status, _ = get(f"http://127.0.0.1:{port}/login")
            if status == 200:
                return
        except Exception:
            pass
        time.sleep(0.4)
    raise RuntimeError(f"后端在 {timeout:.0f}s 内未就绪")


def main() -> None:
    if not BIN.is_file():
        raise SystemExit(f"找不到构建产物：{BIN}")
    # 独立插件更新包安装时会直接读 app/platforms/<pkg>/spec.py 做校验；冻结后
    # 这些文件必须真实落在 _internal 里（否则桌面版会报「未知的内置平台包」）。
    internal = BIN.parent / "_internal"
    required_assets = (
        internal / "app" / "platforms" / "workbuddy" / "spec.py",
        internal / "app" / "platforms" / "trae" / "spec.py",
        internal / "app" / "platforms" / "qoder" / "spec.py",
        internal / "app" / "platforms" / "autoclaw" / "spec.py",
        internal / "app" / "platforms" / "qoder" / "protocol" / "baseprompt.json",
        internal / "app" / "platforms" / "trae" / "v5template.json",
    )
    for asset in required_assets:
        assert asset.is_file(), f"冻结包缺少平台运行期资源：{asset}"
    data = Path(tempfile.mkdtemp(prefix="awc-desktop-smoke-"))
    port = free_port()
    env = {
        **os.environ,
        "AWC_DESKTOP": "1",
        "DATA_DIR": str(data),
        "AUTHS_DIR": str(data / "auths"),
        "LOG_DIR": str(data / "logs"),
        "PORT": str(port),
        "PYTHONUTF8": "1",
    }
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        [str(BIN)], cwd=str(data), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, creationflags=flags,
    )
    failure = None
    try:
        wait_ready(port, proc)
        status, body = get(f"http://127.0.0.1:{port}/login", 200000)
        assert status == 200 and b"__BOOT__" in body, "SPA 入口未正确注入"
        import re
        m = re.search(rb'/app-assets/[A-Za-z0-9_./\-]+\.js', body)
        assert m, "SPA 入口未引用 /app-assets 下的前端产物"
        a_status, a_body = get(f"http://127.0.0.1:{port}{m.group(0).decode()}", 200000)
        assert a_status == 200 and len(a_body) > 1000, "前端构建产物未打进冻结包"
        assert (data / "checkin.db").is_file(), "数据库未创建"
        assert (data / "secret.key").is_file(), "SECRET_KEY 未生成"
    except Exception as exc:  # noqa: BLE001 - 失败统一收集输出后退出
        failure = exc
    finally:
        try:
            proc.stdin.close()          # 触发后端优雅退出
        except Exception:
            pass

    try:
        code = proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait(timeout=5)
        failure = failure or "关闭 stdin 后 15 秒内未退出"

    output = b""
    if failure is not None and proc.stdout is not None:
        try:
            output = proc.stdout.read()[-8000:]
        except Exception:
            pass
    if failure is not None:
        sys.stderr.write(output.decode("utf-8", "replace"))
        raise SystemExit(f"冒烟失败：{failure}")
    if code != 0:
        if proc.stdout is not None:
            output = proc.stdout.read()[-8000:]
        sys.stderr.write(output.decode("utf-8", "replace"))
        raise SystemExit(f"后端未正常退出：code={code}")
    print(f"[smoke] OK port={port} data={data} exit={code}")


if __name__ == "__main__":
    main()