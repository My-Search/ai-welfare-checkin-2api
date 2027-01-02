"""Free Code（freecode）平台外部插件纯逻辑回归（离线，不联网）。

覆盖：opencode.json 解析/缓存/安全约束、原生会话借用与会话池、连接探测、
桌面端拉起判定、OpenAI ⇄ Anthropic 协议转换（请求体/非流式/SSE 翻译）、
反代主链路（请求头模拟、turn 续期释放、403 轮换会话、429 限速等待重试、
muse-ember 降级、瞬态重试、配置热更新）、客户端/额度/鉴权路由与指南页。
"""
import asyncio
import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pytest

from app import config
from app.platforms.base import PlatformError

# 本包以外部插件形态分发（ext_plugins/freecode）；测试按宿主的 plugins.<key> 命名空间导入，
# 与安装到 DATA_DIR/plugins/freecode 后的真实导入路径一致。
_EXT_PLUGIN_ROOT = Path(__file__).resolve().parent.parent / "ext_plugins"
_NS_PARENT = Path(tempfile.mkdtemp(prefix="freecode-plugin-src-"))
(_NS_PARENT / "plugins").mkdir()
shutil.copytree(_EXT_PLUGIN_ROOT / "freecode", _NS_PARENT / "plugins" / "freecode",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
sys.path.insert(0, str(_NS_PARENT))
atexit.register(shutil.rmtree, _NS_PARENT, True)

from plugins.freecode import client as fc_client  # noqa: E402
from plugins.freecode import credits as fc_credits  # noqa: E402
from plugins.freecode import proxy as fc_proxy  # noqa: E402
from plugins.freecode import relay as fc_relay  # noqa: E402
from plugins.freecode import router as fc_router  # noqa: E402
from plugins.freecode import sessions as fc_sessions  # noqa: E402
from plugins.freecode import spec as fc_spec  # noqa: E402
from plugins.freecode import wire as W  # noqa: E402
from plugins.freecode.client import FreecodeClient  # noqa: E402
from plugins.freecode.proxy import UpstreamError  # noqa: E402

SESSION_HEX = "0123456789abcdef0123456789abcdef"
SESSION_A = f"ses_freecode_chat_{SESSION_HEX}"
SESSION_B = f"ses_freecode_chat_{'f' * 32}"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FREECODE_AUTOSTART", "0")
    monkeypatch.delenv("FREECODE_OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("FREECODE_SESSION_DB", raising=False)
    monkeypatch.delenv("FREECODE_EMBER_FALLBACK", raising=False)
    fc_relay.reset_reader()
    fc_relay.reset_process_cache()
    fc_sessions.reset_sessions()
    fc_proxy.reset_runtime_state()
    yield
    fc_relay.reset_reader()
    fc_sessions.reset_sessions()
    fc_proxy.reset_runtime_state()


# ---------------------------------------------------------------------------
# 夹具构造
# ---------------------------------------------------------------------------
def _opencode_dict(origin="http://127.0.0.1:43123", key="rk-secret", base_url=None,
                   models=None, account=None, with_settings=True) -> dict:
    model_map = models if models is not None else {
        "free": {
            "name": "Free X",
            "limit": {"context": 200000, "output": 32768},
            "capabilities": {"input": ["text"]},
        },
        "muse-ember": {"limit": {"context": 1000000, "output": 64000}},
        "gpt-astra": {"label": "Astra"},
        "BAD ID": {"name": "bad"},
    }
    providers = {"freecode": {"models": model_map}}
    if with_settings:
        providers["freecode"]["settings"] = {
            "baseURL": base_url if base_url is not None else f"{origin}/v1",
            "apiKey": key,
        }
    return {
        "plugins": [{
            "package": "@freecode/tui-v2",
            "options": {
                "relayOrigin": origin,
                "relayKey": key,
                "account": account if account is not None else {"name": "阿杰", "email": "jay@example.com"},
            },
        }],
        "providers": providers,
    }


def _write_opencode(path: Path, data=None, raw: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(data or _opencode_dict(), ensure_ascii=False),
                    encoding="utf-8")
    return path


def _make_session_db(path: Path, rows: list[tuple]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "create table if not exists session_v2 ("
        "id text primary key, parent_id text, time_created integer, time_updated integer, "
        "time_busy integer, time_idle integer, tokens_input integer)")
    conn.execute("delete from session_v2")
    for row in rows:
        conn.execute(
            "insert into session_v2 (id, parent_id, time_created, time_updated, time_busy, time_idle, tokens_input) "
            "values (?, ?, ?, ?, ?, ?, ?)", row)
    conn.commit()
    conn.close()
    return path


def _setup_config(monkeypatch, tmp_path, data=None) -> Path:
    cfg_path = tmp_path / "freecode" / "opencode.json"
    _write_opencode(cfg_path, data if data is not None else _opencode_dict())
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(cfg_path))
    return cfg_path


def _sse_body(events: list[tuple[str, dict]]) -> bytes:
    parts = []
    for event, data in events:
        parts.append(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
    return "".join(parts).encode("utf-8")


def _stream_text_events(text="你好", *, input_tokens=10, output_tokens=3) -> list[tuple[str, dict]]:
    return [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_abc", "type": "message", "role": "assistant", "model": "free",
            "content": [], "stop_reason": None, "usage": {"input_tokens": input_tokens}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": output_tokens}}),
        ("message_stop", {"type": "message_stop"}),
    ]


def _anthropic_message(text="你好", *, model="free", stop_reason="end_turn",
                       usage=None, content=None) -> dict:
    return {
        "id": "msg_abc",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content if content is not None else [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 12, "output_tokens": 5},
    }


class _Recorder:
    def __init__(self):
        self.calls = []

    def transport(self, monkeypatch, messages_handler):
        def handler(request: httpx.Request) -> httpx.Response:
            body = request.content.decode("utf-8") if request.content else ""
            record = {
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "body": body,
                "json": json.loads(body) if body else None,
            }
            self.calls.append(record)
            if request.url.path == "/account-turn":
                return httpx.Response(200, json={"ok": True})
            return messages_handler(request, record, self.calls)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(fc_proxy.proxy_http, "get_client", lambda: client)
        return client

    def messages_calls(self):
        return [c for c in self.calls if c["path"] == "/v1/messages"]

    def turn_calls(self, action=None):
        out = [c for c in self.calls if c["path"] == "/account-turn"]
        if action:
            out = [c for c in out if (c["json"] or {}).get("action") == action]
        return out


# ---------------------------------------------------------------------------
# 配置发现与安全约束
# ---------------------------------------------------------------------------
def test_parse_opencode_json_ok():
    parsed = fc_relay.parse_opencode_json(json.dumps(_opencode_dict(), ensure_ascii=False))
    assert parsed["ok"] is True
    assert parsed["base_url"] == "http://127.0.0.1:43123/v1"
    assert parsed["relay_origin"] == "http://127.0.0.1:43123"
    assert parsed["relay_key"] == "rk-secret"
    assert parsed["account"] == {"name": "阿杰", "email": "jay@example.com"}
    by_id = {m["id"]: m for m in parsed["models"]}
    assert set(by_id) == {"free", "muse-ember", "gpt-astra"}
    assert by_id["free"]["name"] == "Free X"
    assert by_id["free"]["context_window"] == 200000
    assert by_id["free"]["max_tokens"] == 32768
    assert by_id["free"]["input"] == ["text"]
    # 无 name/label 时回退已知模型名；未声明 input 时默认 text+image
    assert by_id["muse-ember"]["name"] == "Muse Ember 1.1"
    assert by_id["muse-ember"]["input"] == ["text", "image"]
    assert by_id["gpt-astra"]["name"] == "Astra"


def test_parse_opencode_json_derives_origin_and_base_url():
    data = _opencode_dict(with_settings=False)
    parsed = fc_relay.parse_opencode_json(json.dumps(data, ensure_ascii=False))
    assert parsed["ok"] is True
    assert parsed["base_url"] == "http://127.0.0.1:43123/v1"
    assert parsed["relay_origin"] == "http://127.0.0.1:43123"

    data2 = {
        "plugins": [{"package": "@freecode/tui-v2", "options": {"relayKey": "rk2"}}],
        "providers": {"freecode": {"settings": {"baseURL": "http://localhost:8000/v1/"}}},
    }
    parsed2 = fc_relay.parse_opencode_json(json.dumps(data2))
    assert parsed2["ok"] is True
    assert parsed2["base_url"] == "http://localhost:8000/v1"
    assert parsed2["relay_origin"] == "http://localhost:8000"
    assert parsed2["relay_key"] == "rk2"
    assert parsed2["models"] == []


def test_parse_opencode_json_falls_back_to_first_plugin():
    data = {
        "plugins": [{"package": "other-plugin", "options": {"relayOrigin": "http://127.0.0.1:9000"}}],
        "providers": {"freecode": {"settings": {"baseURL": "http://127.0.0.1:9000/v1", "apiKey": "rk"}}},
    }
    parsed = fc_relay.parse_opencode_json(json.dumps(data))
    assert parsed["ok"] is True
    assert parsed["relay_key"] == "rk"


def test_parse_opencode_json_missing_key_or_base():
    data = _opencode_dict(key="")
    data["providers"]["freecode"]["settings"]["apiKey"] = ""
    parsed = fc_relay.parse_opencode_json(json.dumps(data))
    assert parsed["ok"] is False
    assert "缺少" in parsed["error"]
    assert parsed["relay_key"] == ""
    # 模型目录仍会被解析出来，便于排查
    assert {m["id"] for m in parsed["models"]} == {"free", "muse-ember", "gpt-astra"}


def test_parse_opencode_json_rejects_non_loopback_and_https():
    for bad in ("http://10.0.0.8:43123/v1", "https://127.0.0.1:43123/v1", "http://example.com:1/v1"):
        data = _opencode_dict(base_url=bad, origin="http://127.0.0.1:43123")
        data["providers"]["freecode"]["settings"]["baseURL"] = bad
        data["plugins"][0]["options"].pop("relayOrigin", None)
        parsed = fc_relay.parse_opencode_json(json.dumps(data))
        assert parsed["ok"] is False, bad
        assert "回环" in parsed["error"]
        assert parsed["relay_key"] == ""


def test_is_loopback_http_url_variants():
    assert fc_relay.is_loopback_http_url("http://127.0.0.1:1/v1")
    assert fc_relay.is_loopback_http_url("http://localhost:1234/v1")
    assert fc_relay.is_loopback_http_url("http://[::1]:1234/v1")
    assert not fc_relay.is_loopback_http_url("https://127.0.0.1:1/v1")
    assert not fc_relay.is_loopback_http_url("http://127.0.0.2:1/v1")
    assert not fc_relay.is_loopback_http_url("not-a-url")


def test_parse_opencode_json_invalid_document():
    with pytest.raises(ValueError):
        fc_relay.parse_opencode_json("[]")
    with pytest.raises(ValueError):
        fc_relay.parse_opencode_json("{bad json")


def test_reader_caches_by_mtime_size_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.delenv("FREECODE_OPENCODE_CONFIG", raising=False)
    cfg_path = tmp_path / ".freecode" / "native" / "desktop" / "config" / "opencode" / "opencode.json"
    _write_opencode(cfg_path)
    # 把 user home 指到 tmp_path，避免读到本机真实 FreeCode 配置
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    # Windows Path.home() 优先 USERPROFILE/HOMEDRIVE；用显式 env 覆盖路径解析更直接
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(cfg_path))
    reader = fc_relay.RelayConfigReader()
    first = reader.read()
    assert first["ok"] is True and first["relay_key"] == "rk-secret"

    # 文件被删：回退最近一次成功结果（stale=True）
    cfg_path.unlink()
    stale = reader.read()
    assert stale["ok"] is True and stale["relay_key"] == "rk-secret"
    assert stale.get("stale") is True

    # 恢复一个合法文件后变更端口：size/mtime 变化触发重读
    _write_opencode(cfg_path, _opencode_dict(origin="http://127.0.0.1:55555", key="rk-new-key",
                                             base_url="http://127.0.0.1:55555/v1"))
    updated = reader.read()
    assert updated["ok"] is True
    assert updated["base_url"] == "http://127.0.0.1:55555/v1"
    assert updated["relay_key"] == "rk-new-key"

    # 文件变成非法 JSON：回退旧值并标记 stale
    cfg_path.write_text("{broken", encoding="utf-8")
    fallback = reader.read(force=True)
    assert fallback["ok"] is True
    assert fallback["relay_key"] == "rk-new-key"
    assert fallback.get("stale") is True


def test_reader_first_read_missing_reports_path(tmp_path):
    missing = tmp_path / "missing" / "opencode.json"
    reader = fc_relay.RelayConfigReader()
    cfg = reader.read(force=True, config_input=str(missing))
    assert cfg["ok"] is False
    assert "找不到 FreeCode 配置文件" in cfg["error"]
    assert str(missing) in cfg["error"]


def test_resolve_opencode_config_path(tmp_path, monkeypatch):
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "dir"))
    assert fc_relay.resolve_opencode_config_path() == tmp_path / "dir" / "opencode.json"
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "custom.json"))
    assert fc_relay.resolve_opencode_config_path() == tmp_path / "custom.json"


def test_model_max_tokens_reads_config(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path, _opencode_dict(models={
        "free": {"limit": {"context": 1000, "output": 4096}},
    }))
    assert fc_relay.model_max_tokens("free") == 4096
    assert fc_relay.model_max_tokens("unknown") == fc_relay.DEFAULT_MAX_TOKENS


# ---------------------------------------------------------------------------
# 原生会话读取与会话池
# ---------------------------------------------------------------------------
def test_read_native_sessions_filters_and_orders(tmp_path):
    db_path = tmp_path / "opencode.db"
    rows = [
        (SESSION_A, None, 1700000001000, 100, None, None, 5),        # 正常（最早更新）
        (SESSION_B, None, 1700000002000, 200, 10, 20, 3),            # idle >= busy → 保留
        ("ses_freecode_chat_" + "a" * 32, None, 1700000003000, 300, 50, 10, 3),  # busy>idle 排除
        ("ses_freecode_chat_" + "b" * 32, "parent", 1700000004000, 400, None, None, 3),  # 有 parent 排除
        ("ses_freecode_chat_" + "c" * 32, None, 1700000005000, 500, None, None, 0),      # 未跑过排除
        ("ses_bad", None, 1700000006000, 600, None, None, 3),        # 非法 id 排除
    ]
    _make_session_db(db_path, rows)
    got = fc_sessions.read_native_sessions(db_path)
    assert [r["session_id"] for r in got] == [SESSION_A, SESSION_B]
    assert got[0]["created_at"] == "1700000001000"
    assert fc_sessions.read_native_sessions(tmp_path / "nope.db") == []


def test_conversation_pool_native_rotation_and_fallback():
    native = [
        {"session_id": SESSION_A, "created_at": "111"},
        {"session_id": SESSION_B, "created_at": "222"},
    ]
    pool = fc_sessions.ConversationPool(reader=lambda: native, ttl=999)
    payload = {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]}
    key = pool.key_for_payload(payload)
    assert key == pool.key_for_payload({"messages": [{"role": "user", "content": "hi"}]})
    first = pool.get(key)
    assert first == {"session_id": SESSION_A, "created_at": "111"}
    assert pool.get(key) is first  # 同一逻辑会话复用同一原生会话
    rotated = pool.rotate(key)
    assert rotated["session_id"] == SESSION_B
    assert pool.get(key)["session_id"] == SESSION_B

    fallback_pool = fc_sessions.ConversationPool(reader=lambda: [], ttl=999)
    conv = fallback_pool.get(key)
    assert fc_sessions.VALID_SESSION_ID.match(conv["session_id"])
    assert conv["created_at"].isdigit()
    conv2 = fallback_pool.rotate(key)
    assert conv2["session_id"] != conv["session_id"]
    assert fallback_pool.get(key)["session_id"] == conv2["session_id"]


def test_conversation_pool_survives_reader_errors():
    def boom():
        raise RuntimeError("db locked")
    pool = fc_sessions.ConversationPool(reader=boom, ttl=999)
    conv = pool.get("k")
    assert fc_sessions.VALID_SESSION_ID.match(conv["session_id"])
    assert pool.has_native() is False


# ---------------------------------------------------------------------------
# 连接探测与自动拉起
# ---------------------------------------------------------------------------
def test_probe_connection_connected(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: True)
    monkeypatch.setattr(fc_relay, "check_tcp", lambda origin, timeout: {"alive": True, "port": 43123})
    calls = []

    def fake_http(method, url, headers, timeout=30, include_status=False, **kw):
        calls.append((method, url, headers, timeout, include_status))
        return {"_status": 200, "ok": True}

    monkeypatch.setattr(fc_relay, "http_request", fake_http)
    status = fc_relay.probe_connection()
    assert status["ok"] is True
    assert status["state"] == "connected"
    assert status["http_status"] == 200
    assert status["process_running"] is True
    assert "HTTP 已验证" in status["message"]
    assert status["account"]["email"] == "jay@example.com"
    assert status["models_count"] == 3
    assert calls[0][0] == "GET"
    assert calls[0][1] == "http://127.0.0.1:43123/model-fallback?conversation=connection-check&turn=0"
    assert calls[0][2]["authorization"] == "Bearer rk-secret"


def test_probe_connection_old_relay_404_is_tcp_ok(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: False)
    monkeypatch.setattr(fc_relay, "check_tcp", lambda origin, timeout: {"alive": True, "port": 43123})
    monkeypatch.setattr(fc_relay, "http_request", lambda *a, **k: {"_status": 404})
    status = fc_relay.probe_connection()
    assert status["ok"] is True
    assert status["http_ok"] is True


def test_probe_connection_tcp_dead_and_http_rejected(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: False)
    monkeypatch.setattr(fc_relay, "check_tcp",
                        lambda origin, timeout: {"alive": False, "error": "refused", "port": 43123})
    status = fc_relay.probe_connection()
    assert status["ok"] is False
    assert "端口未响应" in status["message"]
    assert "refused" in status["message"]

    monkeypatch.setattr(fc_relay, "check_tcp", lambda origin, timeout: {"alive": True, "port": 43123})
    monkeypatch.setattr(fc_relay, "http_request", lambda *a, **k: {"_status": 401})
    rejected = fc_relay.probe_connection()
    assert rejected["ok"] is False
    assert "鉴权失败或异常" in rejected["message"]
    assert rejected["http_status"] == 401


def test_probe_connection_http_error_and_missing_config(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: False)
    monkeypatch.setattr(fc_relay, "check_tcp", lambda origin, timeout: {"alive": True, "port": 43123})

    def fail(*a, **k):
        raise PlatformError("网络请求失败: timeout")
    monkeypatch.setattr(fc_relay, "http_request", fail)
    status = fc_relay.probe_connection()
    assert status["ok"] is False and status["http_ok"] is False

    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "nope" / "opencode.json"))
    missing = fc_relay.probe_connection()
    assert missing["ok"] is False
    assert missing["message"].startswith("未连接：")
    assert "找不到 FreeCode 配置文件" in missing["message"]
    assert "Free Code 桌面端" in missing["message"]


def test_probe_connection_never_autostarts(monkeypatch, tmp_path):
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "nope" / "opencode.json"))
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: False)

    def boom(*a, **k):
        raise AssertionError("probe 绝不应触发桌面端拉起")
    monkeypatch.setattr(fc_relay, "ensure_relay", boom)
    status = fc_relay.probe_connection()
    assert status["ok"] is False


def test_autostart_enabled_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("FREECODE_AUTOSTART", "0")
    assert fc_relay.autostart_enabled() is False
    monkeypatch.setenv("FREECODE_AUTOSTART", "1")
    if os.name == "nt":
        assert fc_relay.autostart_enabled() is True
        monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "x.json"))
        assert fc_relay.autostart_enabled() is False
    else:
        assert fc_relay.autostart_enabled() is False


def test_ensure_relay_paths(monkeypatch):
    monkeypatch.delenv("FREECODE_AUTOSTART", raising=False)
    monkeypatch.setattr(fc_relay, "probe_relay", lambda reader=None: (True, {"ok": True}))
    assert fc_relay.ensure_relay() is True

    monkeypatch.setattr(fc_relay, "probe_relay", lambda reader=None: (False, {"ok": False}))
    monkeypatch.setattr(fc_relay, "autostart_enabled", lambda: False)
    assert fc_relay.ensure_relay() is False

    # 已有桌面端进程：只等待，不 spawn
    probes = iter([(False, {}), (False, {}), (True, {})])
    monkeypatch.setattr(fc_relay, "probe_relay", lambda reader=None: next(probes))
    monkeypatch.setattr(fc_relay, "autostart_enabled", lambda: True)
    monkeypatch.setattr(fc_relay, "is_desktop_running", lambda *a, **k: True)
    monkeypatch.setattr(fc_relay, "_wait_for_relay", lambda reader, timeout: True)
    assert fc_relay.ensure_relay() is True


# ---------------------------------------------------------------------------
# OpenAI → Anthropic 请求体转换
# ---------------------------------------------------------------------------
def test_build_payload_basic_and_fields():
    body = {
        "model": "free",
        "messages": [
            {"role": "system", "content": "sys-a"},
            {"role": "developer", "content": [{"type": "text", "text": "sys-b"}]},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "again"},
        ],
        "max_completion_tokens": 999999,
        "temperature": 1.7,
        "top_p": 0.9,
        "top_k": 40,
        "stop": ["END", "", 3],
        "presence_penalty": 0.5,
        "frequency_penalty": 0.2,
        "seed": 42,
        "stream": True,
    }
    payload = W.build_anthropic_payload(body, max_tokens_cap=64000)
    assert payload["model"] == "free"
    assert payload["max_tokens"] == 64000
    assert payload["system"] == "sys-a\n\nsys-b"
    assert payload["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
        {"role": "user", "content": [{"type": "text", "text": "again"}]},
    ]
    assert payload["temperature"] == 1.0
    assert payload["top_p"] == 0.9
    assert payload["top_k"] == 40
    assert payload["stop_sequences"] == ["END"]
    assert payload["stream"] is True
    for dropped in ("presence_penalty", "frequency_penalty", "seed", "top_p_raw"):
        assert dropped not in payload


def test_build_payload_max_tokens_fallbacks_and_cap():
    base = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    assert W.build_anthropic_payload(base)["max_tokens"] == 8192
    assert W.build_anthropic_payload({**base, "max_tokens": 1024})["max_tokens"] == 1024
    assert W.build_anthropic_payload({**base, "max_tokens": 0})["max_tokens"] == 8192
    assert W.build_anthropic_payload({**base, "max_tokens": 200000},
                                     max_tokens_cap=32768)["max_tokens"] == 32768
    assert W.build_anthropic_payload({**base, "max_tokens": 200000},
                                     max_tokens_cap=0)["max_tokens"] == 200000
    assert W.build_anthropic_payload({**base, "stream": 1})["stream"] is True
    assert W.build_anthropic_payload({**base})["stream"] is False
    with pytest.raises(ValueError):
        W.build_anthropic_payload([])


def test_build_payload_multimodal_and_empty_filter():
    body = {
        "model": "free",
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}},
                {"type": "image_url", "image_url": {"url": "ftp://bad"}},
            ]},
            {"role": "user", "content": "   "},
            {"role": "assistant", "content": "ok"},
            {"role": "assistant", "content": [{"type": "text", "text": "续"}]},
        ],
    }
    payload = W.build_anthropic_payload(body)
    assert payload["messages"][0]["role"] == "user"
    blocks = payload["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "看图"}
    assert blocks[1] == {"type": "image", "source": {"type": "base64",
                                                     "media_type": "image/png", "data": "AAAA"}}
    assert blocks[2] == {"type": "image", "source": {"type": "url", "url":
                                                     "https://example.com/a.jpg"}}
    assert len(blocks) == 3
    # 相邻 assistant 合并；空白 user 被丢弃
    assert payload["messages"][1] == {"role": "assistant", "content": [
        {"type": "text", "text": "ok"}, {"type": "text", "text": "续"}]}
    assert len(payload["messages"]) == 2


def test_build_payload_tools_tool_choice_and_tool_messages():
    body = {
        "model": "free",
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"广州"}'},
            }, {
                "id": "call_2", "type": "function",
                "function": {"name": "broken", "arguments": "{not json"},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "晴 30 度"},
            {"role": "tool", "tool_call_id": "call_2", "content": ""},
            {"role": "user", "content": "继续"},
        ],
        "tools": [
            {"type": "function", "function": {
                "name": "get_weather", "description": "查天气",
                "parameters": {"properties": {"city": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "no_params"}},
            {"type": "web_search"},
        ],
        "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
    }
    payload = W.build_anthropic_payload(body)
    assert payload["tools"] == [
        {"name": "get_weather", "description": "查天气",
         "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}},
        {"name": "no_params", "description": "",
         "input_schema": {"type": "object", "properties": {}}},
    ]
    assert payload["tool_choice"] == {"type": "tool", "name": "get_weather"}
    msgs = payload["messages"]
    # 首条 assistant 前补 user 占位
    assert msgs[0] == {"role": "user", "content": [{"type": "text", "text": " "}]}
    assert msgs[1]["role"] == "assistant"
    tool_uses = msgs[1]["content"]
    assert tool_uses[0] == {"type": "tool_use", "id": "call_1", "name": "get_weather",
                            "input": {"city": "广州"}}
    assert tool_uses[1]["input"] == {}
    # 两个 tool 结果 + 后续 user 合并，tool_result 排最前
    user_blocks = msgs[2]["content"]
    assert [b["type"] for b in user_blocks] == ["tool_result", "tool_result", "text"]
    assert user_blocks[0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "晴 30 度"}
    assert user_blocks[1] == {"type": "tool_result", "tool_use_id": "call_2", "content": "(empty)"}
    assert user_blocks[2] == {"type": "text", "text": "继续"}


def test_tool_choice_variants():
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    base = {"model": "free", "messages": [{"role": "user", "content": "hi"}], "tools": [tool]}
    assert W.build_anthropic_payload({**base, "tool_choice": "auto"})["tool_choice"] == {"type": "auto"}
    assert W.build_anthropic_payload({**base, "tool_choice": "required"})["tool_choice"] == {"type": "any"}
    assert W.build_anthropic_payload({**base, "tool_choice": "none"})["tool_choice"] == {"type": "none"}
    assert "tool_choice" not in W.build_anthropic_payload({**base, "tool_choice": "bogus"})
    no_tools = {"model": "free", "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": "auto"}
    assert "tool_choice" not in W.build_anthropic_payload(no_tools)


# ---------------------------------------------------------------------------
# Anthropic → OpenAI 响应转换
# ---------------------------------------------------------------------------
def test_message_to_openai_text_thinking_tools_and_usage():
    message = _anthropic_message(
        content=[
            {"type": "thinking", "thinking": "想一下"},
            {"type": "text", "text": "结果"},
            {"type": "tool_use", "id": "toolu_1", "name": "calc", "input": {"x": 1}},
        ],
        stop_reason="tool_use",
        usage={"input_tokens": 10, "output_tokens": 4,
               "cache_read_input_tokens": 5, "cache_creation_input_tokens": 2},
    )
    result = W.message_to_openai(message, fallback_model="free")
    assert result["id"] == "msg_abc"
    assert result["model"] == "free"
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    msg = result["choices"][0]["message"]
    assert msg["content"] == "结果"
    assert msg["reasoning_content"] == "想一下"
    assert msg["tool_calls"] == [{
        "id": "toolu_1", "type": "function",
        "function": {"name": "calc", "arguments": '{"x":1}'},
    }]
    assert result["usage"] == {"prompt_tokens": 17, "completion_tokens": 4, "total_tokens": 21}


@pytest.mark.parametrize("reason,expected", [
    ("end_turn", "stop"), ("stop_sequence", "stop"), ("max_tokens", "length"),
    ("model_context_window_exceeded", "length"), ("tool_use", "tool_calls"),
    ("refusal", "content_filter"), (None, "stop"), ("weird", "stop"),
])
def test_stop_reason_mapping(reason, expected):
    assert W.stop_reason_to_finish(reason) == expected


def test_stream_translator_text_thinking_tool_and_usage():
    trans = W.StreamTranslator(model="free")
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_s", "model": "free", "usage": {"input_tokens": 10}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "thinking", "thinking": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "thinking_delta", "thinking": "想"}}),
        ("content_block_start", {"type": "content_block_start", "index": 1,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "text_delta", "text": "Hel"}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                 "delta": {"type": "text_delta", "text": "lo"}}),
        ("content_block_start", {"type": "content_block_start", "index": 2,
                                 "content_block": {"type": "tool_use", "id": "toolu_1",
                                                   "name": "calc", "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 2,
                                 "delta": {"type": "input_json_delta", "partial_json": '{"x":'}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 2,
                                 "delta": {"type": "input_json_delta", "partial_json": '1}'}}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "tool_use"},
                           "usage": {"output_tokens": 7}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    chunks = []
    for event, data in events:
        chunks.extend(trans.feed(event, data))
    assert trans.done is True
    assert trans.emitted is True
    assert trans.finish() == []  # 幂等

    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    delta_chunks = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
    contents = [d["content"] for d in delta_chunks if "content" in d]
    assert contents == ["", "Hel", "lo"]
    reasoning = [d["reasoning_content"] for d in delta_chunks if "reasoning_content" in d]
    assert reasoning == ["想"]
    tool_chunks = [c for c in chunks if c["choices"] and c["choices"][0]["delta"].get("tool_calls")]
    assert tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["id"] == "toolu_1"
    assert tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["type"] == "function"
    assert tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "calc"
    args = "".join(c["choices"][0]["delta"]["tool_calls"][0]["function"].get("arguments", "")
                   for c in tool_chunks[1:])
    assert args == '{"x":1}'
    final = [c for c in chunks if c["choices"] and c["choices"][0]["finish_reason"]]
    assert final[-1]["choices"][0]["finish_reason"] == "tool_calls"
    usage_chunks = [c for c in chunks if c["choices"] == [] and c.get("usage")]
    assert usage_chunks[-1]["usage"] == {"prompt_tokens": 10, "completion_tokens": 7,
                                         "total_tokens": 17}
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert all(c["id"] == "msg_s" for c in chunks)


def test_stream_translator_finish_without_message_stop():
    trans = W.StreamTranslator(model="free")
    assert trans.emitted is False
    trans.feed("message_start", {"message": {"id": "m1", "usage": {"input_tokens": 2}}})
    chunks = trans.feed("content_block_delta", {"index": 0,
                                                "delta": {"type": "text_delta", "text": "x"}})
    assert trans.emitted is True
    assert chunks == [] or chunks[0]["choices"][0]["delta"] == {"content": "x"}
    tail = trans.finish()
    assert tail[0]["choices"][0]["finish_reason"] == "stop"
    assert tail[-1]["choices"] == [] and tail[-1]["usage"]["prompt_tokens"] == 2


def test_event_accumulator_builds_message_with_tool_input():
    acc = W.EventAccumulator()
    for event, data in _stream_text_events("你好", input_tokens=6, output_tokens=2):
        acc.feed(event, data)
    msg = acc.result()
    assert msg["id"] == "msg_abc"
    assert msg["content"] == [{"type": "text", "text": "你好"}]
    assert msg["stop_reason"] == "end_turn"
    assert msg["usage"] == {"input_tokens": 6, "output_tokens": 2}

    acc2 = W.EventAccumulator()
    events = [
        ("message_start", {"message": {"id": "m2", "model": "free"}}),
        ("content_block_start", {"index": 0, "content_block": {
            "type": "tool_use", "id": "t1", "name": "calc", "input": {}}}),
        ("content_block_delta", {"index": 0, "delta": {
            "type": "input_json_delta", "partial_json": '{"a": 2}'}}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "tool_use"},
                           "usage": {"output_tokens": 1}}),
        ("message_stop", {}),
    ]
    for event, data in events:
        acc2.feed(event, data)
    result = acc2.result()
    assert result["content"][0] == {"type": "tool_use", "id": "t1", "name": "calc",
                                    "input": {"a": 2}}
    assert result["usage"] == {"output_tokens": 1}


def test_message_to_stream_chunks_json_fallback():
    message = _anthropic_message(content=[
        {"type": "thinking", "thinking": "念"},
        {"type": "text", "text": "答"},
        {"type": "tool_use", "id": "t1", "name": "f", "input": {"k": "v"}},
    ], stop_reason="tool_use")
    chunks = W.message_to_stream_chunks(message, fallback_model="free")
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    deltas = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
    assert {"reasoning_content": "念"} in deltas
    assert {"content": "答"} in deltas
    tool_delta = next(d for d in deltas if d.get("tool_calls"))
    assert tool_delta["tool_calls"][0]["function"] == {"name": "f", "arguments": '{"k":"v"}'}
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["prompt_tokens"] == 12


# ---------------------------------------------------------------------------
# 反代链路（httpx.MockTransport，无真实网络）
# ---------------------------------------------------------------------------
def test_collect_chat_headers_body_and_release(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()

    def handler(request, record, calls):
        return httpx.Response(200, json=_anthropic_message("你好"))

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode",
               "credentials": {"accessToken": "local-freecode", "uid": "u1"}}
    body = {
        "model": "free",
        "stream": False,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ],
        "max_tokens": 2048,
    }
    result = asyncio.run(fc_proxy.collect_chat(account, body, "local-freecode"))

    calls = recorder.messages_calls()
    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://127.0.0.1:43123/v1/messages"
    headers = call["headers"]
    assert headers["x-api-key"] == "rk-secret"
    assert headers["authorization"] == "Bearer rk-secret"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["user-agent"] == "opencode/latest/2.5.1/desktop"
    assert headers["x-freecode-conversation"].startswith("ses_freecode_chat_")
    assert headers["x-freecode-engine-session"] == headers["x-freecode-conversation"]
    assert headers["x-freecode-conversation-created-at"].isdigit()
    turn = headers["x-freecode-account-turn"]
    assert str(uuid.UUID(turn)) == turn and uuid.UUID(turn).version == 4
    assert "x-freecode-ember-turn-id" not in headers
    assert "origin" not in headers

    sent = call["json"]
    assert sent["model"] == "free"
    assert sent["max_tokens"] == 2048
    assert sent["stream"] is False
    assert sent["system"] == "sys"
    assert sent["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]

    # turn 释放：release 带同一 turn 与鉴权头
    releases = recorder.turn_calls("release")
    assert len(releases) == 1
    assert releases[0]["json"] == {"turn": turn, "action": "release"}
    assert releases[0]["headers"]["x-api-key"] == "rk-secret"
    assert releases[0]["headers"]["authorization"] == "Bearer rk-secret"
    assert releases[0]["url"] == "http://127.0.0.1:43123/account-turn"

    assert result["object"] == "chat.completion"
    assert result["choices"][0]["message"]["content"] == "你好"
    assert result["choices"][0]["finish_reason"] == "stop"
    assert result["usage"] == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
    assert result["model"] == "free"
    asyncio.run(client.aclose())


def test_collect_chat_borrows_native_session(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    db_path = tmp_path / "opencode.db"
    _make_session_db(db_path, [
        (SESSION_A, None, 1700000001000, 100, None, None, 5),
        (SESSION_B, None, 1700000002000, 200, None, None, 5),
    ])
    monkeypatch.setenv("FREECODE_SESSION_DB", str(db_path))
    recorder = _Recorder()
    client = recorder.transport(
        monkeypatch, lambda request, record, calls: httpx.Response(
            200, json=_anthropic_message("ok")))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "new chat"}]}
    asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    call = recorder.messages_calls()[0]
    assert call["headers"]["x-freecode-conversation"] == SESSION_A
    assert call["headers"]["x-freecode-conversation-created-at"] == "1700000001000"
    asyncio.run(client.aclose())


def test_stream_chat_sse_to_openai_chunks(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    sse = _sse_body(_stream_text_events("你好", input_tokens=10, output_tokens=3))
    client = recorder.transport(
        monkeypatch, lambda request, record, calls: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    out = []

    async def run():
        gen = fc_proxy.stream_chat(account, body, "x")
        async for item in gen:
            out.append(item)

    asyncio.run(run())
    assert out[-1] == "data: [DONE]\n\n"
    assert all(item.startswith("data: ") for item in out)
    parsed = [json.loads(item[len("data: "):]) for item in out[:-1]]
    assert parsed[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    text = "".join(c["choices"][0]["delta"].get("content", "")
                   for c in parsed if c.get("choices"))
    assert text == "你好"
    finish = [c for c in parsed if c.get("choices") and c["choices"][0]["finish_reason"]]
    assert finish[-1]["choices"][0]["finish_reason"] == "stop"
    usage_chunk = [c for c in parsed if c.get("choices") == [] and c.get("usage")]
    assert usage_chunk[-1]["usage"] == {"prompt_tokens": 10, "completion_tokens": 3,
                                        "total_tokens": 13}
    assert account["_stream_usage"] == {"prompt_tokens": 10, "completion_tokens": 3,
                                        "total_tokens": 13}
    assert len(recorder.turn_calls("release")) == 1
    asyncio.run(client.aclose())


def test_stream_chat_json_response_synthesizes_chunks(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    client = recorder.transport(
        monkeypatch, lambda request, record, calls: httpx.Response(
            200, json=_anthropic_message("兜底文本")))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    out = []

    async def run():
        async for item in fc_proxy.stream_chat(account, body, "x"):
            out.append(item)

    asyncio.run(run())
    assert out[-1] == "data: [DONE]\n\n"
    parsed = [json.loads(i[len("data: "):]) for i in out[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content", "")
                   for c in parsed if c.get("choices"))
    assert "兜底文本" in text
    assert account["_stream_usage"] == {"prompt_tokens": 12, "completion_tokens": 5,
                                        "total_tokens": 17}
    asyncio.run(client.aclose())


def test_collect_chat_upstream_http_error_no_retry(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()

    def handler(request, record, calls):
        return httpx.Response(400, json={"type": "error", "error": {
            "type": "invalid_request_error", "message": "bad field"}})

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(UpstreamError) as exc_info:
        asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    err = exc_info.value
    assert err.status == 400
    assert err.auth_kept is True
    assert "bad field" in err.display
    assert len(recorder.messages_calls()) == 1
    assert len(recorder.turn_calls("release")) == 1
    asyncio.run(client.aclose())


def test_conversation_rejected_403_rotates_session_and_retries(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    db_path = tmp_path / "opencode.db"
    _make_session_db(db_path, [
        (SESSION_A, None, 1700000001000, 100, None, None, 5),
        (SESSION_B, None, 1700000002000, 200, None, None, 5),
    ])
    monkeypatch.setenv("FREECODE_SESSION_DB", str(db_path))
    recorder = _Recorder()
    state = {"calls": 0}

    def handler(request, record, calls):
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(403, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "conversation not allowed"}})
        return httpx.Response(200, json=_anthropic_message("重试成功"))

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hello"}]}
    result = asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    assert result["choices"][0]["message"]["content"] == "重试成功"
    calls = recorder.messages_calls()
    assert len(calls) == 2
    assert calls[0]["headers"]["x-freecode-conversation"] == SESSION_A
    assert calls[1]["headers"]["x-freecode-conversation"] == SESSION_B
    assert calls[0]["headers"]["x-freecode-account-turn"] != calls[1]["headers"]["x-freecode-account-turn"]
    assert len(recorder.turn_calls("release")) == 2
    asyncio.run(client.aclose())


def test_403_without_native_sessions_adds_guidance(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setenv("FREECODE_SESSION_DB", str(tmp_path / "none.db"))
    recorder = _Recorder()

    def handler(request, record, calls):
        return httpx.Response(403, json={"type": "error", "error": {
            "type": "permission_error", "message": "forbidden"}})

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(UpstreamError) as exc_info:
        asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    err = exc_info.value
    assert err.status == 403
    assert "原生会话" in err.display
    # 403 会换新会话重试一次后失败
    assert len(recorder.messages_calls()) == 2
    asyncio.run(client.aclose())


def test_rate_limit_429_waits_and_retries_with_pings(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_proxy, "RATE_LIMIT_FALLBACK_MS", 1)
    monkeypatch.setattr(fc_proxy, "RATE_LIMIT_BUFFER_MS", 1)
    monkeypatch.setattr(fc_proxy, "PING_INTERVAL_SECONDS", 0.01)
    recorder = _Recorder()
    sse = _sse_body(_stream_text_events("ok", input_tokens=1, output_tokens=1))
    state = {"calls": 0}

    def handler(request, record, calls):
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(429, headers={"retry-after": "0.03"},
                                  json={"type": "error", "error": {
                                      "type": "rate_limit_error",
                                      "message": "Try again in 0.03 seconds."}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    out = []

    async def run():
        async for item in fc_proxy.stream_chat(account, body, "x"):
            out.append(item)

    asyncio.run(run())
    assert out[0] == ": ping\n\n"  # 等待期间先发 SSE 注释保活
    assert out[-1] == "data: [DONE]\n\n"
    data_frames = [i for i in out if i.startswith("data: ") and i != "data: [DONE]\n\n"]
    parsed = [json.loads(i[len("data: "):]) for i in data_frames]
    text = "".join(c["choices"][0]["delta"].get("content", "")
                   for c in parsed if c.get("choices"))
    assert text == "ok"
    calls = recorder.messages_calls()
    assert len(calls) == 2
    assert calls[1]["headers"]["x-freecode-account-turn"] != calls[0]["headers"]["x-freecode-account-turn"]
    assert len(recorder.turn_calls("release")) == 2
    asyncio.run(client.aclose())


def test_rate_limit_busy_message_and_no_retry_when_wait_too_long(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    monkeypatch.setattr(fc_proxy, "MAX_RATE_LIMIT_WAIT_MS", 1)
    recorder = _Recorder()

    def handler(request, record, calls):
        return httpx.Response(429, json={"type": "error", "error": {
            "type": "rate_limit_error", "message": "All runs are busy"}})

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(UpstreamError) as exc_info:
        asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    err = exc_info.value
    assert err.status == 429
    assert "并发已满" in err.display
    assert len(recorder.messages_calls()) == 1
    asyncio.run(client.aclose())


def test_transient_503_retries_then_succeeds(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    state = {"calls": 0}

    def handler(request, record, calls):
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(503, json={"type": "error", "error": {
                "type": "overloaded_error", "message": "busy"}})
        return httpx.Response(200, json=_anthropic_message("ok"))

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    result = asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    assert result["choices"][0]["message"]["content"] == "ok"
    assert len(recorder.messages_calls()) == 2
    asyncio.run(client.aclose())


def test_muse_ember_falls_back_to_free_and_caches(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()

    def handler(request, record, calls):
        payload = json.loads(record["body"])
        if payload.get("model") == "muse-ember":
            return httpx.Response(403, json={"type": "error", "error": {
                "type": "permission_error", "code": "region_restricted",
                "message": "region not supported"}})
        return httpx.Response(200, json=_anthropic_message("free ok", model="free"))

    client = recorder.transport(monkeypatch, handler)
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "muse-ember", "messages": [{"role": "user", "content": "hi"}]}
    result = asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    assert result["choices"][0]["message"]["content"] == "free ok"
    calls = recorder.messages_calls()
    assert len(calls) == 2
    assert json.loads(calls[0]["body"])["model"] == "muse-ember"
    assert calls[0]["headers"]["x-freecode-ember-turn-id"].startswith("msg_")
    assert json.loads(calls[1]["body"])["model"] == "free"
    assert "x-freecode-ember-turn-id" not in calls[1]["headers"]

    # 10 分钟缓存内再次请求 muse-ember：直接以 free 发出，不再打 403
    result2 = asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    assert result2["choices"][0]["message"]["content"] == "free ok"
    calls2 = recorder.messages_calls()
    assert len(calls2) == 3
    assert json.loads(calls2[2]["body"])["model"] == "free"
    assert "x-freecode-ember-turn-id" not in calls2[2]["headers"]
    asyncio.run(client.aclose())


def test_config_missing_raises_503_without_autostart(monkeypatch, tmp_path):
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "nope" / "opencode.json"))
    monkeypatch.setattr(fc_relay, "autostart_enabled", lambda: False)
    recorder = _Recorder()
    client = recorder.transport(monkeypatch, lambda *a: httpx.Response(500))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(UpstreamError) as exc_info:
        asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    err = exc_info.value
    assert err.status == 503
    assert err.display.startswith("未连接 FreeCode：")
    assert "找不到 FreeCode 配置文件" in err.display
    assert recorder.messages_calls() == []
    asyncio.run(client.aclose())


def test_config_hot_reload_after_desktop_restart(monkeypatch, tmp_path):
    cfg_path = _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    client = recorder.transport(monkeypatch, lambda request, record, calls: httpx.Response(
        200, json=_anthropic_message("ok")))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    assert recorder.messages_calls()[0]["url"] == "http://127.0.0.1:43123/v1/messages"

    _write_opencode(cfg_path, _opencode_dict(origin="http://127.0.0.1:54321", key="rk-rotated",
                                             base_url="http://127.0.0.1:54321/v1"))
    os.utime(cfg_path, (time.time() + 5, time.time() + 5))
    asyncio.run(fc_proxy.collect_chat(account, body, "x"))
    call = recorder.messages_calls()[1]
    assert call["url"] == "http://127.0.0.1:54321/v1/messages"
    assert call["headers"]["x-api-key"] == "rk-rotated"
    assert call["headers"]["authorization"] == "Bearer rk-rotated"
    asyncio.run(client.aclose())


def test_stream_error_after_content_emits_error_frame(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "m1", "model": "free", "usage": {"input_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "半截"}}),
        ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "boom"}}),
    ]
    sse = _sse_body(events)
    client = recorder.transport(monkeypatch, lambda request, record, calls: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=sse))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    out = []

    async def run():
        async for item in fc_proxy.stream_chat(account, body, "x"):
            out.append(item)

    asyncio.run(run())
    assert out[-1] == "data: [DONE]\n\n"
    err_frame = json.loads(out[-2][len("data: "):])
    assert err_frame["error"]["message"].startswith("boom (overloaded_error)")
    assert err_frame["error"]["type"] == "overloaded_error"
    assert account["_stream_error"].startswith("{")
    asyncio.run(client.aclose())


def test_stream_error_before_content_raises_upstream_error(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    recorder = _Recorder()
    sse = _sse_body([
        ("message_start", {"type": "message_start", "message": {
            "id": "m1", "model": "free", "usage": {"input_tokens": 1}}}),
        ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "boom"}}),
    ])
    client = recorder.transport(monkeypatch, lambda request, record, calls: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=sse))
    account = {"id": "acc-1", "platform": "freecode", "credentials": {"accessToken": "x"}}
    body = {"model": "free", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}

    seen = []

    async def run():
        # message_start 会先产出一个仅含 role 的空 chunk，随后 error 事件在未产出正文前抛出
        async for item in fc_proxy.stream_chat(account, body, "x"):
            seen.append(item)

    with pytest.raises(UpstreamError) as exc_info:
        asyncio.run(run())
    err = exc_info.value
    assert err.status == 503
    assert err.display.startswith("boom")
    assert all("半截" not in item for item in seen)
    # 出错后 turn 必须释放
    assert len(recorder.turn_calls("release")) == 1
    asyncio.run(client.aclose())


def test_turn_keepalive_renews_and_releases(monkeypatch):
    monkeypatch.setattr(fc_proxy, "RENEW_SECONDS", 0.02)
    recorder = _Recorder()
    client = recorder.transport(monkeypatch, lambda *a: httpx.Response(500))
    keepalive = fc_proxy._TurnKeepalive("http://127.0.0.1:43123", "rk", "turn-1")

    async def run():
        keepalive.start()
        await asyncio.sleep(0.06)
        await keepalive.stop()
        await keepalive.stop()  # 幂等

    asyncio.run(run())
    paths = [c["path"] for c in recorder.calls]
    assert paths.count("/account-turn") >= 2
    actions = [(c["json"] or {}).get("action") for c in recorder.calls]
    assert "renew" in actions and actions[-1] == "release"
    assert all(c["headers"]["x-api-key"] == "rk" for c in recorder.calls)
    assert all(c["headers"]["authorization"] == "Bearer rk" for c in recorder.calls)
    assert all(c["json"]["turn"] == "turn-1" for c in recorder.calls)
    assert len([a for a in actions if a == "release"]) == 1
    asyncio.run(client.aclose())


def test_rate_limit_wait_computation_and_display_helpers():
    assert fc_proxy._compute_rate_limit_wait_ms("2", "Try again in 5 seconds.") == 6200
    assert fc_proxy._compute_rate_limit_wait_ms(None, "Try again in 1500 ms.") == 2700
    assert fc_proxy._compute_rate_limit_wait_ms(None, "busy") == 6200
    assert fc_proxy._compute_rate_limit_wait_ms("abc", "busy") == 6200
    assert fc_proxy._display_error(429, "rate_limit_error", "All runs are busy").endswith(
        "或关闭其它并行会话后再试）")
    assert fc_proxy._display_error(500, "", "") == "FreeCode relay 返回 HTTP 500"


# ---------------------------------------------------------------------------
# 客户端 / 额度 / 规格钩子
# ---------------------------------------------------------------------------
def test_client_token_model_and_checkin(monkeypatch, tmp_path):
    _setup_config(monkeypatch, tmp_path)
    client = FreecodeClient({"accessToken": "local-freecode", "uid": "u1", "email": "jay@example.com"})
    assert client.needs_refresh() is False
    assert client.refresh() is True
    assert client.ensure_token() is True
    assert client.primary_token() == "local-freecode"
    assert client.run_checkin()["ok"] is True
    assert "无签到任务" in client.run_checkin()["status"]

    models = client.fetch_models()
    by_id = {m["id"]: m for m in models}
    assert set(by_id) == {"free", "muse-ember", "gpt-astra"}
    # 上下文窗口按 1M 兜底（配置里 free 写的是 200k）
    assert by_id["free"]["context_window"] == 1_000_000
    assert by_id["free"]["name"] == "Free X"
    assert by_id["free"]["max_tokens"] == 32768
    assert by_id["gpt-astra"]["context_window"] == 1_000_000


def test_client_fetch_models_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("FREECODE_OPENCODE_CONFIG", str(tmp_path / "nope" / "opencode.json"))
    client = FreecodeClient({"accessToken": "x"})
    with pytest.raises(PlatformError) as exc_info:
        client.fetch_models()
    assert "找不到 FreeCode 配置文件" in str(exc_info.value)

    _setup_config(monkeypatch, tmp_path, _opencode_dict(models={}))
    with pytest.raises(PlatformError) as exc_info2:
        client.fetch_models()
    assert "没有可用模型" in str(exc_info2.value)


def test_client_query_credits_and_parser(monkeypatch):
    monkeypatch.setattr(fc_relay, "probe_connection", lambda reader=None: {
        "ok": True, "message": "已连接：FreeCode relay 127.0.0.1:43123 正常",
        "latency_ms": 5, "relay_origin": "http://127.0.0.1:43123", "models_count": 2,
    })
    client = FreecodeClient({"accessToken": "x"})
    payload = client.query_credits_detail()
    assert payload["connected"] is True
    parsed = fc_credits.parse_freecode(payload)
    assert parsed["ok"] is True
    assert parsed["unlimited"] is True
    assert parsed["expired"] is False
    assert parsed["segments"] == []

    monkeypatch.setattr(fc_relay, "probe_connection", lambda reader=None: {
        "ok": False, "message": "未连接：FreeCode relay 端口未响应", "error": "x",
    })
    with pytest.raises(PlatformError) as exc_info:
        client.query_credits_detail()
    assert "未连接" in str(exc_info.value)
    failed = fc_credits.parse_freecode({"connected": False, "message": "未连接：xxx"})
    assert failed["ok"] is False and "未连接" in failed["error"]
    assert fc_credits.parse_freecode(None)["ok"] is False


def test_spec_helpers_and_constants():
    creds = {"accessToken": "local-freecode", "uid": "u1", "email": "a@b.c", "name": "杰"}
    assert fc_spec.validate_credentials(fc_spec.SPEC, creds) is True
    assert fc_spec.validate_credentials(fc_spec.SPEC, {"accessToken": "  "}) is False
    assert fc_spec.validate_credentials(fc_spec.SPEC, None) is False
    assert fc_spec.uid_of_credentials(creds) == "u1"
    assert fc_spec.uid_of_credentials({"email": "a@b.c"}) == "a@b.c"
    assert fc_spec.uid_of_credentials({"name": "杰"}) == "杰"
    assert fc_spec.uid_of_credentials({}) == ""
    view = fc_spec.account_view({"platform": "freecode", "credentials": creds})
    assert view["token_masked"] == "a@b.c"
    assert view["token_expires_at"] is None
    spec = fc_spec.SPEC
    assert spec.key == "freecode" and spec.version == "1.0.0"
    assert spec.has_checkin is False and spec.renewable is False
    assert spec.max_concurrency == 1
    assert spec.context_fallback == 1_000_000
    assert spec.static_models == ("free", "muse-ember")
    assert spec.auth.type == "url-poll" and spec.auth.poll == "/api/oauth/freecode/poll"


# ---------------------------------------------------------------------------
# OAuth/本机连接路由
# ---------------------------------------------------------------------------
def _flow(status="pending", expires_at=None, result=""):
    return {"status": status, "result": result, "platform": "freecode",
            "state": "st", "user_id": "u1", "expires_at": expires_at or time.time() + 600}


def test_router_start_and_mismatch(monkeypatch):
    created = []
    monkeypatch.setattr(fc_router.db, "create_oauth_flow", lambda *a, **k: created.append((a, k)))
    monkeypatch.setattr(fc_router, "_reauth_account", lambda account_id, uid: {})
    resp = asyncio.run(fc_router.freecode_start({"account_id": ""}, user={"id": "u1"}))
    assert resp["auth_url"] == "/api/oauth/freecode/guide"
    assert resp["flow_id"] and resp["state"]
    args, kwargs = created[0]
    assert args[:2] == ("u1", "freecode")
    assert kwargs["ttl_seconds"] == fc_router.FLOW_TTL
    assert json.loads(kwargs["context"]) == {"account_id": ""}

    monkeypatch.setattr(fc_router, "_reauth_account",
                        lambda account_id, uid: {"id": "a1", "platform": "trae"})
    with pytest.raises(fc_router.HTTPException) as exc_info:
        asyncio.run(fc_router.freecode_start({"account_id": "a1"}, user={"id": "u1"}))
    assert exc_info.value.status_code == 400


def test_router_poll_pending_done_expired_and_missing(monkeypatch):
    flow = _flow()
    monkeypatch.setattr(fc_router.db, "get_oauth_flow_by_flow_id", lambda fid, uid: flow)
    monkeypatch.setattr(fc_router.db, "now_ts", lambda: time.time())
    monkeypatch.setattr(fc_router.relay, "probe_connection", lambda reader=None: {
        "ok": False, "message": "未连接：xxx"})
    autostart = []
    monkeypatch.setattr(fc_router, "_maybe_autostart", lambda fid: autostart.append(fid))
    pending = asyncio.run(fc_router.freecode_poll("f1", user={"id": "u1"}))
    assert pending == {"status": "pending"}
    assert autostart == ["f1"]

    # 检测成功 → 抢占并写入 done
    monkeypatch.setattr(fc_router.relay, "probe_connection", lambda reader=None: {
        "ok": True, "account": {"name": "阿杰", "email": "jay@example.com"}})
    monkeypatch.setattr(fc_router.db, "claim_oauth_flow", lambda state: True)
    finished = []
    monkeypatch.setattr(fc_router.db, "finish_oauth_flow",
                        lambda state, status, result: finished.append((state, status, json.loads(result))))
    done = asyncio.run(fc_router.freecode_poll("f1", user={"id": "u1"}))
    assert done["status"] == "done"
    assert done["uid"] == "jay@example.com"
    assert done["credentials"]["accessToken"] == "local-freecode"
    assert done["credentials"]["email"] == "jay@example.com"
    assert done["credentials"]["name"] == "阿杰"
    assert done["name"] == "阿杰"
    assert finished == [("st", "done", {k: v for k, v in done.items() if k != "status"})]

    # 已 done 的流程直接返回结果
    flow_done = _flow(status="done", result=json.dumps({"uid": "u9", "credentials": {"accessToken": "x"}}))
    monkeypatch.setattr(fc_router.db, "get_oauth_flow_by_flow_id", lambda fid, uid: flow_done)
    replay = asyncio.run(fc_router.freecode_poll("f1", user={"id": "u1"}))
    assert replay == {"status": "done", "uid": "u9", "credentials": {"accessToken": "x"}}

    # 过期
    flow_expired = _flow(expires_at=time.time() - 5)
    monkeypatch.setattr(fc_router.db, "get_oauth_flow_by_flow_id", lambda fid, uid: flow_expired)
    expired_marks = []
    monkeypatch.setattr(fc_router.db, "finish_oauth_flow",
                        lambda state, status, result: expired_marks.append((state, status)))
    assert asyncio.run(fc_router.freecode_poll("f1", user={"id": "u1"})) == {"status": "expired"}
    assert expired_marks == [("st", "expired")]

    # 不存在/平台不符 → 404
    monkeypatch.setattr(fc_router.db, "get_oauth_flow_by_flow_id", lambda fid, uid: None)
    with pytest.raises(fc_router.HTTPException) as exc_info:
        asyncio.run(fc_router.freecode_poll("nope", user={"id": "u1"}))
    assert exc_info.value.status_code == 404


def test_router_autostart_only_when_enabled(monkeypatch):
    monkeypatch.setattr(fc_router.relay, "autostart_enabled", lambda: False)

    def boom(*a, **k):
        raise AssertionError("关闭自动拉起时不应创建线程")
    monkeypatch.setattr(fc_router.threading, "Thread", boom)
    fc_router._maybe_autostart("flow-x")

    monkeypatch.setattr(fc_router.relay, "autostart_enabled", lambda: True)
    called = []

    class DummyThread:
        def __init__(self, target=None, **kwargs):
            self.target = target
            called.append(kwargs.get("name"))

        def start(self):
            pass

    monkeypatch.setattr(fc_router.threading, "Thread", DummyThread)
    fc_router._maybe_autostart("flow-y")
    assert called == ["freecode-autostart"]
    fc_router._maybe_autostart("flow-y")  # 10 秒节流内不重复创建
    assert called == ["freecode-autostart"]


def test_router_guide_page():
    response = asyncio.run(fc_router.freecode_guide(user={"id": "u1"}))
    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "连接本机 Free Code" in body
    assert "Free Code 桌面端" in body
    assert "原生会话" in body
