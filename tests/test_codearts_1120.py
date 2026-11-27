"""CodeArts 反代对齐 magpie 0.3.25（plugins#1120 / #1121 相关请求侧口径）。

1. 大陆网关**任何非空 stop 都拒收**（字符串也一样），必须整条删掉；
2. GLM 系列带工具时要 ``tool_stream: true``，否则参数憋在最后一次性发，
   网关 60s 收不到字节就掐流。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms.codearts import proxy  # noqa: E402


def _body(**extra):
    base = {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]}
    base.update(extra)
    return proxy.prepare_chat_body(base)["body"]


def test_stop_is_dropped_even_as_string():
    out = _body(stop="\n\n")
    assert "stop" not in out


def test_stop_list_is_dropped():
    out = _body(stop=["END", "STOP"])
    assert "stop" not in out


def test_stop_absent_stays_absent():
    assert "stop" not in _body()


def test_glm_with_tools_asks_tool_stream():
    out = proxy.prepare_chat_body({
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
    })["body"]
    assert out["tool_stream"] is True


def test_glm_without_tools_does_not_ask_tool_stream():
    out = proxy.prepare_chat_body({
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "hi"}],
    })["body"]
    assert "tool_stream" not in out


def test_non_glm_keeps_no_tool_stream():
    out = proxy.prepare_chat_body({
        "model": "deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
    })["body"]
    assert "tool_stream" not in out


def test_client_supplied_tool_stream_untouched():
    out = proxy.prepare_chat_body({
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "tool_stream": False,
    })["body"]
    assert out["tool_stream"] is False
