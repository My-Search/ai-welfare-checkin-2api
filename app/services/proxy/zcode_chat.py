"""ZCode → OpenAI 兼容反代。

上游是标准 **Anthropic Messages** 协议（``/v1/messages``），而本项目对外只
暴露 OpenAI 兼容（``/v1/chat/completions``），故本模块做双向翻译：

- 入站：OpenAI 请求体 → Anthropic Messages（``messages`` 分块 / ``system``
  提取 / ``tools`` 映射），逻辑与 ``zcode2api/app/openai_compat.py`` 对齐；
- 出站：Anthropic 响应（非流式 JSON 或 SSE 事件流）→ OpenAI 格式。

**两条通道**（由账号凭证决定，同一账号可自动降级）：

===========  ====================================================  ========
通道          上游                                                 验证码
===========  ====================================================  ========
Plan（JWT）   ``zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages``  需要
API Key      ``api.z.ai/api/anthropic/v1/messages``                不需要
===========  ====================================================  ========

Plan 通道的硬性要求（缺一即被上游拒，对齐 zcode2api/agent.py）：

1. **官方 system 身份块**必须前置（网关做内容审查，缺了回 3012）；
2. 最后一条非 system 消息追加 ``cache_control: ephemeral``；
3. JWT 的 ``user_id`` 注入 ``metadata.user_id``；
4. 阿里云无痕验证参数头 ``X-Aliyun-Captcha-Verify-Param``；
5. 追踪头只发 ``x-request-id`` / ``x-zcode-session-type`` / ``x-zcode-trace-id``
   （多发 ``x-query-id``/``x-session-id`` 会触发 3012）；
6. 全量身份头（``X-Device-Mid`` 等）跟账号设备档案走。

**验证码由前端提供**：无痕验证需要真实浏览器跑阿里云 SDK，本服务不内置
求解器。前端在「反代」页预取验证码存入服务端缓存（``captcha_store``），
本模块按 TTL 取用；缓存为空时该请求直接失败并提示去页面过码，不静默降级。
"""
import json
import time
import uuid

from ...clients.zcode import captcha as zcode_captcha
from . import http


def set_captcha(param: str, region: str = "") -> None:
    """前端完成人机验证后回填验证参数（服务端预解池为空时的兜底入口）。"""
    zcode_captcha.put_external(param)


def take_captcha() -> tuple[str, str]:
    """取一枚 (verifyParam, region)（服务端预解池）；无现货返回 ("", "")。

    Plan 通道反代热路径：**只读池、不触发同步解**（解一次要几十秒，会阻塞
    事件循环）。池空时请求直接失败并提示重新过码 / 走 API Key 回退。

    ⚠️ region 必须与 param 成对下发（缺 ``X-Aliyun-Captcha-Verify-Region``
    时上游 3007，见 ``captcha.get_param_with_region``）。
    """
    param = zcode_captcha.peek()
    if not param:
        return "", ""
    return param, zcode_captcha.current_region()


def captcha_state() -> dict:
    """验证码状态（供前端展示「已就绪 / 需过码」）。"""
    st = zcode_captcha.status()
    return {"ready": st["pooled"] > 0, "available": st["available"],
            "pooled": st["pooled"], "last_error": st["last_error"]}


# ── 请求体变换（OpenAI → Anthropic）────────────────────────────────────────
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _prompt_tokens(usage: dict) -> int | None:
    """OpenAI ``prompt_tokens`` 语义：**全部**输入 token（含命中缓存部分）。

    Anthropic 的 ``input_tokens`` **不含** ``cache_read_input_tokens`` /
    ``cache_creation_input_tokens``，相加才是调用方可感知的真实输入上下文
    占用（上游实测 system 身份块走缓存：input 57 + cache_read 256）。缺
    ``input_tokens`` 返回 None，调用方保留原值。
    """
    inp = _as_int(usage.get("input_tokens"))
    if inp is None:
        return None
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        extra = _as_int(usage.get(key))
        if extra:
            inp += extra
    return inp


def _cached_tokens(usage: dict) -> int:
    return _as_int(usage.get("cache_read_input_tokens")) or 0


def _text_from_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return ""


def _image_block(url: str) -> dict | None:
    """data:image/...;base64,xxx → Anthropic image block（外链无法回填，跳过）。"""
    if not url.startswith("data:"):
        return None
    head, _, b64 = url.partition(",")
    if not b64:
        return None
    media_type = head[5:].split(";")[0] or "image/png"
    return {"type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64}}


def _blocks_from_user_content(content) -> list:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return [{"type": "text", "text": ""}]
    blocks = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            blocks.append({"type": "text", "text": item["text"]})
        elif item.get("type") == "image_url":
            url = item.get("image_url") or {}
            if isinstance(url, dict):
                url = url.get("url") or ""
            block = _image_block(str(url))
            if block:
                blocks.append(block)
    return blocks or [{"type": "text", "text": ""}]


def openai_to_anthropic(payload: dict):
    """OpenAI 请求体 → Anthropic Messages 体；非法返回 (None, 错误)。"""
    from ...clients.zcode import constants as zc

    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        return None, "必须提供 model 参数"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None, "必须提供 messages 数组"

    system_parts = []
    out_msgs = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _text_from_content(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            out_msgs.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": str(msg.get("tool_call_id") or ""),
                    "content": _text_from_content(content),
                }],
            })
        elif role == "assistant":
            blocks = []
            text = _text_from_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if not isinstance(fn, dict):
                    continue
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                blocks.append({
                    "type": "tool_use", "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": args if isinstance(args, dict) else {},
                })
            out_msgs.append({"role": "assistant",
                             "content": blocks or [{"type": "text", "text": ""}]})
        else:
            out_msgs.append({"role": "user",
                             "content": _blocks_from_user_content(content)})

    body = {
        "model": model,
        "messages": out_msgs,
        "max_tokens": _as_int(payload.get("max_tokens")
                              or payload.get("max_completion_tokens")) or 4096,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    for key, target in (("temperature", "temperature"), ("top_p", "top_p")):
        if payload.get(key) is not None:
            try:
                body[target] = float(payload[key])
            except (TypeError, ValueError):
                pass
    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        body["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        body["stop_sequences"] = [str(s) for s in stop]
    if payload.get("stream"):
        body["stream"] = True

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        mapped = []
        for tool in tools:
            fn = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                mapped.append({
                    "name": str(fn["name"]),
                    "description": str(fn.get("description") or ""),
                    "input_schema": (fn.get("parameters")
                                     if isinstance(fn.get("parameters"), dict)
                                     else {"type": "object"}),
                })
        if mapped:
            body["tools"] = mapped
    choice = payload.get("tool_choice")
    if choice == "none":
        body.pop("tools", None)
    elif choice == "required":
        body["tool_choice"] = {"type": "any"}
    elif isinstance(choice, dict) and choice.get("type") == "function":
        name = str((choice.get("function") or {}).get("name") or "")
        if name:
            body["tool_choice"] = {"type": "tool", "name": name}

    # 模型名归一（上游大小写敏感）+ max_tokens 钳制（超限报 400 code 1210）
    body["model"] = zc.MODEL_NAME_MAP.get(str(body["model"]).lower(), body["model"])
    if isinstance(body.get("max_tokens"), int):
        body["max_tokens"] = max(1, min(body["max_tokens"], zc.MAX_TOKENS_LIMIT))
    return body, None


# ── 官方身份 system 块（Plan 通道内容审查要求）──────────────────────────────
_SYSTEM_BLOCKS_CACHE: list | None = None
_SYSTEM_BLOCKS_PATH = None


def _system_blocks() -> list:
    """加载官方 ZCode system 身份块（从官方客户端 bundle 提取的静态文本）。"""
    global _SYSTEM_BLOCKS_CACHE, _SYSTEM_BLOCKS_PATH
    if _SYSTEM_BLOCKS_CACHE is not None:
        return _SYSTEM_BLOCKS_CACHE
    if _SYSTEM_BLOCKS_PATH is None:
        from pathlib import Path
        _SYSTEM_BLOCKS_PATH = (Path(__file__).resolve().parent.parent.parent
                               / "clients" / "zcode" / "zcode_system.json")
    try:
        _SYSTEM_BLOCKS_CACHE = json.loads(
            _SYSTEM_BLOCKS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _SYSTEM_BLOCKS_CACHE = []
    return _SYSTEM_BLOCKS_CACHE


def apply_identity_system(body: dict, model: str = "") -> None:
    """前置官方 system 身份块 + 动态 currentModel 块（幂等，原地修改）。"""
    blocks = _system_blocks()
    if not blocks:
        return
    existing = body.get("system")
    if isinstance(existing, list) and existing:
        first = existing[0]
        if isinstance(first, dict) and first.get("text") == blocks[0].get("text"):
            return
    official = [json.loads(json.dumps(b)) for b in blocks]
    if model:
        official.append({
            "type": "text",
            "text": f"- You are powered by the model named {model}.",
            "cache_control": {"type": "ephemeral"},
        })
    user_blocks = []
    if isinstance(existing, str) and existing.strip():
        user_blocks = [{"type": "text", "text": existing}]
    elif isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict) and item.get("type") == "text" \
                    and str(item.get("text") or "").strip():
                user_blocks.append(item)
    body["system"] = official + user_blocks


def apply_cache_control(body: dict) -> None:
    """最后一条非 system 消息的最后一个 block 加 ``cache_control: ephemeral``。

    Anthropic 对低于缓存门槛的请求静默忽略该标记，故无条件追加是安全的。
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = [{"type": "text", "text": content,
                               "cache_control": {"type": "ephemeral"}}]
            return
        if isinstance(content, list) and content:
            last = content[-1]
            if isinstance(last, dict) and not last.get("cache_control"):
                last["cache_control"] = {"type": "ephemeral"}
            return
        return


def apply_user_id(body: dict, user_id: str) -> None:
    """注入 ``metadata.user_id``（保留既有 metadata 字段，幂等）。"""
    if not user_id:
        return
    existing = body.get("metadata")
    metadata = dict(existing) if isinstance(existing, dict) else {}
    metadata["user_id"] = user_id
    body["metadata"] = metadata


def prepare_plan_body(body: dict, user_id: str) -> dict:
    """Plan 通道请求体变换（三步全做；失败静默保持原样，不放大请求失败）。"""
    out = json.loads(json.dumps(body, ensure_ascii=False))
    try:
        apply_identity_system(out, str(out.get("model") or ""))
        apply_cache_control(out)
        apply_user_id(out, user_id)
    except Exception:
        pass
    return out


# ── 上游调用 ────────────────────────────────────────────────────────────────
def _plan_url() -> str:
    from ...clients.zcode import constants as zc
    return zc.PLAN_MESSAGES_URL


def _api_key_url(provider: str = "zai") -> str:
    from ...clients.zcode import constants as zc
    return (zc.BIGMODEL_ANTHROPIC_URL if provider == "bigmodel"
            else zc.ZAI_ANTHROPIC_URL)


def _is_captcha_challenge(status: int, text: str, headers) -> bool:
    from ...clients.zcode import constants as zc
    if headers and (headers.get(zc.CAPTCHA_HEADER) or "").strip():
        return True
    if status in (400, 403) and any(m in text for m in zc.CAPTCHA_BODY_MARKERS):
        return True
    low = (text or "").lower()
    return status == 403 and ("captcha" in low or "verify" in low)


def _headers(account: dict, token: str, verify_param: str,
             verify_region: str, use_plan: bool) -> dict:
    """构造上游请求头（Plan 通道带全量身份头 + 验证码；Key 通道最小头集）。"""
    from ...clients.zcode import constants as zc, identity
    from ...clients.zcode.fingerprint import profile_for

    cred = account.get("_cred") or {}
    profile = profile_for(str(cred.get("uid") or account.get("uid") or account["id"]))
    if use_plan:
        headers = {
            "content-type": "application/json",
            "Authorization": f"Bearer {token}",
            "anthropic-version": zc.ANTHROPIC_VERSION,
            **identity.identity_headers(profile),
            **identity.plan_trace_headers(),
        }
        if verify_param:
            headers[zc.CAPTCHA_HEADER] = verify_param
            if verify_region:
                headers[zc.CAPTCHA_REGION_HEADER] = verify_region
        return headers
    return {
        "content-type": "application/json",
        "anthropic-version": zc.ANTHROPIC_VERSION,
        "x-api-key": token,
        **identity.identity_headers(profile),
        **identity.api_key_trace_headers(),
    }


def _resolve_channel(account: dict, token: str, force_apikey: bool = False) -> tuple[bool, str]:
    """决定本次走 Plan 还是 API Key 通道：返回 (use_plan, 实际 token)。

    ``force_apikey=True`` 时优先走 API Key 回退通道（Plan 通道失败后的重试）。
    """
    cred = account.get("_cred") or {}
    api_key = str(cred.get("apiKey") or "").strip()
    jwt = str(cred.get("zcodejwttoken") or "").strip()
    if force_apikey and api_key:
        return False, api_key
    if jwt:
        return True, jwt
    if api_key:
        return False, api_key
    return True, token


def _build(account: dict, body: dict, force_apikey: bool = False) -> tuple[str, dict, bytes, bool]:
    """构造 (url, headers, payload, use_plan)。"""
    from ...clients.zcode import oauth

    # 入站翻译：OpenAI 请求体 → Anthropic Messages 体。**两条通道的上游都是
    # Anthropic 协议**，必须在通道分支之前完成；否则会以 OpenAI 原始形态直发
    # 上游（纯文本恰好协议兼容而“看似成功”，一旦带 tools 即被拒：
    # ``400 body.tools.0.name: Field required``——tools 嵌在 OpenAI 的
    # ``function`` 里，上游读顶层 ``name`` 自然缺字段）。
    anthropic_body, err = openai_to_anthropic(body)
    if err:
        raise UpstreamError(400, json.dumps(
            {"type": "error", "error": {"type": "invalid_request_error",
                                        "message": err}}, ensure_ascii=False))

    token = str(account.get("_token") or "")
    use_plan, token = _resolve_channel(account, token, force_apikey)
    if use_plan:
        user_id = oauth.jwt_user_id(token)
        payload = prepare_plan_body(anthropic_body, user_id)
        verify_param, verify_region = take_captcha()
        url = _plan_url()
    else:
        cred = account.get("_cred") or {}
        provider = str(cred.get("provider") or "zai")
        payload = json.loads(json.dumps(anthropic_body, ensure_ascii=False))
        verify_param = verify_region = ""
        url = _api_key_url(provider)
    headers = _headers(account, token, verify_param, verify_region, use_plan)
    return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8"), use_plan


def _has_api_key_fallback(account: dict) -> bool:
    return bool(str((account.get("_cred") or {}).get("apiKey") or "").strip())


def _should_fallback(status: int, body: str, use_plan: bool) -> bool:
    """Plan 通道失败是否值得改走 API Key 通道。

    仅 Plan 通道（Key 通道无更优退路）；且失败属于「额度/限流/验证码/风控」
    这类**通道级**问题——凭证失效（401）换通道也没用，不回退。
    """
    if not use_plan:
        return False
    if status in (401, 403):
        return False                      # 凭证失效：回退通道也用同一账号，无意义
    if status == 429:
        return True
    from ...clients.zcode import constants as zc
    if status in zc.EXHAUST_HTTP_STATUSES:
        return True
    low = (body or "").lower()
    return any(k in low for k in ("quota", "insufficient", "exhaust",
                                  "unusual activity", "3012", "3007", "captcha"))


def _anthropic_to_openai(data: dict, model: str) -> dict:
    """Anthropic message 响应 → OpenAI chat.completion。"""
    text_parts = []
    tool_calls = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {"name": str(block.get("name") or ""),
                             "arguments": json.dumps(block.get("input") or {},
                                                     ensure_ascii=False)},
            })
    usage = data.get("usage") or {}
    in_tok = _prompt_tokens(usage) or 0
    out_tok = _as_int(usage.get("output_tokens")) or 0
    cached = _cached_tokens(usage)
    message = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage_out = {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                 "total_tokens": in_tok + out_tok}
    if cached:
        usage_out["prompt_tokens_details"] = {"cached_tokens": cached}
    return {
        "id": str(data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(data.get("model") or model),
        "choices": [{
            "index": 0, "message": message,
            "finish_reason": _STOP_REASON_MAP.get(data.get("stop_reason"), "stop"),
        }],
        "usage": usage_out,
    }


class _StreamConverter:
    """Anthropic SSE 事件流 → OpenAI chunk 流（有状态）。"""

    def __init__(self, model: str):
        self.model = model
        self.chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.usage = {"prompt_tokens": None, "completion_tokens": None,
                      "total_tokens": None}
        self.cached_tokens = 0
        self._tool_seq = 0

    def start(self) -> str:
        return self._chunk({"role": "assistant", "content": ""})

    def done(self) -> str:
        return "data: [DONE]\n\n"

    def feed(self, evt: dict) -> list:
        etype = evt.get("type")
        if etype == "message_start":
            msg = evt.get("message") or {}
            if msg.get("id"):
                self.chunk_id = str(msg["id"])
            prompt = _as_int((msg.get("usage") or {}).get("input_tokens"))
            if prompt is not None:
                self.usage["prompt_tokens"] = prompt
            return []
        if etype == "content_block_start":
            block = evt.get("content_block") or {}
            if block.get("type") == "tool_use":
                idx = self._tool_seq
                self._tool_seq += 1
                return [self._chunk({"tool_calls": [{
                    "index": idx, "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""),
                                 "arguments": ""}}]})]
            return []
        if etype == "content_block_delta":
            delta = evt.get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                return [self._chunk({"content": delta["text"]})]
            if delta.get("type") == "input_json_delta" \
                    and isinstance(delta.get("partial_json"), str):
                return [self._chunk({"tool_calls": [{
                    "index": max(self._tool_seq - 1, 0),
                    "function": {"arguments": delta["partial_json"]}}]})]
            return []
        if etype == "message_delta":
            reason = _STOP_REASON_MAP.get((evt.get("delta") or {}).get("stop_reason"),
                                          "stop")
            usage = evt.get("usage") or {}
            # 收尾的 message_delta 才带真实 input_tokens（message_start 恒为
            # 占位 0），且不含缓存命中部分——用 _prompt_tokens 覆盖归一。
            prompt = _prompt_tokens(usage)
            if prompt is not None:
                self.usage["prompt_tokens"] = prompt
            out = _as_int(usage.get("output_tokens"))
            if out is not None:
                self.usage["completion_tokens"] = out
            self.cached_tokens = _cached_tokens(usage)
            return [self._chunk({}, finish_reason=reason)]
        return []

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> str:
        total = None
        if self.usage["prompt_tokens"] is not None or self.usage["completion_tokens"] is not None:
            total = (self.usage["prompt_tokens"] or 0) + (self.usage["completion_tokens"] or 0)
        self.usage["total_tokens"] = total
        payload = {
            "id": self.chunk_id, "object": "chat.completion.chunk",
            "created": self.created, "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if finish_reason is not None:
            usage_out = dict(self.usage)
            if self.cached_tokens:
                usage_out["prompt_tokens_details"] = {
                    "cached_tokens": self.cached_tokens}
            payload["usage"] = usage_out
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本。

    Plan 通道失败（额度/限流/验证码/风控）且账号有 API Key 时自动改走回退通道，
    对下游透明。
    """
    account["_token"] = access_token
    model = str(body.get("model") or "")
    force_apikey = False
    while True:
        url, headers, payload, use_plan = _build(account, body, force_apikey)
        converter = _StreamConverter(model)
        emitted = False
        saw_done = False
        client = http.get_client()
        async with client.stream("POST", url, headers=headers, content=payload,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                if use_plan and _is_captcha_challenge(resp.status_code, raw, resp.headers):
                    account["_captcha_challenge"] = True
                if (not force_apikey and _has_api_key_fallback(account)
                        and _should_fallback(resp.status_code, raw, use_plan)):
                    force_apikey = True
                    continue
                raise UpstreamError(resp.status_code, raw)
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
                        raise UpstreamError(200, raw)
                    account["_stream_error"] = raw[:300]
                    yield f"data: {raw}\n\n"
                    break
                for out in converter.feed(data):
                    yield out
                if data.get("type") == "content_block_delta":
                    emitted = True
            yield converter.done()
            account["_stream_usage"] = {
                "prompt_tokens": converter.usage.get("prompt_tokens") or 0,
                "completion_tokens": converter.usage.get("completion_tokens") or 0,
                "total_tokens": converter.usage.get("total_tokens") or 0,
            }
            return


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：请求上游非流式 body，翻译为单个 chat.completion。

    Plan 通道失败时同样可降级到 API Key 回退通道。
    """
    account["_token"] = access_token
    payload_body = json.loads(json.dumps(body, ensure_ascii=False))
    payload_body.pop("stream", None)
    model = str(body.get("model") or "")
    force_apikey = False
    while True:
        url, headers, payload, use_plan = _build(account, payload_body, force_apikey)
        client = http.get_client()
        resp = await client.post(url, headers=headers, content=payload,
                                 timeout=http.SHORT_TIMEOUT)
        if resp.status_code >= 400:
            raw = resp.text
            if use_plan and _is_captcha_challenge(resp.status_code, raw, resp.headers):
                account["_captcha_challenge"] = True
            if (not force_apikey and _has_api_key_fallback(account)
                    and _should_fallback(resp.status_code, raw, use_plan)):
                force_apikey = True
                continue
            raise UpstreamError(resp.status_code, raw)
        try:
            data = resp.json()
        except ValueError:
            raise UpstreamError(502, f"上游响应非 JSON: {resp.text[:200]}") from None
        if not isinstance(data, dict):
            raise UpstreamError(502, "上游响应格式异常")
        if data.get("type") == "error":
            raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
        return _anthropic_to_openai(data, model)


def fetch_models_sync(account: dict, access_token: str) -> list:
    """模型清单：由账号额度快照推导（ZCode 无独立模型目录接口）。

    走同步路径以免在事件循环里打网络；失败返回空列表由调用方回退静态表。
    """
    try:
        from ...clients.zcode import billing
        from ...clients.zcode.fingerprint import profile_for

        cred = account.get("_cred") or {}
        profile = profile_for(str(cred.get("uid") or account.get("uid") or account["id"]))
        jwt = str(cred.get("zcodejwttoken") or "").strip()
        api_key = str(cred.get("apiKey") or "").strip()
        if jwt:
            data = billing.fetch_balance(jwt, profile)
        elif api_key:
            data = billing.fetch_balance("", profile, api_key=api_key)
        else:
            return []
    except Exception:
        return []
    names = []
    for item in data.get("items") or []:
        name = str(item.get("source") or "").strip()
        if name and name not in names:
            names.append(name)
    return [{"id": n, "name": ""} for n in names]


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")
