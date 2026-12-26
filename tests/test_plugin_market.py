"""插件市场回归：原生平台目录、启用状态叠加与图标解析。"""
import pytest

from app import config, db
from app.platforms import installed
from app.platforms._registry import reset_cache
from app.plugin_market import model, service
from app.plugin_market.errors import MarketError


@pytest.fixture
def market_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.reset_connections()
    db.init_db()
    installed.save_installed(["workbuddy"])
    reset_cache()
    try:
        yield tmp_path
    finally:
        reset_cache()
        db.reset_connections()


def test_catalog_lists_native_platforms_with_install_state(market_env):
    payload = service.catalog()
    entries = {e["id"]: e for e in payload["entries"]}
    assert entries["native:workbuddy"]["installed"] is True
    assert entries["native:trae"]["installed"] is False
    assert payload["sources"] == {"native": "本仓库"}
    assert payload["warnings"] == []
    assert payload["counts"]["installed"] == 1
    assert payload["counts"]["total"] == len(entries)
    assert all(e["runtime"] == model.RUNTIME_NATIVE for e in entries.values())
    assert all(e["source"] == "native" for e in entries.values())


def test_public_entry_hides_source_ref():
    entry = model.MarketEntry(
        id="native:x", name="x", title="X", source="native",
        source_ref={"key": "x"},
    )
    payload = entry.public()
    assert "source_ref" not in payload
    assert "sourceRef" not in payload
    assert payload["runtime"] == model.RUNTIME_NATIVE


def test_icon_names_resolve_to_bundled_assets():
    from app.plugin_market.icons import resolve_icon

    assert resolve_icon("trae") == "/static/logos/trae.svg"
    assert resolve_icon("https://example.com/icon.png") == "https://example.com/icon.png"
    assert resolve_icon("../evil.svg") == ""
    assert resolve_icon("totally-unknown-icon-name") == ""

    entry = model.MarketEntry(id="native:x", name="x", title="X", icon="trae")
    assert entry.public()["icon"] == "/static/logos/trae.svg"


def test_catalog_search_and_source_filter(market_env):
    filtered = service.catalog(query="workbuddy-intl")
    assert [e["id"] for e in filtered["entries"]] == ["native:workbuddy-intl"]
    assert service.catalog(source="github")["entries"] == []
    assert service.catalog(source="native")["entries"]


def test_install_and_uninstall_native_market(market_env):
    result = service.install("native:trae")
    assert result["installed"] is True
    assert result["platforms"] == ["trae"]
    assert "trae" in installed.load_installed()
    entries = {e["id"]: e for e in service.catalog()["entries"]}
    assert entries["native:trae"]["installed"] is True

    result = service.uninstall("native:trae", "admin")
    assert result["installed"] is False
    assert "trae" not in installed.load_installed()
    entries = {e["id"]: e for e in service.catalog()["entries"]}
    assert entries["native:trae"]["installed"] is False


def test_install_missing_entry_rejected(market_env):
    with pytest.raises(MarketError, match="目录里没有插件"):
        service.install("native:does-not-exist")