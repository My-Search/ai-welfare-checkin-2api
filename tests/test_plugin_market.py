"""插件市场回归：目录归一化 / 完整性 / 解压安全 / 安装登记。

不联网：HTTP 探测用本机 http.server；Magpie 包用内存构造的 tar.gz。
Magpie sidecar 的端到端测试在 ``test_magpie_runtime.py``。
"""
import io
import json
import tarfile
import threading

import pytest

from app import config
from app.core import archive
from app.core.download import DownloadError
from app.plugin_market import installer, model, sources, store
from app.plugin_runtime.magpie import registry as magpie_registry
from app.plugin_market.errors import MarketError


# ---------------------------------------------------------------------------
# sidecar 启动钩子（控制面共用）
# ---------------------------------------------------------------------------
def test_sidecar_startup_runs_ready_hook_only_when_installed():
    """应用启动只在「自启 + 有已启用插件」时拉起运行时；就绪回调必达。

    这个回调是插件「能力位来自运行时握手」的挂点：启动前平台清单已登记，
    宿主就绪后必须再对齐一次，否则 checkin/claims 会一直是装配前的旧值。
    """
    from app.plugin_runtime.sidecar import Sidecar

    calls: list[str] = []

    class Probe(Sidecar):
        name = "Probe"
        enabled = True

        def autostart(self) -> bool:
            return self.enabled

        def host_config(self) -> dict:
            return {"plugins": [{"id": "p"}] if self.enabled else []}

        def ensure_started(self) -> dict:
            calls.append("start")
            return {"running": True}

    probe = Probe()
    probe.ensure_started_if_installed(
        background=False, on_ready=lambda: calls.append("ready"))
    assert calls == ["start", "ready"]

    calls.clear()
    probe.enabled = False
    probe.ensure_started_if_installed(
        background=False, on_ready=lambda: calls.append("ready"))
    assert calls == []


def test_sidecar_startup_ready_hook_runs_even_if_start_raises():
    """运行时起不来时也必须回调：否则平台能力位会永远停在启动前的旧值。"""
    from app.plugin_runtime.sidecar import Sidecar

    calls: list[str] = []

    class Probe(Sidecar):
        def autostart(self) -> bool:
            return True

        def host_config(self) -> dict:
            return {"plugins": [{"id": "p"}]}

        def ensure_started(self) -> dict:
            raise RuntimeError("node missing")

    Probe().ensure_started_if_installed(
        background=False, on_ready=lambda: calls.append("ready"))
    assert calls == ["ready"]


# ---------------------------------------------------------------------------
# 目录归一化
# ---------------------------------------------------------------------------
def test_parse_magpie_separates_provider_and_unsupported():
    dist = {
        "version": 1,
        "packages": {
            "@magpie-community/opencode-zcode-auth": {
                "latest": "0.1.80",
                "readme": "browser sign-in, chat, daily check-in, quota windows",
                "versions": {
                    "0.1.80": {
                        "file": "tgz/opencode-zcode-auth-0.1.80.tgz",
                        "integrity": "sha512-abc",
                        "manifest": {
                            "name": "@magpie-community/opencode-zcode-auth",
                            "version": "0.1.80",
                            "description": "ZCode provider",
                            "repository": {"url": "git+https://github.com/magpie-community/plugins.git"},
                        },
                    },
                },
            },
            "@magpie-community/page-usage-tree": {
                "latest": "0.1.7",
                "versions": {
                    "0.1.7": {
                        "file": "tgz/page-usage-tree-0.1.7.tgz",
                        "integrity": "sha512-def",
                        "manifest": {"name": "@magpie-community/page-usage-tree",
                                     "version": "0.1.7"},
                    },
                },
            },
        },
    }
    registry = {
        "version": 1,
        "plugins": [
            {"package": "@magpie-community/opencode-zcode-auth", "name": "ZCode",
             "providers": ["zcode"], "community": True,
             "summary": {"zh": "接入 Z.ai / 智谱 GLM Coding Plan"}},
        ],
    }
    entries = {e.id: e for e in sources.parse_magpie(dist, registry)}
    zcode = entries["magpie:@magpie-community/opencode-zcode-auth"]
    assert zcode.title == "ZCode"
    assert zcode.providers == ["zcode"]
    assert zcode.compatibility == model.COMPAT_PARTIAL
    assert zcode.installable is True
    assert "auth" in zcode.capabilities and "chat" in zcode.capabilities
    assert "browser" in zcode.permissions
    assert zcode.repository == "https://github.com/magpie-community/plugins"

    page = entries["magpie:@magpie-community/page-usage-tree"]
    assert page.compatibility == model.COMPAT_UNSUPPORTED
    assert page.installable is False
    assert "不是 provider 插件" in page.compatibility_note


def test_public_entry_hides_source_ref():
    entry = model.MarketEntry(id="magpie:x", name="x", title="X",
                              source="magpie", runtime=model.RUNTIME_MAGPIE,
                              source_ref={"integrity": "sha512-secret"})
    payload = entry.public()
    assert "source_ref" not in payload
    assert "sourceRef" not in payload


def test_icon_names_resolve_to_bundled_assets():
    """Magpie 注册表的图标名 → 站内图片；单色图标落在 mono/ 供前端 mask 上色。"""
    from app.plugin_market.icons import resolve_icon

    assert resolve_icon("trae") == "/static/logos/trae.svg"
    assert resolve_icon("minimax-color") == "/static/logos/minimax.svg"
    assert resolve_icon("deepseek-color") == "/static/plugin-icons/deepseek-color.svg"
    assert resolve_icon("kimi") == "/static/plugin-icons/mono/kimi.svg"
    # 已有 URL / data URI 原样保留；未知图标名回退空串，由前端画通用字形。
    assert resolve_icon("https://x.test/a.png") == "https://x.test/a.png"
    assert resolve_icon("../evil.svg") == ""
    assert resolve_icon("deveco-color") == "/static/logos/deveco.svg"
    assert resolve_icon("totally-unknown-icon-name") == ""

    entry = model.MarketEntry(id="magpie:x", name="x", title="X",
                              source="magpie", runtime=model.RUNTIME_MAGPIE,
                              icon="trae")
    assert entry.public()["icon"] == "/static/logos/trae.svg"


# ---------------------------------------------------------------------------
# 完整性 / 解压
# ---------------------------------------------------------------------------
def make_pkg(version="1.0.0", files=None) -> bytes:
    files = files or {}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        manifest = json.dumps({"name": "fixture-plugin", "version": version,
                               "type": "module", "main": "./index.mjs"}).encode()
        for name, data in {"package/package.json": manifest,
                           "package/index.mjs": b"export function F(){}\n",
                           **files}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def market_env(tmp_path, monkeypatch):
    root = tmp_path / "market"
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root)
    return root


def test_integrity_roundtrip():
    data = b"hello"
    integrity = archive.sha512_integrity(data)
    archive.verify_sha512(data, integrity)
    with pytest.raises(archive.ArchiveError, match="完整性"):
        archive.verify_sha512(data + b"x", integrity)


def test_download_url_host_allowlist():
    assert installer._check_url(
        "https://raw.githubusercontent.com/x/y.tgz").startswith("https://")
    with pytest.raises(DownloadError, match="受信域名"):
        installer._check_url("https://cdn.agent2api.dev/a/b.tgz")
    with pytest.raises(DownloadError, match="受信域名"):
        installer._check_url("https://127.0.0.1:8765/evil.tgz")
    with pytest.raises(DownloadError, match="https"):
        installer._check_url("http://raw.githubusercontent.com/x/y.tgz")


def test_tar_slip_rejected(market_env):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"boom"
        info = tarfile.TarInfo("../evil.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(archive.ArchiveError, match="路径穿越"):
        archive.extract_tar_gz(buf.getvalue(), market_env / "staging")


def test_symlink_rejected(market_env):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("package/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(archive.ArchiveError, match="符号链接"):
        archive.extract_tar_gz(buf.getvalue(), market_env / "staging")


def test_install_magpie_from_bytes(market_env, monkeypatch):
    data = make_pkg("1.0.0")
    integrity = archive.sha512_integrity(data)
    entry = model.MarketEntry(
        id="magpie:fixture-plugin", name="fixture-plugin", title="Fixture",
        version="1.0.0", source="magpie", runtime=model.RUNTIME_MAGPIE,
        providers=["fixture"], capabilities=["auth", "models"],
        permissions=["network"], compatibility=model.COMPAT_PARTIAL,
        installable=True,
        source_ref={"kind": "magpie", "package": "fixture-plugin",
                    "version": "1.0.0", "file": "tgz/x.tgz",
                    "integrity": integrity},
    )
    monkeypatch.setattr(installer, "_download", lambda url: data)
    record = installer.install(entry)
    assert record["version"] == "1.0.0"
    assert record["integrityVerified"] is True
    assert record["enabled"] is True
    assert record["providers"] == ["fixture"]
    installed = magpie_registry.get_installed("magpie:fixture-plugin")
    assert installed["version"] == "1.0.0"
    path = market_env / installed["path"]
    assert (path / "package.json").is_file()
    assert (path / "index.mjs").is_file()

    # 同 id 升级：目录整体替换、登记版本更新；停用状态不能被更新悄悄改回启用
    installer.set_enabled("magpie:fixture-plugin", False)
    data2 = make_pkg("1.1.0")
    entry.version = "1.1.0"
    entry.source_ref["version"] = "1.1.0"
    entry.source_ref["integrity"] = archive.sha512_integrity(data2)
    monkeypatch.setattr(installer, "_download", lambda url: data2)
    record2 = installer.install(entry)
    assert record2["version"] == "1.1.0"
    assert record2["enabled"] is False
    assert magpie_registry.get_installed("magpie:fixture-plugin")["version"] == "1.1.0"


def test_install_bad_integrity(market_env, monkeypatch):
    data = make_pkg("1.0.0")
    entry = model.MarketEntry(
        id="magpie:fixture-plugin", name="fixture-plugin", title="Fixture",
        version="1.0.0", source="magpie", runtime=model.RUNTIME_MAGPIE,
        providers=["fixture"], compatibility=model.COMPAT_PARTIAL,
        installable=True,
        source_ref={"kind": "magpie", "package": "fixture-plugin",
                    "file": "tgz/x.tgz", "integrity": "sha512-nope"},
    )
    monkeypatch.setattr(installer, "_download", lambda url: data)
    with pytest.raises(archive.ArchiveError, match="完整性"):
        installer.install(entry)
    assert magpie_registry.get_installed("magpie:fixture-plugin") is None


def test_package_identity_mismatch(market_env, monkeypatch):
    data = make_pkg("1.0.0")
    entry = model.MarketEntry(
        id="magpie:other", name="other", title="Other",
        version="1.0.0", source="magpie", runtime=model.RUNTIME_MAGPIE,
        providers=["x"], compatibility=model.COMPAT_PARTIAL, installable=True,
        source_ref={"kind": "magpie", "package": "other", "file": "tgz/x.tgz",
                    "integrity": archive.sha512_integrity(data)},
    )
    monkeypatch.setattr(installer, "_download", lambda url: data)
    with pytest.raises(MarketError, match="包身份不一致"):
        installer.install(entry)


def test_registry_map_accepts_both_shapes():
    from app.plugin_market import sources

    listed = sources._registry_map({"plugins": [{"package": "a", "name": "A"}]})
    assert listed["a"]["name"] == "A"
    keyed = sources._registry_map({"packages": {"b": {"name": "B"}}})
    assert keyed["b"]["name"] == "B"
    assert sources._registry_map(None) == {}


def test_npm_only_provider_entries_use_npm_versions():
    """只在 npm 发布、没进分发索引的提供商包：从 npm 元数据取版本与完整性。"""
    from app.plugin_market import sources

    dist = {"version": 1, "packages": {}}
    registry = {"version": 1, "plugins": [
        {"package": "@scope/npm-only", "name": "NpmOnly",
         "providers": ["npm-only"], "summary": {"zh": "只发在 npm"}},
    ]}
    npm = {"@scope/npm-only": {
        "dist-tags": {"latest": "2.1.0"},
        "versions": {
            "2.1.0": {"dist": {"tarball":
                               "https://registry.npmjs.org/@scope/npm-only/-/npm-only-2.1.0.tgz",
                               "integrity": "sha512-real"}},
            "2.0.0": {"dist": {"tarball": "https://registry.npmjs.org/x.tgz",
                               "integrity": "sha512-old"}},
        },
    }}
    entries = {e.id: e for e in sources.parse_magpie(dist, registry, npm)}
    entry = entries["magpie:@scope/npm-only"]
    assert entry.version == "2.1.0"
    assert entry.title == "NpmOnly"
    assert entry.providers == ["npm-only"]
    assert entry.source_ref["kind"] == "npm"
    assert entry.source_ref["integrity"] == "sha512-real"
    assert entry.installable is True

    # npm 元数据缺失：条目仍在（能看见），但标不可安装而不是假装能装
    bare = {e.id: e for e in sources.parse_magpie(dist, registry, {})}
    assert bare["magpie:@scope/npm-only"].installable is False
    assert "暂不可安装" in bare["magpie:@scope/npm-only"].compatibility_note
