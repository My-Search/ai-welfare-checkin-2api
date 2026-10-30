"""反代上游 HTTP 客户端与 SSE 解析。

- 异步客户端按**事件循环**隔离（``get_client``）：连接池/锁都是循环私有的，
  跨循环复用会 502 "Event loop is closed" 或静默挂起；同一循环内仍复用同一客户端。
- 同步客户端（``get_sync_client``）：给模型清单这类同步上下文使用，避免为了
  一个同步调用临时新建事件循环（那正是跨循环复用的来源）。
- 二者都是 HTTP/2 + ``trust_env=False`` 强制直连（与客户端 base.py 一致）。
- 默认 UA 取 ``config.UPSTREAM_USER_AGENT``（默认 ``undici``）：AutoClaw 国际版
  的阿里云边缘会拦截 httpx 默认 UA 并返回 405；平台模块自己设置的 UA 优先。
- ``iter_sse`` 逐帧解析上游 SSE（``event:`` / ``data:`` 跨行累积，空行分帧）。

超时策略：短请求用总超时；流式请求不限制**整流**时长（长回答可以跑很久），
但限制**两个数据块之间**的等待（``read=PROXY_STREAM_IDLE_TIMEOUT``）——上游返回
200 后静默（网关黑洞 / 内容过滤挂起）时只挂起到空闲超时，不会永远不返回。
"""
import asyncio
import json

import httpx

from ... import config

# 上游空闲（两个数据块之间）无数据的最长等待秒数。0 = 不限制（旧行为）。
UPSTREAM_IDLE_TIMEOUT = float(config.PROXY_STREAM_IDLE_TIMEOUT) or None

SHORT_TIMEOUT = httpx.Timeout(config.PROXY_TIMEOUT, connect=10.0)
STREAM_TIMEOUT = httpx.Timeout(None, connect=10.0, read=UPSTREAM_IDLE_TIMEOUT,
                               write=30.0, pool=10.0)

_client: httpx.AsyncClient | None = None

# 事件循环隔离：全局客户端绑定创建它的那个循环（连接池/锁都是循环私有的），
# 在其它循环里直接复用会报 "Event loop is closed" 或静默挂起。
# 故记录 client 所属循环，在别的循环里取用时新建一个**本循环自己的**客户端
# （线程局部，同一循环内仍全局复用，保持连接池收益）。
_owner_loop: asyncio.AbstractEventLoop | None = None
_local = None  # threading.local，持有该线程（及其中循环）的客户端


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        http2=True,
        trust_env=False,
        follow_redirects=False,
        timeout=SHORT_TIMEOUT,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        headers={"accept-encoding": "gzip, deflate",
                 "user-agent": config.UPSTREAM_USER_AGENT},
    )


def _thread_local():
    global _local
    if _local is None:
        import threading
        _local = threading.local()
    return _local


def _is_closed(client) -> bool:
    """客户端是否已关闭（兼容回归脚本注入的 FakeClient 等替身对象）。"""
    try:
        return bool(getattr(client, "is_closed", False))
    except Exception:
        return False


def _loop_dead(loop) -> bool:
    """事件循环是否已结束/关闭（结束的循环上不能再收发请求）。"""
    try:
        return loop is None or loop.is_closed() or not loop.is_running()
    except Exception:
        return True


def get_client() -> httpx.AsyncClient:
    """取当前事件循环可用的异步客户端（HTTP/2，直连）。

    - 主事件循环 / 同一线程+循环：复用同一个客户端（连接池收益不变）。
    - 线程池里自建临时循环：该循环自己的客户端（线程局部，循环内复用），
      避免跨循环复用把连接池搞坏（表现为 502 "Event loop is closed" 或挂起）。
    - 回归脚本直接给 ``http._client`` 赋值（含 MockTransport / FakeClient）时，
      视为「本循环的客户端」原样返回，保持既有测试语义。
    """
    global _owner_loop, _client
    loop = _running_loop()
    if loop is None:
        # 无运行中循环（纯同步上下文）：沿用旧的模块级客户端语义
        if _client is None:
            _client = _make_client()
        return _client

    if _client is not None and not _is_closed(_client) and (
            _owner_loop is loop or _owner_loop is None):
        # 同循环复用；_owner_loop 为空说明 client 是外部注入/在无循环上下文里
        # 创建的，就地认领给当前循环。
        _owner_loop = loop
        return _client

    local = _thread_local()
    cli = getattr(local, "client", None)
    owner = getattr(local, "loop", None)
    if cli is None or _is_closed(cli) or owner is not loop:
        cli = _make_client()
        local.client = cli
        local.loop = loop
    if _client is None or (_owner_loop is not None and _loop_dead(_owner_loop)):
        # 全局槽位空闲，或原 owner 循环已结束（临时循环退出）：由当前活着的
        # 循环接管，避免槽位被一个死循环的客户端长期占住。
        _client = cli
        _owner_loop = loop
    return cli


async def aclose() -> None:
    global _client, _owner_loop
    # 关闭当前上下文里可见的所有客户端：模块级的 + 本线程的
    clients = []
    if _client is not None:
        clients.append(_client)
    local = _thread_local()
    cli = getattr(local, "client", None)
    if cli is not None and cli is not _client:
        clients.append(cli)
    local.client = None
    local.loop = None
    _client = None
    _owner_loop = None
    for c in clients:
        try:
            await c.aclose()
        except Exception:
            pass
    close_sync_client()


_sync_client: httpx.Client | None = None


def get_sync_client() -> httpx.Client:
    """同步 HTTP 客户端（模型清单等同步上下文里的小请求用）。

    与异步客户端同一套直连策略（HTTP/2、``trust_env=False``、同超时）。
    模块级复用，httpx.Client 自身线程安全（多线程共享连接池）；不存在
    事件循环归属问题，故不会被跨循环复用搞坏。
    """
    global _sync_client
    if _sync_client is None or _sync_client.is_closed:
        _sync_client = httpx.Client(
            http2=True,
            trust_env=False,
            follow_redirects=False,
            timeout=SHORT_TIMEOUT,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            headers={"accept-encoding": "gzip, deflate",
                     "user-agent": config.UPSTREAM_USER_AGENT},
        )
    return _sync_client


def close_sync_client() -> None:
    global _sync_client
    if _sync_client is not None:
        try:
            _sync_client.close()
        except Exception:
            pass
        _sync_client = None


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
