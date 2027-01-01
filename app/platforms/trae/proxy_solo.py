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
import re
import time
import uuid

import httpx

from ... import config
from . import proxy_v5
from .device import derive_device
from .wire import (FUNCTIONS as _WIRE_FUNCTIONS, UpstreamError,
                   context_length_error, is_overlong_error, is_refused_4011)
from ...services.proxy import http

AGENT_BASE = "https://trae-api-cn.mchost.guru"
CHAT_URL = f"{AGENT_BASE}/api/agent/v3/llm_utils_chat"
MODELS_URL = f"{AGENT_BASE}/api/ide/v1/get_detail_param"
# 五 function 模型面（上游 SITES["trae-cn"].functions，magpie trae index.mjs
# L77）：SOLO 列表不再是唯一来源——chat_v3/solo_agent 等各有独占模型
# （deepseek-v4.1-flash 就先上在 TRAE agent，plugins#681）。列表与 v5 共用。
FUNCTIONS = list(_WIRE_FUNCTIONS)
BATCH_MODELS_URL = f"{AGENT_BASE}/api/ide/v1/batch_get_detail_param"

APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
# 版本门控：Trae 只把新模型提供给足够新的客户端（magpie 实证 4 月版 IDE 拿不到
# deepseek-v4.1-flash）。0.1.69/20260917 = TRAE SOLO CN 当前版。
IDE_VERSION = "0.1.69"
IDE_VERSION_CODE = "20260917"
# forward 缺省 FUNCTION 保留 solo_work_lite（向后兼容；对话按模型条目记录的
# listed_by function 问，见 _chat_functions）
FUNCTION = "solo_work_lite"
DEVICE_BRAND = "Apple"
OS_VERSION = "macOS 15.7.4"
UA = f"Trae/{IDE_VERSION}"

# 模型/职能不匹配的故障码（上游 wrongFunction，index.mjs L2859-2860）：
# 这个 function 不认识该模型/没这个能力，换一个 function 重问。
_WRONG_FUNCTION_CODES = {"4001", "4023", "1005"}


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


def _message_text(content) -> str:
    """消息 content 的纯文本（str 直取；块数组取 text 块拼接）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                parts.append(b["text"])
        return "".join(parts)
    return ""


def _normalize_tools(obj: dict, moonshot: bool = False) -> None:
    """tools 归一化：parameters 打包为上游要的 JSON 字符串。

    ``moonshot``：Kimi/Moonshot 模型时先在 schema 上补类型/解引用（副本语义
    由 prepare_body 的整体深拷贝保证），否则 4027 "type is not defined" 会
    拒掉整个请求（见 moonshot_schema 注释）。
    """
    tools = obj.get("tools")
    if not isinstance(tools, list) or not tools:
        return
    # 同一次请求的工具共享一份 schema 重写预算（上游 nativeTools 建一份传进来）
    room = _ms_schema_room() if moonshot else None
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
            if moonshot:
                moonshot_schema(params, room)
            fn["parameters"] = json.dumps(params, ensure_ascii=False)
        out.append(item)
    if out:
        obj["tools"] = out
    else:
        obj.pop("tools", None)


# ---------------------------------------------------------------------------
# Moonshot（Kimi）工具 schema 重写（上游 moonshotSchema，magpie trae
# index.mjs L1247-1373 的逐条移植）。
#
# Kimi 按 自家 "moonshot flavored json schema" 校验 tools，违规**拒整个请求**
# （Trae 回 code 4027 "tool call failed: Invalid request: tools.function.
# parameters is not a valid moonshot flavored json schema, details: <At path
# '…': type is not defined>"）。它容不下的、而 JSON Schema 允许且客户端会发
# 的形态：enum/const 无 type（Claude Code 的工具常这样）、$ref 与 type 并存、
# type 与 anyOf 并存。Trae 原样透传 tools，所以这里替它重写——仅对
# /kimi|moonshot/i 模型、在请求体副本上改；Kimi 本来就能吃的 schema 一字不动。
# ---------------------------------------------------------------------------
_MS_MAP_KEYS = ("properties", "$defs", "definitions", "dependentSchemas",
                "patternProperties")
_MS_SUB_KEYS = ("items", "additionalProperties", "contains", "propertyNames",
                "not", "if", "then", "else", "allOf", "anyOf", "oneOf",
                "prefixItems", "unevaluatedProperties", "unevaluatedItems",
                "contentSchema")
_MS_ALL_TYPES = ("string", "number", "integer", "boolean", "object",
                 "array", "null")


def is_moonshot_model(name) -> bool:
    """上游 moonshotModel：仅 /kimi|moonshot/i 模型走 schema 重写。"""
    return bool(re.search(r"kimi|moonshot", str(name or ""), re.I))


def _ms_each_schema(node, fn) -> None:
    if isinstance(node, list):
        for v in node:
            _ms_each_schema(v, fn)
        return
    if not isinstance(node, dict):
        return
    fn(node)
    for k in _MS_MAP_KEYS:
        sub = node.get(k)
        if isinstance(sub, dict):
            for v in sub.values():
                _ms_each_schema(v, fn)
    for k in _MS_SUB_KEYS:
        if k in node:
            _ms_each_schema(node.get(k), fn)


def _ms_ref_target(root, ref):
    """JSON Pointer 解引用（#/…，~1/~0 转义还原 + 百分号解码）。"""
    if not isinstance(ref, str) or (ref != "#" and not ref.startswith("#/")):
        return None
    cur = root
    for raw in ref.split("/")[1:]:
        tok = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if tok not in cur:
                return None
            cur = cur[tok]
        elif isinstance(cur, list):
            try:
                cur = cur[int(tok)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _ms_schema_room() -> dict:
    """一次请求的工具共享的重写预算（上游 msSchemaRoom，16M 字符）。

    工具 schema 的 $ref 可以互相指：只限递归深度时，三字段各指下一个 $def 的
    链会按 3 → 9 → 27 倍写出来，2 KB 的 schema 就能吃满内存/卡死进程。
    """
    return {"left": 16 << 20}


def _ms_json_len(v) -> int:
    """JSON.stringify 口径的长度（紧凑、不转义非 ASCII）。"""
    return len(json.dumps(v, ensure_ascii=False, separators=(",", ":")))


def _ms_has_ref_inside(s, work: dict) -> bool:
    """s 里是否含 $ref；复制它要花的长度同样从预算里扣（上游 msHasRefInside）。

    预算耗尽后一律当「含 $ref」——不再展开内联，$ref 原样保留。
    """
    if work["left"] < 0:
        return True
    text = json.dumps(s, ensure_ascii=False, separators=(",", ":"))
    work["left"] -= len(text)
    return work["left"] < 0 or '"$ref"' in text


def _ms_value_type(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, str):
        return "string"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, list):
        return "array"
    return "object"


def _ms_enum_type(vals):
    """enum/const 值集能唯一说出的 type（含 null 时给 [t, "null"]）；说不出给 None。"""
    t, has_null = None, False
    for v in vals:
        vt = _ms_value_type(v)
        if vt == "null":
            has_null = True
            continue
        if vt in ("array", "object"):
            return None
        if t is None or t == vt:
            t = vt
        elif (t == "integer" and vt == "number") or (t == "number" and vt == "integer"):
            t = "number"
        else:
            return None
    if t is None:
        return None
    return [t, "null"] if has_null else t


def _ms_schema_types(root, s, work, depth=0):
    """schema 能说出的 type 集合；说不出给 None（上游 msSchemaTypes）。

    同一 schema 在各 depth 的结论缓存在 work["types"]：分支套分支再经 $ref
    重读会按 6^n 增长，不缓存单个 $def 链就能让一次请求算到超时。
    """
    if depth > 16 or not isinstance(s, dict):
        return None
    known = work["types"].setdefault(id(s), {})
    if depth not in known:
        work["left"] -= 16
        for k in ("type", "enum", "oneOf", "anyOf", "allOf"):
            if isinstance(s.get(k), list):
                work["left"] -= len(s[k])
        known[depth] = (None if work["left"] < 0
                        else _ms_read_types(root, s, work, depth))
    return known[depth]


def _ms_read_types(root, s, work, depth):
    """上游 msReadTypes：按 type / $ref / enum / 组合关键字 / 关键字读 type。"""
    if "type" in s:
        t = s["type"]
        return {str(x) for x in (t if isinstance(t, list) else [t])}
    if "$ref" in s:
        t = _ms_ref_target(root, s["$ref"])
        return None if t is None else _ms_schema_types(root, t, work, depth + 1)
    if isinstance(s.get("enum"), list) or "const" in s:
        vals = [s["const"]] if "const" in s else s["enum"]
        return {_ms_value_type(v) for v in vals}
    for k in ("oneOf", "anyOf", "allOf"):
        if not isinstance(s.get(k), list):
            continue
        ts = set()
        for b in s[k]:
            bt = _ms_schema_types(root, b, work, depth + 1)
            if bt is None:
                if k != "allOf":
                    return None
                continue
            work["left"] -= len(bt)
            ts |= bt
        if ts:
            return ts

    def has(*ks):
        return any(k in s for k in ks)

    if has("properties", "required", "additionalProperties", "patternProperties",
           "minProperties", "maxProperties", "propertyNames",
           "dependentRequired", "dependentSchemas", "unevaluatedProperties"):
        return {"object"}
    if has("items", "prefixItems", "minItems", "maxItems", "uniqueItems",
           "contains", "unevaluatedItems"):
        return {"array"}
    if has("minLength", "maxLength", "pattern", "format", "contentEncoding",
           "contentMediaType"):
        return {"string"}
    if has("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
           "multipleOf"):
        return {"number"}
    return None


def _ms_type_for(root, s, work):
    """上游 msTypeFor：该 schema 应写的 type（单值或列表；说不出/超预算给全类型）。"""
    if isinstance(s.get("enum"), list):
        return _ms_enum_type(s["enum"])
    if "const" in s:
        return _ms_enum_type([s["const"]])
    work["types"] = {}  # 目标可能刚被补过 type，旧结论作废
    ts = set(_ms_schema_types(root, s, work, 0) or ())
    if work["left"] < 0 or not ts:
        return list(_MS_ALL_TYPES)
    if "integer" in ts and "number" in ts:
        ts.discard("integer")
    names = [t for t in _MS_ALL_TYPES if t in ts]
    return names[0] if len(names) == 1 else names


def _ms_with_type(s: dict, typ) -> None:
    """同对象把 type 写在最前（客户端工具本来的键序习惯）。"""
    rest = {k: v for k, v in s.items() if k != "type"}
    s.clear()
    s["type"] = typ
    s.update(rest)


def moonshot_schema(root, room=None) -> bool:
    """对 schema（dict，就地修改）做 Kimi 兼容重写，返回是否改动。

    三遍扫描（与上游一致）：
    1. $ref 与 type 并存：目标无内层 $ref 时内联合并（原键覆盖目标），否则删
       type；type 与 anyOf 并存：删 type。
    2. enum/const 无 type：按值集补 type。
    3. $ref 目标无 type/anyOf/$ref 且非空：按其关键字补 type。

    ``room`` 为同一次请求所有工具共享的预算（上游 nativeTools 建一份传进来；
    None 时新开一份）。单份 schema 最多花自身长度 4 倍加少量富余并计入 room，
    超出后 $ref 旁不再写出 type、目标补 type 按说不出处理（$ref 原样保留）。
    """
    if room is None:
        room = _ms_schema_room()
    changed = False
    n = _ms_json_len(root)
    spare = min(64 * 1024 + 60 * n, room["left"])
    work = {"left": 4 * n + spare, "types": {}}
    mixed = set()  # 说不出单一 type 的目标（id），不再重算

    def pass1(s):
        nonlocal changed
        if "$ref" in s and "type" in s:
            t = _ms_ref_target(root, s["$ref"])
            if isinstance(t, dict) and not _ms_has_ref_inside(t, work):
                own = {k: v for k, v in s.items() if k != "$ref"}
                s.clear()
                s.update(json.loads(json.dumps(t, ensure_ascii=False)))
                s.update(own)
            else:
                del s["type"]
            changed = True
        if isinstance(s.get("anyOf"), list) and "type" in s:
            del s["type"]
            changed = True

    def pass2(s):
        nonlocal changed
        if "type" in s or not (isinstance(s.get("enum"), list) or "const" in s):
            return
        vals = s["enum"] if isinstance(s.get("enum"), list) else [s["const"]]
        t = _ms_enum_type(vals)
        if t is not None:
            _ms_with_type(s, t)
            changed = True

    def pass3(s):
        nonlocal changed
        if not isinstance(s.get("$ref"), str):
            return
        t = _ms_ref_target(root, s["$ref"])
        if (not isinstance(t, dict) or "type" in t or "anyOf" in t
                or "$ref" in t or id(t) in mixed or not t):
            return
        typ = _ms_type_for(root, t, work)
        if typ is not None:
            _ms_with_type(t, typ)
            changed = True
        else:
            mixed.add(id(t))

    _ms_each_schema(root, pass1)
    _ms_each_schema(root, pass2)
    _ms_each_schema(root, pass3)
    room["left"] -= min(spare, max(0, spare - work["left"]))
    return changed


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

    model = str(obj.get("model") or "").strip()
    requested_model = model
    if not model:
        model = "glm-5.2"
    obj["config_name"] = model
    obj["model"] = model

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
            # tool result 无文本必须给占位（上游 traeMessages，index.mjs
            # L1184-1186）：Trae 拒绝空文本的 tool 轮（4027 读成 calls 未被
            # 回答），什么都没打印的工具回 "(no output)"。
            if m.get("role") == "tool" and not _message_text(m.get("content")).strip():
                m["content"] = [{"type": "text", "text": "(no output)"}]

    # reasoning_effort 档位映射：Trae 只认 light/high/extra_high，收到模型没有
    # 的档位名会拒绝（magpie 实证）。OpenAI 常见档位归一：low→light、
    # medium/high→high、xhigh/extra_high→extra_high；未知名直接剥掉（宁缺勿拒）。
    # 「max」档（0.2.33 topsAtXhigh）：Trae CN 的 极高 是 DeepSeek-V4.1-Flash、
    # GLM-5.3、Kimi-K3 这类**没有自带 max 条目**模型的顶格——请求携带 max 且
    # 该模型顶格就是 extra_high 时发 extra_high（路由组里这些模型不再丢 max
    # 档）；模型自带 max 条目的不受影响（max 就是 max）。
    effort = obj.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        low = effort.strip().lower()
        mapped = {"light": "light", "low": "light", "medium": "high",
                  "high": "high", "xhigh": "extra_high",
                  "extra_high": "extra_high", "max": "extra_high"}.get(low)
        if mapped:
            obj["reasoning_effort"] = mapped
        else:
            obj.pop("reasoning_effort", None)

    _normalize_tool_choice(obj)
    # Kimi/Moonshot 模型：工具 schema 先按其 "moonshot flavored json schema"
    # 规则重写（副本已由上方整体深拷贝保证），再打包为字符串
    _normalize_tools(obj, moonshot=is_moonshot_model(model))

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

    # 输出上限按模型目录钳制：超过模型 max_tokens 时上游会静默砍到 2000
    # （magpie entmodels 同款口径）。目录有上限 → min(asked, cap)；没给
    # asked 就用 cap。无 model_name 的旧客户端默认 2000，避免被砍后只剩
    # 极短回复。
    cap = meta.get("max_tokens")
    asked = obj.get("max_tokens")
    asked_ok = isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked > 0
    if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0:
        obj["max_tokens"] = min(int(asked), int(cap)) if asked_ok else int(cap)
    elif not requested_model:
        obj["max_tokens"] = min(int(asked), 2000) if asked_ok else 2000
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

# 五 function 一发的批量请求（上游 batchLists，magpie trae index.mjs
# L3434-3441）：TRAE SOLO CN 的 ai-agent 就是这么问的
BATCH_MODELS_BODY = {
    "functions": FUNCTIONS,
    "agent_type": "",
    "current_config_info": {"config_name": "", "is_custom_model": False},
    "mode_type": 0,
    "access_type": 0,
    "ab_force_vids": "",
    "ab_autotest_advanced_mode": 0,
    "show_custom_model": True,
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
    """拉取账号真实可用模型表——**五 function 并集**（同步，供 catalog 用）。

    对齐上游 liveModels（magpie trae index.mjs L3471-3500）：先按 TRAE SOLO CN
    的 ai-agent 发一发 ``batch_get_detail_param`` 拿全部 function 的清单；
    拿不到（404/无 groups/解析失败）再逐 function ``get_detail_param``——
    一个 function 失败不影响其余，全失败才抛错。SOLO 列表不是唯一来源：
    deepseek-v4.1-flash 就先上在 chat_v3/solo_agent 的清单里（plugins#681）。

    模型由哪个 function 列出记在条目 ``listed_by``（对话按它问，
    wrongFunction 时换 function 重问一次，见 ``_chat_functions``）。
    走 ``http.get_sync_client()``（模块级同步客户端，无事件循环归属）。
    """
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"), stream=False)
    client = http.get_sync_client()

    # 一发批量（上游 batchLists）
    try:
        resp = client.post(BATCH_MODELS_URL, json=BATCH_MODELS_BODY, headers=headers,
                           timeout=http.SHORT_TIMEOUT)
        if resp.status_code < 400:
            groups = _batch_groups(resp.json())
            if groups:
                return _merge_function_models(groups)
    except (httpx.HTTPError, ValueError, UpstreamError):
        pass  # 批量不给力不致命：逐 function 再来

    # 逐 function（上游 listOf）：一个失败留下其余的，全失败才抛
    groups: dict = {}
    first_err = None
    for fn in FUNCTIONS:
        try:
            resp = client.post(MODELS_URL, json={**MODELS_BODY, "function": fn},
                               headers=headers, timeout=http.SHORT_TIMEOUT)
            if resp.status_code >= 400:
                raise UpstreamError(resp.status_code, resp.text)
            try:
                data = resp.json()
            except ValueError as e:
                raise UpstreamError(200, f"models parse: {e}") from e
            groups.update(_single_group(data, fn))
        except (httpx.HTTPError, UpstreamError) as e:
            if isinstance(e, httpx.HTTPError):
                e = UpstreamError(502, f"网络请求失败: {e}")
            first_err = first_err or e
    if not groups:
        raise first_err or UpstreamError(502, "models: no function answered")
    return _merge_function_models(groups)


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


def _single_group(data, fn: str) -> dict:
    """单 function get_detail_param 响应 → {fn: [config,…]}。异常抛 UpstreamError。"""
    if not isinstance(data, dict):
        raise UpstreamError(200, "models: unexpected payload")
    raw = data.get("config_info_list")
    if raw is None and isinstance(data.get("data"), dict):
        raw = data["data"].get("config_info_list")
    if not isinstance(raw, list):
        raise UpstreamError(200, "models: unexpected payload")
    return {fn: [c for c in raw
                 if isinstance(c, dict) and str(c.get("config_name") or "").strip()]}


def _batch_groups(data) -> dict | None:
    """batch_get_detail_param 响应 → {function: [config,…]}；无 groups 给 None。

    上游 batchLists（index.mjs L3442-3453）：取 ``function_configs``（或
    ``data.function_configs``）里每个 function 的 ``config_info_list``，
    只收我们关心的五 function。
    """
    if not isinstance(data, dict):
        return None
    raw = data.get("function_configs")
    if raw is None and isinstance(data.get("data"), dict):
        raw = data["data"].get("function_configs")
    if not isinstance(raw, list):
        return None
    groups: dict = {}
    for g in raw:
        if not isinstance(g, dict):
            continue
        fn = str(g.get("function") or "")
        if fn not in FUNCTIONS or not isinstance(g.get("config_info_list"), list):
            continue
        groups.setdefault(fn, []).extend(
            c for c in g["config_info_list"]
            if isinstance(c, dict) and str(c.get("config_name") or "").strip())
    return groups or None


def _is_chat_model(cfg: dict) -> bool:
    """上游 chatModel（index.mj2 L2868-2883）：清单条目是否是可对话模型。

    剔除 IDE 自带辅助配置（summary / fast_apply / 标题生成等
    ``usage != "chat_completion"``）、被关掉的 ``config_switch === false``、
    自定义模型槽位（``custom_model_*`` 前缀 / ``is_custom_model``，需要先在
    IDE 绑 provider 才能用）与 Auto 路由等对用户不可见的条目
    （``is_invisible_to_user``，CN 站 hidesInvisible）。
    """
    cid = str(cfg.get("config_name") or "")
    if not cid or re.match(r"^custom_model", cid):
        return False
    usage = cfg.get("usage")
    if usage and usage != "chat_completion":
        return False
    if cfg.get("config_switch") is False:
        return False
    if cfg.get("is_custom_model") is True:
        return False
    dc = cfg.get("display_config")
    if isinstance(dc, dict) and dc.get("is_custom_model") is True:
        return False
    if cfg.get("is_invisible_to_user") is True:
        return False
    return True


def _config_name_of(cfg: dict) -> str:
    return str(cfg.get("config_name") or "").strip()


def _display_name_of(cfg: dict) -> str:
    dc = cfg.get("display_config")
    dc = dc if isinstance(dc, dict) else {}
    return str(dc.get("display_name") or cfg.get("display_name")
               or cfg.get("display_model_name") or cfg.get("config_name") or "")


def _dev_model(cfg: dict) -> dict | None:
    """上游 devModel：条目 model_detail_list 里 ``__dev`` 结尾的那个真实模型。"""
    details = cfg.get("model_detail_list")
    if isinstance(details, list):
        for d in details:
            if isinstance(d, dict) and str(d.get("model_name") or "").endswith("__dev"):
                return d
    return None


def _has_levels(cfg: dict) -> bool:
    """条目是否带 reasoning_effort_config（思考档位，worth 的同票打破项）。"""
    rec = cfg.get("reasoning_effort_config")
    return isinstance(rec, dict) and isinstance(rec.get("options"), list) \
        and bool(rec["options"])


def _merge_function_models(groups: dict) -> list[dict]:
    """多 function 清单 → 并集模型条目（chatModel 过滤 + 跨 function 消解）。

    对齐上游 liveModels 的收尾（magpie trae index.mjs L3489-3554）：同一个
    模型多个 function 都列时，挑「最像 Trae 自己会问的那个」——命名
    ``__dev`` 真实模型的条目 > 未错名的条目 > 展示名与多数派一致的条目
    （chat_v3 曾把 deepseek-v4.1-flash 叫成别人的名字，plugins#681；
    Trae 用量页按服务它的那份清单记账）*2，带思考档位的再 +1 打平票。
    条目记录 ``listed_by``＝它入选时的 function。
    """
    per_fn: dict[str, list] = {}
    name_votes: dict[str, dict] = {}
    for fn, cfgs in (groups or {}).items():
        kept = []
        for cfg in cfgs or []:
            if not isinstance(cfg, dict) or not _config_name_of(cfg):
                continue
            if not _is_chat_model(cfg):
                continue
            kept.append(cfg)
            votes = name_votes.setdefault(_config_name_of(cfg), {})
            votes[_display_name_of(cfg)] = votes.get(_display_name_of(cfg), 0) + 1
        per_fn[fn] = kept

    # 展示名多数派（唯一多数才算共识；平票给 ""）
    agreed = {}
    for cid, votes in name_votes.items():
        top = max(votes.values())
        winners = [n for n, c in votes.items() if c == top]
        agreed[cid] = winners[0] if len(winners) == 1 else ""

    def misnamed(fn: str, cfg: dict) -> bool:
        votes = name_votes.get(_config_name_of(cfg)) or {}
        if len(votes) <= 1:
            return False
        name = _display_name_of(cfg)
        return any(_config_name_of(o) != _config_name_of(cfg)
                   and _display_name_of(o) == name for o in per_fn.get(fn) or [])

    def worth(fn: str, cfg: dict) -> int:
        w = ((2 if _dev_model(cfg) else 0)
             + (0 if misnamed(fn, cfg) else 1)
             + (1 if _display_name_of(cfg) == agreed.get(_config_name_of(cfg)) else 0))
        return w * 2 + (1 if _has_levels(cfg) else 0)

    best: dict[str, tuple] = {}
    for fn in FUNCTIONS:
        for cfg in per_fn.get(fn) or []:
            cid = _config_name_of(cfg)
            w = worth(fn, cfg)
            if cid not in best or w > best[cid][0]:
                best[cid] = (w, fn, cfg)
    if not best:
        raise UpstreamError(200, "models api returned empty list")

    out = []
    for fn in FUNCTIONS:  # 按 function 顺序输出，结果稳定
        for cfg in per_fn.get(fn) or []:
            cid = _config_name_of(cfg)
            _, bfn, bcfg = best[cid]
            if bfn != fn:
                continue
            entry = _entry_from_config(bcfg)
            entry["listed_by"] = bfn
            out.append(entry)
    return out


def _entry_from_config(cfg: dict) -> dict:
    """单条 config → 模型条目。除 ``id`` / ``name`` 外，保留上游下发的窗口与
    模式能力字段，供 ``catalog._context_length_for`` 向下游客户端如实上报
    上下文窗口（这些字段此前被丢弃，导致 Trae 窗口只能用硬编码兜底值）：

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
    cid = _config_name_of(cfg)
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

    return entry


def _parse_models(data) -> list[dict]:
    """解析单 function get_detail_param 响应 → 条目列表。异常抛 UpstreamError。

    单 function 情形就是并集管线的一个 group（chatModel 过滤等同样生效）。
    """
    return _merge_function_models(_single_group(data, FUNCTION))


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


def _chat_functions(model_meta: dict | None, default_fn: str = "") -> list[str]:
    """对话要问的 function 序列（主选 + 一个备选）。

    上游（magpie trae index.mjs L3720/L3771）：模型由哪个 function 列出就从
    哪个问（listed_by），不认识该模型的 function 会回 4001/4023/1005
    （wrongFunction），此时换下一个 function 重问。这里按「重问一次」收敛：
    主选 = 模型条目记录的 listed_by（缺省 solo_work_lite），备选 = FUNCTIONS
    里下一个不同的。
    """
    primary = ""
    if isinstance(model_meta, dict):
        primary = str(model_meta.get("listed_by") or "").strip()
    primary = primary or str(default_fn or "").strip() or FUNCTION
    if primary not in FUNCTIONS:
        primary = FUNCTION
    fallback = next((fn for fn in FUNCTIONS if fn != primary), "")
    return [primary] + ([fallback] if fallback else [])


def _wrong_function_error(body: str) -> bool:
    """上游 wrongFunction（index.mjs L2859-2860）：该 function 不接这个模型。"""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return False
    if isinstance(data, dict):
        if str(data.get("code")) in _WRONG_FUNCTION_CODES:
            return True
        err = data.get("error")
        if isinstance(err, dict) and str(err.get("code")) in _WRONG_FUNCTION_CODES:
            return True
    return False


async def stream_chat(account: dict, body: dict, access_token: str,
                      model_meta: dict | None = None):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    ``model_meta`` 为模型目录缓存里的元信息（可选，用于 MAX 模式参数与
    listed_by function）。

    流内 ``event: error``（额度 4008 / 权益 1005 / 限流 4011 等）的处理：
    - 未输出任何内容前：抛 ``UpstreamError``，由 service 换号重试 + 冷却记日志；
    - 已输出内容后：HTTP 200 已发给下游无法改状态，注入错误事件 + [DONE] 收尾，
      并顺带把账号标记为对应错误（能冷却就冷却，避免继续被选中）。
    - 错误是 wrongFunction（4001/4023/1005，function 不接该模型）且还没输出
      内容：换下一个 function 重问一次（对话按模型条目记录的 function 问）。
    """
    try:
        async for chunk in proxy_v5.stream_chat(account, body, access_token, model_meta):
            yield chunk
        return
    except proxy_v5.V5Unavailable:
        pass  # 上游没有 v5 端点：回退 v3 协议
    except UpstreamError as e:
        if not is_refused_4011(e):
            raise
        # v5/generate 的 4011 access_rejected：改走官方客户端的 agent task
        from . import proxy_work
        async for chunk in proxy_work.stream_task_chat(account, body, access_token, model_meta):
            yield chunk
        return
    payload = prepare_body(body, model_meta)
    fns = _chat_functions(model_meta, payload.get("function"))
    for attempt, fn in enumerate(fns):
        payload["function"] = fn
        gen = _stream_once(account, payload, access_token)
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:  # pragma: no cover - 上游空流兜底
            return
        except UpstreamError as e:
            if attempt + 1 < len(fns) and _wrong_function_error(e.body):
                continue
            raise
        yield first
        async for chunk in gen:
            yield chunk
        return


async def _stream_once(account: dict, payload: dict, access_token: str):
    """单次流式请求（function 已定）：SSE → OpenAI chunk。"""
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
                    if is_overlong_error(code, msg):
                        raise context_length_error(msg, code)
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
                                     user_id=account.get("user_id", ""),
                                     model=str(model or ""))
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
    """非流式：聚合 SOLO SSE 为单个 chat.completion（``model_meta`` 同流式）。

    wrongFunction（4001/4023/1005）时换下一个 function 重问一次（与流式一致）。
    """
    try:
        return await proxy_v5.collect_chat(account, body, access_token, model_meta)
    except proxy_v5.V5Unavailable:
        pass  # 上游没有 v5 端点：回退 v3 协议
    except UpstreamError as e:
        if not is_refused_4011(e):
            raise
        from . import proxy_work
        return await proxy_work.collect_task_chat(account, body, access_token, model_meta)
    payload = prepare_body(body, model_meta)
    fns = _chat_functions(model_meta, payload.get("function"))
    last_err = None
    for attempt, fn in enumerate(fns):
        payload["function"] = fn
        try:
            return await _collect_once(account, payload, access_token)
        except UpstreamError as e:
            last_err = e
            if attempt + 1 < len(fns) and _wrong_function_error(e.body):
                continue
            raise
    raise last_err  # pragma: no cover - fns 恒非空


async def _collect_once(account: dict, payload: dict, access_token: str) -> dict:
    """单次非流式请求（function 已定）：聚合 SOLO SSE。"""
    uid = str(account.get("uid") or "")
    headers = build_headers(access_token, uid, account.get("_cred"))
    model = payload.get("config_name") or ""

    content, reasoning = [], []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}   # 上游 index → 槽位（见 _merge_tool_call）
    tool_slots = [0]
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
                    _merge_tool_call(tool_calls, call, tool_open, tool_slots)
            elif event == "token_usage":
                usage = data
            elif event == "done":
                finish_reason = data.get("finish_reason") or "stop"
            elif event == "error":
                if is_overlong_error(data.get("code"), data.get("message")):
                    raise context_length_error(data.get("message") or "", data.get("code"))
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


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    """流式 tool_call 片段聚合（同 index 新 id = 新调用，plugins#930 语义）。

    上游同 ``index`` 带新 id 的片段是另一个调用；槽位与 index 分离，
    ``store`` key 编码 ``index * 10000 + 槽内序``，排序输出时新调用跟在
    同 index 前一个后面。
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
