"""插件独立版本 / 独立发版 / 独立更新回归。

覆盖：
- 内置平台包都声明独立 semver 版本号（与软件主体版本解耦）；
- 插件发行标签解析、GitHub Releases 列表解析与排序、非插件发行版忽略；
- 覆盖包安装校验（版本、key 集合、同版本拒绝）+ 高于主体随附版本才生效；
- 主体升级追平后覆盖包自动退场；损坏/版本不一致覆盖包回退内置版本；
- 插件中心 check-updates / update / revert 全链路（mock GitHub + 下载）；
- 发版脚本 check / pack 的校验行为。
"""
import hashlib
import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from app import config
from app import platforms as platform_registry
from app.core import plugin_tag
from app.core.spec_meta import read_spec_meta
from app.core.version import is_semver
from app.platforms import installed
from app.platforms._registry import reset_cache

_REPO = Path(__file__).resolve().parent.parent
_ZEN_DIR = _REPO / "app" / "platforms" / "zen"


def _zen_overlay_zip(version: str, label: str = "OpenCode Zen (patched)") -> bytes:
    """以仓库里的 zen 包为底，改 version / label 生成一个独立更新包 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(_ZEN_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(_ZEN_DIR).as_posix()
            data = path.read_bytes()
            if rel == "spec.py":
                text = data.decode("utf-8")
                text = text.replace('version="1.0.0"', f'version="{version}"', 1)
                if label:
                    text = text.replace('label="OpenCode Zen"',
                                        f'label="{label}"', 1)
                data = text.encode("utf-8")
            zf.writestr(f"zen/{rel}", data)
    return buf.getvalue()


def _raw_release(pkg: str, version: str, asset: bytes) -> dict:
    tag = f"plugin-{pkg}-v{version}"
    name = plugin_tag.asset_name(pkg, version)
    return {
        "tag_name": tag,
        "name": tag,
        "draft": False,
        "prerelease": True,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "published_at": "2026-12-26T00:00:00Z",
        "body": f"{pkg} v{version}",
        "assets": [{
            "name": name,
            "browser_download_url":
                f"https://github.com/o/r/releases/download/{tag}/{name}",
            "size": len(asset),
            "digest": "sha256:" + hashlib.sha256(asset).hexdigest(),
        }],
    }


@pytest.fixture
def plugin_env(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "EXT_PLUGINS_DIR", plugins)
    monkeypatch.setattr(config, "PLUGIN_PACKAGES_DIR", tmp_path / "plugin_packages")
    monkeypatch.setattr(
        config, "PLUGIN_RELEASES_URL",
        "https://api.github.com/repos/o/r/releases?per_page=100")
    monkeypatch.setattr(config, "PLUGIN_UPDATE_CHECK_TTL", 600)
    from app.plugin_market import releases
    releases.clear_cache()
    installed.save_installed([])
    reset_cache()
    yield tmp_path
    releases.clear_cache()
    reset_cache()
    # 强制按恢复后的配置重载一次，清掉可能从临时覆盖包加载的模块
    platform_registry.available("opencode-zen")
    for m in [m for m in sys.modules
              if m == "plugins" or m.startswith("plugins.")]:
        sys.modules.pop(m, None)
    for p in [p for p in list(sys.path) if str(tmp_path) in p]:
        sys.path.remove(p)


def test_all_builtin_platforms_declare_semver_version():
    packages = platform_registry._registry._BUILTIN_PACKAGES
    for pkg in packages:
        specs = read_spec_meta(_REPO / "app" / "platforms" / pkg / "spec.py")
        assert specs, pkg
        for spec in specs:
            assert spec["key"], pkg
            assert is_semver(spec["version"]), (pkg, spec)
    reset_cache()
    p = platform_registry.available("zcode")
    assert p is not None and is_semver(p.spec.version)
    assert p.package == "zcode" and p.overlaid is False
    assert p.bundled_version == p.spec.version


def test_plugin_tag_and_release_parsing():
    assert plugin_tag.parse_tag("plugin-zcode-v1.0.1") == ("zcode", "1.0.1")
    assert plugin_tag.parse_tag("plugin-workbuddy_intl-v1.2.0-beta.1") == (
        "workbuddy_intl", "1.2.0-beta.1")
    assert plugin_tag.parse_tag("v1.8.0") is None
    assert plugin_tag.parse_tag("plugin-zcode-1.0.1") is None
    assert plugin_tag.asset_name("zen", "1.0.1") == "plugin-zen-1.0.1.zip"

    from app.plugin_market import releases
    asset = b"zipbytes"
    data = [
        _raw_release("zen", "1.0.1", asset),
        _raw_release("zen", "1.0.4", asset),
        _raw_release("zen", "1.0.2", asset),
        {"tag_name": "v1.7.3", "draft": False, "assets": []},
        {"tag_name": "plugin-zcode-v1.0.0", "draft": True, "assets": []},
    ]
    latest = releases.parse_releases(data)
    assert set(latest) == {"zen"}
    assert latest["zen"]["version"] == "1.0.4"
    assert latest["zen"]["asset"]["name"] == "plugin-zen-1.0.4.zip"
    with pytest.raises(releases.ReleaseError):
        releases.parse_releases({})


def test_check_updates_marks_update_available(plugin_env, monkeypatch):
    from app.plugin_market import releases, service
    installed.save_installed(["opencode-zen", "zcode"])
    reset_cache()
    asset = _zen_overlay_zip("1.0.1")
    monkeypatch.setattr(releases, "_api_get",
                        lambda url: [_raw_release("zen", "1.0.1", asset)])

    payload = service.check_updates(force=True)
    assert payload["updates"]["error"] == ""
    assert payload["updates"]["count"] == 1
    assert payload["updates"]["checkedAt"] > 0
    by_key = {e["name"]: e for e in payload["entries"]}
    zen = by_key["opencode-zen"]
    assert zen["version"] == "1.0.0"
    assert zen["latestVersion"] == "1.0.1"
    assert zen["updateAvailable"] is True
    assert zen["package"] == "zen"
    assert by_key["zcode"]["updateAvailable"] is False


def test_check_updates_failure_keeps_catalog_and_reports_error(plugin_env, monkeypatch):
    from app.plugin_market import releases, service
    installed.save_installed(["opencode-zen"])
    reset_cache()

    def boom(_url):
        raise releases.ReleaseError("无法连接插件发行服务（GitHub）")

    monkeypatch.setattr(releases, "_api_get", boom)
    payload = service.check_updates(force=True)
    assert payload["updates"]["error"].startswith("无法连接插件发行服务")
    assert payload["updates"]["count"] == 0
    assert any(e["name"] == "opencode-zen" for e in payload["entries"])


def test_overlay_install_validation(plugin_env):
    from app.platforms import overlays
    # 合法包：1.0.1 > 主体随附 1.0.0
    meta = overlays.install("zen", _zen_overlay_zip("1.0.1"),
                            expected_version="1.0.1",
                            source={"kind": "unit"})
    assert meta["version"] == "1.0.1"
    assert meta["keys"] == ["opencode-zen"]
    # 同版本 / 降级 / 与声明不一致 / 包名不符 全部拒绝
    with pytest.raises(overlays.OverlayError, match="不高于"):
        overlays.install("zen", _zen_overlay_zip("1.0.1"))
    with pytest.raises(overlays.OverlayError, match="不一致"):
        overlays.install("zen", _zen_overlay_zip("1.0.2"),
                         expected_version="1.0.3")
    with pytest.raises(overlays.OverlayError, match="顶层目录名"):
        overlays.install("loomy", _zen_overlay_zip("1.0.2"))
    # 第一次安装 1.0.1 后，1.0.1 再装拒绝、1.0.2 可升
    meta2 = overlays.install("zen", _zen_overlay_zip("1.0.2"))
    assert meta2["version"] == "1.0.2"
    assert overlays.remove("zen") is True
    assert overlays.remove("zen") is False


def test_overlay_effective_only_when_newer_and_retires(plugin_env):
    from app.platforms import overlays
    overlays.install("zen", _zen_overlay_zip("1.0.2"))
    reset_cache()
    p = platform_registry.available("opencode-zen")
    assert p.spec.version == "1.0.2"
    assert p.label == "OpenCode Zen (patched)"
    assert p.overlaid is True and p.bundled_version == "1.0.0"
    assert "plugin_packages" in str(sys.modules["app.platforms.zen.spec"].__file__)

    # 主体升级追平（随附 1.0.2 >= 覆盖包 1.0.2）→ 覆盖包退场、不再生效
    reset_cache()
    active = overlays.resolve_active({"zen": "1.0.2"})
    assert active == {}
    assert overlays.get_meta("zen") is None
    assert (plugin_env / "plugin_packages" / "_superseded").is_dir()
    platform_registry.available("opencode-zen")
    p = platform_registry.available("opencode-zen")
    assert p.spec.version == "1.0.0" and p.overlaid is False


def test_broken_overlay_falls_back_to_bundled(plugin_env):
    from app.core.jsonfile import read_json, write_json
    from app.platforms import overlays
    overlays.install("zen", _zen_overlay_zip("1.0.1"))
    # 篡改状态里的版本，使覆盖包声明与索引不一致 → 加载时应回退内置并摘除覆盖包
    state_path = plugin_env / "plugin_packages" / "state.json"
    state = read_json(state_path, {})
    state["zen"]["version"] = "9.9.9"
    write_json(state_path, state)
    reset_cache()
    p = platform_registry.available("opencode-zen")
    assert p.spec.version == "1.0.0"
    assert p.overlaid is False
    assert overlays.get_meta("zen") is None


def test_service_update_and_revert_builtin_plugin(plugin_env, monkeypatch):
    from app.plugin_market import releases, service
    from app.services.proxy import entry_sync
    installed.save_installed(["opencode-zen"])
    reset_cache()
    monkeypatch.setattr(entry_sync, "platform_installed", lambda key: None)

    zip_bytes = _zen_overlay_zip("1.0.1")
    monkeypatch.setattr(releases, "_api_get",
                        lambda url: [_raw_release("zen", "1.0.1", zip_bytes)])
    from app.core import download
    monkeypatch.setattr(download, "download",
                        lambda *a, **kw: zip_bytes)

    checked = service.check_updates(force=True)
    assert checked["updates"]["count"] == 1
    result = service.update_plugin("native:opencode-zen")
    assert result["ok"] is True and result["updated"] is True
    assert result["version"] == "1.0.1"
    assert result["previousVersion"] == "1.0.0"

    after = service.catalog()
    entry = next(e for e in after["entries"] if e["name"] == "opencode-zen")
    assert entry["version"] == "1.0.1"
    assert entry["overlaid"] is True and entry["bundledVersion"] == "1.0.0"
    assert entry["installedVersion"] == "1.0.1"
    assert entry["updateAvailable"] is False
    assert platform_registry.available("opencode-zen").label == "OpenCode Zen (patched)"

    # 已是最新时 update 不重复下载/安装
    again = service.update_plugin("native:opencode-zen")
    assert again["updated"] is False

    reverted = service.revert_plugin("native:opencode-zen")
    assert reverted["reverted"] is True
    entry = next(e for e in service.catalog()["entries"] if e["name"] == "opencode-zen")
    assert entry["version"] == "1.0.0"
    assert entry["overlaid"] is False
    with pytest.raises(Exception, match="没有生效的独立更新包"):
        service.revert_plugin("native:opencode-zen")


def test_external_zip_plugin_cannot_auto_update(plugin_env, monkeypatch):
    from app.platforms import ext_install
    from app.plugin_market import service
    from app.plugin_market.errors import MarketError
    from app.services.proxy import entry_sync
    spec = (
        'from app.platforms._registry import PlatformSpec\n'
        'SPEC = PlatformSpec(key="demoext", label="Demo", version="1.0.0",\n'
        '                    client_class="plugins.demoext.client:C",\n'
        '                    credit_parser="plugins.demoext.client:p")\n'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demoext/spec.py", spec)
    ext_install.install_from_zip(buf.getvalue(),
                                 source={"kind": "zip", "filename": "demo.zip"})
    installed.save_installed(["demoext"])
    reset_cache()
    monkeypatch.setattr(entry_sync, "platform_installed", lambda key: None)
    entry = service._find_entry("native:demoext")
    assert entry.external is True
    assert entry.origin and entry.origin["kind"] == "zip"
    with pytest.raises(MarketError, match="无法自动更新"):
        service.update_plugin("native:demoext")


def test_plugin_release_script_check_and_pack(tmp_path):
    script = _REPO / "scripts" / "plugin_release.py"
    ok = subprocess.run(
        [sys.executable, str(script), "check", "plugin-zen-v1.0.0"],
        cwd=_REPO, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert "OK: zen v1.0.0" in ok.stdout

    bad = subprocess.run(
        [sys.executable, str(script), "check", "plugin-zen-v9.9.9"],
        cwd=_REPO, capture_output=True, text=True)
    assert bad.returncode == 2
    assert "不一致" in bad.stderr

    packed = subprocess.run(
        [sys.executable, str(script), "pack", "plugin-zen-v1.0.0",
         "--out", str(tmp_path)],
        cwd=_REPO, capture_output=True, text=True)
    assert packed.returncode == 0, packed.stderr
    target = tmp_path / "plugin-zen-1.0.0.zip"
    assert target.is_file()
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
    assert "zen/spec.py" in names
    assert all("__pycache__" not in n and not n.endswith(".pyc") for n in names)