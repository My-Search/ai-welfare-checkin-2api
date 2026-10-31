"""Qoder → OpenAI 兼容反代（流式 SSE + 非流式聚合）。

上游协议（cosy 签名 POST，SSE 信封）::

    data: {"headers":{...},"body":"<内层 OpenAI chunk JSON>","statusCodeValue":200}

内层 chunk 为标准 OpenAI ``choices[].delta``（content / reasoning_content /
tool_calls / usage）。错误既可能以信封 ``statusCodeValue != 200``（418/5xx）
下发，也可能以 HTTP 4xx/5xx 直接返回，内层还可能带业务 ``code != 0``。

请求体来自 ``baseprompt.json`` 模板（含 Qoder 系统提示 + 工具定义 +
``{UUID1..5}``/``{TIME1}`` 占位符），每次请求动态填充 messages / model_config /
business / chat_context，见 ``prepare_body``。

对齐 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）``internal/bridge/{bridge,chat,messages,delta}.go``；反代只暴露
OpenAI 兼容（本项目约定），故只做 chat/completions。
"""
import json
import re
import time
import uuid
from functools import lru_cache
from pathlib import Path

import httpx

from ... import config
from .protocol import cosy, oauth, region, transport
from ...services.proxy import http

_TEMPLATE_PATH = Path(__file__).resolve().parent.parent.parent / "clients" / "qoder" / "baseprompt.json"
_template_cache: dict | None = None

# Qoder 上游模型 key 的兜底映射：把常见客户端模型名（claude-sonnet-4-6 /
# gpt-5 等）落到 Qoder 合法 SKU，避免未知 key 不计费 / 走兜底。
# 上游合法 key 见 /v1/models；用户请求已带 qoder 前缀时直接用其 key。
_MODEL_KEY_MAP = {
    "opus": "qmodel_38max",
    "sonnet": "gmodel",
    "haiku": "qfmodel",
    "gpt": "dmodel",
    "gemini": "gmodel",
}


@lru_cache(maxsize=1)
def _valid_keys() -> frozenset[str]:
    """本区域**真实可用**的 key 集合（单点真相源在 ``catalog.QODER_MODELS``）。

    只在「判断客户端传的是不是现成 key」时用，不做白名单校验：上游对未知 key
    回 ``invalid_model_error``，classification 归为客户端错误直接透传 4xx。

    额外补 ``qmodel_38pro``：它未被 ``/model/list`` 广告，但实测可用（2026-10-20
    返回正常 chunk），用户手工指定时不必绕路。
    """
    from .spec import SPEC
    return frozenset(SPEC.static_models) | {"qmodel_38pro"}


def load_template() -> dict:
    """加载并缓存 baseprompt 模板（占位符每次请求再替换）。

    ``baseprompt.json`` 含 ``{TIME1}`` 等非标 JSON 占位符，直接 json.loads 会
    失败，故先做占位符字符串替换再解析；模板不可用时抛 UpstreamError。
    """
    global _template_cache
    if _template_cache is not None:
        return _template_cache
    try:
        raw = _TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as e:
        raise UpstreamError(500, f"baseprompt.json 读取失败: {e}") from e
    for key in ("{UUID1}", "{UUID2}", "{UUID3}", "{UUID4}", "{UUID5}"):
        raw = raw.replace(key, cosy.new_uuid())
    raw = raw.replace("{TIME1}", str(cosy.unix_ms()))
    try:
        _template_cache = json.loads(raw)
    except json.JSONDecodeError as e:
        raise UpstreamError(500, f"baseprompt.json 解析失败: {e}") from e
    return _template_cache


def _deep_copy(obj):
    return json.loads(json.dumps(obj, ensure_ascii=False))


def _flatten_content(msg: dict) -> str:
    """把消息 content 归一化为纯文本（兼容 str / 多模态块数组）。"""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for block in c:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n\n".join(parts)
    if c is None:
        return ""
    return json.dumps(c, ensure_ascii=False)


def _blank_response_meta() -> dict:
    return {
        "id": "",
        "usage": {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "completion_tokens_details": {"reasoning_tokens": 0},
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def _build_user_message(text: str) -> dict:
    return {
        "role": "user",
        "content": "",
        "contents": [{"type": "text", "text": text}],
        "response_meta": _blank_response_meta(),
        "reasoning_content_signature": "",
    }


def _build_structured_message(role: str, text: str) -> dict:
    return {
        "role": role,
        "content": text,
        "response_meta": _blank_response_meta(),
        "reasoning_content_signature": "",
    }


def _convert_message(msg: dict) -> dict | None:
    """单条 OpenAI/Claude 消息 → Qoder 消息结构（对齐 ConvertIncomingMessage）。"""
    role = str(msg.get("role") or "")
    content = msg.get("content")

    # Claude 多模态块
    if isinstance(content, list) and content:
        first = content[0] if isinstance(content[0], dict) else {}
        if role == "assistant" and any(
                isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
            out = {"role": "assistant", "content": ""}
            tool_calls, text_parts = [], ""
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    tool_calls.append({
                        "id": b.get("id"), "type": "function",
                        "function": {"name": b.get("name"),
                                     "arguments": json.dumps(b.get("input"),
                                                             ensure_ascii=False)},
                    })
                elif b.get("type") == "text":
                    text_parts += str(b.get("text") or "")
            if text_parts:
                out["content"] = text_parts
            if tool_calls:
                out["tool_calls"] = tool_calls
            return out
        if role == "user" and first.get("type") == "tool_result":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    return {
                        "role": "tool",
                        "tool_call_id": b.get("tool_use_id"),
                        "content": _tool_result_text(b.get("content")),
                    }
            return None
        if first.get("type") in ("thinking", "redacted_thinking"):
            text_parts = "".join(str(b.get("text") or "") for b in content
                                 if isinstance(b, dict) and b.get("type") == "text")
            return _build_structured_message(role, text_parts) if text_parts else None

    text = _flatten_content(msg)

    if role == "assistant" and msg.get("tool_calls"):
        out = _build_structured_message("assistant", text)
        out["tool_calls"] = msg["tool_calls"]
        return out
    if role == "tool":
        out = _build_structured_message("tool", text)
        if msg.get("tool_call_id"):
            out["tool_call_id"] = msg["tool_call_id"]
        if msg.get("name"):
            out["name"] = msg["name"]
        return out
    if not text:
        return None
    if role == "user":
        return _build_user_message(text)
    return _build_structured_message(role, text)


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content
                       if isinstance(p, dict))
    return ""


def build_qoder_messages(template_msgs: list, incoming: list) -> list:
    """重建 Qoder messages：保留模板 system（若请求未自带），追加转换后的消息。"""
    rebuilt = []
    has_system = any(isinstance(m, dict) and m.get("role") == "system"
                     for m in incoming)
    if not has_system:
        for m in template_msgs or []:
            if isinstance(m, dict) and m.get("role") == "system":
                rebuilt.append(_deep_copy(m))
    for m in incoming or []:
        if not isinstance(m, dict):
            continue
        converted = _convert_message(m)
        if converted is not None:
            rebuilt.append(converted)
    return rebuilt


def _extract_latest_prompt(messages: list) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return _flatten_content(m)
    return ""


def _finalize_model_key(model: str) -> str:
    """把客户端模型名映射为 Qoder 上游合法 key。"""
    m = (model or "").strip()
    if not m:
        return "auto"
    low = m.lower()
    if low in _valid_keys():
        return low
    # 长度倒序匹配，保证 sonnet 命中 claude-sonnet-4-6
    for src in sorted(_MODEL_KEY_MAP, key=len, reverse=True):
        if src in low:
            return _MODEL_KEY_MAP[src]
    return low


def prepare_body(body: dict, agent_model: str = "") -> dict:
    """OpenAI 请求体 → Qoder 请求体（基于 baseprompt 模板）。"""
    template = load_template()
    out = _deep_copy(template)

    model = _finalize_model_key(agent_model or body.get("model") or "")
    incoming = body.get("messages") or []
    tools = body.get("tools")
    messages = build_qoder_messages(template.get("messages") or [], incoming)
    prompt = _extract_latest_prompt(incoming)

    out["request_id"] = cosy.new_uuid()
    out["chat_record_id"] = out["request_id"]
    out["request_set_id"] = cosy.new_uuid()
    out["session_id"] = cosy.new_uuid()
    out["stream"] = True

    if isinstance(out.get("model_config"), dict):
        out["model_config"]["key"] = model

    params = out.get("parameters")
    max_tokens = body.get("max_tokens")
    if isinstance(params, dict) and isinstance(max_tokens, (int, float)) and max_tokens > 0:
        params["max_tokens"] = int(max_tokens)

    out["messages"] = messages
    if isinstance(tools, list) and tools:
        # 客户端自带工具时替换模板 tools；否则沿用模板内置工具
        out["tools"] = tools

    # business.name / chat_context.text 用最新用户输入（对齐参考实现）
    if isinstance(out.get("business"), dict):
        out["business"]["id"] = cosy.new_uuid()
        out["business"]["begin_at"] = cosy.unix_ms()
        out["business"]["name"] = prompt[:30]
    cc = out.get("chat_context")
    if isinstance(cc, dict):
        if isinstance(cc.get("text"), dict):
            cc["text"]["text"] = prompt
        extra = cc.get("extra")
        if isinstance(extra, dict):
            if isinstance(extra.get("originalContent"), dict):
                extra["originalContent"]["text"] = prompt
            if isinstance(extra.get("modelConfig"), dict):
                extra["modelConfig"]["key"] = model

    return out


def _build_session(account: dict, access_token: str) -> cosy.Session:
    """由账号凭证构建 cosy 会话（uid 已知时按 uid 派生指纹）。"""
    cred = account.get("_cred") or {}
    uid = str(account.get("uid") or cred.get("uid") or "")
    info = {}
    if not uid:
        try:
            info = oauth.fetch_userinfo(access_token)
        except Exception:
            info = {}
        uid = oauth._resolve_user_id(info)
    identity = cosy.AuthIdentity(
        name=str(info.get("name") or cred.get("name") or account.get("name") or ""),
        aid=uid, uid=uid,
        user_type=str(info.get("userType") or cred.get("userType")
                      or "personal_standard"),
        security_oauth_token=access_token,
        refresh_token=str(cred.get("refreshToken") or ""),
    )
    return transport.build_session(identity, uid, access_token)


async def stream_chat(account: dict, body: dict, access_token: str,
                      model_meta: dict | None = None):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    - 未输出任何内容前遇错误 → 抛 ``UpstreamError``，由 service 换号/冷却；
    - 已输出内容后遇错误 → 注入错误帧 + [DONE]（HTTP 200 无法再改状态）；
    - 10605 排队（isQueued）→ 按 retryAfterSeconds 延时后**同 payload 重发**
      （request_set_id 不变即可入列；每次重试重新签名，最多 10 次）。
    """
    payload = prepare_body(body, body.get("model") or "")
    model = payload.get("model_config", {}).get("key") or "auto"
    session = _build_session(account, access_token)
    path_sig = cosy.path_sig_from(region.CHAT_STREAM_URL)

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    emitted = False
    saw_done = False
    usage = None

    import asyncio as _asyncio
    attempts = 0
    client = http.get_client()
    while True:
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        body_str = cosy.encode(plain)
        headers = _sign_headers(session, body_str, path_sig, "text/event-stream",
                                model_key=model, model_source=_model_source(payload))
        retry_after = None
        async with client.stream("POST", region.CHAT_STREAM_URL,
                                 content=body_str.encode("utf-8"), headers=headers,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                st, msg = translate_http_failure(resp.status_code, raw)
                raise UpstreamError(st, msg)
            async for _event, data in http.iter_sse(resp):
                line = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                for chunk in _iter_inner_chunks(line):
                    inner = chunk.get("_inner")
                    if chunk.get("_queue"):
                        # 排队不属账号故障，不 note_error；尚未输出才可能排队
                        if emitted:
                            raise UpstreamError(429, chunk["_error"])
                        attempts += 1
                        if attempts >= 10:
                            raise UpstreamError(503, chunk["_error"])
                        retry_after = min(max(float(chunk.get("_retry") or 2.0),
                                              0.5), 30.0)
                        break
                    if chunk.get("_error") is not None:
                        err = chunk["_error"]
                        # 信封错误带真实上游状态（如 418/5xx）：透传，否则被当成
                        # 200 业务码，可能落 ERR_NONE 而既不冷却也不复检。
                        err_status = int(chunk.get("_status") or 200)
                        if not emitted:
                            raise UpstreamError(err_status, err)
                        account["_stream_error"] = err[:300]
                        try:
                            from ...services.proxy import pool as _pool
                            _pool.note_error(account["id"],
                                             _pool.classify(err_status, err, platform="qoder"),
                                             platform=account.get("platform", ""),
                                             user_id=account.get("user_id", ""))
                        except Exception:
                            pass
                        yield ('event: error\ndata: '
                               + json.dumps({"error": {"message": err}},
                                            ensure_ascii=False) + '\n\n')
                        yield "data: [DONE]\n\n"
                        saw_done = True
                        break
                    if inner is None:
                        continue
                    if inner.get("usage"):
                        usage = inner["usage"]
                        account["_stream_usage"] = usage
                    for choice in inner.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if not (delta.get("content") or delta.get("reasoning_content")
                                or delta.get("tool_calls")):
                            continue
                        out = {"id": cid, "object": "chat.completion.chunk",
                               "created": int(time.time()), "model": model,
                               "choices": [{"index": 0, "delta": delta,
                                            "finish_reason": None}]}
                        if usage:
                            out["usage"] = usage
                            usage = None
                        emitted = True
                        yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"
                if saw_done or retry_after is not None:
                    break
            if saw_done or retry_after is not None:
                break
        if retry_after is None:
            return
        await _asyncio.sleep(retry_after)

    if not saw_done:
        finish = "tool_calls" if not emitted else "stop"
        done = {"id": cid, "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
        if account.get("_stream_usage"):
            done["usage"] = account["_stream_usage"]
        yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


def _model_source(payload: dict) -> str:
    """取 model_config.source（模板默认 ``system``）。"""
    mc = payload.get("model_config")
    if isinstance(mc, dict):
        src = mc.get("source")
        if isinstance(src, str) and src:
            return src
    return "system"


def _sign_headers(session: cosy.Session, body_str: str, path_sig: str,
                  accept: str, model_key: str = "",
                  model_source: str = "system") -> dict:
    """生成与 ``body_str`` 严格一致的 cosy 签名头。

    签名串包含 body，必须与真实发送的 body 完全一致；payloadB64/date/sig 同源生成。
    ``x-model-key`` / ``x-model-source`` 与参考实现一致（上游据此路由/计费）。
    """
    payload_b64 = session.build_payload_b64()
    date = str(cosy.unix_sec())
    bearer = session.compose_bearer(payload_b64, cosy.sign_request(
        payload_b64, session.cosy_key, date, body_str, path_sig))
    h = {
        "cosy-data-policy": "agree",
        "content-type": "application/json",
        "cosy-machinetype": session.machine_type,
        "cosy-clienttype": region.COSY_CLIENT_TYPE,
        "cosy-date": date,
        "cosy-user": session.identity.uid,
        "cosy-key": session.cosy_key,
        "cache-control": "no-cache",
        "accept": accept,
        "authorization": bearer,
        "cosy-version": cosy.COSY_VERSION,
        "cosy-machineid": session.machine_id,
        "cosy-machinetoken": session.machine_token,
        "login-version": "v2",
        "user-agent": "Qoder/3.8.0 (Windows NT 10.0; Win64; x64)",
        "cosy-scene": "assistant",
        "cosy-business-product": "ide",
        "cosy-business-type": "agent",
    }
    if model_key:
        h["x-model-key"] = model_key
        h["x-model-source"] = model_source or "system"
    return h


# 业务码 → HTTP 状态映射（对齐 magpie packages/qoder：quota→429、request→400、
# upstream→502）。此前这些码一律落 ERR_NONE，额度耗尽的账号既不冷却也不换号。
_QUOTA_CODES = {110, 112, 113, 114, 115, 116, 117, 118, 119, 122}
_REQUEST_CODES = {406, 416, 430, 80411, 80412, 100400, 100401, 100403}
_UPSTREAM_FAILED_MARK = "error in upstream response"


def _queue_state(inner) -> tuple[bool, float]:
    """10605/外层包裹里的排队状态（magpie #167：message 本身是含
    isQueued/serviceAvailable/retryAfterSeconds 的 JSON 时视为队列态）。"""
    cands = [inner]
    if isinstance(inner, dict) and isinstance(inner.get("message"), str):
        try:
            parsed = json.loads(inner["message"])
            if isinstance(parsed, dict):
                cands.append(parsed)
        except (ValueError, TypeError):
            pass
    for c in cands:
        if isinstance(c, dict) and ("isQueued" in c or "serviceAvailable" in c):
            try:
                retry = float(c.get("retryAfterSeconds") or 0)
            except (TypeError, ValueError):
                retry = 0.0
            return True, retry
    return False, 0.0


def translate_http_failure(status: int, text: str) -> tuple[int, str]:
    """HTTP 层失败 -> (归一状态, 文案)，语义对齐 magpie failure()。

    HTTP 401/403 只要带 quota/queue/request/upstream 业务码，就按**业务码**语义
    归类（110->429、406->400、10605->503）；只有无业务码的 401/403 才算登录失效
    （magpie #98：排队的 10605 曾以 403 下发，被误读成「请重新登录」）。
    """
    status = status if 400 <= status <= 599 else 502
    msg = (text or "").strip()
    code = ""
    j = None
    try:
        j = json.loads(msg)
    except (ValueError, TypeError):
        j = None
    if isinstance(j, dict):
        outer = j.get("code")
        outer = "" if outer is None else str(outer)
        queue_wait = None
        if outer in ("", "401", "403") and isinstance(j.get("message"), str):
            try:
                inner = json.loads(j["message"].strip())
                if isinstance(inner, dict) and str(inner.get("code")) == "10605":
                    j = inner
                    try:
                        queue_wait = float(inner.get("retryAfterSeconds") or 0) or None
                    except (TypeError, ValueError):
                        queue_wait = None
            except (ValueError, TypeError):
                pass
        code = "" if j.get("code") is None else str(j.get("code"))
        _queue_retry = queue_wait
        if j.get("message"):
            msg = str(j["message"])
    if code == "10605":
        return 503, f"Qoder is busy; try again in {_queue_retry or 30:g}s"
    if code and code.isdigit() and int(code) in _QUOTA_CODES:
        return 429, "usage limit reached: " + msg
    if code and code.isdigit() and int(code) in _REQUEST_CODES:
        return 400, f"Qoder refused the request ({code}): " + msg
    if _UPSTREAM_FAILED_MARK in msg.lower():
        return 502, msg
    if status in (401, 403):
        said = f" (Qoder said {status}: {msg[:300]})" if msg else ""
        return 401, "the sign-in lapsed - sign in again" + said
    if status == 429 or "quota" in msg.lower():
        return 429, "usage limit reached: " + msg
    return status, msg


def _iter_inner_chunks(line):
    """把一行 SSE data 解包为内层 chunk 列表。

    上游帧：``{"headers":{...},"body":"<内层 JSON 字符串>","statusCodeValue":200}``。
    返回 [{'_inner': dict} | {'_error': str, '_status': int}]；非信封/无法解析时产出空。

    ``_status`` 是**信封** ``statusCodeValue``（信封错误带真实上游状态，如 418/5xx）。
    必须透传：上游把 provider/额度故障包在 200 信封里，若一律按 200 归类，很多错误
    会落到 ``classify`` 的 ``ERR_NONE``，账号既不冷却也不复检。
    """
    line = (line or "").strip()
    if not line or line == "[DONE]":
        return
    try:
        wrapper = json.loads(line)
    except (ValueError, TypeError):
        return
    if not isinstance(wrapper, dict):
        return
    status = wrapper.get("statusCodeValue")
    if status is not None:
        try:
            status_int = int(status)
        except (TypeError, ValueError):
            status_int = 502
        if status_int != 200:
            detail = wrapper.get("body")
            if not isinstance(detail, str) or not detail:
                detail = json.dumps(wrapper, ensure_ascii=False)[:400]
            yield {"_error": detail, "_status": status_int}
            return
    inner_raw = wrapper.get("body")
    if not isinstance(inner_raw, str) or not inner_raw:
        return
    try:
        inner = json.loads(inner_raw)
    except (ValueError, TypeError):
        return
    if not isinstance(inner, dict):
        return
    code = inner.get("code")
    if code not in (None, 0, "0", ""):
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = -1
        msg = str(inner.get("message") or inner)
        err = json.dumps({"code": code, "message": msg}, ensure_ascii=False)
        # 队列限流（10605）：解析排队状态（嵌套解包，magpie #167），交给调用方
        # 延时重发；解析不出队列态则按 429 透传（qoder2api-hub issue #69）。
        if code_int == 10605 or "resource_limit" in msg.lower():
            queued, retry = _queue_state(inner)
            if queued:
                yield {"_queue": True, "_retry": retry, "_error": err}
            else:
                yield {"_error": err, "_status": 429}
            return
        # 额度码 → 429（软限流：冷却 + 换号，绝不硬禁用）
        if code_int in _QUOTA_CODES:
            yield {"_error": err, "_status": 429}
            return
        # 请求造型码 → 400（客户端侧问题，换号无用，透传 4xx）
        if code_int in _REQUEST_CODES:
            yield {"_error": err, "_status": 400}
            return
        # 上游 provider 故障 → 502（服务侧短冷却）
        if _UPSTREAM_FAILED_MARK in msg.lower():
            yield {"_error": err, "_status": 502}
            return
        yield {"_error": err}
        return
    yield {"_inner": inner}


async def collect_chat(account: dict, body: dict, access_token: str,
                       model_meta: dict | None = None) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。含 10605 队列等待重发。"""
    payload = prepare_body(body, body.get("model") or "")
    model = payload.get("model_config", {}).get("key") or "auto"
    session = _build_session(account, access_token)
    path_sig = cosy.path_sig_from(region.CHAT_STREAM_URL)

    content, reasoning = [], []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None

    import asyncio as _asyncio
    attempts = 0
    client = http.get_client()
    while True:
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        body_str = cosy.encode(plain)
        headers = _sign_headers(session, body_str, path_sig, "text/event-stream",
                                model_key=model, model_source=_model_source(payload))
        retry_after = None
        async with client.stream("POST", region.CHAT_STREAM_URL,
                                 content=body_str.encode("utf-8"), headers=headers,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                st, msg = translate_http_failure(resp.status_code, raw)
                raise UpstreamError(st, msg)
            async for _event, data in http.iter_sse(resp):
                line = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                for chunk in _iter_inner_chunks(line):
                    if chunk.get("_queue"):
                        attempts += 1
                        if attempts >= 10:
                            raise UpstreamError(503, chunk["_error"])
                        retry_after = min(max(float(chunk.get("_retry") or 2.0), 0.5), 30.0)
                        break
                    if chunk.get("_error") is not None:
                        raise UpstreamError(int(chunk.get("_status") or 200),
                                            chunk["_error"])
                    inner = chunk.get("_inner")
                    if inner is None:
                        continue
                    if inner.get("usage"):
                        usage = inner["usage"]
                    for choice in inner.get("choices") or []:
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
            if retry_after is None:
                break
        await _asyncio.sleep(retry_after)

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        if not message["content"]:
            message["content"] = None
        finish_reason = "tool_calls"
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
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
# 同步模型清单（供 catalog 同步上下文）
# ---------------------------------------------------------------------------
def fetch_models_sync(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型（同步，供 catalog 用）。异常抛 UpstreamError。"""
    from .client import _parse_models
    session = _build_session(account, access_token)
    try:
        resp = transport.fetch_model_list_raw(session)
    except transport.CosyError as e:
        raise UpstreamError(e.status or 502, e.body or str(e)) from e
    models = _parse_models(resp)
    if not models:
        raise UpstreamError(200, "models api returned empty list")
    return models


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {str(body)[:200]}")
