"""Trae SOLO 通道 → OpenAI 兼容反代。

上游 ``POST https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat``
是自定义协议（强制流式 SSE，事件 output/token_usage/done/error）。

- 请求改写：``stream=true``、``function="solo_work_lite"``、字符串 content → 数组、
  ``model`` → ``config_name`` + ``model``、tools/tool_choice 归一化。
- 响应转换：SOLO 事件 → OpenAI ``chat.completion.chunk``；非流式聚合为
  ``chat.completion``。
- Header：``Authorization: Cloud-IDE-JWT`` + 完整 SOLO 头矩阵（X-App-Id / 版本 /
  设备等），设备 ID 复用 trae_device 派生指纹。
- **流内业务错误**（``event: error``，如 4008 额度耗尽）：只要还没向下游输出
  任何内容，就抛 ``UpstreamError`` 交给上层换号/冷却；已输出内容后只能把错误
  注入 SSE（HTTP 200 已发出，无法再改状态码）。

参考：trae2api internal/upstream/{payload.go,solosse.go,headers.go}
"""
import json
import time
import uuid

import httpx

from ... import config
from .device import derive_device
from ...services.proxy import http

AGENT_BASE = "https://trae-api-cn.mchost.guru"
CHAT_URL = f"{AGENT_BASE}/api/agent/v3/llm_utils_chat"
MODELS_URL = f"{AGENT_BASE}/api/ide/v1/get_detail_param"

APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
# 版本门控：Trae 只把新模型提供给足够新的客户端（magpie 实证 4 月版 IDE 拿不到
# deepseek-v4.1-flash）。0.1.69/20260917 = TRAE SOLO CN 当前版。
IDE_VERSION = "0.1.69"
IDE_VERSION_CODE = "20260917"
FUNCTION = "solo_work_lite"
DEVICE_BRAND = "Apple"
OS_VERSION = "macOS 15.7.4"
UA = f"Trae/{IDE_VERSION}"


# ---------------------------------------------------------------------------
# 请求改写：OpenAI → SOLO
# ---------------------------------------------------------------------------
def _normalize_tool_choice(obj: dict) -> None:
    tc = obj.get("tool_choice")
    if tc is None:
        return
    if isinstance(tc, str):
        if tc.lower() == "none":
            obj.pop("tool_choice", None)
            obj.pop("tools", None)
            obj.pop("functions", None)
        return
    if isinstance(tc, dict):
        typ = str(tc.get("type") or "").lower()
        if typ == "none":
            obj.pop("tool_choice", None)
            obj.pop("tools", None)
            obj.pop("functions", None)
        elif typ in ("auto", "required"):
            obj["tool_choice"] = typ
        elif typ == "function":
            name = (tc.get("function") or {}).get("name") or tc.get("name") or ""
            obj["tool_choice"] = name.strip() or "auto"
        else:
            obj.pop("tool_choice", None)
    else:
        obj.pop("tool_choice", None)


def _normalize_tools(obj: dict) -> None:
    tools = obj.get("tools")
    if not isinstance(tools, list) or not tools:
        return
    out = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        if not isinstance(fn, dict):
            continue
        params = fn.get("parameters")
        # 上游 FunctionDefinition.tools[].function.parameters 是 string 类型
        if isinstance(params, dict):
            fn["parameters"] = json.dumps(params, ensure_ascii=False)
        out.append(item)
    if out:
        obj["tools"] = out
    else:
        obj.pop("tools", None)


def _estimate_prompt_tokens(obj: dict) -> int:
    """粗略估算请求 token 数（用于 auto 模式判断是否超过 dev 窗口）。

    不引入 tokenizer 依赖：按字符数折算（英文约 4 字符/token，中文约 1.5 字符
    /token，混合场景取折中 3 字符/token）。只用于「是否开启 MAX」的量级判断，
    不追求精确——真实 token 数由上游 token_usage 回报。
    """
    chars = 0
    for m in obj.get("messages") or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    chars += len(block["text"])
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict):
                    chars += len(str(fn.get("arguments") or ""))
    tools = obj.get("tools")
    if isinstance(tools, list):
        chars += len(json.dumps(tools, ensure_ascii=False))
    return max(1, chars // 3)


def trae_max_window(cw: dict | None = None) -> int:
    """Trae MAX 模式下实际可用的上下文窗口（token）。

    上游 ``context_window_tokens`` 实测几乎只下发 ``dev``（官方模型 200000），
    而 MAX 参数下单请求 900K tokens 仍正常返回，故窗口取
    ``config.PROXY_TRAE_MAX_WINDOW``（默认 1000000）；上游若下发更大的 ``max``
    键则尊重之。``PROXY_TRAE_MAX_MODE=off`` 时返回 0（表示不用 MAX 窗口）；
    ``PROXY_TRAE_MAX_WINDOW`` 被设为 0 时退回 ``PROXY_TRAE_CONTEXT_LENGTH``
    （dev 兜底），避免窗口退化为 0 把请求打废。

    请求路径（``_max_mode_params``）与目录上报（``catalog._pick_trae_window``）
    共用本函数，避免两处对「MAX 窗口是多少」给出不一致的答案。
    """
    if config.PROXY_TRAE_MAX_MODE == "off":
        return 0
    base = int(config.PROXY_TRAE_MAX_WINDOW or config.PROXY_TRAE_CONTEXT_LENGTH or 0)
    if isinstance(cw, dict):
        val = cw.get("max")
        if isinstance(val, (int, float)) and val > base:
            return int(val)
    return base


def _max_mode_params(model: str, meta: dict, obj: dict) -> dict | None:
    """构造 Trae MAX（长上下文）模式参数；不启用时返回 None。

    字段对齐 Trae 客户端与上游实测：
    - ``is_max_mode: 1`` / ``chat_model_mode: 2``（客户端枚举 ``VY.Max = 2``）；
    - ``custom_model`` 声明本次请求使用的 ``prompt_max_tokens`` /
      ``context_window_size``——上游据此走长上下文处理路径。

    ⚠️ **窗口必须声明成 MAX 值（默认 936000 / 1000000），不能沿用上游
    ``context_window_tokens.dev``**：实测 dev 多为 200000，而 MAX 下单请求
    900K tokens 仍正常返回（1.1M 才报 4026 上下文超限）。此前用 dev 值声明，
    等于把上下文压回 200K——这是「反代上下文很小」的根因。

    ``config.PROXY_TRAE_MAX_MODE``：``all`` 一律开（默认）、``auto`` 仅在估算
    token 超过 dev 窗口的 ``PROXY_TRAE_MAX_MODE_RATIO`` 倍时开、``off`` 关闭。

    ⚠️ 不要改用 ``model_name=<model>__max`` 后缀：实测该写法被上游以 4023
    「model is unknown」拒绝（``is_max_mode`` 参数写法才被接受）。
    """
    mode = config.PROXY_TRAE_MAX_MODE
    if mode == "off":
        return None
    cw = meta.get("context_window_tokens") if isinstance(meta, dict) else None
    if not isinstance(cw, dict):
        cw = {}
    dev = cw.get("dev") if isinstance(cw.get("dev"), (int, float)) else 0
    if mode == "auto":
        # 冷缓存拿不到上游 dev 窗口时用配置兜底，否则 auto 会退化成 all
        # （小请求也开 MAX，失去省积分的意义）。
        if not dev:
            dev = int(config.PROXY_TRAE_CONTEXT_LENGTH or 0)
        if dev > 0:
            est = _estimate_prompt_tokens(obj)
            if est < dev * config.PROXY_TRAE_MAX_MODE_RATIO:
                return None

    # 声明的窗口取 MAX 配置值；上游若下发更大的 max 键则尊重之。
    win = trae_max_window(cw) or int(config.PROXY_TRAE_MAX_WINDOW or 0)
    prompt_max = int(config.PROXY_TRAE_MAX_PROMPT_TOKENS or max(1, win - 32000))
    # prompt 上限不得大于声明窗口（配置被改小/窗口回退时会出现这种组合）
    prompt_max = max(1, min(prompt_max, win))
    max_tokens = meta.get("max_tokens") if isinstance(meta, dict) else None

    params = {"is_max_mode": 1, "chat_model_mode": 2}
    params["custom_model"] = {
        "config_name": model,
        "display_model_name": model,
        "use_remote_service": True,
        "prompt_max_tokens": prompt_max,
        "context_window_size": win,
        "max_tokens": int(max_tokens) if isinstance(max_tokens, (int, float)) and max_tokens > 0 else 32000,
        "max_turn": 500,
    }
    return params


def prepare_body(body: dict, model_meta: dict | None = None) -> dict:
    """OpenAI 请求体 → SOLO llm_utils_chat 请求体。

    ``model_meta`` 为该模型在模型目录缓存里的元信息（``catalog.cached_model_meta``
    读取，含 ``prompt_max_tokens`` / ``context_window_tokens`` / ``max_mode``）。
    按 ``config.PROXY_TRAE_MAX_MODE`` 策略附加 MAX 模式参数（长上下文），
    **与思考强度等推理参数无关**；``off`` 或客户端显式 ``is_max_mode=0`` 时
    退回纯 dev 模式请求。
    """
    obj = json.loads(json.dumps(body))
    obj["stream"] = True
    obj["function"] = FUNCTION

    messages = obj.get("messages")
    if isinstance(messages, list):
        for m in messages:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if m.get("role") == "assistant":
                tcs = m.get("tool_calls")
                if isinstance(tcs, list):
                    kept = []
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function")
                        if isinstance(fn, dict):
                            tc["function_call"] = fn
                            tc.pop("function", None)
                        fc = tc.get("function_call")
                        if isinstance(fc, dict) and not str(fc.get("name") or "").strip():
                            continue  # 上游 FunctionCall.Name 必填
                        kept.append(tc)
                    if kept:
                        m["tool_calls"] = kept
                    else:
                        m.pop("tool_calls", None)
            if content is None:
                continue
            if isinstance(content, str):
                m["content"] = [{"type": "text", "text": content}]

    model = str(obj.get("model") or "").strip()
    if not model:
        model = "glm-5.2"
    obj["config_name"] = model
    obj["model"] = model

    # reasoning_effort 档位映射：Trae 只认 light/high/extra_high，收到模型没有
    # 的档位名会拒绝（magpie 实证）。OpenAI 常见档位归一：low→light、
    # medium/high→high、xhigh/extra_high→extra_high；未知名直接剥掉（宁缺勿拒）。
    effort = obj.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        low = effort.strip().lower()
        mapped = {"light": "light", "low": "light", "medium": "high",
                  "high": "high", "xhigh": "extra_high",
                  "extra_high": "extra_high"}.get(low)
        if mapped:
            obj["reasoning_effort"] = mapped
        else:
            obj.pop("reasoning_effort", None)

    _normalize_tool_choice(obj)
    _normalize_tools(obj)

    # MAX（长上下文）模式参数：**默认一律附加**，与思考强度 / reasoning_effort
    # 等推理参数无关。唯一的关闭途径是客户端显式 `is_max_mode=0`。
    #
    # ⚠️ 不要改回按「body 里已有 is_max_mode / chat_model_mode 就跳过」——
    # 客户端随手带一个 `chat_model_mode`（思考相关）就会把 MAX 整个静默关掉，
    # 上游退回 dev 窗口 200K，正是「开了思考强度上下文就变小」的成因。
    meta = model_meta if isinstance(model_meta, dict) else {}
    raw_max = obj.get("is_max_mode")
    opted_out = False
    if raw_max is not None:
        if isinstance(raw_max, str):
            opted_out = raw_max.strip().lower() in ("", "0", "false", "off", "no")
        else:
            opted_out = not raw_max
    if not opted_out:
        params = _max_mode_params(model, meta, obj)
        if params:
            obj.update(params)
    return obj


def build_headers(access_token: str, uid: str = "", cred: dict | None = None,
                  stream: bool = True) -> dict:
    """构造 SOLO 请求头矩阵。

    ``stream=True`` 用于对话（Accept: text/event-stream）；``False`` 用于
    同主机的非流式接口（get_detail_param 等，Accept: application/json）。
    """
    dev = derive_device(uid or "trae")
    if isinstance(cred, dict):
        fp = cred.get("deviceFingerprint")
        if isinstance(fp, dict) and fp.get("device_id"):
            dev = {"device_id": fp.get("device_id") or dev["device_id"],
                   "session_id": fp.get("session_id") or dev["session_id"],
                   "machine_id": fp.get("machine_id") or dev["machine_id"]}
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": UA,
        "Authorization": f"Cloud-IDE-JWT {access_token}",
        "X-Cloudide-Token": access_token,
        "X-Ide-Token": access_token,
        "X-App-Id": APP_ID,
        "X-App-Version": "default",
        "X-Ide-Version": IDE_VERSION,
        "X-Ide-Version-Code": IDE_VERSION_CODE,
        "X-App-Version-Code": IDE_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": "macos",
        "X-OS-Version": OS_VERSION,
        "X-Device-Brand": DEVICE_BRAND,
        "Request-Traffic-Type": "prod",
        "X-Device-Id": dev["device_id"],
        "X-Machine-Id": dev["machine_id"],
    }
    if uid:
        headers["X-Uid"] = str(uid)
    return headers


# ---------------------------------------------------------------------------
# 动态模型列表：get_detail_param
# ---------------------------------------------------------------------------
MODELS_BODY = {
    "function": FUNCTION,
    "config_names": None,
    "need_prompt": False,
    "current_config_info": None,
    "poly_prompt": True,
    "mode_type": None,
    "agent_type": None,
}


async def fetch_models(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型表（get_detail_param）——异步版本。

    返回 ``[{"id", "name"}, ...]``（id 即上游 config_name，可直接作为
    ``trae/<id>`` 使用；name 为展示名，可能为空）。

    上游任何异常（网络 / 非 200 / 空列表）都抛 UpstreamError，由调用方
    决定是否回退静态表。参考 trae2api internal/upstream/client.go FetchModels。

    ⚠️ 这是同步模型清单场景下的**异步**实现；catalog 在同步上下文里调用的是
    ``fetch_models_sync``（同一套解析，走同步客户端），避免为它临时新建事件循环
    复用全局异步连接池（跨循环复用会 502/挂起）。
    """
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"), stream=False)
    client = http.get_client()
    resp = await client.post(MODELS_URL, json=MODELS_BODY, headers=headers,
                             timeout=http.SHORT_TIMEOUT)
    if resp.status_code >= 400:
        raise UpstreamError(resp.status_code, resp.text)

    try:
        data = resp.json()
    except ValueError as e:
        raise UpstreamError(200, f"models parse: {e}") from e
    return _parse_models(data)


def context_window(model: dict) -> int:
    """目录上报用的上下文窗口（原 catalog TRAE 分支的平台钩子化，行为一致）。

    - 有上游 ``context_window_tokens``：MAX 模式开启时优先 ``trae_max_window``
      （实测 900K 可用，别被 dev 的 200K 提前截断），否则按 supports_max 选
      max/dev 键；两键都缺回 0。
    - 无上游窗口（静态兜底表/冷缓存）：MAX 开启用 MAX 窗口，否则 dev 兜底
      （``PROXY_TRAE_CONTEXT_LENGTH``）；绝不能恒报 dev。
    返回 0 表示调用方走全局默认窗口。
    """
    cw = (model or {}).get("context_window_tokens")
    if isinstance(cw, dict):
        if config.PROXY_TRAE_MAX_MODE != "off":
            win = trae_max_window(cw)
            if win > 0:
                return win
        supports_max = bool((model or {}).get("max_mode")) or "max" in cw
        for key in (("max", "dev") if supports_max else ("dev", "max")):
            val = cw.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)
    win = trae_max_window()
    if win > 0:
        return win
    return int(config.PROXY_TRAE_CONTEXT_LENGTH or 0)


def fetch_models_sync(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型表（get_detail_param）——同步版本。

    与 ``fetch_models`` 共用请求头与解析逻辑，但走 ``http.get_sync_client()``
    （模块级同步客户端，无事件循环归属），供 catalog 等同步上下文直接调用。
    """
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"), stream=False)
    client = http.get_sync_client()
    try:
        resp = client.post(MODELS_URL, json=MODELS_BODY, headers=headers,
                           timeout=http.SHORT_TIMEOUT)
    except httpx.HTTPError as e:
        raise UpstreamError(502, f"网络请求失败: {e}") from e
    if resp.status_code >= 400:
        raise UpstreamError(resp.status_code, resp.text)

    try:
        data = resp.json()
    except ValueError as e:
        raise UpstreamError(200, f"models parse: {e}") from e
    return _parse_models(data)


def _parse_consumption_rate(raw) -> float | None:
    """从 ``display_contact_config`` 取消耗倍率；取不到返回 None。

    该字段是上游嵌在 config 里的 **JSON 字符串**（非对象），结构为
    ``{"consumption_rate":{"enable":true,"data":{"rate":0.78}}, ...}``。
    同一 JSON 里还可能带 ``discount`` 块（会员折扣后的 ``consumption_rate``），
    但实测其 ``is_discount_matched`` 为 false（=折扣未生效），故只取基准
    ``consumption_rate.data.rate``，不叠加折扣，避免显示未实际生效的价格。
    """
    if not raw:
        return None
    try:
        cfg = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(cfg, dict):
        return None
    block = cfg.get("consumption_rate")
    if not isinstance(block, dict):
        return None
    val = (block.get("data") or {}).get("rate")
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    return None


def _parse_models(data) -> list[dict]:
    """解析 get_detail_param 响应 → [{"id","name",...}, ...]。异常抛 UpstreamError。

    除 ``id`` / ``name`` 外，保留上游下发的窗口与模式能力字段，供
    ``catalog._context_length_for`` 向下游客户端如实上报上下文窗口
    （这些字段此前被丢弃，导致 Trae 窗口只能用硬编码兜底值）：

    - ``context_window_tokens``：``{"dev": N}`` / ``{"dev": N, "max": M}``
      按模式分键的上下文窗口；有 ``max`` 键说明该模型支持 MAX（长上下文）模式。
    - ``prompt_max_tokens``：``model_detail_list[0]`` 里的实际 prompt 上限
      （比 context_window 小，留给输出/工具调用；无 MAX 参数时的有效上限）。
    - ``max_mode``：``display_config.max_mode``，模型是否支持 MAX 模式
      （客户端据此显示 MAX 开关；开启后按 ``context_window_tokens.max`` 使用）。
    - ``rate``：``display_contact_config.consumption_rate.data.rate``，该模型的
      积分消耗倍率（上游实测 0.01～1.83，越小越省）。``display_contact_config``
      是**嵌套 JSON 字符串**，需二次解析；倍率块缺失（``custom_model_*`` 自建
      模型、若干 subagent）时不写该键，由调用方按「无倍率数据」处理。
    """
    if not isinstance(data, dict):
        raise UpstreamError(200, "models: unexpected payload")

    out, seen = [], set()
    for cfg in data.get("config_info_list") or []:
        if not isinstance(cfg, dict):
            continue
        cid = str(cfg.get("config_name") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        display = cfg.get("display_config")
        name = ""
        if isinstance(display, dict):
            name = str(display.get("display_name") or "").strip()

        entry = {"id": cid, "name": name}

        cw = cfg.get("context_window_tokens")
        if isinstance(cw, dict):
            entry["context_window_tokens"] = cw
        if isinstance(display, dict) and display.get("max_mode") is not None:
            entry["max_mode"] = bool(display.get("max_mode"))

        rate = _parse_consumption_rate(cfg.get("display_contact_config"))
        if rate is not None:
            entry["rate"] = rate

        details = cfg.get("model_detail_list")
        if isinstance(details, list) and details:
            first = details[0]
            if isinstance(first, dict):
                pmt = first.get("prompt_max_tokens")
                if isinstance(pmt, (int, float)) and pmt > 0:
                    entry["prompt_max_tokens"] = int(pmt)
                mt = first.get("max_tokens")
                if isinstance(mt, (int, float)) and mt > 0:
                    entry["max_tokens"] = int(mt)

        out.append(entry)
    if not out:
        raise UpstreamError(200, "models api returned empty list")
    return out


# ---------------------------------------------------------------------------
# 响应转换：SOLO SSE → OpenAI SSE
# ---------------------------------------------------------------------------
def _chunk(cid: str, model: str, delta: dict, finish: str = "") -> str:
    choice = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    payload = {
        "id": cid, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": model, "choices": [choice],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _solose_tool_calls(raw) -> list | None:
    if raw is None:
        return None
    arr = raw if isinstance(raw, list) else [raw]
    out = []
    for call in arr:
        if not isinstance(call, dict):
            continue
        if isinstance(call.get("function_call"), dict):
            call["function"] = call.pop("function_call")
        fn = call.get("function")
        if isinstance(fn, dict):
            fn.pop("namespace", None)
            fn.pop("partial_arguments", None)
        out.append(call)
    return out or None


async def stream_chat(account: dict, body: dict, access_token: str,
                      model_meta: dict | None = None):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    ``model_meta`` 为模型目录缓存里的元信息（可选，用于 MAX 模式参数）。

    流内 ``event: error``（额度 4008 / 权益 1005 / 限流 4011 等）的处理：
    - 未输出任何内容前：抛 ``UpstreamError``，由 service 换号重试 + 冷却记日志；
    - 已输出内容后：HTTP 200 已发给下游无法改状态，注入错误事件 + [DONE] 收尾，
      并顺带把账号标记为对应错误（能冷却就冷却，避免继续被选中）。
    """
    payload = prepare_body(body, model_meta)
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"))

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    model = payload.get("config_name") or ""
    pending_usage = None
    saw_done = False
    emitted = False  # 是否已向下游输出过 chunk（决定错误能否换号重试）

    client = http.get_client()
    async with client.stream("POST", CHAT_URL, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if event == "output":
                delta = {}
                if data.get("response"):
                    delta["content"] = data["response"]
                if data.get("reasoning_content"):
                    delta["reasoning_content"] = data["reasoning_content"]
                tcs = _solose_tool_calls(data.get("tool_calls"))
                if tcs:
                    delta["tool_calls"] = tcs
                if delta:
                    text = _chunk(cid, model, delta)
                    if pending_usage:
                        text = _inject_usage(text, pending_usage)
                        pending_usage = None
                    emitted = True
                    yield text
            elif event == "token_usage":
                pending_usage = data
                account["_stream_usage"] = data
            elif event == "done":
                emitted = True
                yield _chunk(cid, model, {}, data.get("finish_reason") or "stop")
                if pending_usage:
                    yield _usage_chunk(cid, model, pending_usage)
                    pending_usage = None
                yield "data: [DONE]\n\n"
                saw_done = True
            elif event == "error":
                code = data.get("code")
                msg = data.get("message") or "upstream error"
                if saw_done:
                    break  # done 之后的迟到错误：流已正常收尾，忽略
                if not emitted:
                    # 还没输出内容：直接抛错，让上层换号重试并做冷却/日志。
                    # status 恒为 200，业务码在 body 里，交给 pool.classify 判定。
                    raise UpstreamError(
                        200, json.dumps({"code": code, "message": msg},
                                        ensure_ascii=False))
                # 已输出内容：只能注入错误事件，同时冷却该账号（尽力而为）。
                # 标记 _stream_error 供 service 在流结束后记 error 日志。
                try:
                    from ...services.proxy import pool as _pool
                    kind = _pool.classify(200, json.dumps({"code": code, "message": msg},
                                                          ensure_ascii=False))
                    _pool.note_error(account["id"], kind,
                                     platform=account.get("platform", ""),
                                     user_id=account.get("user_id", ""))
                except Exception:
                    pass
                account["_stream_error"] = msg
                yield (f'event: error\ndata: {json.dumps({"error": {"message": msg, "code": code}}, ensure_ascii=False)}\n\n')
                yield "data: [DONE]\n\n"
                saw_done = True
                break
    if not saw_done:
        yield "data: [DONE]\n\n"


def _inject_usage(chunk_text: str, usage: dict) -> str:
    """把 usage 挂到当前 chunk（去掉 data: 前缀再序列化）。"""
    try:
        obj = json.loads(chunk_text[6:].strip())
        obj["usage"] = usage
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"
    except (ValueError, TypeError):
        return chunk_text


def _usage_chunk(cid: str, model: str, usage: dict) -> str:
    payload = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
               "model": model, "choices": [], "usage": usage}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def collect_chat(account: dict, body: dict, access_token: str,
                       model_meta: dict | None = None) -> dict:
    """非流式：聚合 SOLO SSE 为单个 chat.completion（``model_meta`` 同流式）。"""
    payload = prepare_body(body, model_meta)
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"))
    model = payload.get("config_name") or ""

    content, reasoning = [], []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    usage = None

    client = http.get_client()
    async with client.stream("POST", CHAT_URL, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if event == "output":
                if data.get("response"):
                    content.append(data["response"])
                if data.get("reasoning_content"):
                    reasoning.append(data["reasoning_content"])
                for call in _solose_tool_calls(data.get("tool_calls")) or []:
                    _merge_tool_call(tool_calls, call)
            elif event == "token_usage":
                usage = data
            elif event == "done":
                finish_reason = data.get("finish_reason") or "stop"
            elif event == "error":
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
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


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")
