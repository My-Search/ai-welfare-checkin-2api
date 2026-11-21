"""ZCode → OpenAI 兼容反代。

上游是标准 **Anthropic Messages** 协议（``/v1/messages``），而本项目对外只
暴露 OpenAI 兼容（``/v1/chat/completions``），故本模块做双向翻译：

- 入站：OpenAI 请求体 → Anthropic Messages（``messages`` 分块 / ``system``
  提取 / ``tools`` 映射），逻辑与 ``zcode2api/app/openai_compat.py`` 对齐；
- 出站：Anthropic 响应（非流式 JSON 或 SSE 事件流）→ OpenAI 格式。

**两条通道**（由账号凭证决定，同一账号可自动降级）：

===========  ====================================================  ========
通道          上游                                                 验证码
===========  ====================================================  ========
Plan（JWT）   ``zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages``  需要
API Key      ``api.z.ai/api/anthropic/v1/messages``                不需要
===========  ====================================================  ========

Plan 通道的硬性要求（缺一即被上游拒，对齐 zcode2api/agent.py）：

1. **官方 system 身份块**必须前置（网关做内容审查，缺了回 3012）；
2. 最后一条非 system 消息追加 ``cache_control: ephemeral``；
3. JWT 的 ``user_id`` 注入 ``metadata.user_id``；
4. 阿里云无痕验证参数头 ``X-Aliyun-Captcha-Verify-Param``；
5. 追踪头含 ``x-request-id`` / ``x-zcode-session-type`` / ``x-zcode-trace-id``；
   ``x-session-id`` 为 3.14.3 口径禁发（实证多发触发 3012）；3.16+ 官方每
   请求都带（会话稳定裸 UUID），3.17.2 着装包已同步，勿回退；
6. 全量身份头（``X-Device-Mid`` 等）跟账号设备档案走。

**验证码由前端提供**：无痕验证需要真实浏览器跑阿里云 SDK，本服务不内置
求解器。前端在「反代」页预取验证码存入服务端缓存（``captcha_store``），
本模块按 TTL 取用；缓存为空时该请求直接失败并提示去页面过码，不静默降级。
"""
import asyncio
import json
import time
import uuid

from .protocol import captcha as zcode_captcha
from .protocol import constants as zcode_constants
from ...services.proxy import http

# 忙码（3008/3009/3010，并发位没轮到）的同字节重问节奏：ZCode 官方客户端 3.17.2
# 读到这三个码一律隔 1s、2s 重问同字节请求后放弃（上游 BUSY_WAITS，0.1.61
# L2061-2067：旧版六连问会把 2-3 倍于并发上限的请求压上线，官方节奏才是同款）。
# 拒答是即时的、真回答是迟的——重问只花一个往返，不花 token；重问期间请求体
# 与头都不变（x-query-id / x-session-id 按消息派生，重建结果就是同字节）。
BUSY_WAITS = (1.0, 2.0)


def _busy_response(status: int, text: str) -> bool:
    """该响应是否为忙码拒绝（业务码 3008/3009/3010）。"""
    try:
        data = json.loads(text or "")
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    return zcode_constants.biz_code(data) in zcode_constants.BIZ_BUSY


def _busy_sustained(account: dict, use_plan: bool) -> None:
    """忙码重问打满仍被拒：持续撞墙的收尾动作（收窄账号 + 平台计数）。

    - 账号级收窄（``pool.note_busy_narrow``）：在途 ≥2 才收窄（单发被拒不是
      本机过载），把该账号的并发上限收到「在途数−1」，5 分钟后自动恢复；
    - 平台级计数（``spec.note_busy_cap``）：1 分钟窗口内 ≥BUSY_N 次 → 整平台
      Plan 通道停打 3 分钟（防边缘防火墙 405 封出口）。

    仅 Plan 通道（Key 通道在另一台主机，没有这套并发门）。
    """
    if not use_plan:
        return
    try:
        from ...services.proxy import pool
        pool.note_busy_narrow(account["id"], account.get("_channel")
                              or pool.CH_SOLO, "zcode")
    except Exception:
        pass
    try:
        from . import spec as _spec
        _spec.note_busy_cap()
    except Exception:
        pass


def _busy_held_guard(account: dict, use_plan: bool) -> tuple[int, str] | None:
    """hold 门禁：忙码停打期内 Plan 通道本地快速失败，不发网络请求。

    返回 (status, body) 表示已拦截（调用方按降级/抛错处理）；None = 放行。
    API Key 通道（另一台主机）永不受 hold。
    """
    if not use_plan:
        return None
    try:
        from . import spec as _spec
    except Exception:
        return None
    if not _spec.busy_held():
        return None
    body = json.dumps({"type": "error", "error": {
        "type": "rate_limit_error", "message": _spec.busy_hold_message()}},
        ensure_ascii=False)
    return 429, body


def set_captcha(param: str, region: str = "") -> None:
    """前端完成人机验证后回填验证参数（服务端预解池为空时的兜底入口）。"""
    zcode_captcha.put_external(param)


def take_captcha() -> tuple[str, str]:
    """取一枚 (verifyParam, region)（服务端预解池）；无现货返回 ("", "")。

    Plan 通道反代热路径：**只读池、不触发同步解**（解一次要几十秒，会阻塞
    事件循环）。池空时由调用方决定：求解器就绪就先经 ``ensure_captcha`` 现解
    （在线程池里等），否则提示重新过码 / 走 API Key 回退。

    ⚠️ region 必须与 param 成对下发（缺 region 头时上游 3007/被风控拒，
    见 ``captcha.get_param_with_region``）。
    """
    param = zcode_captcha.peek()
    if not param:
        return "", ""
    return param, zcode_captcha.current_region()


async def ensure_captcha() -> bool:
    """池空时**自动现解**一枚验证码（求解器就绪时；线程池里等，不阻塞循环）。

    早期设计假设「验证码由前端提供」，但服务端本就带 ``captcha_node`` 求解器
    （签到路径在用）——反代路径也接上它，池冷时无需人工到页面过码。求解失败
    返回 False（调用方继续走无验证码请求 / API Key 回退，由上游决定是否拒绝）。
    ⚠️ 布尔判断必须用 ``captcha.has_token()``（只读）——``peek()`` 会把现货
    取走，用它检查等于每次把刚解好的验证码扔掉。
    """
    if zcode_captcha.has_token():
        return True
    if not zcode_captcha.available():
        return False
    import asyncio
    try:
        loop = asyncio.get_running_loop()
        # get_param 求解成功后会把一枚存入池（返回值本身被取走、丢弃即可）
        await loop.run_in_executor(None, zcode_captcha.get_param)
    except Exception:
        return False
    return zcode_captcha.has_token()


def captcha_state() -> dict:
    """验证码状态（供前端展示「已就绪 / 需过码」）。"""
    st = zcode_captcha.status()
    return {"ready": st["pooled"] > 0, "available": st["available"],
            "pooled": st["pooled"], "last_error": st["last_error"]}


# ── 请求体变换（OpenAI → Anthropic）────────────────────────────────────────
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _prompt_tokens(usage: dict) -> int | None:
    """OpenAI ``prompt_tokens`` 语义：**全部**输入 token（含命中缓存部分）。

    Anthropic 的 ``input_tokens`` **不含** ``cache_read_input_tokens`` /
    ``cache_creation_input_tokens``，相加才是调用方可感知的真实输入上下文
    占用（上游实测 system 身份块走缓存：input 57 + cache_read 256）。缺
    ``input_tokens`` 返回 None，调用方保留原值。
    """
    inp = _as_int(usage.get("input_tokens"))
    if inp is None:
        return None
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        extra = _as_int(usage.get(key))
        if extra:
            inp += extra
    return inp


def _cached_tokens(usage: dict) -> int:
    return _as_int(usage.get("cache_read_input_tokens")) or 0


def _text_from_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content
                 if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return ""


def _image_block(url: str) -> dict | None:
    """data:image/...;base64,xxx → Anthropic image block（外链无法回填，跳过）。"""
    if not url.startswith("data:"):
        return None
    head, _, b64 = url.partition(",")
    if not b64:
        return None
    media_type = head[5:].split(";")[0] or "image/png"
    return {"type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64}}


def _blocks_from_user_content(content) -> list:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return [{"type": "text", "text": ""}]
    blocks = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            blocks.append({"type": "text", "text": item["text"]})
        elif item.get("type") == "image_url":
            url = item.get("image_url") or {}
            if isinstance(url, dict):
                url = url.get("url") or ""
            block = _image_block(str(url))
            if block:
                blocks.append(block)
    return blocks or [{"type": "text", "text": ""}]


def openai_to_anthropic(payload: dict):
    """OpenAI 请求体 → Anthropic Messages 体；非法返回 (None, 错误)。"""
    from .protocol import constants as zc

    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        return None, "必须提供 model 参数"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None, "必须提供 messages 数组"

    system_parts = []
    out_msgs = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _text_from_content(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            out_msgs.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": str(msg.get("tool_call_id") or ""),
                    "content": _text_from_content(content),
                }],
            })
        elif role == "assistant":
            blocks = []
            text = _text_from_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if not isinstance(fn, dict):
                    continue
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"_raw": args}
                blocks.append({
                    "type": "tool_use", "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": args if isinstance(args, dict) else {},
                })
            out_msgs.append({"role": "assistant",
                             "content": blocks or [{"type": "text", "text": ""}]})
        else:
            out_msgs.append({"role": "user",
                             "content": _blocks_from_user_content(content)})

    body = {
        "model": model,
        "messages": out_msgs,
        "max_tokens": _as_int(payload.get("max_tokens")
                              or payload.get("max_completion_tokens")) or 4096,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    for key, target in (("temperature", "temperature"), ("top_p", "top_p")):
        if payload.get(key) is not None:
            try:
                body[target] = float(payload[key])
            except (TypeError, ValueError):
                pass
    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        body["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        body["stop_sequences"] = [str(s) for s in stop]
    if payload.get("stream"):
        body["stream"] = True

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        mapped = []
        for tool in tools:
            fn = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                mapped.append({
                    "name": str(fn["name"]),
                    "description": str(fn.get("description") or ""),
                    "input_schema": (fn.get("parameters")
                                     if isinstance(fn.get("parameters"), dict)
                                     else {"type": "object"}),
                })
        if mapped:
            body["tools"] = mapped
    choice = payload.get("tool_choice")
    if choice == "none":
        body.pop("tools", None)
    elif choice == "required":
        body["tool_choice"] = {"type": "any"}
    elif isinstance(choice, dict) and choice.get("type") == "function":
        name = str((choice.get("function") or {}).get("name") or "")
        if name:
            body["tool_choice"] = {"type": "tool", "name": name}

    # 模型名归一（上游大小写敏感）+ max_tokens 钳制（超限报 400 code 1210）
    body["model"] = zc.MODEL_NAME_MAP.get(str(body["model"]).lower(), body["model"])
    if isinstance(body.get("max_tokens"), int):
        body["max_tokens"] = max(1, min(body["max_tokens"], zc.MAX_TOKENS_LIMIT))
    return body, None


# ── 官方身份 system 块 + Start Plan「着装」（body 深度审查要求）──────────────
# zcode.z.ai 对 Start Plan 只放行「与 ZCode 客户端自己发的请求同构」的 body：
# 三段缓存 system 块（第 3 块末尾拼 agent 自己的 system 文本，第 4 块被拒）、
# 对话首个 turn 前置 <system-reminder> 当日日期一行、metadata.user_id 为设备
# 号 + 会话 UUID 的 JSON。深度审查只对被风控标记的账号启用（2026-10-24 实证：
# 未标记账号缺这些也放行，标记账号一律 405/3012）。文本为上游 3.17.2 官方
# prompt（zai-org/ZCode@a9fe401，经 magpie 插件 packages/zcode/prompt.mjs
# 逐字节照抄，字段级 SHA-256 前 16 位校验见 tests/test_zcode_dressing.py）。
_SYSTEM_JSON: str | None = None  # zcode_prompt.json 原文缓存（避免每请求读盘）


def _prompt() -> dict:
    """加载 Start Plan 着装用的官方 prompt 文本（zcode_prompt.json）。

    插件化迁移（b768007）后该 JSON 已随平台一起搬到 ``protocol/`` 子目录；
    路径必须以本文件为基准解析，不能再拼旧的 ``app/clients/zcode/``
    （那会让着装静默失效：读到 "{}" → ``dress_plan_body`` 原样返回 body）。
    """
    global _SYSTEM_JSON
    if _SYSTEM_JSON is None:
        from pathlib import Path
        p = Path(__file__).resolve().parent / "protocol" / "zcode_prompt.json"
        try:
            _SYSTEM_JSON = p.read_text(encoding="utf-8")
        except OSError as e:
            print(f"[zcode] Start Plan prompt 文本不可读，着装将跳过: {e}",
                  flush=True)
            _SYSTEM_JSON = "{}"
    try:
        return json.loads(_SYSTEM_JSON)
    except ValueError:
        return {}


def _os_version_line(profile_platform: str, profile_arch: str,
                     os_version: str | None) -> str:
    """prompt 里的 OS Version 行：``win32 10.0.26200 x64`` 形态。"""
    return f"{profile_platform} {os_version or ''} {profile_arch}".strip()


def _environment_block(profile) -> str:
    """第 3 块里的 # Environment 段（3.17.2 口径）。

    bullet 为 ``" - "``（前导一个空格），末尾追加 untrustedNote 行；
    powered-by 不再内嵌本段（3.17.2 起是独立动态段，见 dress_plan_body）。
    """
    e = _prompt().get("environment") or {}
    lines = [e.get("heading", "# Environment"),
             e.get("invokedLine",
                   "You have been invoked in the following environment: ")]
    # 工作目录：服务端没有真实会话目录；固定一个真实形态的路径即可
    # （网关无从核对路径，参考实现对每个 agent 会话也只透传其工作目录）。
    lines.append(f" - {e.get('cwdLabel', 'Primary working directory')}: D:\\code\\workspace")
    lines.append(f" - {e.get('gitLabel', 'Is a git repository')}: yes")
    plat = profile.platform if profile else "win32"
    arch = profile.arch if profile else "x64"
    os_ver = (profile.os_version if profile else None) or "10.0.26200"
    lines.append(f" - {e.get('platformLabel', 'Platform')}: {plat}")
    lines.append(f" - {e.get('osVersionLabel', 'OS Version')}: "
                 f"{_os_version_line(plat, arch, os_ver)}")
    note = e.get("untrustedNote")
    if note:
        lines.append(f" - {note}")
    return "\n".join(lines)


def _context_prefix_turn() -> dict:
    """对话首个 turn：``<system-reminder>`` 紧贴当日日期**一行**（3.17.2 同款，
    标签内不再有 intro/标题/outro 大段）。"""
    from datetime import date
    c = _prompt().get("context") or {}
    line = c.get("currentDateLine", "Today's date is {date}.").replace(
        "{date}", date.today().isoformat())
    return {"role": "user",
            "content": [{"type": "text",
                         "text": "<system-reminder>" + line + "</system-reminder>"}]}


def _cached_block(text: str) -> dict:
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}


def dress_plan_body(body: dict, device_mid: str, site: str = "zai",
                    session_key: str = "") -> dict:
    """把 Messages 请求体着装成 **ZCode Start Plan 的同构形态**（原地返回副本）。

    对齐上游 3.17.2 着装口径（magpie 插件 ``dress()``，zai-org/ZCode@a9fe401）：

    - 三段缓存 system 块：CLI 前缀 / 稳定段两段 / ``\\n\\n``+动态段——动态段
      顺序为 dynamicBehavior →（仅当请求 tools 里存在名为 "Skill" 的工具时）
      sessionGuidance → #Environment → poweredBy（**独立段**，``"You are
      powered by the model named {provider}/{model}."``，无 ``"- "`` 前缀） →
      contextManagement → **agent 自带 system 文本**（第 4 个块会被 405/3012
      拒绝，故必须并入第 3 块）；
    - 对话首个 turn 前置 ``<system-reminder>`` 当日日期一行 turn；
    - 除去最后一个非 system 消息的最后一个 block 外，剥掉全部 cache_control
      （工具定义上一律不带）；
    - ``metadata.user_id`` 为 ``{"device_id": 设备号, "account_uuid": "",
      "session_id": <会话 UUID>}`` 的 **JSON 字符串**（不是 JWT 的 user_id！），
      session_id 与请求头 ``x-session-id`` 同源（``identity.session_uuid``，
      会话键派生、会话内稳定）。
    """
    out = json.loads(json.dumps(body, ensure_ascii=False))
    p = _prompt()
    if not p:
        return out

    own: list[str] = []
    existing = out.get("system")
    if isinstance(existing, str):
        if existing.strip():
            own.append(existing)
    elif isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict) and item.get("type") == "text" \
                    and str(item.get("text") or "").strip():
                own.append(str(item["text"]))

    model = str(out.get("model") or "")
    provider = "bigmodel-api" if site == "bigmodel" else "zai-api"
    # 动态段顺序照上游 dress()：sessionGuidance 只在请求带 Skill 工具时出现
    # （官方只在用户可调 skill 时注入 slash 指引）。
    dynamic = [p.get("dynamicBehavior", "")]
    if any(isinstance(t, dict) and t.get("name") == "Skill"
           for t in (out.get("tools") or [])):
        dynamic.append(p.get("sessionGuidance", ""))
    dynamic.append(_environment_block(None))
    if model:
        dynamic.append(p.get("poweredBy", "You are powered by the model named "
                             "{provider}/{model}.").replace("{provider}", provider)
                       .replace("{model}", model))
    dynamic.append(p.get("contextManagement", ""))
    dynamic.extend(own)
    stable = p.get("stableSections") or []
    out["system"] = [
        _cached_block(p.get("cliPrefix", "You are ZCode, an interactive agent")),
        _cached_block("\n\n".join(stable)),
        _cached_block("\n\n" + "\n\n".join(x for x in dynamic if x)),
    ]

    out["messages"] = [_context_prefix_turn(), *(out.get("messages") or [])]

    last = None
    for m in out["messages"]:
        if not isinstance(m, dict) or m.get("role") == "system":
            continue
        last = m
        if isinstance(m.get("content"), list):
            for x in m["content"]:
                if isinstance(x, dict):
                    x.pop("cache_control", None)
    if last is not None:
        content = last.get("content")
        if isinstance(content, str):
            last["content"] = [_cached_block(content)]
        elif isinstance(content, list) and content:
            x = content[-1]
            if isinstance(x, dict) and not x.get("cache_control"):
                x["cache_control"] = {"type": "ephemeral"}
    if isinstance(out.get("tools"), list):
        for t in out["tools"]:
            if isinstance(t, dict):
                t.pop("cache_control", None)

    from .protocol import identity as zc_identity
    meta = out.get("metadata") if isinstance(out.get("metadata"), dict) else {}
    # user_id 形状照上游 userIdOf（JSON.stringify 无空格，故 separators 紧凑）；
    # session_id 与 x-session-id 头同源派生，会话内稳定。
    out["metadata"] = {**meta, "user_id": json.dumps(
        {"device_id": device_mid, "account_uuid": "",
         "session_id": zc_identity.session_uuid(session_key, device_mid)},
        separators=(",", ":"))}
    return out


def apply_identity_system(body: dict, model: str = "") -> None:
    """（旧）前置官方 system 身份块。保留兼容旧调用，dress_plan_body 已取代。"""
    blocks = _system_blocks()
    if not blocks:
        return
    existing = body.get("system")
    if isinstance(existing, list) and existing:
        first = existing[0]
        if isinstance(first, dict) and first.get("text") == blocks[0].get("text"):
            return
    official = [json.loads(json.dumps(b)) for b in blocks]
    if model:
        official.append({
            "type": "text",
            "text": f"- You are powered by the model named {model}.",
            "cache_control": {"type": "ephemeral"},
        })
    user_blocks = []
    if isinstance(existing, str) and existing.strip():
        user_blocks = [{"type": "text", "text": existing}]
    elif isinstance(existing, list):
        for item in existing:
            if isinstance(item, dict) and item.get("type") == "text" \
                    and str(item.get("text") or "").strip():
                user_blocks.append(item)
    body["system"] = official + user_blocks


def apply_cache_control(body: dict) -> None:
    """最后一条非 system 消息的最后一个 block 加 ``cache_control: ephemeral``。

    Anthropic 对低于缓存门槛的请求静默忽略该标记，故无条件追加是安全的。
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = [{"type": "text", "text": content,
                               "cache_control": {"type": "ephemeral"}}]
            return
        if isinstance(content, list) and content:
            last = content[-1]
            if isinstance(last, dict) and not last.get("cache_control"):
                last["cache_control"] = {"type": "ephemeral"}
            return
        return


def apply_user_id(body: dict, user_id: str) -> None:
    """注入 ``metadata.user_id``（保留既有 metadata 字段，幂等）。"""
    if not user_id:
        return
    existing = body.get("metadata")
    metadata = dict(existing) if isinstance(existing, dict) else {}
    metadata["user_id"] = user_id
    body["metadata"] = metadata


def prepare_plan_body(body: dict, user_id: str = "", device_mid: str = "",
                      site: str = "zai", session_key: str = "") -> dict:
    """Plan 通道请求体变换：按 Start Plan 同构形态着装（dress_plan_body）。

    ``user_id`` 参数保留旧签名兼容（旧实现注入 JWT user_id——**已被证伪**：
    网关要的是设备号 JSON，见 dress_plan_body）。``session_key`` 为调用方
    会话键（service 层 ``account["_session_key"]``，客户端请求头里的会话标识），
    派生 metadata.user_id 的 session_id 与请求头 x-session-id。
    """
    out = json.loads(json.dumps(body, ensure_ascii=False))
    try:
        out = dress_plan_body(out, device_mid or user_id, site, session_key)
    except Exception as e:
        # 变换永不放大请求失败，但不能静默吞掉——着装失效会被上游风控
        # 405/3012 拒绝，必须留痕便于发现（插件化路径 bug 曾静默数日）。
        print(f"[zcode] Start Plan 着装失败，使用原始请求体: {e}", flush=True)
    return out


# ── 上游调用 ────────────────────────────────────────────────────────────────
def _plan_url() -> str:
    from .protocol import constants as zc
    return zc.PLAN_MESSAGES_URL


def _api_key_url(provider: str = "zai") -> str:
    from .protocol import constants as zc
    return (zc.BIGMODEL_ANTHROPIC_URL if provider == "bigmodel"
            else zc.ZAI_ANTHROPIC_URL)


def _is_captcha_challenge(status: int, text: str, headers) -> bool:
    from .protocol import constants as zc
    if headers and (headers.get(zc.CAPTCHA_HEADER) or "").strip():
        return True
    if status in (400, 403) and any(m in text for m in zc.CAPTCHA_BODY_MARKERS):
        return True
    low = (text or "").lower()
    return status == 403 and ("captcha" in low or "verify" in low)


def _business_error(status: int, text: str) -> bool:
    """HTTP 200 但 body 是**业务错误信封**（非 SSE 流）判定。

    上游实测会以 HTTP 200 + JSON 返回业务错误（如额度耗尽
    ``{"code":1005,"msg":"exceed quota limit"}``）。若不识别，流式路径会把
    它当「0 token 的空流成功」记 ok——额度耗尽的账号永远显示可用。判定：
    JSON dict 且（带 anthropic error type / 业务码非 0/200/缺失）。
    """
    from .protocol import constants as zc
    if status >= 400:
        return True
    try:
        data = json.loads(text or "")
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if str(data.get("type") or "") == "error":
        return True
    code = zc.biz_code(data)
    return code != -1 and code not in (0, 200)


def _headers(account: dict, token: str, verify_param: str,
             verify_region: str, use_plan: bool, messages=None) -> dict:
    """构造上游请求头。

    Plan 通道用 Start Plan 专用头集（``identity.plan_source_headers``：无
    X-Device-Mid、production/electron、UA 带 ai-sdk 后缀、query-source、
    x-session-id 会话稳定、x-query-id 每轮稳定）——2026-10-24 实证：网关对
    Start Plan 做 body 深度审查，头集必须与官方客户端同构；验证码只在 claim
    （billing）需要，着装正确的 messages 不需要。Key 通道最小头集不变
    （x-query-id / x-session-id 同步轮次/会话稳定化）。
    """
    from .protocol import constants as zc, identity
    from .protocol.fingerprint import profile_for

    cred = account.get("_cred") or {}
    profile = profile_for(str(cred.get("uid") or account.get("uid") or account["id"]))
    # 会话键由 service 层在选号后挂到 account（客户端请求头里的会话标识）；
    # 无则各派生函数按设备号退化为稳定值。
    session_key = str(account.get("_session_key") or "")
    if use_plan:
        return {
            **identity.plan_source_headers(profile, session_key=session_key,
                                           messages=messages,
                                           device=profile.device_mid),
            "Authorization": f"Bearer {token}",
        }
    return {
        "content-type": "application/json",
        "anthropic-version": zc.ANTHROPIC_VERSION,
        "x-api-key": token,
        **identity.identity_headers(profile),
        **identity.api_key_trace_headers(session_key=session_key,
                                         device=profile.device_mid,
                                         messages=messages),
    }


def _resolve_channel(account: dict, token: str, force_apikey: bool = False) -> tuple[bool, str]:
    """决定本次走 Plan 还是 API Key 通道：返回 (use_plan, 实际 token)。

    ``force_apikey=True`` 时优先走 API Key 回退通道（Plan 通道失败后的重试）。
    """
    cred = account.get("_cred") or {}
    api_key = str(cred.get("apiKey") or "").strip()
    jwt = str(cred.get("zcodejwttoken") or "").strip()
    if force_apikey and api_key:
        return False, api_key
    if jwt:
        return True, jwt
    if api_key:
        return False, api_key
    return True, token


def _build(account: dict, body: dict, force_apikey: bool = False) -> tuple[str, dict, bytes, bool]:
    """构造 (url, headers, payload, use_plan)。"""
    from .protocol import constants as zc, fingerprint, oauth

    # 入站翻译：OpenAI 请求体 → Anthropic Messages 体。**两条通道的上游都是
    # Anthropic 协议**，必须在通道分支之前完成；否则会以 OpenAI 原始形态直发
    # 上游（纯文本恰好协议兼容而“看似成功”，一旦带 tools 即被拒：
    # ``400 body.tools.0.name: Field required``——tools 嵌在 OpenAI 的
    # ``function`` 里，上游读顶层 ``name`` 自然缺字段）。
    anthropic_body, err = openai_to_anthropic(body)
    if err:
        raise UpstreamError(400, json.dumps(
            {"type": "error", "error": {"type": "invalid_request_error",
                                        "message": err}}, ensure_ascii=False))

    token = str(account.get("_token") or "")
    use_plan, token = _resolve_channel(account, token, force_apikey)
    if use_plan:
        cred = account.get("_cred") or {}
        profile = fingerprint.profile_for(
            str(cred.get("uid") or account.get("uid") or account["id"]))
        site = str(cred.get("provider") or "zai")
        payload = prepare_plan_body(anthropic_body, device_mid=profile.device_mid,
                                    site=site,
                                    session_key=str(account.get("_session_key") or ""))
        url = _plan_url()
    else:
        cred = account.get("_cred") or {}
        provider = str(cred.get("provider") or "zai")
        payload = json.loads(json.dumps(anthropic_body, ensure_ascii=False))
        url = _api_key_url(provider)
    # 出站头：Plan 通道把 Anthropic 消息传给身份层生成「每轮 x-query-id」
    # （0.1.55 官方 queryOf 语义：同一问下所有请求共用，服务端按它归因轮次）；
    # Key 通道 x-query-id 同步为轮次口径（原每请求随机会呈现「每请求一问」画像）。
    headers = _headers(account, token, "", "", use_plan,
                       messages=anthropic_body.get("messages"))
    return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8"), use_plan


def _has_api_key_fallback(account: dict) -> bool:
    return bool(str((account.get("_cred") or {}).get("apiKey") or "").strip())


def _prefer_plan_failure(plan_failure: tuple[int, str] | None,
                         status: int, raw: str) -> tuple[int, str]:
    """双通道都失败时的**错误归因**：优先透出 Plan 通道的首击错误。

    Key 通道的 1113「Insufficient balance or no resource package」是该账号
    API Key 的**永久态**（zcode2api 实证），对「明明领了积分却用不了」的
    用户是噪音——它会把真实原因（Plan 通道的风控 3012 / 验证码 / 限流 /
    额度）掩盖成「没余额」。
    """
    if plan_failure is not None:
        low = (raw or "").lower()
        if ("1113" in low or "insufficient" in low
                or "no resource package" in low):
            return plan_failure
    return (status, raw)


def _should_fallback(status: int, body: str, use_plan: bool) -> bool:
    """Plan 通道失败是否值得改走 API Key 通道。

    仅 Plan 通道（Key 通道无更优退路）；且失败属于「额度/限流/验证码/风控」
    这类**通道级**问题——凭证失效（401）换通道也没用，不回退。
    """
    if not use_plan:
        return False
    if status in (401, 403):
        return False                      # 凭证失效：回退通道也用同一账号，无意义
    if status == 429:
        return True
    from .protocol import constants as zc
    if status in zc.EXHAUST_HTTP_STATUSES:
        return True
    low = (body or "").lower()
    return any(k in low for k in ("quota", "insufficient", "exhaust",
                                  "unusual activity", "3012", "3007", "captcha"))


def _anthropic_to_openai(data: dict, model: str) -> dict:
    """Anthropic message 响应 → OpenAI chat.completion。"""
    text_parts = []
    tool_calls = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {"name": str(block.get("name") or ""),
                             "arguments": json.dumps(block.get("input") or {},
                                                     ensure_ascii=False)},
            })
    usage = data.get("usage") or {}
    in_tok = _prompt_tokens(usage) or 0
    out_tok = _as_int(usage.get("output_tokens")) or 0
    cached = _cached_tokens(usage)
    message = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage_out = {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                 "total_tokens": in_tok + out_tok}
    if cached:
        usage_out["prompt_tokens_details"] = {"cached_tokens": cached}
    return {
        "id": str(data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(data.get("model") or model),
        "choices": [{
            "index": 0, "message": message,
            "finish_reason": _STOP_REASON_MAP.get(data.get("stop_reason"), "stop"),
        }],
        "usage": usage_out,
    }


class _StreamConverter:
    """Anthropic SSE 事件流 → OpenAI chunk 流（有状态）。"""

    def __init__(self, model: str):
        self.model = model
        self.chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.usage = {"prompt_tokens": None, "completion_tokens": None,
                      "total_tokens": None}
        self.cached_tokens = 0
        self._tool_seq = 0

    def start(self) -> str:
        return self._chunk({"role": "assistant", "content": ""})

    def done(self) -> str:
        return "data: [DONE]\n\n"

    def feed(self, evt: dict) -> list:
        etype = evt.get("type")
        if etype == "message_start":
            msg = evt.get("message") or {}
            if msg.get("id"):
                self.chunk_id = str(msg["id"])
            prompt = _as_int((msg.get("usage") or {}).get("input_tokens"))
            if prompt is not None:
                self.usage["prompt_tokens"] = prompt
            return []
        if etype == "content_block_start":
            block = evt.get("content_block") or {}
            if block.get("type") == "tool_use":
                idx = self._tool_seq
                self._tool_seq += 1
                return [self._chunk({"tool_calls": [{
                    "index": idx, "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""),
                                 "arguments": ""}}]})]
            return []
        if etype == "content_block_delta":
            delta = evt.get("delta") or {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                return [self._chunk({"content": delta["text"]})]
            if delta.get("type") == "input_json_delta" \
                    and isinstance(delta.get("partial_json"), str):
                return [self._chunk({"tool_calls": [{
                    "index": max(self._tool_seq - 1, 0),
                    "function": {"arguments": delta["partial_json"]}}]})]
            return []
        if etype == "message_delta":
            reason = _STOP_REASON_MAP.get((evt.get("delta") or {}).get("stop_reason"),
                                          "stop")
            usage = evt.get("usage") or {}
            # 收尾的 message_delta 才带真实 input_tokens（message_start 恒为
            # 占位 0），且不含缓存命中部分——用 _prompt_tokens 覆盖归一。
            prompt = _prompt_tokens(usage)
            if prompt is not None:
                self.usage["prompt_tokens"] = prompt
            out = _as_int(usage.get("output_tokens"))
            if out is not None:
                self.usage["completion_tokens"] = out
            self.cached_tokens = _cached_tokens(usage)
            return [self._chunk({}, finish_reason=reason)]
        return []

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> str:
        total = None
        if self.usage["prompt_tokens"] is not None or self.usage["completion_tokens"] is not None:
            total = (self.usage["prompt_tokens"] or 0) + (self.usage["completion_tokens"] or 0)
        self.usage["total_tokens"] = total
        payload = {
            "id": self.chunk_id, "object": "chat.completion.chunk",
            "created": self.created, "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if finish_reason is not None:
            usage_out = dict(self.usage)
            if self.cached_tokens:
                usage_out["prompt_tokens_details"] = {
                    "cached_tokens": self.cached_tokens}
            payload["usage"] = usage_out
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield OpenAI SSE 文本。

    Plan 通道失败（额度/限流/验证码/风控）且账号有 API Key 时自动改走回退通道，
    对下游透明。池冷时自动现解验证码（``ensure_captcha``，求解器就绪时）。
    """
    account["_token"] = access_token
    model = str(body.get("model") or "")
    force_apikey = False
    plan_failure: tuple[int, str] | None = None   # 首击（Plan 通道）失败现场
    busy_waits = 0                                # 忙码重问次数（1s/2s，官方节奏）
    while True:
        url, headers, payload, use_plan = _build(account, body, force_apikey)
        # 忙码停打 hold 门禁（见 _busy_held_guard）：hold 期 Plan 通道不发网络。
        # 有 API Key 则直接降级重试（force_apikey 继续循环）；没有则抛 429。
        held = _busy_held_guard(account, use_plan and not force_apikey)
        if held:
            if (not force_apikey and _has_api_key_fallback(account)):
                force_apikey = True
                continue
            raise UpstreamError(held[0], held[1])
        converter = _StreamConverter(model)
        emitted = False
        saw_done = False
        client = http.get_client()
        async with client.stream("POST", url, headers=headers, content=payload,
                                 timeout=http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                # 忙码（3008/3009/3010）：并发位没轮到，官方客户端隔 1s/2s 重问
                # 同字节请求——只花往返不花 token，先重问再谈降级（use_plan 且
                # 未降级时才重问；Key 通道在另一台主机，没有这套并发门）。
                # 重问打满仍忙 = 持续撞墙：收窄账号 + 平台级计数（见
                # _busy_sustained），然后落到降级/抛错。
                if (use_plan and not force_apikey
                        and _busy_response(resp.status_code, raw)):
                    if busy_waits < len(BUSY_WAITS):
                        await asyncio.sleep(BUSY_WAITS[busy_waits])
                        busy_waits += 1
                        continue
                    _busy_sustained(account, use_plan)
                if use_plan and _is_captcha_challenge(resp.status_code, raw, resp.headers):
                    account["_captcha_challenge"] = True
                if (not force_apikey and _has_api_key_fallback(account)
                        and _should_fallback(resp.status_code, raw, use_plan)):
                    plan_failure = (resp.status_code, raw)
                    force_apikey = True
                    continue
                raise UpstreamError(
                    *_prefer_plan_failure(plan_failure, resp.status_code, raw))
            # ⚠️ HTTP 200 也可能是 JSON 业务错误信封（实测：额度耗尽
            # ``{"code":1005,"msg":"exceed quota limit"}``，非 SSE）。不识别会被
            # 当「0 token 空流」记成功，额度耗尽的账号永远显示「可用」。
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                if _business_error(200, raw):
                    # 忙码信封（HTTP 200 + 3008/3009/3010）同样先重问（见上）
                    if (use_plan and not force_apikey
                            and _busy_response(200, raw)):
                        if busy_waits < len(BUSY_WAITS):
                            await asyncio.sleep(BUSY_WAITS[busy_waits])
                            busy_waits += 1
                            continue
                        _busy_sustained(account, use_plan)
                    if use_plan and _is_captcha_challenge(200, raw, resp.headers):
                        account["_captcha_challenge"] = True
                    if (not force_apikey and _has_api_key_fallback(account)
                            and _should_fallback(200, raw, use_plan)):
                        plan_failure = (200, raw)
                        force_apikey = True
                        continue
                    raise UpstreamError(*_prefer_plan_failure(plan_failure, 200, raw))
                raise UpstreamError(502, f"上游响应非 SSE（{ctype or '无 content-type'}）:"
                                         f" {raw[:200]}")
            yield converter.start()
            async for _event, data in http.iter_sse(resp):
                if data == "[DONE]":
                    saw_done = True
                    break
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "error":
                    raw = json.dumps(data, ensure_ascii=False)
                    if not emitted:
                        raise UpstreamError(200, raw)
                    account["_stream_error"] = raw[:300]
                    yield f"data: {raw}\n\n"
                    break
                for out in converter.feed(data):
                    yield out
                if data.get("type") == "content_block_delta":
                    emitted = True
            yield converter.done()
            account["_stream_usage"] = {
                "prompt_tokens": converter.usage.get("prompt_tokens") or 0,
                "completion_tokens": converter.usage.get("completion_tokens") or 0,
                "total_tokens": converter.usage.get("total_tokens") or 0,
            }
            return


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：请求上游非流式 body，翻译为单个 chat.completion。

    Plan 通道失败时同样可降级到 API Key 回退通道；池冷时自动现解验证码。
    """
    account["_token"] = access_token
    payload_body = json.loads(json.dumps(body, ensure_ascii=False))
    payload_body.pop("stream", None)
    model = str(body.get("model") or "")
    force_apikey = False
    plan_failure: tuple[int, str] | None = None
    busy_waits = 0                                # 忙码重问次数（1s/2s，官方节奏）
    while True:
        url, headers, payload, use_plan = _build(account, payload_body, force_apikey)
        # 忙码停打 hold 门禁（见 stream_chat 同名注）：hold 期 Plan 通道不发网络。
        held = _busy_held_guard(account, use_plan and not force_apikey)
        if held:
            if (not force_apikey and _has_api_key_fallback(account)):
                force_apikey = True
                continue
            raise UpstreamError(held[0], held[1])
        client = http.get_client()
        resp = await client.post(url, headers=headers, content=payload,
                                 timeout=http.SHORT_TIMEOUT)
        if resp.status_code >= 400 or _business_error(resp.status_code, resp.text):
            raw = resp.text
            # 忙码（3008/3009/3010）：并发位没轮到，官方客户端隔 1s/2s 重问
            # 同字节请求（见 stream_chat 注）；非流式同款。重问打满仍忙 =
            # 持续撞墙：收窄账号 + 平台级计数。
            if (use_plan and not force_apikey
                    and _busy_response(resp.status_code, raw)):
                if busy_waits < len(BUSY_WAITS):
                    await asyncio.sleep(BUSY_WAITS[busy_waits])
                    busy_waits += 1
                    continue
                _busy_sustained(account, use_plan)
            if use_plan and _is_captcha_challenge(resp.status_code, raw, resp.headers):
                account["_captcha_challenge"] = True
            if (not force_apikey and _has_api_key_fallback(account)
                    and _should_fallback(resp.status_code, raw, use_plan)):
                plan_failure = (resp.status_code, raw)
                force_apikey = True
                continue
            raise UpstreamError(
                *_prefer_plan_failure(plan_failure, resp.status_code, raw))
        try:
            data = resp.json()
        except ValueError:
            raise UpstreamError(502, f"上游响应非 JSON: {resp.text[:200]}") from None
        if not isinstance(data, dict):
            raise UpstreamError(502, "上游响应格式异常")
        return _anthropic_to_openai(data, model)


def fetch_models_sync(account: dict, access_token: str) -> list:
    """模型清单：由账号额度快照推导（ZCode 无独立模型目录接口）。

    走同步路径以免在事件循环里打网络；失败返回空列表由调用方回退静态表。
    """
    try:
        from .protocol import billing
        from .protocol.fingerprint import profile_for

        cred = account.get("_cred") or {}
        profile = profile_for(str(cred.get("uid") or account.get("uid") or account["id"]))
        jwt = str(cred.get("zcodejwttoken") or "").strip()
        api_key = str(cred.get("apiKey") or "").strip()
        if jwt:
            data = billing.fetch_balance(jwt, profile)
        elif api_key:
            data = billing.fetch_balance("", profile, api_key=api_key)
        else:
            return []
    except Exception:
        return []
    names = []
    for item in data.get("items") or []:
        name = str(item.get("source") or "").strip()
        if name and name not in names:
            names.append(name)
    return [{"id": n, "name": ""} for n in names]


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {body[:200]}")
