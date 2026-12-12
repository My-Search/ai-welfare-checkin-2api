"""反代多格式转换（formats）与批量初始 Key 的纯逻辑回归。

不联网：Anthropic Messages ⇄ chat、OpenAI Responses ⇄ chat 的请求/应答/流
转换（假 chat SSE 流喂进去断言事件序列），批量初始 Key 的解析/测活/落库
（monkeypatch 替身），模型目录并发预取的并行度验证。
"""
import asyncio
import json
import threading

from app.platforms.base import PlatformError
from app.clients.custom_provider import CustomProviderClient
from app.services.proxy import catalog, formats
from app.services import providers


def _run(coro):
    return asyncio.run(coro)


async def _chat_sse(chunks):
    """假 chat SSE 流（openai_compat.stream_chat 的输出形状）。"""
    for chunk in chunks:
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


async def _collect(gen):
    return [item async for item in gen]


def _split_frames(frames: list[str]) -> list[str]:
    """一个 yield 可能拼了多帧（``"".join``），按 ``event:`` 边界拆开。"""
    out: list[str] = []
    for blob in frames:
        if not blob:
            continue
        current: list[str] = []
        for line in blob.splitlines():
            if line.startswith("event:") and current:
                out.append("\n".join(current))
                current = []
            current.append(line)
        if current:
            out.append("\n".join(current))
    return out


def _events(frames: list[str]) -> list[tuple[str, dict]]:
    """把 SSE 帧序列解析回 (event, data) 列表。"""
    out = []
    for frame in _split_frames(frames):
        event = ""
        data = ""
        for line in frame.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        out.append((event, json.loads(data) if data else None))
    return out


# ---------------------------------------------------------------------------
# Anthropic Messages → chat 请求
# ---------------------------------------------------------------------------
def test_anthropic_request_to_chat_basic():
    chat = formats.anthropic_request_to_chat({
        "model": "myrelay/gpt-x", "max_tokens": 1024, "stream": False,
        "system": "你是助手",
        "stop_sequences": ["END", "STOP"],
        "thinking": {"type": "enabled", "budget_tokens": 30000},
        "messages": [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我查一下"},
                {"type": "tool_use", "id": "toolu_1", "name": "search",
                 "input": {"q": "天气"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": [{"type": "text", "text": "晴 25 度"}]},
                {"type": "text", "text": "总结一下"},
            ]},
        ],
        "tools": [{"name": "search", "description": "搜索",
                   "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "tool", "name": "search"},
    })
    assert chat["model"] == "myrelay/gpt-x"
    assert chat["max_tokens"] == 1024
    assert chat["stream"] is False
    assert chat["stop"] == ["END", "STOP"]
    assert chat["reasoning_effort"] == "max"          # 30000 budget
    assert chat["messages"][0] == {"role": "system", "content": "你是助手"}
    assert chat["messages"][1] == {"role": "user", "content": "你好"}
    # assistant：text + tool_calls
    assistant = chat["messages"][2]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "我查一下"
    assert assistant["tool_calls"] == [{"id": "toolu_1", "type": "function",
                                        "function": {"name": "search",
                                                     "arguments": '{"q": "天气"}'}}]
    # user 里的 tool_result 拆成 role=tool，text 仍是 user（纯文本收成字符串）
    tool_msg = chat["messages"][3]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "toolu_1"
    assert tool_msg["content"] == "晴 25 度"
    assert chat["messages"][4] == {"role": "user", "content": "总结一下"}
    assert chat["tools"][0]["function"]["parameters"] == {"type": "object"}
    assert chat["tool_choice"] == {"type": "function", "function": {"name": "search"}}


def test_anthropic_request_to_chat_tool_choice_and_image():
    chat = formats.anthropic_request_to_chat({
        "model": "m", "max_tokens": 8,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png",
                                         "data": "AAAA"}},
        ]}],
        "tool_choice": {"type": "any"},
    })
    content = chat["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    assert chat["tool_choice"] == "required"


def test_chat_result_to_anthropic():
    message = formats.chat_result_to_anthropic({
        "id": "chatcmpl-abc", "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        "choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "结果如下",
            "reasoning_content": "想一想",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "calc",
                                         "arguments": '{"x": 1}'}}],
        }}],
    }, "gpt-x")
    assert message["type"] == "message" and message["role"] == "assistant"
    assert message["model"] == "gpt-x"
    assert message["content"][0] == {"type": "thinking", "thinking": "想一想"}
    assert message["content"][1] == {"type": "text", "text": "结果如下"}
    assert message["content"][2]["type"] == "tool_use"
    assert message["content"][2]["input"] == {"x": 1}
    assert message["stop_reason"] == "tool_use"
    assert message["usage"] == {"input_tokens": 11, "output_tokens": 7}


def test_chat_result_to_anthropic_empty_content():
    message = formats.chat_result_to_anthropic(
        {"choices": [{"finish_reason": "stop", "message": {"role": "assistant",
                                                           "content": ""}}]},
        "m")
    assert message["content"] == [{"type": "text", "text": ""}]
    assert message["stop_reason"] == "end_turn"


def test_anthropic_stream_text_and_usage():
    frames = _run(_collect(formats.anthropic_stream(_chat_sse([
        {"choices": [{"delta": {"role": "assistant", "content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    ]), "gpt-x")))
    events = _events(frames)
    names = [name for name, _ in events]
    assert names == ["message_start", "content_block_start",
                     "content_block_delta", "content_block_delta",
                     "content_block_stop", "message_delta", "message_stop"]
    start = events[0][1]["message"]
    assert start["model"] == "gpt-x" and start["content"] == []
    delta = events[3][1]["delta"]
    assert delta == {"type": "text_delta", "text": "好"}
    final = events[5][1]
    assert final["delta"]["stop_reason"] == "end_turn"
    assert final["usage"] == {"output_tokens": 2}


def test_anthropic_stream_thinking_and_tools():
    frames = _run(_collect(formats.anthropic_stream(_chat_sse([
        {"choices": [{"delta": {"reasoning_content": "思考"}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "calc", "arguments": '{"x":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "1}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]), "m")))
    events = _events(frames)
    names = [name for name, _ in events]
    # thinking 块 → tool_use 块；每个块 start/stop 成对
    assert names[0] == "message_start"
    assert names[1] == "content_block_start"
    assert events[1][1]["content_block"]["type"] == "thinking"
    assert names[2] == "content_block_delta"
    assert events[2][1]["delta"]["type"] == "thinking_delta"
    assert names[3] == "content_block_stop"          # thinking 收尾
    assert names[4] == "content_block_start"
    assert events[4][1]["content_block"]["type"] == "tool_use"
    assert events[4][1]["content_block"]["name"] == "calc"
    assert names[5] == "content_block_delta"
    assert events[5][1]["delta"]["type"] == "input_json_delta"
    assert events[5][1]["delta"]["partial_json"] == '{"x":'
    assert events[6][1]["delta"]["partial_json"] == "1}"
    assert names[-3] == "content_block_stop"
    assert names[-2] == "message_delta"
    assert events[-2][1]["delta"]["stop_reason"] == "tool_use"
    assert names[-1] == "message_stop"


def test_anthropic_stream_error_frame():
    frames = _run(_collect(formats.anthropic_stream(_chat_sse([
        {"error": {"message": "账号已失效", "code": "account_expired"}},
    ]), "m")))
    events = _events(frames)
    assert len(events) == 1
    assert events[0][0] == "error"
    assert events[0][1]["error"]["message"] == "账号已失效"


# ---------------------------------------------------------------------------
# OpenAI Responses → chat 请求
# ---------------------------------------------------------------------------
def test_responses_request_to_chat():
    chat = formats.responses_request_to_chat({
        "model": "myrelay/gpt-x", "stream": True,
        "max_output_tokens": 512,
        "instructions": "务必简洁",
        "reasoning": {"effort": "high"},
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "算一下"},
                         {"type": "input_image", "image_url": "data:image/png;base64,AA"}]},
            {"type": "function_call", "call_id": "call_9", "name": "calc",
             "arguments": '{"x": 2}'},
            {"type": "function_call_output", "call_id": "call_9", "output": "4"},
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "user", "content": "继续"},
        ],
        "tools": [{"type": "function", "name": "calc", "description": "计算",
                   "parameters": {"type": "object"}}],
        "tool_choice": {"type": "function", "name": "calc"},
        "previous_response_id": "resp_old",
        "store": False,
    })
    assert chat["stream"] is True
    assert chat["max_tokens"] == 512
    assert chat["reasoning_effort"] == "high"
    assert chat["messages"][0] == {"role": "system", "content": "务必简洁"}
    user_msg = chat["messages"][1]
    assert user_msg["role"] == "user"
    assert user_msg["content"][0] == {"type": "text", "text": "算一下"}
    assert user_msg["content"][1]["image_url"]["url"] == "data:image/png;base64,AA"
    assert chat["messages"][2]["tool_calls"][0]["id"] == "call_9"
    assert chat["messages"][3] == {"role": "tool", "tool_call_id": "call_9",
                                   "content": "4"}
    assert chat["messages"][-1] == {"role": "user", "content": "继续"}
    assert chat["tools"] == [{"type": "function", "function": {
        "name": "calc", "description": "计算", "parameters": {"type": "object"}}}]
    assert chat["tool_choice"] == {"type": "function", "function": {"name": "calc"}}


def test_responses_request_to_chat_string_input():
    chat = formats.responses_request_to_chat({
        "model": "m", "input": "直接一句话", "stream": False})
    assert chat["stream"] is False
    assert chat["messages"] == [{"role": "user", "content": "直接一句话"}]


def test_chat_result_to_responses():
    response = formats.chat_result_to_responses({
        "usage": {"prompt_tokens": 9, "completion_tokens": 5},
        "choices": [{"message": {
            "role": "assistant", "content": "答案是 4",
            "reasoning_content": "心算",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "calc", "arguments": "{}"}}],
        }}],
    }, "gpt-x")
    assert response["object"] == "response"
    assert response["status"] == "completed"
    assert response["model"] == "gpt-x"
    assert response["output"][0]["type"] == "reasoning"
    assert response["output"][0]["summary"][0]["text"] == "心算"
    message_item = response["output"][1]
    assert message_item["type"] == "message" and message_item["role"] == "assistant"
    assert message_item["content"][0]["type"] == "output_text"
    assert message_item["content"][0]["text"] == "答案是 4"
    call = response["output"][2]
    assert call["type"] == "function_call" and call["call_id"] == "call_1"
    assert call["name"] == "calc"
    assert response["usage"]["input_tokens"] == 9
    assert response["usage"]["output_tokens"] == 5
    assert response["usage"]["total_tokens"] == 14


def test_responses_stream_full_sequence():
    frames = _run(_collect(formats.responses_stream(_chat_sse([
        {"choices": [{"delta": {"role": "assistant", "content": "你"}}]},
        {"choices": [{"delta": {"content": "好"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
    ]), "gpt-x")))
    events = _events(frames)
    names = [name for name, _ in events]
    assert names[0] == "response.created"
    assert names[1] == "response.in_progress"
    assert names[2] == "response.output_item.added"
    assert events[2][1]["item"]["type"] == "message"
    assert names[3] == "response.content_part.added"
    assert names.count("response.output_text.delta") == 2
    deltas = [data for name, data in events if name == "response.output_text.delta"]
    assert [d["delta"] for d in deltas] == ["你", "好"]
    assert "response.output_text.done" in names
    assert "response.content_part.done" in names
    assert names[-2] == "response.output_item.done"
    assert names[-1] == "response.completed"
    completed = events[-1][1]["response"]
    assert completed["status"] == "completed"
    assert completed["usage"]["total_tokens"] == 6
    assert completed["output"][0]["content"][0]["text"] == "你好"


def test_responses_stream_tool_calls():
    frames = _run(_collect(formats.responses_stream(_chat_sse([
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "calc", "arguments": '{"x"'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": ": 1}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]), "m")))
    events = _events(frames)
    names = [name for name, _ in events]
    assert "response.function_call_arguments.delta" in names
    assert names[-1] == "response.completed"
    call = events[-1][1]["response"]["output"][0]
    assert call["type"] == "function_call"
    assert call["arguments"] == '{"x": 1}'
    assert call["name"] == "calc"


def test_responses_stream_error_frame():
    frames = _run(_collect(formats.responses_stream(_chat_sse([
        {"error": {"message": "额度用尽", "code": "insufficient_quota"}},
    ]), "m")))
    events = _events(frames)
    assert len(events) == 1
    assert events[0][0] == "response.failed"
    assert events[0][1]["response"]["error"]["code"] == "insufficient_quota"
    assert events[0][1]["response"]["status"] == "failed"


# ---------------------------------------------------------------------------
# 路由级联（proxy_router → service → formats 的接线）
# ---------------------------------------------------------------------------
def _client(monkeypatch):
    from fastapi.testclient import TestClient
    from app import config as app_config, main
    monkeypatch.setattr(app_config, "PROXY_ENABLED", True)
    monkeypatch.setattr(app_config, "PROXY_REQUIRE_KEY", False)
    return TestClient(main.app)


def test_router_messages_roundtrip(monkeypatch):
    import app.services.proxy.service as proxy_service
    captured = {}

    async def fake_chat(body, headers, api_key=None):
        captured["body"] = body
        return {"result": {"choices": [{"finish_reason": "stop",
                                        "message": {"role": "assistant",
                                                    "content": "嗨"}}],
                           "usage": {"prompt_tokens": 2, "completion_tokens": 1}}}

    monkeypatch.setattr(proxy_service, "chat_completions", fake_chat)
    client = _client(monkeypatch)
    resp = client.post("/v1/messages", json={
        "model": "myrelay/gpt-x", "max_tokens": 16, "stream": False,
        "system": "简短", "messages": [{"role": "user", "content": "你好"}]})
    assert resp.status_code == 200
    message = resp.json()
    assert message["type"] == "message"
    assert message["content"] == [{"type": "text", "text": "嗨"}]
    assert message["usage"] == {"input_tokens": 2, "output_tokens": 1}
    # 转换后的 chat 请求带模型名 / system / user
    assert captured["body"]["model"] == "myrelay/gpt-x"
    assert captured["body"]["messages"][0]["role"] == "system"
    assert captured["body"]["messages"][1]["content"] == "你好"


def test_router_responses_roundtrip(monkeypatch):
    import app.services.proxy.service as proxy_service
    captured = {}

    async def fake_chat(body, headers, api_key=None):
        captured["body"] = body
        return {"result": {"choices": [{"finish_reason": "stop",
                                        "message": {"role": "assistant",
                                                    "content": "嗨"}}],
                           "usage": {"prompt_tokens": 2, "completion_tokens": 1}}}

    monkeypatch.setattr(proxy_service, "chat_completions", fake_chat)
    client = _client(monkeypatch)
    resp = client.post("/v1/responses", json={
        "model": "myrelay/gpt-x", "input": "你好", "stream": False,
        "instructions": "简短"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "response" and body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == "嗨"
    assert captured["body"]["messages"][0] == {"role": "system", "content": "简短"}


def test_router_embeddings_guard(monkeypatch):
    # 非自定义提供商（如 workbuddy）请求向量模型 → 明确 400 而非 404/轮转
    import pytest
    from app.services.proxy import service as proxy_service
    from app.services.proxy.service import ProxyError

    monkeypatch.setattr(proxy_service.config, "PROXY_ENABLED", True)
    monkeypatch.setattr(proxy_service.catalog, "resolve_model",
                        lambda m, u="": ("workbuddy", "m"))
    with pytest.raises(ProxyError) as exc:
        _run(proxy_service.embeddings(
            {"model": "workbuddy/m", "input": "hi"},
            {"id": "k1", "user_id": "u1", "name": "key"}))
    assert "仅自定义提供商支持" in exc.value.message
    assert exc.value.status == 400


def test_embeddings_passthrough(monkeypatch):
    # 自定义提供商：请求体透传（只改 model），响应原样返回 + model 改回客户端名
    import app.services.proxy.service as proxy_service
    from app.services.proxy.service import ProxyError
    import app.services.proxy.http as proxy_http

    captured = {}

    class FakeResp:
        status_code = 200

        @staticmethod
        def json():
            return {"object": "list", "model": "text-emb",
                    "data": [{"object": "embedding", "index": 0,
                              "embedding": [0.1, 0.2]}],
                    "usage": {"prompt_tokens": 4, "total_tokens": 4}}

    class FakeClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            captured["url"] = url
            captured["json"] = json
            captured["auth"] = headers.get("Authorization")
            return FakeResp()

    monkeypatch.setattr(proxy_service.config, "PROXY_ENABLED", True)
    monkeypatch.setattr(proxy_service.catalog, "resolve_model",
                        lambda m, u="": ("custom:p1", "text-emb"))
    model_calls = {}

    def fake_pick(platform, session_key="", user_id="", **kw):
        model_calls["pick"] = kw.get("model")
        return {"id": "a1", "platform": "custom:p1", "name": "账号1",
                "credentials": '{"apiKey": "sk-live", "baseUrl": "https://x/v1"}'}

    def fake_success(aid, channel=None, model=""):
        model_calls["success"] = model

    monkeypatch.setattr(proxy_service.pool, "pick", fake_pick)
    monkeypatch.setattr(proxy_service.pool, "acquire",
                        lambda aid, channel=None, platform="": None)
    monkeypatch.setattr(proxy_service.pool, "release",
                        lambda aid, channel=None, platform="": None)
    monkeypatch.setattr(proxy_service.pool, "note_success", fake_success)
    monkeypatch.setattr(proxy_service.pool, "note_error", lambda aid, kind, **kw: None)
    monkeypatch.setattr(proxy_http, "get_client", lambda: FakeClient())
    monkeypatch.setattr(proxy_service, "_log", lambda *a, **kw: None)

    outcome = _run(proxy_service.embeddings(
        {"model": "myrelay/text-emb", "input": "你好", "encoding_format": "float"},
        {"id": "k1", "user_id": "u1", "name": "key"}))
    result = outcome["result"]
    assert result["model"] == "myrelay/text-emb"      # 改回客户端请求名
    assert result["data"][0]["embedding"] == [0.1, 0.2]
    # 请求体透传 + model 改写为上游裸模型名
    assert captured["url"] == "https://x/v1/embeddings"
    assert captured["json"]["model"] == "text-emb"
    assert captured["json"]["input"] == "你好"
    assert captured["json"]["encoding_format"] == "float"
    assert captured["auth"] == "Bearer sk-live"
    # 选号/记账必须带模型名（模型级冷却才不会被写回账号级）
    assert model_calls == {"pick": "text-emb", "success": "text-emb"}


# ---------------------------------------------------------------------------
# 批量初始 Key（创建提供商顺带添加账号）
# ---------------------------------------------------------------------------
def test_parse_initial_keys():
    assert providers.parse_initial_keys("sk-1\n\n  sk-2  \nsk-1\nsk-3") == \
        ["sk-1", "sk-2", "sk-3"]
    assert providers.parse_initial_keys(["a", "", "b", "a"]) == ["a", "b"]
    assert providers.parse_initial_keys(None) == []
    assert len(providers.parse_initial_keys("\n".join(f"k{i}" for i in range(200)))) \
        == providers.MAX_INITIAL_KEYS


def test_mask_key():
    assert providers._mask_key("sk-abcdefghijklmnop") == "sk-abc···mnop"
    assert providers._mask_key("short") == "sh···"
    assert providers._mask_key("") == "···"
    # 12 字符整：前 2 + 省略号（不露出尾段）
    assert providers._mask_key("sk-123456789") == "sk···"


def test_check_keys_concurrent(monkeypatch):
    def fake_fetch_models(self, timeout=20):
        if self.cred["apiKey"] == "bad":
            raise PlatformError("API Key 已失效或无权限（HTTP 401/403）")
        return []

    monkeypatch.setattr(CustomProviderClient, "fetch_models", fake_fetch_models)
    result = providers.check_keys_concurrent("https://x.example/v1",
                                             ["good1", "bad", "good2"])
    assert result["good1"] == ""
    assert result["good2"] == ""
    assert "401/403" in result["bad"]


def test_create_initial_accounts(monkeypatch):
    created_rows: list[dict] = []

    monkeypatch.setattr(providers.db, "create_account",
                        lambda user_id, platform, name, uid, credentials, group_id:
                        (created_rows.append({"user_id": user_id,
                                              "platform": platform, "name": name,
                                              "uid": uid, "credentials": credentials,
                                              "group_id": group_id}) or f"aid{len(created_rows)}"))
    monkeypatch.setattr(providers, "check_keys_concurrent",
                        lambda base_url, keys: {"k-good": "", "k-bad": "已失效"})
    import app.services.quota_service as quota_service
    monkeypatch.setattr(quota_service, "refresh_account_async",
                        lambda aid, user_id: None)

    summary = providers.create_initial_accounts(
        "u1", {"id": "p1", "platform": "custom:p1", "baseUrl": "https://x/v1"},
        ["k-good", "k-bad"], check=True)
    assert summary == {"created": 1, "failed": [
        {"key": "k-···", "error": "已失效"}]}
    row = created_rows[0]
    assert row["platform"] == "custom:p1"
    assert row["group_id"] == "root:custom:p1"
    assert row["credentials"] == {"apiKey": "k-good", "baseUrl": "https://x/v1"}
    assert "k-good"[-4:] in row["name"]

    # check=False：不测活全部入库
    created_rows.clear()
    summary = providers.create_initial_accounts(
        "u1", {"id": "p1", "platform": "custom:p1", "baseUrl": "https://x/v1"},
        ["k1", "k2"], check=False)
    assert summary == {"created": 2, "failed": []}
    assert len(created_rows) == 2


# ---------------------------------------------------------------------------
# 模型目录并发预取（需求 1：获取上游模型并发化）
# ---------------------------------------------------------------------------
def test_fetch_dynamic_many_runs_platforms_in_parallel(monkeypatch):
    lock = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0}

    def fake_dynamic(user_id, platform, force=False):
        with lock:
            state["in_flight"] += 1
            state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
        import time as _time
        _time.sleep(0.15)
        with lock:
            state["in_flight"] -= 1
        if platform == "bad":
            raise RuntimeError("boom")
        return [{"id": f"{platform}-m1", "name": ""}]

    monkeypatch.setattr(catalog, "dynamic_models", fake_dynamic)
    result = catalog._fetch_dynamic_many(
        "u1", ["p1", "p2", "p3", "p4", "bad"], force=True)
    assert set(result) == {"p1", "p2", "p3", "p4", "bad"}
    assert result["p1"] == [{"id": "p1-m1", "name": ""}]
    assert result["bad"] == []              # 单平台异常不影响其余平台
    assert state["max_in_flight"] > 1       # 确实并发，不是串行


def test_fetch_dynamic_many_single_platform(monkeypatch):
    monkeypatch.setattr(catalog, "dynamic_models",
                        lambda user_id, platform, force=False:
                        [{"id": "m", "name": ""}])
    result = catalog._fetch_dynamic_many("u1", ["only"])
    assert result == {"only": [{"id": "m", "name": ""}]}
