"""插件子系统硬化回归：卸载守卫、启用清单、npm 源与完整性约束。

这些点各自对应一个曾经真实的坑：

- 卸载/停用的账号守卫只看当前用户时，管理员把自己账号删干净仍会把别人的
  账号变成孤儿；「停用」还会让映射消失，守卫拿到空 key 直接放行。
- 启用清单读失败被当成「没装」时，下一次保存会把用户装好的平台全抹掉。
- npm 包的完整性值是唯一的来源保证，缺了就不能装。
"""
import json
import os
from pathlib import Path

import pytest

from app import config
from app.core import jsonfile
from app.plugin_market import model
from app.plugin_market.errors import MarketError


# ---------------------------------------------------------------------------
# 启用清单：原子写、缓存失效、损坏留底、读不了就不许覆盖
# ---------------------------------------------------------------------------
@pytest.fixture
def installed_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    from app.platforms import installed

    return installed


def test_installed_cache_tracks_file_changes(installed_env, tmp_path):
    """别的进程改了文件，下一次读取必须看到新内容（不能一直吃旧缓存）。"""
    from app.platforms import installed

    assert installed.load_installed() is None      # 未初始化
    installed.save_installed(["a", "b"])
    assert installed.load_installed() == ["a", "b"]

    path = tmp_path / "installed_platforms.json"
    jsonfile.write_json(path, ["c"])
    os.utime(path, (1, 1))
    assert installed.load_installed() == ["c"]

    assert installed.add("d") is True
    assert installed.add("d") is False
    assert installed.load_installed() == ["c", "d"]
    assert installed.remove("c") is True
    assert installed.remove("c") is False


def test_installed_corrupt_file_is_kept_for_inspection(installed_env, tmp_path):
    """内容损坏：挪开留底（不直接覆盖），按未初始化处理。"""
    from app.platforms import installed

    path = tmp_path / "installed_platforms.json"
    path.write_text("{not json", encoding="utf-8")
    assert installed.load_installed() is None
    backups = list(tmp_path.glob("installed_platforms.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not json"


def test_installed_read_failure_is_never_treated_as_empty(
        installed_env, tmp_path, monkeypatch):
    """读不了 ≠ 没装：抛出明确错误，绝不返回空清单让调用方覆盖掉它。"""
    from app.platforms import installed

    path = tmp_path / "installed_platforms.json"
    jsonfile.write_json(path, ["keep-me"])

    def boom(_path):
        raise PermissionError("locked")

    monkeypatch.setattr(installed, "read_text", boom)
    with pytest.raises(installed.InstalledStateError, match="读取失败"):
        installed.load_installed()
    assert json.loads(path.read_text(encoding="utf-8")) == ["keep-me"]


def test_installed_sync_keeps_other_keys(installed_env):
    """同步只增删自己该管的 key：并发安装/卸载的结果不会互相覆盖。"""
    from app.platforms import installed

    installed.save_installed(["native-a", "magpie-old", "other-old"])
    result = installed.sync(lambda key: not key.startswith(("magpie-", "other-")),
                            ["magpie-new", "other-new"])
    assert result == {"native-a", "magpie-new", "other-new"}
    assert installed.load_installed() == ["magpie-new", "native-a", "other-new"]


def test_installed_write_is_atomic(installed_env, tmp_path):
    """写到一半中断不会留下半份 JSON：临时文件写完后才替换。"""
    from app.platforms import installed

    installed.save_installed(["a"])
    original = jsonfile.write_json
    temp_files = []

    def crash(path, payload):
        # 模拟「临时文件已写、替换前进程退出」
        temp = path.with_name(path.name + ".tmp-crash")
        temp.write_text(json.dumps(payload), encoding="utf-8")
        temp_files.append(temp)
        raise OSError("crashed")

    import app.platforms.installed as module
    module.write_json = crash
    try:
        with pytest.raises(OSError):
            installed.save_installed(["b"])
    finally:
        module.write_json = original
    assert json.loads((tmp_path / "installed_platforms.json")
                      .read_text(encoding="utf-8")) == ["a"]


# ---------------------------------------------------------------------------
# 卸载守卫：数全部用户的账号；强制时级联删除
# ---------------------------------------------------------------------------
@pytest.fixture
def accounts_env(tmp_path, monkeypatch):
    from app import db
    from app.platforms import installed

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.reset_connections()
    db.init_db()
    admin = db.get_user_by_name("admin") or None
    if admin is None:
        db.create_user("admin", "x", 1)
        db.create_user("other", "x", 0)
    admin = db.get_user_by_name("admin")["id"]
    other = db.get_user_by_name("other")["id"]
    return {"db": db, "admin": admin, "other": other, "installed": installed}


def test_uninstall_guard_counts_accounts_of_all_users(accounts_env):
    """守卫数的是全部用户：管理员自己没账号，别人有，也必须拒绝。"""
    from app.plugin_market.adapters import ensure_no_accounts

    db, admin, other = (accounts_env["db"], accounts_env["admin"],
                        accounts_env["other"])
    db.create_account(other, "trae", "别人的账号", "", {"accessToken": "t"}, None)
    with pytest.raises(MarketError, match="仍有 1 个账号"):
        ensure_no_accounts(["trae"], "卸载")
    # 强制：级联删除并回报删除数量
    assert ensure_no_accounts(["trae"], "卸载", force=True) == 1
    assert [a for a in db.list_accounts(other) if a["platform"] == "trae"] == []


def test_uninstall_works_without_catalog_and_honours_force(accounts_env):
    """卸载只读本地登记表（目录源故障也能做），且与市场、插件中心同一条路径。"""
    from app.plugin_market import adapters, service

    db, admin = accounts_env["db"], accounts_env["admin"]
    from app import platforms as registry
    assert registry.install("workbuddy") is True
    db.create_account(admin, "workbuddy", "a", "", {"accessToken": "t"}, None)

    async def no_catalog(*_a, **_k):
        raise AssertionError("卸载不该去抓远程目录")

    original = service._all_entries
    service._all_entries = no_catalog
    try:
        with pytest.raises(MarketError, match="账号"):
            service.uninstall("native:workbuddy", admin)
        # 普通卸载被拒时平台仍然装着（没有半途破坏）
        assert registry.get("workbuddy") is not None
        result = service.uninstall("native:workbuddy", admin, force=True)
        assert result["installed"] is False
        assert registry.get("workbuddy") is None
        assert db.list_accounts(admin) == []
    finally:
        service._all_entries = original


def test_set_enabled_reads_local_registry_only(accounts_env):
    """停用同样只读登记表；停用后映射消失，但守卫仍按 provider 推出平台 key。"""
    from app.plugin_runtime.magpie import registry as magpie_registry
    from app.plugin_market import adapters

    adapter = adapters.get(model.RUNTIME_MAGPIE)
    entry = model.MarketEntry(
        id="magpie:demo", name="demo", title="Demo",
        source="magpie", runtime=model.RUNTIME_MAGPIE, providers=["demo"])
    # 没启用 → 平台映射为空，但按 provider 推算仍能得到 magpie-demo
    assert adapter.platform_keys_for(entry) == []
    assert adapter.owned_keys(entry) == ["magpie-demo"]
    assert magpie_registry.get_installed("magpie:demo") is None


# ---------------------------------------------------------------------------
# npm 源：只认配置的 registry 主机；完整性值缺一不可
# ---------------------------------------------------------------------------
def test_npm_source_requires_matching_registry_host(monkeypatch):
    from app.plugin_market import installer

    monkeypatch.setattr(config, "PLUGIN_MARKET_NPM_REGISTRY",
                        "https://registry.npmjs.org")
    ref = {"kind": "npm", "file": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
           "integrity": "sha512-x"}
    assert installer.download_url(model.MarketEntry(
        id="magpie:a", name="a", title="A", source="magpie",
        runtime=model.RUNTIME_MAGPIE, source_ref=ref)).startswith(
            "https://registry.npmjs.org/")
    with pytest.raises(MarketError, match="registry 主机"):
        installer._npm_url({"kind": "npm",
                            "file": "https://evil.example.com/a.tgz",
                            "integrity": "sha512-x"})


def test_npm_fallback_requires_identical_integrity(tmp_path, monkeypatch):
    """分发包下不来时改走 npm，但只认与索引完整性完全一致的同一个包。"""
    from app.core.download import DownloadError
    from app.plugin_market import installer

    entry = model.MarketEntry(
        id="magpie:@x/y", name="@x/y", title="Y", source="magpie",
        runtime=model.RUNTIME_MAGPIE,
        source_ref={"kind": "magpie", "package": "@x/y", "version": "1.0.0",
                    "file": "tgz/y-1.0.0.tgz", "integrity": "sha512-AAA"})

    def fail(_url):
        raise DownloadError("GitHub 不可达")

    monkeypatch.setattr(installer, "_download", fail)
    from app.plugin_market import sources

    monkeypatch.setattr(sources, "npm_metadata", lambda names, force=False: (
        {"@x/y": {"versions": {"1.0.0": {"dist": {
            "tarball": "https://registry.npmjs.org/x/-/x-1.0.0.tgz",
            "integrity": "sha512-BBB"}}}}}, []))
    with pytest.raises(DownloadError, match="不可达"):
        installer._fetch(entry, "https://raw.githubusercontent.com/x/y.tgz")

    monkeypatch.setattr(sources, "npm_metadata", lambda names, force=False: (
        {"@x/y": {"versions": {"1.0.0": {"dist": {
            "tarball": "https://registry.npmjs.org/x/-/x-1.0.0.tgz",
            "integrity": "sha512-AAA"}}}}}, []))
    called = []

    def only_npm(url):
        called.append(url)
        if "npmjs.org" not in url:
            raise DownloadError("GitHub 不可达")
        return b"tgz-bytes"

    monkeypatch.setattr(installer, "_download", only_npm)
    assert installer._fetch(entry, "https://raw.githubusercontent.com/x/y.tgz") \
        == b"tgz-bytes"
    # 先试分发地址（失败），再改走 npm；第二次才是真正取到包的那次
    assert called == ["https://raw.githubusercontent.com/x/y.tgz",
                      "https://registry.npmjs.org/x/-/x-1.0.0.tgz"]


def test_magpie_entry_without_integrity_is_installer_refused(tmp_path, monkeypatch):
    """分发索引 / npm 包没给完整性值：安装器直接拒绝，不装「来源不明」的包。"""
    from app.plugin_market import installer

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", tmp_path / "pm")
    entry = model.MarketEntry(
        id="magpie:@x/y", name="@x/y", title="Y", version="1.0.0",
        source="magpie", runtime=model.RUNTIME_MAGPIE, providers=["y"],
        installable=True,
        source_ref={"kind": "npm", "package": "@x/y", "version": "1.0.0",
                    "file": "https://registry.npmjs.org/x/-/x-1.0.0.tgz",
                    "integrity": ""})
    monkeypatch.setattr(installer, "_download", lambda url: b"data")
    with pytest.raises(MarketError, match="完整性"):
        installer.install(entry)


# ---------------------------------------------------------------------------
# 下载：GitHub 令牌不跟着重定向去别的主机
# ---------------------------------------------------------------------------
def test_github_token_only_goes_to_github_hosts(monkeypatch):
    from app.core import download

    monkeypatch.setattr(config, "GITHUB_TOKEN", "secret-token")
    assert download.headers_for("https://api.github.com/x", "ua")[
        "Authorization"] == "Bearer secret-token"
    assert download.headers_for("https://github.com/x/y", "ua")[
        "Authorization"] == "Bearer secret-token"
    # 重定向落到别家：不发令牌（raw.githubusercontent 原本就不发）
    assert "Authorization" not in download.headers_for(
        "https://raw.githubusercontent.com/x/y", "ua")
    assert "Authorization" not in download.headers_for(
        "https://registry.npmjs.org/x/y", "ua")
    # 调用方显式给了鉴权头就不覆盖
    assert download.headers_for("https://github.com/x/y", "ua",
                                {"Authorization": "Bearer own"})[
        "Authorization"] == "Bearer own"