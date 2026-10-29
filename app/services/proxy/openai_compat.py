"""OfficeAce / 商汤小浣熊 / AutoClaw → OpenAI 兼容反代。

三家的上游**本身就是 OpenAI chat/completions 协议**，因此共用一套透传编排，
差异只在端点、鉴权头与少量请求体规整：

* **OfficeAce 果办**：``{base}/v2/chat/completions`` + ``Authorization: Basic``；
  上游恒流式，``max_tokens`` 是「推理 + 正文」总预算，小值会被推理吃光导致
  空正文 —— 这里按参考实现**追加** 1024（不是取 max）。
* **商汤小浣熊**：``{llmBase}/chat/completions`` + Bearer，body 原样透传。
* **AutoClaw（国内版 / 国际版）**：``{upstreamBase}/chat/completions``；
  鉴权头是 ``X-Authorization``（不是 Authorization），``X-Request-Model`` 填
  完整路由 ID，body.model ��裸模型 ID；上游还有两道闸——``max_tokens`` 小值
  预校验拒收（归一到 10000）、system 首句必须是 OpenClaw 身份句且带
  ``## Tooling`` 段（外来 harness 身份句会 406）。

参考：Agent2API ``providers/{officeace,raccoon,autoclaw}``。
"""
import json
import time
import uuid

from . import http

#: OfficeAce 推理预算追加量 / 小值透传阈值
_OFFICEACE_ALLOWANCE = 1024
_OFFICEACE_TINY = 16
#: AutoClaw 的 max_tokens 安全下限（实测 8192 拒 / 10000 过）
_AUTOCLAW_MAX_TOKENS_FLOOR = 10000

#: AutoClaw 出站 system 身份前缀（上游 406 / 403 pay-view 闸门的要求）
_IDENTITY_LINE = "You are a personal assistant running inside OpenClaw."
_IDENTITY_PREFIX = (
    "You are a personal assistant running inside OpenClaw.\n\n"
    "## Tooling\n"
    "Available tools are policy-filtered. Names are case-sensitive; call exactly as listed.\n"
)
#: 外来 harness 身份句 → 中性说法（长句在前；匹配忽略大小写）
_FOREIGN_IDENTITIES = (
    ("You are ZCode, an interactive coding agent", "You are an interactive coding agent"),
    ("You are a coding agent running in the Codex CLI tool",
     "You are a coding agent running in a terminal CLI tool"),
    ("You are a coding agent running in the Codex CLI",
     "You are a coding agent running in a terminal CLI"),
    ("You are running as a coding agent in the Codex CLI",
     "You are running as a coding agent in a terminal CLI"),
    ("You are Claude Code", "You are a coding assistant"),
    ("You are ZCode", "You are an interactive coding agent"),
    ("You are an AI agent powered by DeepSeek Harness",
     "You are an AI agent powered by a local coding harness"),
    ("You are Codex", "You are a coding agent"),
)


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")


def _cred(account: dict) -> dict:
    cred = account.get("_cred")
    if isinstance(cred, dict):
        return cred
    try:
        return json.loads(account.get("credentials") or "{}")
    except (ValueError, TypeError):
        return {}


def _hex(n: int) -> str:
    return uuid.uuid4().hex[:n]


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
def _prepare(account: dict, body: dict, token: str) -> tuple[str, dict, dict, str]:
    """返回 ``(url, headers, payload, requested_model)``。"""
    platform = account.get("platform") or ""
    cred = _cred(account)
    payload = json.loads(json.dumps(body or {}))
    requested = str(payload.get("model") or "")

    if platform == "officeace":
        from ...clients.officeace import basic_authorization, normalize_base
        base = normalize_base(str(cred.get("baseUrl") or cred.get("base_url") or ""))
        key = str(cred.get("modelAppKey") or cred.get("appKey") or "")
        secret = str(cred.get("modelAppSecret") or cred.get("appSecret") or "")
        if not base or not key or not secret:
            raise UpstreamError(401, "OfficeAce 账号缺少网关凭据（baseUrl/AppKey/AppSecret）")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": basic_authorization(key, secret),
            "Chat-Id": _hex(16),
            "Session-Id": _hex(16),
            "lang": "en",
        }
        payload["stream"] = True
        options = payload.get("stream_options")
        if not isinstance(options, dict):
            options = {}
        options.setdefault("include_usage", True)
        payload["stream_options"] = options
        limit = payload.get("max_tokens")
        if isinstance(limit, int) and limit >= _OFFICEACE_TINY:
            payload["max_tokens"] = limit + _OFFICEACE_ALLOWANCE
        return f"{base}/chat/completions", headers, payload, requested

    if platform == "raccoon":
        from ...clients.raccoon import llm_base_url
        if not token:
            raise UpstreamError(401, "小浣熊账号缺少 accessToken，无法转发")
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Authorization": f"Bearer {token}",
        }
        payload["stream"] = True
        return f"{llm_base_url()}/chat/completions", headers, payload, requested

    if platform in ("autoclaw", "autoclaw-intl"):
        from ...clients.autoclaw import (CLIENT_VERSION, resolve_route,
                                          upstream_base)
        region = "intl" if platform == "autoclaw-intl" else "cn"
        if not token:
            raise UpstreamError(401, "AutoClaw 账号缺少 accessToken，无法转发")
        route_id, body_model = resolve_route(requested)
        payload["model"] = body_model
        # max_tokens 小正整数会被上游预校验拒成 406 空响应体
        limit = payload.get("max_tokens")
        if isinstance(limit, int) and 0 < limit < _AUTOCLAW_MAX_TOKENS_FLOOR:
            payload["max_tokens"] = _AUTOCLAW_MAX_TOKENS_FLOOR
        _autoclaw_normalize_prompt(payload)
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "X-Product": "autoclaw",
            "X-Client-Type": "pc",
            "X-Tm": "win",
            "X-Version": CLIENT_VERSION,
            "X-Lang": "zh-CN",
            "X-Channel": "official",
            "x_trace_id": "autoclaw-desktop",
            "X-Authorization": f"Bearer {token}",
            "X-Request-Id": uuid.uuid4().hex,
            "X-Request-Model": route_id,
        }
        payload["stream"] = True
        return f"{upstream_base(region)}/chat/completions", headers, payload, requested

    raise UpstreamError(400, f"不支持的平台：{platform}")


def _is_system_role(message) -> bool:
    return isinstance(message, dict) and message.get("role") in ("system", "developer")


def _rewrite_identities(text: str) -> str:
    for source, replacement in _FOREIGN_IDENTITIES:
        text = _replace_ignore_case(text, source, replacement)
    return text


def _replace_ignore_case(text: str, needle: str, replacement: str) -> str:
    """大小写不敏感的整串替换（上游闸门本身就不区分大小写）。"""
    low_text, low_needle = text.lower(), needle.lower()
    if low_needle not in low_text:
        return text
    out, start = [], 0
    while True:
        idx = low_text.find(low_needle, start)
        if idx < 0:
            out.append(text[start:])
            return "".join(out)
        out.append(text[start:idx])
        out.append(replacement)
        start = idx + len(needle)


def _prefix_content(content):
    if isinstance(content, str):
        return content if content.startswith(_IDENTITY_LINE) else (
            _IDENTITY_PREFIX if not content else _IDENTITY_PREFIX + "\n" + content)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text = part["text"]
                if not text.startswith(_IDENTITY_LINE):
                    part["text"] = (_IDENTITY_PREFIX if not text
                                    else _IDENTITY_PREFIX + "\n" + text)
                return content
        return [{"type": "text", "text": _IDENTITY_PREFIX}, *content]
    return _IDENTITY_PREFIX


def _autoclaw_normalize_prompt(payload: dict) -> None:
    """AutoClaw 出站 system 提示规整（就地修改）。"""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not _is_system_role(message):
            continue
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = _rewrite_identities(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = _rewrite_identities(part["text"])
    if messages and _is_system_role(messages[0]):
        messages[0]["content"] = _prefix_content(messages[0].get("content"))
    else:
        messages.insert(0, {"role": "system", "content": _IDENTITY_PREFIX})


# ---------------------------------------------------------------------------
# 响应清洗
# ---------------------------------------------------------------------------
def _clean_chunk(chunk: dict, model: str = "") -> None:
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
    code = data.get("code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            return False
    return False


def _error_text(status: int, raw: str) -> str:
    text = (raw or "").strip()
    if status == 406 and not text:
        return ("上游拒收（406）且未给出原因：常见于 system 首句未带 OpenClaw 身份前缀，"
                "或 max_tokens 取小值 —— 网关已自动归一小值，请检查 system prompt")
    return text


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式透传（已清洗的 OpenAI SSE 文本，含结尾 ``[DONE]``）。"""
    url, headers, payload, requested = _prepare(account, body, access_token)
    model = payload.get("model") or requested
    emitted = False
    saw_done = False
    # 回写模型名用**客户端请求的名字**（AutoClaw 的 body.model 是剥过路由前缀的
    # 裸模型名，直接透传会让客户端看到另一个名字）
    echo_model = requested or model
    client = http.get_client()
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, _error_text(resp.status_code, raw))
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
    """非流式：聚合上游 SSE 为单个 chat.completion。"""
    url, headers, payload, requested = _prepare(account, body, access_token)
    model = payload.get("model") or requested
    client = http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, _error_text(resp.status_code, raw))
        async for _event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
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
        "model": requested or model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict) -> None:
    idx = int(delta.get("index") or 0)
    current = store.setdefault(idx, {
        "index": idx,
        "id": delta.get("id", ""),
        "type": delta.get("type", "function"),
        "function": {"name": "", "arguments": ""},
    })
    if delta.get("id"):
        current["id"] = delta["id"]
    if delta.get("type"):
        current["type"] = delta["type"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        current["function"]["name"] = fn["name"]
    if fn.get("arguments"):
        current["function"]["arguments"] += fn["arguments"]