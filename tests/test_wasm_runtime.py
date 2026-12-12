"""Agent2API WASM 插件宿主（自研）端到端测试。

用真实 ``zcode.wasm`` 验证 ABI 与宿主实现：装载、握手、模型、账号视图、
签到、能力边界。没有 Node 或没有本机插件时整组跳过。

这组测试**不依赖 Agent2API 进程**——它验证的是我们自己写的
``plugin_runtime/wasm/host.mjs``：插件由我们加载、宿主方法由我们实现。
"""
import json
import shutil
import time
from pathlib import Path

import pytest

from app import config, db
from app import plugin_paths
from app.plugin_runtime.wasm import registry as wasm_registry
from app.plugin_runtime.wasm.runtime import runtime as wasm_runtime

# 本机 Agent2API 安装的官方插件（只读使用，不修改）
_LOCAL_PLUGINS = Path.home() / ".agent2api" / "plugins"


def _is_pack(path: Path) -> bool:
    return path.is_dir() and (path / "pack.json").is_file() and bool(
        list(path.glob("*.wasm")))


def _find_real_plugin() -> Path | None:
    """找一个真实的官方 wasm 插件目录（含 pack.json + *.wasm）。

    跳过 ``.staging`` 之类的点目录（安装中间态，可能被清理），并优先
    正式版而非 ``-beta``：测试用的凭证形态要能对上插件声明。
    """
    if not _LOCAL_PLUGINS.is_dir():
        return None
    for child in sorted(_LOCAL_PLUGINS.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        versions = sorted((p for p in child.iterdir() if p.is_dir()),
                          reverse=True)
        stable = [v for v in versions if "-" not in v.name]
        for candidate in stable + versions:
            if _is_pack(candidate):
                return candidate
    return None


def _find_plugin_for(provider: str) -> Path | None:
    """按 provider 关键字找一个真实的 wasm 插件目录（用于针对性回归）。"""
    if not _LOCAL_PLUGINS.is_dir():
        return None
    for child in sorted(_LOCAL_PLUGINS.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if provider not in child.name:
            continue
        versions = sorted((p for p in child.iterdir() if p.is_dir()),
                          reverse=True)
        for candidate in versions:
            if _is_pack(candidate):
                return candidate
    return None


REAL_PLUGIN = _find_real_plugin()
pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or REAL_PLUGIN is None,
    reason="需要 Node 与本机已装的 Agent2API wasm 插件")


@pytest.fixture
def wasm_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "WASM_RUNTIME_PORT", 0)
    monkeypatch.setattr(config, "WASM_RUNTIME_AUTOSTART", False)
    # hostcall 诊断通道只在调试模式开放，自检要用它
    monkeypatch.setattr(config, "WASM_RUNTIME_DEBUG", True)
    db._local = type(db._local)()
    db.init_db()
    wasm_runtime.reset_for_tests()
    try:
        yield root
    finally:
        wasm_runtime.stop()


def test_read_pack_parses_real_manifest(wasm_env):
    """真实 pack.json / wasm.json 应被解析成可用记录。"""
    pack = wasm_runtime.read_pack(REAL_PLUGIN)
    assert pack is not None
    assert pack["provider"]
    assert pack["abi"] == 1
    assert Path(pack["wasmPath"]).is_file()
    # 官方包都声明了 origins（宿主据此做域名白名单）
    assert pack["origins"], "官方插件应声明 origins"
    assert all(o.startswith("https://") for o in pack["origins"])


def test_officeace_account_origin_reaches_host_config(wasm_env):
    """账号委托来源（http.account-origin.v1）必须从 wasm.json 送到宿主。

    OfficeAce 的额度/签到走 ``http.open_account``，目标基址按账号下发；
    声明没送到宿主时插件只能报「账号网关请求未完成」，两个按钮一起坏。
    """
    plugin = _find_plugin_for("officeace")
    if plugin is None:
        pytest.skip("需要本机已装的 officeace wasm 插件")
    record = wasm_runtime.install_from_dir(plugin)
    origin = record.get("accountOrigin")
    assert isinstance(origin, dict), record
    assert origin["secret_field"] == "baseUrl"
    assert origin["base_path"] == "/v2"
    assert origin["host_suffix"].startswith(".")
    assert origin["routes"]

    entry = next((item for item in wasm_runtime._enabled_plugins()
                  if item["provider"] == record["provider"]), None)
    assert entry is not None
    assert entry["accountOrigin"] == origin


def test_http_open_account_is_host_side_and_validates_origin(wasm_env):
    """``http.open_account`` 必须由宿主生成 URL，不能继续回 unsupported。

    这里不访问网络：缺凭据与来源域名不符都应该在出站前被宿主拒绝，
    证明方法已经落地且账号来源校验生效。
    """
    plugin = _find_plugin_for("officeace")
    if plugin is None:
        pytest.skip("需要本机已装的 officeace wasm 插件")
    record = wasm_runtime.install_from_dir(plugin)
    assert wasm_runtime.start()["running"] is True
    provider = record["provider"]
    wasm_runtime.invoke(provider, "ping", {"account": "default"})

    missing = wasm_runtime.hostcall(provider, "http.open_account", {
        "method": "GET", "path": "/v1/subscription", "headers": {},
    })
    assert (missing.get("error") or {}).get("code") == \
        "account_origin_authorization_required"

    wasm_runtime.set_account(provider, "default",
                             {"baseUrl": "https://evil.example.com/v2"})
    forbidden = wasm_runtime.hostcall(provider, "http.open_account", {
        "method": "GET", "path": "/v1/subscription", "headers": {},
    })
    assert (forbidden.get("error") or {}).get("code") == "origin_forbidden"


def test_install_and_registry(wasm_env):
    """安装 → 登记表 → 可再次读出；卸载后目录消失。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert Path(record["wasmPath"]).is_file()
    installed = wasm_registry.get_installed(record["id"])
    assert installed is not None
    assert installed["provider"] == record["provider"]

    # 重复安装是幂等的
    again = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert again["id"] == record["id"]
    assert len(wasm_registry.list_installed()) == 1

    assert wasm_runtime.uninstall(record["id"]) is True
    assert wasm_registry.list_installed() == []


def test_host_boots_and_handshakes(wasm_env):
    """自研宿主能加载真实 wasm 并完成 init 握手。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    status = wasm_runtime.start()
    assert status["running"] is True, status
    assert status["providers"] == 1
    assert status["ready"] == 1

    view = wasm_runtime.provider(record["provider"])
    assert view is not None
    assert view["ready"] is True
    assert view["error"] == ""
    # 官方 provider 包至少有 auth + models
    assert "auth" in view["capabilities"]
    assert "models" in view["capabilities"]
    # 插件声明的登录方式必须透出给前端（否则添加账号只会剩粘贴框）
    assert isinstance(view["loginMethods"], list)
    assert view["loginMethods"], "官方插件都会声明 login_methods"
    for method in view["loginMethods"]:
        assert method["kind"]
        assert isinstance(method["index"], int)


def test_models_list_returns_real_catalog(wasm_env):
    """models.list 走插件静态表，返回真实模型清单。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    secret = {"type": "oauth", "access": "probe-access", "refresh": "probe-refresh",
              "expires": int(time.time() * 1000) + 3_600_000,
              "accountId": "probe@example.com"}
    reply = wasm_runtime.invoke(record["provider"], "models.list",
                                {"secret": secret})
    assert "error" not in reply, reply
    models = (reply.get("result") or {}).get("models") or []
    assert models, "插件应返回模型清单"
    ids = [m.get("id") if isinstance(m, dict) else m for m in models]
    assert all(ids)


def test_account_view_accepts_secret(wasm_env):
    """account.view 是纯函数：给 secret 就能算出公开视图。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    secret = {"type": "oauth", "access": "probe-access", "refresh": "probe-refresh",
              "expires": int(time.time() * 1000) + 3_600_000,
              "accountId": "probe@example.com"}
    reply = wasm_runtime.invoke(record["provider"], "account.view",
                                {"secret": secret})
    assert "error" not in reply, reply
    view = reply.get("result")
    assert isinstance(view, dict)
    # 公开视图里绝不能回显完整凭证
    dumped = json.dumps(view, ensure_ascii=False)
    assert "probe-access" not in dumped


def test_checkin_claim_reaches_plugin(wasm_env):
    """checkin.claim 会被插件真实执行（返回它自己的业务结论）。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    secret = {"type": "oauth", "access": "probe-access", "refresh": "probe-refresh",
              "expires": int(time.time() * 1000) + 3_600_000,
              "accountId": "probe@example.com"}
    reply = wasm_runtime.invoke(record["provider"], "checkin.claim",
                                {"secret": secret})
    # 插件要么返回 result（业务结论），要么返回 error（未登录等）；
    # 两者都说明调用真的到达了插件，而不是宿主拒绝。
    assert isinstance(reply, dict)
    assert "result" in reply or "error" in reply
    if "error" in reply:
        # 宿主不该把「未实现」当业务错误
        assert reply["error"].get("code") != "no_method"


def test_unsupported_capability_is_refused(wasm_env):
    """高危能力一律拒绝：读本机凭据、拉进程、协议互转。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    for method in ("desktop.credentials.read", "desktop.launch.context",
                   "protocol.request", "verification.lease.open"):
        reply = wasm_runtime.invoke(record["provider"], method, {})
        assert isinstance(reply, dict)
        if "error" in reply:
            code = (reply["error"] or {}).get("code")
            assert code in ("unsupported", "no_method"), (method, reply)


def test_protocol_stream_host_methods_are_wired(wasm_env):
    """conversation 插件用 protocol.open/push/close 做 SSE 透传。

    这些不是 unsupported：没有活动调用时也应返回调用上下文错误，而不是
    ``unsupported``，否则 OfficeAce 会在发上游请求前直接失败。
    """
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    provider = record["provider"]
    for method in ("protocol.open", "protocol.push", "protocol.close"):
        reply = wasm_runtime.hostcall(provider, method, {})
        code = (reply.get("error") or {}).get("code")
        assert code not in ("unsupported", "no_method"), (method, reply)
        assert code in ("bad_context", "forbidden", "bad_params"), \
            (method, reply)


def test_account_storage_roundtrip(wasm_env):
    """账号落宿主存储，插件可通过 account.get 读到。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    secret = {"type": "oauth", "access": "stored-access",
              "expires": int(time.time() * 1000) + 3_600_000}
    wasm_runtime.set_account(record["provider"], "default", secret,
                             {"name": "测试账号"})
    rows = wasm_runtime.get_accounts(record["provider"])
    assert len(rows) == 1
    assert rows[0]["id"] == "default"
    assert rows[0]["hasCredentials"] is True
    # 落盘
    raw = json.loads(plugin_paths.wasm_accounts_path().read_text(encoding="utf-8"))
    assert raw[record["provider"]]["default"]["access"] == "stored-access"


def test_state_envelope_matches_official_shape(wasm_env):
    """``state.*`` 必须回官方信封，插件按 serde 解析这个形状。

    缺了 ``revision``/``compatible`` 会被插件判成「状态快照格式无效」，
    所以这里锁死信封字段而不是裸值。
    """
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    provider = record["provider"]

    empty = wasm_runtime.hostcall(provider, "state.get",
                                  {"account": "default", "key": "probe",
                                   "scope": "account", "schema": 1})
    view = empty.get("result") or {}
    assert view["revision"] == 0
    assert view["value"] is None
    assert view["compatible"] is True

    first = wasm_runtime.hostcall(provider, "state.compare_exchange", {
        "account": "default", "key": "probe", "scope": "account", "schema": 1,
        "revision": 0, "value": {"models": {"m1": {}}},
    })
    assert (first.get("result") or {}).get("updated") is True
    revision = first["result"]["revision"]
    assert revision > 0

    read = wasm_runtime.hostcall(provider, "state.get",
                                 {"account": "default", "key": "probe",
                                  "scope": "account", "schema": 1})
    got = read.get("result") or {}
    assert got["revision"] == revision
    assert got["value"] == {"models": {"m1": {}}}
    assert got["compatible"] is True

    # 版本过期 → 拒绝写，插件重读后重试
    stale = wasm_runtime.hostcall(provider, "state.compare_exchange", {
        "account": "default", "key": "probe", "scope": "account", "schema": 1,
        "revision": 0, "value": {"models": {}},
    })
    assert (stale.get("result") or {}).get("updated") is False


def test_catalog_get_returns_null_before_first_refresh(wasm_env):
    """``catalog.get`` 没有快照时回 null，插件据此走远程刷新。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    reply = wasm_runtime.hostcall(record["provider"], "catalog.get",
                                  {"account": "default"})
    assert "error" not in reply, reply
    assert reply.get("result") is None


def test_ledger_and_lock_are_wired(wasm_env):
    """台账与账号锁：插件里这两种能力都有真实调用。"""
    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    provider = record["provider"]

    put = wasm_runtime.hostcall(provider, "ledger.put", {
        "account": "default", "kind": "dailyCheckin",
        "value": {"date": "2026-12-07"},
    })
    assert "error" not in put, put
    got = wasm_runtime.hostcall(provider, "ledger.get", {
        "account": "default", "kind": "dailyCheckin",
    })
    assert (got.get("result") or {}).get("date") == "2026-12-07"

    acquired = wasm_runtime.hostcall(provider, "lock.acquire",
                                     {"account": "default"})
    assert "error" not in acquired, acquired
    lock_id = acquired.get("result")
    assert isinstance(lock_id, str) and lock_id.startswith("lock-")
    released = wasm_runtime.hostcall(provider, "lock.release",
                                     {"account": "default", "id": lock_id})
    assert "error" not in released, released
    # 释放后必须能再次拿到：曾经把 "account" 当成锁 id 返回，插件 Drop 时
    # 传回 "account" 却匹配不到真正的 owner，锁永远不释放，后续签到/续期全卡死。
    again = wasm_runtime.hostcall(provider, "lock.acquire",
                                  {"account": "default"})
    assert "error" not in again, again
    again_id = again.get("result")
    assert isinstance(again_id, str) and again_id.startswith("lock-")
    assert again_id != lock_id
    wasm_runtime.hostcall(provider, "lock.release",
                          {"account": "default", "id": again_id})


def test_platform_maps_from_installed_plugin(wasm_env):
    """装好的 wasm provider 变成一等平台（与本仓库平台同源）。"""
    from app import platforms as registry
    from app.platforms import installed as platform_installed
    from app.platforms._registry import reset_cache
    from app.plugin_market import service

    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    service.reconcile_plugin_platforms()
    reset_cache()

    key = f"wasm-{record['provider']}"
    assert key in (platform_installed.load_installed() or [])
    p = registry.get(key)
    assert p is not None
    assert p.spec.extra["pluginRuntime"] == "wasm"
    assert p.spec.extra["pluginProvider"] == record["provider"]
    assert p.spec.client_class == "app.plugin_runtime.wasm.bridge:WasmClient"
    assert p.spec.proxy_module == "app.plugin_runtime.wasm.bridge"
    # 平台图标：有品牌 logo 就用静态文件，没有也要落到一个**真实存在**的
    # glyph（曾经 glyph="cpu" 没在图标表里注册，整列 WASM 平台是空图标）。
    assert p.spec.glyph == "cpu"
    if p.spec.logo:
        logos = Path(__file__).resolve().parent.parent / "static" / "logos"
        assert (logos / p.spec.logo).is_file(), p.spec.logo
    else:
        assert p.spec.glyph, "无 logo 时必须回退到 glyph"


def test_install_from_zip_finds_pack_json(wasm_env):
    """zip 安装按 ``pack.json`` 定位包根，不要求 Magpie 的 package.json。

    wasm provider 包与 Magpie 包是两套格式：用 Magpie 的定位规则会把
    合法包判成「插件包里没找到 package.json」。
    """
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in REAL_PLUGIN.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(REAL_PLUGIN))
    record = wasm_runtime.install_from_zip(buf.getvalue())
    assert Path(record["wasmPath"]).is_file()
    assert record["provider"]
    assert wasm_registry.get_installed(record["id"]) is not None


def test_platform_checkin_capability_follows_plugin(wasm_env):
    """``hasCheckin`` 取自插件握手申报的能力位，不是硬编码。

    zcode 已停掉每日签到、autoclaw 仍有：两者装在一起时，能力位必须分开。
    """
    from app.plugin_runtime.wasm import dynamic as wasm_dynamic

    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    caps = wasm_runtime.runtime_capabilities()
    assert record["provider"] in caps
    # 能力位来自运行时视图，至少要有 auth / models
    assert "auth" in caps[record["provider"]]
    assert "models" in caps[record["provider"]]

    specs = {s.key: s for s in wasm_dynamic.build_specs([])}
    key = f"wasm-{record['provider']}"
    assert key in specs
    expected = "checkin" in caps[record["provider"]]
    assert specs[key].has_checkin is expected


def test_internal_account_lookup_uses_invocation_account(wasm_env):
    """插件内部发 ``account.get {}``（不带 account）时按本次调用的账号解析。

    多账号下插件查额度 / 签到都走这条无参调用；宿主若永远回 ``default``，
    所有账号会读到同一份凭证，额度和签到结果全错。用 zcode 实测：只给
    ``account``、不给 ``secret`` 时它会去宿主存储按当前账号取凭证。
    """
    plugin = _find_plugin_for("zcode")
    if plugin is None or shutil.which("node") is None:
        pytest.skip("需要本机已装的 zcode wasm 插件")
    record = wasm_runtime.install_from_dir(plugin)
    assert wasm_runtime.start()["running"] is True
    provider = record["provider"]
    wasm_runtime.set_account(provider, "accA", {"accessToken": "AT-A"},
                             {"name": "A"})
    wasm_runtime.set_account(provider, "accB", {"accessToken": "AT-B"},
                             {"name": "B"})

    # 只给 account、不给 secret：插件必须自己去宿主存储按当前账号取凭证
    wasm_runtime.invoke(provider, "models.list", {"account": "accB"})

    log = wasm_runtime.log_path().read_text(encoding="utf-8", errors="replace")
    lines = [l for l in log.splitlines() if "account.get {}" in l]
    assert lines, "插件应触发 account.get {}（多账号额度/签到依赖它）"
    assert any('"id":"accB"' in l for l in lines), lines[-5:]


def test_claims_capability_maps_to_platform(wasm_env):
    """插件的 ``claims`` 能力位要映射到平台 extra，前端据此显示领取入口。"""
    from app.plugin_runtime.wasm import dynamic as wasm_dynamic

    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    caps = wasm_runtime.runtime_capabilities()
    specs = {s.key: s for s in wasm_dynamic.build_specs([])}
    key = f"wasm-{record['provider']}"
    assert key in specs
    expected = "claims" in caps[record["provider"]]
    assert bool(specs[key].extra.get("claims")) is expected


def test_wasm_platform_uses_dedicated_auth_type(wasm_env):
    """WASM 平台鉴权类型固定为 ``wasm``，前端走专用粘贴+校验面板。"""
    from app.plugin_runtime.wasm import dynamic as wasm_dynamic

    record = wasm_runtime.install_from_dir(REAL_PLUGIN)
    assert wasm_runtime.start()["running"] is True
    specs = {s.key: s for s in wasm_dynamic.build_specs([])}
    spec = specs[f"wasm-{record['provider']}"]
    assert spec.auth is not None and spec.auth.type == "wasm"


def test_parse_usage_normalizes_plugin_shapes():
    """额度归一：windows / 顶层 remaining / 无数据 三种形态。"""
    from app.plugin_runtime.wasm.bridge import parse_usage

    windows = parse_usage({"wasm": {
        "plan": "coding-plan",
        "windows": [
            {"name": "5h", "used": 20, "limit": 100},
            {"name": "week", "used": 50, "limit": 200},
        ],
    }})
    assert windows["ok"] is True
    assert windows["remaining"] == 80 + 150
    assert windows["capacity"] == 300
    assert windows["plan"] == "coding-plan"

    top = parse_usage({"wasm": {"remaining": 42.5, "total": 100}})
    assert top["ok"] is True and top["remaining"] == 42.5

    # 没有可识别结构 → 查不到，不能伪造 0
    empty = parse_usage({"wasm": {"message": "未配置查询凭据"}})
    assert empty["ok"] is False
    assert "未配置" in empty["error"]

    err = parse_usage({"wasm": {"error": {"message": "登录态失效"}}})
    assert err["ok"] is False
    assert "登录态失效" in err["error"]
