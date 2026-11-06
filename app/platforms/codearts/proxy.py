"""CodeArts → OpenAI 兼容反代（华为签名 + 流式透传 + 非流式聚合）。

独立于 openai_compat 的原因：华为 SDK-HMAC-SHA256 签名覆盖**请求体的确切
字节**，httpx 用 ``json=`` 发送会重新序列化导致签名失配——这里序列化一次、
签名、再按原字节（``content=``）发送。

协议要点（magpie packages/codearts 实测口径）：

- **只有流式被计量**：出站恒 ``stream: true``；调用方要非流式时聚合回
  chat.completion（collect_chat 走的也是流式请求）。
- **模型 id**：剥 ``codearts/`` 前缀（网关只认裸 id，带前缀报
  ``InferHub.002002009.404``，可能包在 200 流里）。
- **thinking**：``reasoning_effort: none/off`` 换成 ``thinking: disabled``
  （档位停不掉思考）；给了合法档位就透传；什么都没给注入 ``enabled``
  （reasoning 落 reasoning_content，content 只有正文）。
- **max_tokens** 钳到 65536。
- 会话：每账号固定 Session-Id/Chat-Id（网关按账号计 3 并发会话，
  ``TM.00001041`` = 会话满），每请求新 trace。
- 错误：200 流里内嵌的 ``error_code``（额度耗尽/模型不存在）换算为
  429/400/502 带厂商原话；401/403 与 ``APIG.0602`` = 登录失效。
"""
import json
import time
import uuid

import httpx

from ..base import PlatformError
from ...platforms.codearts import constants as C
from ...services.proxy import http as proxy_http

MAX_OUTPUT_TOKENS = C.MAX_OUTPUT_TOKENS
NO_THINKING = C.NO_THINKING


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {str(body)[:200]}")


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
def prepare_chat_body(body: dict) -> dict:
    """聊天体规整：``{"body": 出站体, "fold": 调用方是否要非流式}``。"""
    out = dict(body or {})
    out["model"] = C.upstream_model_id(str(out.get("model") or ""))

    spoken = out.get("reasoning_effort")
    spoken = spoken.strip().lower() if isinstance(spoken, str) else ""
    if spoken:
        if spoken in NO_THINKING:
            out.pop("reasoning_effort", None)
            if out.get("thinking") is None:
                out["thinking"] = dict(C.DISABLE_THINKING)
        # 合法档位原样透传，且不再注入自己的 thinking 开关——
        # ``thinking: enabled`` 会覆盖档位（magpie prepareChatBody 同款语义）
    elif out.get("thinking") is None:
        out["thinking"] = dict(C.ENABLE_THINKING)

    for key in ("max_tokens", "max_completion_tokens"):
        value = out.get(key)
        if isinstance(value, (int, float)) and value > MAX_OUTPUT_TOKENS:
            out[key] = MAX_OUTPUT_TOKENS
    fold = out.get("stream") is not True
    out["stream"] = True
    return {"body": out, "fold": fold}


def _cred(account: dict) -> dict:
    cred = account.get("_cred")
    if isinstance(cred, dict):
        return cred
    try:
        return json.loads(account.get("credentials") or "{}")
    except (ValueError, TypeError):
        return {}


def session_pair(cred: dict) -> tuple[str, str]:
    """账号恒定的 (Session-Id, Chat-Id)：种子跨刷新保留（credentials.session_id）。"""
    seed = str(cred.get("session_id") or cred.get("user_id")
               or cred.get("access_key_id") or "codearts")
    digest = C.sha256_hex(f"codearts-session:{seed}".encode())
    return digest[:32], digest[32:64]


def chat_headers(account: dict) -> dict:
    _, chat_id = session_pair(_cred(account))
    session_id, _ = session_pair(_cred(account))
    return {
        C.SESSION_HEADER: session_id,
        "Session-Id": session_id,
        "user-session-id": session_id,
        "Chat-Id": chat_id,
        "x-ot-parent-session-id": "",
        "x-ot-trace-id": uuid.uuid4().hex[:32],
        "x-ot-span-id": uuid.uuid4().hex[:16],
        "x-snap-traceid": uuid.uuid4().hex[:32],
        "lang": "en",
    }


def describe_error_text(status: int, raw: str) -> str:
    """上游错误一行化：网关自己的 error_code + error_msg。"""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if isinstance(data, dict):
        code = data.get("error_code") or data.get("code")
        message = next((str(v).strip() for v in
                        (data.get("error_msg"), data.get("message"), data.get("msg"))
                        if v is not None and str(v).strip()), "")
        if code or message:
            return f"HTTP {status}: {code or ''} {message}".strip()
    text = str(raw or "").strip()[:200]
    return f"HTTP {status}: {text}" if text else f"HTTP {status}"


CHAT_URL = f"{C.SNAP_HOST}/api/v2/chat/completions"


def _build_request(account: dict, body: dict) -> tuple[bytes, dict, str]:
    """出站字节 + 签名头 + 回显模型名（签名覆盖字节，序列化只此一次）。"""
    prepared = prepare_chat_body(body)
    payload = prepared["body"]
    requested = str(body.get("model") or "")
    body_bytes = json.dumps(payload, ensure_ascii=False,
                            separators=(",", ":")).encode()
    cred = _cred(account)
    headers = C.sign_huawei(str(cred.get("access_key_id") or ""),
                            str(cred.get("secret_access_key") or ""),
                            str(cred.get("security_token") or ""),
                            "POST", CHAT_URL, body_bytes)
    headers.update(chat_headers(account))
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "text/event-stream"
    return body_bytes, headers, requested


# ---------------------------------------------------------------------------
# 200 流内嵌错误（额度耗尽/模型不存在/会话满）
# ---------------------------------------------------------------------------
def _embedded_error(data: dict) -> UpstreamError | None:
    """流帧里无 choices 却带 error/code 时的换算（magpie embeddedErrorStatus）。"""
    if data.get("choices"):
        return None
    err = data.get("error")
    if isinstance(err, (dict, str)):
        text = err if isinstance(err, str) else str(
            err.get("message") or err.get("msg") or err)
        code = str((err or {}).get("code") or "") if isinstance(err, dict) else ""
        status = 429 if ("quota" in text.lower() or "欠费" in text) else 400
        return UpstreamError(status, f"{code} {text}".strip())
    code = str(data.get("code") or data.get("error_code") or "")
    if not code:
        return None
    text = str(next((v for v in (data.get("message"), data.get("error_msg"),
                                 data.get("msg")) if v), ""))
    if code == C.SESSION_LIMIT_ERROR:
        return UpstreamError(429, f"{code} {text or '并发会话已达上限'}")
    if code.startswith("InferHub.002002009") or "model" in text.lower() \
            and "not" in text.lower():
        return UpstreamError(400, f"{code} {text}".strip())
    if code == "APIG.0602" or "credential" in text.lower():
        return UpstreamError(401, f"{code} {text or '凭证已失效'}".strip())
    return UpstreamError(502, f"{code} {text}".strip())


# ---------------------------------------------------------------------------
# 流式透传 / 非流式聚合（与 openai_compat 的清洗语义一致）
# ---------------------------------------------------------------------------
def _clean_chunk(chunk: dict, model: str) -> None:
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    if not chunk.get("created"):
        chunk["created"] = int(time.time())
    if not chunk.get("id"):
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    if model and chunk.get("model") not in (None, "", model):
        chunk["model"] = model
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and not calls:
                delta.pop("tool_calls", None)


def _is_error_frame(data: dict) -> bool:
    if data.get("choices"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("code") or data.get("error_code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            return bool(str(code).startswith(("InferHub", "APIG", "TM.")))
    return False


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式透传（已清洗的 OpenAI SSE 文本，含结尾 ``[DONE]``）。"""
    body_bytes, headers, requested = _build_request(account, body)
    echo_model = requested or C.upstream_model_id(requested)
    emitted = False
    saw_done = False
    client = proxy_http.get_client()
    async with client.stream("POST", CHAT_URL, content=body_bytes,
                             headers=headers,
                             timeout=proxy_http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            status = 401 if resp.status_code in (401, 403) else resp.status_code
            raise UpstreamError(status, describe_error_text(resp.status_code, raw))
        async for _event, data in proxy_http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                yield "data: [DONE]\n\n"
                continue
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                err = _embedded_error(data) or UpstreamError(502, json.dumps(data))
                raw = json.dumps({"error": {"message": err.body,
                                            "code": err.status}},
                                 ensure_ascii=False)
                if not emitted:
                    raise UpstreamError(err.status, err.body)
                account["_stream_error"] = raw[:300]
                yield f"data: {raw}\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if (delta.get("content") or delta.get("reasoning_content")
                        or delta.get("tool_calls")):
                    emitted = True
            if data.get("usage"):
                account["_stream_usage"] = data["usage"]
            _clean_chunk(data, echo_model)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion（上游只计量流式）。"""
    body_bytes, headers, requested = _build_request(account, body)
    client = proxy_http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    async with client.stream("POST", CHAT_URL, content=body_bytes,
                             headers=headers,
                             timeout=proxy_http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            status = 401 if resp.status_code in (401, 403) else resp.status_code
            raise UpstreamError(status, describe_error_text(resp.status_code, raw))
        async for _event, data in proxy_http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                err = _embedded_error(data) or UpstreamError(502, json.dumps(data))
                raise UpstreamError(err.status, err.body)
            if data.get("usage"):
                usage = data["usage"]
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                for call in delta.get("tool_calls") or []:
                    if isinstance(call, dict):
                        _merge_tool_call(tool_calls, call)
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict) -> None:
    idx = int(delta.get("index") or 0)
    cur = store.get(idx)
    if cur is None:
        cur = {"index": idx, "id": delta.get("id", ""),
               "type": delta.get("type") or "function",
               "function": {"name": "", "arguments": ""}}
        store[idx] = cur
    if delta.get("id"):
        cur["id"] = delta["id"]
    if delta.get("type"):
        cur["type"] = delta["type"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        cur["function"]["name"] = fn["name"]
    if fn.get("arguments"):
        cur["function"]["arguments"] += fn["arguments"]


# ---------------------------------------------------------------------------
# 同步模型清单（供 catalog 同步上下文，qoder 模式）
# ---------------------------------------------------------------------------
def fetch_models_sync(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型（同步）。异常抛 UpstreamError。"""
    from .client import CodeArtsClient
    client = CodeArtsClient(_cred(account))
    if not client.ensure_token():
        raise UpstreamError(401, "账号登录已失效，请重新授权")
    account["_cred"] = client.cred
    try:
        models = client.fetch_models()
    except PlatformError as e:
        raise UpstreamError(502, str(e)) from e
    if not models:
        raise UpstreamError(200, "models api returned empty list")
    return models
