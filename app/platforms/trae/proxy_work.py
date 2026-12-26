"""Trae agent v3 通道（create_agent_task）→ OpenAI 兼容反代。

上游 ``POST https://api5-normal.mchost.guru/api/agent/v3/create_agent_task``：
Trae CN 官方客户端的 SOLO agent 任务协议（magpie 0.2.83+，
``packages/trae/agentv3.mjs``）。

**为什么重写**：本模块原先走的是 2026-09 的旧明文协议（0.1.63 客户端头 +
明文 JSON body）。2026-12-21 起 Trae CN 对 ``llm_utils_chat``（solo 通道）
大面积回 4011，官方 App 改走这条 agent 任务；旧协议的明文 body 上游已不再
读取其中的 ``user_input``——HTTP 仍回 200，但给模型的只有模板系统提示
（prompt_tokens 恒 6220），用户消息被丢。故按新协议对齐：

- **body 封包**：AES-256-GCM。key = 客户端内置 key（``_BASE_KEY``）前 8 字节
  与随机 salt 异或（salt hex 作 ``X-Request-Pin``）；12 字节 nonce；
  ``X-Requested-At``（unix 秒）作 AAD；body = base64(nonce ‖ 密文 ‖ tag)。
- **头矩阵**：``TraeClient/TTNet`` + 3.4.38/20261124 + 账号设备的 15 位数字
  号/64 hex machine id（不满足时按 magpie ``chatDevice`` 规则派生）。
- **对话**拍平成单条 prompt（system 在前；其余 ``User: …`` / ``Assistant: …`` /
  ``Tool result (call_id=…, name=…): …``），工具作为名为 ``client`` 的 MCP
  server 随 ``mcp_tool_list`` / ``mcp_tool_name`` 下发；返回的 ``tool_call``
  / ``run_mcp`` 解包成 OpenAI tool_calls。
- **事件**：``thought``（reasoning_content/thought）、``output``/``message``
  （response/content）、``tool_call``、``token_usage``、``turn_completion``/
  ``done``、``error``。子 agent 的事件（``parent_agent_run_id``）与 Trae 自身
  discovery 步骤（ToolSearch/DeferExecuteTool）过滤掉，不算客户端的回答。
- 图片：agent 任务只收上传后的 image_id（需走 get_resource_upload_url 等
  上传接口），本模块尚未移植上传，遇图片以占位文本代替。

参考：magpie ``packages/trae/agentv3.mjs``（0.2.97，agentv3.test.mjs）。
"""
import base64
import hashlib
import json
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..base import user_id_from_jwt
from .device import derive_device
from ...services.proxy import http

WORK_BASE = "https://api5-normal.mchost.guru"
CHAT_URL = f"{WORK_BASE}/api/agent/v3/create_agent_task"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
# 任务客户端身份（magpie V3_CLIENT：抓包客户端版本，任务回 200 的那一个）
V3_CLIENT_VERSION = "3.4.38"
V3_CLIENT_CODE = "20261124"
DEFAULT_MODEL = "DeepSeek-V4-Flash-Official"

# 客户端内置封包 key（magpie agentv3.mjs BASE_KEY，自 trae2api-hub 读出）
_BASE_KEY = bytes.fromhex(
    "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955")

# Trae agent 循环自带工具名：客户端声明的同名工具要加 client_ 前缀区分；
# 除 run_mcp（模型调客户端工具的包装）外，裸调用它们不算客户端的调用。
_DISPATCH_TOOLS = ("ToolSearch", "DeferExecuteTool", "Agent", "SendMessage",
                   "new_context", "run_mcp")
_TRAE_OWN_TOOLS = frozenset(t for t in _DISPATCH_TOOLS if t != "run_mcp")

# 任务 finish_reason → OpenAI finish_reason
_FINISH = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length",
           "stop": "stop", "tool_calls": "tool_calls", "length": "length",
           "content_filter": "content_filter"}

# reasoning_effort 档位（与 proxy_solo 同口径：OpenAI 常见档位 → Trae 三档）
_EFFORT = {"light": "light", "low": "light", "medium": "high", "high": "high",
           "xhigh": "extra_high", "extra_high": "extra_high", "max": "extra_high"}

# 图片占位：任务只收上传后的 image_id，本模块暂未移植上传
IMAGE_PLACEHOLDER = "[图片：Trae agent 任务通道不支持图片输入，未发送]"

_TERMINAL = ("turn_completion", "done", "chat_done")
_BOOKKEEPING = ("task_created", "model_config", "agent_status", "context_usage",
                "metadata", "timing_cost", "required_context", "history",
                "plan_item", "session_updated")


# ---------------------------------------------------------------------------
# 封包 / 设备 / 头矩阵
# ---------------------------------------------------------------------------
def seal(plain: str, *, salt: bytes | None = None, nonce: bytes | None = None,
         at: int | None = None) -> dict:
    """客户端同款封包：返回 {"body"(base64), "pin"(salt hex), "at"}。"""
    salt = salt if salt is not None else secrets.token_bytes(8)
    nonce = nonce if nonce is not None else secrets.token_bytes(12)
    at = int(at if at is not None else time.time())
    key = bytearray(_BASE_KEY)
    for i in range(8):
        key[i] ^= salt[i]
    ct = AESGCM(bytes(key)).encrypt(nonce, plain.encode("utf-8"),
                                    str(at).encode("ascii"))
    return {
        "body": base64.b64encode(nonce + ct).decode("ascii"),
        "pin": salt.hex(),
        "at": str(at),
    }


def unseal(body: str, pin: str, at: str) -> str:
    """seal 的逆过程（调试与测试用）。"""
    key = bytearray(_BASE_KEY)
    salt = bytes.fromhex(pin)
    for i in range(8):
        key[i] ^= salt[i]
    blob = base64.b64decode(body)
    return AESGCM(bytes(key)).decrypt(blob[:12], blob[12:],
                                      str(at).encode("ascii")).decode("utf-8")


def chat_device(uid: str, cred: dict | None) -> dict:
    """账号的对话设备（magpie ``chatDevice``）：15 位数字号 + 64 hex machine id。

    账号自己的设备（device.py 持久化的 deviceId / deviceFingerprint）已是
    15 位数字号时直接用；machine_id 不是 64 hex（新策略是 32 hex）时按
    magpie 规则派生：sha256("trae-cn-machine\\0<mid>\\0<uid>")。旧 16 位设备
    原样使用（不派生）。
    """
    cred = cred if isinstance(cred, dict) else {}
    fp = cred.get("deviceFingerprint") if isinstance(cred.get("deviceFingerprint"), dict) else {}
    device_id = str(cred.get("deviceId") or fp.get("device_id") or "").strip()
    machine_id = str(fp.get("machine_id") or cred.get("machineId") or "").strip()
    if not device_id:
        dev = derive_device(uid or "trae")
        device_id = dev["device_id"]
        machine_id = machine_id or dev["machine_id"]
    if not re.fullmatch(r"\d{15}", device_id):
        return {"device_id": device_id, "machine_id": machine_id}
    if not re.fullmatch(r"[0-9a-fA-F]{64}", machine_id):
        machine_id = hashlib.sha256(
            f"trae-cn-machine\0{machine_id}\0{uid or ''}".encode("utf-8")
        ).hexdigest()
    return {"device_id": device_id, "machine_id": machine_id}


def build_headers(access_token: str, uid: str = "", dev: dict | None = None,
                  sealed: dict | None = None, stream: bool = True) -> dict:
    """magpie ``v3Headers``：TraeClient/TTNet 头矩阵（sealed 时附 pin/at）。"""
    dev = dev or {}
    trace = secrets.token_hex(16)
    span = secrets.token_hex(8)
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": "TraeClient/TTNet",
        "Authorization": f"Cloud-IDE-JWT {access_token}",
        "X-Cloudide-Token": access_token,
        "X-Ide-Token": access_token,
        "X-Uid": str(uid or ""),
        "X-App-Id": APP_ID,
        "App-Version": V3_CLIENT_VERSION,
        "X-App-Version": V3_CLIENT_VERSION,
        "X-Ide-Version": V3_CLIENT_VERSION,
        "X-Ide-Version-Code": V3_CLIENT_CODE,
        "X-App-Version-Code": V3_CLIENT_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": "stable_cn",
        "Package-Type": "stable_cn",
        "X-Device-Id": str(dev.get("device_id") or ""),
        "X-Machine-Id": str(dev.get("machine_id") or ""),
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": "Windows 11 Pro",
        # encodeURIComponent(site.brand)（magpie trae-cn 的 brand）
        "X-Device-Brand": "ASUS%20TUF%20Gaming%20A15%20FA507RM_FA507RM",
        "Request-Traffic-Type": "prod",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace,
        "Traceparent": f"00-{trace}-{span}-01",
        "X-Flow-Traceparent": f"04-{trace}-{span}-01",
        "X-Request-Id": "req_" + str(uuid.uuid4()),
        "X-Trae-Request-Id": str(uuid.uuid4()),
    }
    if sealed:
        headers["X-Request-Pin"] = sealed["pin"]
        headers["X-Requested-At"] = sealed["at"]
        headers["X-Requested-At-Ms"] = str(int(time.time() * 1000))
    return headers


# ---------------------------------------------------------------------------
# 请求改写：OpenAI chat.completions → v3 create_agent_task body
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    """OpenAI content（字符串 / 多模态数组）→ 文本；图片块用占位文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return str(content)
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        typ = block.get("type")
        if typ in ("text", "input_text", "output_text") or ("text" in block and not typ):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif typ in ("image_url", "image", "input_image") or block.get("image_url") is not None:
            parts.append(IMAGE_PLACEHOLDER)
    return "\n".join(p for p in parts if p).strip()


def flatten(messages) -> dict:
    """对话拍平为单条 prompt（magpie ``flatten``，不含图片上传）。

    返回 {"system": 系统提示词, "prompt": 对话块}；system 由调用方前置到
    prompt 最前（raw_rules 有长度上限，长 system 会被 Trae 丢掉）。
    """
    if not isinstance(messages, list):
        messages = []
    names = {}
    for m in messages:
        if not isinstance(m, dict):
            continue
        for c in m.get("tool_calls") or []:
            if not isinstance(c, dict):
                continue
            fn = c.get("function")
            if c.get("id") and isinstance(fn, dict) and fn.get("name"):
                names[str(c["id"])] = str(fn["name"])
    blocks, system = [], []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        if role in ("system", "developer"):
            text = _content_text(m.get("content"))
            if text:
                system.append(text)
            continue
        if role == "user":
            blocks.append("User: " + _content_text(m.get("content")))
        elif role == "assistant":
            text = _content_text(m.get("content"))
            out = ("Assistant: " + text) if text else "Assistant:"
            for c in m.get("tool_calls") or []:
                if not isinstance(c, dict):
                    continue
                fn = c.get("function") if isinstance(c.get("function"), dict) else {}
                name = str(fn.get("name") or c.get("name") or "").strip()
                args = fn.get("arguments")
                if isinstance(args, (dict, list)):
                    args = json.dumps(args, ensure_ascii=False)
                out += (f"\n[Assistant called tool {name} (call_id={c.get('id') or ''})"
                        f" with arguments: {'' if args is None else args}]")
            blocks.append(out)
        elif role in ("tool", "function"):
            tid = str(m.get("tool_call_id") or "")
            name = str(m.get("name") or names.get(tid) or "").strip()
            head = f"Tool result (call_id={tid}" + (f", name={name}" if name else "") + "):\n"
            blocks.append(head + _content_text(m.get("content")))
        else:
            blocks.append(f"{role}: {_content_text(m.get('content'))}")
    return {"system": "\n\n".join(system), "prompt": "\n\n".join(blocks)}


def _offered_tools(body: dict) -> list[dict]:
    """请求里模型可调用的工具（magpie ``offeredOf``）：tool_choice 过滤。"""
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    choice = body.get("tool_choice")
    if choice == "none":
        return []
    only = ""
    if isinstance(choice, dict):
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
        only = str(fn.get("name") or choice.get("name") or "")
    elif isinstance(choice, str) and choice not in ("auto", "required", "any", ""):
        only = choice
    out, seen = [], set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = str(fn.get("name") or "").strip()
        if not name or name in seen or (only and name != only):
            continue
        seen.add(name)
        out.append({"name": name, "description": str(fn.get("description") or ""),
                    "parameters": fn.get("parameters")})
    return out


def _tool_label(name: str, declared: set[str]) -> str:
    """与 Trae dispatch 工具撞名的客户端工具加 client_ 前缀（magpie toolLabel）。"""
    label = name
    if name in _DISPATCH_TOOLS:
        while label in declared:
            label = "client_" + label
    return label


def tools_payload(body: dict) -> tuple[list, dict]:
    """工具的 MCP 形态：返回 (mcp_tool_list, mcp_tool_name)。

    ``mcp_tool_name`` 必须是 map（list 会被上游 400）：{"client": [工具名…]}。
    """
    offered = _offered_tools(body)
    declared = {fn["name"] for fn in offered}
    tools = []
    for fn in offered:
        schema = fn.get("parameters")
        if schema is None:
            schema = {"type": "object", "properties": {}}
        if not isinstance(schema, str):
            schema = json.dumps(schema, ensure_ascii=False)
        tools.append({
            "name": fn["name"],
            "full_label": _tool_label(fn["name"], declared),
            "description": fn["description"],
            "input_schema": schema,
        })
    if not tools:
        return [], {}
    return ([{"server_name": "client", "defer_loading_server_name": "client",
              "tools": tools}],
            {"client": [t["name"] for t in tools]})


def _normalize_model(model: str) -> str:
    """请求模型 → 任务可用的模型名（去掉内部后缀；不再替换成别的模型）。

    旧协议把非 Work 模型一律换成 DeepSeek-V4-Flash-Official；v3 任务按请求
    的模型原名（目录里的 config_name）路由，qwen4-max 这类自带 -max 的条目
    就按原名问（magpie v3Model）。
    """
    name = str(model or "").strip()
    if "__" in name:
        name = name.split("__", 1)[0]
    if not name or name.lower() == "auto":
        return DEFAULT_MODEL
    return name


def _day_of(now: datetime | None = None) -> tuple[str, str]:
    """北京时间的日期与「日锚」时刻（magpie dayOf：20261222 00:00:00, Tuesday）。"""
    bj = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8)))
    return bj.strftime("%Y-%m-%d"), bj.strftime("%Y%m%d") + " 00:00:00, " + bj.strftime("%A")


def _variables(device_id: str, model: str, prompt: str, system: str,
               now: datetime | None = None) -> dict:
    """任务 render_context.variables（magpie ``variablesOf``）。"""
    date, stamp = _day_of(now)
    return {
        "agent_name": "Agent", "agent_type": "solo_agent", "is_solo_mode": True,
        "is_in_chat_mode": False, "is_in_plan_v2": True, "finish_tool_name": "finish",
        "response_can_be_text": True, "native_function_call": True, "is_auto_mode": False,
        "powered_by": model, "date": date, "current_time": stamp,
        "user_timezone": "Asia/Shanghai", "workspace_folder": "",
        "workspace_folders": "", "workspace_rule": "", "global_rule": "",
        "left_turns": None, "enable_multi_agent_reader": False, "sub_agents": None,
        "parent_agent_instruction": None, "user_auto_run_prompt": None,
        "custom_agent_prompt": system or None, "system_type": "Windows",
        "locale": "zh-cn", "language_settings": "zh-cn", "environment_context": "",
        "os_version": "Windows 11 Pro", "available_commands": None,
        "actived_environments": "", "supported_environments": "",
        "init_env_enabled": "true", "has_terminal_info": True,
        "max_terminals_count": 5, "available_terminals_count": 0,
        "available_terminals": ("<available_terminal>\nNo available terminals. "
                                "Running command will automatically create a new "
                                "terminal.\n</available_terminal>"),
        "terminal_shell_type": "powershell7+", "memory_info": None,
        "project_chat_memory_folder": "", "chat_memory_folder": "",
        "project_id_for_chat_memory": "", "enable_chat_memory_with_history": False,
        "enable_todo_list": True, "empty_todo_list": True, "current_filename": "",
        "brand": "Trae", "hash_workspace": False, "hash_code": 0, "hash_file": 0,
        "hash_folder": 0, "is_command": False, "identifier": "",
        "is_inline_chat": False, "badge_clickable": True, "workspace_path": "",
        "file_path": None, "is_workspace_folder_changed": False,
        "is_worktree": False, "home_dir": "", "unique_user_id": device_id or "",
        "workspace_id": "", "user_data_dir": "", "skills_dir": None,
        "vm_session_base_dir": None, "work_dir": None, "upload_dir": None,
        "design_libraries_dir": None, "enable_terminal_tool": None,
        "enable_plan_mode": None, "language": "", "raw_input": prompt,
        "input": prompt, "doc_type": "", "sandbox_mode_enabled": "true",
        "sandbox_filesystem_config": "", "sandbox_network_config": None,
        "ralph_loop_context": None, "is_scheduled_task": None,
    }


def prepare_body(body: dict, uid: str = "", token: str = "",
                 cred: dict | None = None) -> dict:
    """OpenAI 请求体 → create_agent_task v3 明文 body（发送前 seal 封包）。"""
    model = _normalize_model(str(body.get("model") or ""))
    flat = flatten(body.get("messages"))
    system = flat["system"]
    prompt = f"{system}\n\n{flat['prompt']}" if system else flat["prompt"]
    if not prompt:
        prompt = "User: 你好"
    query = json.dumps([{"type": "text", "data": {"content": prompt}}],
                       ensure_ascii=False)
    dev = chat_device(uid, cred)
    mcp_list, mcp_names = tools_payload(body)
    payload = {
        "agent_id": None, "tunnel_id": None, "is_custom_model": False, "provider": "",
        "conversation_id": str(uuid.uuid4()),
        "session_id": secrets.token_hex(12),
        "user_id": str(uid or ""), "device_id": dev["device_id"],
        "ide_version": V3_CLIENT_VERSION, "plugin_channel": "stable_cn",
        "agent_type": "solo_agent", "function": "solo_agent",
        "config_name": model, "model_name": model, "config_source": 1,
        "agent_version": "v3", "mode_type": 2, "is_solo_mode": True,
        "session_type": "side_chat", "permission_profile_id": "auto_approval",
        "extra": {"auth_token": str(token or ""), "user_scope": "marscode"},
        "query": query,
        "user_input": {
            "id": secrets.token_hex(12),
            "messages": [{"type": "text", "text_content": prompt}],
            "query": query,
        },
        "history_id_list": [], "missing_history": None, "available_tool_list": [],
        "mcp_tool_list": mcp_list, "mcp_tool_name": mcp_names,
        "render_context": {
            "variables": json.dumps(_variables(dev["device_id"], model, prompt, system),
                                    ensure_ascii=False),
            "references": {},
        },
        "request_seq": 1, "queue_id": None, "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True, "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True, "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [], "skill_list_changed": False, "access_type": 0,
        "is_remote_req": False, "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True, "history_message_limit": 600,
        "raw_rules": [],
    }
    effort = _EFFORT.get(str(body.get("reasoning_effort") or "").strip().lower())
    if effort:
        payload["reasoning_effort_level"] = effort
    return payload


# ---------------------------------------------------------------------------
# 事件解析：v3 SSE → 文本/推理/工具调用/用量/结束
# ---------------------------------------------------------------------------
def _history_step(data: dict):
    """``history`` 事件 → (role, [tool names])；不是一步历史则 None。"""
    try:
        h = data.get("history_data")
        if isinstance(h, str):
            h = json.loads(h)
        if not isinstance(h, dict):
            return None
        m = h.get("messages")
        if isinstance(m, str):
            m = json.loads(m)
        if not isinstance(m, dict):
            return None
        raws = m.get("raw_messages")
        msg = raws[0] if isinstance(raws, list) and raws else None
        if not isinstance(msg, dict):
            return None
        role = msg.get("role")
        names = []
        calls = msg.get("tool_calls")
        if calls is None:
            calls = []
        if not isinstance(calls, list):
            return None
        for c in calls:
            if not isinstance(c, dict):
                return None
            fc = c.get("function_call") if isinstance(c.get("function_call"), dict) \
                else (c.get("function") if isinstance(c.get("function"), dict) else {})
            names.append(fc.get("name"))
        return role, names
    except (ValueError, TypeError, KeyError):
        return None


async def _visible(events, has_tools: bool):
    """过滤 Trae 自身 agent 循环的事件（magpie ``visible``）。

    - 子 agent 自己的 run（``parent_agent_run_id``）不是本客户端的回答；
    - 有工具时，模型先跑 discovery（ToolSearch 再 DeferExecuteTool 装载
      客户端工具），它的 thought/reasoning 是噪声：ToolSearch 步的丢弃，
      DeferExecuteTool 步只留 thought 文本当进度；随后 user/tool 历史步后
      的短 preamble 先扣住，等下一步历史说明归属（长 preamble 立即放行）。
    """
    pending = []
    hold = False
    chars = 0
    shown = 0
    started = 0.0

    def _flush():
        for p in pending:
            yield p
        pending.clear()

    async for event, data in events:
        d = data if isinstance(data, dict) else None
        if has_tools and d and d.get("parent_agent_run_id") and event in (
                "history", "thought", "tool_call", "message", "output"):
            continue
        if has_tools and event == "history":
            step = _history_step(d or {}) or (None, [])
            role, names = step
            if role == "assistant" and names and all(n == "ToolSearch" for n in names):
                pending.clear()
            elif role == "assistant" and "DeferExecuteTool" in names:
                pending[:] = [("thought", {"thought": p[1].get("thought")})
                              for p in pending
                              if isinstance(p[1], dict) and p[1].get("thought")]
            for p in _flush():
                yield p
            hold = role in ("user", "tool")
            chars = 0
            shown = 0
            continue
        if hold and event == "thought" and d:
            if not pending:
                started = time.monotonic()
            pending.append((event, data))
            shown += len(str(d.get("thought") or ""))
            chars += len(str(d.get("reasoning_content") or ""))
            if shown < 160 and chars < 4096 and len(pending) < 1024 \
                    and (time.monotonic() - started) < 2.0:
                continue
            hold = False
            for p in _flush():
                yield p
            continue
        if event in ("output", "message") + _TERMINAL:
            hold = False
            for p in _flush():
                yield p
        yield event, data
    for p in _flush():
        yield p


def _call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def _merge_args(pieces: list) -> dict:
    """tool_call 参数碎片拼装（magpie ``mergeArgs``）：同 key 字符串续接。"""
    keys: dict[str, dict] = {}
    for piece in pieces:
        o = piece
        if isinstance(o, str):
            try:
                o = json.loads(o)
            except (ValueError, TypeError):
                continue
        if not isinstance(o, dict):
            continue
        for k, v in o.items():
            s = keys.setdefault(k, {"s": "", "raw": None, "has_raw": False, "str": False})
            if isinstance(v, str):
                if not v:
                    continue
                s["str"] = True
                s["s"] = v if (s["s"] and v.startswith(s["s"])) else s["s"] + v
            else:
                s["raw"] = v
                s["has_raw"] = True
    out = {}
    for k, s in keys.items():
        if s["str"]:
            out[k] = s["s"]
        elif s["has_raw"]:
            out[k] = s["raw"]
    return out


def _plain(name: str) -> str:
    return re.sub(r"[\s_.\-]+", "", str(name).lower())


def _resolve_name(name: str, declared: set[str]) -> str:
    """client_ 前缀的声明工具名读回原名（magpie resolveName 的客户端部分）。"""
    if name in declared:
        return name
    if name.startswith("client_") and name[7:] in declared:
        return name[7:]
    return name


def _unwrap_call(name: str, args, declared: set[str]) -> tuple[str, dict]:
    """tool_call / run_mcp 解包（magpie ``unwrapCall``）。"""
    obj = args if isinstance(args, dict) else None
    if name != "run_mcp":
        return _resolve_name(name, declared), obj or {}
    if not obj:
        return "", {}
    server = obj.get("server_name")
    if server is not None and str(server) not in ("", "client"):
        return "", {}  # 别的 MCP server 的调用是 Trae 自己的
    inner = str(obj.get("tool_name") or obj.get("name") or "").strip()
    if not inner:
        return "", {}
    a = obj.get("args") if obj.get("args") is not None else obj.get("arguments")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except (ValueError, TypeError):
            a = {"arguments": a}
    return _resolve_name(inner, declared), (a if isinstance(a, dict) else {})


def _declared_call(name: str, args: dict, declared: set[str],
                   offered: list[dict]) -> tuple[str, dict]:
    """名字与声明只差大小写/标点的调用读回声明名（magpie declaredCall 简化）。"""
    if name in declared or not declared:
        return name, args
    plain = _plain(name)
    same = [fn for fn in offered if _plain(fn["name"]) == plain]
    if len(same) == 1:
        return same[0]["name"], args
    return name, args


def _tokens_of(u) -> dict | None:
    """上游 token_usage → OpenAI usage（magpie ``tokensOf`` 核心字段）。"""
    if not isinstance(u, dict):
        return None

    def num(*vals) -> int:
        for v in vals:
            if v is not None:
                try:
                    return int(v) or 0
                except (TypeError, ValueError):
                    return 0
        return 0

    p = num(u.get("prompt_tokens"), u.get("input_tokens"), u.get("promptTokens"),
            u.get("inputTokens"))
    c = num(u.get("completion_tokens"), u.get("output_tokens"),
            u.get("completionTokens"), u.get("outputTokens"))
    if not p and not c:
        return None
    out = {"prompt_tokens": p, "completion_tokens": c,
           "total_tokens": num(u.get("total_tokens"), u.get("totalTokens")) or p + c}
    read = num(u.get("cache_read_input_tokens"), u.get("cacheReadInputTokens"),
               u.get("cached_tokens"))
    write = num(u.get("cache_creation_input_tokens"), u.get("cacheCreationInputTokens"))
    if read or write:
        out["prompt_tokens_details"] = {"cached_tokens": read}
    details = u.get("completion_tokens_details")
    thought = num(u.get("reasoning_tokens"),
                  details.get("reasoning_tokens") if isinstance(details, dict) else None)
    if thought:
        out["completion_tokens_details"] = {"reasoning_tokens": thought}
    return out


def _turn_usage(counts: list[dict]) -> dict | None:
    """一回合多次 token_usage 的合并（magpie ``turnUsage``）。

    同一 prompt 的重复计数只算一次；后续调用（prompt 更长）视为下一轮模型
    调用，prompt 取首调、写出/思考量取各调之和。
    """
    each = [u for i, u in enumerate(counts)
            if u.get("prompt_tokens") !=
            (counts[i + 1].get("prompt_tokens") if i + 1 < len(counts) else None)]
    if not each:
        return None
    if len(each) == 1:
        return each[0]
    first = dict(each[0])
    first.pop("completion_tokens_details", None)
    written = sum(int(u.get("completion_tokens") or 0) for u in each)
    thought = sum(int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
                  for u in each)
    first["completion_tokens"] = written
    first["total_tokens"] = int(first.get("prompt_tokens") or 0) + written
    if thought:
        first["completion_tokens_details"] = {"reasoning_tokens": thought}
    return first


async def _iter_parts(resp, offered: list[dict]):
    """v3 SSE → 增量 parts（magpie ``v3Parts``）。

    yield：{"reasoning": str} / {"text": str} / {"call": {...}} /
    {"usage": {...}} / {"finish": "stop"|...} / {"error": str, "code": ...}。
    """
    declared = {fn["name"] for fn in offered}
    calls: dict[str, dict] = {}
    counts: list[dict] = []
    finish = ""
    done = False
    text_seen = False
    async for event, data in _visible(http.iter_sse(resp), bool(offered)):
        d = data if isinstance(data, dict) else {}
        if event == "error" or (
                not event and isinstance(data, dict)
                and (d.get("code") is not None or d.get("error") is not None)
                and not d.get("thought") and not d.get("content")):
            e = d.get("error") if isinstance(d.get("error"), dict) else {}
            msg = str(d.get("message") or d.get("msg") or e.get("message")
                      or (data if isinstance(data, str) else "")
                      or "Trae agent task returned an error")
            code = d.get("code") if d.get("code") is not None else e.get("code")
            yield {"error": msg, "code": code}
            return
        if event in ("thought", "output", "message"):
            r = d.get("reasoning_content")
            if isinstance(r, str) and r:
                yield {"reasoning": r}
            t = d.get("thought") if event == "thought" \
                else (d.get("response") if d.get("response") is not None else d.get("content"))
            if isinstance(t, str) and t:
                text_seen = True
                yield {"text": t}
            continue
        if event == "tool_call":
            if d.get("require_local_execution") is False:
                continue  # Trae 云端自己执行的工具，不是客户端要回答的调用
            tid = str(d.get("toolcall_id") or d.get("tool_call_id")
                      or d.get("toolCallId") or "").strip()
            name = str(d.get("tool_name") or d.get("name") or "").strip()
            if not tid and not name:
                continue
            key = tid or ("name:" + name)
            c = calls.get(key)
            if c is None:
                c = {"id": tid or _call_id(), "name": name, "pieces": []}
                calls[key] = c
            if name:
                c["name"] = name
            args = d.get("arguments") if d.get("arguments") is not None else d.get("args")
            if args is not None and args != "":
                c["pieces"].append(args)
            continue
        if event == "token_usage":
            u = d.get("usage") if isinstance(d.get("usage"), dict) else d
            u = _tokens_of(u)
            if u:
                counts.append(u)
            continue
        if event in _TERMINAL:
            done = True
            fr = str(d.get("finish_reason") or d.get("stop_reason") or "").strip().lower()
            if fr in _FINISH:
                finish = _FINISH[fr]
            continue
        # task_created / model_config / agent_status / context_usage 等记账事件
    if not done:
        yield {"error": "Trae 的 agent task 在回合结束前断流了", "code": None}
        return
    out = []
    for c in calls.values():
        name = c["name"]
        if name in _TRAE_OWN_TOOLS and name not in declared:
            continue  # Trae 自己的循环工具，不是客户端的调用
        nm, a = _unwrap_call(name, _merge_args(c["pieces"]), declared)
        if not nm:
            continue
        nm, a = _declared_call(nm, a, declared, offered)
        out.append({"id": c["id"], "name": nm,
                    "arguments": json.dumps(a, ensure_ascii=False)})
    if not out and not text_seen:
        yield {"error": "Trae 的 agent task 没有返回任何内容", "code": None}
        return
    for c in out:
        yield {"call": c}
    usage = _turn_usage(counts)
    if usage:
        yield {"usage": usage}
    yield {"finish": "tool_calls" if out and finish != "length" else (finish or "stop")}


# ---------------------------------------------------------------------------
# 上游调用与响应转换
# ---------------------------------------------------------------------------
async def _post_stream(account: dict, body: dict, access_token: str):
    """发起任务流式请求并返回 (payload, client, 响应上下文管理器)。"""
    uid = str(account.get("uid") or "") or user_id_from_jwt(access_token)
    cred = account.get("_cred")
    payload = prepare_body(body, uid=uid, token=access_token, cred=cred)
    dev = chat_device(uid, cred)
    sealed = seal(json.dumps(payload, ensure_ascii=False))
    headers = build_headers(access_token, uid, dev, sealed=sealed)
    client = http.get_client()
    return payload, client, client.stream("POST", CHAT_URL,
                                          content=sealed["body"].encode("utf-8"),
                                          headers=headers, timeout=http.STREAM_TIMEOUT)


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


def _cool_account(account: dict, code, msg: str, model: str = "") -> None:
    """流内业务错误 → pool 冷却（work 通道；尽力而为，不让异常打断响应流）。"""
    try:
        from ...services.proxy import pool as _pool
        kind = _pool.classify(200, json.dumps({"code": code, "message": msg},
                                              ensure_ascii=False),
                              platform=account.get("platform", ""))
        _pool.note_error(account["id"], kind, channel=_pool.CH_WORK,
                         platform=account.get("platform", ""),
                         user_id=account.get("user_id", ""), model=model)
    except Exception:
        pass


def _upstream_error(part: dict) -> "UpstreamError":
    """parts 里的 error → UpstreamError（业务码在 body 里，交 pool.classify）。"""
    return UpstreamError(200, json.dumps({"code": part.get("code"),
                                          "message": part.get("error")},
                                         ensure_ascii=False))


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本（含结尾 [DONE]）。

    流内 ``event: error`` / 业务错误码：
    - 未输出任何内容前：抛 ``UpstreamError``，由 service 换号重试 + 冷却记日志；
    - 已输出内容后：注入错误事件 + ``[DONE]`` 收尾，并尽力冷却该账号。
    """
    payload, _client, ctx = await _post_stream(account, body, access_token)
    model = str(body.get("model") or payload.get("config_name") or "")
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    offered = _offered_tools(body)
    emitted = False
    pending_usage = None
    call_index = 0

    async with ctx as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for part in _iter_parts(resp, offered):
            if "error" in part:
                msg = str(part["error"])
                if not emitted:
                    raise _upstream_error(part)
                _cool_account(account, part.get("code"), msg, str(body.get("model") or ""))
                account["_stream_error"] = msg
                yield (f'event: error\ndata: {json.dumps({"error": {"message": msg, "code": part.get("code")}}, ensure_ascii=False)}\n\n')
                yield "data: [DONE]\n\n"
                return
            if "reasoning" in part:
                emitted = True
                yield _chunk(cid, model, {"reasoning_content": part["reasoning"]})
            elif "text" in part:
                emitted = True
                yield _chunk(cid, model, {"content": part["text"]})
            elif "call" in part:
                emitted = True
                call = part["call"]
                yield _chunk(cid, model, {"tool_calls": [{
                    "index": call_index, "id": call["id"], "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }]})
                call_index += 1
            elif "usage" in part:
                pending_usage = part["usage"]
                account["_stream_usage"] = pending_usage
            elif "finish" in part:
                yield _chunk(cid, model, {}, part["finish"])
                if pending_usage:
                    yield _usage_chunk(cid, model, pending_usage)
                    pending_usage = None
                yield "data: [DONE]\n\n"
                return
    yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合任务 SSE 为单个 chat.completion（模型名回显请求模型）。"""
    payload, _client, ctx = await _post_stream(account, body, access_token)
    model = str(body.get("model") or payload.get("config_name") or "")
    offered = _offered_tools(body)

    content, reasoning, calls = [], [], []
    usage = None
    finish = "stop"

    async with ctx as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            raise UpstreamError(resp.status_code, raw)
        async for part in _iter_parts(resp, offered):
            if "error" in part:
                raise _upstream_error(part)
            if "reasoning" in part:
                reasoning.append(part["reasoning"])
            elif "text" in part:
                content.append(part["text"])
            elif "call" in part:
                call = part["call"]
                calls.append({"id": call["id"], "type": "function",
                              "function": {"name": call["name"],
                                           "arguments": call["arguments"]}})
            elif "usage" in part:
                usage = part["usage"]
            elif "finish" in part:
                finish = part["finish"]

    text = "".join(content)
    message = {"role": "assistant", "content": text if text or not calls else None}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        result["usage"] = usage
    return result


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")