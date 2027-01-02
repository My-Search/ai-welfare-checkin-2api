"""桌面打包契约：后端入口的数据目录/端口、PyInstaller 资源、Electron 配置、CI 矩阵。

这些断言不启动安装包（构建在 GitHub Actions 里做），但把「桌面链只新增文件、
不改服务器部署」的边界钉住：资源漏打包、工作流漏平台、Node 资源漏带都会在
这里先失败，而不是等三平台构建跑完才发现。
"""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "desktop" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_data_dir_per_platform(tmp_path):
    m = _load("backend_main")
    home = tmp_path / "home"
    assert m.default_data_dir("win32", {"APPDATA": str(tmp_path / "roaming")}, home) \
        == tmp_path / "roaming" / "AI-Welfare-Checkin"
    assert m.default_data_dir("darwin", {}, home) \
        == home / "Library" / "Application Support" / "AI-Welfare-Checkin"
    assert m.default_data_dir("linux", {"XDG_DATA_HOME": str(tmp_path / "xdg")}, home) \
        == tmp_path / "xdg" / "AI-Welfare-Checkin"
    assert m.default_data_dir("linux", {}, home) \
        == home / ".local" / "share" / "AI-Welfare-Checkin"


def test_port_env_is_bounded(monkeypatch):
    m = _load("backend_main")
    monkeypatch.setenv("PORT", "9000")
    assert m._port() == 9000
    for bad in ("0", "70000", "abc"):
        monkeypatch.setenv("PORT", bad)
        assert m._port() == 8765


def test_log_rotation_keeps_one_backup(tmp_path):
    m = _load("backend_main")
    log = tmp_path / "desktop-backend.log"
    log.write_text("x" * 64, encoding="utf-8")
    m._rotate_log(log, max_bytes=16)
    assert not log.exists()
    assert (tmp_path / "desktop-backend.log.1").read_text(encoding="utf-8") == "x" * 64


def test_pyinstaller_spec_bundles_runtime_assets():
    spec = (ROOT / "desktop" / "backend.spec").read_text(encoding="utf-8")
    for needed in (
        '"static"', '"templates"', '"captcha_node"', '"update.sql"',
        '_PLATFORM_ROOT = ROOT / "app" / "platforms"',
        'glob("*/spec.py")', 'rglob("*")', '.suffix != ".py"',
        '"uvicorn.protocols.http.h11_impl"',
        'collect_submodules("app.platforms")', '"zstandard"',
        '"zstandard.backend_c"',
    ):
        assert needed in spec, f"PyInstaller spec 缺少 {needed}"
    # 平台包资源必须真的存在（spec.py 给 overlays 做元数据校验；v5template 是 Trae v5 模板）
    platform_root = ROOT / "app" / "platforms"
    spec_files = {p.parent.name for p in platform_root.glob("*/spec.py")}
    assert {"workbuddy", "trae", "qoder", "autoclaw"} <= spec_files
    assets = {p.relative_to(platform_root).as_posix()
              for p in platform_root.rglob("*") if p.is_file() and p.suffix != ".py"}
    assert "trae/v5template.json" in assets
    assert "qoder/protocol/baseprompt.json" in assets
    # 第三方插件运行时已移除，桌面包不再携带 Magpie/Node 资源。
    for gone in ('"host.mjs"', '"secret-store.mjs"', "plugin_runtime"):
        assert gone not in spec, f"PyInstaller spec 仍残留 {gone}"
    # 32 位后端会让 SSL/CA 加载慢两个数量级，首屏会打满 CPU。
    assert "calcsize" in spec and "64 位" in spec


def test_tauri_bundles_backend_and_node_resources():
    conf = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json")
                      .read_text(encoding="utf-8"))
    assert conf["build"]["frontendDist"] == "../tauri-ui"
    assert conf["build"]["beforeBuildCommand"] == "npm run ui:build"
    resources = conf["bundle"]["resources"]
    assert resources["../resources/awc-backend"] == "backend"
    assert resources["../vendor/node"] == "node"
    assert conf["bundle"]["windows"]["nsis"]["installMode"] == "currentUser"
    assert conf["bundle"]["macOS"]["signingIdentity"] == "-"
    assert conf["bundle"]["targets"] == "all"


def test_vue_typescript_ui_is_the_frontend_dist():
    pkg = json.loads((ROOT / "desktop" / "package.json").read_text(encoding="utf-8"))
    assert pkg["dependencies"]["vue"].startswith("3.")
    assert "@tauri-apps/api" in pkg["dependencies"]
    assert "ui:build" in pkg["scripts"] and "ui:typecheck" in pkg["scripts"]
    for rel in ("desktop/ui/index.html", "desktop/ui/src/main.ts",
                "desktop/ui/src/App.vue", "desktop/ui/src/api.ts",
                "desktop/ui/vite.config.ts", "desktop/ui/tsconfig.json"):
        assert (ROOT / rel).is_file(), rel


def test_rust_shell_stops_backend_gracefully():
    src = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    for needed in (
        "CREATE_NO_WINDOW",
        "ZCODE_NODE_PATH", "drop(child.stdin.take())", "CloseRequested",
        "choose_app_port", "desktop.json", "open_app",
        "restart_backend", "backend_status", "RunEvent::Exit",
    ):
        assert needed in src, needed
    assert "MAGPIE_RUNTIME" not in src


def test_desktop_tray_close_and_html5_drag_drop():
    """关闭到托盘、托盘菜单、HTML5 拖拽排序（Windows WebView2 需禁用 Tauri 拖放处理器）。"""
    src = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    for needed in (
        "TrayIconBuilder::with_id(\"main-tray\")",
        "show_main_window",
        "window hidden to tray",
        "disable_drag_drop_handler",
        "tray_by_id(\"main-tray\")",
        "RunEvent::Reopen",
    ):
        assert needed in src, needed
    assert "api.prevent_close()" in src and "window.hide()" in src

    cargo = (ROOT / "desktop/src-tauri/Cargo.toml").read_text(encoding="utf-8")
    assert 'features = ["tray-icon"]' in cargo

    drawer = (ROOT / "frontend/src/components/entries/EntryDrawer.vue").read_text(encoding="utf-8")
    assert 'class="member-grip"' in drawer and 'draggable="true"' in drawer
    assert 'title="按住拖动调整模型顺序"' in drawer
    assert 'draggable="false"' in drawer  # 整行不再触发误拖拽，只由把手发起


def test_desktop_versions_and_release_tag_are_synced():
    pkg = json.loads((ROOT / "desktop/package.json").read_text(encoding="utf-8"))
    conf = json.loads((ROOT / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    cargo = (ROOT / "desktop/src-tauri/Cargo.toml").read_text(encoding="utf-8")
    lock = (ROOT / "desktop/src-tauri/Cargo.lock").read_text(encoding="utf-8")
    assert pkg["version"] == conf["version"] == "1.2.5"
    assert 'version = "1.2.5"' in cargo
    assert 'name = "ai-welfare-checkin-desktop"\nversion = "1.2.5"' in lock

    flow = (ROOT / ".github/workflows/desktop.yml").read_text(encoding="utf-8")
    assert '"v*"' in flow
    assert '"desktop-v*"' not in flow
    assert "refs/tags/v" in flow and "refs/tags/desktop-v" not in flow


def test_workflow_covers_three_platforms_and_artifacts():
    flow = (ROOT / ".github" / "workflows" / "desktop.yml").read_text(encoding="utf-8")
    for job in ("windows-x64", "macos-arm64", "macos-x64", "linux-x64"):
        assert job in flow
    assert "npm run build:win" in flow
    assert "npm run build:mac:arm64" in flow
    assert "npm run build:mac:x64" in flow
    assert "npm run build:linux" in flow
    assert "npm run ui:typecheck" in flow
    assert "desktop/smoke_backend.py" in flow
    assert "architecture: ${{ matrix.pyarch }}" in flow
    assert flow.count("pyarch:") == 4
    assert "os: macos-15" in flow and "os: macos-14" not in flow
    assert "feat/plugin-system" not in flow
    assert "macOS 预签名嵌套二进制" in flow
    assert "codesign" in flow
    assert "desktop/smoke_backend.py" in flow
    # Linux 托盘只装 Ayatana 版依赖：与旧 libappindicator3-dev 互斥
    assert "libayatana-appindicator3-dev" in flow
    assert " libappindicator3-dev " not in flow
    # 桌面安装包作为附件上传到同一个主体 v* Release，不再单独创建 desktop-v* Release
    assert "上传安装包到主体 Release" in flow
    assert "gh release upload \"$tag\"" in flow
    assert "gh release delete-asset" in flow
    assert "releases/tags/${tag}" not in flow
    assert "make_latest=false" not in flow
    assert "desktop_version=$(node -p" in flow
    assert "bundle/nsis/*.exe" in flow and "bundle/dmg/*.dmg" in flow
    assert "bundle/appimage/*.AppImage" in flow and "bundle/deb/*.deb" in flow


def test_windows_linux_do_not_create_window_menu_bar():
    """Windows/Linux 不创建窗口顶部菜单栏；托盘菜单事件仍要全局注册。"""
    src = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    assert '#[cfg(target_os = "macos")]\nfn build_menu' in src
    assert "register_menu_events(app.handle());" in src
    setup = src[src.index(".setup(|app| {"):src.index("let close_app")]
    assert "register_menu_events(app.handle());" in setup
    assert "            #[cfg(target_os = \"macos\")]\n            {\n                if let Err(err) = build_menu(app.handle())" in setup


def test_desktop_icon_matches_page_favicon():
    """安装包图标源必须与页面 favicon 使用同一个 brand-logo 路径，避免两套图案。"""
    import re
    import urllib.parse

    def favicon_path(text: str) -> str:
        m = re.search(r'<link rel="icon" href="(data:image/svg\+xml,[^"]+)"', text)
        assert m, "缺少 favicon"
        svg = urllib.parse.unquote(m.group(1))
        d = re.search(r"<path[^>]*\bd='([^']+)'", svg) or re.search(r'<path[^>]*\bd="([^"]+)"', svg)
        assert d, "favicon 缺少 path"
        return d.group(1)

    page_path = favicon_path((ROOT / "frontend/index.html").read_text(encoding="utf-8"))
    desktop_page_path = favicon_path((ROOT / "desktop/ui/index.html").read_text(encoding="utf-8"))
    template_path = favicon_path((ROOT / "templates/base.html").read_text(encoding="utf-8"))
    assert "87.853 87.956-343.639 343.743z" in page_path, "favicon path 不应被截断"
    assert page_path == template_path == desktop_page_path
    icon_svg = (ROOT / "desktop/build/icon.svg").read_text(encoding="utf-8")
    assert page_path in icon_svg


def test_docker_deployment_entry_is_untouched():
    """桌面链是纯新增：容器仍用 uvicorn 命令行，不引用任何 desktop/ 文件。"""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "desktop" not in dockerfile and "desktop" not in compose
    assert 'CMD ["uvicorn", "app.main:app"' in dockerfile


def test_desktop_commands_have_acl_permissions():
    """桌面壳命令必须同时注册 ACL 权限并写入能力文件，避免远端页面调用被 ACL 拒绝。"""
    import re

    main = (ROOT / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    build = (ROOT / "desktop/src-tauri/build.rs").read_text(encoding="utf-8")
    commands = re.findall(r"#\[tauri::command\]\s*\nfn\s+(\w+)", main)
    assert set(commands) >= {
        "backend_status", "restart_backend", "open_log_dir",
        "open_data_dir", "desktop_install_update",
    }, commands
    for cmd in commands:
        assert f'"{cmd}"' in build, f"build.rs 未在 AppManifest 注册命令 {cmd}"

    caps = [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((ROOT / "desktop/src-tauri/capabilities").glob("*.json"))]
    local_perms = [perm for cap in caps if cap.get("local", True)
                   for perm in cap.get("permissions", [])]
    remote_caps = [cap for cap in caps if not cap.get("local", True)]
    remote_perms = [perm for cap in remote_caps for perm in cap.get("permissions", [])]
    all_perms = local_perms + remote_perms
    for cmd in commands:
        assert f"allow-{cmd.replace('_', '-')}" in all_perms, f"缺少 {cmd} 的 ACL 权限"
    for cmd in ("backend_status", "restart_backend", "open_log_dir"):
        assert f"allow-{cmd.replace('_', '-')}" in local_perms, f"本地界面缺少 {cmd} 的 ACL 权限"
    # 本地后端页面（127.0.0.1/localhost）只能调用安装命令，不放开其它命令或 core 权限
    assert remote_perms == ["allow-desktop-install-update"], remote_perms
    remote = remote_caps[0]
    assert remote.get("windows") == ["main"]
    urls = remote.get("remote", {}).get("urls", [])
    assert "http://127.0.0.1:*" in urls and "http://localhost:*" in urls
    assert 'invoke("desktop_install_update"' in main
