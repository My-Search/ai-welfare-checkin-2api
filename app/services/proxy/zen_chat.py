"""OpenCode Zen 免费模型 → OpenAI 兼容反代（无账号平台）。

上游 ``POST https://opencode.ai/zen/v1/chat/completions`` 本身是 OpenAI 兼容
SSE，但免费层（``*-free`` 模型）有**客户端指纹校验**，缺任一条件直接 403
``FreeTierError``。校验条件（参考 OpenCode-Zen-free-api 的 zen_relay/zen_check
消融实测，2026-09 复测仍有效）：

1. ``User-Agent`` 必须 ``opencode`` 且版本 **≥1.18**（**大小写不敏感**
   ——ablate 实测 ``OpenCode/1.18.13`` 放行；1.17 → 426 而非 403；带
   ``ai-sdk``/``runtime`` 后缀的完整官方 UA 同样放行）；
2. ``x-opencode-session: ses_<12hex><14hex>``（必须 ``ses_`` + 26 位，UUID 格式被拒）；
3. 请求体 ``stream: true``（false 被 403）；
4. 请求体 ``tools`` 必须含 ``bash/glob/grep/read`` 四件套（缺一即 403）。

所以本模块与其它通道的本质区别是：**不需要任何账号/令牌**（本平台在
``pool.VIRTUAL_ACCOUNTS`` 里是虚拟账号），每次请求自行注入上述指纹；
``access_token`` 参数仅为对齐 ``MODULES`` 统一签名而保留（恒为空）。

非流式请求由上游强制成流式后本地聚合（与 codebuddy 同处理）；
``Authorization: Bearer public`` 参考 zen_relay（可省略，带上亦通过）。
"""
import json
import time
import uuid

from . import http

CHAT_URL = "https://opencode.ai/zen/v1/chat/completions"
MODELS_URL = "https://opencode.ai/zen/v1/models"
UA = "opencode/1.18.18 ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14"
# 完整官方 UA（对齐 dsh-opencode-zen 实测 429 更少）；版本必须 ≥1.18，
# 改版本号前先跑 .verify/zen 确认上游未收紧

# 免费层强制要求的四件套（参数名逐个对齐 zen_relay，缺一即 403）
FOUR_TOOLS = [
    {"type": "function", "function": {"name": n, "description": n,
     "parameters": {"type": "object", "properties": {p: {"type": "string"}},
                    "required": [p]}}}
    for n, p in (("bash", "cmd"), ("glob", "pattern"),
                 ("grep", "pattern"), ("read", "path"))
]


def new_session() -> str:
    """``ses_`` + 12hex + 14hex（共 26 位），对齐 OpenCode 客户端格式。"""
    return "ses_" + uuid.uuid4().hex[:12] + uuid.uuid4().hex[:14]


def new_request_id() -> str:
    """``msg_`` + 12hex + 14 大写 hex（参考 zen_relay new_request_id）。"""
    return "msg_" + uuid.uuid4().hex[:12] + uuid.uuid4().hex[:14].upper()


def prepare_body(body: dict) -> dict:
    """改写 OpenAI 请求体以通过免费层校验（不污染调用方）。

    - 强制 ``stream=true``（false 会被 403），并补
      ``stream_options.include_usage`` 让日志拿到 usage；
    - ``tools`` 补齐四件套（只增不删，客户端自己的工具原样保留）。
    """
    out = json.loads(json.dumps(body))  # 深拷贝，避免污染调用方
    out["stream"] = True
    out["stream_options"] = {"include_usage": True}
    tools = out.get("tools")
    if not isinstance(tools, list):
        tools = []
    names = set()
    for t in tools:
        if isinstance(t, dict):
            fn = t.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                names.add(fn["name"])
    for t in FOUR_TOOLS:  # 四件套必须存在，缺一即 403
        if t["function"]["name"] not in names:
            tools.append(t)
    out["tools"] = tools
    return out


def _headers() -> dict:
    return {
        "User-Agent": UA,
        "Authorization": "Bearer public",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "x-opencode-session": new_session(),
        "x-opencode-request": new_request_id(),
        "x-opencode-client": "cli",
        "x-opencode-project": "global",
    }


def _is_error_frame(data: dict) -> bool:
    """无 choices 且带 error / 非零业务码 → 错误帧（FreeTierError 等）。"""
    if data.get("choices") or data.get("usage"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            # 非数字 code 字符串：仅 *Error* 形态当错误帧（如顶层平铺的
            # "FreeTierError"），其余状态串维持保守判断，避免误伤正常帧
            return isinstance(code, str) and "error" in code.lower()
    return False


def _clean_chunk(chunk: dict) -> None:
    """就地清洗上游 chunk：补标准字段、删空 tool_calls。"""
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    chunk.setdefault("created", int(time.time()))
    chunk.setdefault("id", f"chatcmpl-{uuid.uuid4().hex[:24]}")
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("tool_calls"), list) \
                and not delta["tool_calls"]:
            delta.pop("tool_calls")


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    上游可能用 HTTP 200 的 SSE 帧下发业务错误；未输出内容前抛
    ``UpstreamError`` 交上层短冷却重试，已输出内容后注入错误帧 + [DONE]。
    """
    payload = prepare_body(body)
    headers = _headers()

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
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("reasoning_content") \
                        or delta.get("tool_calls"):
                    emitted = True
            if data.get("usage"):
                account["_stream_usage"] = data["usage"]
            _clean_chunk(data)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：上游只出流式，本地聚合为单个 chat.completion。"""
    payload = prepare_body(body)
    headers = _headers()

    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason: str | None = None  # 上游未显式给时保持 None，聚合完再回退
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

    if finish_reason is None:
        # 上游漏给时回退（对齐 zen_relay：finish or ("tool_calls" if tools else "stop")），
        # 否则 agent 客户端拿不到 tool_calls 不触发工具执行；上游显式给的值原样透传
        finish_reason = "tool_calls" if tool_calls else "stop"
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


def fetch_models() -> list[dict]:
    """``GET /zen/v1/models`` 拉取免费模型清单（同步，供 catalog 线程池调用）。

    上游返回全部 70+ 模型（含付费档），但免费层只放行 ``*-free``；
    故只保留 ``*-free``（全被过滤为空时返回空列表，由调用方回退静态表）。
    每次请求带 UA 即可，无需会话头/账号。
    """
    resp = http.get_sync_client().get(MODELS_URL, headers={"User-Agent": UA})
    resp.raise_for_status()
    data = resp.json().get("data") or []
    out = [{"id": m["id"], "name": "", "created": m.get("created")}
           for m in data if isinstance(m, dict) and m.get("id")]
    return [m for m in out if m["id"].endswith("-free")]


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
