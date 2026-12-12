"""插件市场回归：目录归一化 / 完整性 / 解压安全 / 安装登记 / Agent2Providers。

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

    这个回调是 WASM「能力位来自运行时握手」的挂点：启动前平台清单已登记，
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
    assert resolve_icon("deveco-color") == ""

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
    assert installer._check_url(
        "https://cdn.agent2api.dev/a/b.tgz").startswith("https://")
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


# ---------------------------------------------------------------------------
# Agent2Providers 官方商店 → 自研 WASM 宿主
# ---------------------------------------------------------------------------
_A2P_CATALOG = {
    "schema": 1,
    "plugins": [
        {
            "id": "agent2api-wasm-zcode",
            "name": "ZCode 国内版",
            "description": "提供国内版编码套餐对话与模型目录，支持网页登录、用量查询和领取。",
            "category": "agent",
            "repository": "Agent2Builder/agent2api-providers-releases",
            "homepage": "https://github.com/ProvidersPlugin/Agent2Providers",
            "icon": "/plugin-assets/agent2api-wasm-zcode.png",
            "enabled": True,
            "downloads": 2089,
            "releases": [{
                "tag_name": "wasm-zcode-v0.1.4",
                "prerelease": False,
                "draft": False,
                "body": "## 核心更新\n1. 新增凭据导入。",
                "published_at": "2026-12-06T07:31:33Z",
                "assets": [
                    {"name": "agent2api-wasm-zcode-0.1.4-wasm32-unknown-unknown.zip",
                     "browser_download_url": "https://agent2api.dev/dl/zcode-wasm32.zip"},
                    {"name": "agent2api-wasm-zcode-0.1.4-wasm32-unknown-unknown.zip.sha256",
                     "browser_download_url": "https://cdn.agent2api.dev/dl/zcode.zip.sha256"},
                ],
            }],
        },
        {
            # 原生多平台二进制：我们宿主只能跑 wasm，必须如实标不可安装
            "id": "agent2api-web-providers",
            "name": "网页提供商",
            "description": "为 Agent2API 扩展网页提供商。",
            "category": "web",
            "enabled": True,
            "releases": [{
                "tag_name": "web-providers-v3.4.3",
                "assets": [{
                    "name": "agent2api-web-providers-3.4.3-x86_64-pc-windows-msvc.zip",
                    "browser_download_url": "https://agent2api.dev/dl/web.exe.zip",
                }],
            }],
        },
        {
            # 定时任务包：没有 wasm 入口
            "id": "agent2api-task-ai-status-watch",
            "name": "AI 状态监控",
            "category": "scheduled_task",
            "enabled": True,
            "releases": [{
                "tag_name": "task-ai-status-watch-v1.0.0",
                "assets": [{"name": "x.zip",
                            "browser_download_url": "https://x/y.zip"}],
            }],
        },
        {
            # prerelease 只在没有正式版时才用；这里应被跳过
            "id": "agent2api-wasm-disabled",
            "name": "停用条目",
            "enabled": False,
            "releases": [{
                "tag_name": "wasm-disabled-v0.1.0",
                "assets": [{"name": "a-wasm32-unknown-unknown.zip",
                            "browser_download_url": "https://x/a.zip"}],
            }],
        },
    ],
}


def test_parse_agent2providers_catalog():
    """官方目录 → MarketEntry：只认 wasm32 包，其余如实标不可安装。"""
    from app.plugin_market import sources

    entries = {e.id: e for e in sources.parse_agent2providers(_A2P_CATALOG)}
    # enabled=False 的条目整个跳过
    assert "agent2api-wasm:agent2api-wasm-disabled" not in entries

    zcode = entries["agent2api-wasm:agent2api-wasm-zcode"]
    assert zcode.version == "0.1.4"           # 从 tag wasm-zcode-v0.1.4 取
    assert zcode.providers == ["zcode"]        # 去掉 agent2api-wasm- 前缀
    assert zcode.installable is True
    assert zcode.source == "agent2api-wasm"
    assert zcode.runtime == "wasm"
    assert zcode.publisher == "official"
    assert zcode.icon.startswith("https://agent2api.dev/")  # 相对图标补域名
    assert zcode.source_ref["asset"].endswith("zcode-wasm32.zip")
    assert zcode.source_ref["sha256"].endswith("zcode.zip.sha256")
    assert zcode.meta["downloads"] == 2089
    assert "核心更新" in zcode.meta["releaseNotes"]

    web = entries["agent2api-wasm:agent2api-web-providers"]
    assert web.installable is False            # 原生 exe 包
    assert "原生" in web.compatibility_note

    task = entries["agent2api-wasm:agent2api-task-ai-status-watch"]
    assert task.installable is False


def test_parse_agent2providers_prefers_stable_release():
    """有正式版时不用 prerelease；正式版全无才退回预发布。"""
    from app.plugin_market import sources

    payload = {"schema": 1, "plugins": [{
        "id": "agent2api-wasm-x", "name": "X", "enabled": True,
        "releases": [
            {"tag_name": "wasm-x-v2.0.0-beta.1", "prerelease": True,
             "assets": [{"name": "x-2-wasm32-unknown-unknown.zip",
                         "browser_download_url": "https://x/beta.zip"}]},
            {"tag_name": "wasm-x-v1.9.0", "prerelease": False,
             "assets": [{"name": "x-1.9-wasm32-unknown-unknown.zip",
                         "browser_download_url": "https://x/stable.zip"}]},
        ],
    }]}
    entry = sources.parse_agent2providers(payload)[0]
    assert entry.version == "1.9.0"
    assert entry.source_ref["asset"] == "https://x/stable.zip"


def test_install_wasm_entry_downloads_and_registers(monkeypatch, tmp_path):
    """市场安装 = 下载官方 zip → 落进我们自己的数据卷 → 映射成平台。

    这条测试锁死「不依赖本机 Agent2API」：只 mock HTTP 下载，不碰任何
    外部进程。
    """
    import io
    import zipfile
    from pathlib import Path

    from app import config, db
    from app.plugin_market import service, sources
    from app.plugin_runtime.wasm import registry as wasm_registry
    from app.plugin_runtime.wasm.runtime import runtime as wasm_runtime
    from app.platforms._registry import reset_cache

    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "pm")
    monkeypatch.setattr(config, "WASM_RUNTIME_PORT", 0)
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    db.reset_connections()
    db.init_db()
    wasm_runtime.reset_for_tests()

    # 造一个最小**合法** wasm 包（真正执行需要 node，这里只验证落盘与登记）：
    # 协议版本、唯一入口/提供商、abi 与资源声明都是清单校验的硬要求。
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pack.json", json.dumps({
            "id": "agent2api-wasm-fake", "name": "Fake", "version": "0.1.0",
            "protocol": 1,
            "providers": [{"id": "fake", "label": "Fake Provider"}],
            "entry": {"wasm32-unknown-unknown": "fake.wasm"},
        }))
        zf.writestr("wasm.json", json.dumps({
            "abi": 1, "requires": [], "origins": ["https://example.com"],
            "memory_mib": 64, "concurrency": 8}))
        zf.writestr("fake.wasm", b"\x00asm\x01\x00\x00\x00")
    payload = buf.getvalue()

    def fake_download(url, *, label="插件包", max_bytes=None):
        assert url == "https://agent2api.dev/dl/fake-wasm32.zip"
        return payload

    from app.plugin_market import security
    monkeypatch.setattr(security, "download_package", fake_download)
    # 宿主启动失败不影响安装结果（本地没 node 时也一样）
    monkeypatch.setattr(wasm_runtime, "reload", lambda: {"running": False})

    catalog = {"schema": 1, "plugins": [{
        "id": "agent2api-wasm-fake", "name": "Fake", "enabled": True,
        "description": "测试包",
        "icon": "/plugin-assets/fake.png",
        "releases": [{"tag_name": "wasm-fake-v0.1.0", "assets": [{
            "name": "agent2api-wasm-fake-0.1.0-wasm32-unknown-unknown.zip",
            "browser_download_url": "https://agent2api.dev/dl/fake-wasm32.zip",
        }]}],
    }]}
    entry = sources.parse_agent2providers(catalog)[0]
    monkeypatch.setattr(service, "_find_entry", lambda _id: entry)

    result = service.install("agent2api-wasm:agent2api-wasm-fake")
    assert result["ok"] is True
    assert result["installed"] is True
    assert result["providers"] == ["fake"]

    installed = wasm_registry.list_installed()
    assert [r["provider"] for r in installed] == ["fake"]
    assert Path(installed[0]["wasmPath"]).is_file()
    # 目录里的官方图标随记录落盘，运行环境/已安装列表无需再抓目录
    assert installed[0]["icon"] == "https://agent2api.dev/plugin-assets/fake.png"

    reset_cache()
    from app import platforms as registry
    p = registry.available("wasm-fake")
    assert p is not None
    assert p.spec.extra["pluginRuntime"] == "wasm"
    assert p.spec.extra["pluginId"] == "agent2api-wasm-fake"

    wasm_runtime.stop()


# ---------------------------------------------------------------------------
# 目录分类与兼容性实算
# ---------------------------------------------------------------------------
def _catalog_item(plugin_id, category, *, signed=True, tag="v1.0.0",
                  asset=None, enabled=True):
    return {
        "id": plugin_id, "name": plugin_id, "category": category,
        "enabled": enabled, "requireSigned": signed, "description": "d",
        "releases": [{
            "tag_name": f"{plugin_id}-{tag}", "prerelease": False,
            "published_at": "2026-12-01T00:00:00Z",
            "assets": asset if asset is not None else [{
                "name": f"{plugin_id}-wasm32-unknown-unknown.zip",
                "browser_download_url": f"https://agent2api.dev/dl/{plugin_id}.zip",
                "digest": "sha256:" + "a" * 64,
            }],
        }],
    }


def test_collector_and_task_entries_explain_themselves():
    """采集 / 定时任务插件不是「坏包」：如实标不支持并说清是哪一类。"""
    from app.plugin_market import sources

    payload = {"schema": 1, "plugins": [
        _catalog_item("agent2api-wasm-collector", "local_collector"),
        _catalog_item("agent2api-wasm-task", "scheduled_task"),
        _catalog_item("agent2api-wasm-theme", "theme"),
    ]}
    entries = {e.id: e for e in sources.parse_agent2providers(payload)}
    collector = entries["agent2api-wasm:agent2api-wasm-collector"]
    assert collector.installable is False
    assert collector.compatibility == model.COMPAT_UNSUPPORTED
    assert "本机采集插件" in collector.compatibility_note
    task = entries["agent2api-wasm:agent2api-wasm-task"]
    assert task.installable is False
    assert "定时任务脚本插件" in task.compatibility_note
    # 未知类别整条丢弃（官方同口径，不做猜测）
    assert "agent2api-wasm:agent2api-wasm-theme" not in entries


def test_compatibility_is_computed_from_declared_capabilities():
    """兼容性看插件声明的能力：全实现 = 完整，含未知能力 = 不兼容且不可装。"""
    from app.plugin_market import sources
    from app.plugin_runtime.wasm import capabilities

    full = [cap for cap in capabilities.official()
            if capabilities.capability_status(cap) == "full"]
    zcode_url = "https://agent2api.dev/dl/agent2api-wasm-zcode.zip"
    payload = {"schema": 1, "plugins": [
        _catalog_item("agent2api-wasm-zcode", "agent")]}

    entry = sources.parse_agent2providers(payload, {zcode_url: full})[0]
    assert entry.compatibility == model.COMPAT_FULL
    assert entry.installable is True
    assert entry.meta["capabilityAnalyzed"] is True
    assert entry.source_ref["requireSigned"] is True
    assert entry.source_ref["sha256"] == "a" * 64      # 目录自带摘要直接用

    unknown = sources.parse_agent2providers(
        payload, {zcode_url: full + ["future.capability.v1"]})[0]
    assert unknown.compatibility == model.COMPAT_UNSUPPORTED
    assert unknown.installable is False
    assert "不支持能力 future.capability.v1" in unknown.compatibility_note

    # 读不到清单：仍可装，但明确说「兼容性待分析」，不冒充完整支持
    missing = sources.parse_agent2providers(payload, {})[0]
    assert missing.compatibility == model.COMPAT_PARTIAL
    assert missing.installable is True
    assert "待分析" in missing.compatibility_note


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
