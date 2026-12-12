"""OpenCode Zen 免费模型 → OpenAI 兼容反代（无账号平台）。

上游匿名（keyless）推理链路 ``POST https://opencode.ai/inference/v1/chat/completions``
是 OpenAI 兼容 SSE，但对**客户端指纹**逐字节校验，缺任一条件直接 403
``FreeTierError``。指纹口径已按 opencode2api（``internal/gateway/upstream.go``、
``internal/identity/request.go``、``internal/httpx/client.go``）的 **2026-10-14**
新版门槛对齐，相较旧版（`opencode/1.18.x` + 随机 26 位 session + bash 四件套 +
``x-opencode-request``）有以下变化：

1. ``User-Agent`` 必须是 ``opencode/<channel>/<version>/<name>`` 形态
   （本侧发 ``opencode/latest/2.0.29/cli``）；旧的
   ``opencode/1.18.18 (…)`` / ``ai-sdk/…runtime/bun/…`` 形态会被 403。
   版本号本身不被校验，上游收紧时只改 ``CLIENT_VERSION`` 即可。
2. 会话头 ``x-opencode-session`` 与 ``x-opencode-session-id`` 必须**同时**携带
   **同一个** OpenCode 规范会话 id：``ses_`` + 12 位降序时间戳 hex（低 12 位落在
   ``0xfc0``–``0xfff``，即倒数第 2 位为 ``c``–``f``）+ 14 位 Base62；随机 hex /
   UUID 一律 403。本模块把对话信号确定性重编码为该布局（见 ``canonical_session``）。
3. **不得**携带 ``x-opencode-request``（2026-10-14 起带即 403）。
4. ``x-opencode-project`` 须为非规范值（官方客户端的 ``global`` 放行）；
   ``prj_*`` 规范 id 被 403。
5. 请求体 ``stream: true``（false 被 403；非流式由本模块强制流式后本地聚合）。
6. ``tools`` 必须带官方核心工具（``shell/edit/glob/grep/read``）**且定义与官方
   客户端逐字节一致**——2026-10-14 起合成 stub 亦被 403，故内嵌
   ``opencode_tools.json`` 真定义：同名工具一律替换为真定义，缺失的核心工具补齐。

所以本模块与其它通道的本质区别是：**不需要任何账号/令牌**（本平台在
``pool.VIRTUAL_ACCOUNTS`` 里是虚拟账号），每次请求自行注入上述指纹；
``access_token`` 参数仅为对齐 ``MODULES`` 统一签名而保留（恒为空）。

``Authorization: Bearer public`` 为匿名凭证，**大小写敏感**（``Bearer PUBLIC`` 401）。
"""
import hashlib
import json
import os
import re
import time
import uuid

from ...services.proxy import http

CHAT_URL = "https://opencode.ai/inference/v1/chat/completions"
MODELS_URL = "https://opencode.ai/zen/v1/models"
# OpenCode 声称的发行版本（对齐 opencode2api httpx.clientVersion）。上游接受一段
# 区间的版本、不校验具体数值，故只在上游开始拒绝旧版时才 bump。
CLIENT_VERSION = "2.0.29"
UA = f"opencode/latest/{CLIENT_VERSION}/cli"

# 免费层要求请求呈 agent 形态：这五件核心工具必须存在，且若客户端已声明同名
# 工具，其定义会被替换为官方真定义（合成 stub 被 403）。
CORE_TOOLS = ["shell", "edit", "glob", "grep", "read"]

_TOOLS_PATH = os.path.join(os.path.dirname(__file__), "opencode_tools.json")
with open(_TOOLS_PATH, "r", encoding="utf-8") as _f:
    OPENCODE_TOOLS = json.load(_f)

# 规范会话：ses_ + 12hex（降序时间戳）+ 14 Base62。
_CANONICAL_RE = re.compile(r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")
_DESC_TIME_RE = re.compile(r"^[0-9a-f]{9}f[c-f][0-9a-f]$")
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _descending_time_part(hash_bytes: bytes) -> str:
    """把 6 个哈希字节渲染成官方 ``Identifier.descending()`` 布局。

    36 位时间戳移到 48 位字的高位，OR 上 counter 1，再按位取反，令低 12 位
    读作 ``ffe``（counter 1 允许的窗口）。
    """
    current = ((hash_bytes[0] << 28 | hash_bytes[1] << 20 | hash_bytes[2] << 12
                | hash_bytes[3] << 4 | hash_bytes[4] >> 4) << 12)
    current |= 1
    inverted = ~current & 0xFFFFFFFFFFFF
    return "%012x" % inverted


def _base62_fixed(data: bytes, width: int) -> str:
    n = int.from_bytes(data, "big")
    out = []
    for _ in range(width):
        n, rem = divmod(n, 62)
        out.append(_BASE62[rem])
    return "".join(reversed(out))


def canonical_session(signal: str) -> str:
    """把对话信号确定性重编码为 OpenCode 规范会话 id。

    已是规范形态（含正确的降序低 12 位）时原样保留，以维持上游 prompt-cache
    亲和；其余（UUID、外来 session、随机 hex、对话文本）哈希后重编码。
    """
    if _CANONICAL_RE.match(signal) and _DESC_TIME_RE.match(signal[4:16]):
        return signal
    digest = hashlib.sha256(b"ses\x00" + signal.encode("utf-8")).digest()
    return "ses_" + _descending_time_part(digest[:6]) + _base62_fixed(digest[6:16], 14)


def new_session() -> str:
    """新会话 id（规范形态）：不提供对话信号时使用。"""
    return canonical_session(uuid.uuid4().hex)


def _conversation_seed(body: dict) -> str:
    """取对话种子（对齐 opencode2api identity.conversationSeed）。

    用第一条 user 消息让多轮会话在历史增长时保持稳定、不同开场彼此分离；
    取不到时为空（由调用方回退为随机 session）。
    """
    messages = body.get("messages")
    if isinstance(messages, list):
        for item in messages:
            if isinstance(item, dict) and item.get("role") == "user":
                content = item.get("content")
                if content not in (None, "", []):
                    return json.dumps(content, ensure_ascii=False,
                                      separators=(",", ":"))
    return ""


def session_for(body: dict) -> str:
    """按请求体推导稳定会话 id（缺对话种子时用随机规范 id）。"""
    return canonical_session(_conversation_seed(body) or uuid.uuid4().hex)


def _tool_name(tool) -> str:
    fn = tool.get("function") if isinstance(tool, dict) else None
    if isinstance(fn, dict) and fn.get("name"):
        return fn["name"]
    return ""


def _genuine_tool(name: str) -> dict | None:
    """按官方定义构造 OpenAI function 工具（未知名字返回 None）。"""
    definition = OPENCODE_TOOLS.get(name)
    if not definition:
        return None
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": definition.get("description", ""),
            "parameters": definition.get("parameters")
            or {"type": "object", "properties": {}},
        },
    }


def _ensure_tools(payload: dict) -> bool:
    """使工具表呈 agent 形态（对齐 opencode2api ensureAnonymousTools）。

    - 同名核心工具的定义一律替换为官方真定义；
    - 缺失的核心工具补齐；客户端自定义/未知工具原样保留；
    返回是否有改动。
    """
    if "tools" not in payload or payload["tools"] is None:
        payload["tools"] = [_genuine_tool(n) for n in CORE_TOOLS]
        return True
    tools = payload["tools"]
    if not isinstance(tools, list):
        return False
    changed = False
    present: set[str] = set()
    for index, tool in enumerate(tools):
        name = _tool_name(tool)
        if not name:
            continue
        present.add(name)
        if name in OPENCODE_TOOLS:
            tools[index] = _genuine_tool(name)
            changed = True
    missing = [n for n in CORE_TOOLS if n not in present]
    if missing:
        tools.extend(_genuine_tool(n) for n in missing)
        changed = True
    if changed:
        payload["tools"] = tools
    return changed


def prepare_body(body: dict) -> dict:
    """改写 OpenAI 请求体以通过免费层校验（不污染调用方）。

    - 强制 ``stream=true``（false 会被 403），并补
      ``stream_options.include_usage`` 让日志拿到 usage；
    - ``tools`` 规整为 agent 形态（见 ``_ensure_tools``）。
    """
    out = json.loads(json.dumps(body))  # 深拷贝，避免污染调用方
    out["stream"] = True
    out["stream_options"] = {"include_usage": True}
    _ensure_tools(out)
    return out


def _headers(session: str) -> dict:
    return {
        "User-Agent": UA,
        "Authorization": "Bearer public",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "x-opencode-client": "cli",
        "x-opencode-session": session,
        "x-opencode-session-id": session,
        "x-session-affinity": session,
        "X-Session-Id": session,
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
    headers = _headers(session_for(body))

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
                    from ...services.proxy import pool as _pool
                    _pool.note_error(account["id"], _pool.classify(200, raw),
                                     platform=account.get("platform", ""),
                                     user_id=account.get("user_id", ""),
                                     model=str(body.get("model") or ""))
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
    headers = _headers(session_for(body))

    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}   # 上游 index → 槽位（见 _merge_tool_call）
    tool_slots = [0]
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
                        _merge_tool_call(tool_calls, tc, tool_open, tool_slots)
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


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    """流式 tool_call 片段聚合（同 index 新 id = 新调用，plugins#930 语义）。

    上游同 ``index`` 带新 id 的片段是另一个调用，不是前一调用的续片——旧逻辑
    按 index 聚合会把两个调用拼成 ``{"a"}{"b"}`` 坏 JSON。槽位与 index 分离，
    ``store`` key 编码 ``index * 10000 + 槽内序``，排序输出时新调用自然跟在
    同 index 的前一个后面。
    """
    idx = int(delta.get("index") or 0)
    slot = open_idx.get(idx)
    if slot is not None:
        cur = store.get(slot)
        did = delta.get("id")
        if cur is not None and isinstance(did, str) and did \
                and isinstance(cur.get("id"), str) and cur["id"] \
                and did != cur["id"]:
            slot = None
    if slot is None:
        seq = slot_count[0]
        slot_count[0] += 1
        slot = idx * 10000 + seq
        open_idx[idx] = slot
        cur = {"index": idx, "id": delta.get("id", ""),
               "type": delta.get("type") or "function",
               "function": {"name": "", "arguments": ""}}
        store[slot] = cur
    else:
        cur = store[slot]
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
