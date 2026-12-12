"""插件自动更新：设置默认值、按运行时选择更新范围、检测报告与版本判定。"""
from app import runtime_settings
from app.plugin_market import adapters, model, service, store
from app.plugin_runtime.kinds import RUNTIME_MAGPIE, RUNTIME_WASM
from app.plugin_runtime.magpie import registry as magpie_registry


def _no_save(monkeypatch):
    """auto_update 会落盘报告，测试里屏蔽写盘避免污染真实数据卷。"""
    monkeypatch.setattr(store, "save_report", lambda report: None)


def test_plugin_autoupdate_defaults_on_and_saves(monkeypatch):
    """两套外部插件系统默认全开；面板可分别关闭，缺省项保持原值。"""
    store: dict[str, str] = {}
    monkeypatch.setattr(runtime_settings, "_raw", lambda key: store.get(key, ""))
    monkeypatch.setattr(runtime_settings, "_store",
                        lambda key, value: store.__setitem__(key, value))

    assert runtime_settings.plugin_autoupdate(RUNTIME_MAGPIE) is True
    assert runtime_settings.plugin_autoupdate(RUNTIME_WASM) is True
    assert runtime_settings.plugin_autoupdate("native-python") is False

    assert runtime_settings.save_plugin_autoupdate({"magpie": False}) == ""
    assert runtime_settings.plugin_autoupdate(RUNTIME_MAGPIE) is False
    assert runtime_settings.plugin_autoupdate(RUNTIME_WASM) is True

    snapshot = runtime_settings.plugin_autoupdate_snapshot()
    assert snapshot["autoupdate"] == {RUNTIME_MAGPIE: False, RUNTIME_WASM: True}
    assert snapshot["overridden"] == {RUNTIME_MAGPIE: True, RUNTIME_WASM: False}

    assert "布尔" in runtime_settings.save_plugin_autoupdate({"wasm": "off"})

    runtime_settings.reset_plugin_autoupdate()
    assert runtime_settings.plugin_autoupdate(RUNTIME_MAGPIE) is True
    assert runtime_settings.plugin_autoupdate(RUNTIME_WASM) is True


def test_auto_update_only_selected_runtimes(monkeypatch):
    """自动更新只处理开关打开、已安装且有新版本的插件；失败/未更新项不动。"""
    calls: list[tuple] = []
    _no_save(monkeypatch)

    class FakeAdapter:
        def install(self, entry, version, user_id):
            calls.append((entry.id, version, user_id))
            return {"version": "9.9.9"}

    def make(entry_id, runtime, **kwargs):
        fields = dict(installed=True, installable=True, update_available=True)
        fields.update(kwargs)
        return model.MarketEntry(
            id=entry_id, name=entry_id, title=entry_id, runtime=runtime, **fields)

    magpie = make("magpie:new", RUNTIME_MAGPIE)
    wasm = make("agent2api-wasm:new", RUNTIME_WASM)
    current = make("magpie:current", RUNTIME_MAGPIE, update_available=False)
    missing = make("magpie:missing", RUNTIME_MAGPIE, installable=False)
    not_installed = make("magpie:absent", RUNTIME_MAGPIE, installed=False)

    monkeypatch.setattr(service, "_all_entries",
                        lambda force=False: ([magpie, wasm, current, missing,
                                              not_installed], []))
    monkeypatch.setattr(service, "_adapter_for", lambda entry: FakeAdapter())
    monkeypatch.setattr(service, "reconcile_plugin_platforms",
                        lambda: calls.append(("reconcile",)))

    results = service.auto_update({RUNTIME_MAGPIE})

    assert calls == [("magpie:new", "", ""), ("reconcile",)]
    assert [r["id"] for r in results] == ["magpie:new"]
    assert results[0]["ok"] is True
    assert results[0]["version"] == "9.9.9"


def test_auto_update_continues_after_one_failure(monkeypatch):
    """单个插件更新失败不能拖垮同轮其它插件，并返回可记录的失败原因。"""
    calls: list[str] = []
    _no_save(monkeypatch)

    class FakeAdapter:
        def install(self, entry, version, user_id):
            calls.append(entry.id)
            if entry.id == "magpie:bad":
                raise RuntimeError("下载失败")
            return {}

    entries = [
        model.MarketEntry(id="magpie:bad", name="bad", title="bad",
                          runtime=RUNTIME_MAGPIE, installed=True,
                          installable=True, update_available=True),
        model.MarketEntry(id="magpie:good", name="good", title="good",
                          runtime=RUNTIME_MAGPIE, installed=True,
                          installable=True, update_available=True),
    ]
    monkeypatch.setattr(service, "_all_entries",
                        lambda force=False: (entries, []))
    monkeypatch.setattr(service, "_adapter_for", lambda entry: FakeAdapter())
    monkeypatch.setattr(service, "reconcile_plugin_platforms", lambda: None)

    results = service.auto_update({RUNTIME_MAGPIE})

    assert calls == ["magpie:bad", "magpie:good"]
    assert [r["ok"] for r in results] == [False, True]
    assert "下载失败" in results[0]["error"]


def test_detect_updates_reports_skip_reasons_and_warnings(monkeypatch):
    """检测报告：跳过项带原因，目录告警不吞掉，已安装判断带版本信息。"""
    entries = [
        model.MarketEntry(id="magpie:skip", name="s", title="S",
                          runtime=RUNTIME_MAGPIE, installed=True,
                          installed_version="1.0.0", version="2.0.0",
                          installable=False, update_available=True,
                          compatibility_note="索引没有完整性值"),
        model.MarketEntry(id="magpie:up", name="u", title="U",
                          runtime=RUNTIME_MAGPIE, installed=True,
                          installed_version="1.0.0", version="2.0.0",
                          installable=True, update_available=True),
        model.MarketEntry(id="magpie:same", name="m", title="M",
                          runtime=RUNTIME_MAGPIE, installed=True,
                          installed_version="1.0.0", version="1.0.0",
                          installable=True, update_available=False),
    ]
    monkeypatch.setattr(service, "_all_entries",
                        lambda force=False: (entries, ["目录刷新失败，已回退缓存"]))

    report = service.detect_updates({RUNTIME_MAGPIE})

    assert report["warnings"] == ["目录刷新失败，已回退缓存"]
    by_id = {item["id"]: item for item in report["items"]}
    assert by_id["magpie:skip"]["action"] == "skip"
    assert by_id["magpie:skip"]["reason"] == "索引没有完整性值"
    assert by_id["magpie:up"]["action"] == "update"
    assert by_id["magpie:up"]["installed_version"] == "1.0.0"
    assert by_id["magpie:up"]["latest_version"] == "2.0.0"
    assert by_id["magpie:same"]["action"] == "skip"
    assert by_id["magpie:same"]["reason"] == "已是最新版本"


def test_github_update_uses_repo_push_not_package_version(monkeypatch):
    """GitHub 三方包用安装时记下的 pushedAt 判断仓库是否真更新。

    目录 version 是 pushed_at 日期，不能拿去和包内语义版本做大小比较；
    否则已安装的 GitHub 包永远显示「可更新」，自动更新会每轮都重装。
    """
    entry = model.MarketEntry(
        id="github:owner/repo", name="owner/repo", title="Repo",
        version="2026-01-02", source="github", runtime=RUNTIME_MAGPIE,
        providers=["x"], installable=True,
        source_ref={"kind": "github", "repository": "owner/repo", "ref": "main",
                    "pushedAt": "2026-01-02T10:00:00Z"},
    )
    record = {"id": entry.id, "version": "1.0.0", "providers": ["x"],
              "enabled": True,
              "sourceRef": {"pushedAt": "2026-01-01T10:00:00Z"}}
    monkeypatch.setattr(magpie_registry, "list_installed", lambda: [record])
    adapters.get(RUNTIME_MAGPIE).annotate([entry])
    assert entry.update_available is True

    entry2 = model.MarketEntry(
        id="github:owner/repo", name="owner/repo", title="Repo",
        version="2026-01-02", source="github", runtime=RUNTIME_MAGPIE,
        providers=["x"], installable=True,
        source_ref={"kind": "github", "repository": "owner/repo", "ref": "main",
                    "pushedAt": "2026-01-01T10:00:00Z"},
    )
    adapters.get(RUNTIME_MAGPIE).annotate([entry2])
    assert entry2.update_available is False


def test_version_key_orders_prerelease_below_release():
    """版本比较支持 semver 预发布：``1.2.3`` > ``1.2.3-beta.2`` > ``1.2.3-beta.1``。"""
    assert store.is_newer("1.2.3", "1.2.3-beta.1") is True
    assert store.is_newer("1.2.3-beta.2", "1.2.3-beta.1") is True
    assert store.is_newer("1.2.3-beta.1", "1.2.3-beta.2") is False
    assert store.is_newer("1.2.3-beta", "1.2.3-alpha") is True
    assert store.is_newer("1.2.3-alpha", "1.2.3-beta") is False
    assert store.is_newer("1.2.3-beta", "1.2.3") is False
    assert store.is_newer("1.2.3", "1.2.3") is False


def test_integrity_changed_flags_same_version_repackage():
    """版本号相同但完整性值变了：上游重发了包，也算有新版本。"""
    assert store.integrity_changed("sha512-AAA", "sha512-BBB") is True
    assert store.integrity_changed("sha512-AAA", "sha512-AAA") is False
    # 任一为空则不判定，避免拿不到对比基准时误报
    assert store.integrity_changed("sha512-AAA", "") is False
    assert store.integrity_changed("", "sha512-AAA") is False


def test_magpie_annotate_integrity_change_counts_as_update(monkeypatch):
    """Magpie 包版本号没变但索引换了完整性值：annotate 要判为可更新。"""
    entry = model.MarketEntry(
        id="magpie:pkg", name="pkg", title="Pkg", version="1.0.0",
        source="magpie", runtime=RUNTIME_MAGPIE, providers=["x"],
        installable=True,
        source_ref={"kind": "magpie", "integrity": "sha512-NEW"},
    )
    record = {"id": entry.id, "version": "1.0.0", "providers": ["x"],
              "enabled": True,
              "sourceRef": {"integrity": "sha512-OLD"}}
    monkeypatch.setattr(magpie_registry, "list_installed", lambda: [record])
    adapters.get(RUNTIME_MAGPIE).annotate([entry])
    assert entry.update_available is True


def test_wasm_annotate_integrity_change_counts_as_update(monkeypatch):
    """WASM 包版本号没变但资产换了 sha256：annotate 要判为可更新。"""
    entry = model.MarketEntry(
        id="agent2api-wasm:pkg", name="pkg", title="Pkg", version="1.0.0",
        source="agent2api-wasm", runtime=RUNTIME_WASM, kind="provider",
        providers=["pkg"], installable=True,
        source_ref={"kind": "agent2api-wasm", "plugin": "pkg",
                    "sha256": "newhex"},
    )
    record = {"id": "pkg", "version": "1.0.0", "provider": "pkg",
              "enabled": True,
              "sourceRef": {"sha256": "oldhex"}}
    monkeypatch.setattr(
        "app.plugin_runtime.wasm.registry.list_installed",
        lambda: [record])
    adapters.get(RUNTIME_WASM).annotate([entry])
    assert entry.update_available is True


def test_merge_github_repos_prefers_direct_query(monkeypatch):
    """已装 GitHub 包的直查结果覆盖 topic 榜单条目；未装包不触发直查。"""
    topic = model.MarketEntry(
        id="github:owner/repo", name="owner/repo", title="Repo",
        version="2026-01-01", source="github", runtime=RUNTIME_MAGPIE,
        installable=True,
        source_ref={"kind": "github", "repository": "owner/repo", "ref": "main",
                    "pushedAt": "2026-01-01T00:00:00Z"},
    )
    fresh = model.MarketEntry(
        id="github:owner/repo", name="owner/repo", title="Repo",
        version="2026-02-01", source="github", runtime=RUNTIME_MAGPIE,
        installable=True,
        source_ref={"kind": "github", "repository": "owner/repo", "ref": "main",
                    "pushedAt": "2026-02-01T00:00:00Z"},
    )
    record = {"id": "github:owner/repo", "source": "github",
              "sourceRef": {"repository": "owner/repo"}}
    monkeypatch.setattr(magpie_registry, "list_installed", lambda: [record])
    monkeypatch.setattr(service.sources, "github_repo_entries",
                        lambda repos, force=False: ([fresh], []))

    merged, warnings = service._merge_github_repos([topic], force=True)

    assert warnings == []
    assert len(merged) == 1
    assert merged[0].source_ref["pushedAt"] == "2026-02-01T00:00:00Z"


def test_merge_github_repos_no_installed_returns_topic(monkeypatch):
    """没有已装 GitHub 包时不触发直查，原样返回榜单条目。"""
    topic = model.MarketEntry(
        id="github:owner/repo", name="owner/repo", title="Repo",
        version="2026-01-01", source="github", runtime=RUNTIME_MAGPIE,
        installable=True,
        source_ref={"kind": "github", "repository": "owner/repo", "ref": "main"},
    )
    monkeypatch.setattr(magpie_registry, "list_installed", lambda: [])

    merged, warnings = service._merge_github_repos([topic], force=True)

    assert warnings == []
    assert merged == [topic]
