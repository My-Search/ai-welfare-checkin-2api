"""本机回跳回调助手：loopback 平台 GET 回调端点与前端元数据回归。"""
import asyncio
import json
import time

from starlette.requests import Request

from app.platforms import _registry
from app.platforms.autoclaw_intl import oauth as autoclaw_intl_oauth
from app.platforms.codearts import router as codearts_router
from app.platforms.raccoon import router as raccoon_router
from app.platforms.trae import oauth as trae_oauth


def _req(path: str, query: str = "") -> Request:
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": path, "raw_path": path.encode(),
        "query_string": query.encode("utf-8"), "headers": [],
        "server": ("test", 443), "client": ("127.0.0.1", 12345),
    })


def _flow(platform: str, *, flow_id: str = "f1", state: str = "st1",
          context: str = "", **extra) -> dict:
    return {
        "flow_id": flow_id, "state": state, "platform": platform,
        "user_id": "u1", "status": "pending", "result": "",
        "expires_at": time.time() + 300, "context": context, **extra,
    }


def _patch_db(monkeypatch, module, flow, finished):
    monkeypatch.setattr(module.db, "get_oauth_flow_by_flow_id",
                        lambda fid, uid: flow if fid == flow["flow_id"] and uid == "u1" else None)
    monkeypatch.setattr(module.db, "get_oauth_flow",
                        lambda st: flow if st == flow["state"] else None)
    monkeypatch.setattr(module.db, "now_ts", lambda: time.time())
    monkeypatch.setattr(module.db, "claim_oauth_flow",
                        lambda st: st == flow["state"] and flow["status"] == "pending")
    monkeypatch.setattr(module.db, "finish_oauth_flow",
                        lambda st, status, result: finished.append(
                            (st, status, json.loads(result or "{}"))))


def test_loopback_specs_declare_local_helper_metadata():
    specs = {key: entry.spec for key, entry in _registry._all().items()}
    expected = {
        "raccoon": (18080, "/auth/callback"),
        "codearts": (18080, "/oauth/callback"),
        "autoclaw-intl": (18432, "/auth/callback-zai"),
        "trae": (18080, "/authorize"),
    }
    for key, (port, path) in expected.items():
        cb = specs[key].auth.callback_paste
        assert cb["localPort"] == port, key
        assert cb["localPath"] == path, key
        assert cb.get("tip"), key
    assert specs["codearts"].auth.callback_paste["doneParam"] == "code"
    assert specs["trae"].auth.callback_paste["localEndpoint"] == "/api/oauth/trae/callback"


def test_raccoon_browser_callback_completes_flow(monkeypatch):
    finished = []
    flow = _flow("raccoon", state="st1")
    _patch_db(monkeypatch, raccoon_router, flow, finished)
    seen = {}
    monkeypatch.setattr(raccoon_router.raccoon_oauth, "exchange_code",
                        lambda code: seen.setdefault("code", code) and {
                            "uid": "u1", "accessToken": "a", "refreshToken": "r"})
    resp = asyncio.run(raccoon_router.raccoon_browser_callback(
        _req("/api/oauth/raccoon/callback", "code=c1&state=st1&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 200
    assert "登录成功" in resp.body.decode("utf-8")
    assert seen["code"] == "c1"
    assert finished[-1][1] == "done" and finished[-1][2]["uid"] == "u1"


def test_raccoon_browser_callback_rejects_foreign_flow(monkeypatch):
    finished = []
    flow = _flow("raccoon", state="st1")
    _patch_db(monkeypatch, raccoon_router, flow, finished)
    resp = asyncio.run(raccoon_router.raccoon_browser_callback(
        _req("/api/oauth/raccoon/callback", "code=c1&state=st1&__flow_id=f1"),
        user={"id": "u2"}))
    assert resp.status_code == 400 and "授权失败" in resp.body.decode("utf-8")
    assert not finished


def test_autoclaw_intl_browser_callback_completes_flow(monkeypatch):
    finished = []
    context = json.dumps({
        "vendor": "zai", "upstream_state": "ust",
        "navigate_uri": "http://localhost:18432/auth/callback-zai",
        "device_id": "dev",
    })
    flow = _flow("autoclaw-intl", state="f1", context=context)
    _patch_db(monkeypatch, autoclaw_intl_oauth, flow, finished)
    seen = {}
    def fake_exchange(vendor, code, state, navigate, device_id):
        seen.update(vendor=vendor, code=code, state=state, navigate=navigate, device_id=device_id)
        return {"uid": "u1", "accessToken": "a"}
    monkeypatch.setattr(autoclaw_intl_oauth.autoclaw_oauth, "exchange_code", fake_exchange)
    resp = asyncio.run(autoclaw_intl_oauth.autoclaw_intl_browser_callback(
        _req("/api/oauth/autoclaw-intl/callback", "code=c1&state=ust&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 200 and "登录成功" in resp.body.decode("utf-8")
    assert seen["code"] == "c1" and seen["state"] == "ust" and seen["vendor"] == "zai"
    assert finished[-1][1] == "done"


def test_autoclaw_intl_browser_callback_rejects_state_mismatch(monkeypatch):
    finished = []
    context = json.dumps({
        "vendor": "zai", "upstream_state": "ust",
        "navigate_uri": "http://localhost:18432/auth/callback-zai",
        "device_id": "dev",
    })
    flow = _flow("autoclaw-intl", state="f1", context=context)
    _patch_db(monkeypatch, autoclaw_intl_oauth, flow, finished)
    resp = asyncio.run(autoclaw_intl_oauth.autoclaw_intl_browser_callback(
        _req("/api/oauth/autoclaw-intl/callback", "code=c1&state=other&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 400 and "state" in resp.body.decode("utf-8")
    assert finished[-1][1] == "failed"


def test_trae_browser_callback_completes_flow(monkeypatch):
    finished = []
    flow = _flow("trae", state="f1", device_id="dev1")
    _patch_db(monkeypatch, trae_oauth, flow, finished)
    seen = {}
    def fake_process(query, device_id):
        seen.update(query=query, device_id=device_id)
        return {"ok": True, "user_id": "u9", "screen_name": "n",
                "credentials": {"accessToken": "a"}}
    monkeypatch.setattr(trae_oauth.trae_callback_server, "process_callback", fake_process)
    resp = asyncio.run(trae_oauth.trae_browser_callback(
        _req("/api/oauth/trae/callback", "refreshToken=rt&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 200 and "登录成功" in resp.body.decode("utf-8")
    assert seen["device_id"] == "dev1" and seen["query"] == {"refreshToken": "rt"}
    assert finished[-1][1] == "done" and finished[-1][2]["user_id"] == "u9"


def test_codearts_browser_callback_exchanges_code(monkeypatch):
    finished = []
    flow = _flow("codearts", state="st1", context="{}")
    _patch_db(monkeypatch, codearts_router, flow, finished)
    monkeypatch.setattr(codearts_router.codearts_oauth, "exchange_flow",
                        lambda ctx, code: {"uid": "u1", "access_key_id": "ak"})
    resp = asyncio.run(codearts_router.codearts_browser_callback(
        _req("/api/oauth/codearts/callback", "code=c1&ticket_id=st1&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 200 and "登录成功" in resp.body.decode("utf-8")
    assert finished[-1][1] == "done" and finished[-1][2]["credentials"]["access_key_id"] == "ak"


def test_codearts_browser_callback_secret_redirects_and_keeps_flow(monkeypatch):
    finished = []
    submitted = []
    flow = _flow("codearts", state="st1", context="{}")
    _patch_db(monkeypatch, codearts_router, flow, finished)
    monkeypatch.setattr(codearts_router, "is_trusted_redirect", lambda url: url.startswith("https://cloud."))
    monkeypatch.setattr(codearts_router.trae_callback_server, "submit_codearts_callback",
                        lambda state, params: submitted.append((state, params)))
    resp = asyncio.run(codearts_router.codearts_browser_callback(
        _req("/api/oauth/codearts/callback",
             "secret=s1&redirect=https%3A%2F%2Fcloud.example%2Fx&__flow_id=f1"),
        user={"id": "u1"}))
    assert resp.status_code == 307
    assert resp.headers["location"] == "https://cloud.example/x"
    assert submitted == [("st1", {"code": "", "secret": "s1",
                                  "redirect": "https://cloud.example/x", "ticket_id": ""})]
    assert not finished
