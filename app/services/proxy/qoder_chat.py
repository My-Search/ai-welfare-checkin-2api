"""Qoder → OpenAI 兼容反代（新版协议）。

上游 ``POST https://api2-v2.qoder.sh/model/v1/chat/completions`` **本身就是
OpenAI 兼容接口**（Qoder CLI 现行协议，见 QoderGateway
docs/qoder-protocol-research.md），鉴权只需 ``Authorization: Bearer <dt->``，
下行就是标准 ``chat.completion.chunk`` SSE。所以本模块是三条通道里最薄的：
不需要 SOLO/Work 那种自定义事件协议转换，只做三件事——

1. **请求补全**：强制 ``stream=true`` + ``stream_options.include_usage``，并注入
   上游要求的 ``metadata.context``（request_id / session_id / task_id /
   client_type）。非流式请求由本地聚合（与 codebuddy 同处理）。
2. **响应清洗**：补 ``id/object/created``、把上游的 ``raw_usage`` 归一成
   OpenAI ``usage``（``_stream_usage`` 与 ``prompt_tokens`` 日志依赖它）、
   保证结尾 ``[DONE]``。
3. **错误分流**：HTTP ≥400 直接抛 ``UpstreamError``；HTTP 200 的流内错误帧在
   「尚未输出内容」时抛错换号，「已输出内容」后只能注入错误帧 + ``[DONE]``。

老版协议（``api3.qoder.sh`` + COSY 签名 + 自定义编码）不实现：功能等价、
性能更差（默认带长 reasoning）、且需要搬 RSA/AES/自定义 base64 一整套。
"""
import json
import time
import uuid

from ...clients.qoder import CHAT_URL, UA
from . import http


def _context() -> tuple[dict, str, str]:
    request_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    return ({
        "request_id": request_id,
        "request_set_id": request_id,
        "session_id": session_id,
        "task_id": "common",
        "client_type": "qodercli",
    }, request_id, session_id)


def prepare_body(body: dict) -> dict:
    """改写 OpenAI 请求体以适配 Qoder 上游。

    ``tools`` / ``tool_choice`` / ``temperature`` / ``max_tokens`` / ``stop`` /
    ``reasoning_effort`` 等按上游文档原样透传，只有流式开关与 ``metadata``
    是必须补的。
    """
    out = json.loads(json.dumps(body))
    out["stream"] = True
    out["stream_options"] = {"include_usage": True}
    out.setdefault("model", "auto")
    ctx, _, _ = _context()
    out["metadata"] = {"context": ctx}
    return out


def _normalize_usage(raw: dict) -> dict:
    """上游 ``raw_usage`` → OpenAI ``usage``（字段名候选宽松匹配）。"""
    if not isinstance(raw, dict):
        return {}

    def pick(*keys):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return v
        return 0

    prompt = pick("prompt_tokens", "input_tokens", "inputTokens", "promptTokens")
    completion = pick("completion_tokens", "output_tokens", "outputTokens",
                      "completionTokens")
    total = pick("total_tokens", "totalTokens") or (prompt + completion)
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": total}


def _is_error_frame(data: dict) -> bool:
    """无 choices 且带 error / 非零业务码 → 错误帧。"""
    if data.get("choices") or data.get("raw_usage") or data.get("usage"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            return False
    return False


def _clean_chunk(chunk: dict) -> None:
    """就地清洗上游 chunk：补标准字段、删空 tool_calls、归一 usage。"""
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    chunk.setdefault("created", int(time.time()))
    chunk.setdefault("id", f"chatcmpl-{uuid.uuid4().hex[:24]}")
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("tool_calls"), list) \
                and not delta["tool_calls"]:
            delta.pop("tool_calls")
    if not chunk.get("usage") and chunk.get("raw_usage"):
        usage = _normalize_usage(chunk["raw_usage"])
        if usage["total_tokens"]:
            chunk["usage"] = usage


def _headers(access_token: str, request_id: str, session_id: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": UA,
        "X-Request-ID": request_id,
        "X-Session-ID": session_id,
    }


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。"""
    payload = prepare_body(body)
    ctx = payload["metadata"]["context"]
    headers = _headers(access_token, ctx["request_id"], ctx["session_id"])

    emitted = False
    saw_done = False
    client = http.get_client()
    async with client.stream("POST", CHAT_URL, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                yield "data: [DONE]\n\n"
                continue
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                raw = json.dumps(data, ensure_ascii=False)
                if not emitted:
                    raise UpstreamError(200, raw)
                try:
                    from . import pool as _pool
                    _pool.note_error(account["id"], _pool.classify(200, raw))
                except Exception:
                    pass
                account["_stream_error"] = raw[:300]
                yield f"data: {raw}\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("reasoning_content") \
                        or delta.get("tool_calls"):
                    emitted = True
            usage = data.get("usage") or data.get("raw_usage")
            if usage:
                account["_stream_usage"] = _normalize_usage(usage)
            _clean_chunk(data)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：上游只出流式，本地聚合为单个 chat.completion。"""
    payload = prepare_body(body)
    ctx = payload["metadata"]["context"]
    headers = _headers(access_token, ctx["request_id"], ctx["session_id"])

    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    model = str(payload.get("model") or "")

    client = http.get_client()
    async with client.stream("POST", CHAT_URL, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
            if data.get("model"):
                model = data["model"]
            raw_usage = data.get("usage") or data.get("raw_usage")
            if raw_usage:
                normalized = _normalize_usage(raw_usage)
                if normalized["total_tokens"]:
                    usage = normalized
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                for tc in delta.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        _merge_tool_call(tool_calls, tc)
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

    message: dict = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["content"] = None if not content else message["content"]
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict) -> None:
    idx = int(delta.get("index") or 0)
    cur = store.setdefault(idx, {"index": idx, "id": delta.get("id", ""),
                                 "type": delta.get("type", "function"),
                                 "function": {"name": "", "arguments": ""}})
    if delta.get("id"):
        cur["id"] = delta["id"]
    if delta.get("type"):
        cur["type"] = delta["type"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        cur["function"]["name"] = fn["name"]
    if fn.get("arguments"):
        cur["function"]["arguments"] += fn["arguments"]


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")
