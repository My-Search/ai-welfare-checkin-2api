"""百度搭子（DuMate）→ OpenAI 兼容反代。

上游网关 ``https://dumate-svc.baidu.com/gateway/apis/v1/chat/completions``
本身就是 **OpenAI 兼容**协议，所以这里不做协议翻译，只做三件事：

1. **凭据换手**：反代拿到的是 gateway token（由 ``DuMateClient`` 用 Cookie
   换好并落库），直接 ``Authorization: Bearer <token>``；
2. **模型名回写**：上游是「智能路由」，响应里 ``model`` 恒为 ``model-text``，
   客户端看不到自己请求的名字——按本项目其它平台的惯例回写成客户端请求的
   模型名（``echo_model``）；
3. **错误分类**：积分耗尽（402/403/429 + 额度文案）统一翻 429，让账号池换号；
   登录失效（401）原样抛，由池标记。

参考：magpie-dumate 0.3.0（``answer`` / ``loader.fetch`` 口径）。
"""
import json

from ...services.proxy import http
from . import constants as C


class UpstreamError(Exception):
    """上游失败：``status`` 供池分类（401 判登录失效、429 判额度耗尽）。"""

    def __init__(self, status: int, body: str):
        self.status = int(status or 502)
        self.body = body
        super().__init__(body)


#: 额度耗尽文案（网关拒答）
QUOTA_REFUSAL_WORDS = ("积分", "额度", "余额", "不足", "用完", "quota", "credit",
                        "balance", "insufficient", "exhaust", "limit")


def chat_url() -> str:
    """网关聊天端点。"""
    return f"{C.GATEWAY_BASE}/chat/completions"


def _headers(access_token: str) -> dict:
    """上游聊天请求头。"""
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {access_token}",
        "User-Agent": C.UA,
    }


def _error_text(status: int, raw: str) -> str:
    """上游错误体 → 一句人话。"""
    text = (raw or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:400] or f"上游返回 HTTP {status}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            said = err.get("message") or err.get("type")
            if said:
                return str(said)[:400]
        if isinstance(err, str) and err:
            return err[:400]
        for key in ("message", "msg", "status_msg"):
            if isinstance(data.get(key), str) and data[key]:
                return str(data[key])[:400]
    return text[:400] or f"上游返回 HTTP {status}"


def _quota_refusal(status: int, raw: str) -> bool:
    """402/403/429 且文案指向额度耗尽 → 统一 429（池换号）。"""
    if status not in (402, 403, 429):
        return False
    if status == 429:
        return True
    low = (raw or "").lower()
    return any(word in (raw or "") or word.lower() in low
               for word in QUOTA_REFUSAL_WORDS)


def _raise_for_status(status: int, raw: str) -> None:
    """非 2xx → UpstreamError（额度类归一 429）。"""
    message = _error_text(status, raw)
    if _quota_refusal(status, raw):
        raise UpstreamError(429, json.dumps(
            {"type": "error",
             "error": {"type": "rate_limit_error",
                       "message": f"usage limit reached: {message}"}},
            ensure_ascii=False))
    raise UpstreamError(status, message)


def prepare_chat_body(body: dict) -> dict:
    """入站 OpenAI body → 上游 body（网关兼容 OpenAI，仅做必要清洗）。"""
    payload = json.loads(json.dumps(body or {}))
    # 上游是智能路由：模型名为空时用默认路由别名
    if not str(payload.get("model") or "").strip():
        payload["model"] = C.DEFAULT_MODEL
    # 网关只认 OpenAI 标准字段；去掉本项目内部标记
    for key in ("_internal", "_route", "_account_id"):
        payload.pop(key, None)
    return payload


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式：yield OpenAI SSE 文本（含结尾 ``[DONE]``）。"""
    if not access_token:
        raise UpstreamError(401, "百度搭子账号缺少 gateway token，请重新登录")
    payload = prepare_chat_body(body)
    echo_model = str(body.get("model") or payload.get("model") or "")
    client = http.get_client()
    emitted = False
    saw_done = False
    async with client.stream("POST", chat_url(), json=payload,
                             headers=_headers(access_token),
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            _raise_for_status(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                yield "data: [DONE]\n\n"
                continue
            if not isinstance(data, dict):
                continue
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("tool_calls"):
                    emitted = True
            # 回写客户端请求的模型名（上游恒回 model-text）
            if echo_model:
                data["model"] = echo_model
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。"""
    if not access_token:
        raise UpstreamError(401, "百度搭子账号缺少 gateway token，请重新登录")
    payload = prepare_chat_body(body)
    payload["stream"] = True
    echo_model = str(body.get("model") or payload.get("model") or "")
    client = http.get_client()
    content: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    async with client.stream("POST", chat_url(), json=payload,
                             headers=_headers(access_token),
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            _raise_for_status(resp.status_code, raw)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                break
            if not isinstance(data, dict):
                continue
            if data.get("usage"):
                usage = data["usage"]
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if isinstance(text, str):
                    content.append(text)
                for call in delta.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    index = int(call.get("index") or 0)
                    slot = tool_calls.setdefault(index, {"index": index, "type": "function",
                                                       "function": {"name": "", "arguments": ""}})
                    func = call.get("function") or {}
                    if func.get("name"):
                        slot["function"]["name"] = func["name"]
                    if func.get("arguments"):
                        slot["function"]["arguments"] += func["arguments"]
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
    message: dict = {"role": "assistant", "content": "".join(content)}
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result = {"id": "chatcmpl-dumate", "object": "chat.completion",
              "created": 0, "model": echo_model or payload.get("model") or C.DEFAULT_MODEL,
              "choices": [{"index": 0, "message": message,
                           "finish_reason": finish_reason}]}
    if usage:
        result["usage"] = usage
    return result


def fetch_models_sync(account: dict, token: str) -> list[dict]:
    """模型清单：复用客户端逻辑（有 token 先拉上游 /models，失败回退内置表）。

    只需要 token（网关 /models 是 Bearer 鉴权，Cookie 用不上）；account 里的
    Cookie 解析失败也不影响——缺 Cookie 时 client 仍可用 token 拉清单。
    """
    from .client import DuMateClient
    credentials: dict = {"gatewayToken": token}
    try:
        cred = json.loads((account or {}).get("credentials") or "{}")
        if isinstance(cred, dict) and cred.get("cookie"):
            credentials["cookie"] = cred["cookie"]
    except (ValueError, TypeError):
        pass
    return DuMateClient(credentials).fetch_models()
