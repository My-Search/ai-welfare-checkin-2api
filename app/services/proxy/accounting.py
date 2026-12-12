"""反代输出量/速度的估算口径（上游不报 usage 时的兜底）。

纯函数，不碰网络与数据库：流式按 SSE 帧里的正文长度，非流式按响应里的
message/content 文本长度；统一 bytes/4 估 token，只用于成员之间的相对比较。
"""
import json

def _stream_text_chars(item) -> int:
    """流式片段里可用于估算输出量的文本长度（上游未报 usage 时的兜底）。

    SSE 帧形如 ``data: {...}``，只统计 ``choices[].delta`` 的 content /
    reasoning_content / tool_calls.arguments，HTTP 帧与 [DONE] 不计。
    """
    if not isinstance(item, str) or not item.startswith("data: "):
        return 0
    raw = item[6:].strip()
    if not raw or raw == "[DONE]":
        return 0
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return 0
    if not isinstance(data, dict):
        return 0
    total = 0
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        for key in ("content", "reasoning_content"):
            value = delta.get(key)
            if isinstance(value, str):
                total += len(value)
        for call in delta.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                total += len(fn["arguments"])
    return total


def _chunk_content_text(item) -> str:
    """流式片段里可拼给下一个成员的正文文本（仅 ``choices[].delta.content``）。

    与参考实现（ExtractTextContentFromRawData）同口径：只拼正文，不拼
    reasoning（思考文本进上下文会污染续写）与 tool_calls（由下一个成员
    重新生成）。HTTP 帧 / [DONE] / 解析失败的帧返回空串。
    """
    if not isinstance(item, str) or not item.startswith("data: "):
        return ""
    raw = item[6:].strip()
    if not raw or raw == "[DONE]":
        return ""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    parts = []
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str):
            parts.append(delta["content"])
    return "".join(parts)


def _content_text_chars(content) -> int:
    """content 可能是字符串、文本分片数组或 Anthropic 的 block 数组。"""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict):
                for key in ("text", "content"):
                    value = part.get(key)
                    if isinstance(value, str):
                        total += len(value)
        return total
    return 0


def _result_text_chars(result) -> int:
    """非流式响应里可用于估算输出量的文本长度（上游未报 usage 时的兜底）。

    与 ``_stream_text_chars`` 同一口径（bytes/4 估 token），兼容 OpenAI
    ``choices[].message`` 与 Anthropic ``content`` 两种常见形状。只用于成员
    之间的相对比较，不对外展示精确 token 数。
    """
    if not isinstance(result, dict):
        return 0
    total = 0
    choices = result.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message") or choice.get("delta") or {}
            if not isinstance(message, dict):
                continue
            total += _content_text_chars(message.get("content"))
            total += _content_text_chars(message.get("reasoning_content"))
            for call in message.get("tool_calls") or []:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    total += len(fn["arguments"])
    total += _content_text_chars(result.get("content"))
    output_text = result.get("output_text")
    if isinstance(output_text, str):
        total += len(output_text)
    return total


def _out_tokens(usage: dict | None) -> int:
    """从各平台五花八门的 usage 里取输出 token 数；取不到返回 0。

    兼容：OpenAI ``completion_tokens``、Anthropic ``output_tokens``、Trae
    ``token_usage`` 的扁平/嵌套 ``usage`` 信封，以及驼峰写法。
    """
    if not isinstance(usage, dict):
        return 0
    inner = usage.get("usage")
    if isinstance(inner, dict):
        usage = inner
    for key in ("completion_tokens", "output_tokens", "completionTokens",
                "outputTokens"):
        try:
            value = int(usage.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def _speed_tps(tokens: int, elapsed_ms: float) -> float:
    """输出速度（token/s）。

    极短样本（例如本地极快响应、只回一个短句）不能让分母趋近 0，否则
    一次抖动就能算出上万 token/s 把 EWMA 拉飞。这里把计时下限压到
    100ms——只低估不虚高，成员之间仍可横向比较。
    """
    if tokens <= 0:
        return 0.0
    try:
        elapsed = float(elapsed_ms or 0)
    except (TypeError, ValueError):
        elapsed = 0.0
    elapsed = max(elapsed, 100.0)
    return tokens / (elapsed / 1000.0)


def _short(text: str, n: int = 300) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text[:n]

