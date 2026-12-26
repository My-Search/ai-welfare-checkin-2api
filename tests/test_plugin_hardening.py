"""原生插件子系统硬化回归：启用清单、卸载守卫与令牌作用域。"""
import json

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
    import os

    assert installed.load_installed() is None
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

    installed.save_installed(["native-a", "extra-old", "other-old"])
    result = installed.sync(lambda key: not key.startswith(("extra-", "other-")),
                            ["extra-new", "other-new"])
    assert result == {"native-a", "extra-new", "other-new"}
    assert installed.load_installed() == ["extra-new", "native-a", "other-new"]


def test_installed_write_is_atomic(installed_env, tmp_path, monkeypatch):
    """写到一半中断不会留下半份 JSON：临时文件写完后才替换。"""
    from app.platforms import installed

    installed.save_installed(["a"])
    original = jsonfile.write_json

    def crash(path, payload):
        temp = path.with_name(path.name + ".tmp-crash")
        temp.write_text(json.dumps(payload), encoding="utf-8")
        raise OSError("crashed")

    import app.platforms.installed as module
    monkeypatch.setattr(module, "write_json", crash)
    try:
        with pytest.raises(OSError):
            installed.save_installed(["b"])
    finally:
        monkeypatch.setattr(module, "write_json", original)
    assert json.loads((tmp_path / "installed_platforms.json")
                      .read_text(encoding="utf-8")) == ["a"]


# ---------------------------------------------------------------------------
# 卸载守卫：数全部用户的账号；强制时级联删除
# ---------------------------------------------------------------------------
@pytest.fixture
def accounts_env(tmp_path, monkeypatch):
    from app import db
    from app.platforms import installed
    from app.platforms._registry import reset_cache

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.reset_connections()
    db.init_db()
    db.create_user("admin", "x", 1)
    db.create_user("other", "x", 0)
    admin = db.get_user_by_name("admin")["id"]
    other = db.get_user_by_name("other")["id"]
    installed.save_installed([])
    reset_cache()
    try:
        yield {"db": db, "admin": admin, "other": other, "installed": installed}
    finally:
        reset_cache()
        db.reset_connections()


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


def test_uninstall_works_without_catalog_and_honours_force(
        accounts_env, monkeypatch):
    """卸载只读本地启用清单（目录故障也能做），且与市场、插件中心同一条路径。"""
    from app.plugin_market import service
    from app import platforms as registry

    db, admin = accounts_env["db"], accounts_env["admin"]
    assert registry.install("workbuddy") is True
    db.create_account(admin, "workbuddy", "a", "", {"accessToken": "t"}, None)

    def no_catalog():
        raise AssertionError("卸载不该刷新插件目录")

    monkeypatch.setattr(service.sources, "native_entries", no_catalog)
    with pytest.raises(MarketError, match="账号"):
        service.uninstall("native:workbuddy", admin)
    # 普通卸载被拒时平台仍然装着（没有半途破坏）
    assert registry.get("workbuddy") is not None
    result = service.uninstall("native:workbuddy", admin, force=True)
    assert result["installed"] is False
    assert registry.get("workbuddy") is None
    assert db.list_accounts(admin) == []


def test_set_enabled_native_semantics(accounts_env):
    """原生平台没有独立运行时：停用被拒绝，启用即写入启用清单。"""
    from app.plugin_market import adapters, service
    from app.plugin_runtime.kinds import RUNTIME_NATIVE
    from app import platforms as registry

    adapter = adapters.get(model.RUNTIME_NATIVE)
    assert adapter is not None
    entry = model.MarketEntry(
        id="native:workbuddy", name="workbuddy", title="WorkBuddy",
        source="native", runtime=model.RUNTIME_NATIVE,
        source_ref={"kind": "native", "key": "workbuddy"})
    assert adapter.platform_keys_for(entry) == ["workbuddy"]
    with pytest.raises(MarketError, match="卸载"):
        adapter.set_enabled(entry, False)

    assert service.set_enabled("native:workbuddy", True)["installed"] is True
    assert registry.get("workbuddy") is not None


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