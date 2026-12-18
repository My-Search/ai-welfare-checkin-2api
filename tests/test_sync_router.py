"""WebDAV 同步 API（/api/sync/*）回归：配置脱敏、校验、立即同步、撤销与重置。"""
import asyncio
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app import config, db
from app.core import auth
from app.core.security import hash_password
from app.routers import sync_router
from app.services import webdav_sync
from test_webdav_sync import FakeWebDAV


@pytest.fixture()
def env(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="wc-sync-api-"))
    data = root / "data"
    data.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "checkin.db")
    monkeypatch.setattr(config, "SECRET_KEY", "test-secret-key-sync-api")
    db.reset_connections()
    db.init_db()

    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(sync_router, "run_in_threadpool", _direct)
    dav = FakeWebDAV()
    monkeypatch.setattr(webdav_sync, "_client", lambda settings: dav)
    db.create_user("alice", hash_password("password123"), is_admin=1)
    uid = db.get_user_by_name("alice")["id"]
    yield {"uid": uid, "dav": dav, "monkeypatch": monkeypatch, "root": root}
    db.reset_connections()
    shutil.rmtree(root, ignore_errors=True)


def _user(env):
    return {"id": env["uid"], "username": "alice", "is_admin": 1}


def _body(**over):
    body = {
        "url": "https://dav.example.com/dav/", "username": "u",
        "password": "dav-pass", "passphrase": "sync-pass-123",
        "directory": "/sync/", "filename": "wc-checkin-sync.json",
        "interval_minutes": 5, "enabled": True,
    }
    body.update(over)
    return body


def test_save_settings_masks_secrets_and_persists(env):
    view = asyncio.run(sync_router.save_settings(_body(), user=_user(env)))
    assert view["configured"] is True and view["enabled"] is True
    assert view["has_password"] is True and view["has_passphrase"] is True
    assert view["directory"] == "sync"          # 两端斜杠被规范化
    assert "password" not in view and "passphrase" not in view
    assert "dav-pass" not in str(view) and "sync-pass-123" not in str(view)
    # 不落明文
    row = db.get_sync_settings(env["uid"])
    assert "dav-pass" not in (row.get("password_enc") or "")
    assert "sync-pass-123" not in (row.get("passphrase_enc") or "")

    # 留空口令 = 保持原值
    body = _body()
    body.pop("password")
    body.pop("passphrase")
    view2 = asyncio.run(sync_router.save_settings(body, user=_user(env)))
    assert view2["has_password"] and view2["has_passphrase"]
    # 读取配置同样不返回密文
    got = asyncio.run(sync_router.get_settings(user=_user(env)))
    assert got == view2


def test_validation_rejects_bad_settings(env):
    cases = [
        _body(url="http://dav.example.com/dav/"),      # 公网明文 http
        _body(passphrase="short"),                     # 口令太短
        _body(interval_minutes=0),
        _body(interval_minutes=99999),
        _body(filename="a/b.json"),
    ]
    for body in cases:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(sync_router.save_settings(body, user=_user(env)))
        assert ei.value.status_code == 400


def test_enable_requires_passphrase(env):
    body = _body(enabled=True)
    body.pop("passphrase")
    with pytest.raises(HTTPException) as ei:
        asyncio.run(sync_router.save_settings(body, user=_user(env)))
    assert "同步口令" in str(ei.value.detail)


def test_test_connection_and_run_and_status(env):
    asyncio.run(sync_router.save_settings(_body(), user=_user(env)))
    res = asyncio.run(sync_router.test_connection({}, None, user=_user(env)))
    assert res["ok"] is True and res["file_exists"] is False

    db.create_account(env["uid"], "workbuddy", "acc", "U1",
                      {"accessToken": "a", "refreshToken": "r", "expiresAt": 9},
                      "root:workbuddy")
    run = asyncio.run(sync_router.run_now({}, user=_user(env)))
    assert run["ok"] is True and run["records"] == 1

    status = asyncio.run(sync_router.status(user=_user(env)))
    assert status["last_ok_at"] and status["last_error"] == ""
    assert status["records"] == 1

    # 远端已存在文件：测试连接会校验同步口令能否解开
    res2 = asyncio.run(sync_router.test_connection({}, None, user=_user(env)))
    assert res2["file_exists"] is True and res2.get("passphrase_ok") is True


def test_run_now_records_error_and_returns_400(env):
    asyncio.run(sync_router.save_settings(_body(), user=_user(env)))
    env["monkeypatch"].setattr(
        webdav_sync, "_client",
        lambda settings: (_ for _ in ()).throw(
            __import__("app.services.webdav_client", fromlist=["WebDAVError"])
            .WebDAVError("连接 WebDAV 超时")))
    with pytest.raises(HTTPException) as ei:
        asyncio.run(sync_router.run_now({}, user=_user(env)))
    assert ei.value.status_code == 400
    assert "超时" in str(ei.value.detail)
    assert "超时" in (db.get_sync_settings(env["uid"]).get("last_error") or "")


def test_restore_and_reset_need_confirm(env):
    asyncio.run(sync_router.save_settings(_body(), user=_user(env)))
    with pytest.raises(HTTPException) as ei:
        asyncio.run(sync_router.restore_snapshot({}, user=_user(env)))
    assert ei.value.status_code == 400 and "确认" in str(ei.value.detail)
    with pytest.raises(HTTPException) as ei2:
        asyncio.run(sync_router.restore_snapshot({"confirm": True}, user=_user(env)))
    assert ei2.value.status_code == 400 and "快照" in str(ei2.value.detail)
    with pytest.raises(HTTPException) as ei3:
        asyncio.run(sync_router.reset({}, user=_user(env)))
    assert ei3.value.status_code == 400
    out = asyncio.run(sync_router.reset({"confirm": True}, user=_user(env)))
    assert out["ok"] is True
    assert db.get_sync_settings(env["uid"]) is None


def test_router_requires_login(env):
    """所有 /api/sync 端点都必须登录（未登录 401/302，不能匿名读配置）。"""
    app = FastAPI()
    app.include_router(sync_router.router)

    @app.exception_handler(auth.RedirException)
    async def _redir(request, exc):
        return JSONResponse({"detail": "未登录"}, status_code=401)

    client = TestClient(app)
    r = client.get("/api/sync/settings")
    assert r.status_code == 401
    r2 = client.post("/api/sync/run", json={})
    assert r2.status_code == 401

    # 带上有效会话即可访问
    token = auth.create_session_cookie(env["uid"])
    client.cookies.set(auth.SESSION_COOKIE, token)
    r3 = client.get("/api/sync/settings")
    assert r3.status_code == 200
    assert r3.json()["configured"] is False