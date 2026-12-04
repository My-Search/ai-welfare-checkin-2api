"""OfficeAce 果办 → OpenAI 兼容反代。

上游是标准 Chat：模型网关用 ``Authorization: Basic(appKey:appSecret)``，
``POST {baseUrl}/chat/completions``（baseUrl 已含 ``/v2``）。与插件一致：
强制流式、``max_tokens>=16`` 时追加 1024（DeepSeek/GLM 另有硬上限）、
``stream_options.include_usage`` 默认打开；必须收到真实 ``[DONE]``，
``finish_reason=content_filter`` 按内容拒绝处理，不当作成功。
"""
import base64
import json
import secrets
import time
import uuid

from ...services.proxy import http
from . import endpoints

CONTENT_FILTER = "officeace_content_filter"
_DEEPSEEK_MAX = 393_216
_GLM_MAX = 131_072


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")


def _basic(key: str, secret: str) -> str:
    raw = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
    return f"Basic {raw}"


def _cred(account: dict) -> dict:
    return dict(account.get("_cred") or {})


def _base_of(account: dict) -> str:
    base = str(_cred(account).get("baseUrl") or "")
    try:
        return endpoints.official_base(base)
    except ValueError as error:
        raise UpstreamError(400, json.dumps(
            {"message": str(error), "providerCode": "officeace_gateway_invalid"},
            ensure_ascii=False))


def _auth_headers(account: dict) -> dict:
    cred = _cred(account)
    key = str(cred.get("modelAppKey") or "")
    secret = str(cred.get("modelAppSecret") or "")
    if not key or not secret:
        raise UpstreamError(401, json.dumps(
            {"message": "OfficeAce 缺少模型网关 Basic 凭据，请重新导入账号"},
            ensure_ascii=False))
    return {
        "Authorization": _basic(key, secret),
        "Accept": "*/*",
        "Content-Type": "application/json",
        "Chat-Id": secrets.token_hex(16),
        "Session-Id": secrets.token_hex(16),
        "lang": "en",
    }


def prepare_body(body: dict) -> dict:
    """强制流式、补输出余量、补 usage。模型名保持调用方原样。"""
    if not isinstance(body, dict):
        raise UpstreamError(400, json.dumps(
            {"message": "OfficeAce 请求体必须是 JSON 对象"},
            ensure_ascii=False))
    out = json.loads(json.dumps(body))
    model = str(out.get("model") or "").strip()
    if not model:
        raise UpstreamError(400, json.dumps(
            {"message": "OfficeAce 请求缺少模型名"}, ensure_ascii=False))
    out["stream"] = True

    requested = out.get("max_tokens")
    if isinstance(requested, int) and not isinstance(requested, bool) \
            and requested >= 16:
        raised = requested + 1024
        low = model.lower()
        if "deepseek" in low:
            raised = min(raised, _DEEPSEEK_MAX)
        elif "glm" in low:
            raised = min(raised, _GLM_MAX)
        out["max_tokens"] = raised

    options = out.get("stream_options")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise UpstreamError(400, json.dumps(
            {"message": "OfficeAce stream_options 必须是对象"},
            ensure_ascii=False))
    options.setdefault("include_usage", True)
    out["stream_options"] = options
    return out


def _error_frame(message: str, status: int = 502,
                 code: str = "") -> str:
    payload = {"error": {"message": message, "status": status,
                         "type": "upstream_error"}}
    if code:
        payload["error"]["providerCode"] = code
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _frame_error(data: dict) -> bool:
    if data.get("choices"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("error_code")
    return code not in (None, 0, "0", 200, "200", "")


def _content_filtered(data: dict) -> bool:
    for choice in data.get("choices") or []:
        if isinstance(choice, dict) and choice.get("finish_reason") == "content_filter":
            return True
    return False


def _clean_chunk(chunk: dict) -> None:
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    chunk.setdefault("created", int(time.time()))
    chunk.setdefault("id", f"chatcmpl-{uuid.uuid4().hex[:24]}")
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and not calls:
                delta.pop("tool_calls", None)


def _emitted_content(data: dict) -> bool:
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if (delta.get("content") or delta.get("reasoning_content")
                or delta.get("tool_calls")):
            return True
    return False


async def _raise_for_response(resp) -> None:
    raw = (await resp.aread()).decode("utf-8", errors="replace")
    raise UpstreamError(resp.status_code if resp.status_code >= 400 else 502, raw)


async def stream_chat(account: dict, body: dict, access_token: str):
    payload = prepare_body(body)
    url = f"{_base_of(account)}/chat/completions"
    headers = _auth_headers(account)
    client = http.get_client()
    async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT,
                             json=payload, headers=headers) as resp:
        content_type = str(resp.headers.get("content-type") or "").lower()
        if resp.status_code >= 400 or "application/json" in content_type:
            await _raise_for_response(resp)
        emitted = False
        saw_done = False
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                yield "data: [DONE]\n\n"
                continue
            if not isinstance(data, dict):
                continue
            if _frame_error(data):
                raw = json.dumps(data, ensure_ascii=False)
                if not emitted:
                    raise UpstreamError(200, raw)
                account["_stream_error"] = raw[:300]
                yield _error_frame("OfficeAce 上游返回业务错误", 502)
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            if _content_filtered(data):
                if not emitted:
                    raise UpstreamError(400, json.dumps(
                        {"message": "OfficeAce 内容审核拒绝了本次回答",
                         "providerCode": CONTENT_FILTER}, ensure_ascii=False))
                account["_stream_error"] = CONTENT_FILTER
                yield _error_frame("OfficeAce 内容审核拒绝了本次回答", 400,
                                   CONTENT_FILTER)
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            if not emitted and _emitted_content(data):
                emitted = True
            if data.get("usage"):
                account["_stream_usage"] = data["usage"]
            _clean_chunk(data)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    payload = prepare_body(body)
    url = f"{_base_of(account)}/chat/completions"
    headers = _auth_headers(account)
    client = http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}
    tool_slots = [0]
    finish_reason = "stop"
    usage = None
    saw_done = False
    async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT,
                             json=payload, headers=headers) as resp:
        content_type = str(resp.headers.get("content-type") or "").lower()
        if resp.status_code >= 400 or "application/json" in content_type:
            await _raise_for_response(resp)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                continue
            if not isinstance(data, dict):
                continue
            if _frame_error(data):
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
            if _content_filtered(data):
                raise UpstreamError(400, json.dumps(
                    {"message": "OfficeAce 内容审核拒绝了本次回答",
                     "providerCode": CONTENT_FILTER}, ensure_ascii=False))
            if data.get("usage"):
                usage = data["usage"]
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                for call in delta.get("tool_calls") or []:
                    if isinstance(call, dict):
                        _merge_tool_call(tool_calls, call, tool_open, tool_slots)
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
    if not saw_done:
        raise UpstreamError(502, json.dumps(
            {"message": "OfficeAce 响应提前结束，未收到完整结束标记"},
            ensure_ascii=False))
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(payload.get("model") or ""),
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    idx = int(delta.get("index") or 0)
    slot = open_idx.get(idx)
    if slot is not None:
        current = store.get(slot)
        ident = delta.get("id")
        if (current is not None and isinstance(ident, str) and ident
                and isinstance(current.get("id"), str) and current["id"]
                and ident != current["id"]):
            slot = None
    if slot is None:
        seq = slot_count[0]
        slot_count[0] += 1
        slot = idx * 10000 + seq
        open_idx[idx] = slot
        current = {"index": idx, "id": delta.get("id", ""),
                   "type": delta.get("type") or "function",
                   "function": {"name": "", "arguments": ""}}
        store[slot] = current
    else:
        current = store[slot]
    if delta.get("id"):
        current["id"] = delta["id"]
    if delta.get("type"):
        current["type"] = delta["type"]
    function = delta.get("function") or {}
    if function.get("name"):
        current["function"]["name"] = function["name"]
    if function.get("arguments"):
        current["function"]["arguments"] += function["arguments"]