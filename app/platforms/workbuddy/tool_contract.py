"""WorkBuddy 上游「请求契约」规整：工具调用配对、arguments 序列化、tools schema。

上游（腾讯 CodeBuddy / WorkBuddy，GLM/Kimi/MiniMax/DeepSeek 统一网关）对 OpenAI
请求体的容忍度远低于规范，任何一处不合它的 Go 结构体或状态机校验，整个请求就
400，且**同一条对话的后续每一轮都会重复失败**（客户端重放同一段坏历史）。

本模块只做「把合法的 OpenAI 请求改写成上游能接受、语义不变的形式」，不碰业务
逻辑、不猜模型意图。每条规则都对应一个实测过的上游错误码：

- ``11148`` tool_call_sequence_broken：tool_calls 与其 tool 结果必须**紧邻且配对**。
  客户端把并行批次拆成多条 assistant、或把结果被别的消息（如 Codex 的
  image_resize_notice）隔开、或某个调用失败后永远没有结果，都会命中。
  实测线上 119/234 次 workbuddy 请求因此失败（见 2026-10-22 修复记录）。
  → :func:`merge_adjacent_tool_calls` / :func:`repack_tool_result_blocks`
    / :func:`cleanup_orphan_tool_calls`
- ``11101`` 参数反序列化失败：``function.arguments`` 必须是**字符串**（传 dict 直接炸）、
  ``stop`` 必须是 ``[]string``（传单个字符串炸）。
  → :func:`normalize_tool_arguments` / :func:`normalize_stop`
- ``11129`` invalid function parameters：``parameters`` 必须是 ``type:object`` 且带
  ``properties`` 字典、``required`` 是字符串数组、类型只能用 JSON Schema 合法值。
  → :func:`normalize_tools`
- ``11128`` 渠道/角色校验：只认 system / user / assistant / tool，OpenAI 新版的
  ``developer`` 角色要降级成 ``system``。
  → :func:`normalize_roles`
- 字段名翻译（非报错驱动，magpie systemOn/asReasoning 实测依据）：上游只认
  ``max_tokens``、丢弃 ``reasoning_content``（只认 assistant 的 ``reasoning``）。
  → :func:`translate_upstream_names`

设计约束（与项目既有风格一致）：
- **纯函数**，不发网络、不读配置、不打日志，可离线单测（见 ``.verify/verify_workbuddy_tool_repair.py``）；
- 每个修复函数返回 ``(新对象, 是否有改动)`` 或就地改，调用方据此判断要不要记日志；
- 顺序有依赖：先合并拆散批次，再重排结果块，最后清孤儿（见 :func:`repair_messages`）。
"""
import json

# JSON Schema 合法的 type 取值（上游按此白名单校验，别名先映射再判定）
_SCHEMA_TYPE_ALIASES = {
    "str": "string",
    "text": "string",
    "int": "integer",
    "bool": "boolean",
    "dict": "object",
    "list": "array",
    "float": "number",
}
_SCHEMA_VALID_TYPES = frozenset(
    {"string", "number", "integer", "boolean", "array", "object", "null"})
# 值为 None 时上游会拒绝的元数据字段（它先反序列化成指针再校验非空）
_SCHEMA_NULLABLE_DROP = ("description", "title", "format", "pattern", "items", "default")
# tool_choice 的合法字符串形态（对象形态在上游会 11101，必须降级）
_TOOL_CHOICE_STRINGS = ("auto", "none", "required")


# ---------------------------------------------------------------------------
# 角色 / stop / tool_choice 等字段级规整
# ---------------------------------------------------------------------------
def normalize_roles(messages):
    """把 ``developer`` 角色降级为 ``system``（上游只认四种角色，否则 11128）。

    语义等价：OpenAI 的 developer 就是 system 的新名字。其余角色原样保留——上游
    对未知角色的报错比默默改写更值得暴露，不做静默兜底。
    """
    if not isinstance(messages, list):
        return messages
    out = []
    changed = False
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "developer":
            item = dict(msg)
            item["role"] = "system"
            out.append(item)
            changed = True
        else:
            out.append(msg)
    return (out if changed else messages), changed


def normalize_stop(body):
    """把 ``stop`` 归一成字符串数组，就地修改 ``body``，返回是否有改动。

    OpenAI 允许 ``stop`` 是单个字符串，上游 Go 结构体定死为 ``[]string``，收到字符串
    报 400 / ``11101``（``cannot unmarshal string into ... []string``）。单字符串与
    单元素数组语义完全一致；空串 / 空数组 / null / 非法类型的实际含义都是「没有
    停止序列」，一律删字段（空值本身同样被判参数不合法）。
    """
    if not isinstance(body, dict) or "stop" not in body:
        return False
    raw = body["stop"]
    if isinstance(raw, str):
        stops = [raw] if raw else []
    elif isinstance(raw, (list, tuple)):
        stops = [s for s in raw if isinstance(s, str) and s]
    elif raw is None:
        stops = []
    else:
        stops = []
    if stops:
        if raw == stops:
            return False
        body["stop"] = stops
        return True
    body.pop("stop", None)
    return True


def normalize_tool_choice(body):
    """把 ``tool_choice`` 降级成上游认的字符串形态，就地修改，返回是否有改动。

    上游把该字段声明为 string，发对象直接 ``11101``。语义映射：
    ``{"type":"function","function":{"name":"x"}}`` → ``"x"``；
    ``auto``/``required``/``none`` 原样；无法识别的对象删字段（交回模型自选）。

    **刻意不删 tools**：``tool_choice=none`` 的语义由字段本身表达就够，删掉工具声明
    会让模型把调用降级成伪 JSON 文本塞进 content，客户端解析不到只能再追问一轮，
    上下文每轮膨胀直到撑爆窗口（参考实现踩过这个坑）。
    """
    if not isinstance(body, dict) or "tool_choice" not in body:
        return False
    raw = body["tool_choice"]
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in _TOOL_CHOICE_STRINGS:
            return False
        body.pop("tool_choice", None)
        return True
    if isinstance(raw, dict):
        typ = str(raw.get("type") or "").strip().lower()
        if typ in ("auto", "none", "required"):
            body["tool_choice"] = typ
            return True
        if typ == "function":
            name = (raw.get("function") or {}).get("name") or raw.get("name") or ""
            body["tool_choice"] = str(name).strip() or "auto"
            return True
    body.pop("tool_choice", None)
    return True


# ---------------------------------------------------------------------------
# function.arguments：必须是字符串
# ---------------------------------------------------------------------------
def normalize_tool_arguments(tool_calls):
    """把每个 ``function.arguments`` 归一成字符串，返回 ``(新列表, 是否有改动)``。

    上游 Go 结构体该字段是 string：客户端传 dict/list 报 ``11101``（``cannot unmarshal
    object into Go struct field ... of type string``）。``None`` 视为无参数（``"{}"``），
    其它非字符串一律 ``json.dumps``。字符串原样保留——它是应用数据，不做任何改写。
    """
    if not isinstance(tool_calls, list):
        return tool_calls, False
    out = []
    changed = False
    for call in tool_calls:
        if not isinstance(call, dict):
            out.append(call)
            continue
        fn = call.get("function")
        if not isinstance(fn, dict):
            out.append(call)
            continue
        raw = fn.get("arguments")
        if isinstance(raw, str):
            out.append(call)
            continue
        item = dict(call)
        fn_copy = dict(fn)
        if raw is None:
            fn_copy["arguments"] = "{}"
        else:
            try:
                fn_copy["arguments"] = json.dumps(raw, ensure_ascii=False)
            except (TypeError, ValueError):
                fn_copy["arguments"] = str(raw)
        item["function"] = fn_copy
        out.append(item)
        changed = True
    return (out if changed else tool_calls), changed


# ---------------------------------------------------------------------------
# tools[].function.parameters：严格 JSON Schema
# ---------------------------------------------------------------------------
def _deep_normalize_schema(schema):
    """递归把 schema 修成上游校验器接受的形式（就地修改）。"""
    if not isinstance(schema, dict):
        return schema

    # 1) 值为 null 的元数据字段上游直接判非法
    for key in [k for k in schema if k in _SCHEMA_NULLABLE_DROP and schema[k] is None]:
        schema.pop(key, None)

    # 2) 类型声明：别名映射 → 非法值剔除；列表形态逐项映射
    if "type" in schema:
        typ = schema["type"]
        if isinstance(typ, str):
            low = typ.strip().lower()
            if low in _SCHEMA_TYPE_ALIASES:
                schema["type"] = _SCHEMA_TYPE_ALIASES[low]
            elif low not in _SCHEMA_VALID_TYPES:
                # 无法识别时按结构推断，推不出就删字段（让上游只看 properties）
                if isinstance(schema.get("properties"), dict):
                    schema["type"] = "object"
                elif "items" in schema:
                    schema["type"] = "array"
                else:
                    schema.pop("type", None)
            else:
                schema["type"] = low
        elif isinstance(typ, list):
            mapped = [_SCHEMA_TYPE_ALIASES.get(str(t).strip().lower(),
                                                 str(t).strip().lower())
                      for t in typ if t]
            if mapped:
                schema["type"] = mapped
            else:
                schema.pop("type", None)
        else:
            schema.pop("type", None)

    # 3) object 必须带 properties 字典（上游按 field 遍历，缺了报 11129）
    if schema.get("type") == "object" or (
            schema.get("type") is None and isinstance(schema.get("properties"), dict)):
        schema.setdefault("type", "object")
        if not isinstance(schema.get("properties"), dict):
            schema["properties"] = {}

    # 4) required：只留非空字符串
    if "required" in schema:
        req = schema["required"]
        if isinstance(req, list):
            cleaned = [str(x) for x in req if x is not None and str(x).strip()]
        elif isinstance(req, str) and req.strip():
            cleaned = [req.strip()]
        else:
            cleaned = []
        if cleaned:
            schema["required"] = cleaned
        else:
            schema.pop("required", None)

    # 5) items：元组形态取第一个 dict，缺失/None 删字段
    if "items" in schema:
        items = schema["items"]
        if isinstance(items, list):
            first = next((it for it in items if isinstance(it, dict)), None)
            schema["items"] = (_deep_normalize_schema(dict(first))
                               if first is not None else {"type": "string"})
        elif isinstance(items, dict):
            _deep_normalize_schema(items)
        else:
            schema.pop("items", None)

    # 6) 递归：properties / $defs / definitions / 组合关键字
    if isinstance(schema.get("properties"), dict):
        for value in schema["properties"].values():
            if isinstance(value, dict):
                _deep_normalize_schema(value)
    for def_key in ("$defs", "definitions"):
        if isinstance(schema.get(def_key), dict):
            for value in schema[def_key].values():
                if isinstance(value, dict):
                    _deep_normalize_schema(value)
    for comb_key in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(comb_key), list):
            for sub in schema[comb_key]:
                if isinstance(sub, dict):
                    _deep_normalize_schema(sub)
    return schema


def _normalize_tool_parameters(fn):
    """保证 ``function.parameters`` 是合法的 object schema（就地修改 fn）。"""
    params = fn.get("parameters")
    if not isinstance(params, dict):
        fn["parameters"] = {"type": "object", "properties": {}}
        return
    fixed = dict(params)
    fixed["type"] = "object"
    if not isinstance(fixed.get("properties"), dict):
        fixed["properties"] = {}
    _deep_normalize_schema(fixed)
    # _deep_normalize_schema 可能把 type 推断掉，parameters 顶层必须是 object
    fixed["type"] = "object"
    fn["parameters"] = fixed


def normalize_tools(body):
    """规整 ``tools``（并把老客户端的 ``functions`` 提级），返回是否有改动。

    覆盖三种常见形态：根级 ``functions``（老版 chat API）、``tools[]`` 里直接给
    name/parameters（Responses 风格）、标准 ``tools[].function``。缺 ``parameters``
    的函数补成无参 object——上游不接受缺失。
    """
    if not isinstance(body, dict):
        return False
    changed = False
    if "functions" in body and "tools" not in body:
        funcs = body.pop("functions")
        if isinstance(funcs, list):
            body["tools"] = [{"type": "function", "function": f}
                             for f in funcs if isinstance(f, dict)]
            changed = True
        else:
            changed = True

    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        if "tools" in body:
            body.pop("tools", None)
            changed = True
        return changed

    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            changed = True
            continue
        # 形态一：name/description/parameters 直接挂在 tool 上
        if "name" in tool and "function" not in tool:
            fn = {"name": tool.get("name") or "",
                  "description": tool.get("description") or "",
                  "parameters": tool.get("parameters") or {}}
            if "strict" in tool:
                fn["strict"] = tool["strict"]
            _normalize_tool_parameters(fn)
            out.append({"type": "function", "function": fn})
            changed = True
            continue
        # 形态二：标准 tools[].function
        item = dict(tool)
        if item.get("type") != "function":
            item["type"] = "function"
            changed = True
        fn = item.get("function")
        if isinstance(fn, dict):
            fn_copy = dict(fn)
            before = json.dumps(fn_copy, ensure_ascii=False, sort_keys=True)
            _normalize_tool_parameters(fn_copy)
            if json.dumps(fn_copy, ensure_ascii=False, sort_keys=True) != before:
                changed = True
            item["function"] = fn_copy
        out.append(item)
    body["tools"] = out
    return changed


# ---------------------------------------------------------------------------
# 工具调用配对修复（11148）
# ---------------------------------------------------------------------------
def _empty_content(value):
    """assistant 消息是否「没有任何 content」：None / "" / [] 都算。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    return False


def _merge_reasoning_content(dst, src):
    """把 src 的 reasoning_content 折进 dst（都有则换行拼接）。"""
    rc = src.get("reasoning_content")
    if not isinstance(rc, str) or not rc:
        return
    prev = dst.get("reasoning_content")
    if isinstance(prev, str) and prev:
        dst["reasoning_content"] = prev + "\n" + rc
    else:
        dst["reasoning_content"] = rc


def merge_adjacent_tool_calls(messages):
    """把背靠背的多条 assistant tool_calls 合并成一条，返回 ``(列表, 是否改动)``。

    部分 OpenAI 兼容 agent 客户端把「并行批次」重放成**相邻多条 assistant**，每条
    只带一个 tool_call；上游据此判 11148 并让整条对话报废。合并只是把声明放回同
    一条消息，调用集合与顺序完全不变。

    两种合并形态，条件都很严，不发明语义：
      1. 后一条声明了 tool_calls 且 content 为空，前一条已带 tool_calls →
         把声明追加到前一条；
      2. 后一条是**纯文本** assistant（无 tool_calls）且前一条是 content 为空的
         tool_calls 消息 → 文本折进前一条（同一拆散批次的另一种重放顺序）。
    reasoning_content 一并保留（DeepSeek 多轮要求回传）。
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return messages, False
    out = []
    changed = False
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not out:
            out.append(msg)
            continue
        prev = out[-1] if isinstance(out[-1], dict) else None
        if prev is None or prev.get("role") != "assistant":
            out.append(msg)
            continue
        calls = msg.get("tool_calls")
        prev_calls = prev.get("tool_calls")
        # 形态一：本消息声明调用且无 content
        if (isinstance(calls, list) and calls and _empty_content(msg.get("content"))
                and isinstance(prev_calls, list) and prev_calls):
            merged = dict(prev)
            merged["tool_calls"] = list(prev_calls) + list(calls)
            _merge_reasoning_content(merged, msg)
            out[-1] = merged
            changed = True
            continue
        # 形态二：纯文本折进前一条（前一条恰好没有 content）
        if ("tool_calls" not in msg and isinstance(msg.get("content"), str)
                and msg["content"] and isinstance(prev_calls, list) and prev_calls
                and _empty_content(prev.get("content"))):
            merged = dict(prev)
            merged["content"] = msg["content"]
            _merge_reasoning_content(merged, msg)
            out[-1] = merged
            changed = True
            continue
        out.append(msg)
    return (out if changed else messages), changed


def repack_tool_result_blocks(messages):
    """让 tool_calls 批次与它的结果保持紧邻，返回 ``(列表, 是否改动)``。

    上游要求 role=tool 的结果**紧跟**请求它们的 assistant，中间不能夹任何消息。
    并行调用时，像 Codex 的 ``image_resize_notice``（developer 消息）会落在两条结果
    之间，配对即被判断裂（11148）。

    只重排、不增删：结果本体与相对顺序不变，插进来的消息整体移到该批次之后。
    """
    if not isinstance(messages, list) or len(messages) < 3:
        return messages, False
    out = []
    changed = False
    i = 0
    total = len(messages)
    while i < total:
        msg = messages[i]
        calls = (msg.get("tool_calls")
                 if isinstance(msg, dict) and msg.get("role") == "assistant" else None)
        if not isinstance(calls, list) or not calls:
            out.append(msg)
            i += 1
            continue
        want = {tc.get("id") for tc in calls
                if isinstance(tc, dict) and isinstance(tc.get("id"), str) and tc["id"]}
        out.append(msg)
        i += 1
        results = []
        intruders = []
        while i < total:
            nxt = messages[i]
            if not isinstance(nxt, dict):
                break
            role = nxt.get("role")
            if role == "tool":
                tid = nxt.get("tool_call_id")
                if not (isinstance(tid, str) and tid in want):
                    break
                results.append(nxt)
                i += 1
                continue
            # 另一条 assistant 开启新批次，交给外层处理
            if role == "assistant":
                break
            intruders.append(nxt)
            i += 1
        if results:
            out.extend(results)
            out.extend(intruders)
            if intruders:
                changed = True
        else:
            out.extend(intruders)
    return (out if changed else messages), changed


def cleanup_orphan_tool_calls(messages):
    """删掉「没有结果的调用」和「没有调用的结果」，返回 ``(列表, 是否改动)``。

    一次失败的调用（参数错、超时、工具不存在）会让客户端留下一个永远无法回答的
    tool_calls 条目，它随历史被反复重放，上游每轮都判 11148——单个失败调用足以让
    整条对话报废。两边按同一份 id 集合裁剪，保证不留半配对。
    """
    if not isinstance(messages, list) or not messages:
        return messages, False
    call_ids, result_ids = set(), set()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "tool":
            tid = msg.get("tool_call_id")
            if isinstance(tid, str) and tid:
                result_ids.add(tid)
        elif role == "assistant":
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if isinstance(call, dict):
                        tid = call.get("id")
                        if isinstance(tid, str) and tid:
                            call_ids.add(tid)
    if not call_ids and not result_ids:
        return messages, False
    keep = call_ids & result_ids
    changed = False
    trimmed = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            trimmed.append(msg)
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            trimmed.append(msg)
            continue
        kept = [tc for tc in calls
                if isinstance(tc, dict) and isinstance(tc.get("id"), str)
                and tc["id"] in keep]
        if len(kept) == len(calls):
            trimmed.append(msg)
            continue
        changed = True
        if not kept:
            # 整批都没结果：连 tool_calls 字段一起删（留空数组上游同样判非法）
            item = dict(msg)
            item.pop("tool_calls", None)
            trimmed.append(item)
        else:
            item = dict(msg)
            item["tool_calls"] = kept
            trimmed.append(item)
    out = []
    for msg in trimmed:
        if isinstance(msg, dict) and msg.get("role") == "tool":
            tid = msg.get("tool_call_id")
            if not (isinstance(tid, str) and tid in keep):
                changed = True
                continue
        out.append(msg)
    return (out if changed else messages), changed


# ---------------------------------------------------------------------------
# 请求体翻译：上游只认的字段名（W3，magpie systemOn/asReasoning）
# ---------------------------------------------------------------------------
def _reasoning_text_of(msg):
    """从 ``reasoning_content`` / ``reasoning_details`` 里取思考文本（可能为空）。"""
    rc = msg.get("reasoning_content")
    if isinstance(rc, str) and rc:
        return rc
    details = msg.get("reasoning_details")
    if isinstance(details, list):
        parts = []
        for d in details:
            if not isinstance(d, dict):
                continue
            text = d.get("text")
            if not isinstance(text, str):
                text = d.get("summary")
            if isinstance(text, str) and text:
                parts.append(text)
        if parts:
            return "".join(parts)
    return ""


def fold_history_reasoning(messages):
    """把历史 assistant 的 ``reasoning_content`` / ``reasoning_details`` 折进
    ``reasoning``，返回 ``(列表, 是否有改动)``。

    实测（magpie README 2026-10-27，www.workbuddy.ai）：WorkBuddy **丢弃**
    ``reasoning_content``——一个放进 reasoning_content 的暗号在 kimi-k2.6 /
    kimi-k3 / glm-5.3 / deepseek-v4.1-flash / minimax-m3 上全部传不到；同样的
    内容放进 ``reasoning`` 字段 kimi-k2.6 与 minimax-m3 能收到。客户端（含我方
    collect_chat 自己产出的非流式回复）回传历史时用的正是 reasoning_content，
    不翻译则多轮思考链全丢。OpenRouter 风格的 ``reasoning_details`` 同法取文本。

    语义对齐上游 asReasoning（L920-931）：已有非空 ``reasoning`` 的不覆盖；两个
    来源字段一律删除。
    """
    if not isinstance(messages, list):
        return messages, False
    changed = False
    out = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant" \
                or ("reasoning_content" not in msg and "reasoning_details" not in msg):
            out.append(msg)
            continue
        item = dict(msg)
        text = _reasoning_text_of(item)
        prev = item.get("reasoning")
        if text and not (isinstance(prev, str) and prev):
            item["reasoning"] = text
        item.pop("reasoning_content", None)
        item.pop("reasoning_details", None)
        out.append(item)
        changed = True
    return (out if changed else messages), changed


def rename_max_completion_tokens(body):
    """顶层 ``max_completion_tokens`` → ``max_tokens``，就地修改，返回是否有改动。

    上游 chat 端点只认 ``max_tokens``（systemOn L949-952：OpenAI 兼容客户端常发
    新名字，原样透传会被当未设处理）。``max_tokens`` 已存在时只删新名字（旧值
    优先，与上游一致）。
    """
    if not isinstance(body, dict) or "max_completion_tokens" not in body:
        return False
    if body.get("max_tokens") is None:
        body["max_tokens"] = body["max_completion_tokens"]
    body.pop("max_completion_tokens", None)
    return True


def translate_upstream_names(body):
    """对整份请求体做「上游字段名」翻译，返回改动项集合（空集合 = 无改动）。

    两条翻译（见上）：``max_completion_tokens`` 换名、历史 reasoning 折进
    ``reasoning``。必须在 ``repair_messages``（reasoning_content 合并）之后跑。
    """
    if not isinstance(body, dict):
        return set()
    changed = set()
    messages = body.get("messages")
    if isinstance(messages, list):
        fixed, did = fold_history_reasoning(messages)
        if did:
            body["messages"] = fixed
            changed.add("reasoning")
    if rename_max_completion_tokens(body):
        changed.add("max_tokens")
    return changed


# ---------------------------------------------------------------------------
# 编排
# ---------------------------------------------------------------------------
def repair_messages(messages):
    """按依赖顺序修复整段 history，返回 ``(列表, 改动项集合)``。

    顺序不可换：先合并被拆散的声明，``repack`` 才能看到完整的批次；先 ``repack``
    让结果紧邻，``cleanup`` 判孤儿时才不会被中间插入的消息干扰。
    """
    fixed = messages
    changed = set()
    fixed, did = normalize_roles(fixed)
    if did:
        changed.add("roles")
    fixed, did = merge_adjacent_tool_calls(fixed)
    if did:
        changed.add("merge_calls")
    fixed, did = repack_tool_result_blocks(fixed)
    if did:
        changed.add("repack_results")
    fixed, did = cleanup_orphan_tool_calls(fixed)
    if did:
        changed.add("drop_orphans")

    # 每条 assistant 上的 arguments 也要是字符串
    out = []
    args_changed = False
    for msg in fixed:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            item = dict(msg)
            calls, did = normalize_tool_arguments(item.get("tool_calls"))
            if did:
                item["tool_calls"] = calls
                args_changed = True
            out.append(item)
        else:
            out.append(msg)
    if args_changed:
        fixed = out
        changed.add("tool_arguments")
    return fixed, changed


def repair_body(body):
    """就地修复整个上游请求体，返回改动项集合（空集合表示无需修复）。

    ``body["messages"]`` 若被替换，会写回 ``body``。调用方（``codebuddy.prepare_body``）
    只需负责编排与日志，不必关心各条规则的细节。
    """
    if not isinstance(body, dict):
        return set()
    changed = set()
    messages = body.get("messages")
    if isinstance(messages, list):
        fixed, did = repair_messages(messages)
        if did:
            body["messages"] = fixed
            changed |= did
    if normalize_stop(body):
        changed.add("stop")
    if normalize_tool_choice(body):
        changed.add("tool_choice")
    if normalize_tools(body):
        changed.add("tools")
    return changed
