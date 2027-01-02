"""Free Code → OpenAI 兼容反代（本机 relay，Anthropic Messages 协议）。

对齐 qxzs2021/magpie-freecode-relay 的核心行为：

- 每次请求读最新 ``opencode.json``（端口与 relayKey 随桌面端重启轮换），
  请求头模拟 FreeCode 官方桌面引擎（会话 ID 从官方 ``opencode.db`` 只读借用）；
- 每次请求（含重试）带新的 ``x-freecode-account-turn``，每 45 秒向本机 relay
  ``POST /account-turn`` 续期、结束后 ``release``，避免上游 409 engine_cancelled
  或并发名额被占死；
- 免费账号约 2 次模型请求/分钟：429 rate_limit_error 按 ``retry-after`` /
  「Try again in N seconds」等待后自动重试（流式等待期间发 SSE 注释保活）；
- 瞬态网络/5xx 重试；云端拒绝旧会话（403）时换新会话重试一次；
- muse-ember 区域受限/429 时自动降级到 free 并缓存 10 分钟；
- 请求体由 OpenAI Chat Completions 转为 Anthropic Messages，响应/SSE 再转回 OpenAI。
"""
import asyncio
import json
import math
import os
import random
import re
import time
import uuid

import httpx

from app.services.proxy import http as proxy_http

from . import relay, sessions, wire

MAX_TRANSIENT_ATTEMPTS = 3
MAX_RATE_LIMIT_RETRIES = 4
MAX_RATE_LIMIT_WAIT_MS = 90_000
RATE_LIMIT_FALLBACK_MS = 5000
RATE_LIMIT_BUFFER_MS = 1200
RENEW_SECONDS = 45.0
PING_INTERVAL_SECONDS = 10.0
EMBER_UNAVAILABLE_TTL = 600.0
USER_AGENT = "opencode/latest/2.5.1/desktop"
ANTHROPIC_VERSION = "2023-06-01"
TITLE_MARKER = "Create a concise title for an AI coding-assistant session"

_EMBER_STATE = {"unavailable_until": 0.0}
_CONNECT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.WriteError,
)


class UpstreamError(Exception):
    """反代上游失败；``auth_kept=True`` 表示凭证没坏（不按登录失效硬禁用）。"""

    def __init__(self, status: int, body: str = "", *, auth_kept: bool = True,
                 display: str = ""):
        super().__init__(display or body)
        self.status = int(status)
        self.body = str(body or "")
        self.auth_kept = auth_kept
        self.display = display or str(body or "")


def reset_runtime_state() -> None:
    """测试用：清空 muse-ember 降级缓存（会话池见 sessions.reset_sessions）。"""
    _EMBER_STATE["unavailable_until"] = 0.0


def _ember_auto_fallback() -> bool:
    flag = str(os.environ.get("FREECODE_EMBER_FALLBACK", "1")).strip().lower()
    return flag not in ("0", "false", "no", "off")


def _try_json(text):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _parse_error(text: str) -> tuple[str, str, object]:
    """从错误响应体中提取 (code, message, obj)。code 优先取 error.code，其次 error.type。"""
    obj = _try_json(text)
    code = ""
    message = ""
    if isinstance(obj, dict):
        err = obj.get("error")
        inner = err if isinstance(err, dict) else obj
        raw_code = inner.get("code")
        if raw_code is None or raw_code == "":
            raw_code = inner.get("type")
        if (raw_code is None or raw_code == "") and isinstance(err, dict):
            raw_code = err.get("type")
        if raw_code is None or raw_code == "":
            raw_code = obj.get("code")
        code = str(raw_code or "")
        msg = inner.get("message") if isinstance(inner.get("message"), str) else ""
        if not msg and isinstance(err, str):
            msg = err
        if not msg and isinstance(obj.get("message"), str):
            msg = obj["message"]
        message = msg
    return code, message, obj


def _status_for_error_type(etype: str, fallback: int = 502) -> int:
    mapping = {
        "rate_limit_error": 429,
        "authentication_error": 401,
        "permission_error": 403,
        "not_found_error": 404,
        "invalid_request_error": 400,
        "overloaded_error": 503,
        "api_error": 502,
    }
    return mapping.get(str(etype or "").strip(), fallback)


def _looks_error_object(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    if "choices" in obj or "content" in obj:
        return False
    if obj.get("type") == "error":
        return True
    return "error" in obj


def _error_status_from_object(text: str) -> int:
    code, _message, _obj = _parse_error(text)
    return _status_for_error_type(code)


def _display_error(status: int, code: str, message: str, raw: str = "") -> str:
    text = (message or "").strip()
    if code and code not in text:
        text = f"{text} ({code})" if text else code
    if not text:
        text = f"FreeCode relay 返回 HTTP {status}"
    if status == 429 and re.search(r"all runs are busy|concurrency|too many",
                                   f"{message} {code}", re.I):
        text += ("（FreeCode 账号并发已满：最多约 2 路同时推理，超出会直接报错不排队。"
                 "请等 FreeCode 桌面端里正在跑的回合结束，或关闭其它并行会话后再试）")
    return text


def _compute_rate_limit_wait_ms(retry_after_header, message: str) -> int:
    """429 限速重试等待：取 retry-after 与「Try again in N seconds」的较大值并加缓冲。"""
    wait_ms = 0.0
    if retry_after_header is not None and str(retry_after_header).strip() != "":
        try:
            seconds = float(retry_after_header)
        except (TypeError, ValueError):
            seconds = -1.0
        if seconds >= 0:
            wait_ms = seconds * 1000
    match = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?)?",
                      message or "", re.I)
    if match:
        try:
            number = float(match.group(1))
        except ValueError:
            number = 0.0
        unit = (match.group(2) or "s").lower()
        millis = unit == "ms" or unit.startswith("ms") or unit.startswith("milli")
        wait_ms = max(wait_ms, number if millis else number * 1000)
    if not wait_ms > 0:
        wait_ms = RATE_LIMIT_FALLBACK_MS
    return int(math.ceil(wait_ms + RATE_LIMIT_BUFFER_MS))


def _is_utility_payload(payload: dict) -> bool:
    system = payload.get("system")
    if isinstance(system, str):
        return TITLE_MARKER in system
    if isinstance(system, list):
        return TITLE_MARKER in "\n".join(str(b.get("text") or "") for b in system
                                         if isinstance(b, dict))
    return False


def build_upstream_headers(cfg: dict, payload: dict, conversation: dict) -> tuple[dict, str | None]:
    """构造与 FreeCode 官方引擎一致的请求头；返回 (headers, turn)。"""
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "x-api-key": cfg.get("relay_key") or "",
        "authorization": f"Bearer {cfg.get('relay_key') or ''}",
        "anthropic-version": ANTHROPIC_VERSION,
        "user-agent": USER_AGENT,
        "x-freecode-conversation": conversation["session_id"],
        "x-freecode-conversation-created-at": conversation["created_at"],
    }
    if _is_utility_payload(payload):
        headers["x-freecode-utility-model-request"] = "1"
        return headers, None
    headers["x-freecode-engine-session"] = conversation["session_id"]
    # 每次请求（含重试）都必须是新的 v4 UUID：同一个 turn 复用会被 relay 以 409 取消。
    turn = str(uuid.uuid4())
    headers["x-freecode-account-turn"] = turn
    if payload.get("model") == "muse-ember":
        messages = payload.get("messages") or []
        last_user = None
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                last_user = message
                break
        if last_user is None and messages:
            last_user = messages[0]
        content = last_user.get("content") if isinstance(last_user, dict) else []
        raw = json.dumps(content if content is not None else [], ensure_ascii=False,
                         separators=(",", ":"), default=str)
        headers["x-freecode-ember-turn-id"] = "msg_" + relay.stable_hex(
            f"fc-turn:{raw}:{int(time.time() * 1000)}:{sessions.SESSIONS.next_turn()}", 32)
    return headers, turn


class _TurnKeepalive:
    """每 RENEW_SECONDS 向本机 relay 续期 account-turn；结束时 release。"""

    def __init__(self, origin: str, relay_key: str, turn: str):
        self._origin = origin.rstrip("/")
        self._key = relay_key
        self._turn = turn
        self._stopped = False
        self._task: asyncio.Task | None = None

    async def _post(self, action: str) -> int:
        try:
            client = proxy_http.get_client()
            payload = json.dumps({"turn": self._turn, "action": action}).encode("utf-8")
            resp = await client.post(
                f"{self._origin}/account-turn",
                headers={
                    "content-type": "application/json",
                    "x-api-key": self._key,
                    "authorization": f"Bearer {self._key}",
                },
                content=payload,
                timeout=6.0,
            )
            status = resp.status_code
            await resp.aclose()
            return status
        except Exception:  # noqa: BLE001 - 续期/释放失败不能影响主请求
            return 0

    async def _run(self) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(RENEW_SECONDS)
                if self._stopped:
                    return
                status = await self._post("renew")
                if self._stopped or status in (200, 204):
                    continue
                delay = 3.0 + random.random() * 4.0
                await asyncio.sleep(delay)
                if not self._stopped:
                    await self._post("renew")
        except asyncio.CancelledError:
            return

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            await asyncio.wait_for(asyncio.shield(self._post("release")), timeout=4.0)
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


class _Upstream:
    """一次成功转发的结果：保留未消费的流式响应与 turn 保活句柄。"""

    def __init__(self, payload: dict, response: httpx.Response,
                 keepalive: _TurnKeepalive | None, model: str):
        self.payload = payload
        self.response = response
        self.keepalive = keepalive
        self.model = model

    async def aclose(self) -> None:
        try:
            if self.response is not None:
                await self.response.aclose()
        finally:
            if self.keepalive is not None:
                keepalive = self.keepalive
                self.keepalive = None
                await keepalive.stop()


async def _sleep_with_pings(seconds: float):
    """等待期间每 PING_INTERVAL_SECONDS 产出一个保活信号（流式 429 等待时发 SSE 注释）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        remain = deadline - loop.time()
        if remain <= 0:
            return
        await asyncio.sleep(min(remain, PING_INTERVAL_SECONDS))
        if loop.time() < deadline - 0.05:
            yield None


async def _forward(payload: dict, *, wait_pings: bool, holder: dict):
    """把 Anthropic 请求体转发到本机 relay，处理全部重试/轮换/降级规则。

    成功时把 ``_Upstream`` 写入 ``holder["upstream"]`` 后返回；流式限速等待时
    yield ``{"wait": True}`` 供上层发保活帧，否则不 yield 任何值。
    （Python 异步生成器不允许带返回值，故用 holder 传回结果。）
    """
    pool = sessions.SESSIONS
    pool.refresh_native()
    conv_key = pool.key_for_payload(payload)
    current = dict(payload)
    if (current.get("model") == "muse-ember" and _ember_auto_fallback()
            and time.time() < _EMBER_STATE["unavailable_until"]):
        current = {**payload, "model": "free"}

    rotated_for_403 = False
    rate_limit_retries = 0
    auto_start_tried = False
    force_config = False
    auth_retried = False

    while True:
        restart = False
        attempt = 1
        while attempt <= MAX_TRANSIENT_ATTEMPTS:
            cfg = relay.get_reader().read(
                force=force_config or attempt > 1 or rate_limit_retries > 0 or auth_retried)
            force_config = False
            if not cfg.get("ok"):
                if not auto_start_tried and relay.autostart_enabled():
                    auto_start_tried = True
                    try:
                        started = await asyncio.to_thread(relay.ensure_relay)
                    except Exception:  # noqa: BLE001
                        started = False
                    if started:
                        force_config = True
                        continue
                detail = str(cfg.get("error") or "FreeCode 本地 relay 配置不可用")
                body = json.dumps({"type": "error", "error": {
                    "type": "api_error", "message": detail}}, ensure_ascii=False)
                raise UpstreamError(
                    503, body,
                    display=f"未连接 FreeCode：{detail}（请打开并登录 Free Code 桌面端）")

            conversation = pool.get(conv_key)
            headers, turn = build_upstream_headers(cfg, current, conversation)
            url = str(cfg.get("base_url") or "").rstrip("/") + "/messages"
            origin = (str(cfg.get("relay_origin") or "") or relay.strip_v1_suffix(
                str(cfg.get("base_url") or ""))).rstrip("/")
            keepalive = _TurnKeepalive(origin, str(cfg.get("relay_key") or ""), turn) if turn else None
            if keepalive is not None:
                keepalive.start()
            body_bytes = json.dumps(current, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            try:
                client = proxy_http.get_client()
                request = client.build_request(
                    "POST", url, headers=headers, content=body_bytes,
                    timeout=proxy_http.STREAM_TIMEOUT)
                response = await client.send(request, stream=True)
            except httpx.HTTPError as exc:
                if keepalive is not None:
                    await keepalive.stop()
                detail = str(exc) or type(exc).__name__
                if attempt < MAX_TRANSIENT_ATTEMPTS:
                    await asyncio.sleep(0.3 * attempt)
                    attempt += 1
                    force_config = True
                    continue
                if not auto_start_tried and isinstance(exc, _CONNECT_ERRORS):
                    auto_start_tried = True
                    try:
                        started = await asyncio.to_thread(relay.ensure_relay)
                    except Exception:  # noqa: BLE001
                        started = False
                    if started:
                        force_config = True
                        attempt = 1
                        continue
                body = json.dumps({"type": "error", "error": {
                    "type": "api_error", "message": detail}}, ensure_ascii=False)
                raise UpstreamError(
                    504, body, display=f"连接 FreeCode 本地 relay 失败：{detail}") from exc

            status = response.status_code
            if 200 <= status < 300:
                holder["upstream"] = _Upstream(
                    current, response, keepalive, str(current.get("model") or "free"))
                return

            raw = (await response.aread()).decode("utf-8", errors="replace")
            retry_after = response.headers.get("retry-after")
            await response.aclose()
            if keepalive is not None:
                await keepalive.stop()
            code, message, _obj = _parse_error(raw)
            model_now = current.get("model")

            # muse-ember 区域受限 / 429：降级到 free 并缓存 10 分钟
            if (model_now == "muse-ember" and _ember_auto_fallback()
                    and (status == 429
                         or (status == 403 and ("region" in code.lower()
                                                or "model_gateway" in code.lower()
                                                or "region" in message.lower()))
                         or code == "unsupported_model_route")):
                _EMBER_STATE["unavailable_until"] = time.time() + EMBER_UNAVAILABLE_TTL
                current = {**payload, "model": "free"}
                restart = True
                break

            # 云端把失败过的会话记成坏状态：换一个全新会话重试一次
            looks_like_model_gate = bool(re.search(
                r"region|model_gateway|unsupported_model_route",
                f"{code} {message}", re.I))
            if (status == 403 and not rotated_for_403
                    and not _is_utility_payload(current)
                    and model_now != "muse-ember"
                    and not looks_like_model_gate):
                rotated_for_403 = True
                pool.rotate(conv_key)
                restart = True
                break

            if status == 429 and code == "rate_limit_error":
                wait_ms = _compute_rate_limit_wait_ms(retry_after, message)
                if rate_limit_retries < MAX_RATE_LIMIT_RETRIES and wait_ms <= MAX_RATE_LIMIT_WAIT_MS:
                    rate_limit_retries += 1
                    if wait_pings:
                        yield {"wait": True}
                        async for _ in _sleep_with_pings(wait_ms / 1000.0):
                            yield {"wait": True}
                    else:
                        await asyncio.sleep(wait_ms / 1000.0)
                    continue

            transient = (status in (500, 502, 503, 504)
                         or (status == 429 and code == "auth_network_unavailable"))
            if transient and attempt < MAX_TRANSIENT_ATTEMPTS:
                await asyncio.sleep(0.6 * attempt)
                attempt += 1
                continue

            if status == 401 and not auth_retried:
                auth_retried = True
                force_config = True
                continue

            display = _display_error(status, code, message, raw)
            if status == 403 and not pool.has_native():
                display += "（提示：请先在 Free Code 桌面端官方窗口发一条消息，以登记可供借用的原生会话）"
            raise UpstreamError(status, raw, display=display)
        if not restart:
            break
    # 外层循环只有在 restart 才继续；正常路径已在上面 return，这里仅防御空转
    raise UpstreamError(502, "", display="FreeCode 转发失败")


async def _wait_upstream(payload: dict) -> _Upstream:
    holder: dict = {}
    generator = _forward(payload, wait_pings=False, holder=holder)
    try:
        while True:
            try:
                await generator.__anext__()
            except StopAsyncIteration:
                break
    finally:
        await generator.aclose()
    upstream = holder.get("upstream")
    if upstream is None:
        raise UpstreamError(502, "", display="FreeCode 转发失败")
    return upstream


def _sse(chunk: dict) -> str:
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"


def _note_stream_error(account: dict, raw: str, model: str) -> None:
    account["_stream_error"] = raw[:300]
    try:
        from app.services.proxy import pool as proxy_pool
        proxy_pool.note_error(account["id"], proxy_pool.classify(200, raw),
                              platform=account.get("platform", ""),
                              user_id=account.get("user_id", ""), model=model)
    except Exception:  # noqa: BLE001
        pass


async def stream_chat(account: dict, body: dict, access_token: str):
    """OpenAI 流式请求 → FreeCode 本机 relay（Anthropic SSE）→ OpenAI SSE 文本。"""
    requested = str(body.get("model") or "free")
    payload = wire.build_anthropic_payload(body, max_tokens_cap=relay.model_max_tokens(requested))
    holder: dict = {}
    generator = _forward(payload, wait_pings=True, holder=holder)
    upstream: _Upstream | None = None
    try:
        while True:
            try:
                await generator.__anext__()
            except StopAsyncIteration:
                break
            # 限速等待期间的 SSE 注释保活（客户端/网关不会因首字节等待超时）
            yield ": ping\n\n"
        upstream = holder.get("upstream")
        if upstream is None:
            raise UpstreamError(502, "", display="FreeCode 转发失败")

        translator = wire.StreamTranslator(model=requested)
        content_type = str(upstream.response.headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            async for event, data in proxy_http.iter_sse(upstream.response):
                if event == "error" or (isinstance(data, dict) and data.get("type") == "error"):
                    raw = json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) \
                        else str(data or "")
                    code, message, _obj = _parse_error(raw)
                    status = _status_for_error_type(code) if code else 502
                    display = _display_error(status, code, message, raw)
                    if not translator.emitted:
                        raise UpstreamError(status, raw, display=display)
                    _note_stream_error(account, raw, requested)
                    err_frame = {"error": {"message": display,
                                           "type": code or "api_error"}}
                    yield _sse(err_frame)
                    yield "data: [DONE]\n\n"
                    return
                for chunk in translator.feed(event, data):
                    yield _sse(chunk)
                if translator.done:
                    break
            for chunk in translator.finish():
                yield _sse(chunk)
            usage = translator.usage()
            if usage["prompt_tokens"] or usage["completion_tokens"]:
                account["_stream_usage"] = usage
            yield "data: [DONE]\n\n"
        else:
            text = (await upstream.response.aread()).decode("utf-8", errors="replace")
            obj = _try_json(text)
            if _looks_error_object(obj):
                code, message, _parsed = _parse_error(text)
                status = _status_for_error_type(code) if code else 502
                raise UpstreamError(status, text,
                                    display=_display_error(status, code, message, text))
            if not isinstance(obj, dict):
                raise UpstreamError(502, text[:500], display="FreeCode relay 返回了无法解析的响应")
            usage = wire.usage_openai(obj.get("usage"))
            if usage["prompt_tokens"] or usage["completion_tokens"]:
                account["_stream_usage"] = usage
            for chunk in wire.message_to_stream_chunks(obj, fallback_model=upstream.model):
                yield _sse(chunk)
            yield "data: [DONE]\n\n"
    finally:
        if upstream is not None:
            await upstream.aclose()
        try:
            await generator.aclose()
        except Exception:  # noqa: BLE001
            pass


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """OpenAI 非流式请求 → FreeCode 本机 relay → OpenAI chat.completion 结果。"""
    requested = str(body.get("model") or "free")
    payload = wire.build_anthropic_payload(body, max_tokens_cap=relay.model_max_tokens(requested))
    upstream = await _wait_upstream(payload)
    try:
        content_type = str(upstream.response.headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            accumulator = wire.EventAccumulator()
            async for event, data in proxy_http.iter_sse(upstream.response):
                if event == "error" or (isinstance(data, dict) and data.get("type") == "error"):
                    raw = json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) \
                        else str(data or "")
                    code, message, _obj = _parse_error(raw)
                    status = _status_for_error_type(code) if code else 502
                    raise UpstreamError(status, raw,
                                        display=_display_error(status, code, message, raw))
                accumulator.feed(event, data)
                if accumulator.done:
                    break
            message = accumulator.result()
        else:
            text = (await upstream.response.aread()).decode("utf-8", errors="replace")
            obj = _try_json(text)
            if _looks_error_object(obj):
                code, message, _parsed = _parse_error(text)
                status = _status_for_error_type(code) if code else 502
                raise UpstreamError(status, text,
                                    display=_display_error(status, code, message, text))
            if not isinstance(obj, dict):
                raise UpstreamError(502, text[:500], display="FreeCode relay 返回了无法解析的响应")
            message = obj
        return wire.message_to_openai(message, fallback_model=upstream.model)
    finally:
        await upstream.aclose()
