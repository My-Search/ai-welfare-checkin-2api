"""MiniMax Code → OpenAI 兼容反代。

上游是 **Anthropic Messages** 协议：``POST {llm}/mavis/api/v1/llm/v1/messages``，
本模块做双向翻译（入站 OpenAI → Anthropic，出站 Anthropic → OpenAI），与
``app/platforms/zcode/proxy.py`` 同一套思路，但**不共用代码**：两者的出站
头族、会话口径与错误分类完全不同（zcode 是阿里云无痕验证 + 着装审查，
MiniMax 是 Mavis 头族 + 跨站重定向语义）。

上游请求头（mcode 口径，magpie ``loader.fetch``）：
``Authorization: Bearer`` + 占位 ``x-api-key: sk-xxx`` + ``User-Agent:
MiniMaxAgent`` + ``X-Mavis-Agent-Id: main`` + ``X-Mavis-Timezone-Offset`` +
``X-Mavis-Session-Id`` + ``anthropic-version``。

两个非显然的约束：

1. **``accept-encoding: identity``**：上游对「要求压缩」的聊天按单个 gzip
   member 返回，整段答完才 flush——流式会变成「所有事件同时到达」，首个
   token 要等最后一个。明确要求不压缩才是逐事件推送（magpie 注释）。
2. **不跟随跨主机重定向**：大陆网络访问国际站会被 Akamai 307 到 CN 站，CN
   站不认国际站 token；跟随重定向会被误读成「登录被拒」并白花一次 refresh。
   本模块把跨站重定向翻成 502 + 站点提示（``OtherSite`` 同语义）。

额度/积分耗尽的拒绝统一翻成 429，好让账号池换号（magpie ``answer``）。
"""
import json
import time
import urllib.parse
import uuid

from ...services.proxy import http
from . import constants as C


class UpstreamError(Exception):
    """上游失败：``status`` 供池分类（401 判登录失效、429 判额度耗尽）。"""

    def __init__(self, status: int, body: str):
        self.status = int(status or 502)
        self.body = body
        super().__init__(body)


# ---------------------------------------------------------------------------
# 入站：OpenAI chat/completions → Anthropic Messages
# ---------------------------------------------------------------------------
def _text_of(content) -> str:
    """内容（字符串 / 分片列表）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _as_int(value) -> int | None:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _user_blocks(content) -> list[dict]:
    """OpenAI user 内容 → Anthropic 内容块（文本 / 图片）。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    blocks: list[dict] = []
    for item in content:
        if isinstance(item, str):
            blocks.append({"type": "text", "text": item})
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            blocks.append({"type": "text", "text": item["text"]})
        elif kind == "image_url":
            source = _image_source(item.get("image_url"))
            if source:
                blocks.append({"type": "image", "source": source})
    return blocks


def _image_source(node) -> dict | None:
    """OpenAI ``image_url`` → Anthropic ``image.source``（data URL 拆 base64）。"""
    url = node.get("url") if isinstance(node, dict) else node
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if url.startswith("data:"):
        head, _, payload = url.partition(",")
        media = head[5:].split(";")[0] or "image/png"
        return {"type": "base64", "media_type": media, "data": payload}
    return {"type": "url", "url": url}


def prepare_chat_body(body: dict) -> dict:
    """OpenAI 请求体 → Anthropic Messages 请求体（就地返回新 dict）。

    映射要点：
    - ``system``/``developer`` 消息收成顶层 ``system`` 串（多个按空行拼接）；
    - ``role=tool`` → user 侧的 ``tool_result`` 块（Anthropic 要求紧跟在
      assistant 的 ``tool_use`` 之后）；
    - assistant 的 ``tool_calls`` → ``tool_use`` 块（``arguments`` 是 JSON 串，
      解不开时退化成 ``{"_raw": ...}`` 而不是丢调用）；
    - ``max_tokens`` 缺省 4096（Anthropic 必填），并按模型实测上限钳制；
    - ``stop`` → ``stop_sequences``；``reasoning_effort`` → ``output_config.effort``。
    """
    model = str(body.get("model") or "").strip()
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise UpstreamError(400, "请求缺少 messages 数组")

    system_parts: list[str] = []
    converted: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _text_of(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            converted.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": _text_of(content),
            }]})
        elif role == "assistant":
            converted.append({"role": "assistant",
                              "content": _assistant_blocks(msg, content)})
        else:
            blocks = _user_blocks(content)
            if blocks:
                converted.append({"role": "user", "content": blocks})

    if not converted:
        raise UpstreamError(400, "请求缺少可发送的消息内容")

    context_limit, output_limit = C.limits_of(model)
    max_tokens = _as_int(body.get("max_tokens")) or _as_int(
        body.get("max_completion_tokens")) or 4096
    if output_limit:
        max_tokens = min(max_tokens, output_limit)

    out: dict = {
        "model": model,
        "messages": converted,
        "max_tokens": max_tokens,
    }
    if system_parts:
        out["system"] = "\n\n".join(system_parts)
    for key in ("temperature", "top_p"):
        value = body.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = float(value)
    stop = _stop_sequences(body.get("stop"))
    if stop:
        out["stop_sequences"] = stop

    tools = _anthropic_tools(body.get("tools"))
    choice = body.get("tool_choice")
    if str(choice).strip().lower() == "none":
        tools = []                       # Anthropic 无 "none"：去 tools 即禁用
    if tools:
        out["tools"] = tools
        mapped = _anthropic_tool_choice(choice)
        if mapped:
            out["tool_choice"] = mapped

    C.apply_effort(out, str(body.get("reasoning_effort") or ""))
    out["stream"] = True      # 上游恒流式：非流式由 collect_chat 本地聚合
    return out


def _assistant_blocks(msg: dict, content) -> list[dict]:
    """assistant 消息 → 内容块（文本 + tool_use）；空内容给一个空文本块。"""
    blocks: list[dict] = []
    text = _text_of(content)
    if text:
        blocks.append({"type": "text", "text": text})
    for call in msg.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        blocks.append({
            "type": "tool_use",
            "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
            "name": name,
            "input": _tool_input(fn.get("arguments")),
        })
    return blocks or [{"type": "text", "text": ""}]


def _tool_input(raw) -> dict:
    """工具调用参数：JSON 串解成 dict，解不开塞 ``_raw``（不丢调用）。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"_raw": raw}
        except ValueError:
            return {"_raw": raw}
    return {}


def _stop_sequences(stop) -> list[str]:
    if isinstance(stop, str):
        return [stop] if stop else []
    if isinstance(stop, list):
        return [str(s) for s in stop if str(s or "").strip()]
    return []


def _anthropic_tools(tools) -> list[dict]:
    """OpenAI ``tools`` → Anthropic ``tools``（``function.parameters`` 即 schema）。"""
    if not isinstance(tools, list):
        return []
    mapped: list[dict] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not str(fn.get("name") or "").strip():
            continue
        schema = fn.get("parameters")
        mapped.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "input_schema": schema if isinstance(schema, dict) else {"type": "object"},
        })
    return mapped


def _anthropic_tool_choice(choice) -> dict | None:
    """OpenAI ``tool_choice`` → Anthropic 形态；``none`` 由调用方去掉 tools。"""
    if isinstance(choice, str):
        if choice == "auto":
            return {"type": "auto"}
        if choice == "required":
            return {"type": "any"}
        return None
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            name = str((choice.get("function") or {}).get("name") or "")
            if name:
                return {"type": "tool", "name": name}
        if choice.get("type") in ("auto", "any"):
            return {"type": choice["type"]}
    return None


# ---------------------------------------------------------------------------
# 出站：Anthropic 响应 → OpenAI
# ---------------------------------------------------------------------------
def _usage_of(usage: dict) -> dict:
    """Anthropic usage → OpenAI usage（含缓存命中明细）。"""
    usage = usage if isinstance(usage, dict) else {}
    prompt = _as_int(usage.get("input_tokens")) or 0
    output = _as_int(usage.get("output_tokens")) or 0
    cached = (_as_int(usage.get("cache_read_input_tokens"))
              or _as_int(usage.get("cache_creation_input_tokens")) or 0)
    out = {"prompt_tokens": prompt, "completion_tokens": output,
           "total_tokens": prompt + output}
    if cached:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return out


def anthropic_to_result(data: dict, model: str) -> dict:
    """Anthropic message → OpenAI chat.completion。"""
    texts: list[str] = []
    thinking: list[str] = []
    tool_calls: list[dict] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "thinking" and isinstance(block.get("thinking"), str):
            thinking.append(block["thinking"])
        elif kind == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {},
                                            ensure_ascii=False),
                },
            })
    message: dict = {"role": "assistant", "content": "".join(texts) or None}
    if thinking:
        message["reasoning_content"] = "".join(thinking)
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": str(data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(data.get("model") or model),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": C.STOP_REASON_MAP.get(data.get("stop_reason"), "stop"),
        }],
        "usage": _usage_of(data.get("usage")),
    }


class _StreamConverter:
    """Anthropic SSE 事件流 → OpenAI chunk 流（有状态）。"""

    def __init__(self, model: str):
        self.model = model
        self.chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.usage: dict = {}
        self.tool_seq = 0
        self.finished = False

    def start(self) -> str:
        return self._chunk({"role": "assistant", "content": ""})

    def done(self) -> str:
        return "data: [DONE]\n\n"

    def feed(self, event: dict) -> list[str]:
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message") or {}
            if message.get("id"):
                self.chunk_id = str(message["id"])
            usage = message.get("usage")
            if isinstance(usage, dict):
                self.usage.update(usage)
            return []
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = self.tool_seq
                self.tool_seq += 1
                return [self._chunk({"tool_calls": [{
                    "index": index,
                    "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""),
                                 "arguments": ""},
                }]})]
            return []
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                return [self._chunk({"content": delta["text"]})]
            if delta.get("type") == "thinking_delta" \
                    and isinstance(delta.get("thinking"), str):
                return [self._chunk({"reasoning_content": delta["thinking"]})]
            if delta.get("type") == "input_json_delta" \
                    and isinstance(delta.get("partial_json"), str):
                return [self._chunk({"tool_calls": [{
                    "index": max(self.tool_seq - 1, 0),
                    "function": {"arguments": delta["partial_json"]},
                }]})]
            return []
        if kind == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self.usage.update(usage)
            reason = C.STOP_REASON_MAP.get(
                (event.get("delta") or {}).get("stop_reason"), "stop")
            self.finished = True
            return [self._chunk({}, finish_reason=reason)]
        return []

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> str:
        payload = {
            "id": self.chunk_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta,
                         "finish_reason": finish_reason}],
        }
        if finish_reason is not None:
            payload["usage"] = _usage_of(self.usage)
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# 请求编排
# ---------------------------------------------------------------------------
def _headers(account: dict, access_token: str) -> dict:
    """上游聊天请求头（mcode 口径；会话 id 按账号稳定派生）。"""
    offset = -time.timezone if not time.daylight else -time.altzone
    session = str(account.get("_session_id") or "").strip()
    if not session:
        seed = str(account.get("id") or access_token or "")
        session = str(uuid.uuid5(uuid.NAMESPACE_URL, f"minimax-session:{seed}"))
        account["_session_id"] = session
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "accept-encoding": "identity",     # 见模块 docstring 第 1 条
        "Authorization": f"Bearer {access_token}",
        "x-api-key": C.PLACEHOLDER_API_KEY,
        "User-Agent": C.UA_CHAT,
        "X-Mavis-Agent-Id": C.MAVIS_AGENT_ID,
        "X-Mavis-Timezone-Offset": str(int(offset)),
        "X-Mavis-Session-Id": session,
        "anthropic-version": C.ANTHROPIC_VERSION,
    }


def chat_url(platform: str) -> str:
    return f"{C.api_base(C.site_of(platform))}/messages"


def _error_text(status: int, raw: str) -> str:
    """上游错误体 → 一句人话（尽量取 ``error.message``）。"""
    text = (raw or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:400] or f"上游返回 HTTP {status}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            said = err.get("message") or err.get("type")
            if said:
                return str(said)[:400]
        if isinstance(err, str) and err:
            return err[:400]
        for key in ("message", "msg", "status_msg"):
            if isinstance(data.get(key), str) and data[key]:
                return str(data[key])[:400]
        base = data.get("base_resp")
        if isinstance(base, dict) and base.get("status_msg"):
            return str(base["status_msg"])[:400]
    return text[:400] or f"上游返回 HTTP {status}"


def _quota_refusal(status: int, raw: str) -> bool:
    """402/403/429 且文案是额度/积分耗尽 → 统一 429（池换号）。"""
    if status not in (402, 403, 429):
        return False
    if status == 429:
        return True
    return bool(C.QUOTA_REFUSAL.search(raw or ""))


def _raise_for_status(status: int, raw: str) -> None:
    """非 2xx → UpstreamError（额度类归一 429）。"""
    message = _error_text(status, raw)
    if _quota_refusal(status, raw):
        raise UpstreamError(429, json.dumps(
            {"type": "error",
             "error": {"type": "rate_limit_error",
                       "message": f"usage limit reached: {message}"}},
            ensure_ascii=False))
    raise UpstreamError(status, message)


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式：yield OpenAI SSE 文本（含结尾 ``[DONE]``）。"""
    if not access_token:
        raise UpstreamError(401, "MiniMax 账号缺少 accessToken，请重新登录")
    payload = prepare_chat_body(body)
    url = chat_url(account.get("platform") or C.DEFAULT_SITE)
    headers = _headers(account, access_token)
    echo_model = str(body.get("model") or payload.get("model") or "")
    converter = _StreamConverter(echo_model)
    emitted = False
    saw_done = False

    client = http.get_client()
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            _raise_for_status(resp.status_code, raw)
        yield converter.start()
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                break
            if not isinstance(data, dict):
                continue
            if data.get("type") == "error":
                raw = json.dumps(data, ensure_ascii=False)
                if not emitted:
                    raise UpstreamError(200, _error_text(200, raw))
                account["_stream_error"] = raw[:300]
                break
            for frame in converter.feed(data):
                yield frame
            if data.get("type") == "content_block_delta":
                emitted = True
        if not converter.finished:
            # 上游没给 message_delta（连接断了/被截断）：补收尾帧，别让客户端等
            yield converter._chunk({}, finish_reason="stop")
        yield converter.done()
        if not saw_done:
            account["_stream_usage"] = _usage_of(converter.usage)


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：上游恒流式，这里聚合 SSE 成一个 chat.completion。"""
    if not access_token:
        raise UpstreamError(401, "MiniMax 账号缺少 accessToken，请重新登录")
    payload = prepare_chat_body(body)
    url = chat_url(account.get("platform") or C.DEFAULT_SITE)
    headers = _headers(account, access_token)
    echo_model = str(body.get("model") or payload.get("model") or "")

    texts: list[str] = []
    thinking: list[str] = []
    tool_calls: dict[int, dict] = {}
    block_of: dict[int, int] = {}       # 上游块 index → 调用槽位
    tool_slots = [0]
    usage: dict = {}
    finish_reason = "stop"

    client = http.get_client()
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            _raise_for_status(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                break
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            if kind == "error":
                raise UpstreamError(200, _error_text(200, json.dumps(data, ensure_ascii=False)))
            if kind == "message_start":
                merged = (data.get("message") or {}).get("usage")
                if isinstance(merged, dict):
                    usage.update(merged)
            elif kind == "content_block_start":
                block = data.get("content_block") or {}
                if block.get("type") == "tool_use":
                    _merge_tool_start(tool_calls, data, block_of, tool_slots)
            elif kind == "content_block_delta":
                delta = data.get("delta") or {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    texts.append(delta["text"])
                elif delta.get("type") == "thinking_delta" \
                        and isinstance(delta.get("thinking"), str):
                    thinking.append(delta["thinking"])
                elif delta.get("type") == "input_json_delta" \
                        and isinstance(delta.get("partial_json"), str):
                    _merge_tool_args(tool_calls, data, block_of,
                                     delta["partial_json"])
            elif kind == "message_delta":
                merged = data.get("usage")
                if isinstance(merged, dict):
                    usage.update(merged)
                finish_reason = C.STOP_REASON_MAP.get(
                    (data.get("delta") or {}).get("stop_reason"), "stop")

    message: dict = {"role": "assistant", "content": "".join(texts)}
    if thinking:
        message["reasoning_content"] = "".join(thinking)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        finish_reason = "tool_calls" if finish_reason == "stop" else finish_reason
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": echo_model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason}],
        "usage": _usage_of(usage),
    }


def _merge_tool_start(store: dict, event: dict, block_of: dict[int, int],
                      slots: list[int]) -> None:
    """Anthropic ``content_block_start``（tool_use）→ 新开一个调用槽位。

    Anthropic 的块序号在**事件**的 ``index`` 上（``content_block`` 里没有），
    且同一响应里文本块与工具块混排——必须按块序号映射到调用槽位，否则
    ``input_json_delta`` 会累加到错误的调用上。
    """
    block = event.get("content_block") or {}
    slot = slots[0]
    slots[0] += 1
    block_of[int(event.get("index") or 0)] = slot
    store[slot] = {
        "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
        "type": "function",
        "function": {"name": str(block.get("name") or ""), "arguments": ""},
    }


def _merge_tool_args(store: dict, event: dict, block_of: dict[int, int],
                     chunk: str) -> None:
    """``input_json_delta`` 累加到该块序号对应的调用上。"""
    slot = block_of.get(int(event.get("index") or 0))
    entry = store.get(slot) if slot is not None else None
    if entry is not None:
        entry["function"]["arguments"] += chunk


# ---------------------------------------------------------------------------
# 模型清单（catalog 的 sync: 钩子签名 ``(account, token)``）
# ---------------------------------------------------------------------------
def fetch_models_sync(account: dict, token: str) -> list[dict]:
    """供 ``spec.models_fetch="sync:..."`` 的同步拉取（线程池里跑）。"""
    from ...services.checkin_service import make_client
    client = make_client(account)
    if not client.ensure_token():
        raise UpstreamError(401, "MiniMax 账号登录已失效，请重新登录")
    return client.fetch_models()
