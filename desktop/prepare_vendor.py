"""CI 辅助：把 runner 上的官方 Node 可执行文件复制进桌面安装包资源。

为什么复制而不是下载压缩包：``actions/setup-node`` 已经装了官方 Node（与
``node-version`` 一致），直接取 ``process.execPath`` 拿到的就是可独立运行的
单文件二进制；避免再维护一套各平台下载 URL / 校验和。构建产物写入
``desktop/vendor/node``，由 Tauri 的 bundle.resources 打进安装包。
"""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "desktop" / "vendor" / "node"


def main() -> None:
    source = Path(subprocess.check_output(
        ["node", "-p", "process.execPath"], text=True).strip()).resolve()
    version = subprocess.check_output(
        ["node", "--version"], text=True).strip()
    if not source.is_file():
        raise SystemExit(f"找不到 Node 可执行文件：{source}")

    shutil.rmtree(TARGET, ignore_errors=True)
    if os.name == "nt":
        dest = TARGET / "node.exe"
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        dest = TARGET / "bin" / "node"
        dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest)
    dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    (TARGET / "VERSION").write_text(version + "\n", encoding="utf-8")
    print(f"[vendor] Node {version} -> {dest} ({dest.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()