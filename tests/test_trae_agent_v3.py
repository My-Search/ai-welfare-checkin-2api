"""Trae agent v3（create_agent_task）协议回归。

对齐 magpie 0.2.97 ``packages/trae/agentv3.mjs``（agentv3.test.mjs）：
- 封包：AES-256-GCM，salt 异或首 8 字节 key、nonce 前置、时间作 AAD；
- flatten：system 拆出、轮次拍平、工具调用/结果带 call_id 与 name；
- v3Body：模型原名、system 前置进 prompt、工具进 client 的 MCP 列表；
- 事件：thought/output/message/tool_call/token_usage/turn_completion/error，
  子 agent 与 Trae 自身 discovery 步骤过滤，run_mcp 解包成 OpenAI tool_calls。
"""
import asyncio
import base64
import json
import re

import pytest

from app.platforms.trae import proxy_work as w

WEATHER = [{
    "type": "function",
    "function": {
        "name": "weather",
        "description": "the weather",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]},
    },
}]

_ACCOUNT = {
    "id": "trae-a1", "user_id": "u1", "platform": "trae", "uid": "u-1",
    "_cred": {"deviceId": "123456789012345",
              "deviceFingerprint": {"machine_id": "ab" * 16}},
}


class _Resp:
    def __init__(self, status_code=200, text="", lines=()):
        self.status_code = status_code
        self._text = text
        self._lines = list(lines)

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    """假上游：v5/generate 一律 404（用例专测 404 回退 v3 的链路），其余走 resp。"""

    def __init__(self, resp):
        self.resp = resp
        self.requests = []

    def stream(self, method, url, timeout=None, **kwargs):
        if "/v5/generate" in url:
            return _Resp(status_code=404, text="not found")
        self.requests.append({"url": url, "headers": kwargs.get("headers"),
                              "content": kwargs.get("content")})
        return self.resp


def _lines(events):
    out = []
    for name, data in events:
        out.append(f"event: {name}")
        out.append("data: " + (data if isinstance(data, str)
                               else json.dumps(data, ensure_ascii=False)))
        out.append("")
    return out


def _run_stream(monkeypatch, events, body=None, status=200, text=""):
    client = _FakeClient(_Resp(status_code=status, text=text,
                               lines=_lines(events)))
    monkeypatch.setattr(w.http, "get_client", lambda: client)

    async def run():
        chunks = []
        async for ch in w.stream_chat(_ACCOUNT, body or _body(), "tok"):
            chunks.append(ch)
        return chunks

    return asyncio.run(run()), client


def _run_collect(monkeypatch, events, body=None):
    client = _FakeClient(_Resp(lines=_lines(events)))
    monkeypatch.setattr(w.http, "get_client", lambda: client)

    async def run():
        return await w.collect_chat(_ACCOUNT, body or _body(), "tok")

    return asyncio.run(run())


def _body(**extra):
    body = {"model": "glm-5.3-flash",
            "messages": [{"role": "user", "content": "只回复两个字：正常"}]}
    body.update(extra)
    return body


def _chunks_data(chunks):
    out = []
    for ch in chunks:
        if ch.startswith("data: ") and ch != "data: [DONE]\n\n":
            out.append(json.loads(ch[6:]))
    return out


# ---------------------------------------------------------------------------
# 封包 / 设备 / 头
# ---------------------------------------------------------------------------
def test_seal_is_client_wire_format():
    salt = bytes([0, 1, 2, 3, 4, 5, 6, 7])
    nonce = bytes(range(12))
    s = w.seal('{"hello":"world"}', salt=salt, nonce=nonce, at=1700000000)
    assert s["pin"] == "0001020304050607"
    assert s["at"] == "1700000000"
    blob = base64.b64decode(s["body"])
    assert blob[:12] == nonce
    assert len(blob) == 12 + 17 + 16
    assert w.unseal(s["body"], s["pin"], s["at"]) == '{"hello":"world"}'
    with pytest.raises(Exception):
        w.unseal(s["body"], s["pin"], "1700000001")
    with pytest.raises(Exception):
        w.unseal(s["body"], "0001020304050608", s["at"])
    # 每次封包 salt/nonce 都新，body 不同
    assert w.seal("x")["body"] != w.seal("x")["body"]


def test_chat_device_derives_64hex_machine_id():
    dev = w.chat_device("u-1", {"deviceId": "123456789012345",
                                "deviceFingerprint": {"machine_id": "abcd"}})
    assert dev["device_id"] == "123456789012345"
    assert re.fullmatch(r"[0-9a-f]{64}", dev["machine_id"])
    # 已是 64 hex 时原样保留
    mid64 = "a" * 64
    assert w.chat_device("u-1", {"deviceId": "123456789012345",
                                 "deviceFingerprint": {"machine_id": mid64}})[
               "machine_id"] == mid64


def test_headers_v3_matrix():
    h = w.build_headers("tok", "u-1",
                        {"device_id": "123456789012345", "machine_id": "f" * 64},
                        sealed={"pin": "00" * 8, "at": "1700000000"})
    assert h["User-Agent"] == "TraeClient/TTNet"
    assert h["Authorization"] == "Cloud-IDE-JWT tok"
    assert h["App-Version"] == "3.4.38"
    assert h["X-Ide-Version-Code"] == "20261124"
    assert h["X-Plugin-Channel"] == "stable_cn"
    assert h["X-Device-Id"] == "123456789012345"
    assert h["X-Machine-Id"] == "f" * 64
    assert h["X-Request-Pin"] == "00" * 8
    assert h["X-Requested-At"] == "1700000000"
    assert h["X-Request-Id"].startswith("req_")
    assert h["Traceparent"].startswith("00-")


# ---------------------------------------------------------------------------
# flatten / v3 body
# ---------------------------------------------------------------------------
def test_flatten_system_apart_turns_and_tool_results():
    flat = w.flatten([
        {"role": "system", "content": "be brief"},
        {"role": "developer", "content": [{"type": "text", "text": "and kind"}]},
        {"role": "user", "content": [{"type": "text", "text": "look"},
                                     {"type": "image_url",
                                      "image_url": {"url": "data:image/png;base64,AA"}}]},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "weather",
                                      "arguments": '{"city":"Rome"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "sunny"},
    ])
    assert flat["system"] == "be brief\n\nand kind"
    assert flat["prompt"] == "\n\n".join([
        "User: look\n" + w.IMAGE_PLACEHOLDER,
        'Assistant:\n[Assistant called tool weather (call_id=c1) with arguments: {"city":"Rome"}]',
        "Tool result (call_id=c1, name=weather):\nsunny",
    ])


def test_prepare_body_v3_fields():
    req = {"model": "glm-5",
           "messages": [{"role": "system", "content": "rules"},
                        {"role": "user", "content": "hi"}],
           "tools": WEATHER}
    b = w.prepare_body(req, uid="u-1", token="jwt",
                       cred={"deviceId": "123456789012345",
                             "deviceFingerprint": {"machine_id": "abcd"}})
    assert b["config_name"] == "glm-5"
    assert b["model_name"] == "glm-5"
    assert b["agent_version"] == "v3"
    assert b["agent_type"] == "solo_agent"
    assert b["function"] == "solo_agent"
    assert b["user_id"] == "u-1"
    assert b["device_id"] == "123456789012345"
    assert re.fullmatch(r"[0-9a-f]{24}", b["session_id"])
    assert b["extra"] == {"auth_token": "jwt", "user_scope": "marscode"}
    prompt = "rules\n\nUser: hi"
    assert json.loads(b["query"]) == [{"type": "text", "data": {"content": prompt}}]
    assert b["user_input"]["messages"] == [{"type": "text", "text_content": prompt}]
    assert b["mcp_tool_name"]["client"][0] == "weather"
    assert len(b["mcp_tool_name"]["client"]) == 16
    assert b["mcp_tool_list"][0]["server_name"] == "client"
    assert b["mcp_tool_list"][0]["tools"][0] == {
        "name": "weather", "full_label": "weather",
        "description": "the weather",
        "input_schema": json.dumps(WEATHER[0]["function"]["parameters"]),
    }
    assert len(b["mcp_tool_list"][0]["tools"]) == 16
    assert b["available_tool_list"][0] == "client_weather"
    assert len(b["available_tool_list"]) == 16
    assert b["raw_rules"] == []
    vars_ = json.loads(b["render_context"]["variables"])
    assert vars_["custom_agent_prompt"] == "rules"
    assert vars_["powered_by"] == "glm-5"
    assert vars_["input"] == prompt
    assert "reasoning_effort_level" not in b
    # 长 system 也进 prompt 本身（raw_rules 有长度上限）
    long = "r" * 100000
    big = w.prepare_body({"model": "glm-5",
                          "messages": [{"role": "system", "content": long},
                                       {"role": "user", "content": "hi"}]},
                         uid="u")
    assert json.loads(big["query"])[0]["data"]["content"] == f"{long}\n\nUser: hi"
    assert big["raw_rules"] == []


def test_tools_follow_tool_choice():
    assert w.tools_payload({"tools": WEATHER, "tool_choice": "none"}) == ([], {})
    lst, names = w.tools_payload({
        "tools": WEATHER + [{"type": "function", "function": {"name": "calc"}}],
        "tool_choice": {"type": "function", "function": {"name": "calc"}},
    })
    assert names == {"client": ["calc"]}
    assert [t["name"] for t in lst[0]["tools"]] == ["calc"]


def test_normalize_model_keeps_requested_name():
    assert w._normalize_model("glm-5.3-flash") == "glm-5.3-flash"
    assert w._normalize_model("qwen4-max") == "qwen4-max"
    assert w._normalize_model("something__dev") == "something"
    assert w._normalize_model("") == w.DEFAULT_MODEL
    assert w._normalize_model("auto") == w.DEFAULT_MODEL


def test_effort_maps_to_trae_levels():
    b = w.prepare_body(_body(reasoning_effort="low"), uid="u")
    assert b["reasoning_effort_level"] == "light"
    b = w.prepare_body(_body(reasoning_effort="extra_high"), uid="u")
    assert b["reasoning_effort_level"] == "extra_high"
    assert "reasoning_effort_level" not in w.prepare_body(_body(), uid="u")


# ---------------------------------------------------------------------------
# 事件流 → OpenAI
# ---------------------------------------------------------------------------
def test_stream_thought_output_usage_and_finish(monkeypatch):
    chunks, client = _run_stream(monkeypatch, [
        ("thought", {"reasoning_content": "think", "thought": ""}),
        ("thought", {"reasoning_content": "", "thought": "正"}),
        ("thought", {"reasoning_content": "", "thought": "常"}),
        ("output", {"response": "OK"}),
        ("token_usage", {"prompt_tokens": 10, "completion_tokens": 3,
                         "total_tokens": 13}),
        ("turn_completion", {"finish_reason": "end_turn"}),
    ])
    datas = _chunks_data(chunks)
    assert datas[0]["choices"][0]["delta"] == {"reasoning_content": "think"}
    assert [d["choices"][0]["delta"].get("content") for d in datas[1:4]] == ["正", "常", "OK"]
    assert datas[4]["choices"][0]["finish_reason"] == "stop"
    assert datas[5]["usage"] == {"prompt_tokens": 10, "completion_tokens": 3,
                                 "total_tokens": 13}
    assert chunks[-1] == "data: [DONE]\n\n"
    # 发出去的是封包后的 base64 body，带 pin/at 头
    req = client.requests[0]
    assert req["url"] == w.CHAT_URL
    assert req["headers"]["X-Request-Pin"]
    assert req["headers"]["X-Requested-At"]
    plain = w.unseal(req["content"].decode(), req["headers"]["X-Request-Pin"],
                     req["headers"]["X-Requested-At"])
    sent = json.loads(plain)
    assert sent["config_name"] == "glm-5.3-flash"
    assert json.loads(sent["query"])[0]["data"]["content"] == "User: 只回复两个字：正常"


def test_stream_tool_call_unwraps_run_mcp(monkeypatch):
    pieces = [
        {"server_name": "client", "tool_name": "weather", "args": {"city": "Ro"}},
        {"server_name": "client", "tool_name": "weather", "args": {"city": "Rome"}},
    ]
    chunks, _ = _run_stream(monkeypatch, [
        ("tool_call", {"toolcall_id": "t1", "tool_name": "run_mcp",
                       "arguments": pieces[0]}),
        ("tool_call", {"toolcall_id": "t1", "tool_name": "run_mcp",
                       "arguments": pieces[1]}),
        ("tool_call", {"toolcall_id": "t2", "tool_name": "ToolSearch",
                       "arguments": {"query": "x"}}),
        ("tool_call", {"toolcall_id": "t3", "tool_name": "Agent",
                       "require_local_execution": False, "arguments": {}}),
        ("token_usage", {"prompt_tokens": 20, "completion_tokens": 5,
                         "total_tokens": 25}),
        ("turn_completion", {"finish_reason": "tool_use"}),
    ], body=_body(tools=WEATHER))
    datas = _chunks_data(chunks)
    calls = [d["choices"][0]["delta"]["tool_calls"][0] for d in datas
             if d.get("choices") and "tool_calls" in d["choices"][0]["delta"]]
    assert len(calls) == 1
    assert calls[0]["id"] == "t1"
    assert calls[0]["function"]["name"] == "weather"
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Rome"}
    assert datas[-2]["choices"][0]["finish_reason"] == "tool_calls"


def test_collect_chat_with_tool_calls(monkeypatch):
    res = _run_collect(monkeypatch, [
        ("thought", {"reasoning_content": "r", "thought": ""}),
        ("tool_call", {"toolcall_id": "t1", "tool_name": "weather",
                       "arguments": {"city": "Rome"}}),
        ("token_usage", {"prompt_tokens": 5, "completion_tokens": 1,
                         "total_tokens": 6}),
        ("turn_completion", {"finish_reason": "tool_use"}),
    ], body=_body(tools=WEATHER))
    msg = res["choices"][0]["message"]
    assert msg["content"] is None
    assert msg["reasoning_content"] == "r"
    assert msg["tool_calls"][0]["function"] == {"name": "weather",
                                                "arguments": '{"city": "Rome"}'}
    assert res["choices"][0]["finish_reason"] == "tool_calls"
    assert res["usage"]["total_tokens"] == 6


def test_stream_error_event_before_output_raises(monkeypatch):
    with pytest.raises(w.UpstreamError) as ei:
        _run_stream(monkeypatch, [
            ("error", {"code": 4011, "message": "access_rejected [U002]"}),
        ])
    assert ei.value.status == 200
    assert "4011" in ei.value.body
    from app.services.proxy import pool
    assert pool.classify(ei.value.status, ei.value.body, platform="trae") == pool.ERR_APP_REFUSED


def test_stream_without_turn_completion_is_an_error(monkeypatch):
    # 未输出任何内容就断流 → 抛 UpstreamError（服务层可换号重试）
    with pytest.raises(w.UpstreamError) as ei:
        _run_stream(monkeypatch, [("task_created", {"task_id": "x"})])
    assert "断流" in ei.value.body
    # 已输出后断流 → 注入错误事件 + [DONE] 收尾，不抛
    chunks, _ = _run_stream(monkeypatch, [("thought", {"thought": "半截"})])
    assert any(c.startswith("event: error") and "断流" in c for c in chunks)
    assert chunks[-1] == "data: [DONE]\n\n"


def test_subagent_events_are_filtered(monkeypatch):
    chunks, _ = _run_stream(monkeypatch, [
        ("thought", {"thought": "主", "parent_agent_run_id": "x"}),
        ("thought", {"thought": "主回答"}),
        ("output", {"response": "完", "parent_agent_run_id": "x"}),
        ("turn_completion", {"finish_reason": "end_turn"}),
    ], body=_body(tools=WEATHER))
    datas = _chunks_data(chunks)
    texts = [d["choices"][0]["delta"].get("content") for d in datas
             if d["choices"][0]["delta"].get("content")]
    assert texts == ["主回答"]


def test_turn_usage_merges_repeated_calls():
    one = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}
    second = {"prompt_tokens": 150, "completion_tokens": 7, "total_tokens": 157,
              "completion_tokens_details": {"reasoning_tokens": 3}}
    merged = w._turn_usage([one, second])
    assert merged["prompt_tokens"] == 100
    assert merged["completion_tokens"] == 12
    assert merged["total_tokens"] == 112
    assert merged["completion_tokens_details"] == {"reasoning_tokens": 3}
    # 同一 prompt 的重复计数只算一次
    assert w._turn_usage([one, dict(one)]) == one
    assert w._turn_usage([]) is None