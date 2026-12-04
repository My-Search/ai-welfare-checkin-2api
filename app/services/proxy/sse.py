"""反代 SSE 帧判据（WorkBuddy / AutoClaw 的换行保活分片）。

上游会在相邻正文分片之间插一帧 ``delta.content`` 只含换行符的分片；客户端按
markdown 渲染时一个换行就是一个 ``<br>``，一段正文会被排成一行一个词。判据全部
向「宁可不丢」收：同帧里只要还有 reasoning / tool_calls / function_call，或
顶层带 error / usage / finish_reason，就不能丢。
"""


def _truthy(value) -> bool:
    return bool(value)


def carries_terminal_signal(chunk: dict) -> bool:
    if not isinstance(chunk, dict):
        return False
    if chunk.get("error") not in (None, ""):
        return True
    if chunk.get("usage") is not None:
        return True
    choices = chunk.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        if _truthy(first.get("finish_reason")):
            return True
    return False


def is_newline_keepalive(chunk: dict) -> bool:
    if carries_terminal_signal(chunk):
        return False
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    first = choices[0] if isinstance(choices[0], dict) else {}
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return False
    content = delta.get("content")
    if not isinstance(content, str) or not content \
            or any(ch not in "\r\n" for ch in content):
        return False
    if isinstance(delta.get("reasoning_content"), str) \
            and delta["reasoning_content"]:
        return False
    calls = delta.get("tool_calls")
    if isinstance(calls, list) and calls:
        return False
    if _truthy(delta.get("function_call")):
        return False
    return True