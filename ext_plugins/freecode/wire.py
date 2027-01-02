"""OpenAI Chat Completions ⇄ FreeCode / Anthropic Messages 纯协议转换。

FreeCode 本地 relay 只接受 Anthropic Messages 协议（``/v1/messages``，SSE 事件流）；
宿主反代对内统一是 OpenAI Chat Completions（请求体与 SSE 块）。本模块负责：

- ``build_anthropic_payload``：OpenAI 请求体 → FreeCode 上游兼容的最小 Anthropic 请求体；
- ``StreamTranslator``：Anthropic SSE 事件 → OpenAI ``chat.completion.chunk``；
- ``EventAccumulator``：把 Anthropic SSE 事件聚合成完整 Message（非流式聚合/兜底）；
- ``message_to_openai`` / ``message_to_stream_chunks``：完整 Anthropic Message →
  OpenAI 非流式结果 / 流式块序列。
"""
import json
import time
import uuid

DEFAULT_MAX_TOKENS = 8192
DEFAULT_MAX_TOKENS_CAP = 32768


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def _to_int(value):
    if not _is_number(value):
        return None
    try:
        return int(value)
    except (OverflowError, ValueError):
        return None


def _text_of_content(content) -> str:
    """OpenAI message.content（字符串或 parts 数组）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _image_block_from_url(image_url):
    """OpenAI image_url（data: base64 / http(s) URL）→ Anthropic image block。"""
    url = ""
    if isinstance(image_url, str):
        url = image_url
    elif isinstance(image_url, dict) and isinstance(image_url.get("url"), str):
        url = image_url["url"]
    if not url:
        return None
    if url.startswith("data:"):
        header, _, data = url[5:].partition(",")
        if not data or ";base64" not in header.lower():
            return None
        media_type = header.split(";")[0].strip().lower() or "image/png"
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    if url.startswith("http://") or url.startswith("https://"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _image_part_block(part):
    if not isinstance(part, dict):
        return None
    if part.get("type") == "image_url":
        return _image_block_from_url(part.get("image_url"))
    if part.get("type") == "input_image":
        return _image_block_from_url(part.get("image_url") or part.get("url"))
    if part.get("type") == "image":
        source = part.get("source")
        return {"type": "image", "source": source} if isinstance(source, dict) else None
    return None


def _user_blocks(content) -> list:
    blocks = []
    if isinstance(content, str):
        if content:
            blocks.append({"type": "text", "text": content})
        return blocks
    if not isinstance(content, list):
        return blocks
    for part in content:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in ("text", "input_text"):
            text = part.get("text")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
        elif part_type in ("image_url", "input_image", "image"):
            block = _image_part_block(part)
            if block:
                blocks.append(block)
    return blocks


def _assistant_blocks(raw: dict) -> list:
    blocks = []
    content = raw.get("content")
    if isinstance(content, str):
        if content:
            blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                if part:
                    blocks.append({"type": "text", "text": part})
            elif isinstance(part, dict):
                if part.get("type") in ("text", "output_text", "input_text"):
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        blocks.append({"type": "text", "text": text})
    tool_calls = raw.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            call_id = call.get("id")
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = fn.get("name")
            if not isinstance(call_id, str) or not call_id:
                continue
            if not isinstance(name, str) or not name:
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args)
                except ValueError:
                    parsed = {}
            elif isinstance(raw_args, dict):
                parsed = raw_args
            else:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            blocks.append({"type": "tool_use", "id": call_id, "name": name, "input": parsed})
    return blocks


def _tool_result_block(raw: dict):
    tool_use_id = raw.get("tool_call_id")
    if not isinstance(tool_use_id, str) or not tool_use_id:
        return None
    content = raw.get("content")
    if isinstance(content, str):
        inner = content if content else "(empty)"
    elif isinstance(content, list):
        cleaned = []
        for part in content:
            if isinstance(part, str):
                if part:
                    cleaned.append({"type": "text", "text": part})
                continue
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("text", "input_text"):
                text = part.get("text")
                if isinstance(text, str) and text:
                    cleaned.append({"type": "text", "text": text})
            elif part.get("type") in ("image_url", "input_image", "image"):
                block = _image_part_block(part)
                if block:
                    cleaned.append(block)
        inner = cleaned if cleaned else "(empty)"
    else:
        inner = "(empty)"
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": inner}


def _non_empty_block(block) -> bool:
    if not isinstance(block, dict):
        return False
    if block.get("type") == "text":
        text = block.get("text")
        return isinstance(text, str) and bool(text.strip())
    return True


def _push_message(messages: list, role: str, blocks: list) -> None:
    blocks = [b for b in blocks if _non_empty_block(b)]
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": list(blocks)})


def _tool_definition(tool) -> dict | None:
    if not isinstance(tool, dict):
        return None
    if "function" in tool:
        if tool.get("type") not in (None, "", "function"):
            return None
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
    else:
        fn = tool
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        return None
    schema = fn.get("input_schema")
    if not isinstance(schema, dict):
        schema = fn.get("parameters")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    elif not schema.get("type"):
        schema = {**schema, "type": "object"}
    description = fn.get("description") if isinstance(fn.get("description"), str) else ""
    return {"name": name, "description": description, "input_schema": schema}


def _tool_choice(raw, has_tools: bool) -> dict | None:
    if not has_tools or raw is None:
        return None
    if isinstance(raw, str):
        mapping = {"auto": "auto", "none": "none", "required": "any"}
        kind = mapping.get(raw)
        return {"type": kind} if kind else None
    if isinstance(raw, dict):
        kind = raw.get("type")
        if kind in ("auto", "any", "none"):
            return {"type": kind}
        if kind in ("function", "tool"):
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
                name = fn.get("name")
            if isinstance(name, str) and name:
                return {"type": "tool", "name": name}
    return None


def build_anthropic_payload(body: dict, *, default_max_tokens: int = DEFAULT_MAX_TOKENS,
                            max_tokens_cap: int = DEFAULT_MAX_TOKENS_CAP) -> dict:
    """OpenAI Chat Completions 请求体 → FreeCode 上游兼容的 Anthropic Messages 请求体。"""
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    model = body.get("model").strip() if isinstance(body.get("model"), str) and body.get("model").strip() else "free"

    max_tokens = _to_int(body.get("max_completion_tokens"))
    if max_tokens is None or max_tokens <= 0:
        max_tokens = _to_int(body.get("max_tokens"))
    if max_tokens is None or max_tokens <= 0:
        max_tokens = int(default_max_tokens)
    if max_tokens_cap and max_tokens > max_tokens_cap:
        max_tokens = int(max_tokens_cap)
    if max_tokens < 1:
        max_tokens = 1

    system_parts: list[str] = []
    messages: list[dict] = []
    raw_messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    for raw in raw_messages:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role")
        if role in ("system", "developer"):
            text = _text_of_content(raw.get("content"))
            if text.strip():
                system_parts.append(text)
            continue
        if role == "tool":
            block = _tool_result_block(raw)
            if block:
                _push_message(messages, "user", [block])
            continue
        if role == "assistant":
            blocks = _assistant_blocks(raw)
            if blocks:
                _push_message(messages, "assistant", blocks)
            continue
        blocks = _user_blocks(raw.get("content"))
        if blocks:
            _push_message(messages, "user", blocks)

    for message in messages:
        if message["role"] != "user":
            continue
        tool_results = [b for b in message["content"] if b.get("type") == "tool_result"]
        rest = [b for b in message["content"] if b.get("type") != "tool_result"]
        message["content"] = tool_results + rest
        if not message["content"]:
            message["content"] = [{"type": "text", "text": " "}]
    if messages and messages[0]["role"] == "assistant":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": " "}]})

    out = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system_parts:
        out["system"] = "\n\n".join(system_parts)

    tools = []
    raw_tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    for raw_tool in raw_tools:
        definition = _tool_definition(raw_tool)
        if definition:
            tools.append(definition)
    if tools:
        out["tools"] = tools
        choice = _tool_choice(body.get("tool_choice"), True)
        if choice:
            out["tool_choice"] = choice

    temperature = body.get("temperature")
    if _is_number(temperature) and temperature >= 0:
        out["temperature"] = min(float(temperature), 1.0)
    top_p = body.get("top_p")
    if _is_number(top_p) and 0 < top_p <= 1:
        out["top_p"] = float(top_p)
    top_k = body.get("top_k")
    if isinstance(top_k, int) and not isinstance(top_k, bool) and top_k >= 1:
        out["top_k"] = top_k
    stop = body.get("stop")
    if isinstance(stop, str):
        stops = [stop] if stop else []
    elif isinstance(stop, list):
        stops = [s for s in stop if isinstance(s, str) and s]
    else:
        stops = []
    if stops:
        out["stop_sequences"] = stops

    out["stream"] = bool(body.get("stream"))
    return out


# ---------------------------------------------------------------------------
# Anthropic → OpenAI
# ---------------------------------------------------------------------------
_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def stop_reason_to_finish(stop_reason) -> str:
    return _FINISH_REASONS.get(str(stop_reason or ""), "stop")


def usage_openai(usage) -> dict:
    """Anthropic usage → OpenAI usage（提示 token 计入缓存读写部分）。"""
    data = usage if isinstance(usage, dict) else {}

    def num(key: str) -> int:
        value = data.get(key)
        if not _is_number(value) or value <= 0:
            return 0
        return int(value)

    prompt = (num("input_tokens") + num("cache_creation_input_tokens")
              + num("cache_read_input_tokens"))
    completion = num("output_tokens")
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def _arguments_json(input_obj) -> str:
    if isinstance(input_obj, str):
        try:
            parsed = json.loads(input_obj)
        except ValueError:
            parsed = {}
        input_obj = parsed if isinstance(parsed, dict) else {}
    if not isinstance(input_obj, dict):
        input_obj = {}
    return json.dumps(input_obj, ensure_ascii=False, separators=(",", ":"))


def _message_identity(message: dict, fallback_model: str) -> tuple[str, str]:
    msg_id = message.get("id") if isinstance(message.get("id"), str) and message.get("id") else \
        f"chatcmpl-{uuid.uuid4().hex[:24]}"
    model = message.get("model") if isinstance(message.get("model"), str) and message.get("model") else \
        str(fallback_model or "")
    return msg_id, model


def message_to_openai(message: dict, *, fallback_model: str = "") -> dict:
    """完整 Anthropic Message → OpenAI ``chat.completion`` 结果。"""
    msg = message if isinstance(message, dict) else {}
    texts: list[str] = []
    thinking: list[str] = []
    tool_calls: list[dict] = []
    for block in msg.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text")
            if isinstance(text, str):
                texts.append(text)
        elif btype == "thinking":
            text = block.get("thinking")
            if isinstance(text, str) and text:
                thinking.append(text)
        elif btype == "tool_use":
            tool_id = block.get("id")
            name = block.get("name")
            if isinstance(tool_id, str) and tool_id and isinstance(name, str) and name:
                tool_calls.append({
                    "id": tool_id,
                    "type": "function",
                    "function": {"name": name, "arguments": _arguments_json(block.get("input"))},
                })
    msg_id, model = _message_identity(msg, fallback_model)
    message_out = {"role": "assistant", "content": "".join(texts)}
    if thinking:
        message_out["reasoning_content"] = "".join(thinking)
    if tool_calls:
        message_out["tool_calls"] = tool_calls
    return {
        "id": msg_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message_out,
            "finish_reason": stop_reason_to_finish(msg.get("stop_reason")),
        }],
        "usage": usage_openai(msg.get("usage")),
    }


def _sse_chunk(msg_id: str, created: int, model: str, delta: dict,
               finish_reason=None) -> dict:
    return {
        "id": msg_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _usage_chunk(msg_id: str, created: int, model: str, usage: dict) -> dict:
    return {
        "id": msg_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [],
        "usage": usage,
    }


class StreamTranslator:
    """把 Anthropic Messages SSE 事件逐帧翻译成 OpenAI chat.completion.chunk。"""

    def __init__(self, *, model: str = ""):
        self.message_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.model = str(model or "")
        self.created = int(time.time())
        self.started = False
        self.emitted = False
        self.done = False
        self.finish_reason: str | None = None
        self._stop_reason: str | None = None
        self._input_usage: dict = {}
        self._output_usage: dict = {}
        self._tool_indexes: dict = {}
        self._next_tool = 0
        self._final_emitted = False
        self._usage_emitted = False

    def _chunk(self, delta: dict, finish_reason=None) -> dict:
        return _sse_chunk(self.message_id, self.created, self.model, delta, finish_reason)

    def usage(self) -> dict:
        merged = dict(self._input_usage or {})
        merged.update(self._output_usage or {})
        return usage_openai(merged)

    def feed(self, event: str, data) -> list[dict]:
        if not isinstance(data, dict):
            return []
        etype = event or str(data.get("type") or "")
        chunks: list[dict] = []
        if etype == "message_start":
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            if isinstance(message.get("id"), str) and message.get("id"):
                self.message_id = message["id"]
            if isinstance(message.get("model"), str) and message.get("model"):
                self.model = message["model"]
            self.created = int(time.time())
            if isinstance(message.get("usage"), dict):
                self._input_usage = dict(message["usage"])
            if not self.started:
                self.started = True
                chunks.append(self._chunk({"role": "assistant", "content": ""}))
            return chunks
        if etype == "content_block_start":
            block = data.get("content_block") if isinstance(data.get("content_block"), dict) else {}
            btype = block.get("type")
            idx = data.get("index")
            if btype == "tool_use":
                tool_id = block.get("id")
                name = block.get("name")
                if isinstance(tool_id, str) and tool_id and isinstance(name, str) and name:
                    tool_idx = self._next_tool
                    self._next_tool += 1
                    if isinstance(idx, int):
                        self._tool_indexes[idx] = tool_idx
                    chunks.append(self._chunk({"tool_calls": [{
                        "index": tool_idx, "id": tool_id, "type": "function",
                        "function": {"name": name, "arguments": ""},
                    }]}))
                    self.emitted = True
            elif btype == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    chunks.append(self._chunk({"content": text}))
                    self.emitted = True
            elif btype == "thinking":
                text = block.get("thinking")
                if isinstance(text, str) and text:
                    chunks.append(self._chunk({"reasoning_content": text}))
                    self.emitted = True
            return chunks
        if etype == "content_block_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            dtype = delta.get("type")
            idx = data.get("index")
            if dtype == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    chunks.append(self._chunk({"content": text}))
                    self.emitted = True
            elif dtype == "thinking_delta":
                text = delta.get("thinking")
                if isinstance(text, str) and text:
                    chunks.append(self._chunk({"reasoning_content": text}))
                    self.emitted = True
            elif dtype == "input_json_delta":
                partial = delta.get("partial_json")
                tool_idx = self._tool_indexes.get(idx)
                if isinstance(partial, str) and partial and tool_idx is not None:
                    chunks.append(self._chunk({"tool_calls": [{
                        "index": tool_idx, "function": {"arguments": partial},
                    }]}))
                    self.emitted = True
            return chunks
        if etype == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self._stop_reason = delta.get("stop_reason")
                self.finish_reason = stop_reason_to_finish(self._stop_reason)
            if isinstance(data.get("usage"), dict):
                self._output_usage.update(data["usage"])
            return chunks
        if etype == "message_stop":
            self.done = True
            return self.finish()
        return chunks

    def finish(self) -> list[dict]:
        chunks: list[dict] = []
        if not self.started:
            self.started = True
            chunks.append(self._chunk({"role": "assistant", "content": ""}))
        if not self._final_emitted:
            self._final_emitted = True
            finish_reason = self.finish_reason or ("tool_calls" if self._tool_indexes else "stop")
            chunks.append(self._chunk({}, finish_reason))
        usage = self.usage()
        if not self._usage_emitted and (usage["prompt_tokens"] or usage["completion_tokens"]):
            self._usage_emitted = True
            chunks.append(_usage_chunk(self.message_id, self.created, self.model, usage))
        return chunks


class EventAccumulator:
    """把 Anthropic Messages SSE 事件聚合成完整 Message 对象。"""

    def __init__(self):
        self.message: dict | None = None
        self.blocks: dict = {}
        self._tool_buffers: dict = {}
        self.done = False

    def feed(self, event: str, data) -> None:
        if not isinstance(data, dict):
            return
        etype = event or str(data.get("type") or "")
        if etype == "message_start":
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            self.message = {
                "id": message.get("id") or f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": message.get("model") or "",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": dict(message.get("usage") or {}),
            }
            return
        if self.message is None:
            return
        if etype == "content_block_start":
            idx = data.get("index")
            block = data.get("content_block") if isinstance(data.get("content_block"), dict) else {}
            btype = block.get("type")
            if btype == "text":
                stored = {"type": "text", "text": block.get("text") if isinstance(block.get("text"), str) else ""}
            elif btype == "thinking":
                stored = {"type": "thinking",
                          "thinking": block.get("thinking") if isinstance(block.get("thinking"), str) else "",
                          "signature": block.get("signature") if isinstance(block.get("signature"), str) else ""}
            elif btype == "tool_use":
                stored = {"type": "tool_use",
                          "id": block.get("id") if isinstance(block.get("id"), str) else "",
                          "name": block.get("name") if isinstance(block.get("name"), str) else "",
                          "input": block.get("input") if isinstance(block.get("input"), dict) else {}}
                self._tool_buffers[idx] = []
            else:
                stored = dict(block)
            if isinstance(idx, int):
                self.blocks[idx] = stored
            return
        if etype == "content_block_delta":
            idx = data.get("index")
            stored = self.blocks.get(idx)
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            if not isinstance(stored, dict):
                return
            dtype = delta.get("type")
            if dtype == "text_delta":
                stored["text"] = str(stored.get("text") or "") + str(delta.get("text") or "")
            elif dtype == "thinking_delta":
                stored["thinking"] = str(stored.get("thinking") or "") + str(delta.get("thinking") or "")
            elif dtype == "signature_delta":
                stored["signature"] = str(stored.get("signature") or "") + str(delta.get("signature") or "")
            elif dtype == "input_json_delta":
                self._tool_buffers.setdefault(idx, []).append(str(delta.get("partial_json") or ""))
            return
        if etype == "content_block_stop":
            idx = data.get("index")
            stored = self.blocks.get(idx)
            if isinstance(stored, dict) and stored.get("type") == "tool_use":
                raw = "".join(self._tool_buffers.get(idx) or []).strip()
                if raw:
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        stored["input"] = parsed
            return
        if etype == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self.message["stop_reason"] = delta.get("stop_reason")
            if "stop_sequence" in delta:
                self.message["stop_sequence"] = delta.get("stop_sequence")
            usage = data.get("usage")
            if isinstance(usage, dict):
                self.message["usage"] = {**(self.message.get("usage") or {}), **usage}
            return
        if etype == "message_stop":
            self.done = True

    def result(self) -> dict:
        if self.message is None:
            return {"type": "message", "role": "assistant", "content": [],
                    "stop_reason": "end_turn", "usage": {}}
        msg = dict(self.message)
        ordered = [self.blocks[idx] for idx in sorted(self.blocks)]
        msg["content"] = ordered
        return msg


def message_to_stream_chunks(message: dict, *, fallback_model: str = "") -> list[dict]:
    """完整 Anthropic Message → 一组合成 OpenAI SSE chunk（上游对流式请求回 JSON 时兜底）。"""
    msg = message if isinstance(message, dict) else {}
    msg_id, model = _message_identity(msg, fallback_model)
    created = int(time.time())
    chunks = [_sse_chunk(msg_id, created, model, {"role": "assistant", "content": ""})]
    tool_idx = 0
    has_tool = False
    for block in msg.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                chunks.append(_sse_chunk(msg_id, created, model, {"content": text}))
        elif btype == "thinking":
            text = block.get("thinking")
            if isinstance(text, str) and text:
                chunks.append(_sse_chunk(msg_id, created, model, {"reasoning_content": text}))
        elif btype == "tool_use":
            tool_id = block.get("id")
            name = block.get("name")
            if isinstance(tool_id, str) and tool_id and isinstance(name, str) and name:
                has_tool = True
                chunks.append(_sse_chunk(msg_id, created, model, {"tool_calls": [{
                    "index": tool_idx, "id": tool_id, "type": "function",
                    "function": {"name": name, "arguments": _arguments_json(block.get("input"))},
                }]}))
                tool_idx += 1
    finish_reason = stop_reason_to_finish(msg.get("stop_reason"))
    if finish_reason == "stop" and has_tool:
        finish_reason = "tool_calls"
    chunks.append(_sse_chunk(msg_id, created, model, {}, finish_reason))
    usage = usage_openai(msg.get("usage"))
    if usage["prompt_tokens"] or usage["completion_tokens"]:
        chunks.append(_usage_chunk(msg_id, created, model, usage))
    return chunks
