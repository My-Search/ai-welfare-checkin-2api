"""WorkBuddy（腾讯 CodeBuddy 国内版 / 国际版）→ OpenAI 兼容反代。

上游 ``POST /v2/chat/completions`` 本身就是 OpenAI 兼容格式（GLM/Kimi/MiniMax/
DeepSeek 统一网关），因此只需：
- **强制 stream=True**（上游拒绝非流式：HTTP 400 / code 11101），非流式由本地聚合；
- 中性化 agent system prompt（腾讯内容过滤会拦截 "You are Claude Code..." 类提示）；
- 推理参数：``none/off`` 删除，显式要求时补 ``reasoning_summary:"auto"``；
- SSE 透传清洗（删除空 ``tool_calls: []``、补 ``object/created``、确保 ``[DONE]``）。

**双区域**：国内版走 ``copilot.tencent.com``，国际版走 ``www.workbuddy.ai``
（同一套协议、不同主机与身份头），由 ``_endpoint()`` 按账号平台选择。

参考：9router open-sse/executors/codebuddy-cn.js
"""
import json
import re
import time
import uuid

import httpx

from ...services.proxy import http
from . import tool_contract

CHAT_URL = "https://copilot.tencent.com/v2/chat/completions"
INTL_CHAT_URL = "https://www.workbuddy.ai/v2/chat/completions"

# 国际版（CLI 身分）请求体的 Content-Encoding：body 由
# ``workbuddy_intl.prepare_cli_body`` 预压缩（见 _encode_payload）。
CLI_CONTENT_ENCODING = "gzip"

CHAT_HEADERS = {
    "User-Agent": "CLI/2.108.1 CodeBuddy/2.108.1",
    "X-Product": "SaaS",
    "X-IDE-Type": "CLI",
    "X-IDE-Name": "CLI",
    "x-requested-with": "XMLHttpRequest",
    "x-codebuddy-request": "1",
    "Content-Type": "application/json",
}


def _endpoint(account: dict, access_token: str) -> tuple[str, dict]:
    """按账号平台返回 (上游 URL, 请求头)。

    国际版的身份头由 ``workbuddy_intl.chat_headers`` 单点给出（CLI 身分 + 会话
    头族 + stainless 指纹）：缺会话头族上游直接 HTTP 400 ``code 11128``
    「没有通过渠道校验」；国内版沿用原样头不动。国际版对话请求体按官方 CLI
    契约走（``prepare_cli_body``：剔客户端字段 + cache_retention + 紧凑 JSON +
    gzip），调用方据 ``headers.get("Content-Encoding")`` 判断是否已编码。
    """
    if account.get("platform") == "workbuddy-intl":
        from ..workbuddy_intl.client import chat_headers
        cred = dict(account.get("_cred") or {})
        cred["accessToken"] = access_token
        headers = chat_headers(cred, session_key=account.get("_session_key") or "")
        headers["Accept"] = "text/event-stream"
        headers["Content-Encoding"] = CLI_CONTENT_ENCODING
        return INTL_CHAT_URL, headers

    headers = dict(CHAT_HEADERS)
    headers["Authorization"] = f"Bearer {access_token}"
    headers["Accept"] = "text/event-stream"
    # 国内版身份/归因/会话头族（对齐 magpie：官方客户端两个 build 都发，缺失
    # 只会让「使用端归因」为空并加重非官方画像；此前只有国际版发）。
    cred = dict(account.get("_cred") or {})
    uid = str(cred.get("uid") or cred.get("userId") or "")
    if uid:
        headers["X-User-Id"] = uid
    headers.setdefault("X-Domain", str(cred.get("domain") or "codebuddy.cn"))
    headers["X-Agent-Purpose"] = "conversation"
    headers["X-Agent-Intent"] = "craft"
    from ..workbuddy_intl.client import (conversation_id_for, new_message_id,
                                         session_headers)
    conv = conversation_id_for(uid or account.get("id") or "cn",
                               account.get("_session_key") or "")
    headers.update(session_headers(conv))
    return CHAT_URL, headers

NEUTRAL_PROMPT = "You are a helpful AI assistant that helps with software engineering tasks."
# 国际版上游要求首条必须是 system 时补的提示（对齐参考实现的 DEFAULT_SYSTEM_PROMPT）
DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
INTL_PLATFORM = "workbuddy-intl"
# 9router 的 agent 特征正则（原样移植）：命中即替换为中性提示，规避内容过滤。
_AGENT_PATTERN = re.compile(
    r"you are claude code|claude.?code.+official.+cli|anthropic.+official.+cli"
    r"|anxthxropic.+official.+cli|you are (?:cursor|windsurf|cline|aider|continue|copilot|cody)"
    r"|you are an? (?:ai )?(?:coding |code )?agent|cc_entrypoint\s*=\s*(?:cli|vscode|jetbrains|gui)"
    r"|claude.?code.+issues|give feedback.+claude.?code|you are .{0,30}(?:powerful )?ai agent"
    r"|orchestration capabilities|OhMyOpenCode|<agent-identity>|<Role>|<Behavior_Instructions>",
    re.IGNORECASE,
)


def _flatten(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def prepare_body(body: dict, platform: str = "workbuddy") -> dict:
    """改写 OpenAI 请求体以适配 CodeBuddy 上游。

    ``platform`` 只影响「是否补首条 system」：国际版上游**强制要求**首条是
    system，否则 HTTP 400 ``code 11-128 first message is not system prompt``
    （实测 deepseek-v4.1-flash / hy3 等均如此）。国内版无此要求，保持原样。

    步骤：深拷贝 → 强制流式 → 中性化 system → 补首条 system（国际版）→
    **请求契约规整** → 推理参数。各步骤职责单一，契约细节在 ``tool_contract``。
    """
    out = json.loads(json.dumps(body))  # 深拷贝，避免污染调用方
    out["stream"] = True  # 上游仅接受流式

    # 中性化 system 消息
    messages = out.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "system":
                continue
            text = _flatten(msg.get("content"))
            if not text:
                continue
            if len(text) > 2000 or _AGENT_PATTERN.search(text):
                repl = ([{"type": "text", "text": NEUTRAL_PROMPT}]
                        if isinstance(msg.get("content"), list) else NEUTRAL_PROMPT)
                msg["content"] = repl

    # 国际版：首条不是 system 就补一条（对齐参考实现的 build_upstream_body）。
    # 放在中性化之后，保证补进去的是中性提示。
    if platform == INTL_PLATFORM and isinstance(messages, list):
        first = messages[0] if messages else None
        if not (isinstance(first, dict) and first.get("role") == "system"):
            out["messages"] = [{"role": "system", "content": DEFAULT_SYSTEM_PROMPT}] + messages

    # 请求契约规整：工具调用配对自愈（11148）、arguments 序列化（11101）、
    # tools schema 规整（11129）、developer 角色降级（11128）、stop 归一（11101）。
    # 放在中性化之后：先让身份文本落定，再统一修结构，避免改写被后续步骤覆盖。
    fixed = tool_contract.repair_body(out)
    if fixed:
        print(f"[codebuddy] 请求契约修复 platform={platform or 'workbuddy'} "
              f"items={','.join(sorted(fixed))}", flush=True)

    # 推理参数：仅当客户端显式要求时带 reasoning_effort + reasoning_summary
    eff = out.get("reasoning_effort")
    if eff in ("none", "off"):
        out.pop("reasoning_effort", None)
    elif eff:
        out["reasoning_summary"] = "auto"
    # 未要求时两者都不设，否则触发内容过滤

    return out


def _encode_payload(payload: dict, headers: dict) -> bytes:
    """把 chat body 编码成与 ``headers`` 声明一致的字节。

    CLI 身分（国际版）：官方 RequestBodyGzip=true，body 走
    ``workbuddy_intl.prepare_cli_body``（剔客户端字段 + cache_retention +
    紧凑 JSON + gzip），``Content-Encoding`` 已由 ``_endpoint`` 写进 headers。
    国内版维持 json=payload 原样（httpx 自行序列化）。
    返回 None 表示未预编码（调用方继续用 ``json=payload``）。
    """
    if headers.get("Content-Encoding") != CLI_CONTENT_ENCODING:
        return None
    from ..workbuddy_intl.client import prepare_cli_body
    return prepare_cli_body(payload)


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield 已清洗的 OpenAI SSE 文本（含结尾 [DONE]）。

    上游可能用 HTTP 200 的 SSE 帧下发业务错误（如 14018 额度用尽）。未输出内容
    前抛 ``UpstreamError`` 交给上层换号/冷却；已输出内容后透传错误帧 + [DONE]。
    """
    payload = prepare_body(body, account.get("platform") or "")
    url, headers = _endpoint(account, access_token)
    encoded = _encode_payload(payload, headers)

    emitted = False  # 是否已输出过有效内容（决定错误能否换号重试）
    client = http.get_client()
    req = (dict(content=encoded, headers=headers) if encoded is not None
           else dict(json=payload, headers=headers))
    async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT, **req) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        saw_done = False
        async for event, data in http.iter_sse(resp):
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
                    from ...services.proxy import pool as _pool
                    _pool.note_error(account["id"], _pool.classify(200, raw),
                                     platform=account.get("platform", ""),
                                     user_id=account.get("user_id", ""))
                except Exception:
                    pass
                account["_stream_error"] = raw[:300]
                yield f"data: {raw}\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            # 仅「有效内容」才阻断重试：role-only 的空 chunk 重发无害
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if (delta.get("content") or delta.get("reasoning_content")
                        or delta.get("tool_calls")):
                    emitted = True
            if data.get("usage"):
                account["_stream_usage"] = data["usage"]
            _clean_chunk(data)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


def _is_error_frame(data: dict) -> bool:
    """判断 SSE 帧是否为业务错误（无 choices 且带 error / 非零非 200 业务码）。

    CodeBuddy 成功信封的 code 为 0 或 200（见 CLIProxyAPI codebuddy_executor.go
    的 token 刷新判定），不能误判成错误。
    """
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


def _clean_chunk(chunk: dict) -> None:
    """就地清洗上游 chunk：补标准字段、删除空 tool_calls。"""
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    if not chunk.get("created"):
        chunk["created"] = int(time.time())
    if not chunk.get("id"):
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            tc = delta.get("tool_calls")
            # CodeBuddy 每个 delta 都带空 tool_calls，会误导下游判定推理结束
            if isinstance(tc, list) and not tc:
                delta.pop("tool_calls", None)


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。"""
    payload = prepare_body(body, account.get("platform") or "")
    url, headers = _endpoint(account, access_token)
    encoded = _encode_payload(payload, headers)

    client = http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    model = payload.get("model") or ""
    req = (dict(content=encoded, headers=headers) if encoded is not None
           else dict(json=payload, headers=headers))
    async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT, **req) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
            if data.get("usage"):
                usage = data["usage"]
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

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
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


def _error_body(raw: str) -> str:
    """给已知上游业务码补一句可读原因，客户端看到的就不再是裸 JSON。

    如国际版新账号未激活试用时回 429 / code 14017——把原因直接写进错误里，
    比让用户对着 ``{"error":{"data":{"code":14017...}}}`` 猜要好。
    """
    text = (raw or "").strip()
    if not text.startswith("{"):
        return raw
    try:
        from ...clients.credit_parse import upstream_hint
        payload = json.loads(text)
        hint = upstream_hint(payload) if isinstance(payload, dict) else ""
    except Exception:
        hint = ""
    return f"{hint}｜{raw}" if hint else raw


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = _error_body(body)
        super().__init__(f"upstream {status}: {self.body[:200]}")
