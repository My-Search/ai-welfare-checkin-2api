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
from app.plugin_runtime.wasm.runtime import runtime as wasm_runtime


def _make_pack(root: Path, plugin_id: str, provider: str) -> Path:
    """造一个最小的可用 wasm 包目录（``pack.json`` + ``wasm.json`` + 入口）。"""
    pack_dir = root / plugin_id / "1.0.0"
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "pack.json").write_text(json.dumps({
        "id": plugin_id, "name": plugin_id, "version": "1.0.0",
        "entry": {"wasm32-unknown-unknown": f"{provider}.wasm"},
        "providers": [{"id": provider, "label": provider}],
    }), encoding="utf-8")
    (pack_dir / "wasm.json").write_text(
        json.dumps({"abi": 1, "origins": ["https://example.com"]}),
        encoding="utf-8")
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
    """``account_origin`` 必须与 ``http.account-origin.v1`` 能力同时声明。"""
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
    assert wasm_runtime.read_pack(pack_dir)["accountOrigin"] is None

    spec["requires"] = ["http.account-origin.v1"]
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