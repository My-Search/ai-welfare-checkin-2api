"""反代入站多格式转换：Anthropic ``/v1/messages`` 与 OpenAI ``/v1/responses``。

反代上游统一是 OpenAI chat/completions 协议（平台模块或自定义提供商），但
客户端生态不止一种——Codex CLI 说 Responses、部分工具链只说 Anthropic
Messages。本模块把两种入站格式**双向**转换到 chat/completions：

- ``anthropic_request_to_chat`` / ``chat_result_to_anthropic`` /
  ``anthropic_stream``：Anthropic Messages（含 tool_use / tool_result /
  base64 图片 / thinking 块）⇄ chat；
- ``responses_request_to_chat`` / ``chat_result_to_responses`` /
  ``responses_stream``：OpenAI Responses（input 消息数组 / function_call /
  function_call_output / reasoning.effort）⇄ chat。

编排层零改动：转换后的 chat 体原样交给 ``proxy_service.chat_completions``
（模型解析、入口路由、账号轮转、熔断、日志全部复用），出站流包装在
chat SSE 之外——流中成员切换（聚合路由续写）对客户端不可见。

参考：my-ai-api ``internal/relay``（ProtoAnthropic / ProtoResponses 入站）、
Anthropic Messages API 与 OpenAI Responses API 官方事件序列。
"""
import json
import time
import uuid

# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------
def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def _text_of(content) -> str:
    """content 的纯文本（string / 分片数组 / None）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _json_args(raw) -> str:
    """工具调用参数统一成 JSON 串（chat 侧约定；坏 JSON 按空对象兜底）。"""
    if isinstance(raw, str):
        return raw
    try:
        return json.dumps(raw or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _parse_input_json(raw) -> dict:
    """Anthropic tool_use 的 ``input``（对象）；坏 JSON 按空对象兜底。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


async def _iter_chat_frames(gen):
    """把 chat SSE 文本流解析成 (事件 dict | None) 序列（None = [DONE] 结束）。"""
    async for item in gen:
        if not isinstance(item, str) or not item.startswith("data: "):
            continue
        raw = item[6:].strip()
        if not raw:
            continue
        if raw == "[DONE]":
            yield None
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            yield data


def _sse(event: str, payload) -> str:
    """一帧 Anthropic/Responses 风格 SSE（带 event 名；两者客户端都按名分派）。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# Anthropic Messages ⇄ chat
# ---------------------------------------------------------------------------
def anthropic_request_to_chat(body: dict) -> dict:
    """Anthropic ``/v1/messages`` 请求体 → OpenAI chat/completions 请求体。

    映射：system（串/分片）→ system 消息；user 块里的 ``tool_result`` 拆成
    role=tool 消息（chat 协议要求紧跟 assistant 的 tool_calls）；assistant
    块里的 ``tool_use`` 聚成 tool_calls；``image.source`` base64/url →
    image_url；``stop_sequences`` → ``stop``；``thinking.budget_tokens`` →
    ``reasoning_effort``（chat 上游没有 Anthropic thinking 字段）。
    """
    chat: dict = {}
    for key in ("model", "temperature", "top_p", "stream", "user"):
        if key in body and body[key] is not None:
            chat[key] = body[key]
    if body.get("max_tokens") is not None:
        chat["max_tokens"] = body["max_tokens"]
    if body.get("stop_sequences"):
        chat["stop"] = body["stop_sequences"]
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        budget = thinking.get("budget_tokens")
        effort = ("max" if isinstance(budget, (int, float)) and budget >= 24000
                  else "high" if isinstance(budget, (int, float)) and budget >= 12000
                  else "medium" if isinstance(budget, (int, float)) and budget >= 4000
                  else "low" if isinstance(budget, (int, float)) else "medium")
        chat["reasoning_effort"] = effort

    messages: list[dict] = []
    system_text = _text_of(body.get("system"))
    if system_text:
        messages.append({"role": "system", "content": system_text})

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") or "user"
        content = msg.get("content")
        blocks = ([{"type": "text", "text": content}]
                  if isinstance(content, str) else content or [])
        if not isinstance(blocks, list):
            continue

        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict] = []
            for block in blocks:
                if not isinstance(block, dict):
                    if isinstance(block, str):
                        text_parts.append(block)
                    continue
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    text_parts.append(block["text"])
                elif btype == "tool_use":
                    tool_calls.append({
                        "id": str(block.get("id") or _id("toolu")),
                        "type": "function",
                        "function": {"name": str(block.get("name") or ""),
                                     "arguments": _json_args(block.get("input"))},
                    })
            message: dict = {"role": "assistant",
                             "content": "".join(text_parts)}
            if tool_calls:
                message["tool_calls"] = tool_calls
            messages.append(message)
            continue

        # user（或未知角色）：tool_result 块拆成 tool 消息，其余按块转换
        user_parts: list[dict] = []
        for block in blocks:
            if isinstance(block, str):
                user_parts.append({"type": "text", "text": block})
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id") or ""),
                    "content": _text_of(block.get("content")),
                })
            elif btype == "text" and isinstance(block.get("text"), str):
                user_parts.append({"type": "text", "text": block["text"]})
            elif btype == "image":
                image = _anthropic_image_url(block.get("source") or {})
                if image:
                    user_parts.append({"type": "image_url", "image_url": {"url": image}})
        if user_parts:
            # 全是文本块时收成纯字符串（chat 上游对 string content 兼容最广）
            if all(p.get("type") == "text" for p in user_parts):
                messages.append({"role": "user" if role != "system" else "system",
                                 "content": "".join(p["text"] for p in user_parts)})
            else:
                messages.append({"role": "user" if role != "system" else "system",
                                 "content": user_parts})

    chat["messages"] = messages

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        chat_tools = []
        for tool in tools:
            if isinstance(tool, dict) and tool.get("name"):
                chat_tools.append({"type": "function", "function": {
                    "name": str(tool["name"]),
                    "description": str(tool.get("description") or ""),
                    "parameters": tool.get("input_schema")
                    if isinstance(tool.get("input_schema"), dict) else {"type": "object"},
                }})
        if chat_tools:
            chat["tools"] = chat_tools
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        ctype = choice.get("type")
        if ctype == "auto":
            chat["tool_choice"] = "auto"
        elif ctype == "any":
            chat["tool_choice"] = "required"
        elif ctype == "none":
            chat["tool_choice"] = "none"
        elif ctype == "tool" and choice.get("name"):
            chat["tool_choice"] = {"type": "function",
                                   "function": {"name": choice["name"]}}
    elif choice in ("auto", "none", "required"):
        chat["tool_choice"] = choice
    return chat


def _anthropic_image_url(source: dict) -> str:
    """Anthropic image.source → data URL / http URL（不认识的返回空串）。"""
    stype = source.get("type")
    if stype == "base64" and source.get("data"):
        media = str(source.get("media_type") or "image/png")
        return f"data:{media};base64,{source['data']}"
    if stype == "url" and source.get("url"):
        return str(source["url"])
    return ""


_ANTHROPIC_STOP = {"stop": "end_turn", "length": "max_tokens",
                   "tool_calls": "tool_use", "function_call": "tool_use",
                   "content_filter": "refusal"}


def chat_result_to_anthropic(result: dict, model: str) -> dict:
    """chat.completion → Anthropic message（非流式应答）。"""
    choice = (result.get("choices") or [{}])[0]
    if not isinstance(choice, dict):
        choice = {}
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    content: list[dict] = []
    if message.get("reasoning_content"):
        content.append({"type": "thinking", "thinking": str(message["reasoning_content"])})
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    elif isinstance(text, list):
        flat = _text_of(text)
        if flat:
            content.append({"type": "text", "text": flat})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        content.append({"type": "tool_use", "id": str(call.get("id") or _id("toolu")),
                        "name": str(fn.get("name") or ""),
                        "input": _parse_input_json(fn.get("arguments"))})
    if not content:
        content.append({"type": "text", "text": ""})
    stop = choice.get("finish_reason")
    usage = result.get("usage") or {}
    return {
        "id": str(result.get("id") or _id("msg")).replace("chatcmpl", "msg"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": _ANTHROPIC_STOP.get(stop, "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0),
                  "output_tokens": int(usage.get("completion_tokens") or 0)},
    }


class _AnthropicStream:
    """chat SSE → Anthropic SSE 的状态机（块开/合 + delta 分派）。

    Anthropic 流按 content block 组织（text / thinking / tool_use 各占一个
    index），chat SSE 的 delta 是平铺的——这里跟踪当前块：换类型先
    ``content_block_stop`` 再 ``content_block_start``；tool_calls 的每个上游
    index 一个块；结束时补 ``message_delta``（stop_reason + output_tokens）
    与 ``message_stop``。
    """

    def __init__(self, model: str):
        self.model = model
        self.msg_id = _id("msg")
        self.blocks: list[str] = []          # 已开启的块类型（按 index）
        self.tool_slot: dict[int, int] = {}  # 上游 tool_call index → 块 index
        self.tool_ids: dict[int, str] = {}
        self.finish_reason = "end_turn"
        self.usage: dict = {}
        self.started = False

    def _open(self, kind: str, payload: dict | None = None) -> list[str]:
        frames = []
        self._close(frames)
        index = len(self.blocks)
        self.blocks.append(kind)
        block = {"type": kind}
        if kind == "text":
            block["text"] = ""
        elif kind == "thinking":
            block["thinking"] = ""
        elif kind == "tool_use":
            block.update(payload or {})
        frames.append(_sse("content_block_start",
                           {"type": "content_block_start", "index": index,
                            "content_block": block}))
        return frames

    def _close(self, frames: list[str] | None = None) -> list[str]:
        out = frames if frames is not None else []
        if self.blocks and self.blocks[-1] != "closed":
            out.append(_sse("content_block_stop",
                            {"type": "content_block_stop",
                             "index": len(self.blocks) - 1}))
            self.blocks[-1] = "closed"
        return out

    def start(self) -> list[str]:
        self.started = True
        return [_sse("message_start", {"type": "message_start", "message": {
            "id": self.msg_id, "type": "message", "role": "assistant",
            "model": self.model, "content": [], "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": int(self.usage.get("prompt_tokens") or 0),
                      "output_tokens": 0}}})]

    def feed(self, chunk: dict) -> list[str]:
        """吃一帧 chat SSE，产出一到多帧 Anthropic SSE。"""
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        if not isinstance(chunk.get("choices"), list):
            return []
        frames: list[str] = []
        for choice in chunk["choices"]:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                delta = {}
            if delta.get("reasoning_content"):
                if not self.blocks or self.blocks[-1] != "thinking":
                    frames.extend(self._open("thinking"))
                index = len(self.blocks) - 1
                frames.append(_sse("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "thinking_delta",
                              "thinking": delta["reasoning_content"]}}))
            if isinstance(delta.get("content"), str) and delta["content"]:
                if not self.blocks or self.blocks[-1] != "text":
                    frames.extend(self._open("text"))
                index = len(self.blocks) - 1
                frames.append(_sse("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "text_delta", "text": delta["content"]}}))
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                up_idx = int(call.get("index") or 0)
                fn = call.get("function") or {}
                slot = self.tool_slot.get(up_idx)
                same = (slot is not None and self.blocks[slot] == "tool_use"
                        and (not call.get("id") or self.tool_ids.get(up_idx) == call.get("id")))
                if slot is None or not same:
                    payload = {"id": str(call.get("id") or _id("toolu")),
                               "name": str(fn.get("name") or ""), "input": {}}
                    frames.extend(self._open("tool_use", payload))
                    slot = len(self.blocks) - 1
                    self.tool_slot[up_idx] = slot
                    self.tool_ids[up_idx] = payload["id"]
                args = fn.get("arguments")
                if isinstance(args, str) and args:
                    frames.append(_sse("content_block_delta", {
                        "type": "content_block_delta", "index": slot,
                        "delta": {"type": "input_json_delta", "partial_json": args}}))
            if choice.get("finish_reason"):
                self.finish_reason = str(choice["finish_reason"])
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        return frames

    def finish(self) -> list[str]:
        frames = self._close()
        frames.append(_sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": _ANTHROPIC_STOP.get(self.finish_reason, "end_turn"),
                      "stop_sequence": None},
            "usage": {"output_tokens": int(self.usage.get("completion_tokens") or 0)}}))
        frames.append(_sse("message_stop", {"type": "message_stop"}))
        return frames
    def error(self, message: str) -> list[str]:
        return [_sse("error", {"type": "error",
                               "error": {"type": "api_error", "message": message}})]


async def anthropic_stream(gen, model: str):
    """包装 chat SSE 生成器为 Anthropic Messages SSE 流。"""
    state = _AnthropicStream(model)
    try:
        async for chunk in _iter_chat_frames(gen):
            if chunk is None:
                break
            if chunk.get("error"):
                message = chunk["error"]
                if isinstance(message, dict):
                    message = str(message.get("message") or message)
                yield "".join(state.error(str(message)))
                return
            if not state.started:
                yield "".join(state.start())
            yield "".join(state.feed(chunk))
        if not state.started:
            yield "".join(state.start())
        yield "".join(state.finish())
    finally:
        await gen.aclose()


# ---------------------------------------------------------------------------
# OpenAI Responses ⇄ chat
# ---------------------------------------------------------------------------
def responses_request_to_chat(body: dict) -> dict:
    """OpenAI ``/v1/responses`` 请求体 → OpenAI chat/completions 请求体。

    映射：``instructions`` → 首条 system；``input``（串/数组）→ messages，
    其中 ``function_call`` 项 → assistant 的 tool_calls、
    ``function_call_output`` 项 → role=tool、reasoning 项跳过（无法回传给
    chat 上游）；Responses 的**扁平** function 工具（name 直接在顶层）→
    chat 的嵌套 function；``reasoning.effort`` → ``reasoning_effort``；
    ``max_output_tokens`` → ``max_tokens``。``previous_response_id`` 忽略
    （本网关无状态，历史由客户端拼进 input）。
    """
    chat: dict = {}
    for key in ("model", "temperature", "top_p", "user"):
        if key in body and body[key] is not None:
            chat[key] = body[key]
    chat["stream"] = bool(body.get("stream"))
    if body.get("max_output_tokens") is not None:
        chat["max_tokens"] = body["max_output_tokens"]
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        chat["reasoning_effort"] = str(reasoning["effort"])

    messages: list[dict] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})

    inp = body.get("input")
    if isinstance(inp, str):
        if inp:
            messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type") or (
                "message" if item.get("role") or item.get("content") else "")
            if itype == "message" or (not itype and item.get("role")):
                role = item.get("role") or "user"
                if role == "developer":
                    role = "system"
                messages.append({"role": role,
                                 "content": _responses_content(item.get("content"))})
            elif itype == "function_call":
                messages.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": str(item.get("call_id") or item.get("id") or _id("fc")),
                    "type": "function",
                    "function": {"name": str(item.get("name") or ""),
                                 "arguments": _json_args(item.get("arguments"))},
                }]})
            elif itype == "function_call_output":
                output = item.get("output")
                messages.append({"role": "tool",
                                 "tool_call_id": str(item.get("call_id") or ""),
                                 "content": output if isinstance(output, str)
                                 else json.dumps(output, ensure_ascii=False)})
            # reasoning / item_reference / 其它类型：跳过（chat 上游无法消费）

    chat["messages"] = messages

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        chat_tools = []
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") in (None, "function") \
                    and tool.get("name"):
                chat_tools.append({"type": "function", "function": {
                    "name": str(tool["name"]),
                    "description": str(tool.get("description") or ""),
                    "parameters": tool.get("parameters")
                    if isinstance(tool.get("parameters"), dict) else {"type": "object"},
                }})
        if chat_tools:
            chat["tools"] = chat_tools
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "function" and choice.get("name"):
        chat["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
    elif choice in ("auto", "none", "required"):
        chat["tool_choice"] = choice
    return chat


def _responses_content(content):
    """Responses 消息 content → chat content（纯文本回串；含图片回多模态数组）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    images: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            if isinstance(part.get("text"), str):
                parts.append(part["text"])
        elif ptype in ("input_image", "image_url"):
            url = (part.get("image_url") or part.get("url") or "")
            if isinstance(url, dict):
                url = url.get("url") or ""
            if url:
                images.append(str(url))
        elif ptype == "refusal" and isinstance(part.get("refusal"), str):
            parts.append(part["refusal"])
    if images:
        out: list[dict] = []
        if parts:
            out.append({"type": "text", "text": "\n".join(parts)})
        out.extend({"type": "image_url", "image_url": {"url": url}}
                   for url in images)
        return out
    return "".join(parts)


_RESPONSES_USAGE_ZERO = {"input_tokens": 0, "input_tokens_details": {"cached_tokens": 0},
                         "output_tokens": 0, "output_tokens_details": {"reasoning_tokens": 0},
                         "total_tokens": 0}


def _responses_usage(usage: dict | None) -> dict:
    usage = usage if isinstance(usage, dict) else {}
    p = int(usage.get("prompt_tokens") or 0)
    c = int(usage.get("completion_tokens") or 0)
    out = dict(_RESPONSES_USAGE_ZERO)
    out.update({"input_tokens": p, "output_tokens": c, "total_tokens": p + c})
    return out


def _response_envelope(model: str, status: str = "in_progress",
                       output: list | None = None) -> dict:
    return {
        "id": _id("resp"), "object": "response", "created_at": int(time.time()),
        "status": status, "model": model, "output": output or [],
        "error": None, "incomplete_details": None, "instructions": None,
        "metadata": {}, "store": False, "temperature": 1.0, "top_p": 1.0,
        "tool_choice": "auto", "tools": [], "truncation": "disabled",
        "previous_response_id": None, "reasoning": {"effort": None, "summary": None},
        "parallel_tool_calls": True, "usage": dict(_RESPONSES_USAGE_ZERO),
        "user": None,
    }


def chat_result_to_responses(result: dict, model: str) -> dict:
    """chat.completion → OpenAI response 对象（非流式应答）。"""
    choice = (result.get("choices") or [{}])[0]
    if not isinstance(choice, dict):
        choice = {}
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    output: list[dict] = []
    if message.get("reasoning_content"):
        output.append({"type": "reasoning", "id": _id("rs"),
                       "summary": [{"type": "summary_text",
                                    "text": str(message["reasoning_content"])}]})
    text = message.get("content") if isinstance(message.get("content"), str) \
        else _text_of(message.get("content"))
    output.append({"type": "message", "id": _id("msg"), "status": "completed",
                   "role": "assistant",
                   "content": [{"type": "output_text", "text": text or "",
                                "annotations": []}]})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        output.append({"type": "function_call", "id": _id("fc"),
                       "call_id": str(call.get("id") or ""),
                       "name": str(fn.get("name") or ""),
                       "arguments": _json_args(fn.get("arguments")),
                       "status": "completed"})
    envelope = _response_envelope(model, "completed", output)
    envelope["usage"] = _responses_usage(result.get("usage"))
    return envelope


class _ResponsesStream:
    """chat SSE → Responses SSE 的状态机（output_item 生命周期 + delta）。

    Responses 流按 output item 组织（reasoning / message / function_call），
    每个事件带 ``output_index``；chat SSE 的 delta 平铺——这里跟踪当前 item：
    换类型先收尾（``output_item.done``）再开新 item；结束时补
    ``response.completed``（含 usage）。
    """

    def __init__(self, model: str):
        self.model = model
        self.envelope = _response_envelope(model)
        self.output: list[dict] = []
        self.index = -1           # 当前 item 的 output_index（-1 = 未开）
        self.kind = ""            # reasoning / message / function_call
        self.item_id = ""
        self.text_parts: list[str] = []
        self.tool_slot: dict[int, dict] = {}  # 上游 index → item 状态
        self.finish_reason = "stop"
        self.seq = 0

    def _emit(self, event: str, payload: dict) -> str:
        payload = {"type": event, "sequence_number": self.seq, **payload}
        self.seq += 1
        return _sse(event, payload)

    def start(self) -> str:
        self.seq = 1
        return self._emit("response.created", {"response": self.envelope}) + \
            self._emit("response.in_progress", {"response": self.envelope})

    def _close_item(self) -> str:
        if self.index < 0:
            return ""
        item = self.output[self.index]
        out = ""
        if self.kind == "message":
            text = "".join(self.text_parts)
            item["content"] = [{"type": "output_text", "text": text, "annotations": []}]
            out += self._emit("response.output_text.done", {
                "item_id": self.item_id, "output_index": self.index,
                "content_index": 0, "text": text})
            out += self._emit("response.content_part.done", {
                "item_id": self.item_id, "output_index": self.index,
                "content_index": 0,
                "part": {"type": "output_text", "text": text, "annotations": []}})
        elif self.kind == "reasoning":
            item["summary"] = [{"type": "summary_text",
                                "text": "".join(self.text_parts)}]
        item["status"] = "completed"
        out += self._emit("response.output_item.done", {
            "output_index": self.index, "item": item})
        self.index = -1
        self.kind = ""
        self.text_parts = []
        return out

    def _open_item(self, kind: str, item: dict) -> str:
        close = self._close_item()
        self.index = len(self.output)
        self.kind = kind
        self.item_id = item["id"]
        self.output.append(item)
        return close + self._emit("response.output_item.added", {
            "output_index": self.index, "item": item})

    def feed(self, chunk: dict) -> str:
        if chunk.get("usage"):
            self.envelope["usage"] = _responses_usage(chunk["usage"])
        if not isinstance(chunk.get("choices"), list):
            return ""
        out = ""
        for choice in chunk["choices"]:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                delta = {}
            if delta.get("reasoning_content"):
                if self.kind != "reasoning":
                    out += self._open_item("reasoning", {
                        "type": "reasoning", "id": _id("rs"), "summary": []})
                self.text_parts.append(delta["reasoning_content"])
                out += self._emit("response.reasoning_summary_text.delta", {
                    "item_id": self.item_id, "output_index": self.index,
                    "delta": delta["reasoning_content"]})
            if isinstance(delta.get("content"), str) and delta["content"]:
                if self.kind != "message":
                    out += self._open_item("message", {
                        "type": "message", "id": _id("msg"), "status": "in_progress",
                        "role": "assistant", "content": []})
                    out += self._emit("response.content_part.added", {
                        "item_id": self.item_id, "output_index": self.index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []}})
                self.text_parts.append(delta["content"])
                out += self._emit("response.output_text.delta", {
                    "item_id": self.item_id, "output_index": self.index,
                    "content_index": 0, "delta": delta["content"]})
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                up_idx = int(call.get("index") or 0)
                fn = call.get("function") or {}
                slot = self.tool_slot.get(up_idx)
                if slot is None:
                    item = {"type": "function_call", "id": _id("fc"),
                            "call_id": str(call.get("id") or ""),
                            "name": str(fn.get("name") or ""),
                            "arguments": "", "status": "in_progress"}
                    out += self._close_item()
                    self.index = len(self.output)
                    self.kind = "function_call"
                    self.item_id = item["id"]
                    self.output.append(item)
                    self.tool_slot[up_idx] = item
                    out += self._emit("response.output_item.added", {
                        "output_index": self.index, "item": item})
                    slot = item
                if call.get("id") and not slot.get("call_id"):
                    slot["call_id"] = str(call["id"])
                if fn.get("name") and not slot.get("name"):
                    slot["name"] = str(fn["name"])
                args = fn.get("arguments")
                if isinstance(args, str) and args:
                    slot["arguments"] += args
                    out += self._emit("response.function_call_arguments.delta", {
                        "item_id": slot["id"], "output_index": self.index,
                        "delta": args})
            if choice.get("finish_reason"):
                self.finish_reason = str(choice["finish_reason"])
        return out

    def finish(self) -> str:
        out = self._close_item()
        self.envelope["output"] = self.output
        self.envelope["status"] = "completed"
        out += self._emit("response.completed", {"response": self.envelope})
        return out

    def error(self, message: str, code: str = "api_error") -> str:
        failed = dict(self.envelope)
        failed["status"] = "failed"
        failed["error"] = {"code": code, "message": message}
        return self._emit("response.failed", {"response": failed})


async def responses_stream(gen, model: str):
    """包装 chat SSE 生成器为 OpenAI Responses SSE 流。"""
    state = _ResponsesStream(model)
    try:
        async for chunk in _iter_chat_frames(gen):
            if chunk is None:
                break
            if chunk.get("error"):
                message = chunk["error"]
                code = "api_error"
                if isinstance(message, dict):
                    code = str(message.get("code") or "api_error")
                    message = str(message.get("message") or message)
                yield state.error(str(message), code)
                return
            if state.seq == 0:
                yield state.start()
            yield state.feed(chunk)
        if state.seq == 0:
            yield state.start()
        yield state.finish()
    finally:
        await gen.aclose()
