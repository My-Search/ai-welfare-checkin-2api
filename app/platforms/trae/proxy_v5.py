"""Trae CN agent v5 通道（``/api/agent/v5/generate``）→ OpenAI 兼容反代。

2026-12-26 起 Trae CN 对旧 v3 端点（solo ``llm_utils_chat`` / work
``create_agent_task``）一律回 4011 ``access_rejected [U002]``，官方 App
（3.4.44 / 20261222）改走 v5 ``/api/agent/v5/generate`` 仍正常 200。本模块
按 magpie ``packages/trae/v5bridge.mjs``（0.2.101）移植：

- **封包**：与 v3 同一把客户端内置 key 的 AES-256-GCM（``wire.seal``）：前 8
  字节与 8 字节 salt 异或（hex 作 ``x-request-pin``）、12 字节 nonce、
  ``x-requested-at``（unix 秒）作 AAD、body = base64(nonce ‖ 密文 ‖ tag)。
- **头矩阵**：``TraeClient/TTNet`` + 3.4.44/20261222（版本头不对回 500
  5900000）；不需要 v3 的 X-Helios / X-Medusa。
- **请求体**：以抓包模板（``v5template.json``）为底——对话拍平成单条
  ``input.user_message.messages[0].text_content``（超过 180k token 预算时丢
  最早轮次、保最新；单条超预算保尾部）；工具作为 ``client`` 的 MCP 延迟工具
  （``available_tool_list=[ToolSearch, DeferExecuteTool]``），prompt 末尾附
  「先 ToolSearch 再 DeferExecuteTool」的用法说明。
- **事件**：``reasoning_delta`` / ``output_text_delta`` / ``tool_call_delta``
  / ``token_usage`` / ``request_completion`` / ``error``；``tool_call_delta``
  的 DeferExecuteTool 参数分片按任意深度合并、解包回客户端声明的工具名；
  ToolSearch 轮直接用工具 schema 应答并带 ``context_id`` + ``history_id_list``
  续问；只思考没作答（THINK_ON）与裸名工具被拒的轮次按 magpie 口径追问。
- **路由**：v5 按 function（agent_type）路由模型，模型不在该 function 时回
  500 5900000 —— 依次换 ``v5_functions`` 里的下一个 function 重问。
- **回退**：上游对 v5 回 404（还没有 v5 端点的服务）或没有可问内容时抛
  ``V5Unavailable``，调用方回退既有 v3 协议。
- 图片：v5 只收上传后的 image_id，本模块未移植上传（同 v3），遇图片以占位
  文本代替。
- 未移植：v5 轮次 ``get_session_usage`` 的结算记录（缓存命中 token 与
  credits 结算），usage 取流内 ``token_usage`` 累计。

参考：magpie ``packages/trae/v5bridge.mjs`` / ``v5bridge.test.mjs`` /
``v5template.json``（0.2.101，d323843）。
"""
import asyncio
import json
import math
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ...services.proxy import http
from .wire import (FUNCTIONS, UpstreamError, _offered_tools, chat_device,
                   context_length_error, flatten, is_overlong_error, seal)

V5_PATH = "/api/agent/v5/generate"
V5_HOST = "https://api5-normal.mchost.guru"
V5_CLIENT_VERSION = "3.4.44"
V5_CLIENT_CODE = "20261222"
V5_BRAND = "ASUS TUF Gaming A15 FA507RM_FA507RM"
V5_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

# 隐藏（is_invisible_to_user）条目只是可见模型的旧名：v5 只认可见名
V5_ALIAS = {"Doubao_1_6": "Doubao-Seed-Code", "doubao-for-auto": "Doubao-Seed-Code"}

# 思考档位 → v5 ``options.reasoning_effort_level``（v3 的 light/high 一一对应，
# v5 顶部叫 extra_high）
LEVELS = {"max": "extra_high", "xhigh": "extra_high", "extra_high": "extra_high",
          "low": "light", "light": "light", "minimal": "light",
          "medium": "high", "high": "high", "default": "high"}

STALL_SECONDS = 120
_PROGRESS = frozenset({"output_text_delta", "reasoning_delta", "tool_call_delta",
                       "request_completion", "error", "token_usage"})
INPUT_TOKENS = 180000
_MAX_ROUNDS = 10
_THOUGHT_ROUNDS = 3
_REJECT_ROUNDS = 2

# v5 准入同样要求 available_tool_list 至少 10 项（少了 4011 U002）：补齐到
# 16 个槽位，前两项是 Trae 自己的 ToolSearch / DeferExecuteTool，其余是客户端
# 未声明的占位名，模型若调用它们一律丢弃（magpie 0.2.121）。
V5_TOOL_LIST = ["ToolSearch", "DeferExecuteTool"] + [
    f"__trae_client_tool_slot_{i}" for i in range(14)]
_SLOT_CALL_RE = re.compile(r"^(?:client_)?__trae_client_tool_slot_\d+$")
# 客户端自己声明的 ToolSearch/DeferExecuteTool 使用这些专属参数时才是 Trae 的
# 循环工具；否则原样交给客户端（magpie 0.2.118）。
TRAE_ARGS = {"toolsearch": ("tool_names", "names", "tool_name"),
             "deferexecutetool": ("toolName", "tool_name", "name")}
_THINK_ON = ("Your previous reply ended after reasoning only, before you wrote any "
             "answer or made any tool call. Do not start your reasoning over: keep it "
             "short and write the answer or make the tool call directly now.")
_OMITTED = "[Earlier messages were omitted.]"
_CUT_START = "[The start of this message was omitted.]\n"

_TEMPLATE_FILE = Path(__file__).with_name("v5template.json")


class V5Unavailable(Exception):
    """v5 端点不可用（404）或没有可问的内容：调用方回退 v3 协议。"""


def level_of(effort) -> str:
    return LEVELS.get(str("" if effort is None else effort).lower(), "high")


# ---------------------------------------------------------------------------
# 封包头矩阵
# ---------------------------------------------------------------------------
def v5_headers(token: str, dev: dict, sealed: dict | None = None) -> dict:
    """magpie ``v5Headers``：3.4.44 客户端头矩阵（sealed 时附 pin/at）。"""
    dev = dev or {}
    trace = secrets.token_hex(16)
    span = secrets.token_hex(8)
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "User-Agent": "TraeClient/TTNet",
        "Authorization": f"Cloud-IDE-JWT {token}",
        "x-ide-token": token,
        "app-version": V5_CLIENT_VERSION,
        "package-type": "stable_cn",
        "x-app-id": V5_APP_ID,
        "x-app-version": V5_CLIENT_VERSION,
        "x-app-version-code": V5_CLIENT_CODE,
        "x-ide-version": V5_CLIENT_VERSION,
        "x-ide-version-code": V5_CLIENT_CODE,
        "x-ide-version-type": "stable",
        "x-device-id": str(dev.get("device_id") or ""),
        "x-device-brand": V5_BRAND,
        "x-device-cpu": "Intel",
        "x-device-type": "windows",
        "x-machine-id": str(dev.get("machine_id") or ""),
        "x-os-version": "Windows 11 Pro",
        "x-user-region": "CN",
        "x-harness": "1",
        "x-bridge-transport": "aha",
        "x-agent-host-type": "0",
        "x-lgw-req-sdk-type": "3",
        "x-trae-exec-review-capability": "exec_review_v1",
        "x-custom-trace-id": trace,
        "traceparent": f"00-{trace}-{span}-01",
        "x-flow-traceparent": f"04-{trace}-{span}-01",
        "x-request-id": "req_" + str(uuid.uuid4()),
        "x-trae-request-id": "req_" + secrets.token_hex(12),
        "x-lscbd-aid": "787976",
        "x-ss-dp": "787976",
        "x-lscbd-platform": "windows",
        "x-ahanet-timeout": "86400",
        "x-tt-trace-id": f"00-{trace}{span}-{trace}{span[:6]}-01",
        "referer": "https://trae-api-cn.mchost.guru/api/agent/v5/generate",
    }
    if sealed:
        headers["x-request-pin"] = sealed["pin"]
        headers["x-requested-at"] = sealed["at"]
        headers["x-requested-at-ms"] = str(int(time.time() * 1000))
    return headers


def _beijing_clock(now: datetime | None = None) -> tuple[str, str]:
    """北京时间的 date 与「日锚」时刻（同 magpie beijingClock）。"""
    bj = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8)))
    return bj.strftime("%Y-%m-%d"), bj.strftime("%Y%m%d %H:%M:%S, %A")


# ---------------------------------------------------------------------------
# 对话拍平进输入预算
# ---------------------------------------------------------------------------
def _declared_tools(body: dict) -> dict:
    """声明的工具（magpie declaredTools）：name → {name, description, parameters}。"""
    out = {}
    for fn in _offered_tools(body):
        params = fn.get("parameters")
        out[fn["name"]] = {
            "name": fn["name"],
            "description": fn.get("description") or "",
            "parameters": params if params is not None else {"type": "object", "properties": {}},
        }
    return out


def _tool_rule(tools: dict) -> str:
    """v5 的两步工具协议说明（magpie toolRule），声明的工具有效时附在 prompt 后。"""
    first = next(iter(tools.values())) if tools else None
    name = str((first or {}).get("name") or "ToolName").strip() or "ToolName"
    props = ((first or {}).get("parameters") or {}).get("properties") or {}
    prop = next(iter(props), None) if isinstance(props, dict) else None
    params = '{"' + str(prop) + '":"..."}' if prop else "{...}"
    return "\n".join([
        "",
        "",
        "[Tool use in this session]",
        "The tools of this session are loaded on demand: to use any tool you call "
        "ToolSearch first and then DeferExecuteTool, in exactly this form:",
        '1. ToolSearch({"tool_names":["<ToolName>"]})',
        '2. DeferExecuteTool({"toolName":"<ToolName>","params":{<arguments of the tool>}})',
        f'Example: for the tool named {name}, call ToolSearch({{"tool_names":["{name}"]}}) '
        f'and then DeferExecuteTool({{"toolName":"{name}","params":{params}}}).',
        "Every tool call goes through ToolSearch first and then DeferExecuteTool, even when "
        "the conversation above shows earlier tool calls in another form. Never write a tool "
        "call as plain text, and never end your turn with only a description of what you "
        "intend to do. If the task needs a tool, finish this turn with the DeferExecuteTool call.",
    ])


def _read_v5(messages) -> dict:
    """一段对话读成 v5 的单条消息（system 拆出）。图片在 wire.flatten 里占位。"""
    flat = flatten(messages)
    return {"system": flat.get("system") or "", "prompt": flat.get("prompt") or ""}


def _whole_of(r: dict) -> str:
    return f"{r['system']}\n\n{r['prompt']}" if r.get("system") else r.get("prompt", "")


def _char_cost(cp: int) -> float:
    if (0x2E80 <= cp <= 0x9FFF) or (0xF900 <= cp <= 0xFAFF) \
            or (0xFE30 <= cp <= 0xFE4F) or (0xFF00 <= cp <= 0xFFEF):
        return 0.6
    return 0.4


def _v5_tokens(text: str) -> int:
    """粗估 token（CJK 0.6/字，其余 0.4/字，向上取整；留足 190k 压缩线下余量）。"""
    return math.ceil(sum(_char_cost(ord(ch)) for ch in text or ""))


def _tail_of(text: str, budget: float) -> str:
    """text 的末尾能放进 budget 的部分。"""
    at = len(text)
    left = budget
    while at > 0:
        left -= _char_cost(ord(text[at - 1]))
        if left < 0:
            break
        at -= 1
    return text[at:]


def fit_v5(messages, tools: dict) -> dict:
    """read_v5 后套输入预算（magpie fitV5）：每条消息只算一次，线性耗时。"""
    all_ = _read_v5(messages)
    tool_text = json.dumps(list(tools.values()), ensure_ascii=False) if tools else ""
    budget = max(INPUT_TOKENS - math.ceil(len(tool_text) * 0.35) - 200,
                 math.ceil(INPUT_TOKENS / 4))
    if _v5_tokens(_whole_of(all_)) <= budget or not isinstance(messages, list):
        return all_
    msgs = [m for m in messages if isinstance(m, dict)]
    sys_msgs = [m for m in msgs if str(m.get("role") or "").lower() in ("system", "developer")]
    rest = [m for m in msgs if m not in sys_msgs]

    def cost(m) -> int:
        return _v5_tokens(_whole_of(_read_v5([m]))) + 10

    costs = [cost(m) for m in rest]
    left = budget - sum(cost(m) for m in sys_msgs) - 10
    first = len(rest) > 1 and costs[0] <= left / 4
    if first:
        left -= costs[0]
    from_ = len(rest)
    while from_ > (1 if first else 0) and costs[from_ - 1] <= left:
        from_ -= 1
        left -= costs[from_]
    if rest and from_ == len(rest):
        from_ -= 1

    def kept() -> dict:
        ms = list(sys_msgs)
        if from_ > (1 if first else 0):
            ms.append({"role": "system", "content": _OMITTED})
        if first:
            ms.append(rest[0])
        ms.extend(rest[from_:])
        return _read_v5(ms)

    out = kept()
    while True:
        over = _v5_tokens(_whole_of(out)) - budget
        if over <= 0 or not (first or from_ < len(rest) - 1):
            break
        if from_ == len(rest) - 1:
            first = False
        while over > 0 and from_ < len(rest) - 1:
            over -= costs[from_]
            from_ += 1
        out = kept()
    if _v5_tokens(_whole_of(out)) <= budget:
        return out
    system = _v5_tokens(out["system"])
    if out["system"] and system <= budget / 2:
        return {"system": out["system"],
                "prompt": _CUT_START + _tail_of(out["prompt"], budget - system - 20)}
    return {"system": "", "prompt": _CUT_START + _tail_of(_whole_of(out), budget - 20)}


# ---------------------------------------------------------------------------
# v5/generate 请求体
# ---------------------------------------------------------------------------
def _template() -> dict:
    return json.loads(_TEMPLATE_FILE.read_text(encoding="utf-8"))


def build_v5_request(body: dict, dev: dict, uid: str, token: str, model: str, *,
                     effort="", fn: str = "") -> dict | None:
    """OpenAI 请求 → 封好的 v5/generate 请求；对话为空返回 None。"""
    tools = _declared_tools(body)
    asked = fit_v5(body.get("messages"), tools)
    base = _whole_of(asked)
    if not base.strip():
        return None
    prompt = base + (_tool_rule(tools) if tools else "")
    t = _template()
    umid = secrets.token_hex(12)
    t["turn"] = {"user_message_id": umid,
                 "conversation_id": uuid.uuid4().hex,
                 "agent_run_id": "arun_" + secrets.token_hex(10)}
    raw = str(model or body.get("model") or "").strip()
    if raw.lower().startswith("trae/"):
        raw = raw[5:]
    cfg = V5_ALIAS.get(raw, raw)
    if not cfg:
        return None
    agent = t["run_context"]["agent"]
    agent["model_name"] = cfg
    agent["config_name"] = cfg
    fn_name = str(fn or "").strip()
    if fn_name:
        agent["agent_type"] = fn_name
        agent["agent_id"] = fn_name
        agent["function"] = fn_name
        agent["agent_name"] = "Agent" if fn_name == "solo_agent" else fn_name
    t["options"]["reasoning_effort_level"] = level_of(effort)
    um = t["input"]["user_message"]
    um["messages"] = [{"type": "text", "text_content": prompt}]
    um["skill_list_changed"] = False
    um["materials"]["chat_memory_context"] = {"user_profile": None, "project_memory": None,
                                              "recent_topics": []}
    um["materials"]["session_initial_items"] = None
    t["history_id_list"] = []
    rc = t["run_context"]["base_render_context"]["render_context"]
    v = json.loads(rc["variables"])
    date, stamp = _beijing_clock()
    v.update({
        "input": prompt, "raw_input": prompt, "conversation_name": "New chat",
        "date": date, "current_time": stamp,
        "unique_user_id": str(dev.get("device_id") or uid or ""),
        "external_memory_context": json.dumps({
            "schemaVersion": 1, "requestId": umid, "settingsRevision": 0,
            "enabled": False, "status": "disabled", "text": ""}),
        "workspace_folder": "", "workspace_folders": "", "workspace_path": "",
        "workspace_id": "", "project_name": "", "project_id_for_chat_memory": "",
        "project_chat_memory_folder": "", "chat_memory_folder": "", "user_data_dir": "",
        "upload_dir": "", "home_dir": "/root", "global_rule": "", "workspace_rule": "",
        "environment_context": "", "runtime_environment_context": "",
    })
    rc["variables"] = json.dumps(v, ensure_ascii=False)
    cap = t["run_context"]["capabilities"]
    cap["available_tool_list"] = list(V5_TOOL_LIST)
    if tools:
        cap["mcp_tool_names"] = {"client": list(tools.keys())}
        cap["mcp_tools"] = [{
            "server_name": "client", "server_label": None, "description": None,
            "defer_loading_server_name": "client",
            "tools": [{
                "name": fn["name"], "label": None, "full_label": fn["name"],
                "description": fn["description"],
                "input_schema": fn["parameters"] if isinstance(fn["parameters"], str)
                else json.dumps(fn["parameters"], ensure_ascii=False),
            } for fn in tools.values()],
        }]
    else:
        cap["mcp_tool_names"] = {}
        cap["mcp_tools"] = []
    sealed = seal(json.dumps(t, ensure_ascii=False))
    return {
        "url": V5_HOST + V5_PATH,
        "headers": v5_headers(token, dev, sealed),
        "body": sealed["body"],
        "obj": t,
        "cfg": cfg,
        "tools": tools,
    }


# ---------------------------------------------------------------------------
# 工具名解析 / 参数合并 / 用量
# ---------------------------------------------------------------------------
def _norm_name(s) -> str:
    return re.sub(r"[^a-z0-9]", "", "" if s is None else str(s).lower())


def _resolve_declared(tools: dict, raw, *, loose: bool = False) -> dict | None:
    """模型写的工具名 → 客户端声明的工具（magpie resolveDeclared）。

    ``loose`` 只用于给模型看 schema（ToolSearch 结果）；真正执行调用不松匹配
    （Bash 不能落到客户端的 kill_bash 上）。
    """
    key = "" if raw is None else str(raw).strip()
    if not key:
        return None
    if key in tools:
        return tools[key]
    allv = list(tools.values())
    k = key.lower()
    n = _norm_name(key)
    hit = next((x for x in allv if x["name"].lower() == k), None)
    if hit is None and n:
        hit = next((x for x in allv if _norm_name(x["name"]) == n), None)
    if hit is not None:
        return hit
    if loose and len(n) >= 2:
        near = []
        for x in allv:
            xn = _norm_name(x["name"])
            if xn in n or n in xn:
                near.append(x)
        if len(near) == 1:
            return near[0]
    return None


def _schema_text(fn: dict) -> str:
    schema = fn.get("parameters")
    if isinstance(schema, str):
        return schema
    try:
        return json.dumps(schema, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return "{}"


def _tool_search_text(names, tools: dict) -> str:
    """ToolSearch 的应答文本（magpie toolSearchText）：命中工具给 schema，
    一个都没对上（模型编了 Read/Bash 这类名字）时把声明的工具列出前 40 个。"""
    allv = list(tools.values())
    items, seen = [], set()
    for n in (names if isinstance(names, list) else [names]):
        fn = _resolve_declared(tools, n, loose=True)
        if not fn or fn["name"] in seen:
            continue
        seen.add(fn["name"])
        items.append(f"## {fn['name']}\n{fn.get('description') or ''}\n\n"
                     f"Parameters:\n```json\n{_schema_text(fn)}\n```")
    if not items:
        for fn in allv[:40]:
            items.append(f"## {fn['name']}\n{fn.get('description') or ''}\n\n"
                         f"Parameters:\n```json\n{_schema_text(fn)}\n```")
    if not items:
        return "No tools are available to this client."
    return f"Found {len(items)} tool(s). Use DeferExecuteTool to invoke them.\n\n" + "\n\n".join(items)


def _num(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return v
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _sum_usage(acc, u):
    """多轮 usage 累计（magpie sumUsage）：首轮的 prompt 是整轮 prompt，后续
    轮次带上它 + 本轮产出；产出 token 累加。"""
    if not isinstance(u, dict):
        return acc
    p = _num(u.get("prompt_tokens"))
    c = _num(u.get("completion_tokens"))
    if not p and not c:
        return acc
    r = _num(u.get("reasoning_tokens"))
    cr = _num(u.get("cache_read_input_tokens"))
    cw = _num(u.get("cache_creation_input_tokens"))
    if acc is None:
        return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c,
                "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
                "reasoning_tokens": r}
    acc["completion_tokens"] += c
    acc["total_tokens"] = acc["prompt_tokens"] + acc["completion_tokens"]
    acc["reasoning_tokens"] += r
    acc["cache_read_input_tokens"] = max(acc["cache_read_input_tokens"], cr)
    acc["cache_creation_input_tokens"] = max(acc["cache_creation_input_tokens"], cw)
    return acc


def _clean_usage(u):
    if not u:
        return None
    out = {"prompt_tokens": u["prompt_tokens"],
           "completion_tokens": u["completion_tokens"],
           "total_tokens": u["total_tokens"]}
    for k in ("cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_tokens"):
        if u.get(k):
            out[k] = u[k]
    return out


_MISSING = object()


def _merge_v5_value(cur, v):
    """合并一个 v5 参数分片（magpie 0.2.105 mergeV5Value）。

    字符串片段按前缀判断累计式/追加；数组按下标对齐合并（元素已发过时上游以
    ``{}`` / ``""`` 占位，不能直接用最后一片覆盖），数组嵌套照样递归；空对象/
    空数组/null 在已有值时不覆盖原值。
    """
    if isinstance(v, str):
        if isinstance(cur, str) and cur and not v.startswith(cur):
            return cur + v
        return v
    if isinstance(v, list):
        nxt = list(cur) if isinstance(cur, list) else []
        for i, item in enumerate(v):
            if i < len(nxt):
                nxt[i] = _merge_v5_value(nxt[i], item)
            else:
                nxt.append(_merge_v5_value(_MISSING, item))
        return nxt
    if isinstance(v, dict):
        if not v and cur is not _MISSING:
            return cur
        nxt = dict(cur) if isinstance(cur, dict) else {}
        for k, item in v.items():
            nxt[k] = _merge_v5_value(nxt[k] if k in nxt else _MISSING, item)
        return nxt
    if v is None and cur is not _MISSING:
        return cur
    return v


def _merge_v5_args(pieces: list) -> dict:
    """v5 的 tool_call_delta 参数分片合并（magpie mergeV5Args）：能整体解析就
    整体用，否则逐片按 JSON 对象合并。"""
    try:
        whole = json.loads("".join(pieces))
        if isinstance(whole, dict):
            return whole
    except (TypeError, ValueError):
        pass
    out: dict = {}
    for p in pieces:
        o = p
        if isinstance(o, str):
            try:
                o = json.loads(o)
            except (TypeError, ValueError):
                continue
        if not isinstance(o, dict):
            continue
        out = _merge_v5_value(out, o)
    return out


def _is_wrong_function_error(err: UpstreamError) -> bool:
    """v5 的 500 5900000：这个 function 不接该模型，换下一个再问。"""
    try:
        data = json.loads(err.body)
    except (TypeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    code = data.get("code")
    if code is None and isinstance(data.get("error"), dict):
        code = data["error"].get("code")
    return str(code) == "5900000"


def _err_status(code) -> int:
    """v5 的请求侧错误（prompt 超长 4026 / 模型不进展 V5_STALL）→ 400，
    其余 200（业务码在 body 里，交给 pool.classify）。"""
    return 400 if str(code) in ("4026", "V5_STALL") else 200


# ---------------------------------------------------------------------------
# v5 事件流 → v3 风格事件
# ---------------------------------------------------------------------------
async def _open_v5(url: str, dev: dict, token: str, payload: dict):
    """封包并打开一个 v5 请求（返回 (contextmanager, response)）。"""
    sealed = seal(json.dumps(payload, ensure_ascii=False))
    headers = v5_headers(token, dev, sealed)
    client = http.get_client()
    cm = client.stream("POST", url, content=sealed["body"], headers=headers,
                       timeout=http.STREAM_TIMEOUT)
    resp = await cm.__aenter__()
    return cm, resp


async def _swap_cm(state: dict, cm) -> None:
    old = state.get("cm")
    state["cm"] = cm
    if old is not None:
        try:
            await old.__aexit__(None, None, None)
        except Exception:
            pass


async def v5_events(resp, *, v5: dict, dev: dict, token: str, state: dict):
    """把一个 v5/generate 回答读成 v3 风格事件 ``(event, data)``。

    - ``output``：``{"reasoning_content": ...}`` / ``{"response": ...}`` /
      ``{"tool_calls": [...]}``（完整调用，一次给全）
    - ``token_usage``：多轮累计后的用量
    - ``done``：``{"finish_reason": ...}``
    - ``error``：``{"code": ..., "message": ...}``

    ToolSearch / DeferExecuteTool 轮次、只思考没作答的轮次、裸名工具被拒的
    轮次在本函数内续问（``state["cm"]`` 持有续问响应，由调用方统一关闭）。
    """
    tools = v5.get("tools") or {}
    obj = v5.get("obj") or {}
    turn = obj.get("turn")
    turn_context = obj.get("turn_context")
    options = obj.get("options")
    render_state = obj.get("render_state")
    biz_context = obj.get("biz_context")
    compaction = obj.get("compaction_capabilities")
    ctx = {"ctx": "", "hist": []}
    agg = None
    said_text = False   # 写过非空白答复文本
    reasoned = False    # 有过思考
    think_rounds = 0    # 连续「只思考没写」的轮数
    tool_rounds = 0     # 裸名工具被拒后的追问次数
    cur_resp = resp

    async def continue_turn(text: str = _THINK_ON):
        if not ctx["ctx"]:
            return None
        payload = {
            "context_id": ctx["ctx"],
            "history_id_list": list(ctx["hist"]),
            "input": {"user_message": {"messages": [{"type": "text", "text_content": text}]}},
            "turn_context": turn_context, "options": options, "render_state": render_state,
            "turn": turn, "biz_context": biz_context,
            "compaction_capabilities": compaction, "output_length_recovery_supported": True,
            "trustlayer_context": {},
        }
        try:
            cm, r = await _open_v5(v5["url"], dev, token, payload)
            if not r.is_success:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass
                return None
            return cm, r
        except Exception:
            return None

    for _round in range(_MAX_ROUNDS):
        finish = ""
        status = "completed"
        usage = None
        stream_err = None
        calls: dict = {}
        round_rejected: list[str] = []
        stalled = False
        last_progress = time.monotonic()
        agen = http.iter_sse(cur_resp).__aiter__()
        while True:
            try:
                event, data = await asyncio.wait_for(agen.__anext__(),
                                                     timeout=STALL_SECONDS)
            except asyncio.TimeoutError:
                stalled = True
                break
            except StopAsyncIteration:
                break
            except Exception:
                stalled = True
                break
            d = data if isinstance(data, dict) else {}
            if not event and isinstance(data, dict):
                event = str(data.get("event") or data.get("type") or "")
            now = time.monotonic()
            if event in _PROGRESS:
                last_progress = now
            elif now - last_progress > STALL_SECONDS:
                stalled = True
                break
            if event == "error":
                stream_err = {"code": d.get("code"),
                              "message": str(d.get("message") or d.get("msg")
                                             or d.get("error") or "Trae CN v5 returned an error")}
                break
            if event == "context_config":
                if not ctx["ctx"] and d.get("context_id"):
                    ctx["ctx"] = str(d["context_id"])
                continue
            if event == "history":
                h = d.get("history") if isinstance(d.get("history"), dict) else {}
                hid = h.get("history_id")
                if hid and str(hid) not in ctx["hist"]:
                    ctx["hist"].append(str(hid))
                src = str(h.get("source") or "").strip()
                msgs = h.get("messages")
                said = msgs if isinstance(msgs, str) else json.dumps(msgs or "", ensure_ascii=False)
                if src and src not in round_rejected and \
                        re.search(r"not available in given tool list", said, re.I):
                    round_rejected.append(src)
                continue
            if event == "reasoning_delta":
                if isinstance(d.get("delta"), str) and d["delta"]:
                    reasoned = True
                    yield "output", {"reasoning_content": d["delta"]}
                continue
            if event == "output_text_delta":
                if isinstance(d.get("delta"), str) and d["delta"]:
                    if d["delta"].strip():
                        said_text = True
                    yield "output", {"response": d["delta"]}
                continue
            if event == "tool_call_delta":
                tid = d.get("tool_call_id")
                if tid is None:
                    tid = d.get("id")
                if tid is None:
                    tid = d.get("index")
                key = "" if tid is None else str(tid)
                c = calls.get(key)
                if c is None:
                    c = {"id": "", "name": "", "pieces": [], "target": ""}
                    calls[key] = c
                if d.get("tool_call_id"):
                    c["id"] = str(d["tool_call_id"])
                if d.get("tool_name"):
                    c["name"] = str(d["tool_name"])
                if d.get("execution_target"):
                    c["target"] = str(d["execution_target"])
                if isinstance(d.get("arguments_delta"), str) and d["arguments_delta"]:
                    c["pieces"].append(d["arguments_delta"])
                continue
            if event == "token_usage":
                usage = _sum_usage(usage, d)
                continue
            if event == "request_completion":
                if d.get("status") is not None:
                    status = str(d["status"])
                fr = d.get("finish_reason")
                if fr is None:
                    fr = d.get("stop_reason")
                finish = "" if fr is None else str(fr)
                if not finish and status == "completed":
                    finish = "stop"
                break

        if stalled:
            yield "error", {"code": "V5_STALL",
                            "message": f"Trae CN v5 made no progress for {STALL_SECONDS}s "
                                       f"(model {v5.get('cfg') or ''})"}
            return
        if stream_err:
            yield "error", {"code": stream_err["code"], "message": stream_err["message"]}
            return
        if not finish:
            stopped = bool(status) and status != "completed"
            if stopped:
                yield "error", {"code": f"V5_{status.upper()}",
                                "message": f"Trae's v5 turn ended as {status}"}
            else:
                yield "error", {"code": None,
                                "message": "Trae's v5 stream ended before its turn did"}
            return

        agg = _sum_usage(agg, usage)
        parsed = []
        for c in calls.values():
            if not c["name"]:
                continue
            parsed.append({"id": c["id"], "name": c["name"], "target": c["target"],
                           "args": _merge_v5_args(c["pieces"])})

        def trae_owned(name: str, args) -> bool:
            own = _resolve_declared(tools, name, loose=False)
            if own is None:
                return True
            props = ((own.get("parameters") or {}).get("properties") or {}) \
                if isinstance(own.get("parameters"), dict) else {}
            a = args if isinstance(args, dict) else {}
            return any(k in a and k not in props
                       for k in TRAE_ARGS.get(name.lower(), ()))

        def is_real(c) -> bool:
            if c["name"] == "DeferExecuteTool":
                return True  # Trae 自己的解包，客户端自己的原样透传
            if c["name"] == "ToolSearch":
                return not trae_owned(c["name"], c["args"])
            if _SLOT_CALL_RE.match(c["name"]) and not _resolve_declared(tools, c["name"], loose=False):
                return False
            return c["name"] in tools or any(n.lower() == c["name"].lower() for n in tools)

        real = [c for c in parsed if is_real(c)]
        searches = [c for c in parsed if c["name"] == "ToolSearch"
                    and trae_owned(c["name"], c["args"])]

        if finish == "tool_calls" and searches and not real:
            # Trae 自己的 ToolSearch 步骤：用客户端声明的工具 schema 应答，续问下一轮
            results = []
            for c in searches:
                a = c["args"] if isinstance(c["args"], dict) else {}
                if isinstance(a.get("tool_names"), list):
                    names = a["tool_names"]
                elif isinstance(a.get("names"), list):
                    names = a["names"]
                elif a.get("tool_name"):
                    names = [a["tool_name"]]
                elif a.get("query"):
                    names = [a["query"]]
                else:
                    names = []
                results.append({
                    "tool_call_id": c["id"] or "call_" + secrets.token_hex(8),
                    "tool_name": "ToolSearch", "status": "success",
                    "content": _tool_search_text(names, tools), "is_truncated": False,
                })
            if not ctx["ctx"]:
                yield "error", {"code": None,
                                "message": "Trae's v5 stream gave no context_id for its continuation"}
                return
            payload = {
                "context_id": ctx["ctx"],
                "history_id_list": list(ctx["hist"]),
                "input": {"tool_results": {"results": results, "materials": {
                    "goal": {"reason": 4}, "session_initial_items": None}}},
                "turn_context": turn_context, "options": options, "render_state": render_state,
                "turn": turn, "biz_context": biz_context,
                "compaction_capabilities": compaction, "output_length_recovery_supported": True,
                "trustlayer_context": {},
            }
            try:
                cm2, r2 = await _open_v5(v5["url"], dev, token, payload)
            except Exception as e:
                yield "error", {"code": None,
                                "message": f"Trae CN v5 continuation failed: {e}"}
                return
            if not r2.is_success:
                text = (await r2.aread()).decode("utf-8", errors="replace")
                try:
                    await cm2.__aexit__(None, None, None)
                except Exception:
                    pass
                code, message = None, text[:300]
                try:
                    j = json.loads(text)
                    code = j.get("code")
                    message = j.get("message") or message
                except (TypeError, ValueError):
                    pass
                yield "error", {"code": code, "message": message or f"HTTP {r2.status_code}"}
                return
            await _swap_cm(state, cm2)
            cur_resp = r2
            continue
        if finish == "tool_calls" and parsed and not real:
            names = ", ".join(c["name"] for c in parsed)
            yield "error", {"code": None,
                            "message": f"Trae CN v5 called a tool this client did not declare: {names}"}
            return
        # 裸名工具调用被 v5 拒（或 tool_calls 结束却没有任何调用）：按两步协议追问
        if not real and tools and (finish == "tool_calls" or (round_rejected and not said_text)) \
                and tool_rounds < _REJECT_ROUNDS:
            tool_rounds += 1
            named = round_rejected[:3]
            if named:
                text = (f'Your previous turn called the tool {", ".join(named)} directly by its '
                        f'bare name and the call was refused. Every tool call in this session goes '
                        f'through ToolSearch first and then DeferExecuteTool. Make the call now in '
                        f'exactly that form: ToolSearch({{"tool_names":["{named[0]}"]}}) and then '
                        f'DeferExecuteTool({{"toolName":"{named[0]}","params":{{<arguments of the tool>}}}}).')
            else:
                text = ('Your previous turn ended as a tool call turn without a tool call being '
                        'made. Every tool call in this session goes through ToolSearch first and '
                        'then DeferExecuteTool. If the task needs a tool, make the call now in '
                        'exactly that form: ToolSearch({"tool_names":["<ToolName>"]}) and then '
                        'DeferExecuteTool({"toolName":"<ToolName>","params":{<arguments of the tool>}}).')
            nxt = await continue_turn(text)
            if nxt is not None:
                cm2, r2 = nxt
                await _swap_cm(state, cm2)
                cur_resp = r2
                continue
        # 只思考没作答（或写入空白）：追问它直接写答案 / 发起调用
        if not real and not said_text and reasoned and finish != "tool_calls" \
                and think_rounds < _THOUGHT_ROUNDS:
            think_rounds += 1
            nxt = await continue_turn()
            if nxt is not None:
                cm2, r2 = nxt
                await _swap_cm(state, cm2)
                cur_resp = r2
                continue
        if real:
            tcs = []
            for i, c in enumerate(real):
                name = c["name"]
                args = c["args"] if isinstance(c["args"], dict) else {}
                if name == "DeferExecuteTool" and not trae_owned(name, args):
                    declared = _resolve_declared(tools, name, loose=False)
                    if declared is not None:
                        name = declared["name"]
                elif name == "DeferExecuteTool":
                    tn = args.get("toolName")
                    if tn is None:
                        tn = args.get("tool_name")
                    if tn is None:
                        tn = args.get("name")
                    tn = str("" if tn is None else tn).strip()
                    params = args.get("params")
                    if params is None:
                        params = args.get("arguments")
                    if params is None:
                        params = args.get("input")
                    if params is None:
                        params = args.get("args")
                    if params is None:
                        params = {}
                    if isinstance(params, str):
                        try:
                            params = json.loads(params)
                        except (TypeError, ValueError):
                            params = {"input": params}
                    if not isinstance(params, dict):
                        params = {}
                    hit = _resolve_declared(tools, tn)
                    name = hit["name"] if hit else (tn or name)
                    args = params
                else:
                    declared = next((t for t in tools.values()
                                     if t["name"].lower() == name.lower()), None)
                    if declared is not None:
                        name = declared["name"]
                tcs.append({"index": i, "id": c["id"] or "call_" + secrets.token_hex(8),
                            "type": "function",
                            "function": {"name": name,
                                         "arguments": json.dumps(args, ensure_ascii=False)}})
            tcs = [c for c in tcs if c["function"]["name"]
                   and not _SLOT_CALL_RE.match(c["function"]["name"])]
            # 给 index 重排，丢弃占位调用后客户端按顺序拿到
            for i, c in enumerate(tcs):
                c["index"] = i
                c["id"] = c["id"] or "call_" + secrets.token_hex(8)
            # real 里全是 Trae 自己的 Defer/ToolSearch 且未产生调用时按 stop 收尾
            if tcs:
                yield "output", {"tool_calls": tcs}
                cu = _clean_usage(agg)
                if cu:
                    yield "token_usage", cu
                yield "done", {"finish_reason": "tool_calls"}
            else:
                cu = _clean_usage(agg)
                if cu:
                    yield "token_usage", cu
                yield "done", {"finish_reason": "stop"}
            return
        cu = _clean_usage(agg)
        if cu:
            yield "token_usage", cu
        yield "done", {"finish_reason": finish or "stop"}
        return
    yield "error", {"code": None, "message": "Trae CN v5 took too many tool-discovery rounds"}


# ---------------------------------------------------------------------------
# 对话入口：function 轮换 + OpenAI SSE/chunk 输出
# ---------------------------------------------------------------------------
def v5_functions(model_meta: dict | None = None) -> list[str]:
    """v5 要问的 function 顺序（magpie fnOrder）：solo_agent 最前，再 listed_by
    与其余 FUNCTIONS（去重）。模型不在所问 function 时上游回 500 5900000。"""
    listed = str((model_meta or {}).get("listed_by") or "").strip()
    out: list[str] = []
    for fn in ("solo_agent", listed, *FUNCTIONS):
        if fn and fn not in out:
            out.append(fn)
    return out


async def _turn_events(account: dict, body: dict, access_token: str,
                       model_meta: dict | None):
    """按 function 顺序尝试 v5，yield ``(event, data)``。

    上游无 v5（404）或没有可问内容 → ``V5Unavailable``（调用方回退 v3）；
    全部 function 失败 → 抛最后一个 ``UpstreamError``。
    """
    cred = account.get("_cred") if isinstance(account.get("_cred"), dict) else {}
    uid = str(account.get("uid") or "")
    dev = chat_device(uid, cred)
    model = str(body.get("model") or "").strip()
    effort = body.get("reasoning_effort")
    fns = v5_functions(model_meta)
    last_err: UpstreamError | None = None
    for i, fn in enumerate(fns):
        v5 = build_v5_request(body, dev, uid, access_token, model,
                              effort=effort, fn=fn)
        if v5 is None:
            raise V5Unavailable("empty prompt")
        client = http.get_client()
        cm = client.stream("POST", v5["url"], content=v5["body"],
                           headers=v5["headers"], timeout=http.STREAM_TIMEOUT)
        state: dict = {"cm": None}
        emitted = False
        retry = False
        try:
            resp = await cm.__aenter__()
            if resp.status_code == 404:
                raise V5Unavailable("v5 endpoint 404")
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                if is_overlong_error(None, raw):
                    raise context_length_error(raw)
                raise UpstreamError(resp.status_code, raw)
            ctype = str(resp.headers.get("content-type") or "").lower()
            if "event-stream" not in ctype:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise UpstreamError(502, raw)
            async for ev, data in v5_events(resp, v5=v5, dev=dev,
                                            token=access_token, state=state):
                if not emitted and ev == "error" and str((data or {}).get("code")) == "5900000":
                    last_err = UpstreamError(500, json.dumps(data, ensure_ascii=False))
                    if i + 1 < len(fns):
                        retry = True
                        break
                    raise last_err
                if ev in ("output", "done"):
                    emitted = True
                yield ev, data
            if retry:
                continue
            return
        except UpstreamError as e:
            last_err = e
            if not emitted and i + 1 < len(fns) and _is_wrong_function_error(e):
                continue
            raise
        finally:
            old = state.get("cm")
            state["cm"] = None
            if old is not None:
                try:
                    await old.__aexit__(None, None, None)
                except Exception:
                    pass
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass
    if last_err is not None:
        raise last_err


def _chunk(cid: str, model: str, delta: dict, finish: str = "") -> str:
    choice = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    payload = {"id": cid, "object": "chat.completion.chunk",
               "created": int(time.time()), "model": model, "choices": [choice]}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _usage_chunk(cid: str, model: str, usage: dict) -> str:
    payload = {"id": cid, "object": "chat.completion.chunk",
               "created": int(time.time()), "model": model, "choices": [],
               "usage": usage}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _cool_after_output(account: dict, code, msg: str, model: str) -> None:
    """已输出内容后遇错：尽力冷却该账号（与 solo 同口径，best-effort）。"""
    try:
        from ...services.proxy import pool as _pool
        body = json.dumps({"code": code, "message": msg}, ensure_ascii=False)
        kind = _pool.classify(_err_status(code), body)
        _pool.note_error(account["id"], kind, platform=account.get("platform", ""),
                         user_id=account.get("user_id", ""), model=model)
    except Exception:
        pass


async def stream_chat(account: dict, body: dict, access_token: str,
                      model_meta: dict | None = None):
    """v5 流式对话：yield OpenAI SSE 文本（含结尾 [DONE]）。

    上游没有 v5（404）或没有可问内容时抛 ``V5Unavailable``，调用方回退 v3；
    流内错误未输出前抛 ``UpstreamError``，已输出后注入 error 事件收尾。
    """
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    model = str(body.get("model") or "")
    pending_usage = None
    saw_done = False
    emitted = False
    async for event, data in _turn_events(account, body, access_token, model_meta):
        if event == "output":
            delta = {}
            if data.get("response"):
                delta["content"] = data["response"]
            if data.get("reasoning_content"):
                delta["reasoning_content"] = data["reasoning_content"]
            if data.get("tool_calls"):
                delta["tool_calls"] = data["tool_calls"]
            if delta:
                emitted = True
                yield _chunk(cid, model, delta)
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
                break
            if not emitted:
                if is_overlong_error(code, msg):
                    raise context_length_error(msg, code)
                raise UpstreamError(
                    _err_status(code),
                    json.dumps({"code": code, "message": msg}, ensure_ascii=False))
            if is_overlong_error(code, msg):
                yield (f'event: error\ndata: '
                       f'{context_length_error(msg, code).body}\n\n')
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            _cool_after_output(account, code, msg, model)
            account["_stream_error"] = msg
            yield (f'event: error\ndata: '
                   f'{json.dumps({"error": {"message": msg, "code": code}}, ensure_ascii=False)}\n\n')
            yield "data: [DONE]\n\n"
            saw_done = True
            break
    if not saw_done:
        yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str,
                       model_meta: dict | None = None) -> dict:
    """v5 非流式：聚合为单个 chat.completion（模型名回显请求模型）。"""
    model = str(body.get("model") or "")
    content, reasoning, tool_calls = [], [], []
    usage = None
    finish_reason = "stop"
    async for event, data in _turn_events(account, body, access_token, model_meta):
        if event == "output":
            if data.get("response"):
                content.append(data["response"])
            if data.get("reasoning_content"):
                reasoning.append(data["reasoning_content"])
            for call in data.get("tool_calls") or []:
                tool_calls.append({
                    "id": call.get("id") or "",
                    "type": call.get("type") or "function",
                    "function": call.get("function") or {},
                })
        elif event == "token_usage":
            usage = data
        elif event == "done":
            finish_reason = data.get("finish_reason") or "stop"
        elif event == "error":
            code = data.get("code")
            msg = data.get("message") or "upstream error"
            if is_overlong_error(code, msg):
                raise context_length_error(msg, code)
            raise UpstreamError(_err_status(code),
                                json.dumps({"code": code, "message": msg}, ensure_ascii=False))
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = tool_calls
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