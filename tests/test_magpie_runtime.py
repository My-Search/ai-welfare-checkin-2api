"""Magpie sidecar 端到端：加载包 / 鉴权 / 模型 / 对话 / 用量 / 签到 / 经反代编排。

用本机 Node（Bun 可选）跑一个无网络的 fixture 插件；插件自己的 fetch 直接返回
Anthropic 形态的固定响应，测试只验证宿主适配层。没有 Node 时整组跳过。
"""
import asyncio
import json
import shutil
import time

import httpx
import pytest

from app import config, db, plugin_paths
from app.core import secrets
from app.core.jsonfile import read_json
from app.plugin_market import service
from app.plugin_runtime.errors import PluginRuntimeError
from app.plugin_runtime.magpie import registry as magpie_registry
from app.plugin_runtime.magpie.runtime import runtime

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="需要 Node 运行 Magpie sidecar")

PLUGIN_JS = r'''
export async function FixturePlugin({ client, magpie } = {}) {
  return {
    config(cfg) {
      cfg.provider ??= {}
      cfg.provider.fixture = {
        name: "Fixture", npm: "@ai-sdk/anthropic",
        api: "https://fixture.invalid/v1",
        models: { "fixture-model": { name: "Fixture Model", rate: 0.75 } },
      }
    },
    provider: {
      id: "fixture",
      async models(provider, { auth } = {}) {
        return { ...provider.models, "fixture-live": { name: "Live" } }
      },
    },
    "chat.headers": async (input, output) => {
      output.headers["x-fixture-session"] = "yes"
    },
    auth: {
      provider: "fixture",
      methods: [
        { type: "api", label: "API key",
          prompts: [{ type: "select", key: "site", options: [{ label: "A", value: "a" }] }] },
        { type: "oauth", label: "Fake OAuth",
          async authorize() {
            return {
              url: "https://example.com/login",
              instructions: "fake",
              method: "auto",
              async callback() {
                return { type: "success", refresh: "{}", access: "oauth-token",
                         expires: 0, accountId: "fake@example.com" }
              },
            }
          } },
      ],
      async loader(getAuth, provider) {
        const auth = await getAuth()
        if (!auth?.key) throw new Error("no key")
        return {
          baseURL: "https://fixture.invalid/v1",
          apiKey: auth.key,
          async fetch(input, init) {
            const url = input instanceof Request ? input.url : String(input)
            if (!url.endsWith("/messages")) {
              return new Response(JSON.stringify({ error: { message: "bad url " + url } }),
                                  { status: 404 })
            }
            const body = JSON.parse(init.body)
            if (body.stream) {
              const sse =
                'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","content":[],"model":"' + body.model + '","usage":{"input_tokens":5,"output_tokens":1}}}\n\n' +
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n' +
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n' +
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n' +
                'event: message_stop\ndata: {"type":"message_stop"}\n\n'
              return new Response(sse, { status: 200,
                headers: { "content-type": "text/event-stream" } })
            }
            return new Response(JSON.stringify({
              id: "m1", type: "message", role: "assistant", model: body.model,
              content: [{ type: "text", text: "hello" }],
              stop_reason: "end_turn",
              usage: { input_tokens: 5, output_tokens: 3 },
            }), { status: 200, headers: { "content-type": "application/json" } })
          },
        }
      },
      async usage() { return { plan: "fixture", windows: [{ name: "day", used: 1, limit: 10 }] } },
      async checkin() { return { outcome: "success", message: "ok" } },
    },
  }
}
'''


@pytest.fixture
def magpie_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "MAGPIE_RUNTIME_PORT", 0)
    db.reset_connections()
    db.init_db()

    pkg = plugin_paths.magpie_plugins_dir() / "fixture"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({
        "name": "fixture-plugin", "version": "1.0.0",
        "type": "module", "main": "./index.mjs",
    }), encoding="utf-8")
    (pkg / "index.mjs").write_text(PLUGIN_JS, encoding="utf-8")
    magpie_registry.put_installed("magpie:fixture-plugin", {
        "id": "magpie:fixture-plugin",
        "name": "fixture-plugin",
        "title": "Fixture",
        "version": "1.0.0",
        "runtime": "magpie",
        "source": "magpie",
        "providers": ["fixture"],
        "capabilities": ["auth", "models", "chat", "usage", "checkin"],
        "permissions": ["network"],
        "enabled": True,
        "path": "magpie/plugins/fixture",
        "manifest": {"entries": ["index.mjs"], "main": "./index.mjs"},
    })
    try:
        yield root
    finally:
        runtime.stop()


def _post(port, key, path, body, timeout=20):
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        return client.post(f"http://127.0.0.1:{port}{path}",
                           headers={"Authorization": f"Bearer {key}"}, json=body)


def test_runtime_provider_auth_models_chat_usage(magpie_env):
    status = runtime.start()
    assert status["running"] is True, status
    assert status["providers"] == 1

    providers = runtime.providers()
    assert providers[0]["id"] == "fixture"
    assert "auth" in providers[0]["capabilities"]
    assert "chat" in providers[0]["capabilities"]
    assert providers[0]["auth"]["configured"] is False

    auth = runtime.auth_method("fixture", 0, {"key": "k", "site": "a"})
    assert auth["auth"]["hasKey"] is True
    assert auth["auth"]["metadata"] == {"site": "a"}

    models = runtime.models("fixture")
    assert models["models"] == [
        {"id": "fixture-model", "name": "Fixture Model", "rate": 0.75},
        {"id": "fixture-live", "name": "Live"},
    ]

    port = runtime.gateway_meta()["port"]
    key = runtime.gateway_key()
    with httpx.Client(timeout=10, trust_env=False) as client:
        listed = client.get(f"http://127.0.0.1:{port}/v1/models",
                            headers={"Authorization": f"Bearer {key}"})
    assert listed.status_code == 200
    ids = [m["id"] for m in listed.json()["data"]]
    assert ids == ["fixture/fixture-model", "fixture/fixture-live"]
    # 倍率与显示名经 sidecar 透传到 /v1/models
    fixture_entry = next(m for m in listed.json()["data"]
                         if m["id"] == "fixture/fixture-model")
    assert fixture_entry["name"] == "Fixture Model"
    assert fixture_entry["rate"] == 0.75
    live_entry = next(m for m in listed.json()["data"]
                      if m["id"] == "fixture/fixture-live")
    assert "rate" not in live_entry
    resp = _post(port, key, "/v1/chat/completions", {
        "model": "fixture/fixture-model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["choices"][0]["message"]["content"] == "hello"
    assert data["usage"]["total_tokens"] == 8

    stream = _post(port, key, "/v1/chat/completions", {
        "model": "fixture/fixture-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert stream.status_code == 200
    assert '"content":"hello"' in stream.text
    assert "data: [DONE]" in stream.text

    assert runtime.usage("fixture")["result"]["plan"] == "fixture"
    assert runtime.checkin("fixture")["result"]["outcome"] == "success"


def test_runtime_oauth_flow(magpie_env):
    assert runtime.start()["running"] is True
    started = runtime.auth_method("fixture", 1, {})
    assert started["flowId"]
    assert started["url"] == "https://example.com/login"
    status = {}
    for _ in range(30):
        status = runtime.flow(started["flowId"])
        if status["status"] != "pending":
            break
        time.sleep(0.2)
    assert status["status"] == "success", status
    provider = runtime.providers()[0]
    assert provider["auth"]["configured"] is True
    assert provider["auth"]["current"]["accountId"] == "fake@example.com"
    assert provider["auth"]["current"]["type"] == "oauth"


def test_magpie_gateway_connects_to_custom_provider_and_proxy(magpie_env):
    """完整链路：目录 → sidecar → 自定义提供商 → 既有 /v1 反代编排。"""
    result = service.connect_magpie_gateway("u1")
    assert result["provider"]["slug"] == "magpie-runtime"
    assert result["providers"] == ["fixture"]
    # 重复「接入」是幂等的：不新建提供商/账号
    again = service.connect_magpie_gateway("u1")
    assert again["provider"]["id"] == result["provider"]["id"]
    assert len(db.list_accounts("u1")) == 1
    runtime.auth_method("fixture", 0, {"key": "k"})

    key = "sk-market-test"
    db.create_api_key("u1", "market", key)
    from app.services.proxy import service as proxy

    outcome = asyncio.run(proxy.chat_completions(
        {"model": "magpie-runtime/fixture/fixture-model",
         "messages": [{"role": "user", "content": "hi"}],
         "stream": False},
        {},
        {"user_id": "u1", "id": "k1", "name": "market", "key": key},
    ))
    message = outcome["result"]["choices"][0]["message"]
    assert message["content"] == "hello"
    assert message["role"] == "assistant"


def test_magpie_known_provider_has_brand_logo():
    from app.plugin_runtime.dynamic import brand_logo

    assert brand_logo({"title": "Trae"}, "trae-cn") == "trae.svg"
    assert brand_logo({"title": "Trae"}, "trae-global") == "trae.svg"
    assert brand_logo({"title": "MiniMax Code"}, "minimax-code") == "minimax.svg"
    assert brand_logo({"title": "Unknown"}, "unknown-provider") == ""


def test_magpie_brand_logo_not_shadowed_by_opencode_package_name():
    """社区插件包名统一是 @magpie-community/opencode-<品牌>-auth，
    不能因为包名含 opencode 就把 autoclaw / workbuddy / deveco 都判成 opencode.svg。"""
    from app.plugin_runtime.dynamic import brand_logo

    autoclaw = {"title": "AutoClaw", "name": "@magpie-community/opencode-autoclaw-auth"}
    assert brand_logo(autoclaw, "autoclaw") == "autoclaw.png"
    assert brand_logo(autoclaw, "autoclaw-cn") == "autoclaw.png"

    workbuddy = {"title": "WorkBuddy", "name": "@magpie-community/opencode-workbuddy-auth"}
    assert brand_logo(workbuddy, "workbuddy") == "workbuddy.svg"
    assert brand_logo(workbuddy, "workbuddy-ai") == "workbuddy.svg"

    deveco = {"title": "DevEco Code", "name": "@magpie-community/opencode-deveco-auth"}
    assert brand_logo(deveco, "deveco") == "deveco.svg"

    opencode = {"title": "OpenCode", "name": "@magpie-community/opencode-auth"}
    assert brand_logo(opencode, "opencode") == "opencode.svg"


def test_magpie_auth_slots_import_idempotently(magpie_env):
    """授权槽位显式导入账号；重复导入不重复建，删号后需显式再导入。"""
    from app import platforms as registry
    from app.platforms import installed as platform_installed
    from app.platforms._registry import reset_cache
    from app.plugin_runtime.magpie import accounts as magpie_accounts

    reset_cache()
    service.reconcile_plugin_platforms()
    assert "magpie-fixture" in (platform_installed.load_installed() or [])
    assert registry.get("magpie-fixture") is not None

    assert runtime.start()["running"] is True
    runtime.auth_method("fixture", 0, {"key": "k", "site": "a"})
    first = magpie_accounts.import_provider(
        "fixture", "u1", enable_existing=True)
    assert first and first[0]["created"] is True
    accounts = [a for a in db.list_accounts("u1") if a["platform"] == "magpie-fixture"]
    assert len(accounts) == 1

    again = magpie_accounts.import_provider(
        "fixture", "u1", enable_existing=True)
    assert again and again[0]["created"] is False
    assert len([a for a in db.list_accounts("u1")
                if a["platform"] == "magpie-fixture"]) == 1

    # 数据库是账号真相：删除后不会被后台扫描复活；显式导入可重建。
    db.delete_account(accounts[0]["id"], "u1")
    assert [a for a in db.list_accounts("u1")
            if a["platform"] == "magpie-fixture"] == []
    repaired = magpie_accounts.import_provider(
        "fixture", "u1", enable_existing=True)
    assert repaired and repaired[0]["created"] is True


def test_magpie_provider_is_first_class_platform(magpie_env):
    """装好的 Magpie provider 必须与本仓库平台同源：注册表/账号/模型/反代。"""
    from app import platforms as registry
    from app.platforms import installed as platform_installed
    from app.platforms._registry import reset_cache

    reset_cache()
    service.reconcile_plugin_platforms()
    assert "magpie-fixture" in (platform_installed.load_installed() or [])

    p = registry.get("magpie-fixture")
    assert p is not None
    assert p.spec.extra["pluginRuntime"] == "magpie"
    assert p.spec.extra["pluginProvider"] == "fixture"
    assert p.token_field == "accessToken"
    assert p.spec.auth.type == "magpie"

    assert runtime.start()["running"] is True
    runtime.auth_method("fixture", 0, {"key": "k"})
    # 市场「鉴权」后的最后一公里：已有授权 → 账号（幂等）
    from app.routers.magpie_accounts_router import import_current_auth

    imported = asyncio.run(import_current_auth(
        "magpie-fixture", {"name": "Fixture 主号"}, {"id": "u1"}))
    assert imported["created"] is True
    account_id = imported["accountId"]
    again = asyncio.run(import_current_auth(
        "magpie-fixture", {}, {"id": "u1"}))
    assert again["created"] is False and again["accountId"] == account_id

    from app.services.checkin_service import make_client

    client = make_client(db.get_account(account_id, "u1"))
    assert [m["id"] for m in client.fetch_models()] == ["fixture-model", "fixture-live"]
    usage = client.query_credits_detail()
    from app.plugin_runtime.magpie.bridge import parse_usage
    parsed = parse_usage(usage)
    assert parsed["remaining"] == 9.0

    key = "sk-magpie-platform"
    db.create_api_key("u1", "magpie", key)
    from app.services.proxy import service as proxy

    outcome = asyncio.run(proxy.chat_completions(
        {"model": "magpie-fixture/fixture-model",
         "messages": [{"role": "user", "content": "hi"}],
         "stream": False},
        {},
        {"user_id": "u1", "id": "k2", "name": "magpie", "key": key},
    ))
    assert outcome["result"]["choices"][0]["message"]["content"] == "hello"

# ---------------------------------------------------------------------------
# auth.refresh / method=code / auth.options / auth.icon
# ---------------------------------------------------------------------------
REFRESH_PLUGIN_JS = r'''
export async function RefreshPlugin({ client, magpie } = {}) {
  const calls = { refresh: 0, loaderAuth: [] }
  return {
    config(cfg) {
      cfg.provider ??= {}
      cfg.provider.refresher = {
        name: "Refresher", npm: "@ai-sdk/openai-compatible",
        api: "https://fixture.invalid/v1",
        models: { "r-model": { name: "R" } },
      }
    },
    provider: { id: "refresher" },
    auth: {
      provider: "refresher",
      icon: "https://example.com/refresher.png",
      options: [
        { key: "free_first", label: "Free first", default: true },
      ],
      refreshLead: 120000,
      async refresh(auth, providerId) {
        calls.refresh += 1
        return { access: "renewed-access", expires: Date.now() + 3600_000 }
      },
      async loader(getAuth) {
        const a = await getAuth()
        return {
          baseURL: "https://fixture.invalid/v1",
          apiKey: a?.access || "",
          async fetch() {
            return new Response(JSON.stringify({
              id: "r1", object: "chat.completion", model: "r-model",
              choices: [{ index: 0, finish_reason: "stop",
                message: { role: "assistant", content: "access=" + (a?.access || "") } }],
            }), { status: 200, headers: { "content-type": "application/json" } })
          },
        }
      },
      async import(text) {
        let parsed
        try { parsed = JSON.parse(text) } catch { return { type: "failed", error: "not json" } }
        const token = parsed.accessToken || parsed.access_token
        if (!token) return { type: "failed", error: "no token" }
        return { type: "success", key: token, access: token,
                 expires: Number(parsed.expiresIn || 3600) * 1000 + Date.now(),
                 accountId: parsed.email || "import@example.com" }
      },
      async usage() {
        const a = await client.auth.get({ path: { id: "refresher" } })
        return { plan: "fixture", windows: [{ name: "d", used: 1, limit: 10 }],
                 access: a?.access || "" }
      },
      methods: [
        {
          type: "oauth", label: "SMS code",
          async authorize() {
            return {
              url: "", instructions: "输入验证码", method: "code",
              async callback(code) {
                if (String(code) !== "654321") {
                  return { type: "failed", error: "验证码不对" }
                }
                return { type: "success", access: "code-access",
                         refresh: "r", expires: Date.now() + 3600_000,
                         accountId: "sms@example.com" }
              },
            }
          },
        },
        {
          type: "api", label: "Paste JWT",
          prompts: [{ type: "password", key: "jwt", message: "JWT" }],
          async authorize(inputs = {}) {
            if (!String(inputs.jwt || "").startsWith("eyJ")) {
              return { type: "failed", error: "bad jwt" }
            }
            return { type: "success", refresh: inputs.jwt, access: "jwt-access",
                     expires: Date.now() + 3600_000, accountId: "jwt@example.com" }
          },
        },
        {
          type: "oauth", label: "Loopback OAuth",
          async authorize() {
            const http = await import("node:http")
            let resolveWait
            const waiting = new Promise((resolve) => { resolveWait = resolve })
            const server = http.createServer((req, res) => {
              const u = new URL(req.url ?? "/", "http://127.0.0.1")
              if (u.pathname !== "/callback" || u.searchParams.get("code") !== "state-1") {
                res.writeHead(404); res.end("no"); return
              }
              res.writeHead(302, { Location: "https://example.com/success" }); res.end()
              resolveWait()
            })
            await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve))
            const port = server.address().port
            return {
              url: `https://example.com/apply?port=${port}&code=state-1`,
              instructions: "loopback login",
              method: "auto",
              async callback() {
                await waiting
                try { server.close() } catch {}
                return { type: "success", refresh: "loop-refresh", access: "loop-access",
                         expires: Date.now() + 3600_000, accountId: "loop@example.com" }
              },
            }
          },
        },
      {
          type: "oauth", label: "Desktop client",
          async authorize() {
            throw new Error("Open Fixture Desktop on this computer, sign in first.")
          },
        },
      ],
    },
  }
}
'''


@pytest.fixture
def refresh_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "MAGPIE_RUNTIME_PORT", 0)
    db.reset_connections()
    db.init_db()
    pkg = plugin_paths.magpie_plugins_dir() / "refresher"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({
        "name": "refresh-plugin", "version": "1.0.0",
        "type": "module", "main": "./index.mjs",
    }), encoding="utf-8")
    (pkg / "index.mjs").write_text(REFRESH_PLUGIN_JS, encoding="utf-8")
    magpie_registry.put_installed("magpie:refresh-plugin", {
        "id": "magpie:refresh-plugin", "name": "refresh-plugin",
        "title": "Refresher", "version": "1.0.0", "runtime": "magpie",
        "source": "magpie", "providers": ["refresher"],
        "capabilities": ["auth", "models", "chat", "usage"],
        "permissions": ["network"], "enabled": True,
        "path": "magpie/plugins/refresher",
        "manifest": {"entries": ["index.mjs"], "main": "./index.mjs"},
    })
    try:
        yield root
    finally:
        runtime.stop()


def test_magpie_refreshes_expiring_oauth_before_use(refresh_env):
    """auth.refresh + refreshLead：快过期的 oauth 应在用前续期并写回。"""
    assert runtime.start()["running"] is True
    runtime.set_auth("refresher", {
        "type": "oauth", "access": "old-access", "refresh": "r",
        # 1000ms 后过期，refreshLead=120000 → 必须触发续期
        "expires": int(time.time() * 1000) + 1000,
    })
    # 触发一次模型读取（内部先 ensureFreshAuth）
    runtime.models("refresher")
    stored = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["default"]
    assert stored["access"] == "renewed-access"
    assert stored["expires"] > time.time() * 1000

    # 续期后的 token 真的被 loader 拿到
    port = runtime.gateway_meta()["port"]
    key = runtime.gateway_key()
    resp = _post(port, key, "/v1/chat/completions", {
        "model": "refresher/r-model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status_code == 200
    assert "access=renewed-access" in json.dumps(resp.json(), ensure_ascii=False)


def test_magpie_does_not_refresh_fresh_token(refresh_env):
    """远未到期的 oauth 不应白白消费 refresh token。"""
    assert runtime.start()["running"] is True
    runtime.set_auth("refresher", {
        "type": "oauth", "access": "still-good", "refresh": "r",
        "expires": int(time.time() * 1000) + 3600_000,
    })
    runtime.models("refresher")
    stored = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["default"]
    assert stored["access"] == "still-good"


def test_magpie_code_method_accepts_submission(refresh_env):
    """method=code：验证码/回调必须能提交，且只消费一次。"""
    assert runtime.start()["running"] is True
    started = runtime.auth_method("refresher", 0, {}, account="acc1")
    assert started["method"] == "code"
    flow_id = started["flowId"]
    assert runtime.flow(flow_id)["acceptsCode"] is True

    bad = runtime.oauth_code(flow_id, "000000")
    assert bad["status"] == "failed"
    assert "验证码" in bad["error"]

    # 失败后 callback 已被消费，不能再提交
    with pytest.raises(PluginRuntimeError):
        runtime.oauth_code(flow_id, "654321")

    fresh = runtime.auth_method("refresher", 0, {}, account="acc2")
    ok = runtime.oauth_code(fresh["flowId"], "654321")
    assert ok["status"] == "success"
    stored = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["acc2"]
    assert stored["access"] == "code-access"


def test_magpie_key_asked_and_loopback_callback_relay(refresh_env):
    """对齐官方 Magpie：
    - api + password prompt + authorize → keyAsked，密钥由 prompt 提供并委托插件校验；
    - auto OAuth 回调到本机回环端口 → manualCallback/loopbackPorts，可粘贴浏览器地址由宿主重放。
    """
    assert runtime.start()["running"] is True
    methods = runtime.provider("refresher")["auth"]["methods"]
    assert methods[0]["keyAsked"] is False
    assert methods[1]["keyAsked"] is True
    assert any(m.get("label") == "Loopback OAuth" and m.get("type") == "oauth" for m in methods)

    # keyAsked：不额外传 API Key，插件 authorize 返回的 refresh/access 保存为 oauth
    saved = runtime.auth_method("refresher", 1, {"jwt": "eyJ.abc.def"}, account="acc-jwt")
    assert saved["ok"] is True
    stored = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["acc-jwt"]
    assert stored["type"] == "oauth"
    assert stored["refresh"] == "eyJ.abc.def"

    # 错误 JWT 由插件返回 failed → 400
    with pytest.raises(PluginRuntimeError) as ei:
        runtime.auth_method("refresher", 1, {"jwt": "not-a-jwt"}, account="acc-bad")
    assert "bad jwt" in str(ei.value)

    # loopback OAuth：授权 URL 里的 port= 被解析成可粘贴回调端口
    loop = runtime.auth_method("refresher", 2, {}, account="acc-loop")
    assert loop["method"] == "auto"
    assert loop["manualCallback"] is True
    assert len(loop["loopbackPorts"]) == 1
    port = loop["loopbackPorts"][0]
    flow_id = loop["flowId"]

    # 不属于本次登录的地址：保持 pending 并返回可重试原因
    bad = runtime.oauth_code(flow_id, "http://127.0.0.1:1/callback?code=state-1")
    assert bad["status"] == "pending"
    assert bad.get("retryable") is True
    assert "不属于本次登录" in bad.get("error", "")

    # 粘贴浏览器最终地址 → 宿主重放到本机端口 → 插件回调成功
    ok = runtime.oauth_code(
        flow_id, f"http://127.0.0.1:{port}/callback?code=state-1&tempToken=t")
    assert ok["status"] == "success", ok
    stored_loop = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["acc-loop"]
    assert stored_loop["type"] == "oauth"
    assert stored_loop["access"] == "loop-access"


def test_magpie_import_credential_and_local_precondition(refresh_env):
    """对齐 Agent2API：
    - auth.import 暴露虚拟「导入凭据」方式，粘贴 JSON 直接解析成凭证；
    - 插件声明「本机客户端未就绪」→ 错误带中文提示，并标记该方式 localOnly。
    """
    assert runtime.start()["running"] is True
    methods = runtime.provider("refresher")["auth"]["methods"]
    imported = next(m for m in methods if m.get("import"))
    assert imported["needsKey"] is False
    assert imported["type"] == "api"
    # api + password prompt + authorize：密钥来自 prompt，不需要单独 Key 框
    assert methods[1]["needsKey"] is False

    saved = runtime.auth_method(
        "refresher", imported["index"],
        {"key": '{"accessToken":"tok-1","expiresIn":3600,"email":"me@example.com"}'},
        account="acc-import")
    assert saved["ok"] is True
    stored = secrets.read_json(plugin_paths.magpie_auth_path(), {})["refresher"]["acc-import"]
    assert stored["key"] == "tok-1"
    assert stored["accountId"] == "me@example.com"

    # 非 JSON 文本按 API Key 处理（插件 import 报错后再按纯文本兜底）
    plain = runtime.auth_method("refresher", imported["index"], {"key": "sk-plain"},
                                account="acc-plain")
    assert plain["ok"] is True

    local = next(m for m in methods if m.get("label") == "Desktop client")
    with pytest.raises(PluginRuntimeError) as ei:
        runtime.auth_method("refresher", local["index"], {}, account="acc-local")
    assert "提示：" in str(ei.value)
    after = runtime.provider("refresher")["auth"]["methods"]
    assert next(m for m in after if m.get("label") == "Desktop client")["localOnly"] is True


def test_magpie_provider_options_roundtrip(refresh_env):
    """auth.options：声明可见、写入生效、只接受声明过的 key。"""
    assert runtime.start()["running"] is True
    view = runtime.provider("refresher")
    assert view["icon"] == "https://example.com/refresher.png"
    assert [o["key"] for o in view["auth"]["options"]] == ["free_first"]

    saved = runtime.set_provider_options("refresher",
                                         {"free_first": False, "bogus": True})
    assert saved["options"] == {"free_first": False}
    assert runtime.provider_options("refresher")["options"] == {"free_first": False}
    # 落独立文件，sidecar 重启后仍在
    persisted = read_json(plugin_paths.magpie_provider_options_path(), {})
    assert persisted == {"refresher": {"free_first": False}}


# ---------------------------------------------------------------------------
# input.magpie 环境（option / options / account / load / usage）
# ---------------------------------------------------------------------------
ENV_PLUGIN_JS = r'''
export async function EnvPlugin({ magpie } = {}) {
  return {
    config(cfg) {
      cfg.provider ??= {}
      cfg.provider.envprobe = {
        name: "Env", npm: "@ai-sdk/openai-compatible",
        api: "https://fixture.invalid/v1",
        models: { "m1": { name: "M1" } },
      }
    },
    provider: { id: "envprobe" },
    auth: {
      provider: "envprobe",
      // 合法声明：显式默认开 / 无默认（关）；后面几条应当被过滤掉
      options: [
        { key: "on_by_default", label: "On by default", default: true },
        { key: "off_by_default", label: "Off by default" },
        { key: "Bad Key", label: "invalid key" },
        { key: "no_label" },
      ],
      async usage() {
        let usageError = ""
        try {
          magpie.usage("envprobe", { kind: "text", model: "" })
        } catch (e) {
          usageError = String(e.message)
        }
        return {
          optionOn: magpie.option("envprobe", "on_by_default"),
          optionOff: magpie.option("envprobe", "off_by_default"),
          options: magpie.options("envprobe"),
          account: magpie.account("envprobe"),
          loads: magpie.load("envprobe", { "m1": 42, "neg": -5, "bad": "x" }),
          usageError,
          usage: magpie.usage("envprobe", { kind: "text", model: "m1", input: 7 }),
        }
      },
    },
  }
}
'''


@pytest.fixture
def env_env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "MAGPIE_RUNTIME_PORT", 0)
    db.reset_connections()
    db.init_db()
    pkg = plugin_paths.magpie_plugins_dir() / "envprobe"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({
        "name": "env-plugin", "version": "1.0.0",
        "type": "module", "main": "./index.mjs",
    }), encoding="utf-8")
    (pkg / "index.mjs").write_text(ENV_PLUGIN_JS, encoding="utf-8")
    magpie_registry.put_installed("magpie:env-plugin", {
        "id": "magpie:env-plugin", "name": "env-plugin", "title": "Env",
        "version": "1.0.0", "runtime": "magpie", "source": "magpie",
        "providers": ["envprobe"], "capabilities": ["auth", "models", "usage"],
        "permissions": ["network"], "enabled": True,
        "path": "magpie/plugins/envprobe",
        "manifest": {"entries": ["index.mjs"], "main": "./index.mjs"},
    })
    try:
        yield root
    finally:
        runtime.stop()


def test_magpie_environment_matches_official_semantics(env_env):
    """``input.magpie`` 与官方 pluginEnvironment 同语义。

    - ``option`` / ``options``：用户设过的用设过的，否则用插件声明的默认值；
      没写 ``default: true`` 的开关默认是关（不是「只要不是 false 就算开」）。
    - 声明的开关先规范化：非法 key / 没 label / 重复的都过滤掉。
    - ``account``：在某个 provider 的调用上下文里返回当前账号。
    - ``load``：上报模型负载，非数值项丢弃、数值夹到 0–10000，返回条目数；
      负载随后附在该 provider 的模型清单上（5 分钟内有效）。
    - ``usage``：校验字段，合法时返回 true 并记一条日志。
    """
    assert runtime.start()["running"] is True
    view = runtime.provider("envprobe")
    declared = view["auth"]["options"]
    assert [o["key"] for o in declared] == ["on_by_default", "off_by_default"]
    assert declared[0]["default"] is True and declared[0]["on"] is True
    assert declared[1]["default"] is False and declared[1]["on"] is False

    result = runtime.usage("envprobe", account="acc7")["result"]
    assert result["optionOn"] is True          # 声明默认开
    assert result["optionOff"] is False        # 没声明默认 → 关
    assert result["options"] == {"on_by_default": True, "off_by_default": False}
    assert result["account"] == "acc7"         # 调用上下文里的账号
    assert result["loads"] == 2                # m1 与 neg 收下，字符串值被丢弃
    assert result["usage"] is True
    assert result["usageError"]                 # 缺 model 的用量上报被拒
    # 负载挂在模型清单上（官方也是 5 分钟内有效）
    rows = {row["id"]: row for row in runtime.models("envprobe")["models"]}
    assert rows["m1"]["load"] == 42

    # 用户设过之后以用户值为准；非布尔值不收（开关只有开 / 关两态）
    saved = runtime.set_provider_options(
        "envprobe", {"on_by_default": False, "off_by_default": "yes"})
    assert saved["options"] == {"on_by_default": False}
    result = runtime.usage("envprobe", account="acc7")["result"]
    assert result["optionOn"] is False
    assert result["optionOff"] is False

    # 日志里能看到插件上报的用量（宿主只记日志，统计归平台层）
    log = runtime.log_path().read_text(encoding="utf-8", errors="replace")
    assert '"provider":"envprobe"' in log and '"kind":"text"' in log


# ---------------------------------------------------------------------------
# 真实官方包（zcode 0.1.80）：开关默认值必须与插件读到的一致
# ---------------------------------------------------------------------------
def test_real_zcode_package_treats_free_first_as_on_by_default(
        tmp_path, monkeypatch, real_zcode_magpie):
    """真实 zcode 包：``free_first`` 声明 ``default: true``，用户没动过就该是开。

    插件在每次请求里读 ``magpie.options(...).free_first !== false``；宿主若只回
    用户手动设过的值（不带默认），这个开关在界面上是开、插件那边却是关——
    用户以为在用免费额度，实际一直在花付费套餐。
    """
    from app.plugin_market import installer, model

    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", root / "t.db")
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", root / "plugin_market")
    monkeypatch.setattr(config, "MAGPIE_RUNTIME_PORT", 0)
    db.reset_connections()
    db.init_db()
    try:
        entry = model.MarketEntry(
            id="magpie:@magpie-community/opencode-zcode-auth",
            name="@magpie-community/opencode-zcode-auth", title="ZCode",
            version="0.1.80", source="magpie", runtime=model.RUNTIME_MAGPIE,
            providers=["zcode"], capabilities=["auth", "models"],
            permissions=["network"], compatibility=model.COMPAT_PARTIAL,
            installable=True,
            source_ref={
                "kind": "magpie",
                "package": "@magpie-community/opencode-zcode-auth",
                "version": "0.1.80", "file": "tgz/x.tgz",
                "integrity": "sha512-placeholder",
            })
        # 包是真包，完整性值换成它的真值（安装器会逐字节校验）
        from plugin_fixtures import MAGPIE_PINS

        entry.source_ref["integrity"] = MAGPIE_PINS[
            "@magpie-community/opencode-zcode-auth"]["integrity"]
        monkeypatch.setattr(installer, "_download", lambda url: real_zcode_magpie)
        record = installer.install(entry)
        assert record["version"] == "0.1.80"

        assert runtime.start()["running"] is True
        view = runtime.provider("zcode")
        assert view is not None
        options = {o["key"]: o for o in view["auth"]["options"]}
        assert options["free_first"]["default"] is True
        assert options["free_first"]["on"] is True

        # 关掉之后：宿主与插件读到的一致，且落盘（重启仍在）
        saved = runtime.set_provider_options("zcode", {"free_first": False})
        assert saved["declared"][0]["on"] is False
        persisted = read_json(plugin_paths.magpie_provider_options_path(), {})
        assert persisted["zcode"]["free_first"] is False
    finally:
        runtime.stop()

def test_magpie_auth_cache_is_encrypted_at_rest(refresh_env):
    """provider 鉴权（OAuth token）落盘是密文，重启后宿主仍能解密恢复。

    加密只在「存盘」这一层：宿主按进程环境里的密钥解密到内存，插件拿到的
    行为与之前完全一致；数据卷被拷走时看不到可直接冒用的 token。
    """
    assert runtime.start()["running"] is True
    runtime.set_auth("refresher", {
        "type": "oauth", "access": "SECRET-TOKEN", "refresh": "r",
        "expires": int(time.time() * 1000) + 3600_000,
    })
    path = plugin_paths.magpie_auth_path()
    sealed = path.read_text(encoding="utf-8")
    assert sealed.startswith(secrets.PREFIX)
    assert "SECRET-TOKEN" not in sealed
    assert secrets.read_json(path)["refresher"]["default"]["access"] == "SECRET-TOKEN"

    # 重启（新进程）后仍能解密出同一份鉴权
    runtime.stop()
    assert runtime.start()["running"] is True
    view = runtime.provider("refresher")
    assert view["auth"]["configured"] is True
    assert view["auth"]["current"]["hasKey"] is True
