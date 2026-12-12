"""WASM 插件的登录链路（真实 zcode / trae 包 + 真实上游）。

这组测试锁死几个曾经的真 bug：

1. **``http.read`` 的 ``done`` 语义**：SDK 在 ``done=true`` 的应答里会直接丢弃
   ``data``。宿主若把「最后一块正文」和 ``done=true`` 一起回，插件读到的就是空
   body——zcode 登录因此报「业务码未返回」。必须「数据块配 done=false，再单回
   一次空 data + done=true」。
2. **插件声明的登录方式**要透出到 ``provider.loginMethods``，添加账号页才可能
   按插件声明渲染（网页登录 / 凭据），而不是一律只给粘贴框。
3. **托管网页登录**（trae）：插件把 PKCE / 回环回调 / 一次换码全部委托给宿主，
   并要求主程序分配 ``managed_`` 前缀的 flow 与配套 ``interaction``。宿主少给
   一个字段，插件只会回一句 ``trae_managed_login_invalid``。
"""
import json
import shutil
import socket
import uuid
from pathlib import Path

import pytest

from app import config
from app.plugin_runtime.wasm.runtime import runtime as wasm_runtime

_LOCAL = Path.home() / ".agent2api" / "plugins"

_NODE = shutil.which("node") is not None


def _pack_of(provider: str) -> Path | None:
    """在官方插件库里找 ``provider`` 的最新 wasm 包（兼容目录命名差异）。"""
    if not _LOCAL.is_dir():
        return None
    for child in sorted(_LOCAL.iterdir()):
        if not child.is_dir() or provider not in child.name:
            continue
        candidates = [child] + [p for p in child.iterdir() if p.is_dir()]
        for candidate in sorted(candidates, reverse=True):
            if ((candidate / "pack.json").is_file()
                    and list(candidate.glob("*.wasm"))):
                return candidate
    return None


ZCODE = _pack_of("zcode")
TRAE = _pack_of("trae")


def _fixture(root, monkeypatch, pack: Path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", data / "plugin_market")
    monkeypatch.setattr(config, "WASM_RUNTIME_PORT", port)
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    monkeypatch.setattr(config, "WASM_RUNTIME_DEBUG", True)
    wasm_runtime.reset_for_tests()
    wasm_runtime.install_from_dir(pack)
    assert wasm_runtime.start()["running"] is True
    # 路由按平台注册表解析 ``wasm-<provider>``，所以装完要把动态平台刷新出来。
    from app.plugin_market import service
    service.reconcile_plugin_platforms()
    from app.platforms import _registry as registry
    registry.reset_cache()


@pytest.fixture
def zcode_env(tmp_path, monkeypatch):
    if not _NODE or ZCODE is None:
        pytest.skip("需要 Node 与本机已装的官方 zcode wasm 插件")
    _fixture(tmp_path, monkeypatch, ZCODE)
    try:
        yield tmp_path
    finally:
        wasm_runtime.stop()


@pytest.fixture
def trae_env(tmp_path, monkeypatch):
    if not _NODE or TRAE is None:
        pytest.skip("需要 Node 与本机已装的官方 trae wasm 插件")
    _fixture(tmp_path, monkeypatch, TRAE)
    try:
        yield tmp_path
    finally:
        wasm_runtime.stop()


def test_login_start_returns_authorize_flow(zcode_env):
    """网页登录能拿到 flow/授权地址；轮询返回 pending。

    zcode 的 ``login.start`` 会先向上游换 flow——只要 ``http.read`` 语义不对，
    这里就会拿到「业务码未返回」而不是 flow。
    """
    flow = uuid.uuid4().hex
    reply = wasm_runtime.invoke("zcode", "login.start",
                                {"methodIndex": 0, "flow": flow})
    if reply.get("error"):
        message = str((reply.get("error") or {}).get("message") or "")
        if any(k in message for k in ("请求失败", "timed out", "超时", "无法连接")):
            pytest.skip(f"上游不可达：{message}")
        pytest.fail(f"登录发起失败（http.read 语义回归？）：{message}")

    result = reply["result"]
    assert result["flow"] == flow
    assert result["url"].startswith("https://")
    assert result["poll_interval_ms"] > 0
    assert result["instructions"]

    poll = wasm_runtime.invoke("zcode", "login.poll", {"flow": result["flow"]})
    assert poll.get("error") is None, poll
    assert poll["result"]["state"] in ("pending", "failed")


def test_login_view_normalizes_old_sdk_keys():
    """旧 SDK 的 ``flow_id`` / ``authorize_url`` / ``poll_interval_sec`` 也要归一。"""
    from app.routers.wasm_accounts_router import _login_poll_view, _login_start_view

    view = _login_start_view({
        "flow_id": "old-flow",
        "authorize_url": "https://example.com/auth",
        "poll_interval_sec": 2,
        "instructions": "在官方页面完成登录",
    }, "allocated-flow")
    assert view["flow"] == "old-flow"
    assert view["url"] == "https://example.com/auth"
    assert view["pollIntervalMs"] == 2000

    done = _login_poll_view({"state": "done", "account": {
        "secret": {"accessToken": "tok"}, "public": {"uid": "u1"}, "identity": "u1"}})
    assert done["state"] == "done"
    assert done["secret"] == {"accessToken": "tok"}
    assert done["identity"] == "u1"

    failed = _login_poll_view({"state": "failed", "message": "被拒绝"})
    assert failed["state"] == "failed"
    assert failed["message"] == "被拒绝"


def test_login_start_view_reads_managed_step():
    """托管型插件的授权页在 ``interaction.browser`` 里，顶层 url 是空串。"""
    from app.routers.wasm_accounts_router import _login_start_view

    view = _login_start_view({
        "flow": "managed_abc",
        "url": "",
        "poll_interval_ms": 1500,
        "instructions": "在官方页面完成 Trae 授权",
        "interaction": {
            "type": "managed",
            "flow": "managed_abc",
            "browser": {
                "url": "https://www.trae.cn/authorization?x=1",
                "browserMode": "external",
                "manualCallback": True,
                "callbackInput": "url",
            },
        },
    }, "managed_abc")
    assert view["url"] == "https://www.trae.cn/authorization?x=1"
    assert view["callbackInput"] == "url"
    assert view["pollIntervalMs"] == 1500
    assert view["interaction"]["browser"]["manualCallback"] is True


def test_login_params_split_managed_and_plain():
    """托管插件与普通插件的 login.start 入参是两套形状，不能混。"""
    from app.routers.wasm_accounts_router import (
        _login_start_params, _managed_envelope)

    plain = _login_start_params("zcode", "abc", "int_x", 0, "solo", False)
    assert plain == {"methodIndex": 0, "flow": "abc"}

    managed = _login_start_params("trae", "managed_abc", "int_x", 0, "solo", True)
    assert managed["provider"] == "trae"
    assert managed["method"] == "browser"
    assert managed["account"] == ""
    assert managed["interaction"] == "int_x"
    assert managed["payload"]["methodIndex"] == 0
    assert managed["payload"]["inputs"] == {"variant": "solo"}
    # 插件对 key 集合做严格校验：顶层不能混进 methodIndex
    assert "methodIndex" not in managed

    envelope = _managed_envelope("trae", "managed_abc", "int_x")
    assert envelope["payload"] is None
    assert envelope["flow"] == "managed_abc"
    assert envelope["interaction"] == "int_x"


def test_trae_managed_login_start(trae_env):
    """trae 托管登录：拿到授权地址 + 回环回调 + 步骤；宿主登记为 waiting。

    这条不联网：``login.start`` 只在宿主侧生成 PKCE / 设备密钥并绑定回环端口。
    """
    from app.routers import wasm_accounts_router as routes

    assert (wasm_runtime.provider("trae") or {}).get("managedLogin") is True
    started = _run(routes.login_start("wasm-trae", {"methodIndex": 0}))
    assert started["flow"].startswith("managed_")
    assert started["url"].startswith("https://www.trae.cn/authorization?")
    assert started["callbackInput"] == "url"
    assert started["pollIntervalMs"] == 1500
    assert started["interaction"]["browser"]["manualCallback"] is True

    status = wasm_runtime.managed_status(started["flow"])
    assert status["ok"] is True
    assert status["state"] == "waiting"
    assert status["callbackUrl"].startswith("http://127.0.0.1:")
    assert status["callbackUrl"].endswith("/authorize")

    # 授权地址必须带上 PKCE 挑战与回环回调地址（插件授权页按这些字段校验）
    assert "code_challenge=" in started["url"]
    assert "code_challenge_method=S256" in started["url"]
    assert status["callbackUrl"] in started["url"]

    _run(routes.login_cancel("wasm-trae", {"flow": started["flow"]}))
    assert wasm_runtime.managed_status(started["flow"])["state"] == "closed"


def test_trae_managed_callback_injects_code(trae_env):
    """用户粘贴的回调链接只交给宿主取码；插件参数里不允许出现授权码。"""
    from app.routers import wasm_accounts_router as routes

    started = _run(routes.login_start("wasm-trae", {"methodIndex": 0}))
    flow = started["flow"]
    wasm_runtime.managed_callback(
        flow, "http://127.0.0.1:1/authorize?code=fake-123&state=x")
    status = wasm_runtime.managed_status(flow)
    assert status["hasCode"] is True
    assert status["state"] == "authorized"
    _run(routes.login_cancel("wasm-trae", {"flow": flow}))


def test_trae_managed_callback_reads_auth_code_info(trae_env):
    """Trae 授权页真实回跳形态：``?isRedirect=true&authCodeInfo={"AuthCode":…}``。

    只认 ``?code=`` 会把这一形态判成「没有授权码」——截图里那条红色报错就是它。
    """
    from urllib.parse import quote

    from app.routers import wasm_accounts_router as routes

    started = _run(routes.login_start("wasm-trae", {"methodIndex": 0}))
    flow = started["flow"]
    info = quote('{"AuthCode":"real-code-abc","ClientID":"en1oxy7wnw8j9n"}')
    wasm_runtime.managed_callback(
        flow, f"http://127.0.0.1:1/authorize?isRedirect=true"
              f"&scope=openid&authCodeInfo={info}&loginTraceID=t")
    status = wasm_runtime.managed_status(flow)
    assert status["hasCode"] is True
    _run(routes.login_cancel("wasm-trae", {"flow": flow}))


def test_trae_managed_callback_rejects_empty_redirect(trae_env):
    """只有 ``isRedirect`` 的回跳是「还没登录完成」，要说清楚而不是假装成功。"""
    from fastapi import HTTPException

    from app.routers import wasm_accounts_router as routes

    started = _run(routes.login_start("wasm-trae", {"methodIndex": 0}))
    flow = started["flow"]
    with pytest.raises(HTTPException) as exc:
        _run(routes.login_callback(
            "wasm-trae", {"flow": flow, "url": "http://127.0.0.1:1/authorize?isRedirect"},
            user=None))
    assert "没有授权码" in str(exc.value.detail)
    _run(routes.login_cancel("wasm-trae", {"flow": flow}))


def _run(coro):
    """在同步测试里跑一个路由协程（路由本身不依赖应用生命周期）。"""
    import asyncio
    return asyncio.run(coro)