"""Trae v5 通道（``/api/agent/v5/generate``）协议回归。

对齐 magpie 0.2.101 ``packages/trae/v5bridge.mjs``（v5bridge.test.mjs）与
``index.mjs`` 的 v5 集成：

- v5Request：模板改写、封包（pin/at）、3.4.44/20261222 头矩阵、工具作 client
  的延迟 MCP 工具、隐藏别名、思考档位、180k 输入预算裁剪；
- v5Events：文本/推理流、usage 累计、finish_reason、直接调用/DeferExecuteTool
  参数分片任意深度合并、未声明工具不近似匹配、ToolSearch 轮续问、只思考追问、
  裸名工具被拒追问、错误码（4026 → 400、V5_<STATUS>、流中断）；
- 对话入口：多 function 轮换（500 5900000）、404 回退 v3（SOLO / Work 两条链）、
  dispatch 给 trae 两个通道都传 model_meta。
"""
import asyncio
import json
import re

import pytest

from app.platforms.trae import proxy_solo as tsolo
from app.platforms.trae import proxy_v5 as v5
from app.platforms.trae import proxy_work as w
from app.platforms.trae import wire

ACCOUNT = {
    "id": "trae-a1", "user_id": "u1", "platform": "trae", "uid": "u-1",
    "_cred": {"deviceId": "123456789012345",
              "deviceFingerprint": {"machine_id": "ab" * 32}},
}
DEV = v5.chat_device("u-1", ACCOUNT["_cred"])
TOOLS = [{
    "type": "function",
    "function": {
        "name": "bash", "description": "run a shell command",
        "parameters": {"type": "object",
                       "properties": {"command": {"type": "string"}}},
    },
}]
WEATHER = [{
    "type": "function",
    "function": {
        "name": "weather", "description": "the weather",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]},
    },
}]


# ---------------------------------------------------------------------------
# fake 上游与工具
# ---------------------------------------------------------------------------
def _lines(events):
    out = []
    for name, data in events:
        out.append(f"event: {name}")
        out.append("data: " + (data if isinstance(data, str)
                               else json.dumps(data, ensure_ascii=False)))
        out.append("")
    return out


class _Resp:
    def __init__(self, status_code=200, *, events=None, text="", headers=None):
        self.status_code = status_code
        self.headers = (headers if headers is not None
                        else {"content-type": "text/event-stream"})
        self._lines = _lines(events) if events is not None else []
        self._text = text
        self.closed = False

    @property
    def is_success(self):
        return 200 <= self.status_code < 300

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False


class _ScriptClient:
    """按脚本顺序回响应（每次 stream() 取一个），并记录请求。"""

    def __init__(self, *responses):
        self.queue = list(responses)
        self.requests = []

    def stream(self, method, url, timeout=None, **kwargs):
        self.requests.append({"url": url, "headers": kwargs.get("headers"),
                              "content": kwargs.get("content")})
        if not self.queue:
            raise AssertionError(f"unexpected extra upstream request to {url}")
        return self.queue.pop(0)


def _body(**extra):
    body = {"model": "glm-5.3-flash",
            "messages": [{"role": "user", "content": "hi"}]}
    body.update(extra)
    return body


def _ask(body=None, *, fn="solo_agent", effort=""):
    body = body or _body()
    return v5.build_v5_request(body, DEV, "u-1", "jwt-1", body["model"],
                               effort=effort, fn=fn)


def _open(v):
    return json.loads(wire.unseal(v["body"], v["headers"]["x-request-pin"],
                                  v["headers"]["x-requested-at"]))


def _sent(req):
    return _open_headers(req["content"], req["headers"])


def _open_headers(body, headers):
    return json.loads(wire.unseal(body, headers["x-request-pin"],
                                  headers["x-requested-at"]))


def _text(v):
    return _open(v)["input"]["user_message"]["messages"][0]["text_content"]


def _run_events(monkeypatch, events, body=None, script=None, v5d=None):
    """直接驱动 v5.v5_events（首轮 SSE 给 events，后续续问取 script）。"""
    body = body or _body()
    req = v5d or _ask(body)
    client = _ScriptClient(*(script or []))
    monkeypatch.setattr(v5.http, "get_client", lambda: client)

    async def run():
        out = []
        async for ev in v5.v5_events(_Resp(events=events), v5=req, dev=DEV,
                                     token="jwt-1", state={"cm": None}):
            out.append(ev)
        return out

    return asyncio.run(run()), client


def _responses(events):
    return [ev for ev in events if ev[0] == "output" and ev[1].get("response")]


def _chunks_data(chunks):
    out = []
    for ch in chunks:
        if ch.startswith("data: ") and ch != "data: [DONE]\n\n":
            out.append(json.loads(ch[6:]))
    return out


# ---------------------------------------------------------------------------
# v5Request
# ---------------------------------------------------------------------------
def test_request_is_sealed_into_v5_solo_agent_request():
    body = {"model": "glm-5.3-flash", "reasoning_effort": "max",
            "messages": [{"role": "system", "content": "be brief"},
                         {"role": "user", "content": "say hi"}]}
    req = _ask(body, effort="max")
    assert req["url"] == "https://api5-normal.mchost.guru/api/agent/v5/generate"
    h = req["headers"]
    assert h["x-app-version"] == "3.4.44"
    assert h["x-app-version-code"] == "20261222"
    assert re.fullmatch(r"[0-9a-f]{16}", h["x-request-pin"])
    assert re.fullmatch(r"\d+", h["x-requested-at"])
    assert h["Authorization"] == "Cloud-IDE-JWT jwt-1"
    assert h["x-device-brand"] == v5.V5_BRAND  # v5 不 URL 编码
    # v5 不需要 v3 的风控头
    low = {k.lower() for k in h}
    assert "x-helios" not in low and "x-medusa" not in low
    t = _open(req)
    agent = t["run_context"]["agent"]
    assert agent["agent_type"] == "solo_agent"
    assert agent["function"] == "solo_agent"
    assert agent["agent_name"] == "Agent"
    assert agent["model_name"] == "glm-5.3-flash"
    assert agent["config_name"] == "glm-5.3-flash"
    assert t["options"]["reasoning_effort_level"] == "extra_high"
    text = t["input"]["user_message"]["messages"][0]["text_content"]
    assert "be brief" in text and "say hi" in text
    assert t["history_id_list"] == []
    turn = t["turn"]
    assert re.fullmatch(r"[0-9a-f]{24}", turn["user_message_id"])
    assert re.fullmatch(r"[0-9a-f]{32}", turn["conversation_id"])
    assert re.fullmatch(r"arun_[0-9a-f]{20}", turn["agent_run_id"])
    rc = t["run_context"]["base_render_context"]["render_context"]
    vars_ = json.loads(rc["variables"])
    assert vars_["unique_user_id"] == "123456789012345"
    assert "say hi" in vars_["input"]
    assert json.loads(vars_["external_memory_context"])["requestId"] == turn["user_message_id"]


def test_effort_names_map_onto_v5_three_levels():
    def level(e):
        return _open(_ask(_body(reasoning_effort=e), effort=e))["options"]["reasoning_effort_level"]

    assert level("max") == "extra_high"
    assert level("xhigh") == "extra_high"
    assert level("low") == "light"
    assert level("minimal") == "light"
    assert level("medium") == "high"
    assert level("") == "high"


def test_other_function_names_agent_v5_routes_by():
    t = _open(_ask(fn="solo_work_lite"))
    agent = t["run_context"]["agent"]
    assert agent["agent_type"] == "solo_work_lite"
    assert agent["agent_name"] == "solo_work_lite"
    assert agent["agent_id"] == "solo_work_lite"


def test_declared_tools_ride_as_client_deferred_mcp_tools():
    req = _ask(_body(tools=TOOLS))
    t = _open(req)
    cap = t["run_context"]["capabilities"]
    assert cap["available_tool_list"] == v5.V5_TOOL_LIST
    assert len(cap["available_tool_list"]) == 16
    assert cap["available_tool_list"][:2] == ["ToolSearch", "DeferExecuteTool"]
    assert cap["mcp_tool_names"] == {"client": ["bash"]}
    assert cap["mcp_tools"][0]["tools"][0]["name"] == "bash"
    assert "command" in cap["mcp_tools"][0]["tools"][0]["input_schema"]
    assert list(req["tools"].keys()) == ["bash"]
    none = _open(_ask(_body(tools=TOOLS, tool_choice="none")))
    assert none["run_context"]["capabilities"]["mcp_tools"] == []
    assert none["run_context"]["capabilities"]["available_tool_list"] == v5.V5_TOOL_LIST


def test_named_tool_choice_offers_that_tool_alone():
    body = _body(tools=TOOLS + WEATHER,
                 tool_choice={"type": "function", "function": {"name": "weather"}})
    req = _ask(body)
    assert list(req["tools"].keys()) == ["weather"]
    t = _open(req)
    assert t["run_context"]["capabilities"]["mcp_tool_names"] == {"client": ["weather"]}


def test_hidden_seed_code_aliases_are_asked_as_doubao_seed_code():
    for name in ("Doubao_1_6", "doubao-for-auto"):
        b = _body(model=name)
        t = _open(_ask(b))
        assert t["run_context"]["agent"]["model_name"] == "Doubao-Seed-Code"


def test_chat_with_tools_teaches_tool_search_then_defer_execute():
    text = _text(_ask(_body(tools=TOOLS)))
    assert "[Tool use in this session]" in text
    assert 'ToolSearch({"tool_names":["bash"]})' in text
    assert 'DeferExecuteTool({"toolName":"bash"' in text
    assert "ToolSearch" not in _text(_ask(_body()))


def test_long_conversation_drops_oldest_turns_and_keeps_newest_and_system():
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "the task"}]
    for i in range(60):
        messages.append({"role": "user", "content": f"turn {i} " + "x" * 20000})
        messages.append({"role": "assistant", "content": f"answer {i} " + "y" * 20000})
    messages.append({"role": "user", "content": "final question"})
    text = _text(_ask(_body(messages=messages)))
    assert text.startswith("sys\n\n")
    assert "final question" in text
    assert "turn 0 " not in text
    assert "[Earlier messages were omitted.]" in text
    assert _open(_ask(_body(messages=messages)))["run_context"]["agent"]["model_name"] == "glm-5.3-flash"


def test_single_message_over_budget_keeps_its_tail_and_system():
    long = "x" * 600000
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": long + " THE-END"}]
    text = _text(_ask(_body(messages=messages)))
    assert text.startswith("sys\n\n")
    assert "THE-END" in text
    assert "[The start of this message was omitted.]" in text


def test_omission_marker_has_no_numbers_or_limit_words():
    messages = [{"role": "system", "content": "sys"}]
    for i in range(40):
        messages.append({"role": "user", "content": f"m{i} " + "x" * 20000})
    text = _text(_ask(_body(messages=messages)))
    m = re.search(r"\[[^\]]*omitted[^\]]*\]", text)
    assert m and not re.search(r"flatten|budget|limit|token|\d", m.group(0), re.I)


def test_dense_text_counts_at_measured_token_cost():
    dense = '{"k":1234567890,"v":"abcdefghij"},' * 8000
    messages = [{"role": "user", "content": "the task"}]
    for i in range(6):
        messages.append({"role": "assistant" if i % 2 else "user",
                         "content": f"turn {i} " + dense})
    messages.append({"role": "user", "content": "final question"})
    text = _text(_ask(_body(messages=messages)))
    assert "final question" in text
    assert len(text) < 700_000


# ---------------------------------------------------------------------------
# v5Events
# ---------------------------------------------------------------------------
def test_events_stream_text_and_reasoning_and_end_with_usage_and_done(monkeypatch):
    ev, _ = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("reasoning_delta", {"delta": "thinking "}),
        ("output_text_delta", {"delta": "Hel"}),
        ("output_text_delta", {"delta": "lo"}),
        ("token_usage", {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    assert "".join(d.get("response", "") for e, d in ev if e == "output") == "Hello"
    assert [d["reasoning_content"] for e, d in ev if e == "output" and "reasoning_content" in d] == ["thinking "]
    usage = [d for e, d in ev if e == "token_usage"][-1]
    assert usage == {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14}
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_completed_turn_without_finish_reason_is_stop(monkeypatch):
    ev, _ = _run_events(monkeypatch, [
        ("output_text_delta", {"delta": "ok"}),
        ("request_completion", {"status": "completed"}),
    ])
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_declared_tool_called_directly_becomes_tool_call(monkeypatch):
    req = _ask(_body(tools=TOOLS))
    ev, _ = _run_events(monkeypatch, [
        ("tool_call_delta", {"tool_call_id": "tc1", "tool_name": "bash",
                             "arguments_delta": '{"command":"ls"}'}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ], v5d=req)
    calls = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")]
    assert len(calls) == 1 and calls[0][0]["function"]["name"] == "bash"
    assert json.loads(calls[0][0]["function"]["arguments"]) == {"command": "ls"}
    assert ev[-1] == ("done", {"finish_reason": "tool_calls"})


def test_defer_execute_arguments_split_joined_at_any_depth(monkeypatch):
    pieces = [
        {"params": "", "toolName": "bash"},
        {"params": {"command": "python3 - <<'EOF"}},
        {"params": {"command": "'\nfor i in range(1,"}},
        {"params": {"command": " 6):\n    print(i)\nEOF"}},
    ]
    req = _ask(_body(tools=TOOLS))
    events = [("tool_call_delta", {"tool_call_id": "tc1", "tool_name": "DeferExecuteTool",
                                   "arguments_delta": json.dumps(p)})
              for p in pieces]
    events.append(("request_completion", {"status": "completed", "finish_reason": "tool_calls"}))
    ev, _ = _run_events(monkeypatch, events, v5d=req)
    calls = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")]
    assert len(calls) == 1 and calls[0][0]["function"]["name"] == "bash"
    assert json.loads(calls[0][0]["function"]["arguments"]) == {
        "command": "python3 - <<'EOF'\nfor i in range(1, 6):\n    print(i)\nEOF"}
    assert ev[-1] == ("done", {"finish_reason": "tool_calls"})


def test_arguments_cut_anywhere_in_json_joined(monkeypatch):
    arguments = json.dumps({"toolName": "bash", "params": {"command": 'echo "a\nb"'}})
    pieces = [arguments[i:i + 7] for i in range(0, len(arguments), 7)]
    events = [("tool_call_delta", {"tool_call_id": "tc1", "tool_name": "DeferExecuteTool",
                                   "arguments_delta": p}) for p in pieces]
    events.append(("request_completion", {"status": "completed", "finish_reason": "tool_calls"}))
    ev, _ = _run_events(monkeypatch, events, v5d=_ask(_body(tools=TOOLS)))
    call = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")][0][0]
    assert call["function"]["name"] == "bash"
    assert json.loads(call["function"]["arguments"]) == {"command": 'echo "a\nb"'}


def test_undeclared_tool_is_never_run_as_similar_name(monkeypatch):
    tools = [{"type": "function", "function": {"name": "kill_bash",
                                                "parameters": {"type": "object", "properties": {}}}}]
    events = [
        ("tool_call_delta", {"tool_call_id": "tc1", "tool_name": "DeferExecuteTool",
                             "arguments_delta": json.dumps({"toolName": "Bash",
                                                            "params": {"command": "ls"}})}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ]
    ev, _ = _run_events(monkeypatch, events, v5d=_ask(_body(tools=tools)))
    call = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")][0][0]
    assert call["function"]["name"] == "Bash"


def test_error_event_reaches_with_code_and_4026_maps_to_400(monkeypatch):
    ev, _ = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("error", {"code": 4026, "message": "no consumed history prefix available for compaction"}),
    ])
    assert ev == [("error", {"code": 4026,
                             "message": "no consumed history prefix available for compaction"})]
    assert v5._err_status(4026) == 400
    assert v5._err_status("V5_STALL") == 400
    assert v5._err_status(4011) == 200


def test_stream_ended_before_request_completion_is_error(monkeypatch):
    ev, _ = _run_events(monkeypatch, [("output_text_delta", {"delta": "cut"})])
    assert ev[-1][0] == "error"
    assert ev[-1][1]["code"] is None


def test_non_completed_status_keeps_status_code(monkeypatch):
    ev, _ = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("request_completion", {"status": "compaction_required"}),
    ])
    assert ev[-1][0] == "error"
    assert ev[-1][1]["code"] == "V5_COMPACTION_REQUIRED"
    assert "compaction_required" in ev[-1][1]["message"]


def test_usage_cleaning_drops_zero_cache_and_keeps_reasoning(monkeypatch):
    ev, _ = _run_events(monkeypatch, [
        ("output_text_delta", {"delta": "ok"}),
        ("token_usage", {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
                         "reasoning_tokens": 3, "cache_read_input_tokens": 0,
                         "cache_creation_input_tokens": 0}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    usage = [d for e, d in ev if e == "token_usage"][-1]
    assert usage == {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
                     "reasoning_tokens": 3}


# ---------------------------------------------------------------------------
# 多轮续问：只思考追问 / 裸名工具被拒追问 / ToolSearch
# ---------------------------------------------------------------------------
def test_reasoning_only_round_is_asked_again_on_same_context(monkeypatch):
    again = _Resp(events=[
        ("output_text_delta", {"delta": "the answer"}),
        ("token_usage", {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("history", {"history": {"history_id": "h1"}}),
        ("reasoning_delta", {"delta": "thinking only"}),
        ("token_usage", {"prompt_tokens": 10, "completion_tokens": 4,
                         "total_tokens": 14, "reasoning_tokens": 4}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], script=[again])
    assert "".join(d["response"] for e, d in ev if e == "output" and d.get("response")) == "the answer"
    assert len(client.requests) == 1
    body = _sent(client.requests[0])
    assert body["context_id"] == "ctx_1"
    assert body["history_id_list"] == ["h1"]
    assert re.search(r"reasoning only", body["input"]["user_message"]["messages"][0]["text_content"], re.I)
    usage = [d for e, d in ev if e == "token_usage"][-1]
    assert usage == {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17,
                     "reasoning_tokens": 4}
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_reasoning_only_is_asked_again_at_most_three_times(monkeypatch):
    only_think = [
        ("reasoning_delta", {"delta": "still thinking"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ]
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("reasoning_delta", {"delta": "thinking only"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], script=[_Resp(events=only_think) for _ in range(5)])
    assert len(client.requests) == 3
    assert not any(e == "output" and d.get("response") for e, d in ev)
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_round_that_wrote_text_is_not_asked_again(monkeypatch):
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("output_text_delta", {"delta": "done"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], script=[_Resp(events=[("output_text_delta", {"delta": "nope"}),
                             ("request_completion", {"status": "completed"})])])
    assert len(client.requests) == 0
    assert "".join(d["response"] for e, d in ev if e == "output" and d.get("response")) == "done"


def test_round_with_no_context_id_is_not_asked_again(monkeypatch):
    ev, client = _run_events(monkeypatch, [
        ("reasoning_delta", {"delta": "thinking only"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], script=[_Resp(events=[("output_text_delta", {"delta": "nope"})])])
    assert len(client.requests) == 0
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_round_is_asked_on_only_when_there_is_something_to_ask_for(monkeypatch):
    # 有 tools、有被拒历史、但这一轮已经写了回答：不再追问
    refused = ("history", {"history": {
        "history_id": "h2", "source": "bash",
        "messages": "Tool's name bash is not available in given tool list"}})
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        refused,
        ("output_text_delta", {"delta": "the answer"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], v5d=_ask(_body(tools=TOOLS)))
    assert len(client.requests) == 0
    assert "".join(d["response"] for e, d in ev if e == "output" and d.get("response")) == "the answer"
    # 声明了 tools，但这一轮什么都没发生（没有思考、没有拒绝、没有文本）
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], v5d=_ask(_body(tools=TOOLS)))
    assert len(client.requests) == 0
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_tool_search_round_answered_from_declared_tools_then_continued(monkeypatch):
    again = _Resp(events=[
        ("context_config", {"context_id": "ctx_2"}),
        ("output_text_delta", {"delta": "上海晴"}),
        ("token_usage", {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    req = _ask(_body(tools=WEATHER))
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("history", {"history": {"history_id": "h1"}}),
        ("tool_call_delta", {"tool_call_id": "s1", "tool_name": "ToolSearch",
                             "arguments_delta": '{"tool_names":["weather"]}'}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ], script=[again], v5d=req)
    assert len(client.requests) == 1
    body = _sent(client.requests[0])
    assert body["context_id"] == "ctx_1" and body["history_id_list"] == ["h1"]
    tr = body["input"]["tool_results"]
    assert tr["results"][0]["tool_call_id"] == "s1"
    assert tr["results"][0]["tool_name"] == "ToolSearch"
    assert tr["results"][0]["status"] == "success"
    assert "## weather" in tr["results"][0]["content"]
    assert "Parameters:" in tr["results"][0]["content"]
    assert "".join(d["response"] for e, d in ev if e == "output" and d.get("response")) == "上海晴"
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_tool_search_tool_result_flows_into_following_call(monkeypatch):
    req = _ask(_body(tools=WEATHER))
    again = _Resp(events=[
        ("tool_call_delta", {"tool_call_id": "tc1", "tool_name": "DeferExecuteTool",
                             "arguments_delta": '{"toolName":"weather","params":{"city":"上海"}}'}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ])
    ev, _ = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("tool_call_delta", {"tool_call_id": "s1", "tool_name": "ToolSearch",
                             "arguments_delta": '{"tool_names":["weather"]}'}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ], script=[again], v5d=req)
    calls = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")]
    assert len(calls) == 1 and calls[0][0]["function"]["name"] == "weather"
    assert json.loads(calls[0][0]["function"]["arguments"]) == {"city": "上海"}
    assert ev[-1] == ("done", {"finish_reason": "tool_calls"})


def test_bare_name_tool_call_refused_is_asked_again_through_tool_search(monkeypatch):
    again = _Resp(events=[
        ("reasoning_delta", {"delta": "make the call"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    req = _ask(_body(tools=TOOLS))
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_r"}),
        ("history", {"history": {"history_id": "h1"}}),
        ("output_text_delta", {"delta": "我先查一下"}),
        ("history", {"history": {
            "history_id": "h2", "source": "bash",
            "messages": json.dumps({"role": "tool",
                                    "content": "Tool's name bash is not available in given tool list"})}}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ], script=[again], v5d=req)
    assert len(client.requests) == 1
    body = _sent(client.requests[0])
    assert body["context_id"] == "ctx_r"
    assert body["history_id_list"] == ["h1", "h2"]
    text = body["input"]["user_message"]["messages"][0]["text_content"]
    assert "ToolSearch" in text and "bash" in text
    assert "".join(d["response"] for e, d in ev if e == "output" and d.get("response")) == "我先查一下"
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_refusal_history_message_object_asked_again(monkeypatch):
    req = _ask(_body(tools=TOOLS))
    again = _Resp(events=[
        ("output_text_delta", {"delta": "the answer"}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ])
    ev, client = _run_events(monkeypatch, [
        ("context_config", {"context_id": "ctx_1"}),
        ("history", {"history": {
            "history_id": "h1", "source": "bash",
            "messages": [{"role": "tool",
                          "content": "Tool's name bash is not available in given tool list"}]}}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ], script=[again], v5d=req)
    assert len(client.requests) == 1
    assert "bash" in _sent(client.requests[0])["input"]["user_message"]["messages"][0]["text_content"]
    assert ev[-1] == ("done", {"finish_reason": "stop"})


# ---------------------------------------------------------------------------
# 对话入口：function 轮换 / 404 回退 / 4026 → 400
# ---------------------------------------------------------------------------
def test_v5_functions_order():
    assert v5.v5_functions({"listed_by": "chat_v3"})[:3] == ["solo_agent", "chat_v3", "solo_work_lite"]
    assert v5.v5_functions(None)[0] == "solo_agent"
    assert v5.v5_functions({"listed_by": "solo_agent"}) == ["solo_agent", "chat_v3", "solo_work_lite",
                                                           "solo_agent_lite", "solo_coder"]


def test_function_rotation_on_5900000(monkeypatch):
    client = _ScriptClient(
        _Resp(events=[("error", {"code": 5900000, "message": "V5 request failed"})]),
        _Resp(events=[("output_text_delta", {"delta": "ok"}),
                      ("token_usage", {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}),
                      ("request_completion", {"status": "completed", "finish_reason": "stop"})]),
    )
    monkeypatch.setattr(v5.http, "get_client", lambda: client)
    out = asyncio.run(v5.collect_chat(ACCOUNT, _body(), "jwt-1", {"listed_by": "chat_v3"}))
    assert out["choices"][0]["message"]["content"] == "ok"
    assert out["model"] == "glm-5.3-flash"
    assert out["usage"] == {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
    assert len(client.requests) == 2
    assert _sent(client.requests[0])["run_context"]["agent"]["function"] == "solo_agent"
    assert _sent(client.requests[1])["run_context"]["agent"]["function"] == "chat_v3"


def test_v5_error_event_before_output_raises_4026_as_400(monkeypatch):
    client = _ScriptClient(_Resp(events=[
        ("error", {"code": 4026, "message": "no consumed history prefix available for compaction"}),
    ]))
    monkeypatch.setattr(v5.http, "get_client", lambda: client)
    with pytest.raises(wire.UpstreamError) as ei:
        asyncio.run(v5.collect_chat(ACCOUNT, _body(), "jwt-1", None))
    assert ei.value.status == 400
    assert "no consumed history prefix" in ei.value.body


def test_v5_stream_chat_emits_openai_chunks(monkeypatch):
    client = _ScriptClient(_Resp(events=[
        ("reasoning_delta", {"delta": "think"}),
        ("output_text_delta", {"delta": "Hel"}),
        ("output_text_delta", {"delta": "lo"}),
        ("token_usage", {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}),
        ("request_completion", {"status": "completed", "finish_reason": "stop"}),
    ]))
    monkeypatch.setattr(v5.http, "get_client", lambda: client)

    async def run():
        return [c async for c in v5.stream_chat(ACCOUNT, _body(), "jwt-1", None)]

    chunks = asyncio.run(run())
    datas = _chunks_data(chunks)
    assert datas[0]["choices"][0]["delta"] == {"reasoning_content": "think"}
    assert "".join(d["choices"][0]["delta"].get("content", "")
                   for d in datas if d["choices"]) == "Hello"
    assert any(d["choices"] and d["choices"][0].get("finish_reason") == "stop" for d in datas)
    assert [d["usage"] for d in datas if d.get("usage")] == [
        {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}]
    assert chunks[-1] == "data: [DONE]\n\n"
    req = client.requests[0]
    assert req["url"] == v5.V5_HOST + v5.V5_PATH
    assert req["headers"]["x-request-pin"]
    sent = _sent(req)
    assert sent["run_context"]["agent"]["model_name"] == "glm-5.3-flash"


def test_stream_error_after_output_injects_error_and_done(monkeypatch):
    client = _ScriptClient(_Resp(events=[
        ("output_text_delta", {"delta": "partial"}),
        ("error", {"code": 4008, "message": "quota exhausted"}),
    ]))
    monkeypatch.setattr(v5.http, "get_client", lambda: client)
    cooled = []
    monkeypatch.setattr(v5, "_cool_after_output",
                        lambda account, code, msg, model: cooled.append(code))
    account = dict(ACCOUNT)

    async def run():
        return [c async for c in v5.stream_chat(account, _body(), "jwt-1", None)]

    chunks = asyncio.run(run())
    assert "".join(json.loads(c[6:])["choices"][0]["delta"].get("content", "")
                   for c in chunks if c.startswith("data: {") and
                   json.loads(c[6:]).get("choices")) == "partial"
    err = [c for c in chunks if c.startswith("event: error")]
    assert err and json.loads(err[0].split("data: ", 1)[1])["error"]["code"] == 4008
    assert account["_stream_error"] == "quota exhausted"
    assert cooled == [4008]
    assert chunks[-1] == "data: [DONE]\n\n"


def test_404_v5_falls_back_to_v3_for_solo(monkeypatch):
    v3 = _Resp(events=[
        ("output", {"response": "v3ok"}),
        ("done", {"finish_reason": "stop"}),
    ])
    client = _ScriptClient(_Resp(status_code=404, text="not found"), v3)
    monkeypatch.setattr(v5.http, "get_client", lambda: client)

    async def run():
        return [c async for c in tsolo.stream_chat(ACCOUNT, _body(), "jwt-1", None)]

    chunks = asyncio.run(run())
    assert len(client.requests) == 2
    assert "/v5/generate" in client.requests[0]["url"]
    assert client.requests[1]["url"] == tsolo.CHAT_URL
    datas = _chunks_data(chunks)
    assert "v3ok" in "".join(d["choices"][0]["delta"].get("content", "") for d in datas)


def test_404_v5_falls_back_to_v3_for_work(monkeypatch):
    v3 = _Resp(events=[
        ("output", {"response": "v3ok"}),
        ("token_usage", {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
        ("turn_completion", {"finish_reason": "end_turn"}),
    ])
    client = _ScriptClient(_Resp(status_code=404, text="not found"), v3)
    monkeypatch.setattr(w.http, "get_client", lambda: client)
    out = asyncio.run(w.collect_chat(ACCOUNT, _body(), "jwt-1", None))
    assert len(client.requests) == 2
    assert client.requests[1]["url"] == w.CHAT_URL
    assert out["choices"][0]["message"]["content"] == "v3ok"
    assert out["choices"][0]["finish_reason"] == "stop"


def test_json_200_instead_of_sse_is_an_error(monkeypatch):
    client = _ScriptClient(_Resp(status_code=200, text='{"code": 5900000, "message": "V5 request failed"}',
                                 headers={"content-type": "application/json"}),
                           _Resp(events=[("output_text_delta", {"delta": "ok"}),
                                         ("request_completion", {"status": "completed"})]))
    monkeypatch.setattr(v5.http, "get_client", lambda: client)
    out = asyncio.run(v5.collect_chat(ACCOUNT, _body(), "jwt-1", None))
    assert out["choices"][0]["message"]["content"] == "ok"
    assert len(client.requests) == 2


def test_dispatch_passes_model_meta_to_both_trae_channels(monkeypatch):
    from app.services.proxy import dispatch, pool

    seen = {}

    class FakeModule:
        class UpstreamError(Exception):
            pass

        async def collect_chat(self, account, body, token, **extra):
            seen.clear()
            seen.update(extra)
            return {"ok": True}

        async def stream_chat(self, account, body, token, **extra):
            seen.clear()
            seen.update(extra)
            yield "data: [DONE]\n\n"

    monkeypatch.setattr(dispatch, "_module_for", lambda acc: FakeModule())
    monkeypatch.setattr(dispatch, "_prepare_account", lambda acc: (None, "tok"))
    meta = {"listed_by": "solo_agent"}
    for channel in (pool.CH_SOLO, pool.CH_WORK):
        account = {"id": "trae-a1", "platform": "trae", "_channel": channel}
        out = asyncio.run(dispatch._run_once(
            "trae", account, _body(), False, model_meta=meta, user_id="u1",
            model="glm-5.3-flash"))
        assert out["ok"] and seen == {"model_meta": meta}
        out = asyncio.run(dispatch._run_once(
            "trae", account, _body(), True, model_meta=meta, user_id="u1",
            model="glm-5.3-flash"))
        assert out["ok"] and seen == {"model_meta": meta}

def test_v5_args_arrays_merge_by_index_with_placeholders():
    # magpie 0.2.105：同一下标累计，后续片的 {} / "" 占位不能覆盖已发内容。
    pieces = [
        json.dumps({"questions": [{"question": "选哪个?", "options": [{"label": "A"}]}]}),
        json.dumps({"questions": [{"question": "", "options": [{}, {"label": "B"}]}]}),
        json.dumps({"questions": [{"question": "", "options": [{}, {"label": ""}]}]}),
    ]
    out = v5._merge_v5_args(pieces)
    assert out == {"questions": [{"question": "选哪个?",
                                  "options": [{"label": "A"}, {"label": "B"}]}]}


def test_v5_args_array_inside_array_and_empty_placeholders_keep_value():
    pieces = [
        json.dumps({"groups": [[{"name": "a", "tags": ["x"]}], {"keep": 1}], "slot": "old"}),
        json.dumps({"groups": [[{"name": "", "tags": ["", "y"]}], {}], "slot": "", "empty": []}),
    ]
    out = v5._merge_v5_args(pieces)
    assert out["groups"] == [[{"name": "a", "tags": ["x", "y"]}], {"keep": 1}]
    assert out["slot"] == "old"
    assert out["empty"] == []


def test_v5_usage_keeps_first_prompt_and_cache_read():
    # magpie 0.2.107：多轮续问共享首轮 prompt；cache read 取首轮形状，不累加。
    merged = v5._sum_usage(None, {"prompt_tokens": 100, "completion_tokens": 10,
                                  "cache_read_input_tokens": 40,
                                  "cache_creation_input_tokens": 5})
    merged = v5._sum_usage(merged, {"prompt_tokens": 160, "completion_tokens": 20,
                                    "cache_read_input_tokens": 120,
                                    "cache_creation_input_tokens": 8})
    assert merged["prompt_tokens"] == 100
    assert merged["cache_read_input_tokens"] == 120
    assert merged["cache_creation_input_tokens"] == 8
    assert merged["completion_tokens"] == 30
    assert merged["total_tokens"] == 130
