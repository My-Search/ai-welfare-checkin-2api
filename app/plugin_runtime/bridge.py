"""插件运行时共享桥：凭证/额度/检查结果归一，以及 OpenAI 兼容网关对话转发。

Magpie 插件适配到本系统的这一层契约：
- 凭证是运行时私有结构，本系统只额外存 provider / account 槽位；
- 额度开窗统一归一到 ``credit_parse`` 的结构；
- 签到/领取结果归一成 ``{ok, status, credits}``；
- 对话走本地网关，最终都是 OpenAI SSE。
"""
import json
import re
import time
from dataclasses import dataclass

from ..clients.credit_parse import _base_result, _num, error_result, parse_ts
from ..platforms.base import mask_secret, creds_of
from ..services.proxy import http


class UpstreamError(Exception):
    """插件网关返回错误（状态码 + 可分类正文 + 可展示文案）。

    ``body`` 保留**原始错误帧**（含 ``providerCode`` / ``upstream_code``），
    交给 ``pool.classify`` 按 provider 的业务码判定；``display`` 只放给人
    看的 message，避免把整段 JSON 甩给客户端。两条信息必须分开：宿主把
    所有失败包成 HTTP 200 SSE 错误帧时，若只留 message，果办的
    ``APIG.1009``（套餐/积分不足）就会被当成未知错误或登录失效。
    """

    def __init__(self, status: int, body: str, *, display: str = "",
                 code: str = "", upstream_code: int | None = None):
        self.status = int(status or 502)
        self.body = body
        self.display = display or body
        self.code = code
        self.upstream_code = upstream_code
        super().__init__(self.display)


def parse_error_frame(data: dict, default_status: int = 502) -> tuple[
        int, str, str, str, int | None]:
    """错误帧 → ``(状态码, 原始 JSON, 展示文案, 业务码, 上游数字码)``。

    宿主/插件的错误信封是 ``{"error": {message, status, code,
    upstream_code, credential_scope}}``。``status`` 缺失或不是 4xx/5xx 时
    用 ``default_status``；``providerCode`` 优先于插件自己的 ``code``。
    """
    raw = data if isinstance(data, dict) else {}
    error = raw.get("error")
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        error = {}
    try:
        status = int(error.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if not 400 <= status < 600:
        status = int(default_status or 502)
    message = str(error.get("message") or "插件网关返回业务错误")
    code = str(error.get("providerCode") or error.get("code") or "")
    upstream = error.get("upstream_code")
    try:
        upstream_code = int(upstream) if upstream is not None else None
    except (TypeError, ValueError):
        upstream_code = None
    return status, json.dumps(raw, ensure_ascii=False), message, code, \
        upstream_code


@dataclass(frozen=True)
class RuntimeKeys:
    """运行时私有凭证里的定位字段。"""

    provider: str
    account: str
    uid: str


def plugin_cred(account_or_cred) -> dict:
    return creds_of(account_or_cred)


def plugin_ids(cred, keys: RuntimeKeys) -> tuple[str, str]:
    cred = plugin_cred(cred)
    provider = str(cred.get(keys.provider) or "").strip()
    account = str(cred.get(keys.account) or cred.get(keys.uid) or "").strip()
    return provider, account


def plugin_uid(cred, keys: RuntimeKeys) -> str:
    cred = plugin_cred(cred)
    return str(cred.get(keys.uid) or cred.get(keys.account) or "")


def account_view_masked(cred: dict, keys: RuntimeKeys) -> dict:
    cred = plugin_cred(cred)
    return {
        "token_masked": mask_secret(
            str(cred.get("accessToken") or cred.get(keys.account) or "")),
        keys.provider: str(cred.get(keys.provider) or ""),
        keys.account: str(cred.get(keys.account) or ""),
    }


# ---------------------------------------------------------------------------
# 额度归一
# ---------------------------------------------------------------------------
def _flex_num(value):
    """数字，或带千分位/单位的余额文案（如 ``"6,300 积分"``）→ float。"""
    n = _num(value)
    if n is not None:
        return n
    if isinstance(value, str):
        match = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", value)
        if match:
            return _num(match.group(0).replace(",", ""))
    return None


def _window_remaining(window: dict, *, used_is_percent: bool):
    left = _flex_num(window.get("remaining"))
    if left is None:
        # 预付余额型插件（AutoClaw 等）只给余额，没有总量/已用量：
        # window.balance 就是剩余额度，不能因为没有 capacity 就整行丢掉。
        left = _flex_num(window.get("balance"))
    capacity = _num(window.get("limit") or window.get("total")
                    or window.get("capacity"))
    amount = _num(window.get("amount"))
    if amount is None:
        amount = _num(window.get("used"))
    if left is not None:
        return left, capacity
    if capacity is None:
        return None, None
    if amount is None:
        return None, capacity
    if used_is_percent and 0 <= amount <= 100 and capacity > 100:
        return max(0.0, capacity * (1.0 - amount / 100.0)), capacity
    return max(0.0, capacity - amount), capacity


def normalize_usage(raw, *, used_is_percent: bool) -> dict:
    """插件额度应答 → 统一额度结构。

    ``used_is_percent`` 是运行时契约：Magpie 的窗口 ``used`` 常是百分比，
    按已用单位数返回的插件传 ``False``。两种口径都由这里显式表达，
    不再由各解析器各自实现。
    """
    if not isinstance(raw, dict):
        return error_result("插件额度接口没有返回 JSON")
    if raw.get("error"):
        error = raw["error"]
        if isinstance(error, dict):
            return error_result(str(error.get("message") or error))
        return error_result(str(error))

    windows = raw.get("windows")
    if not isinstance(windows, list):
        windows = raw.get("segments") if isinstance(raw.get("segments"), list) else []

    segments: list[dict] = []
    remaining_sum = 0.0
    capacity_sum = 0.0
    parsed_any = False
    seen: set[str] = set()

    def add(label: str, remaining: float, capacity: float,
            expires: float | None = None) -> None:
        key = f"{label}\0{round(remaining, 2)}\0{round(capacity, 2)}"
        if key in seen:
            return
        seen.add(key)
        segment = {
            "remaining": round(remaining, 2),
            "capacity": round(capacity, 2) if capacity else 0.0,
            "source": label,
        }
        if expires:
            segment["expires_at"] = expires
        segments.append(segment)

    for window in windows:
        if not isinstance(window, dict) or window.get("aside"):
            continue
        remaining, capacity = _window_remaining(
            window, used_is_percent=used_is_percent)
        if remaining is None:
            continue
        window_expires = parse_ts(window.get("resetsAt") or window.get("resetAt")
                                  or window.get("expires_at")
                                  or window.get("expiresAt"))
        parsed_any = True
        remaining_sum += remaining
        if capacity:
            capacity_sum += capacity
        add(str(window.get("name") or window.get("source") or "额度"),
            remaining, capacity or 0.0, window_expires)

    explicit = None
    for key in ("remaining", "balance", "credits", "available"):
        explicit = _flex_num(raw.get(key))
        if explicit is not None:
            break
    explicit_capacity = _num(raw.get("capacity") or raw.get("total")
                             or raw.get("limit"))

    if explicit is not None:
        parsed_any = True
        remaining = explicit
        capacity = capacity_sum or explicit_capacity or 0.0
        if not segments:
            add(str(raw.get("plan") or "额度"), remaining, capacity)
    elif parsed_any:
        remaining = remaining_sum
        capacity = capacity_sum
    elif raw.get("unlimited"):
        return _base_result(unlimited=True, quota_parsed=True, error="",
                            remaining=0.0, capacity=0.0, used=0.0, segments=[])
    else:
        message = str(raw.get("message") or raw.get("msg") or "").strip()
        return error_result(message or "插件没有返回可识别的额度结构")

    used = max(0.0, (capacity or 0.0) - remaining) if capacity else 0.0
    result = _base_result(
        remaining=round(remaining, 2),
        capacity=round(capacity, 2),
        used=round(used, 2),
        unlimited=bool(raw.get("unlimited")),
        segments=segments,
        quota_parsed=True,
        error="",
    )
    plan = raw.get("plan") or raw.get("planLabel")
    if isinstance(plan, str) and plan.strip():
        result["plan"] = plan.strip()[:120]
    expires = parse_ts(raw.get("expiresAt") or raw.get("resetAt"))
    if expires:
        result["membership_expire"] = expires
    return result


# ---------------------------------------------------------------------------
# 签到 / 领取结果
# ---------------------------------------------------------------------------
def normalize_claim(raw) -> dict:
    """插件 ``checkin`` / ``claim`` 结果 → ``{ok, status, credits}``。"""
    if not isinstance(raw, dict):
        return {"ok": bool(raw), "status": str(raw or "完成"), "credits": ""}
    outcome = str(raw.get("outcome") or raw.get("state") or "").lower()
    ok = bool(raw.get("ok")) or bool(raw.get("success")) or outcome in (
        "success", "ok", "claimed", "done", "already")
    if raw.get("error"):
        ok = False
    status = str(raw.get("message") or raw.get("msg") or raw.get("status")
                 or raw.get("error") or outcome or "完成")
    credits = raw.get("credits") or raw.get("credit") or raw.get("reward") \
        or raw.get("amount") or ""
    return {"ok": ok, "status": status[:200], "credits": str(credits)}


# ---------------------------------------------------------------------------
# OpenAI 兼容网关
# ---------------------------------------------------------------------------
def provider_payload(body: dict, provider: str) -> tuple[dict, str]:
    payload = json.loads(json.dumps(body or {}))
    requested = str(payload.get("model") or "")
    # 网关按 <provider>/<model> 解析；平台前缀已由 catalog 剥离
    payload["model"] = f"{provider}/{requested}" if requested else requested
    payload["stream"] = True
    for key in ("_internal", "_route", "_account_id"):
        payload.pop(key, None)
    return payload, requested


def _http_error(raw: str, status: int) -> UpstreamError:
    """宿主非流式错误响应 → 带状态码/业务码的 UpstreamError。"""
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("error"),
                                                   (dict, str)):
        text = (raw or "").strip()[:400] or f"插件网关返回 HTTP {status}"
        data = {"error": {"message": text}}
    frame_status, payload, message, code, upstream = parse_error_frame(
        data, default_status=status)
    return UpstreamError(frame_status, payload, display=message, code=code,
                         upstream_code=upstream)


async def stream_gateway(*, base_url: str, headers: dict, payload: dict,
                         echo_model: str, account: dict):
    client = http.get_client()
    emitted = False
    saw_done = False
    async with client.stream("POST", f"{base_url}/chat/completions",
                             json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise _http_error(raw, resp.status_code)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                saw_done = True
                yield "data: [DONE]\n\n"
                continue
            if not isinstance(data, dict):
                continue
            if data.get("error"):
                status, raw, message, code, upstream = parse_error_frame(data)
                if not emitted:
                    raise UpstreamError(status, raw, display=message, code=code,
                                        upstream_code=upstream)
                account["_stream_error"] = raw[:300]
                yield f"data: {raw}\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content") or delta.get("tool_calls"):
                    emitted = True
            if echo_model:
                data["model"] = echo_model
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_gateway(*, base_url: str, headers: dict, payload: dict,
                          echo_model: str) -> dict:
    client = http.get_client()
    content: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None
    async with client.stream("POST", f"{base_url}/chat/completions",
                             json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise _http_error(raw, resp.status_code)
        async for _event, data in http.iter_sse(resp):
            if data == "[DONE]":
                break
            if not isinstance(data, dict):
                continue
            if data.get("error"):
                status, raw, message, code, upstream = parse_error_frame(data)
                raise UpstreamError(status, raw, display=message, code=code,
                                    upstream_code=upstream)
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
                    slot = tool_calls.setdefault(index, {
                        "index": index, "type": "function",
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
    result = {
        "id": f"plugin-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": echo_model or payload.get("model") or "",
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason}],
    }
    if isinstance(usage, dict):
        result["usage"] = usage
    return result