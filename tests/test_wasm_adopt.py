"""首次采纳本机 wasm 插件库：空登记表会拒绝启动的根因回归。

现象是「总是无法启动」：自研宿主只执行**我们数据卷里**的 wasm 包，而新装
一份本系统时数据卷是空的，`start()` 就按设计报「没有已启用的 wasm 插件」。
根因处理是首次启动把本机 Agent2API 的官方插件库（纯文件复制）采纳进来。
"""
import json
from pathlib import Path

import pytest

from app import config
from app.plugin_runtime.wasm import registry as wasm_registry
from app.plugin_runtime.wasm.runtime import PluginPackError
from app.plugin_runtime.wasm.runtime import runtime as wasm_runtime


def _make_pack(root: Path, plugin_id: str, provider: str) -> Path:
    """造一个最小的**合法** wasm 包目录（``pack.json`` + ``wasm.json`` + 入口）。

    字段按官方清单的最小要求给：协议版本 1、唯一入口、唯一提供商、abi 1、
    资源声明在允许范围内。少了这些会被清单校验拒绝，测的就不是采纳逻辑了。
    """
    pack_dir = root / plugin_id / "1.0.0"
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "pack.json").write_text(json.dumps({
        "id": plugin_id, "name": plugin_id, "version": "1.0.0", "protocol": 1,
        "entry": {"wasm32-unknown-unknown": f"{provider}.wasm"},
        "providers": [{"id": provider, "label": provider}],
    }), encoding="utf-8")
    (pack_dir / "wasm.json").write_text(json.dumps({
        "abi": 1, "requires": [], "origins": ["https://example.com"],
        "memory_mib": 64, "concurrency": 8,
    }), encoding="utf-8")
    (pack_dir / f"{provider}.wasm").write_bytes(b"\0asm\1\0\0\0")
    return pack_dir


@pytest.fixture
def wasm_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    monkeypatch.setattr(config, "WASM_LOCAL_PLUGIN_DIR", tmp_path / "local")
    wasm_runtime.reset_for_tests()
    try:
        yield tmp_path
    finally:
        wasm_runtime.reset_for_tests()


def test_discover_skips_staging_dirs(wasm_env):
    """官方桌面端的 ``.staging`` 是解包中间态，不能被当成可安装的包。"""
    local = wasm_env / "local"
    _make_pack(local, "agent2api-wasm-a", "a")
    _make_pack(local / ".staging", "agent2api-wasm-a", "a")

    packs = wasm_runtime.discover_packages(local)
    assert [p["id"] for p in packs] == ["agent2api-wasm-a"]
    assert ".staging" not in packs[0]["directory"]


def test_adopt_once_then_no_revive_after_uninstall(wasm_env):
    local = wasm_env / "local"
    _make_pack(local, "agent2api-wasm-a", "a")
    _make_pack(local, "agent2api-wasm-b", "b")

    result = wasm_runtime.adopt_local_library()
    assert sorted(result["added"]) == ["agent2api-wasm-a", "agent2api-wasm-b"]
    assert wasm_registry.load_registry()["localAdopted"] is True
    assert {r["provider"] for r in wasm_registry.list_installed()} == {"a", "b"}

    # 已采纳过 → 静默不动，不会重复计数
    assert wasm_runtime.adopt_local_library()["reason"] == "adopted"

    # 用户卸载后不会在下次启动时被「复活」
    for plugin_id in ("agent2api-wasm-a", "agent2api-wasm-b"):
        assert wasm_runtime.uninstall(plugin_id) is True
    assert wasm_runtime.adopt_local_library()["added"] == []
    assert wasm_registry.list_installed() == []


def test_adopt_without_source_keeps_ledger_unset(wasm_env):
    """没有源目录时不动账：用户之后装好官方插件，仍能被采纳。"""
    result = wasm_runtime.adopt_local_library()
    assert result["reason"] == "missing"
    assert wasm_registry.load_registry().get("localAdopted") is not True


def test_account_origin_requires_declared_capability(wasm_env):
    """``account_origin`` 与 ``http.account-origin.v1`` 必须成对出现。

    只有声明、没有能力 → 清单无效（拒绝安装）；两者都有 → 来源声明送到宿主。
    少一边就说明包的清单本身不自洽，装进来只会得到一个发不出请求的插件。
    """
    pack_dir = _make_pack(wasm_env / "local", "agent2api-wasm-a", "a")
    spec_path = pack_dir / "wasm.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    origin = {
        "secret_field": "baseUrl",
        "base_path": "/v2",
        "host_suffix": ".officeace.cn-southwest-2.huaweicloud-agentarts.com",
        "routes": [{"method": "GET", "path": "/v1/subscription"}],
    }
    spec["account_origin"] = origin
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(PluginPackError,
                       match="必须与 wasm.json 的 account_origin 声明同时出现"):
        wasm_runtime.read_pack(pack_dir)

    # 能力声明要连同依赖一起给（依赖表见 capabilities.json）
    spec["requires"] = ["http.v1", "accounts.cas.v1", "http.account-origin.v1"]
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    assert wasm_runtime.read_pack(pack_dir)["accountOrigin"] == origin


def test_adopt_force_fills_missing_packs(wasm_env):
    """「导入本机官方插件」按钮语义：忽略记账，补装新增的包。"""
    local = wasm_env / "local"
    _make_pack(local, "agent2api-wasm-a", "a")
    assert wasm_runtime.adopt_local_library()["added"] == ["agent2api-wasm-a"]

    _make_pack(local, "agent2api-wasm-c", "c")
    forced = wasm_runtime.adopt_local_library(force=True)
    assert forced["added"] == ["agent2api-wasm-c"]
    assert forced["skipped"] == ["agent2api-wasm-a"]
    assert {r["provider"] for r in wasm_registry.list_installed()} == {"a", "c"}


def test_adopt_reports_kinds_it_does_not_run(wasm_env):
    """采集 / 定时任务 / 旧版原生插件不静默跳过：逐个说出「这是哪类、为什么不装」。

    这三种包和提供商包在官方目录里并列，也都叫 wasm32；若静默忽略，用户只会
    看到「导入了 1 个」而不知道另外几个为什么没出现。
    """
    local = wasm_env / "local"
    _make_pack(local, "agent2api-wasm-a", "a")

    collector = local / "agent2api-wasm-collector" / "1.0.0"
    collector.mkdir(parents=True)
    (collector / "pack.json").write_text(json.dumps({
        "id": "agent2api-wasm-collector", "name": "采集", "version": "1.0.0",
        "protocol": 1, "category": "local_collector",
        "entry": {"wasm32-unknown-unknown": "c.wasm"},
        "providers": [{"id": "c", "label": "c"}],
    }), encoding="utf-8")
    (collector / "c.wasm").write_bytes(b"\0asm\1\0\0\0")

    native = local / "agent2api-wasm-native" / "1.0.0"
    native.mkdir(parents=True)
    (native / "pack.json").write_text(json.dumps({
        "id": "agent2api-wasm-native", "name": "旧版", "version": "1.0.0",
        "protocol": 1,
        "entry": {"x86_64-pc-windows-msvc": "n.exe"},
        "providers": [{"id": "n", "label": "n"}],
    }), encoding="utf-8")
    (native / "n.exe").write_bytes(b"MZ")

    result = wasm_runtime.adopt_local_library()
    assert result["added"] == ["agent2api-wasm-a"]
    assert result["failed"] == []
    reasons = {row["id"]: row["reason"] for row in result["unsupported"]}
    assert "本机采集插件" in reasons["agent2api-wasm-collector"]
    assert "原生" in reasons["agent2api-wasm-native"]
    # 不执行的包一个都没被登记
    assert {r["provider"] for r in wasm_registry.list_installed()} == {"a"}


def test_adopt_picks_highest_version_numerically(wasm_env):
    """同插件多版本时按版本号比，不按目录名字典序（0.1.10 比 0.1.9 新）。"""
    local = wasm_env / "local"
    plugin = local / "agent2api-wasm-a"
    for version in ("0.1.9", "0.1.10"):
        pack_dir = plugin / version
        pack_dir.mkdir(parents=True)
        (pack_dir / "pack.json").write_text(json.dumps({
            "id": "agent2api-wasm-a", "name": "A", "version": version,
            "protocol": 1,
            "entry": {"wasm32-unknown-unknown": "a.wasm"},
            "providers": [{"id": "a", "label": "a"}],
        }), encoding="utf-8")
        (pack_dir / "wasm.json").write_text(json.dumps({
            "abi": 1, "requires": [], "origins": [],
            "memory_mib": 64, "concurrency": 8,
        }), encoding="utf-8")
        (pack_dir / "a.wasm").write_bytes(b"\0asm\1\0\0\0")

    assert wasm_runtime.adopt_local_library()["added"] == ["agent2api-wasm-a"]
    assert wasm_registry.get_installed("agent2api-wasm-a")["version"] == "0.1.10"