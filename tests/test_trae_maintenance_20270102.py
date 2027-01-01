"""2027-01-02 维护：Trae v3/v5 工具槽位、客户端自有 ToolSearch、长上下文与 4011 回退。"""
import asyncio
import json

import pytest

from app.platforms.trae import proxy_solo as solo
from app.platforms.trae import proxy_v5 as v5
from app.platforms.trae import proxy_work as w
from app.platforms.trae.wire import UpstreamError

TOOLS = [{"type": "function", "function": {
    "name": "bash", "description": "run", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}}}}]
DEV = {"deviceId": "123456789012345",
       "deviceFingerprint": {"machine_id": "abcd"}}
WEATHER = [{"type": "function", "function": {
    "name": "weather", "description": "the weather",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]


def _body(tools=None, user="hi"):
    body = {"model": "glm-5", "messages": [{"role": "user", "content": user}]}
    if tools is not None:
        body["tools"] = tools
    return body


def test_v3_pads_task_tools_to_16_with_and_without_client_tools():
    with_tools = w.prepare_body(_body(TOOLS), uid="u-1", token="jwt", cred=DEV)
    assert len(with_tools["available_tool_list"]) == 16
    assert with_tools["available_tool_list"][0] == "client_bash"
    assert with_tools["available_tool_list"][1] == "client___trae_client_tool_slot_0"
    assert len(with_tools["mcp_tool_list"][0]["tools"]) == 16
    assert with_tools["mcp_tool_list"][0]["tools"][1]["name"] == "__trae_client_tool_slot_0"

    plain = w.prepare_body(_body(), uid="u-1", token="jwt", cred=DEV)
    assert len(plain["available_tool_list"]) == 16
    assert plain["available_tool_list"][0] == "client___trae_client_tool_slot_0"
    assert plain["mcp_tool_name"]["client"][0] == "__trae_client_tool_slot_0"


def test_v3_long_prompt_moves_full_text_to_input_and_keeps_tail_in_user_input():
    full = "A" * 270000 + "TAIL" + "B" * 500
    prompt = "User: " + full
    payload = w.prepare_body(_body(TOOLS, full), uid="u-1", token="jwt", cred=DEV)
    assert w.v3_input_size(payload) <= w.V3_INPUT_MAX
    sent = payload["user_input"]["messages"][0]["text_content"]
    assert len(sent) == 1000 and sent.endswith("B" * 500)
    assert json.loads(payload["user_input"]["query"])[0]["data"]["content"] == sent
    assert json.loads(payload["query"])[0]["data"]["content"] == sent
    variables = json.loads(payload["render_context"]["variables"])
    assert variables["input"] == prompt
    assert variables["raw_input"] == sent


def test_v3_slot_call_is_dropped_and_finish_becomes_stop():
    events = [
        ("output", {"response": "ok"}),
        ("tool_call", {"toolcall_id": "t1", "tool_name": "__trae_client_tool_slot_2",
                       "arguments": "{}"}),
        ("turn_completion", {"finish_reason": "tool_calls"}),
    ]
    parts = []
    async def run():
        async for p in w._iter_parts(_Resp(events), []):
            parts.append(p)
    asyncio.run(run())
    assert [p["text"] for p in parts if "text" in p] == ["ok"]
    assert not [p for p in parts if "call" in p]
    assert parts[-1] == {"finish": "stop"}


def test_v3_overlong_errors_map_to_400_context_length_exceeded():
    e = w._upstream_error({"code": 4026, "error": "prompt too long"})
    assert e.status == 400
    assert json.loads(e.body)["error"]["code"] == "context_length_exceeded"
    e2 = w._upstream_error({"code": 4011, "error": "access_rejected [U001]"})
    assert e2.status == 400
    assert json.loads(e2.body)["error"]["code"] == "context_length_exceeded"
    e3 = w._upstream_error({"code": 4011, "error": "access_rejected [U002]"})
    assert e3.status == 200
    assert json.loads(e3.body)["code"] == 4011


class _Resp:
    def __init__(self, events):
        self._lines = []
        for name, data in events:
            self._lines.append(f"event: {name}")
            self._lines.append("data: " + (data if isinstance(data, str)
                                           else json.dumps(data, ensure_ascii=False)))
            self._lines.append("")
        self.status_code = 200
        self.headers = {"content-type": "text/event-stream"}

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def aread(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _ask(monkeypatch, body):
    client = type("C", (), {"requests": []})()

    async def post(url, content=None, headers=None, timeout=None):
        client.requests.append((url, content, headers))
        raise AssertionError("unexpected continuation")

    async def stream(*a, **k):
        return None

    monkeypatch.setattr(v5.http, "get_client", lambda: type("HC", (), {"post": staticmethod(post), "stream": staticmethod(stream)})())
    return v5.build_v5_request(body, {"device_id": "123456789012345"}, "u-1", "jwt", "glm-5")


def _run_v5(monkeypatch, events, req):
    async def run():
        out = []
        async for ev in v5.v5_events(_Resp(events), v5=req, dev={"device_id": "1"},
                                     token="jwt", state={"cm": None}):
            out.append(ev)
        return out
    return asyncio.run(run())


def test_v5_slot_call_via_defer_is_dropped_and_finishes_stop(monkeypatch):
    req = _ask(monkeypatch, _body(TOOLS))
    events = [
        ("tool_call_delta", {"tool_call_id": "t1", "tool_name": "DeferExecuteTool",
                             "arguments_delta": json.dumps({
                                 "toolName": "__trae_client_tool_slot_3", "params": {}})}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ]
    ev = _run_v5(monkeypatch, events, req)
    assert not [d for e, d in ev if e == "output" and d.get("tool_calls")]
    assert ev[-1] == ("done", {"finish_reason": "stop"})


def test_v5_client_own_toolsearch_passes_through(monkeypatch):
    tools = [{"type": "function", "function": {
        "name": "ToolSearch", "description": "client own",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}]
    req = _ask(monkeypatch, _body(tools))
    events = [
        ("tool_call_delta", {"tool_call_id": "t1", "tool_name": "ToolSearch",
                             "arguments_delta": '{"query":"select:bash"}'}),
        ("request_completion", {"status": "completed", "finish_reason": "tool_calls"}),
    ]
    ev = _run_v5(monkeypatch, events, req)
    call = [d["tool_calls"] for e, d in ev if e == "output" and d.get("tool_calls")][0][0]
    assert call["function"]["name"] == "ToolSearch"
    assert json.loads(call["function"]["arguments"]) == {"query": "select:bash"}


def test_v5_toolsearch_with_trae_arg_is_still_traes_search(monkeypatch):
    tools = [{"type": "function", "function": {
        "name": "ToolSearch", "description": "client own",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}]
    req = _ask(monkeypatch, _body(tools))
    assert v5._SLOT_CALL_RE.match("__trae_client_tool_slot_0")
    assert v5._SLOT_CALL_RE.match("client___trae_client_tool_slot_9")


def test_v5_overlong_error_maps_to_400(monkeypatch):
    async def fake_turn(*a, **k):
        yield "error", {"code": 4026, "message": "prompt too long"}
    monkeypatch.setattr(v5, "_turn_events", fake_turn)
    with pytest.raises(UpstreamError) as ei:
        asyncio.run(v5.collect_chat({}, {"model": "glm-5"}, "jwt"))
    assert ei.value.status == 400
    assert json.loads(ei.value.body)["error"]["code"] == "context_length_exceeded"


def test_solo_4011_falls_back_to_agent_task_collect(monkeypatch):
    async def refused(*a, **k):
        raise UpstreamError(403, json.dumps({"code": 4011, "message": "access_rejected [U002]"}))
    called = {}

    async def fake_task(account, body, token, meta=None):
        called["ok"] = True
        return {"choices": [{"message": {"content": "from task"}}]}

    monkeypatch.setattr(v5, "collect_chat", refused)
    monkeypatch.setattr(w, "collect_task_chat", fake_task)
    res = asyncio.run(solo.collect_chat({}, {"model": "glm-5", "messages": []}, "jwt"))
    assert called.get("ok") is True
    assert res["choices"][0]["message"]["content"] == "from task"


def test_work_4011_falls_back_to_agent_task_collect(monkeypatch):
    async def refused(*a, **k):
        raise UpstreamError(403, json.dumps({"code": 4011, "message": "access_rejected [U002]"}))
    called = {}

    async def fake_task(account, body, token, meta=None):
        called["ok"] = True
        return {"choices": [{"message": {"content": "task ok"}}]}

    monkeypatch.setattr(v5, "collect_chat", refused)
    monkeypatch.setattr(w, "collect_task_chat", fake_task)
    res = asyncio.run(w.collect_chat({}, {"model": "glm-5", "messages": []}, "jwt"))
    assert called.get("ok") is True
    assert res["choices"][0]["message"]["content"] == "task ok"
