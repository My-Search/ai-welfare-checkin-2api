"""面板版本更新后端回归：版本比较、Release 变更记录、compose 固定版本、状态机与 API。"""
import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app import config, db
from app.core import auth
from app.core.security import hash_password
from app.routers import update_router
from app.services import updater


@pytest.fixture(autouse=True)
def _clean_updater(monkeypatch):
    updater.clear_cache()
    monkeypatch.setattr(updater, "_worker", None)
    yield
    updater.clear_cache()


@pytest.fixture()
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="wc-update-"))
    data = root / "data"
    data.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "checkin.db")
    monkeypatch.setattr(config, "SECRET_KEY", "test-secret-key-update")
    monkeypatch.setattr(config, "UPDATE_URL",
                        "https://api.github.com/repos/o/r/releases/latest")
    monkeypatch.setattr(config, "UPDATE_IMAGE_REPO", "ghcr.io/o/r")
    monkeypatch.setattr(config, "UPDATE_COMPOSE_FILE", "")
    monkeypatch.setattr(config, "UPDATE_HOST_DEPLOY_DIR", "")
    monkeypatch.setattr(config, "UPDATE_GITHUB_TOKEN", "")
    monkeypatch.setattr(updater.time, "sleep", lambda *_: None)
    db.reset_connections()
    db.init_db()
    db.create_user("admin", hash_password("password123"), is_admin=1)
    db.create_user("bob", hash_password("password123"), is_admin=0)
    yield {"root": root, "data": data,
           "admin": db.get_user_by_name("admin")["id"],
           "bob": db.get_user_by_name("bob")["id"]}
    db.reset_connections()
    shutil.rmtree(root, ignore_errors=True)


def _admin(env):
    return {"id": env["admin"], "username": "admin", "is_admin": 1}


def _rel(tag, body="", name=None, pre=False):
    return {"tag_name": tag, "name": name or tag, "body": body,
            "html_url": f"https://github.com/o/r/releases/tag/{tag}",
            "published_at": "2026-12-01T00:00:00Z", "draft": False,
            "prerelease": pre}


# ---------------------------------------------------------------------------
# 版本比较
# ---------------------------------------------------------------------------
def test_version_compare_and_normalize():
    assert updater.normalize_version("v1.6.0") == "1.6.0"
    assert updater.normalize_version("1.10.2") == "1.10.2"
    assert updater.normalize_version("nightly") == ""
    assert updater.is_newer("1.7.0", "1.6.0") is True
    assert updater.is_newer("1.10.0", "1.9.9") is True
    assert updater.is_newer("1.6.0", "1.6.0") is False
    assert updater.is_newer("v1.6.1", "1.6.0") is True
    assert updater.is_newer("dev", "1.6.0") is False
    # 非版本号的当前版本（dev 构建）视为可更新
    assert updater.is_newer("1.0.0", "dev") is True
    assert updater.is_newer("1.0.0", "") is True
    assert updater.same_version("v1.6.0", "1.6.0") is True


# ---------------------------------------------------------------------------
# 检查更新与变更记录
# ---------------------------------------------------------------------------
def test_fetch_latest_caches_and_validates(env, monkeypatch):
    calls = []

    def fake_get(url):
        calls.append(url)
        return _rel("v1.7.0", "### 新增\n- 面板更新")

    monkeypatch.setattr(updater, "_api_get", fake_get)
    info = updater.fetch_latest()
    assert info["version"] == "1.7.0" and "面板更新" in info["notes"]
    updater.fetch_latest()
    assert len(calls) == 1, "TTL 内应命中缓存"
    updater.fetch_latest(force=True)
    assert len(calls) == 2

    monkeypatch.setattr(updater, "_api_get", lambda url: {"tag_name": ""})
    updater.clear_cache()
    with pytest.raises(updater.UpdateError) as ei:
        updater.fetch_latest()
    assert "标签" in str(ei.value)


def test_fetch_latest_skips_desktop_release_via_release_list(env, monkeypatch):
    """桌面版 Release 占据 Latest 时，主体更新检查应回退列表并挑出主体正式版。"""
    calls = []

    def fake_get(url):
        calls.append(url)
        if url.endswith("/releases/latest"):
            return _rel("desktop-v1.1.0", "桌面版说明")
        assert url.endswith("/releases?per_page=100")
        return [
            _rel("desktop-v1.1.0", "桌面版说明"),
            _rel("plugin-trae-v1.2.0", "插件", pre=True),
            _rel("v1.10.5", "主体版本"),
        ]

    monkeypatch.setattr(updater, "_api_get", fake_get)
    info = updater.fetch_latest()
    assert info["tag"] == "v1.10.5" and info["version"] == "1.10.5"
    assert info["notes"] == "主体版本"
    assert calls[0].endswith("/releases/latest")
    assert calls[1].endswith("/releases?per_page=100")

    # 列表里没有任何主体正式版时给出可读的标签错误
    def only_desktop(url):
        if url.endswith("/releases/latest"):
            return _rel("desktop-v1.1.0", "桌面版说明")
        return [_rel("desktop-v1.1.0", "桌面版说明")]

    updater.clear_cache()
    monkeypatch.setattr(updater, "_api_get", only_desktop)
    with pytest.raises(updater.UpdateError) as ei:
        updater.fetch_latest()
    assert "desktop-v1.1.0" in str(ei.value)


def test_changelog_collects_versions_between_current_and_latest(env, monkeypatch):
    pages = {
        1: [_rel("v1.9.0", "x", pre=True), _rel("v1.8.0", "最新内容"),
            _rel("v1.7.0", "中间版本\n- 修复 A"), _rel("v1.6.0", "就是当前版本")],
    }

    def fake_get(url):
        if url.endswith("/releases/latest"):
            return _rel("v1.8.0", "最新内容")
        if "page=2" in url:
            return []
        return pages[1]

    monkeypatch.setattr(updater, "_api_get", fake_get)
    latest = updater.fetch_latest()
    items = updater.fetch_changelog("1.6.0", latest)
    assert [x["version"] for x in items] == ["1.8.0", "1.7.0"]
    assert "修复 A" in items[1]["notes"]

    # 已是最新 → 空
    assert updater.fetch_changelog("1.8.0", latest) == []


def test_changelog_paginates_and_falls_back_to_latest(env, monkeypatch):
    # 第一页满 30 条（1.40.0 → 1.11.0），第二页到当前版本 1.2.0 为止
    page1 = [_rel(f"v1.{i}.0", f"notes {i}") for i in range(40, 10, -1)]
    page2 = [_rel(f"v1.{i}.0", f"notes {i}") for i in range(10, 1, -1)]

    def fake_get(url):
        if url.endswith("/releases/latest"):
            return _rel("v1.40.0", "notes 40")
        if "page=1" in url:
            return page1
        if "page=2" in url:
            return page2
        return []

    monkeypatch.setattr(updater, "_api_get", fake_get)
    latest = updater.fetch_latest()
    items = updater.fetch_changelog("1.2.0", latest)
    versions = [x["version"] for x in items]
    assert versions[0] == "1.40.0" and versions[-1] == "1.3.0"
    assert len(versions) == 38
    assert "1.2.0" not in versions

    # 列表接口失败时回退为最新一版，不让页面空白
    def fail_list(url):
        if url.endswith("/releases/latest"):
            return _rel("v1.19.0", "notes 19")
        raise updater.UpdateError("限流")

    monkeypatch.setattr(updater, "_api_get", fail_list)
    fallback = updater.fetch_changelog("1.2.0", updater.fetch_latest())
    assert [x["version"] for x in fallback] == ["1.40.0"]


def test_check_updates_includes_mode_and_changelog(env, monkeypatch):
    monkeypatch.setattr(updater.version, "DEFAULT_VERSION", "1.6.0")
    monkeypatch.setenv("APP_VERSION", "1.6.0")

    def fake_get(url):
        if url.endswith("/releases/latest"):
            return _rel("v1.8.0", "最新说明")
        return [_rel("v1.8.0", "最新说明"), _rel("v1.7.0", "上一版说明"),
                _rel("v1.6.0", "当前")]

    monkeypatch.setattr(updater, "_api_get", fake_get)
    monkeypatch.setattr(updater, "detect_environment",
                        lambda: {"mode": "container", "can_update": True, "reason": ""})
    out = updater.check_updates()
    assert out["current"] == "1.6.0"
    assert out["latest"] == "1.8.0" and out["latestTag"] == "v1.8.0"
    assert out["updateAvailable"] is True
    assert [x["version"] for x in out["changelog"]] == ["1.8.0", "1.7.0"]
    assert out["mode"] == "container" and out["canUpdate"] is True

    # 已是最新：不返回 changelog，updateAvailable=False
    monkeypatch.setenv("APP_VERSION", "1.8.0")
    out2 = updater.check_updates(force=True)
    assert out2["updateAvailable"] is False and out2["changelog"] == []


def test_detect_environment_local(env, monkeypatch):
    monkeypatch.setattr(updater, "in_container", lambda: False)
    out = updater.detect_environment()
    assert out["mode"] == "local" and out["can_update"] is False
    assert "git pull" in out["reason"]


# ---------------------------------------------------------------------------
# compose 固定镜像版本（原地写，保留 inode 与 .bak）
# ---------------------------------------------------------------------------
COMPOSE_SAMPLE = """services:
  app:
    image: ghcr.io/o/r:latest
    build: .
    ports:
      - "8765:8765"
"""


def test_pin_compose_image_in_place_and_rollback(env):
    p = env["root"] / "docker-compose.yml"
    p.write_text(COMPOSE_SAMPLE, encoding="utf-8")
    ino = p.stat().st_ino

    assert updater.read_compose_image(str(p)) == "ghcr.io/o/r:latest"
    changed = updater.pin_compose_image(str(p), "ghcr.io/o/r", "ghcr.io/o/r:v1.8.0")
    assert changed is True
    assert p.stat().st_ino == ino, "必须原地写，保持 inode（否则容器内 bind mount 看不到更新）"
    text = p.read_text(encoding="utf-8")
    assert "image: ghcr.io/o/r:v1.8.0\n" in text
    assert "build: ." in text and 'ports:\n      - "8765:8765"' in text
    assert (env["root"] / "docker-compose.yml.bak").read_text(encoding="utf-8") == COMPOSE_SAMPLE

    # 幂等：已是目标版本不重复改写
    assert updater.pin_compose_image(str(p), "ghcr.io/o/r", "ghcr.io/o/r:v1.8.0") is False

    # 回滚恢复原文
    updater.rollback_compose_image(str(p))
    assert p.read_text(encoding="utf-8") == COMPOSE_SAMPLE


def test_pin_compose_image_rejects_bad_input(env):
    p = env["root"] / "docker-compose.yml"
    p.write_text("services:\n  app:\n    image: nginx:latest\n", encoding="utf-8")
    with pytest.raises(updater.UpdateError):
        updater.pin_compose_image(str(p), "ghcr.io/o/r", "ghcr.io/o/r:v1")
    with pytest.raises(updater.UpdateError):
        updater.pin_compose_image(str(p), "nginx", "nginx:latest; rm -rf /")
    # 注释行 / 不匹配仓库不动
    p.write_text("services:\n  app:\n    # image: ghcr.io/o/r:latest\n    image: other/x:1\n",
                 encoding="utf-8")
    with pytest.raises(updater.UpdateError):
        updater.pin_compose_image(str(p), "ghcr.io/o/r", "ghcr.io/o/r:v1.8.0")


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------
def test_on_boot_settles_previous_state(env):
    (env["data"] / "update-state.json").write_text(json.dumps({
        "state": "running", "target": "v1.8.0", "before_version": "1.6.0",
        "started_at": 1, "updated_at": 2,
    }), encoding="utf-8")
    st = updater.on_boot()
    assert st["state"] == "failed" and "1.8.0" in st["error"]

    # 重启后版本与目标一致 → done
    (env["data"] / "update-state.json").write_text(json.dumps({
        "state": "running", "target": "v1.8.0", "before_version": "1.6.0",
        "started_at": 1, "updated_at": 2,
    }), encoding="utf-8")
    import app.version as ver
    old = ver.current_version
    ver.current_version = lambda: "1.8.0"
    try:
        st = updater.on_boot()
        assert st["state"] == "done" and st["current"] == "1.8.0"
    finally:
        ver.current_version = old

    # 之后换了别的版本启动 → 清理为 idle
    st = updater.on_boot()
    assert st["state"] == "idle" and st["target"] == ""


def test_ack_clears_finished_but_not_running(env):
    updater._set_state(state="done", phase="更新完成", target="v1.8.0")
    assert updater.ack() is True
    assert updater.status()["state"] == "idle"

    updater._set_state(state="running", phase="准备更新 …")
    assert updater.ack() is False
    assert updater.status()["state"] == "running"


# ---------------------------------------------------------------------------
# 更新流程（假 docker）
# ---------------------------------------------------------------------------
def _container_ctx(env):
    compose = env["root"] / "docker-compose.yml"
    compose.write_text(COMPOSE_SAMPLE, encoding="utf-8")
    return {
        "mode": "container", "docker": "/usr/bin/docker",
        "compose_file": str(compose),
        "host_deploy_dir": str(env["root"]),
        "host_compose_file": str(compose),
        "image_id": "sha256:carrier",
    }


def test_run_update_pulls_pins_and_recreates(env, monkeypatch):
    ctx = _container_ctx(env)
    calls = []

    def fake_cmd(cmd, timeout=600):
        calls.append(cmd)
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(updater, "_run_cmd", fake_cmd)
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda force=False: {"tag": "v1.8.0", "version": "1.8.0",
                                             "name": "v1.8.0", "notes": "", "url": "",
                                             "publishedAt": ""})
    monkeypatch.setattr(updater, "current_version", lambda: "1.6.0")
    # 重建后进程仍是旧版本（假 docker 未真正替换进程）→ 如实抛出，状态由后台 runner 落失败
    with pytest.raises(updater.UpdateError) as ei:
        updater._run_update(ctx)
    assert "仍运行旧版本" in str(ei.value)
    updater._fail(f"更新失败：{ei.value}")

    assert calls[0] == ["/usr/bin/docker", "pull", "ghcr.io/o/r:v1.8.0"]
    # 清理 :latest 标签
    assert ["/usr/bin/docker", "rmi", "-f", "ghcr.io/o/r:latest"] in calls
    # helper 容器：同一镜像作 carrier，挂 docker.sock 与宿主机部署目录，--no-build
    helper = calls[-1]
    assert helper[:3] == ["/usr/bin/docker", "run", "--rm"]
    assert "--entrypoint" in helper and "docker" in helper
    assert "/var/run/docker.sock:/var/run/docker.sock" in helper
    assert f"{env['root']}:{env['root']}" in helper
    assert "sha256:carrier" in helper
    tail = helper[helper.index("compose"):]
    assert tail == ["compose", "-f", str(env["root"] / "docker-compose.yml"),
                    "up", "-d", "--remove-orphans", "--no-build"]
    # compose 已固定到新版本
    assert "image: ghcr.io/o/r:v1.8.0" in (env["root"] / "docker-compose.yml").read_text(encoding="utf-8")
    # 走到重建后进程还是旧版本（测试里 version 被固定为 1.6.0）→ 判失败并记录
    assert updater.status()["state"] == "failed"


def test_run_update_noop_when_already_latest(env):
    ctx = _container_ctx(env)
    updater._set_state(state="running", phase="准备", target="")
    # 直接调用内部流程：当前版本与 latest 相同
    import app.version as ver
    old = ver.current_version
    ver.current_version = lambda: "1.8.0"
    updater.fetch_latest = lambda force=False: {"tag": "v1.8.0", "version": "1.8.0",
                                                "name": "", "notes": "", "url": "",
                                                "publishedAt": ""}
    try:
        updater._run_update(ctx)
    finally:
        ver.current_version = old
    st = updater.status()
    assert st["state"] == "idle" and "最新" in st["phase"]


def test_run_update_pull_failure_rolls_back_compose_untouched(env, monkeypatch):
    ctx = _container_ctx(env)

    def fake_cmd(cmd, timeout=600):
        class R:
            returncode = 1
            stdout = ""
            stderr = "manifest unknown"
        return R()

    monkeypatch.setattr(updater, "_run_cmd", fake_cmd)
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda force=False: {"tag": "v1.8.0", "version": "1.8.0",
                                             "name": "", "notes": "", "url": "",
                                             "publishedAt": ""})
    monkeypatch.setattr(updater, "current_version", lambda: "1.6.0")
    with pytest.raises(updater.UpdateError) as ei:
        updater._run_update(ctx)
    assert "拉取镜像失败" in str(ei.value)
    assert "image: ghcr.io/o/r:latest" in (env["root"] / "docker-compose.yml").read_text(encoding="utf-8")


def test_run_update_recreate_failure_rolls_back_compose(env, monkeypatch):
    ctx = _container_ctx(env)
    calls = []

    def fake_cmd(cmd, timeout=600):
        calls.append(cmd)
        class R:
            returncode = 1 if "compose" in cmd else 0
            stdout = ""
            stderr = "port already allocated"
        return R()

    monkeypatch.setattr(updater, "_run_cmd", fake_cmd)
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda force=False: {"tag": "v1.8.0", "version": "1.8.0",
                                             "name": "", "notes": "", "url": "",
                                             "publishedAt": ""})
    monkeypatch.setattr(updater, "current_version", lambda: "1.6.0")
    with pytest.raises(updater.UpdateError) as ei:
        updater._run_update(ctx)
    assert "重建容器失败" in str(ei.value)
    assert "image: ghcr.io/o/r:latest" in (env["root"] / "docker-compose.yml").read_text(encoding="utf-8")


def test_apply_update_runs_in_background_and_tracks_state(env, monkeypatch):
    ctx = _container_ctx(env)
    monkeypatch.setattr(updater, "detect_environment",
                        lambda: {"mode": "container", "can_update": True, "reason": ""})
    monkeypatch.setattr(updater, "container_context", lambda: ctx)
    monkeypatch.setattr(updater, "_run_cmd",
                        lambda cmd, timeout=600: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda force=False: {"tag": "v1.8.0", "version": "1.8.0",
                                             "name": "", "notes": "", "url": "",
                                             "publishedAt": ""})
    import app.version as ver
    old = ver.current_version
    ver.current_version = lambda: "1.6.0"
    try:
        out = updater.apply_update()
        assert out["ok"] is True
        assert updater._worker is not None
        updater._worker.join(timeout=5)
        st = updater.status()
        assert st["state"] == "failed"  # 假 docker 没真的换进程，最终如实判失败
        assert st["target"] == "v1.8.0"
        # 并发保护：更新中不允许再次 apply
        updater._set_state(state="running", phase="x")
        monkeypatch.setattr(updater, "_worker_alive", lambda: True)
        with pytest.raises(updater.UpdateError):
            updater.apply_update()
    finally:
        ver.current_version = old


def test_apply_update_rejects_non_container(env, monkeypatch):
    monkeypatch.setattr(updater, "detect_environment",
                        lambda: {"mode": "local", "can_update": False, "reason": "本机源码运行"})
    with pytest.raises(updater.UpdateError) as ei:
        updater.apply_update()
    assert "本机" in str(ei.value)
    assert updater.status()["state"] == "idle"


# ---------------------------------------------------------------------------
# API 路由
# ---------------------------------------------------------------------------
def _client(env):
    app = FastAPI()
    app.include_router(update_router.router)

    @app.exception_handler(auth.RedirException)
    async def _redir(request, exc):
        return JSONResponse({"detail": "未登录"}, status_code=401)

    return TestClient(app)


def test_update_api_auth_and_flow(env, monkeypatch):
    client = _client(env)
    # 状态公开
    r = client.get("/api/update/status")
    assert r.status_code == 200 and r.json()["state"] == "idle"
    # 其余需登录 / 管理员
    assert client.get("/api/update/current").status_code == 401
    assert client.post("/api/update/check", json={}).status_code == 401

    bob_token = auth.create_session_cookie(env["bob"])
    client.cookies.set(auth.SESSION_COOKIE, bob_token)
    assert client.get("/api/update/current").status_code == 200
    assert client.post("/api/update/check", json={}).status_code == 403
    assert client.post("/api/update/apply").status_code == 403

    admin_token = auth.create_session_cookie(env["admin"])
    client.cookies.set(auth.SESSION_COOKIE, admin_token)
    monkeypatch.setattr(updater, "detect_environment",
                        lambda: {"mode": "container", "can_update": True, "reason": ""})
    monkeypatch.setattr(updater, "check_updates", lambda force=False: {
        "current": "1.6.0", "latest": "1.8.0", "latestTag": "v1.8.0",
        "updateAvailable": True, "changelog": [{"version": "1.8.0", "notes": "说明"}],
        "mode": "container", "canUpdate": True, "reason": "",
    })
    r = client.post("/api/update/check", json={"force": True})
    assert r.status_code == 200 and r.json()["latest"] == "1.8.0"
    assert r.json()["changelog"][0]["notes"] == "说明"

    # 检查失败 → 400 带消息
    def boom(force=False):
        raise updater.UpdateError("GitHub 限流")
    monkeypatch.setattr(updater, "check_updates", boom)
    r = client.post("/api/update/check", json={})
    assert r.status_code == 400 and "限流" in r.json()["detail"]

    # 本机模式 apply → 400
    monkeypatch.setattr(updater, "detect_environment",
                        lambda: {"mode": "local", "can_update": False, "reason": "本机源码运行"})
    r = client.post("/api/update/apply")
    assert r.status_code == 400 and "本机" in r.json()["detail"]

    # ack：running 时 409，done 时清除
    monkeypatch.setattr(updater, "ack", lambda: True)
    assert client.post("/api/update/ack").status_code == 200
    monkeypatch.setattr(updater, "ack", lambda: False)
    assert client.post("/api/update/ack").status_code == 409