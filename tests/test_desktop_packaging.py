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
        '"baseprompt.json"', '"uvicorn.protocols.http.h11_impl"',
        'collect_submodules("app.platforms")', '"zstandard"',
        '"zstandard.backend_c"',
    ):
        assert needed in spec, f"PyInstaller spec 缺少 {needed}"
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
    assert "bundle/nsis/*.exe" in flow and "bundle/dmg/*.dmg" in flow
    assert "bundle/appimage/*.AppImage" in flow and "bundle/deb/*.deb" in flow


def test_docker_deployment_entry_is_untouched():
    """桌面链是纯新增：容器仍用 uvicorn 命令行，不引用任何 desktop/ 文件。"""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "desktop" not in dockerfile and "desktop" not in compose
    assert 'CMD ["uvicorn", "app.main:app"' in dockerfile