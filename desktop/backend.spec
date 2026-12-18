# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：只产出桌面版后端（Tauri 负责窗口/安装包）。

构建命令（在仓库根目录）：

    python -m PyInstaller --clean --noconfirm desktop/backend.spec \
        --distpath desktop/resources --workpath build/pyinstaller

产物：``desktop/resources/awc-backend/awc-backend(.exe)`` + ``_internal/``
（onedir，避免 onefile 每次启动解压几百 MB）。
"""
import struct
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

# 32 位 Python 在 Windows 上加载 CA 证书会慢两个数量级（每次 SSL context
# 可到数秒），插件市场首屏会因此打满多核。桌面包只发 64 位，构建时直接拦。
if struct.calcsize("P") * 8 != 64:
    raise SystemExit(
        "桌面后端必须使用 64 位 Python 构建：当前解释器是 32 位。"
        "请用 64 位 Python 3.12 重新执行 PyInstaller。")

# SPECPATH 由 PyInstaller 注入，指向本 spec 所在目录（desktop/）
ROOT = Path(SPECPATH).resolve().parent

#: 应用运行期读的非 Python 资源。路径必须与冻结后 ``app/config.BASE_DIR``
#: （即 _internal 根）下的相对位置一致。
datas = [
    (str(ROOT / "static"), "static"),
    (str(ROOT / "templates"), "templates"),
    # 主前端（Vue 3 + TS）生产构建产物：FastAPI 的 /app-assets 挂载目录与 SPA 入口。
    # 构建前需先在 frontend/ 执行 `npm ci && npm run build`（CI 工作流已包含该步骤）。
    (str(ROOT / "frontend" / "dist"), "frontend/dist"),
    # 验证码求解器：solver.js + page.html + puppeteer-core（不含浏览器本体，
    # 浏览器由 solver.js 在用户机器上找 Chrome/Edge/Chromium）
    (str(ROOT / "captcha_node"), "captcha_node"),
    # 数据库结构账本：app/db/core.py 用 parents[1]/update.sql 定位
    (str(ROOT / "app" / "update.sql"), "app"),
    (str(ROOT / "app" / "plugin_runtime" / "secret-store.mjs"),
     "app/plugin_runtime"),
    (str(ROOT / "app" / "plugin_runtime" / "magpie" / "host.mjs"),
     "app/plugin_runtime/magpie"),
    # 平台协议模板 / 工具定义
    (str(ROOT / "app" / "platforms" / "qoder" / "protocol" / "baseprompt.json"),
     "app/platforms/qoder/protocol"),
    (str(ROOT / "app" / "platforms" / "zcode" / "protocol" / "zcode_prompt.json"),
     "app/platforms/zcode/protocol"),
    (str(ROOT / "app" / "platforms" / "zcode" / "protocol" / "zcode_system.json"),
     "app/platforms/zcode/protocol"),
    (str(ROOT / "app" / "platforms" / "zen" / "opencode_tools.json"),
     "app/platforms/zen"),
]

#: 平台/路由/运行时大量使用点路径延迟导入，静态分析看不到；显式收集。
hiddenimports = (
    collect_submodules("app.platforms")
    + collect_submodules("app.plugin_runtime")
    + collect_submodules("app.routers")
    + [
        # httpx 只在收到 Content-Encoding: zstd 时延迟导入；静态分析看不到，
        # 漏掉会只剩 .pyd 而没有 __init__.py（变成空命名空间包）。
        "zstandard",
        "zstandard.backend_c",
        # uvicorn 按配置字符串动态导入 loop/protocol/lifespan 实现
        "uvicorn.logging",
        "uvicorn.loops",
        "uvicorn.loops.auto",
        "uvicorn.loops.asyncio",
        "uvicorn.protocols",
        "uvicorn.protocols.http",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.protocols.websockets.websockets_impl",
        "uvicorn.lifespan",
        "uvicorn.lifespan.on",
    ]
)

a = Analysis(
    [str(ROOT / "desktop" / "backend_main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="awc-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # console=True + 宿主侧 CREATE_NO_WINDOW：保证 stdin/stdout 管道可用，
    # 后端能收到 EOF 做正常 shutdown，又不会弹黑色控制台窗口。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="awc-backend",
)