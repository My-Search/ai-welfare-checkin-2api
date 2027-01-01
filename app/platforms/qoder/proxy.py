"""Qoder → OpenAI 兼容反代（流式 SSE + 非流式聚合）。

上游协议（cosy 签名 POST，SSE 信封）::

    data: {"headers":{...},"body":"<内层 OpenAI chunk JSON>","statusCodeValue":200}

内层 chunk 为标准 OpenAI ``choices[].delta``（content / reasoning_content /
tool_calls / usage）。错误既可能以信封 ``statusCodeValue != 200``（418/5xx）
下发，也可能以 HTTP 4xx/5xx 直接返回，内层还可能带业务 ``code != 0``。

请求体来自 ``baseprompt.json`` 模板（含 Qoder 系统提示 + 工具定义 +
``{UUID1..5}``/``{TIME1}`` 占位符），每次请求动态填充 messages / model_config /
business / chat_context，见 ``prepare_body``。

对齐 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）``internal/bridge/{bridge,chat,messages,delta}.go``；反代只暴露
OpenAI 兼容（本项目约定），故只做 chat/completions。
"""
import asyncio
import json
import re
import time
import uuid
from functools import lru_cache
from pathlib import Path

import httpx

from ... import config
from .protocol import cosy, oauth, region, transport
from ...services.proxy import http

# 模板随平台包走（protocol/baseprompt.json）；旧路径 app/clients/qoder/ 已在
# 平台插件化（commit b768007）时删除，指向它会令 load_template 必然失败。
_TEMPLATE_PATH = Path(__file__).resolve().parent / "protocol" / "baseprompt.json"
_template_cache: dict | None = None

# Qoder 上游模型 key 的兜底映射：把常见客户端模型名（claude-sonnet-4-6 /
# gpt-5 等）落到 Qoder 合法 SKU，避免未知 key 不计费 / 走兜底。
# 上游合法 key 见 /v1/models；用户请求已带 qoder 前缀时直接用其 key。
_MODEL_KEY_MAP = {
    "opus": "qmodel_38max",
    "sonnet": "gmodel",
    "haiku": "qfmodel",
    "gpt": "dmodel",
    "gemini": "gmodel",
}

# ---------------------------------------------------------------------------
# 对齐 magpie packages/qoder（0.2.62）的常量与端口函数
# ---------------------------------------------------------------------------
# business.version：上游 COSY_VERSION（index.mjs L54，CLI 1.1.69 实测口径）。
# 模板里的 "1.1.3" 是早期抓包值，Qoder 已按新版本计费。
BUSINESS_VERSION = "1.1.69"
# business.product / session_type：上游 qoderBody 现发 "app"（qoder-agent-sdk
# worker 形态），模板捕获的 "ide" 是旧客户端值（plugins#692 同批对齐）。
BUSINESS_PRODUCT = "app"
# SMALL_BUDGET（上游 L1118）：max_tokens ≤ 1024 的短请求（会话标题/分类等）
# 不思考——思考会把预算全花在 reasoning 上（plugins#643 实测 64 token 标题
# 全成思考、无正文）。
SMALL_BUDGET = 1024
# EFFORT_RANK / EFFORT_ORDER（上游 L1093/L813）：reasoning_effort 档位全序
_EFFORT_RANK = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
# modelConfig 的 max_input_tokens 缺省（上游 L1476：无条目数据时 200_000）
_DEFAULT_MAX_INPUT_TOKENS = 200_000

# 模型清单条目缓存（key → 条目）：fetch_models / fetch_models_sync 拉到清单时
# 注册，prepare_body 按条目**现造** model_config（#638：把清单整条下发会被
# 按 Auto 计费；只发客户端真正会带的 9 个字段）。
_MODEL_ENTRIES: dict[str, dict] = {}


def register_models(models: list) -> None:
    """把 _parse_models 的结果注册进条目缓存（client.fetch_models 也调）。"""
    for m in models or []:
        if isinstance(m, dict) and m.get("id"):
            _MODEL_ENTRIES[str(m["id"])] = m


def _model_entry(key: str) -> dict | None:
    """取模型清单条目；无缓存时回SPEC 静态表补一个最小条目。"""
    entry = _MODEL_ENTRIES.get(key)
    if entry is not None:
        return entry
    from .spec import SPEC
    if key in SPEC.static_models:
        # 静态兜底：只有 key，无思考/窗口数据（is_reasoning 等按缺省 False，
        # 与旧行为一致；动态清单拉到后由 register_models 覆盖）。
        return {"id": key, "name": key}
    return None


@lru_cache(maxsize=1)
def _valid_keys() -> frozenset[str]:
    """本区域**真实可用**的 key 集合（单点真相源在 ``catalog.QODER_MODELS``）。

    只在「判断客户端传的是不是现成 key」时用，不做白名单校验：上游对未知 key
    回 ``invalid_model_error``，classification 归为客户端错误直接透传 4xx。

    额外补 ``qmodel_38pro``：它未被 ``/model/list`` 广告，但实测可用（2026-10-20
    返回正常 chunk），用户手工指定时不必绕路。
    """
    from .spec import SPEC
    return frozenset(SPEC.static_models) | {"qmodel_38pro"}


def load_template() -> dict:
    """加载并缓存 baseprompt 模板（占位符每次请求再替换）。

    ``baseprompt.json`` 含 ``{TIME1}`` 等非标 JSON 占位符，直接 json.loads 会
    失败，故先做占位符字符串替换再解析；模板不可用时抛 UpstreamError。
    """
    global _template_cache
    if _template_cache is not None:
        return _template_cache
    try:
        raw = _TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as e:
        raise UpstreamError(500, f"baseprompt.json 读取失败: {e}") from e
    for key in ("{UUID1}", "{UUID2}", "{UUID3}", "{UUID4}", "{UUID5}"):
        raw = raw.replace(key, cosy.new_uuid())
    raw = raw.replace("{TIME1}", str(cosy.unix_ms()))
    try:
        _template_cache = json.loads(raw)
    except json.JSONDecodeError as e:
        raise UpstreamError(500, f"baseprompt.json 解析失败: {e}") from e
    return _template_cache


def _deep_copy(obj):
    return json.loads(json.dumps(obj, ensure_ascii=False))


def _flatten_content(msg: dict) -> str:
    """把消息 content 归一化为纯文本（兼容 str / 多模态块数组）。"""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for block in c:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n\n".join(parts)
    if c is None:
        return ""
    return json.dumps(c, ensure_ascii=False)


def _blank_response_meta() -> dict:
    return {
        "id": "",
        "usage": {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "completion_tokens_details": {"reasoning_tokens": 0},
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def _build_user_message(text: str) -> dict:
    return {
        "role": "user",
        "content": "",
        "contents": [{"type": "text", "text": text}],
        "response_meta": _blank_response_meta(),
        "reasoning_content_signature": "",
    }


def _build_structured_message(role: str, text: str) -> dict:
    return {
        "role": role,
        "content": text,
        "response_meta": _blank_response_meta(),
        "reasoning_content_signature": "",
    }


def _reasoning_of(msg: dict, extra_text: str = "") -> str:
    """上游 reasoningOf（index.mjs L1185-1196）移植：assistant 轮带回的思考。

    reasoning_content（DeepSeek 拼写，多数客户端用）→ reasoning（OpenRouter）
    → reasoning_details 的文本；再并入 Claude thinking 块文本。空白的思考
    （如网关给无思考 tool 轮发的 " "）不算思考。
    """
    text = ""
    for k in ("reasoning_content", "reasoning"):
        v = msg.get(k)
        if not text and isinstance(v, str):
            text = v
    if not text and isinstance(msg.get("reasoning_details"), list):
        parts = []
        for d in msg["reasoning_details"]:
            if isinstance(d, dict):
                if isinstance(d.get("text"), str):
                    parts.append(d["text"])
                elif isinstance(d.get("summary"), str):
                    parts.append(d["summary"])
        text = "".join(parts)
    if extra_text:
        text = extra_text if not text else (extra_text + "\n\n" + text)
    return text if text.strip() else ""


def _convert_message(msg: dict) -> dict | None:
    """单条 OpenAI/Claude 消息 → Qoder 消息结构（对齐 qoderMessages）。

    assistant 轮的思考（reasoning_content 扩展字段与 Claude thinking 块）回填
    进 reasoning_content 发上游——Qoder 的客户端就是这么发的；不回传时模型在
    工具循环里「不记得上轮想了什么」（实测 DeepSeek-V4-Pro）。只有思考没有
    其它内容的一轮整个丢下（与 Qoder 客户端一致）。
    """
    role = str(msg.get("role") or "")
    content = msg.get("content")

    # Claude 多模态块
    if isinstance(content, list) and content:
        first = content[0] if isinstance(content[0], dict) else {}
        if role == "assistant":
            tool_calls, text_parts, think_parts = [], "", []
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "tool_use":
                    tool_calls.append({
                        "id": b.get("id"), "type": "function",
                        "function": {"name": b.get("name"),
                                     "arguments": json.dumps(b.get("input"),
                                                             ensure_ascii=False)},
                    })
                elif btype == "text":
                    text_parts += str(b.get("text") or "")
                elif btype in ("thinking", "redacted_thinking"):
                    txt = b.get("thinking")
                    if not isinstance(txt, str):
                        txt = b.get("text")
                    if isinstance(txt, str) and txt.strip():
                        think_parts.append(txt)
            if not text_parts and not tool_calls:
                return None  # 只有思考的一轮：上游同样整个丢下
            out = {"role": "assistant", "content": text_parts}
            think = _reasoning_of(msg, "".join(think_parts))
            if think:
                out["reasoning_content"] = think
            if tool_calls:
                out["tool_calls"] = tool_calls
            return out
        if role == "user" and first.get("type") == "tool_result":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    return {
                        "role": "tool",
                        "tool_call_id": b.get("tool_use_id"),
                        "content": _tool_result_text(b.get("content")),
                    }
            return None

    text = _flatten_content(msg)

    if role == "assistant" and msg.get("tool_calls"):
        out = _build_structured_message("assistant", text)
        think = _reasoning_of(msg)
        if think:
            out["reasoning_content"] = think
        out["tool_calls"] = msg["tool_calls"]
        return out
    if role == "assistant":
        # 无 tool_calls 的 assistant 轮：带思考回传（此前历史轮从不带）
        if not text:
            return None
        out = _build_structured_message("assistant", text)
        think = _reasoning_of(msg)
        if think:
            out["reasoning_content"] = think
        return out
    if role == "tool":
        out = _build_structured_message("tool", text)
        if msg.get("tool_call_id"):
            out["tool_call_id"] = msg["tool_call_id"]
        if msg.get("name"):
            out["name"] = msg["name"]
        return out
    if not text:
        return None
    if role == "user":
        return _build_user_message(text)
    return _build_structured_message(role, text)


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content
                       if isinstance(p, dict))
    return ""


def build_qoder_messages(template_msgs: list, incoming: list) -> list:
    """重建 Qoder messages：保留模板 system（若请求未自带），追加转换后的消息。"""
    rebuilt = []
    has_system = any(isinstance(m, dict) and m.get("role") == "system"
                     for m in incoming)
    if not has_system:
        for m in template_msgs or []:
            if isinstance(m, dict) and m.get("role") == "system":
                rebuilt.append(_deep_copy(m))
    for m in incoming or []:
        if not isinstance(m, dict):
            continue
        converted = _convert_message(m)
        if converted is not None:
            rebuilt.append(converted)
    return rebuilt


def _extract_latest_prompt(messages: list) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            return _flatten_content(m)
    return ""


def _finalize_model_key(model: str) -> str:
    """把客户端模型名映射为 Qoder 上游合法 key。"""
    m = (model or "").strip()
    if not m:
        return "auto"
    low = m.lower()
    if low in _valid_keys():
        return low
    # 长度倒序匹配，保证 sonnet 命中 claude-sonnet-4-6
    for src in sorted(_MODEL_KEY_MAP, key=len, reverse=True):
        if src in low:
            return _MODEL_KEY_MAP[src]
    return low


# ---------------------------------------------------------------------------
# 上游语义移植：effortFor / fitEffort / windowFor / modelConfig / typedUnions
# ---------------------------------------------------------------------------
def _fit_effort(want: str, levels: list) -> str:
    """上游 fitEffort（index.mjs L1096-1107）：把请求档位拟合到模型支持的
    档位——同距取更高一档（模型多费的那档往往才是用户想要的）。"""
    if want == "ultra" and "ultra" not in levels:
        want = "max"
    if not levels or want in levels:
        return want
    at = _EFFORT_RANK.index(want) if want in _EFFORT_RANK else -1
    if at < 0:
        return want
    best, dist = want, len(_EFFORT_RANK)
    for lv in levels:
        i = _EFFORT_RANK.index(lv) if lv in _EFFORT_RANK else -1
        if i < 0 or lv == "none":
            continue
        d = abs(i - at)
        if d < dist or (d == dist and i > at):
            best, dist = lv, d
    return best


def _effort_for(asked, entry: dict | None, budget: float) -> tuple[bool, str]:
    """上游 effortFor（index.mjs L1118-1135）移植 → (enable_thinking, effort)。

    - 请求没点档位、或点的不是 Qoder 认识的档位 → 按模型缺省；
    - 但请求自己的 max_tokens ≤ SMALL_BUDGET（又没点档位）→ 视为不要思考
      （短请求思考会把预算耗光，plugins#643）；
    - 模型本身不会思考（清单 is_reasoning/thinking_config 都否）→ 不思考。
    返回的 effort 为 "" 时 parameters 不带 reasoning_effort。
    """
    want = str(asked or "").strip().lower()
    if want not in _EFFORT_RANK:
        want = ""
    if want == "" and 0 < budget <= SMALL_BUDGET:
        want = "none"
    thinks = bool((entry or {}).get("thinks"))
    always = bool((entry or {}).get("always_thinks"))
    if not thinks or (want == "none" and not always):
        return False, ""
    efforts = list((entry or {}).get("efforts") or [])
    if not efforts:
        # 条目没给思考档位清单：开启思考但不指定档位（模型用自己的缺省）
        return True, ""
    if want == "":
        return True, str((entry or {}).get("default_effort") or "")
    if want == "none":
        return True, efforts[0]
    return True, _fit_effort(want, efforts)


def _window_for(entry: dict | None, messages: list, tools, reply: int) -> int:
    """上游 windowFor（index.mjs L1305-1316）移植 → context_length。

    请求装得下模型默认窗口就用默认（更大窗口可能更贵）；装不下取最小的
    能装下的窗口，否则最大窗口。请求体积按 UTF-8 JSON 字节数 / 3 估（把
    回复的 max_tokens 也算进去），宁早勿晚升窗。
    """
    if not isinstance(entry, dict):
        return 0
    windows = [int(w) for w in (entry.get("windows") or [])
               if isinstance(w, (int, float)) and int(w) > 0]
    default_window = int(entry.get("default_window") or 0)
    max_in = int(entry.get("max_input_tokens") or 0)
    context = (windows[-1] if windows else 0) or max_in
    if not windows:
        return context
    base = default_window or max_in or context
    try:
        need = (len(json.dumps({"m": messages or [], "t": tools or []},
                               ensure_ascii=False).encode("utf-8")) + 2) // 3 \
            + max(0, int(reply or 0))
    except (TypeError, ValueError):
        need = 0
    if base > 0 and need <= base:
        return base
    for w in windows:
        if w >= need:
            return w
    return windows[-1]


def _model_config_for(entry: dict | None, key: str, thinking: bool) -> dict | None:
    """上游 modelConfig（index.mjs L1462-1494）移植：按清单条目现造 9 字段。

    绝不下发清单整条（plugins#638：整条 entry 连 minimal_version/strategies
    一起发，Qoder CN 会把这次调用按 Auto 计费）。is_reasoning = 条目会思考
    且本轮思考开启。返回 None 表示没有可用条目（auto / 未知 key），调用方
    沿用模板里捕获的 Auto 形态条目。
    """
    if not isinstance(entry, dict) or not key or key in ("auto", "default"):
        return None
    max_in = int(entry.get("max_input_tokens") or 0)
    outer = str(entry.get("outer_provider") or "")
    mc = {
        "key": key,
        "display_name": str(entry.get("name") or "") or key,
        "outer_provider" if outer else "model": outer if outer else "",
        "format": str(entry.get("format") or "openai"),
        "is_vl": bool(entry.get("is_vl")),
        "is_reasoning": bool(entry.get("is_reasoning")) and bool(thinking),
        "api_key": "",
        "url": "",
        "source": str(entry.get("source") or "system"),
        "max_input_tokens": max_in if max_in > 0 else _DEFAULT_MAX_INPUT_TOKENS,
    }
    return mc


# typedUnions（上游 L1421-1460）的 JSON Schema 子键
_SUB_ONE = ("items", "additionalItems", "unevaluatedItems", "contains", "not",
            "if", "then", "else", "propertyNames", "additionalProperties",
            "unevaluatedProperties")
_SUB_LIST = ("anyOf", "oneOf", "allOf", "prefixItems")
_SUB_MAP = ("properties", "patternProperties", "$defs", "definitions",
            "dependentSchemas")


def _typed_unions(schema):
    """上游 typedUnions（index.mjs L1421-1460）移植（副本修改，不动入参）。

    kmodel（Kimi K3.1 Pro）拒绝 oneOf 无 type 的工具参数，即使每个分支都是
    object（plugins#378）：逐分支（含经 $ref 链解析）都是 object 时在 oneOf
    旁补 "type":"object"，其余一律不动。
    """
    if not isinstance(schema, dict):
        return schema
    root = _deep_copy(schema)

    def target(ref):
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return None
        at = root
        for tok in ref[2:].split("/"):
            if not isinstance(at, dict):
                return None
            at = at.get(tok.replace("~1", "/").replace("~0", "~"))
        return at if isinstance(at, dict) else None

    def branch_is_object(b, seen=()):
        if not isinstance(b, dict):
            return False
        if "type" in b:
            return b["type"] == "object"
        ref = b.get("$ref")
        if not isinstance(ref, str) or ref in seen or len(seen) > 16:
            return False
        return branch_is_object(target(ref), seen + (ref,))

    def walk(s, depth):
        if not isinstance(s, dict) or depth > 64:
            return
        one_of = s.get("oneOf")
        if ("type" not in s and isinstance(one_of, list) and one_of
                and all(branch_is_object(b) for b in one_of)):
            s["type"] = "object"
        for k in _SUB_ONE:
            v = s.get(k)
            if isinstance(v, dict):
                walk(v, depth + 1)
        for k in _SUB_LIST:
            v = s.get(k)
            if isinstance(v, list):
                for item in v:
                    walk(item, depth + 1)
        for k in _SUB_MAP:
            v = s.get(k)
            if isinstance(v, dict):
                for item in v.values():
                    walk(item, depth + 1)

    walk(root, 0)
    return root


def _typed_unions_tools(tools: list) -> list:
    """tools 透传前对 function.parameters 做等价补 type（仅 oneOf 无 type 时）。"""
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
            fn["parameters"] = _typed_unions(fn["parameters"])
        out.append(t)
    return out


def _callable_tools(body: dict) -> list:
    """Qoder 不吃 tool_choice：只把 choice 允许的工具交给模型（magpie 0.2.119）。

    - none → 不给任何工具；
    - 具名函数 → 只给那一个；
    - auto / required / 未指定 → 全部客户端工具。
    """
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    choice = body.get("tool_choice")
    if choice == "none":
        return []
    one = ""
    if isinstance(choice, dict) and isinstance(choice.get("function"), dict):
        one = str(choice["function"].get("name") or "").strip()
    out = []
    for t in tools:
        if not isinstance(t, dict) or t.get("type") != "function":
            continue
        fn = t.get("function")
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        if one and fn.get("name") != one:
            continue
        out.append(t)
    return out


def _append_system_line(messages: list, line: str) -> None:
    """把提示语追加到第一条 system 消息末尾（无 system 时插到最前）。"""
    for m in messages or []:
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str):
                m["content"] = (c.rstrip() + "\n" + line).strip()
            elif isinstance(c, list):
                c.append({"type": "text", "text": line})
            else:
                m["content"] = line
            return
    (messages or []).insert(0, {"role": "system", "content": line})


def prepare_body(body: dict, agent_model: str = "") -> dict:
    """OpenAI 请求体 → Qoder 请求体（基于 baseprompt 模板）。

    对齐上游 qoderBody（magpie qoder index.mjs L1495-1539）：business 补
    model_key / version 1.1.69 / product "app"（#692：不带 model_key 时这次
    调用会被按 Auto 计费）、model_config 按清单条目现造（#638：整条下发同罪）、
    parameters 恒为 {enable_thinking, max_tokens, reasoning_effort?,
    context_length?}（effortFor + SMALL_BUDGET=1024 语义）。
    """
    template = load_template()
    out = _deep_copy(template)

    model = _finalize_model_key(agent_model or body.get("model") or "")
    incoming = body.get("messages") or []
    tools = body.get("tools")
    offered = _callable_tools(body)
    choice = body.get("tool_choice")
    messages = build_qoder_messages(template.get("messages") or [], incoming)
    prompt = _extract_latest_prompt(incoming)

    out["request_id"] = cosy.new_uuid()
    out["chat_record_id"] = out["request_id"]
    out["request_set_id"] = cosy.new_uuid()
    out["session_id"] = cosy.new_uuid()
    out["stream"] = True

    # 思考档位判定（上游 effortFor 语义）：budget 为请求自报的 max_tokens，
    # 未报按 0（短预算规则不生效）。
    raw_budget = body.get("max_tokens")
    budget = float(raw_budget) if isinstance(raw_budget, (int, float)) and raw_budget > 0 else 0.0
    entry = _model_entry(model)
    thinking, effort = _effort_for(body.get("reasoning_effort"), entry, budget)

    # model_config 按条目现造（上游 modelConfig）：有条目才现造；auto/未知
    # key 沿用模板捕获的 Auto 条目（Auto 本来就是 Qoder 内部路由形态）。
    mc = _model_config_for(entry, model, thinking)
    if mc is not None and isinstance(out.get("model_config"), dict):
        out["model_config"] = mc
    elif isinstance(out.get("model_config"), dict):
        out["model_config"]["key"] = model

    params = out.get("parameters")
    if isinstance(params, dict):
        # 上游 parameters 恒为 {enable_thinking, max_tokens, …}
        params["enable_thinking"] = thinking
        if budget > 0:
            params["max_tokens"] = int(budget)
        if effort:
            params["reasoning_effort"] = effort
        window = _window_for(entry, messages, offered, int(budget))
        if window > 0:
            params["context_length"] = window
    # 出站钳制（0.2.63 outputCap）：max_tokens 不得高于模型上限——lmodel 等对
    # 超限值一律 400「Range of max_tokens should be [1, 131072]」，每次被拒
    # 都白冷却一个账号。请求要得更低照发；清单/习得上限未知时不钳。
    _clamp_max_tokens(out, entry, model)

    out["messages"] = messages
    if choice == "none":
        # tool_choice=none：与上游 qoderBody 一致，不声明任何工具（包括模板自带）
        out.pop("tools", None)
    elif isinstance(tools, list) and tools:
        # 客户端自带工具时替换模板 tools（oneOf 无 type 先补 type）；具名
        # tool_choice 只保留被点名的那一个，名单里没有则不带工具
        if offered:
            out["tools"] = _typed_unions_tools(offered)
        else:
            out.pop("tools", None)
    if offered and (choice == "required" or (
            isinstance(choice, dict) and isinstance(choice.get("function"), dict)
            and choice["function"].get("name"))):
        _append_system_line(out["messages"],
                            "You must call an available function in this response.")

    # business：Qoder 的任务记录（每轮 prompt 一条）。model_key 缺席时 Qoder
    # 与 Qoder CN 都把这次调用按 Auto 计费（plugins#692 实证）——auto 请求
    # 不写 model_key 恰好就是 Auto 计费，真模型必须写自己的 key。
    if isinstance(out.get("business"), dict):
        b = out["business"]
        b["product"] = BUSINESS_PRODUCT
        b["version"] = BUSINESS_VERSION
        b["id"] = cosy.new_uuid()
        b["begin_at"] = cosy.unix_ms()
        # 上游 taskName：取 prompt 前 10 字符（qoder-agent-sdk AgentLifecycle）
        b["name"] = prompt[:10]
        if model and model != "auto":
            b["model_key"] = model
    cc = out.get("chat_context")
    if isinstance(cc, dict):
        if isinstance(cc.get("text"), dict):
            cc["text"]["text"] = prompt
        extra = cc.get("extra")
        if isinstance(extra, dict):
            if isinstance(extra.get("originalContent"), dict):
                extra["originalContent"]["text"] = prompt
            if isinstance(extra.get("modelConfig"), dict):
                extra["modelConfig"]["key"] = model
                if mc is not None:
                    extra["modelConfig"]["is_reasoning"] = mc["is_reasoning"]

    return out


def _build_session(account: dict, access_token: str) -> cosy.Session:
    """由账号凭证构建 cosy 会话（uid 已知时按 uid 派生指纹）。"""
    cred = account.get("_cred") or {}
    uid = str(account.get("uid") or cred.get("uid") or "")
    info = {}
    if not uid:
        try:
            info = oauth.fetch_userinfo(access_token)
        except Exception:
            info = {}
        uid = oauth._resolve_user_id(info)
    identity = cosy.AuthIdentity(
        name=str(info.get("name") or cred.get("name") or account.get("name") or ""),
        aid=uid, uid=uid,
        user_type=str(info.get("userType") or cred.get("userType")
                      or "personal_standard"),
        security_oauth_token=access_token,
        refresh_token=str(cred.get("refreshToken") or ""),
    )
    return transport.build_session(identity, uid, access_token)


def _relogin(account: dict) -> bool:
    """401 lapsed 后的续期（上游 ask() 的 relogin，index.mjs L3534-3545）。

    Qoder 的 device token 约 30 天过期，401（且无业务码）常只是 token 到期：
    上游在对外报 401 前先 relogin 一次并**原样重发**。这里用账号的
    refreshToken 换新 device token 并落库；成功返回 True，调用方重建会话
    后重发一次。只续期这一次，重发仍 401 才按登录失效上抛（池层冷却语义
    不变——本函数只工作在平台 proxy 层）。
    """
    cred = account.get("_cred") if isinstance(account.get("_cred"), dict) else {}
    if not str(cred.get("refreshToken") or ""):
        return False
    client = None
    try:
        from ...services.checkin_service import make_client
        client = make_client(account)
    except Exception:
        client = None
    if client is None:
        # 数据库/服务不可用（离线场景、测试）：退化为内存内刷新，不落库
        try:
            from .client import QoderClient
            client = QoderClient(dict(cred))
        except Exception:
            return False
    # refresh_now：401 可能发生在 expiresAt 之前，必须强制刷新；同时走单飞锁
    # 与继任者缓存，避免把一次性 refreshToken 重复消费掉。
    try:
        if not client.refresh_now():
            return False
    except Exception:
        return False
    account["_cred"] = client.cred
    return True


def _renewed_token(account: dict, fallback: str) -> str:
    """续期后的 device token（_cred 已被 _relogin 更新；取不到回退旧值）。"""
    cred = account.get("_cred") if isinstance(account.get("_cred"), dict) else {}
    tok = str(cred.get("deviceToken") or "")
    return tok or fallback


async def _release_queue(account: dict, session: cosy.Session, model: str,
                         payload: dict, started_at: float) -> None:
    """10605 排队后 best-effort 释放上游租约（``ask/finish``）。

    magpie ``queueFinish`` 同款：body 先序列化 ``{model_key, request_set_id,
    user_id, time_consumed}`` 成字符串，再套 ``{payload, encodeVersion:"1"}``
    编码；超时约 3s，失败静默（不影响已经返回给客户端的答复）。
    """
    request_set_id = str(payload.get("request_set_id") or "")
    if not request_set_id:
        return
    try:
        inner = json.dumps({
            "model_key": model,
            "request_set_id": request_set_id,
            "user_id": session.identity.uid,
            "time_consumed": max(0, int((time.monotonic() - started_at) * 1000)),
        }, ensure_ascii=False, separators=(",", ":"))
        outer = json.dumps({"payload": inner, "encodeVersion": "1"},
                           ensure_ascii=False, separators=(",", ":"))
        wire = cosy.encode(outer.encode("utf-8"))
        headers = _sign_headers(
            session, wire, cosy.path_sig_from(region.QUEUE_FINISH_URL),
            "application/json", model_key=model,
            model_source=_model_source(payload))
        await http.get_client().post(
            region.QUEUE_FINISH_URL, content=wire.encode("utf-8"),
            headers=headers, timeout=3.0)
    except Exception:
        pass


async def stream_chat(account: dict, body: dict, access_token: str,
                      model_meta: dict | None = None):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    - 未输出任何内容前遇错误 → 抛 ``UpstreamError``，由 service 换号/冷却；
    - 已输出内容后遇错误 → 注入错误帧 + [DONE]（HTTP 200 无法再改状态）；
    - 10605 排队（isQueued）→ 按 retryAfterSeconds 延时后**同 payload 重发**
      （request_set_id 不变即可入列；每次重试重新签名，最多 10 次）。
    """
    payload = prepare_body(body, body.get("model") or "")
    model = payload.get("model_config", {}).get("key") or "auto"
    session = _build_session(account, access_token)
    path_sig = cosy.path_sig_from(region.CHAT_STREAM_URL)

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    emitted = False
    saw_done = False
    usage = None

    import asyncio as _asyncio
    attempts = 0
    relogged = False  # 401 lapsed 已续期重发过一次（上游 ask() 的 relogin 语义）
    queued = False
    queue_started = time.monotonic()
    client = http.get_client()
    while True:
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        body_str = cosy.encode(plain)
        headers = _sign_headers(session, body_str, path_sig, "text/event-stream",
                                model_key=model, model_source=_model_source(payload))
        retry_after = None
        async with client.stream("POST", region.CHAT_STREAM_URL,
                                 content=body_str.encode("utf-8"), headers=headers,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                st, msg = translate_http_failure(resp.status_code, raw)
                # max_tokens 超模型上限（400 带 Range 文案，0.2.63 reclamp）：
                # 记住该模型上限、钳小请求体，同 payload 原样重发一次。这是
                # 请求侧问题（与账号无关），不冷却、不换号。
                if st == 400 and not relogged \
                        and _reclamp_from_error(payload, msg, model):
                    continue
                # 无业务码的 401（登录失效）：先续期一次原样重发，重发仍 401
                # 才上抛（translate_http_failure 只把无业务码的 401/403 归 401）。
                # 续期是同步 HTTP + 落库（最长可达上游超时），放线程池，
                # 否则刷新期间整个事件循环被冻住，其它用户的流也一起卡。
                if st == 401 and not relogged                         and await asyncio.to_thread(_relogin, account):
                    access_token = _renewed_token(account, access_token)
                    session = _build_session(account, access_token)
                    relogged = True
                    continue
                raise UpstreamError(st, msg)
            async for _event, data in http.iter_sse(resp):
                line = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                for chunk in _iter_inner_chunks(line):
                    inner = chunk.get("_inner")
                    if chunk.get("_queue"):
                        # 排队不属账号故障，不 note_error；尚未输出才可能排队
                        if emitted:
                            raise UpstreamError(429, chunk["_error"])
                        attempts += 1
                        if not queued:
                            queued = True
                            queue_started = time.monotonic()
                        if attempts >= 10:
                            raise UpstreamError(503, chunk["_error"])
                        retry_after = min(max(float(chunk.get("_retry") or 2.0),
                                              0.5), 30.0)
                        break
                    if chunk.get("_error") is not None:
                        err = chunk["_error"]
                        # 信封错误带真实上游状态（如 418/5xx）：透传，否则被当成
                        # 200 业务码，可能落 ERR_NONE 而既不冷却也不复检。
                        err_status = int(chunk.get("_status") or 200)
                        if not emitted:
                            if err_status == 401 and not relogged                                     and await asyncio.to_thread(_relogin, account):
                                access_token = _renewed_token(account, access_token)
                                session = _build_session(account, access_token)
                                relogged = True
                                retry_after = 0.0  # 立即重发（走外层 while）
                                break
                            raise UpstreamError(err_status, err)
                        account["_stream_error"] = err[:300]
                        try:
                            from ...services.proxy import pool as _pool
                            _pool.note_error(account["id"],
                                             _pool.classify(err_status, err, platform="qoder"),
                                             platform=account.get("platform", ""),
                                             user_id=account.get("user_id", ""),
                                             model=str(body.get("model") or ""))
                        except Exception:
                            pass
                        yield ('event: error\ndata: '
                               + json.dumps({"error": {"message": err}},
                                            ensure_ascii=False) + '\n\n')
                        yield "data: [DONE]\n\n"
                        saw_done = True
                        break
                    if inner is None:
                        continue
                    if inner.get("usage"):
                        usage = inner["usage"]
                        account["_stream_usage"] = usage
                    for choice in inner.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if not (delta.get("content") or delta.get("reasoning_content")
                                or delta.get("tool_calls")):
                            continue
                        out = {"id": cid, "object": "chat.completion.chunk",
                               "created": int(time.time()), "model": model,
                               "choices": [{"index": 0, "delta": delta,
                                            "finish_reason": None}]}
                        if usage:
                            out["usage"] = usage
                            usage = None
                        emitted = True
                        yield f"data: {json.dumps(out, ensure_ascii=False)}\n\n"
                if saw_done or retry_after is not None:
                    break
            if saw_done or retry_after is not None:
                break
        if retry_after is None:
            if queued:
                await _release_queue(account, session, model, payload, queue_started)
            return
        await _asyncio.sleep(retry_after)

    if not saw_done:
        finish = "tool_calls" if not emitted else "stop"
        done = {"id": cid, "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
        if account.get("_stream_usage"):
            done["usage"] = account["_stream_usage"]
        yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


def _model_source(payload: dict) -> str:
    """取 model_config.source（模板默认 ``system``）。"""
    mc = payload.get("model_config")
    if isinstance(mc, dict):
        src = mc.get("source")
        if isinstance(src, str) and src:
            return src
    return "system"


def _sign_headers(session: cosy.Session, body_str: str, path_sig: str,
                  accept: str, model_key: str = "",
                  model_source: str = "system") -> dict:
    """生成与 ``body_str`` 严格一致的 cosy 签名头。

    签名串包含 body，必须与真实发送的 body 完全一致；payloadB64/date/sig 同源生成。
    ``x-model-key`` / ``x-model-source`` 与参考实现一致（上游据此路由/计费）。
    """
    payload_b64 = session.build_payload_b64()
    date = str(cosy.unix_sec())
    bearer = session.compose_bearer(payload_b64, cosy.sign_request(
        payload_b64, session.cosy_key, date, body_str, path_sig))
    h = {
        "cosy-data-policy": "agree",
        "content-type": "application/json",
        "cosy-machinetype": session.machine_type,
        "cosy-clienttype": region.COSY_CLIENT_TYPE,
        "cosy-date": date,
        "cosy-user": session.identity.uid,
        "cosy-key": session.cosy_key,
        "cache-control": "no-cache",
        "accept": accept,
        "authorization": bearer,
        "cosy-version": cosy.COSY_VERSION,
        "cosy-machineid": session.machine_id,
        "cosy-machinetoken": session.machine_token,
        "login-version": "v2",
        "user-agent": "Qoder/3.8.0 (Windows NT 10.0; Win64; x64)",
        "cosy-scene": "assistant",
        "cosy-business-product": "ide",
        "cosy-business-type": "agent",
    }
    if model_key:
        h["x-model-key"] = model_key
        h["x-model-source"] = model_source or "system"
    return h


# 业务码 → HTTP 状态映射（对齐 magpie packages/qoder：quota→429、request→400、
# upstream→502）。此前这些码一律落 ERR_NONE，额度耗尽的账号既不冷却也不换号。
_QUOTA_CODES = {110, 112, 113, 114, 115, 116, 117, 118, 119, 122}
_REQUEST_CODES = {406, 416, 430, 80411, 80412, 100400, 100401, 100403}
_UPSTREAM_FAILED_MARK = "error in upstream response"


def _queue_state(inner) -> tuple[bool, float]:
    """10605/外层包裹里的排队状态（magpie #167：message 本身是含
    isQueued/serviceAvailable/retryAfterSeconds 的 JSON 时视为队列态）。"""
    cands = [inner]
    if isinstance(inner, dict) and isinstance(inner.get("message"), str):
        try:
            parsed = json.loads(inner["message"])
            if isinstance(parsed, dict):
                cands.append(parsed)
        except (ValueError, TypeError):
            pass
    for c in cands:
        if isinstance(c, dict) and ("isQueued" in c or "serviceAvailable" in c):
            try:
                retry = float(c.get("retryAfterSeconds") or 0)
            except (TypeError, ValueError):
                retry = 0.0
            return True, retry
    return False, 0.0


#: 模型清单不载 output 上限时的兜底（上游 0.2.63 OUTPUT_CAPS）：Qoder CN 的
#: QoDuck（lmodel）对超限 max_tokens 回 400
#: ``Error in upstream response: Range of max_tokens should be [1, 131072]``，
#: 与账号无关（plugins#822）——客户端要 DeepSeek 的 384K 输出会每次被拒、
#: 每次都白冷却一个账号。
_OUTPUT_CAPS = {"lmodel": 131072}
#: 被拒时从错误文案学到的上限（上游 LEARNED_CAPS，按模型 key 记忆）。
_LEARNED_CAPS: dict[str, int] = {}
_MAX_TOKENS_RANGE = re.compile(
    r"\brange of max_tokens should be \[\s*(\d+)\s*,\s*(\d+)\s*\]", re.IGNORECASE)


def _output_cap(entry: dict | None, model_key: str) -> int:
    """该模型接受的最大 max_tokens，0 = 未知（上游 outputCap 语义）。

    优先级：被拒文案学到的（Qoder 自己的话）> 清单条目的
    max_output_tokens/maxOutputTokens > 静态兜底表。
    """
    def _n(v) -> int:
        return v if isinstance(v, int) and v > 0 else 0
    config = entry.get("config") if isinstance(entry, dict) else None
    config = config if isinstance(config, dict) else {}
    return (_n(_LEARNED_CAPS.get(model_key))
            or _n(config.get("max_output_tokens"))
            or _n(config.get("maxOutputTokens"))
            or _n((entry or {}).get("max_output_tokens"))
            or _n(_OUTPUT_CAPS.get(model_key)))


def _clamp_max_tokens(body: dict, entry: dict | None, model_key: str) -> None:
    """parameters.max_tokens 钳到模型上限（上游 qoderBody 语义：请求要得更低
    就照发，要得更高钳到上限；未知上限不动）。"""
    params = body.get("parameters")
    if not isinstance(params, dict):
        return
    asked = params.get("max_tokens")
    if not isinstance(asked, int) or asked <= 0:
        return
    cap = _output_cap(entry, model_key)
    if cap > 0 and asked > cap:
        params["max_tokens"] = cap


def _reclamp_from_error(body: dict, msg: str, model_key: str) -> bool:
    """错误文案携带 max_tokens 合法区间时：记住该模型上限并把本次请求体
    钳过去（上游 reclamp 语义，调用方同 payload 原样重发一次）。"""
    m = _MAX_TOKENS_RANGE.search(msg or "")
    if not m:
        return False
    cap = int(m.group(2))
    params = body.get("parameters") if isinstance(body.get("parameters"), dict) else None
    if params is None or not (isinstance(params.get("max_tokens"), int)
                              and params["max_tokens"] > cap):
        return False
    if model_key:
        _LEARNED_CAPS[model_key] = cap
    params["max_tokens"] = cap
    return True


def translate_http_failure(status: int, text: str) -> tuple[int, str]:
    """HTTP 层失败 -> (归一状态, 文案)，语义对齐 magpie failure()。

    HTTP 401/403 只要带 quota/queue/request/upstream 业务码，就按**业务码**语义
    归类（110->429、406->400、10605->503）；只有无业务码的 401/403 才算登录失效
    （magpie #98：排队的 10605 曾以 403 下发，被误读成「请重新登录」）。
    """
    status = status if 400 <= status <= 599 else 502
    msg = (text or "").strip()
    code = ""
    j = None
    try:
        j = json.loads(msg)
    except (ValueError, TypeError):
        j = None
    if isinstance(j, dict):
        outer = j.get("code")
        outer = "" if outer is None else str(outer)
        queue_wait = None
        if outer in ("", "401", "403") and isinstance(j.get("message"), str):
            try:
                inner = json.loads(j["message"].strip())
                if isinstance(inner, dict) and str(inner.get("code")) == "10605":
                    j = inner
                    try:
                        queue_wait = float(inner.get("retryAfterSeconds") or 0) or None
                    except (TypeError, ValueError):
                        queue_wait = None
            except (ValueError, TypeError):
                pass
        code = "" if j.get("code") is None else str(j.get("code"))
        _queue_retry = queue_wait
        if j.get("message"):
            msg = str(j["message"])
    if code == "10605":
        return 503, f"Qoder is busy; try again in {_queue_retry or 30:g}s"
    if code and code.isdigit() and int(code) in _QUOTA_CODES:
        return 429, "usage limit reached: " + msg
    if code and code.isdigit() and int(code) in _REQUEST_CODES:
        return 400, f"Qoder refused the request ({code}): " + msg
    if _UPSTREAM_FAILED_MARK in msg.lower():
        return 502, msg
    if status in (401, 403):
        said = f" (Qoder said {status}: {msg[:300]})" if msg else ""
        return 401, "the sign-in lapsed - sign in again" + said
    if status == 429 or "quota" in msg.lower():
        return 429, "usage limit reached: " + msg
    return status, msg


def _iter_inner_chunks(line):
    """把一行 SSE data 解包为内层 chunk 列表。

    上游帧：``{"headers":{...},"body":"<内层 JSON 字符串>","statusCodeValue":200}``。
    返回 [{'_inner': dict} | {'_error': str, '_status': int}]；非信封/无法解析时产出空。

    ``_status`` 是**信封** ``statusCodeValue``（信封错误带真实上游状态，如 418/5xx）。
    必须透传：上游把 provider/额度故障包在 200 信封里，若一律按 200 归类，很多错误
    会落到 ``classify`` 的 ``ERR_NONE``，账号既不冷却也不复检。
    """
    line = (line or "").strip()
    if not line or line == "[DONE]":
        return
    try:
        wrapper = json.loads(line)
    except (ValueError, TypeError):
        return
    if not isinstance(wrapper, dict):
        return
    status = wrapper.get("statusCodeValue")
    if status is not None:
        try:
            status_int = int(status)
        except (TypeError, ValueError):
            status_int = 502
        if status_int != 200:
            detail = wrapper.get("body")
            if not isinstance(detail, str) or not detail:
                detail = json.dumps(wrapper, ensure_ascii=False)[:400]
            yield {"_error": detail, "_status": status_int}
            return
    inner_raw = wrapper.get("body")
    if not isinstance(inner_raw, str) or not inner_raw:
        return
    try:
        inner = json.loads(inner_raw)
    except (ValueError, TypeError):
        return
    if not isinstance(inner, dict):
        return
    code = inner.get("code")
    if code not in (None, 0, "0", ""):
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = -1
        msg = str(inner.get("message") or inner)
        err = json.dumps({"code": code, "message": msg}, ensure_ascii=False)
        # 队列限流（10605）：解析排队状态（嵌套解包，magpie #167），交给调用方
        # 延时重发；解析不出队列态则按 429 透传（qoder2api-hub issue #69）。
        if code_int == 10605 or "resource_limit" in msg.lower():
            queued, retry = _queue_state(inner)
            if queued:
                yield {"_queue": True, "_retry": retry, "_error": err}
            else:
                yield {"_error": err, "_status": 429}
            return
        # 额度码 → 429（软限流：冷却 + 换号，绝不硬禁用）
        if code_int in _QUOTA_CODES:
            yield {"_error": err, "_status": 429}
            return
        # 请求造型码 → 400（客户端侧问题，换号无用，透传 4xx）
        if code_int in _REQUEST_CODES:
            yield {"_error": err, "_status": 400}
            return
        # 上游 provider 故障 → 502（服务侧短冷却）
        if _UPSTREAM_FAILED_MARK in msg.lower():
            yield {"_error": err, "_status": 502}
            return
        yield {"_error": err}
        return
    yield {"_inner": inner}


async def collect_chat(account: dict, body: dict, access_token: str,
                       model_meta: dict | None = None) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。含 10605 队列等待重发。"""
    payload = prepare_body(body, body.get("model") or "")
    model = payload.get("model_config", {}).get("key") or "auto"
    session = _build_session(account, access_token)
    path_sig = cosy.path_sig_from(region.CHAT_STREAM_URL)

    content, reasoning = [], []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}   # 上游 index → 槽位（见 _merge_tool_call）
    tool_slots = [0]
    finish_reason = "stop"
    usage = None

    import asyncio as _asyncio
    attempts = 0
    relogged = False  # 401 lapsed 已续期重发过一次（上游 ask() 的 relogin 语义）
    queued = False
    queue_started = time.monotonic()
    client = http.get_client()
    while True:
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        body_str = cosy.encode(plain)
        headers = _sign_headers(session, body_str, path_sig, "text/event-stream",
                                model_key=model, model_source=_model_source(payload))
        retry_after = None
        async with client.stream("POST", region.CHAT_STREAM_URL,
                                 content=body_str.encode("utf-8"), headers=headers,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                st, msg = translate_http_failure(resp.status_code, raw)
                # 无业务码的 401（登录失效）：先续期一次原样重发，重发仍 401
                # 才上抛（与 stream_chat 同语义）。刷新同步，放线程池。
                if st == 401 and not relogged                         and await asyncio.to_thread(_relogin, account):
                    access_token = _renewed_token(account, access_token)
                    session = _build_session(account, access_token)
                    relogged = True
                    continue
                raise UpstreamError(st, msg)
            async for _event, data in http.iter_sse(resp):
                line = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                for chunk in _iter_inner_chunks(line):
                    if chunk.get("_queue"):
                        attempts += 1
                        if not queued:
                            queued = True
                            queue_started = time.monotonic()
                        if attempts >= 10:
                            raise UpstreamError(503, chunk["_error"])
                        retry_after = min(max(float(chunk.get("_retry") or 2.0), 0.5), 30.0)
                        break
                    if chunk.get("_error") is not None:
                        err_status = int(chunk.get("_status") or 200)
                        if err_status == 401 and not relogged                                 and await asyncio.to_thread(_relogin, account):
                            access_token = _renewed_token(account, access_token)
                            session = _build_session(account, access_token)
                            relogged = True
                            retry_after = 0.0  # 立即重发（走外层 while）
                            break
                        raise UpstreamError(err_status, chunk["_error"])
                    inner = chunk.get("_inner")
                    if inner is None:
                        continue
                    if inner.get("usage"):
                        usage = inner["usage"]
                    for choice in inner.get("choices") or []:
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
            if retry_after is None:
                break
        await _asyncio.sleep(retry_after)

    if queued:
        await _release_queue(account, session, model, payload, queue_started)
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        if not message["content"]:
            message["content"] = None
        finish_reason = "tool_calls"
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    """流式 tool_call 片段聚合（同 index 新 id = 新调用，plugins#930 语义）。

    Qoder Ultimate 在同一 ``tool_calls[].index`` 上连发两个各带 id 的原生
    调用；旧逻辑按 index 聚合会把第二个的 arguments 拼进第一个，产出
    ``{"a"}{"b"}`` 坏 JSON。槽位与上游 index 分离，``store`` key 编码
    ``index * 10000 + 槽内序``，排序输出时新调用跟在同 index 前一个后面。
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


# ---------------------------------------------------------------------------
# 同步模型清单（供 catalog 同步上下文）
# ---------------------------------------------------------------------------
def fetch_models_sync(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型（同步，供 catalog 用）。异常抛 UpstreamError。"""
    from .client import _parse_models
    session = _build_session(account, access_token)
    try:
        resp = transport.fetch_model_list_raw(session)
    except transport.CosyError as e:
        raise UpstreamError(e.status or 502, e.body or str(e)) from e
    models = _parse_models(resp)
    if not models:
        raise UpstreamError(200, "models api returned empty list")
    # 注册进条目缓存：prepare_body 现造 model_config 的数据源
    register_models(models)
    return models


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {str(body)[:200]}")
