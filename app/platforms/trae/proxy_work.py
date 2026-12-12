"""Trae Work 通道 → OpenAI 兼容反代（消耗 work_credits）。

与 ``trae_solo``（SOLO 免费通道，消耗 ide_credits/通用积分）平行的一条 Trae
通道。上游 ``POST https://api5-normal.mchost.guru/api/agent/v3/create_agent_task``
是 Trae Work 任务的原生协议（Go ``ideagent.CreateAgentTaskRequest``），计费主体
为 **work_credits**；SOLO 通道（``llm_utils_chat``）计费主体为 ide_credits。
两个通道模型表相同，额度池相互独立——本模块让 work 积分也能像通用积分一样
被反代透明消耗（通用积分不足时自动切换到此通道，见 ``service.py``）。

要点（对齐 trae2api internal/upstream/work_client.go 与 docs/work-*.md）：

- **请求改写**：``create_agent_task`` 只接受单条用户输入 ``user_input.query``
  （JSON 文本切片数组），不做多轮 messages 透传——本服务把完整对话拍平成
  一段文本（与上游 Work 客户端行为一致），``model_name`` 追加内部后缀
  ``__dev``（上游配置名要求），``config_name`` 用裸模型名。请求体必须带账号
  维度字段 ``user_id`` / ``device_id``（缺任一上游报 4001
  ``binding: expr_path=user_id, cause=missing required parameter``）。
  关键：必须带 ``agent_version="v3"``——服务端按它选择 prompt 模板渲染
  路径，v1/v2 报 summary config / user input prompt template 错误，
  v3 跳过模板校验、直接把 Work 模型（DeepSeek-V4-Flash-Official）接入编排。
- **Header 矩阵**：Work 专属 AppID ``931506`` + IDE 版本 ``0.1.63`` +
  设备指纹（``X-Device-Id`` / ``X-Machine-Id``），JWT 鉴权无需额外签名。
- **响应转换**：下行 SSE 事件 ``plan_item`` / ``output`` / ``token_usage`` /
  ``done`` / ``error``；其中 ``output`` 的文本是**累计式**（每次给全量前缀），
  转 OpenAI 增量时必须按前缀去重（trae2api ``handleDelta`` 同款逻辑）。
- **流内业务错误**（``event: error``）：未输出任何内容前抛 ``UpstreamError``
  交给上层换号/冷却；已输出内容后注入错误事件 + ``[DONE]`` 收尾并冷却该账号。

参考：trae2api internal/upstream/work_client.go、docs/work-wire-protocol-spec.md、
docs/work-crypto-algorithm.md。
"""
import json
import time
import uuid

from ..base import user_id_from_jwt
from .device import derive_device
from ...services.proxy import http

# Work 专属端点（与 SOLO 的 trae-api-cn 不同）
WORK_BASE = "https://api5-normal.mchost.guru"
CHAT_URL = f"{WORK_BASE}/api/agent/v3/create_agent_task"

# Work 客户端标识。create_agent_task 实测（2026-09）：「931506」是 Work 专属
# AppID 但仅对 SOLO Coder 类 edit agent 有效；通用 Work 对话 agent
# （solo_work_lite）要求 chat 通道 AppID + X-App-Version=default，否则报
# config item is empty / param is invalid。故此处沿用 chat AppID。
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
APP_VERSION = "default"
IDE_VERSION = "0.1.63"
IDE_VERSION_CODE = "20260901"
AGENT_TYPE = "solo_work_lite"
# agent_version 决定服务端用哪套 prompt 模板渲染：v1/v2 报 summary config /
# user input prompt template 错误，v3 是跳过模板校验、直接路由到 Work 模型的版本。
AGENT_VERSION = "v3"
DEFAULT_MODEL = "DeepSeek-V4-Flash-Official"
UA = f"Trae/{IDE_VERSION}"

# 对话拍平为单条输入时的角色前缀（保持上下文可读性）
_ROLE_LABELS = {"system": "System", "user": "User", "assistant": "Assistant", "tool": "Tool"}


# ---------------------------------------------------------------------------
# 请求改写：OpenAI → create_agent_task
# ---------------------------------------------------------------------------
def _flatten(content) -> str:
    """把 OpenAI content（字符串/多模态数组）拍平为纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _transcript(messages: list) -> str:
    """把 messages 拍平为单段文本（create_agent_task 只接受单条用户输入）。"""
    lines = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        text = _flatten(msg.get("content"))
        if not text.strip():
            continue
        lines.append(f"{_ROLE_LABELS.get(role, role)}: {text.strip()}")
    return "\n\n".join(lines) or "你好"


def _normalize_model(model: str) -> str:
    """请求模型 → Work 通道可用的模型名。

    - 空值 / ``auto`` → Work 默认模型；
    - 去掉内部后缀（``__dev`` 等）；
    - 非 Work 专属模型（如 ``glm-5.2``）替换为 Work 默认模型：work 通道只跑
      官方 Work 模型，通用积分耗尽降级过来时对外仍表现为"同一请求成功"。
    """
    name = str(model or "").strip()
    if not name or name.lower() == "auto":
        return DEFAULT_MODEL
    if "__" in name:
        name = name.split("__", 1)[0]
    lower = name.lower()
    if "work" in lower or "Flash-Official" in name:
        return name
    return DEFAULT_MODEL


def prepare_body(body: dict, uid: str = "", device_id: str = "",
                 cred: dict | None = None) -> dict:
    """OpenAI 请求体 → create_agent_task 原生请求体。

    ``uid`` / ``device_id`` 为**账号维度**身份字段（对齐 trae2api
    ``BuildNativeTaskPayload``）：上游 Go 服务端
    （``ideagent.CreateAgentTaskRequest``）按结构体绑定强制校验，缺任一报 4001
    （``binding: expr_path=user_id, cause=missing required parameter``）。
    设备号取自账号凭证指纹（``_device``），与请求头同源。
    """
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    model = _normalize_model(str(body.get("model") or ""))
    prompt = _transcript(messages)

    query = json.dumps([{"type": "text", "data": {"content": prompt}}],
                       ensure_ascii=False)
    dev = _device(str(uid or ""), cred)
    return {
        "conversation_id": str(uuid.uuid4()),
        "session_id": str(uuid.uuid4()),
        "user_id": str(uid or ""),
        "device_id": str(device_id or "") or dev["device_id"],
        "agent_type": AGENT_TYPE,
        "agent_version": AGENT_VERSION,
        # 上游按 model_name 路由，配置名要求带 __dev 内部后缀
        "model_name": model + "__dev",
        "config_name": model,
        "ide_version": IDE_VERSION,
        "version_code": int(IDE_VERSION_CODE),
        "mode_type": 1,
        "plugin_channel": "stable",
        "history_id_list": [],
        "user_input": {
            "id": str(uuid.uuid4()),
            "query": query,
            "messages": [{"role": "user", "content": prompt}],
        },
    }


def _device(uid: str, cred: dict | None) -> dict:
    """账号设备指纹：凭证已有则复用，否则按 uid 派生（与头矩阵同源）。"""
    dev = derive_device(uid or "trae")
    if isinstance(cred, dict):
        fp = cred.get("deviceFingerprint")
        if isinstance(fp, dict) and fp.get("device_id"):
            dev = {"device_id": fp.get("device_id") or dev["device_id"],
                   "machine_id": fp.get("machine_id") or dev["machine_id"]}
    return dev


def build_headers(access_token: str, uid: str = "", cred: dict | None = None,
                  stream: bool = True) -> dict:
    """构造 Work 通道请求头矩阵（设备指纹复用账号凭证，缺省随机派生）。"""
    dev = _device(uid, cred)
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json" if stream else "application/json",
        "User-Agent": UA,
        "Authorization": f"Cloud-IDE-JWT {access_token}",
        "X-Cloudide-Token": access_token,
        "X-Ide-Token": access_token,
        "X-App-Id": APP_ID,
        "X-App-Version": APP_VERSION,
        "X-Ide-Version": IDE_VERSION,
        "X-Ide-Version-Code": IDE_VERSION_CODE,
        "X-App-Version-Code": IDE_VERSION_CODE,
        "X-Version-Code": IDE_VERSION_CODE,
        "X-Device-Type": "macos",
        "X-Device-Platform": "darwin",
        "X-OS": "darwin",
        "X-System": "darwin",
        "X-Device-Id": dev["device_id"],
        "X-Machine-Id": dev["machine_id"],
        "Request-Traffic-Type": "prod",
        **({"X-Uid": str(uid)} if uid else {}),
    }


# ---------------------------------------------------------------------------
# 响应转换：Work SSE → OpenAI
# ---------------------------------------------------------------------------
async def _post_stream(account: dict, body: dict, access_token: str):
    """发起 Work 流式请求并返回 (client, 响应上下文管理器)。

    上游可能先回 HTTP 非 2xx（网关鉴权/限流），由调用方读取错误体。
    """
    uid = str(account.get("uid") or "") or user_id_from_jwt(access_token)
    cred = account.get("_cred")
    payload = prepare_body(body, uid=uid, cred=cred)
    headers = build_headers(access_token, uid, cred)
    client = http.get_client()
    return payload, client, client.stream("POST", CHAT_URL, json=payload,
                                          headers=headers, timeout=http.STREAM_TIMEOUT)


class _Delta:
    """累计式文本 → 增量提取（对齐 trae2api ``handleDelta``）。

    ``output`` 事件的 ``choices[].text`` 每次是最新全量文本；只有前缀增长
    才产出增量，重复/回退内容一律忽略（避免下游收到重复回答）。

    ⚠️ **推理与正文必须各用一个实例**：两种文本是独立的两串（推理先来、
    正文后来），共用一个实例时正文首块会被推理前缀干扰而整段重发
    （trae2api 单 ``fullText`` 实现的已知瑕疵，本地修正）。
    """

    def __init__(self):
        self.full = ""

    def feed(self, text: str) -> str:
        if not text or text == "[]":
            return ""
        if text != self.full and text.startswith(self.full):
            delta = text[len(self.full):]
            self.full = text
            return delta
        if text not in self.full:
            self.full += text
            return text
        return ""


def _chunk(cid: str, model: str, delta: dict, finish: str = "") -> str:
    choice = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    payload = {
        "id": cid, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": model, "choices": [choice],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _usage_chunk(cid: str, model: str, usage: dict) -> str:
    payload = {"id": cid, "object": "chat.completion.chunk",
               "created": int(time.time()), "model": model,
               "choices": [], "usage": usage}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _stream_error(event: str, data) -> tuple[int, str] | None:
    """从事件里提取业务错误 ``(code, message)``；非错误返回 None。

    识别两条路径（对齐 trae2api：只有 ``event: error`` 才是错误帧；未知事件
    里同时带非零 ``code`` + ``message`` 的也按错误处理，如网关包裹层）：

    1. 事件名含 ``error``：code/message 可能在 data 本体、``data`` 或
       ``payload`` 下钻；
    2. 未知事件：仅当同时具备非零 code 与 message/msg 时才判为错误——
       正常事件（metadata / timing_cost / session_updated 等）不会两者俱备，
       避免把良性事件误判为失败中断整条流。
    """
    if not isinstance(data, dict):
        return None
    is_error_ev = "error" in (event or "").lower()
    for source in (data, data.get("data"), data.get("payload")):
        if not isinstance(source, dict):
            continue
        code = source.get("code")
        try:
            code = int(code) if code is not None else 0
        except (TypeError, ValueError):
            code = 0
        msg = source.get("message") or source.get("msg")
        if code > 0 and (is_error_ev or msg):
            return code, str(msg or data.get("message") or "upstream error")
    if is_error_ev:
        return 0, str(data.get("message") or data.get("msg") or "upstream error")
    return None


def _ev_payload(data: dict) -> dict:
    """取事件负载：优先 ``payload``，兼容 ``data.payload`` 与负载即本体。"""
    for key in ("payload",):
        value = data.get(key)
        if isinstance(value, dict):
            return value
    inner = data.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("payload"), dict):
        return inner["payload"]
    return data


def _ev_name(event: str, data: dict) -> str:
    """事件名：优先 SSE ``event:`` 行，回退 JSON 里的 ``event`` 字段。"""
    if event:
        return event
    if isinstance(data.get("event"), str):
        return data["event"]
    inner = data.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("event"), str):
        return inner["event"]
    return ""


def _done_text(data: dict) -> str:
    """从 done 事件提取收尾全文（output 事件为空时的兜底，如 ``last_assistant_response``）。"""
    payload = _ev_payload(data)
    raw = payload.get("last_assistant_response")
    if isinstance(raw, str) and raw.strip():
        try:
            arr = json.loads(raw)
        except (ValueError, TypeError):
            return raw
        if isinstance(arr, list) and arr and isinstance(arr[0], str):
            return arr[0]
    return ""


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    响应回显**请求的模型名**（body["model"]）而不是内部替换的 Work 模型，
    对外保持「同一请求成功」的透明表现（对齐 trae2api 的调用方式）。

    流内 ``event: error`` / 业务错误码的处理与 ``trae_solo`` 一致：
    - 未输出任何内容前：抛 ``UpstreamError``，由 service 换号重试 + 冷却记日志；
    - 已输出内容后：注入错误事件 + ``[DONE]`` 收尾，并尽力冷却该账号（work 通道）。
    """
    payload, _client, ctx = await _post_stream(account, body, access_token)
    model = str(body.get("model") or payload.get("config_name") or "")
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"

    pending_usage = None
    saw_done = False
    emitted = False
    # 推理与正文各一个去重器（两串独立文本，不能共用）
    delta_reason = _Delta()
    delta_body = _Delta()

    async with ctx as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            ev = _ev_name(event, data)
            if ev == "plan_item":
                item = _ev_payload(data)
                value = item.get("reasoning_content")
                if isinstance(value, str):
                    piece = delta_reason.feed(value)
                    if piece:
                        emitted = True
                        yield _chunk(cid, model, {"reasoning_content": piece})
                value = item.get("thought")
                if isinstance(value, str):
                    piece = delta_body.feed(value)
                    if piece:
                        emitted = True
                        yield _chunk(cid, model, {"content": piece})
            elif ev == "thought":
                # v3（agent_version="v3"）走 thought 事件：reasoning_content /
                # thought 均为增量切片，字段与 plan_item 一致。
                item = _ev_payload(data)
                value = item.get("reasoning_content")
                if isinstance(value, str) and value:
                    piece = delta_reason.feed(value)
                    if piece:
                        emitted = True
                        yield _chunk(cid, model, {"reasoning_content": piece})
                value = item.get("thought")
                if isinstance(value, str) and value:
                    piece = delta_body.feed(value)
                    if piece:
                        emitted = True
                        yield _chunk(cid, model, {"content": piece})
            elif ev == "output":
                out = _ev_payload(data)
                for choice in out.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    piece = delta_body.feed(str(choice.get("text") or ""))
                    if piece:
                        emitted = True
                        yield _chunk(cid, model, {"content": piece})
            elif ev == "token_usage":
                usage = _ev_payload(data)
                pending_usage = usage if isinstance(usage, dict) else None
                account["_stream_usage"] = pending_usage or {}
            elif ev in ("done", "turn_completion"):
                tail = _done_text(data)
                if tail and not emitted:
                    piece = delta_body.feed(tail)
                    if piece:
                        yield _chunk(cid, model, {"content": piece})
                emitted = True
                yield _chunk(cid, model, {}, "stop")
                if pending_usage:
                    yield _usage_chunk(cid, model, pending_usage)
                    pending_usage = None
                yield "data: [DONE]\n\n"
                saw_done = True
            else:
                err = _stream_error(ev, data)
                if err is None:
                    continue
                code, msg = err
                if saw_done:
                    break  # done 之后的迟到错误：流已正常收尾，忽略
                if not emitted:
                    # 还没输出内容：抛错让上层换号重试并做冷却/日志
                    raise UpstreamError(
                        200, json.dumps({"code": code, "message": msg},
                                        ensure_ascii=False))
                # 已输出内容：只能注入错误事件（HTTP 200 已发出），尽力冷却
                _cool_account(account, code, msg, str(body.get("model") or ""))
                account["_stream_error"] = msg
                yield (f'event: error\ndata: {json.dumps({"error": {"message": msg, "code": code}}, ensure_ascii=False)}\n\n')
                yield "data: [DONE]\n\n"
                saw_done = True
                break
    if not saw_done:
        yield "data: [DONE]\n\n"


def _cool_account(account: dict, code: int, msg: str,
                  model: str = "") -> None:
    """流内业务错误 → pool 冷却（work 通道；尽力而为，不让异常打断响应流）。

    传 ``platform`` / ``user_id``：平台若开了「全部冷却即自动解冷却」，
    冷却发生的那一刻就要能判定，否则 work 通道把最后可用账号冻住后不会自动恢复。
    """
    try:
        from ...services.proxy import pool as _pool
        kind = _pool.classify(200, json.dumps({"code": code, "message": msg},
                                              ensure_ascii=False))
        _pool.note_error(account["id"], kind, channel=_pool.CH_WORK,
                         platform=account.get("platform", ""),
                         user_id=account.get("user_id", ""), model=model)
    except Exception:
        pass


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合 Work SSE 为单个 chat.completion（模型名回显请求模型）。"""
    payload, _client, ctx = await _post_stream(account, body, access_token)
    model = str(body.get("model") or payload.get("config_name") or "")

    content, reasoning = [], []
    usage = None
    # 推理与正文各一个去重器（两串独立文本，不能共用）
    delta_reason = _Delta()
    delta_body = _Delta()

    async with ctx as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            ev = _ev_name(event, data)
            if ev == "plan_item":
                item = _ev_payload(data)
                value = item.get("reasoning_content")
                if isinstance(value, str):
                    piece = delta_reason.feed(value)
                    if piece:
                        reasoning.append(piece)
                value = item.get("thought")
                if isinstance(value, str):
                    piece = delta_body.feed(value)
                    if piece:
                        content.append(piece)
            elif ev == "thought":
                # v3 走 thought 事件（字段同 plan_item，增量切片）
                item = _ev_payload(data)
                value = item.get("reasoning_content")
                if isinstance(value, str) and value:
                    piece = delta_reason.feed(value)
                    if piece:
                        reasoning.append(piece)
                value = item.get("thought")
                if isinstance(value, str) and value:
                    piece = delta_body.feed(value)
                    if piece:
                        content.append(piece)
            elif ev == "output":
                out = _ev_payload(data)
                for choice in out.get("choices") or []:
                    if isinstance(choice, dict):
                        piece = delta_body.feed(str(choice.get("text") or ""))
                        if piece:
                            content.append(piece)
            elif ev == "token_usage":
                usage = _ev_payload(data)
            elif ev in ("done", "turn_completion"):
                tail = _done_text(data)
                if tail and not content:
                    piece = delta_body.feed(tail)
                    if piece:
                        content.append(piece)
                break
            else:
                err = _stream_error(ev, data)
                if err is not None:
                    code, msg = err
                    raise UpstreamError(200, json.dumps({"code": code, "message": msg},
                                                        ensure_ascii=False))

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }
    if usage:
        result["usage"] = usage
    return result


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")
