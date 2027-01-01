"""2027-01-02 维护：Qoder tool_choice 过滤 + WorkBuddy 401 响应码判断。"""
import pytest

from app.platforms.qoder import proxy as qp
from app.platforms.workbuddy import proxy as wp


def _tool(name):
    return {"type": "function", "function": {
        "name": name, "parameters": {"type": "object", "properties": {}}}}

def _chat(choice):
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}],
            "tools": [_tool("read_file"), _tool("run")]}
    if choice is not None:
        body["tool_choice"] = choice
    return body


def test_qoder_only_offers_tools_allowed_by_tool_choice():
    names = lambda b: [t["function"]["name"] for t in b.get("tools", [])]
    assert names(qp.prepare_body(_chat(None))) == ["read_file", "run"]
    assert names(qp.prepare_body(_chat("auto"))) == ["read_file", "run"]
    assert names(qp.prepare_body(_chat("required"))) == ["read_file", "run"]
    assert names(qp.prepare_body(_chat({"type": "function",
                                        "function": {"name": "read_file"}}))) == ["read_file"]
    assert "tools" not in qp.prepare_body(_chat("none"))
    assert "tools" not in qp.prepare_body(_chat({"type": "function",
                                                 "function": {"name": "missing"}}))


def test_qoder_named_or_required_tells_model_to_call_a_tool():
    def text(b):
        sys = [m for m in b["messages"] if m.get("role") == "system"]
        assert sys
        c = sys[0]["content"]
        return c if isinstance(c, str) else "".join(x.get("text", "") for x in c)
    assert "You must call an available function" not in text(qp.prepare_body(_chat("auto")))
    assert "You must call an available function" in text(qp.prepare_body(_chat("required")))
    assert "You must call an available function" in text(qp.prepare_body(_chat(
        {"type": "function", "function": {"name": "read_file"}})))
    assert "You must call an available function" not in text(qp.prepare_body(_chat("none")))


def test_workbuddy_refusal_code_reads_workbuddy_code_only():
    class R:
        def __init__(self, ctype="application/json"):
            self.headers = {"content-type": ctype}
    assert wp._refusal_code(R(), '{"code":12153,"msg":"expired"}') == 12153
    assert wp._refusal_code(R(), '{"msg":"expired"}') == 0
    assert wp._refusal_code(R(), "") == 0
    assert wp._refusal_code(R("text/html"), '{"code":12153}') == 0
    assert wp._refusal_code(R(), "not json") == 0


def test_autoclaw_refresh_400000_requires_not_signed_in_message(monkeypatch):
    from app.platforms.autoclaw.client import AutoClawClient

    c = AutoClawClient({"accessToken": "a", "refreshToken": "r"})
    monkeypatch.setattr(c, "_post", lambda *a, **k: {
        "code": 400000, "msg": "系统繁忙，请稍后再试", "_status": 200})
    assert c.refresh() is False
    assert c.cred.get("_refresh_rejected") is not True

    c2 = AutoClawClient({"accessToken": "a", "refreshToken": "r"})
    monkeypatch.setattr(c2, "_post", lambda *a, **k: {
        "code": 400000, "msg": "用户未登录，请重新登录", "_status": 200})
    assert c2.refresh() is False
    assert c2.cred.get("_refresh_rejected") is True
