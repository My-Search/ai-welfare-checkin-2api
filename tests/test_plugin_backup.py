"""本地插件运行时平台（Magpie / WASM）的备份往返与目录去重。

这两类平台的凭证是运行时私有结构，9router 的 ``accessToken`` 槽位装不下它们：

- 若按 ``accessToken`` 分支导入，Magpie 凭证会被改写成 trae 形状、WASM 的
  ``wasm*`` 字段全丢；
- 正确规则是完整凭证走 ``wcCredentials``，由平台声明的备份钩子负责往返。

本文件锁死：导出带上 ``wcCredentials`` → 只用 ``providerConnections`` 也能
无损导入；动态平台不再伪装成 ``native:`` 目录项。
"""
import json

import pytest

from app import config, db


def _seed_plugins(root):
    from app.plugin_runtime.magpie import registry as magpie_registry
    from app.plugin_runtime.wasm import registry as wasm_registry

    magpie_registry.put_installed("magpie:@x/trae", {
        "id": "magpie:@x/trae", "name": "@x/trae", "title": "Trae",
        "version": "1.0.0", "runtime": "magpie", "source": "magpie",
        "providers": ["trae-cn"], "capabilities": ["auth", "models", "chat"],
        "enabled": True, "path": "magpie/plugins/x", "sourceRef": {},
    })
    wasm_registry.put_installed({
        "id": "agent2api-wasm-zcode", "provider": "zcode", "label": "ZCode",
        "version": "0.1.4", "enabled": True,
        "wasmPath": str(root / "z.wasm"), "origins": [],
    })


_SAMPLES = {
    "magpie-trae-cn": {
        "accessToken": "AT", "magpieProvider": "trae-cn", "magpieAccount": "s1",
        "magpieAuth": {"type": "oauth", "access": "AT"}, "magpieUid": "u1",
    },
    "wasm-zcode": {
        "accessToken": "AT2", "wasmProvider": "zcode", "wasmAccount": "w1",
        "wasmSecret": {"type": "oauth", "access": "AT2"},
    },
}


@pytest.fixture
def backup_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    db._local = type(db._local)()
    db.init_db()
    _seed_plugins(root)

    from app.platforms._registry import reset_cache
    reset_cache()
    try:
        yield root
    finally:
        reset_cache()


def _make_user() -> str:
    db.create_user("u1", "p", is_admin=1)
    return db.list_users()[0]["id"]


def _seed_accounts(uid: str) -> None:
    for platform, cred in _SAMPLES.items():
        db.create_account(uid, platform, platform, f"uid-{platform}",
                          cred, f"root:{platform}")


def test_plugin_runtime_backup_roundtrip(backup_env):
    """只用 providerConnections（丢掉 wcCheckin）也能无损还原插件凭证。"""
    from app.services import backup_service

    uid = _make_user()
    _seed_accounts(uid)

    backup = backup_service.export_backup(uid)
    conns = {c["provider"]: c for c in backup["providerConnections"]}
    for provider in _SAMPLES:
        assert conns[provider].get("wcCredentials"), (
            f"{provider} 导出时完整凭证必须进 wcCredentials")

    result = backup_service.import_payloads(
        [{"name": "b.json",
          "content": {"providerConnections": backup["providerConnections"]}}],
        "replace", user_id=uid)

    assert result["skipped"] == [], result["skipped"]
    assert result["imported"] == len(_SAMPLES)

    restored = {a["platform"]: json.loads(a["credentials"])
                for a in db.list_accounts(uid) if a["platform"] in _SAMPLES}
    assert set(restored) == set(_SAMPLES)

    # 凭证字段逐个还原，不能多出 trae 形状字段、也不能丢运行时标记
    for platform, expected in _SAMPLES.items():
        for key, value in expected.items():
            assert restored[platform].get(key) == value, (platform, key)
    assert "userId" not in restored["magpie-trae-cn"]
    assert restored["wasm-zcode"]["wasmSecret"] == {"type": "oauth", "access": "AT2"}


def test_bare_plugin_credentials_guess_platform(backup_env):
    """单个插件凭证当裸文件导入时，靠 ``backup_guess`` 钩子识别平台。"""
    from app.services import backup_service

    uid = _make_user()
    cred = dict(_SAMPLES["magpie-trae-cn"])
    result = backup_service.import_payloads(
        [{"name": "trae.json", "content": cred}], "merge", user_id=uid)
    assert result["imported"] == 1, result
    accounts = db.list_accounts(uid)
    assert [a["platform"] for a in accounts] == ["magpie-trae-cn"]
    stored = json.loads(accounts[0]["credentials"])
    assert stored.get("magpieProvider") == "trae-cn"
    assert stored.get("magpieAccount") == "s1"


def test_native_sources_skip_dynamic_platforms(backup_env):
    """动态插件平台已有自己的市场条目，不能再伪装成 native: 重复项。"""
    from app.plugin_market import sources

    ids = {e.id for e in sources.native_entries()}
    for key in _SAMPLES:
        assert f"native:{key}" not in ids
    assert ids, "本仓库固定平台应仍然出现在目录里"


def test_plugin_center_reports_wasm_plugin_id(backup_env):
    """插件中心的 pluginId 要能指回 wasm 插件记录，卸载守卫才对得上。"""
    from app import platforms

    p = platforms.available("wasm-zcode")
    assert p is not None
    assert p.spec.extra.get("pluginRuntime") == "wasm"
    assert p.spec.extra.get("pluginId") == "agent2api-wasm-zcode"


def test_plugin_fingerprint_tracks_full_credentials(backup_env):
    """插件凭证指纹要覆盖完整私有结构，不能只看 accessToken。"""
    from app import platforms

    key = "magpie-trae-cn"
    base = {
        "accessToken": "AT", "magpieProvider": "trae-cn",
        "magpieAccount": "s1", "magpieUid": "u1",
        "magpieAuth": {"type": "oauth", "access": "AT"},
    }
    assert platforms.credential_fingerprint(key, base) == \
        platforms.credential_fingerprint(key, dict(base))

    rotated = dict(base, magpieAuth={"type": "oauth", "access": "AT-2"})
    assert platforms.credential_fingerprint(key, base) != \
        platforms.credential_fingerprint(key, rotated)