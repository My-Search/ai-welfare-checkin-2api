"""反代上游 HTTP 客户端与 SSE 解析。

- 模块级 httpx.AsyncClient（HTTP/2，``trust_env=False`` 强制直连，避免系统代理
  干扰；与客户端 base.py 的直连策略一致）。
- ``iter_sse`` 逐帧解析上游 SSE（``event:`` / ``data:`` 跨行累积，空行分帧）。
"""
import json

import httpx

from ... import config

# 短请求（模型列表等）使用总超时；流式请求 read=None（不限制整流时长），
# 仅靠 connect 限制建连时间。
SHORT_TIMEOUT = httpx.Timeout(config.PROXY_TIMEOUT, connect=10.0)
STREAM_TIMEOUT = httpx.Timeout(None, connect=10.0, read=None,
                               write=30.0, pool=10.0)

_client: httpx.AsyncClient | None = None


def get_client() -> httpx.AsyncClient:
    """惰性创建全局异步客户端（HTTP/2，直连）。"""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            http2=True,
            trust_env=False,
            follow_redirects=False,
            timeout=SHORT_TIMEOUT,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            headers={"accept-encoding": "gzip, deflate"},
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def parse_sse_frame(event: str, data: str):
    """把一帧 SSE 解析为 (event, data_dict|None|raw_str)。

    - ``data: [DONE]`` → (event, "[DONE]")
    - 合法 JSON → (event, dict)
    - 其它 → (event, raw string)
    """
    data = data.strip()
    if not data:
        return event, None
    if data == "[DONE]":
        return event, "[DONE]"
    try:
        return event, json.loads(data)
    except (ValueError, TypeError):
        return event, data


async def iter_sse(response: httpx.Response):
    """逐帧异步迭代上游 SSE，yield (event_name, parsed_data)。

    parsed_data 为 dict / "[DONE]" / 原始字符串 / None。
    """
    event = ""
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        line = line.rstrip("\r")
        if line == "":
            if event or data_lines:
                yield parse_sse_frame(event, "\n".join(data_lines))
            event = ""
            data_lines = []
            continue
        if line.startswith(":"):
            continue  # 注释/心跳
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    # 流结束但还有未分帧数据
    if event or data_lines:
        yield parse_sse_frame(event, "\n".join(data_lines))
