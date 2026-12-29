"""DevEco Code → OpenAI 兼容反代（流式首帧探测 + 拒绝/停用映射 + 退出排队）。

对齐 magpie ``packages/deveco``（0.1.9 / DevEco Code 0.3.1-stable）：

- 流式走 ``/sse/codeGenie/maas/v2/chat/completions``（``Accept: text/event-stream``），
  非流式走 ``/no-stream/chat/completions``（``Accept: application/json``），
  请求结束/被拒/取消都调 ``exitSessionQueue`` 退出排队。
- 会话与任务 id 全部是 DevEco 原生 30 位形状（华为对 >32 位回 400）；同一个
  对话开头复用 Session-Id，同一轮用户消息复用 X-DevEco-Task；每会话一个 Chat-Id。
- 华为会把拒绝包在 HTTP 200 JSON 或 SSE 首帧里（``error.code`` 命名状态、
  ``UserSessionLimitExceeded`` → 429）；流式先探首帧直到有 ``choices``/``id`` 的
  正常帧再原样交出，之前探测到的帧一帧不丢。
- 账号被暂停（文案里说明封禁与恢复时间）→ 记录 hold（按 JWT），之后本地直接
  回 403 停用提示、不再请求华为；停用不算登录失效（``classify_extra`` 归
  ``ERR_RESTRICTED``，池按账号风控冷却而不是硬禁用）。
"""
import asyncio
import json
import re
import time
from urllib.parse import quote

from app.services.proxy import http as proxy_http
from . import store
from .protocol import (
    CHAT_PATH,
    CLIENT_VERSION,
    EXIT_QUEUE_PATH,
    MAINLAND_ONLY,
    NO_STREAM_CHAT_PATH,
    STUDIO,
    european_timezone,
    known_model,
    local_timezone,
    opening_of,
    session_of,
    suspension_of,
    suspended_reply,
    suspended_words,
    task_of,
)

PROBE_MAX_CHARS = 64 * 1024
PROBE_WAIT_SECONDS = 10.0
_FRAME_END = re.compile(r"\r?\n\r?\n|\r\r")
_LINE_SPLIT = re.compile(r"\r\n|\n|\r")


class UpstreamError(Exception):
    """反代上游失败；``auth_kept=True`` 表示凭证没坏（不按登录失效硬禁用）。"""

    def __init__(self, status: int, body: str, auth_kept: bool = False,
                 display: str = ""):
        self.status = int(status)
        self.body = str(body or "")
        self.auth_kept = bool(auth_kept)
        self.display = str(display or "")
        super().__init__(f"upstream {self.status}: {self.body[:200]}")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _timezone_name() -> str:
    return local_timezone()


def _try_json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def is_rate_limit(body) -> bool:
    """华为对新会话频率的限制（即使 HTTP/code 是 403，也要映射成 429）。"""
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    return ((isinstance(err, dict)
             and err.get("type") == "UserSessionLimitExceeded")
            or body.get("type") == "UserSessionLimitExceeded")


def refusal_status(body) -> int:
    """从 200 JSON 业务体读出拒绝状态：限流 429，否则 ``error.code`` 4xx/5xx。"""
    if is_rate_limit(body):
        return 429
    if not isinstance(body, dict):
        return 0
    err = body.get("error")
    raw = err.get("code") if isinstance(err, dict) else None
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        code = float(raw)
    except (TypeError, ValueError):
        return 0
    if not code.is_integer() or code < 400 or code > 599:
        return 0
    return int(code)


def suspended_in(body) -> bool:
    """200 JSON 业务体是否在说停用（带 ``choices`` 的正常回答永不当停用）。"""
    if not isinstance(body, dict) or not body or "choices" in body:
        return False
    return suspension_of(json.dumps(body, ensure_ascii=False)) is not None


def _display_text(text: str) -> str:
    body = _try_json(text)
    if isinstance(body, dict):
        err = body.get("error")
        candidates = (
            err.get("message") if isinstance(err, dict) else None,
            err if isinstance(err, str) else None,
            body.get("message"),
            body.get("msg"),
            body.get("errorMsg"),
        )
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return str(text or "").strip()


def _content_type(resp) -> str:
    headers = getattr(resp, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == "content-type":
            return str(value or "")
    return ""


async def _read_text(resp) -> str:
    data = await resp.aread()
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data or "")


def _refresh_of(account: dict) -> str:
    """账号的 refreshToken（华为 JWT）：反代 hold 的键与 opening 的账号种子。"""
    cred = account.get("_cred") if isinstance(account, dict) else None
    if not isinstance(cred, dict) or not cred.get("refreshToken"):
        raw = account.get("credentials") if isinstance(account, dict) else None
        if isinstance(raw, str):
            parsed = _try_json(raw or "{}")
            cred = parsed if isinstance(parsed, dict) else {}
        elif isinstance(raw, dict):
            cred = raw
    return str((cred or {}).get("refreshToken") or "").strip()


def _suspended_error(hold: dict) -> UpstreamError:
    return UpstreamError(
        403,
        json.dumps(suspended_reply(hold), ensure_ascii=False),
        auth_kept=True,
        display=suspended_words(hold),
    )


def _mainland_error() -> UpstreamError:
    return UpstreamError(
        451, json.dumps({"error": MAINLAND_ONLY}, ensure_ascii=False),
        auth_kept=True, display=MAINLAND_ONLY)


def _signin_required() -> UpstreamError:
    msg = "请先使用华为账号登录 DevEco Code 的模型。"
    return UpstreamError(
        401, json.dumps({"error": msg}, ensure_ascii=False),
        auth_kept=False, display=msg)


def _raise_non_ok(jwt: str, status: int, text: str, content_type: str,
                  now: float) -> None:
    """HTTP 非 2xx：403 命中限流映射 429；命中停用则记录 hold 并回停用提示。"""
    effective = status
    if status == 403 and "application/json" in content_type.lower():
        body = _try_json(text)
        if isinstance(body, dict) and is_rate_limit(body):
            effective = 429
    hold = suspension_of(text, now)
    if hold:
        store.add_hold(jwt, hold)
        raise _suspended_error(hold)
    raise UpstreamError(effective, text, auth_kept=True,
                        display=_display_text(text))


def _raise_200_refusal(jwt: str, text: str, body, now: float) -> None:
    """HTTP 200 JSON 业务体的拒绝/停用映射；正常回答直接返回。"""
    status = refusal_status(body)
    if not status and suspended_in(body):
        status = 403
    if not status:
        return
    hold = suspension_of(text, now)
    if not hold and suspended_in(body):
        hold = suspension_of(json.dumps(body, ensure_ascii=False), now)
    if hold:
        store.add_hold(jwt, hold)
        raise _suspended_error(hold)
    raise UpstreamError(status, text, auth_kept=True,
                        display=_display_text(text))


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
def _prepare_request(body: dict, token: str, refresh: str,
                     stream: bool) -> dict:
    out = dict(body) if isinstance(body, dict) else {}
    model = out.get("model") if isinstance(out.get("model"), str) else ""
    row = known_model(model)
    if isinstance(row, dict) and row.get("reasoning"):
        if out.get("thinking") is None:
            out["thinking"] = {"type": "enabled"}
        if "reasoning_effort" not in out:
            effort = (row.get("options") or {}).get("reasoningEffort")
            if effort:
                out["reasoning_effort"] = effort
    messages = out.get("messages")
    caller = opening_of(messages, refresh)
    session = session_of(caller)
    chat_id = store.chat_id_for(session)
    task = task_of(session, messages)
    out["stream"] = bool(stream)
    url = f"{STUDIO}{CHAT_PATH if stream else NO_STREAM_CHAT_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "lang": "en",
        "Chat-Id": chat_id,
        "Session-Id": session,
        "x-deveco-session": session,
        "x-deveco-task": task,
        "x-deveco-client": f"deveco-code@{CLIENT_VERSION}",
        "User-Agent": f"deveco/{CLIENT_VERSION}",
        "X-DevEco-Improvement-Enabled": "false",
        "Content-Type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
    }
    payload = json.dumps(out, ensure_ascii=False).encode("utf-8")
    exit_url = f"{STUDIO}{EXIT_QUEUE_PATH}?modelId={quote(model, safe='')}"
    exit_headers = {
        "Content-Type": "application/json",
        "Session-Id": session,
        "x-deveco-session": session,
        "x-deveco-task": task,
        "Chat-Id": chat_id,
        "Authorization": f"Bearer {token}",
    }
    return {
        "model": model,
        "url": url,
        "headers": headers,
        "payload": payload,
        "exit_url": exit_url,
        "exit_headers": exit_headers,
    }


async def _exit_queue(client, token: str, prepared: dict) -> None:
    """离开会话排队（短超时、吞掉所有异常，不阻断主流程）。"""
    try:
        await client.post(prepared["exit_url"], headers=prepared["exit_headers"],
                           timeout=5)
    except BaseException:  # noqa: BLE001 - 含取消：退出排队永远不能炸主流程
        pass


def _precheck(account: dict, token: str) -> tuple[str, float]:
    """发送前检查：欧洲时区 451 → 停用 hold 403 → 缺 token 401。"""
    now = time.time()
    if european_timezone(_timezone_name()):
        raise _mainland_error()
    refresh = _refresh_of(account)
    hold = store.get_hold(refresh, now)
    if hold:
        raise _suspended_error(hold)
    if not token:
        raise _signin_required()
    return refresh, now


# ---------------------------------------------------------------------------
# SSE 解析
# ---------------------------------------------------------------------------
def _data_payloads(frame: str) -> list[str]:
    """SSE 帧里的 data 负载（不含 ``[DONE]`` 与空串）。"""
    out = []
    for line in _LINE_SPLIT.split(frame):
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload and payload != "[DONE]":
            out.append(payload)
    return out


def _frame_refusal(frame: str):
    """首帧拒绝：返回 ``(status, body, payload_text)`` 或 None。"""
    for payload in _data_payloads(frame):
        if not payload.startswith("{"):
            continue
        body = _try_json(payload)
        if not isinstance(body, dict):
            continue
        status = refusal_status(body) or (403 if suspended_in(body) else 0)
        if status:
            return status, body, payload
    return None


def _frame_answers(frame: str) -> bool:
    """正常回答帧：带 ``choices`` 数组或字符串 ``id``。"""
    for payload in _data_payloads(frame):
        if not payload.startswith("{"):
            continue
        body = _try_json(payload)
        if isinstance(body, dict) and (
                isinstance(body.get("choices"), list)
                or isinstance(body.get("id"), str)):
            return True
    return False


def _raise_frame_refusal(jwt: str, status: int, body: dict, payload: str,
                         now: float) -> None:
    hold = suspension_of(payload, now)
    if not hold:
        hold = suspension_of(json.dumps(body, ensure_ascii=False), now)
    if hold:
        store.add_hold(jwt, hold)
        raise _suspended_error(hold)
    raise UpstreamError(status, payload, auth_kept=True,
                        display=_display_text(payload))


def _format_frame(frame: str) -> str | None:
    raw = frame.strip("\r\n")
    if not raw:
        return None
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    return normalized + "\n\n"


async def _pump_text(resp, queue: asyncio.Queue) -> None:
    """后台把上游响应文本块送进队列，让探测超时不会取消底层读取。"""
    try:
        async for chunk in resp.aiter_text():
            if chunk:
                await queue.put(("text", chunk))
        await queue.put(("eof", None))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 交给消费端转 UpstreamError
        try:
            await queue.put(("error", exc))
        except Exception:
            pass


def _note_usage(account: dict, frame: str) -> None:
    for payload in _data_payloads(frame):
        if not payload.startswith("{"):
            continue
        body = _try_json(payload)
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            account["_stream_usage"] = body["usage"]


# ---------------------------------------------------------------------------
# 流式 / 非流式
# ---------------------------------------------------------------------------
async def stream_chat(account: dict, body: dict, access_token: str):
    """流式代理：首帧探测拒绝，正常帧按原顺序交出（含已探测帧）。"""
    refresh, now = _precheck(account, access_token)
    prepared = _prepare_request(body, access_token, refresh, stream=True)
    client = proxy_http.get_client()
    async with client.stream("POST", prepared["url"],
                             content=prepared["payload"],
                             headers=prepared["headers"],
                             timeout=proxy_http.STREAM_TIMEOUT) as resp:
        pump = None
        try:
            status = int(resp.status_code)
            content_type = _content_type(resp)
            if status < 200 or status >= 300:
                text = await _read_text(resp)
                _raise_non_ok(refresh, status, text, content_type, now)
            if "application/json" in content_type.lower():
                text = await _read_text(resp)
                parsed = _try_json(text)
                if not isinstance(parsed, dict):
                    raise UpstreamError(
                        502, text[:500] or "DevEco Code 返回了无法解析的响应",
                        auth_kept=True, display="DevEco Code 返回了无法解析的响应")
                _raise_200_refusal(refresh, text, parsed, now)
                # 流式调用却收到 JSON 正常应答：包成单个 SSE 帧，保持接口一致
                if isinstance(parsed.get("usage"), dict):
                    account["_stream_usage"] = parsed["usage"]
                yield "data: " + json.dumps(parsed, ensure_ascii=False) + "\n\n"
                yield "data: [DONE]\n\n"
                return

            queue: asyncio.Queue = asyncio.Queue(maxsize=64)
            pump = asyncio.create_task(_pump_text(resp, queue))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + PROBE_WAIT_SECONDS
            buf = ""
            buffered: list[str] = []
            eof = False
            probed = False

            # ---- 探测首帧：直到回答帧 / 64KiB / 10s / EOF ----
            while not probed:
                while True:
                    match = _FRAME_END.search(buf)
                    if not match:
                        break
                    frame = buf[:match.start()]
                    buf = buf[match.end():]
                    buffered.append(frame)
                    refused = _frame_refusal(frame)
                    if refused is not None:
                        _raise_frame_refusal(refresh, refused[0], refused[1],
                                             refused[2], now)
                    if _frame_answers(frame):
                        probed = True
                        break
                if probed:
                    break
                if len(buf) > PROBE_MAX_CHARS:
                    probed = True
                    break
                if eof:
                    if buf:
                        buffered.append(buf)
                        buf = ""
                    probed = True
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    probed = True
                    break
                try:
                    kind, value = await asyncio.wait_for(queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    probed = True
                    break
                if kind == "text":
                    buf += value
                elif kind == "eof":
                    eof = True
                elif kind == "error":
                    raise UpstreamError(
                        502, f"读取上游流失败：{value}", auth_kept=True,
                        display=f"读取上游流失败：{value}")

            emitted_any = False
            saw_done = False

            def _emit(frame: str) -> str | None:
                nonlocal saw_done
                chunk = _format_frame(frame)
                if chunk is None:
                    return None
                for line in chunk.split("\n"):
                    if line.startswith("data:") and line[5:].strip() == "[DONE]":
                        saw_done = True
                _note_usage(account, chunk)
                return chunk

            for frame in buffered:
                chunk = _emit(frame)
                if chunk is not None:
                    emitted_any = True
                    yield chunk

            # ---- 正常透传剩余帧 ----
            while True:
                while True:
                    match = _FRAME_END.search(buf)
                    if not match:
                        break
                    frame = buf[:match.start()]
                    buf = buf[match.end():]
                    chunk = _emit(frame)
                    if chunk is not None:
                        emitted_any = True
                        yield chunk
                if eof:
                    if buf:
                        chunk = _emit(buf)
                        buf = ""
                        if chunk is not None:
                            emitted_any = True
                            yield chunk
                    break
                kind, value = await queue.get()
                if kind == "text":
                    buf += value
                elif kind == "eof":
                    eof = True
                elif kind == "error":
                    raise UpstreamError(
                        502, f"读取上游流失败：{value}", auth_kept=True,
                        display=f"读取上游流失败：{value}")

            if emitted_any and not saw_done:
                yield "data: [DONE]\n\n"
        finally:
            if pump is not None:
                if not pump.done():
                    pump.cancel()
                try:
                    await pump
                except BaseException:  # noqa: BLE001 - 清理阶段不抛
                    pass
            await _exit_queue(client, access_token, prepared)


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式代理：走 ``/no-stream/chat/completions`` 返回 JSON。"""
    refresh, now = _precheck(account, access_token)
    prepared = _prepare_request(body, access_token, refresh, stream=False)
    client = proxy_http.get_client()
    async with client.stream("POST", prepared["url"],
                             content=prepared["payload"],
                             headers=prepared["headers"],
                             timeout=proxy_http.STREAM_TIMEOUT) as resp:
        try:
            status = int(resp.status_code)
            content_type = _content_type(resp)
            text = await _read_text(resp)
            if status < 200 or status >= 300:
                _raise_non_ok(refresh, status, text, content_type, now)
            parsed = _try_json(text)
            if not isinstance(parsed, dict):
                raise UpstreamError(
                    502, text[:500] or "DevEco Code 返回了无法解析的响应",
                    auth_kept=True, display="DevEco Code 返回了无法解析的响应")
            _raise_200_refusal(refresh, text, parsed, now)
            return parsed
        finally:
            await _exit_queue(client, access_token, prepared)