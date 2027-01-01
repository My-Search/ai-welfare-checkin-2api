"""WorkBuddy（腾讯 CodeBuddy 国内版 / 国际版）→ OpenAI 兼容反代。

上游 ``POST /v2/chat/completions`` 本身就是 OpenAI 兼容格式（GLM/Kimi/MiniMax/
DeepSeek 统一网关），因此只需：
- **强制 stream=True**（上游拒绝非流式：HTTP 400 / code 11101），非流式由本地聚合；
- 中性化 agent system prompt（腾讯内容过滤会拦截 "You are Claude Code..." 类提示）；
- 客户端身份对齐官方 5.9.3 桌面形态（``identity.chat_identity_headers``：UA 不以
  ``WorkBuddy/<版本>`` 开头回 error 10085，且官方聊天不带 x-codebuddy-request）；
- 请求体翻译：``max_completion_tokens``→``max_tokens``、历史 ``reasoning_content``
  折进 ``reasoning``（``tool_contract.translate_upstream_names``）；
- 推理参数：``none/off`` 删除（OFF_TAKEN 两模型除外，透传 "none"），显式要求时补
  ``reasoning_summary:"auto"``；
- SSE 透传清洗（删除空 ``tool_calls: []``、补 ``object/created``、确保 ``[DONE]``）；
- 401 先刷新重发一次；续期后被拒先保留账号并退避重试，连续 6 次才判登录失效
  （magpie 0.2.90，见 ``refused_after_renewal_held``）。

**双区域**：国内版走 ``copilot.tencent.com``，国际版走 ``www.workbuddy.ai``
（同一套协议、不同主机与身份头），由 ``_endpoint()`` 按账号平台选择。

参考：9router open-sse/executors/codebuddy-cn.js；magpie workbuddy 0.2.90。
"""
import asyncio
import json
import re
import threading
import time
import uuid

from ...services.proxy import http
from ...services.proxy.sse import is_newline_keepalive
from . import tool_contract
from .identity import APP_NAME_CN, chat_identity_headers

# 站点端点（测试与判定引用；实际请求主机经 endpoint_of 按账号域名解析——
# 云托管企业账号发企业域名，见 _endpoint）
CN_SITE = "https://copilot.tencent.com"
INTL_SITE = "https://www.workbuddy.ai"

# 国际版（CLI 身分）请求体的 Content-Encoding：body 由
# ``workbuddy_intl.prepare_cli_body`` 预压缩（见 _encode_payload）。
CLI_CONTENT_ENCODING = "gzip"


def _endpoint(account: dict, access_token: str) -> tuple[str, dict]:
    """按账号平台返回 (上游 URL, 请求头)。

    两个 build 的聊天身份头统一由 ``identity.chat_identity_headers`` 给出
    （W1，对齐 magpie 0.2.24：UA ``WorkBuddy/5.9.3 <appName>/5.9.3 CLI/2.165.0``、
    X-IDE-Type/Name WorkBuddy、X-Agent-Runtime local-agent、x-stainless 整族，
    不带 x-codebuddy-request）。国际版由 ``workbuddy_intl.chat_headers`` 组装
    （共享生成器 + 会话头族 + 链路头族）：缺会话头族上游直接 HTTP 400
    ``code 11128``「没有通过渠道校验」；国内版在此补账号侧头。国际版对话请求
    体按官方 CLI 契约走（``prepare_cli_body``：剔客户端字段 + cache_retention +
    紧凑 JSON + gzip），调用方据 ``headers.get("Content-Encoding")`` 判断是否已编码。
    """
    if account.get("platform") == "workbuddy-intl":
        from ..workbuddy.client import endpoint_of
        from ..workbuddy_intl.client import chat_headers
        cred = dict(account.get("_cred") or {})
        cred["accessToken"] = access_token
        headers = chat_headers(cred, session_key=account.get("_session_key") or "")
        headers["Accept"] = "text/event-stream"
        headers["Content-Encoding"] = CLI_CONTENT_ENCODING
        # 云托管企业账号的聊天发企业主机（magpie 0.2.32 sign → moved()）；
        # 普通账号 endpoint_of 原样回站点端点。
        base = endpoint_of("https://www.workbuddy.ai", cred)
        return f"{base}/v2/chat/completions", headers

    # 国内版：共享身份头 + 账号/会话侧头（对齐 magpie sign()：官方客户端两个
    # build 都发这套，缺失只会让「使用端归因」为空并加重非官方画像）。
    headers = chat_identity_headers(APP_NAME_CN)
    headers["Authorization"] = f"Bearer {access_token}"
    headers["Accept"] = "text/event-stream"
    cred = dict(account.get("_cred") or {})
    uid = str(cred.get("uid") or cred.get("userId") or "")
    if uid:
        headers["X-User-Id"] = uid
    headers.setdefault("X-Domain", str(cred.get("domain") or "codebuddy.cn"))
    enterprise = str(cred.get("enterpriseId") or cred.get("tenantId") or "").strip()
    if enterprise:
        # 企业号聊天也带企业头（magpie sign L362 对每个请求统一带
        # enterpriseHeaders；缺了按个人账号回答，模型/权益都不对）
        headers["X-Enterprise-Id"] = enterprise
        headers["X-Tenant-Id"] = enterprise
    from ..workbuddy_intl.client import (conversation_id_for,
                                         session_headers)
    conv = conversation_id_for(uid or account.get("id") or "cn",
                               account.get("_session_key") or "")
    headers.update(session_headers(conv))
    # 云托管企业账号的聊天发企业域名（magpie 0.2.32 sign → moved()：
    # 此类 token 在站点端点无效，客户端把企业域名顶到站点端点的位置）
    from ..workbuddy.client import endpoint_of
    base = endpoint_of("https://copilot.tencent.com", cred)
    return f"{base}/v2/chat/completions", headers


def _endpoint_conv(account: dict) -> str:
    """与 ``_endpoint`` 同源的会话 id（growth 事件用；空串 = 不注入）。"""
    cred = dict(account.get("_cred") or {})
    uid = str(cred.get("uid") or cred.get("userId") or "")
    from ..workbuddy_intl.client import conversation_id_for
    return conversation_id_for(uid or account.get("id") or "cn",
                               account.get("_session_key") or "")

NEUTRAL_PROMPT = "You are a helpful AI assistant that helps with software engineering tasks."
# 国际版上游要求首条必须是 system 时补的提示（对齐参考实现的 DEFAULT_SYSTEM_PROMPT）
DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
INTL_PLATFORM = "workbuddy-intl"

# W4（magpie OFF_TAKEN L123-131，0.2.7 于 2026-10-31 两 build 实测）：这些模型对
# reasoning_effort "none" 真正关闭思考（0 reasoning tokens，deepseek-v4.1-flash 及
# 其付费档 id deepseek-v4.1-flash-sg），是官方「关闭思考」形态——透传；其余模型
# 上游没有 none 档，none/off 一律删字段（否则落默认 high 思考，删了至少不比它差）。
OFF_TAKEN_MODELS = frozenset({"deepseek-v4.1-flash", "deepseek-v4.1-flash-sg"})
# 9router 的 agent 特征正则（原样移植）：命中即替换为中性提示，规避内容过滤。
_AGENT_PATTERN = re.compile(
    r"you are claude code|claude.?code.+official.+cli|anthropic.+official.+cli"
    r"|anxthxropic.+official.+cli|you are (?:cursor|windsurf|cline|aider|continue|copilot|cody)"
    r"|you are an? (?:ai )?(?:coding |code )?agent|cc_entrypoint\s*=\s*(?:cli|vscode|jetbrains|gui)"
    r"|claude.?code.+issues|give feedback.+claude.?code|you are .{0,30}(?:powerful )?ai agent"
    r"|orchestration capabilities|OhMyOpenCode|<agent-identity>|<Role>|<Behavior_Instructions>",
    re.IGNORECASE,
)


def _flatten(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


#: WorkBuddy 客户端随聊天体自带的增长事件（magpie GROWTH_SEND，0.2.31）：
#: 官方 5.6.2 CLI（reportChatRequestSendTelemetry）在 growth 开关打开时把它
#: 放进 chat 体（extra_vars.growthEvent JSON 字符串 + initiator "user"）而不
#: 走 /v2/report——**聊天自带唯一的每聊活动标记**。无证据表明服务端读它计
#: 每日积分，属保守复刻客户端遥测（plugins#691 的 5.9.4 抓包实证）。
GROWTH_SEND = "chat_request_send"


def _answered_before(msgs: list, i: int) -> bool:
    """msgs[i] 是否是「回答前一条」的消息（工具结果等），而非用户自己的话。

    上游 answeredBefore 语义的收敛版：带 tool_result 块的用户消息、紧跟
    tool/assistant 轮的用户消息都算回答（Claude Code 会把提醒文本塞在工具
    结果旁边，按它开新轮会每步一轮）。
    """
    def _has_block(m, kind) -> bool:
        c = m.get("content")
        return isinstance(c, list) and any(
            isinstance(b, dict) and b.get("type") == kind for b in c)
    if _has_block(msgs[i], "tool_result"):
        return True
    j = i - 1
    while j >= 0 and isinstance(msgs[j], dict) and msgs[j].get("role") == "system":
        j -= 1
    prev = msgs[j] if j >= 0 else None
    if isinstance(prev, dict) and prev.get("role") in ("tool", "assistant"):
        return True
    return False


def _growth_input_length(msgs: list) -> int:
    """最后一条用户自己的消息的文本长度（上游 inputLengthOf；无则 0）。"""
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i]
        if not isinstance(m, dict) or m.get("role") != "user" \
                or _answered_before(msgs, i):
            continue
        c = m.get("content")
        if isinstance(c, str):
            return len(c)
        if isinstance(c, list):
            return sum(len(p.get("text") or "") for p in c
                       if isinstance(p, dict) and p.get("type") == "text"
                       and isinstance(p.get("text"), str))
        return 0
    return 0


def with_growth(payload: dict, conv: str) -> None:
    """给聊天体注入 extra_vars.growthEvent + initiator（上游 withGrowth）。

    只在会话 id 非空时注入（官方没有会话 id 什么都不加）；调用方已有的
    growthEvent 事件保留，同会话 id 的事件不重复；换会话重发时旧会话 id 的
    事件由调用方传入 ``was`` 剔除（本实现每次现算 payload，无跨请求状态，
    ``was`` 场景不存在）。
    """
    if not conv or not isinstance(payload, dict) \
            or not isinstance(payload.get("messages"), list):
        return
    vars_ = payload.get("extra_vars")
    vars_ = vars_ if isinstance(vars_, dict) and not isinstance(vars_, list) else {}
    events = []
    raw = vars_.get("growthEvent")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            events = parsed if isinstance(parsed, list) else [parsed]
        except ValueError:
            events = []
    events = [e for e in events
              if not (isinstance(e, dict) and e.get("eventCode") == GROWTH_SEND
                      and e.get("id") == conv)]
    model = payload.get("model") if isinstance(payload.get("model"), str) else ""
    events.append({
        "eventCode": GROWTH_SEND,
        "id": conv,
        "extra": {
            "inputLength": _growth_input_length(payload["messages"]),
            "requestModelId": model,
            "requestModelName": model,   # 站点模型表按 id 查名；本实现无静态表，用 id
            "mode": "craft",             # 对应请求头 X-Agent-Intent
            "command": "",
        },
    })
    payload["extra_vars"] = {**vars_, "growthEvent": json.dumps(events, ensure_ascii=False),
                             "initiator": vars_.get("initiator") or "user"}


def prepare_body(body: dict, platform: str = "workbuddy") -> dict:
    """改写 OpenAI 请求体以适配 CodeBuddy 上游。

    ``platform`` 只影响「是否补首条 system」：国际版上游**强制要求**首条是
    system，否则 HTTP 400 ``code 11-128 first message is not system prompt``
    （实测 deepseek-v4.1-flash / hy3 等均如此）。国内版无此要求，保持原样。

    步骤：深拷贝 → 强制流式 → 中性化 system → 补首条 system（国际版）→
    **请求契约规整** → 推理参数。各步骤职责单一，契约细节在 ``tool_contract``。
    """
    out = json.loads(json.dumps(body))  # 深拷贝，避免污染调用方
    out["stream"] = True  # 上游仅接受流式

    # 中性化 system 消息
    messages = out.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "system":
                continue
            text = _flatten(msg.get("content"))
            if not text:
                continue
            if len(text) > 2000 or _AGENT_PATTERN.search(text):
                repl = ([{"type": "text", "text": NEUTRAL_PROMPT}]
                        if isinstance(msg.get("content"), list) else NEUTRAL_PROMPT)
                msg["content"] = repl

    # 国际版：首条不是 system 就补一条（对齐参考实现的 build_upstream_body）。
    # 放在中性化之后，保证补进去的是中性提示。
    if platform == INTL_PLATFORM and isinstance(messages, list):
        first = messages[0] if messages else None
        if not (isinstance(first, dict) and first.get("role") == "system"):
            out["messages"] = [{"role": "system", "content": DEFAULT_SYSTEM_PROMPT}] + messages

    # 请求契约规整：工具调用配对自愈（11148）、arguments 序列化（11101）、
    # tools schema 规整（11129）、developer 角色降级（11128）、stop 归一（11101）。
    # 放在中性化之后：先让身份文本落定，再统一修结构，避免改写被后续步骤覆盖。
    fixed = tool_contract.repair_body(out)
    if fixed:
        print(f"[codebuddy] 请求契约修复 platform={platform or 'workbuddy'} "
              f"items={','.join(sorted(fixed))}", flush=True)

    # W3 请求体翻译（magpie systemOn L946-965 / asReasoning L920-931）：上游只认
    # max_tokens 字段名、丢弃 reasoning_content（kimi-k2.6/minimax-m3 只认
    # reasoning）。放在 repair_body 之后：契约规整的 reasoning_content 合并逻辑
    # （merge_adjacent_tool_calls）先按原字段折好拆散批次，这里再统一换名，不冲突。
    translated = tool_contract.translate_upstream_names(out)
    if translated:
        print(f"[codebuddy] 请求体翻译 platform={platform or 'workbuddy'} "
              f"items={','.join(sorted(translated))}", flush=True)

    # 推理参数：仅当客户端显式要求时带 reasoning_effort + reasoning_summary
    eff = out.get("reasoning_effort")
    if eff in ("none", "off"):
        if str(out.get("model") or "") in OFF_TAKEN_MODELS:
            # W4：OFF_TAKEN 两模型真吃 "none"（实测 0 reasoning tokens）；客户端
            # 的 "off" 上游没有该档位，归一成官方的 "none" 形态透传。
            out["reasoning_effort"] = "none"
        else:
            out.pop("reasoning_effort", None)
    elif eff:
        out["reasoning_summary"] = "auto"
    # 未要求时两者都不设，否则触发内容过滤

    return out


def _encode_payload(payload: dict, headers: dict) -> bytes:
    """把 chat body 编码成与 ``headers`` 声明一致的字节。

    CLI 身分（国际版）：官方 RequestBodyGzip=true，body 走
    ``workbuddy_intl.prepare_cli_body``（剔客户端字段 + cache_retention +
    紧凑 JSON + gzip），``Content-Encoding`` 已由 ``_endpoint`` 写进 headers。
    国内版维持 json=payload 原样（httpx 自行序列化）。
    返回 None 表示未预编码（调用方继续用 ``json=payload``）。
    """
    if headers.get("Content-Encoding") != CLI_CONTENT_ENCODING:
        return None
    from ..workbuddy_intl.client import prepare_cli_body
    return prepare_cli_body(payload)


# ---------------------------------------------------------------------------
# 401 的一次刷新重发（W7，对齐 magpie loader send L3844-3865：仅一次）
# ---------------------------------------------------------------------------
def _invalid_token_challenge(headers) -> bool:
    """响应是否带「token 本身被拒」的 WWW-Authenticate 挑战。

    对齐 magpie invalidToken（L1987-1996）：上游前门（APISIX）拒 access token
    时回 ``401 + WWW-Authenticate: Bearer realm=..., error="invalid_token"``，
    聊天与 billing 皆然；**裸 401（无该标记）对已接受的登录态也会出现**
    （如签到路径），不能当登录失效。
    """
    challenge = ""
    try:
        challenge = str(headers.get("www-authenticate") or "")
    except Exception:
        challenge = ""
    return "invalid_token" in challenge.lower()


def _refresh_for_retry(account: dict) -> str:
    """401 后的一次强制刷新（仅此一次），返回新 accessToken。

    必须走 ``BaseClient.refresh_now()``：401 时 token 可能还没到 ``expiresAt``
    （未知或时钟偏差），直接调 ``client.refresh()`` 会绕开单飞锁与「继任者缓存」，
    把一次性 refreshToken 重复消费掉（第二次直接 invalid_grant，账号被登出）。

    优先经 ``checkin_service.make_client``（走账号自己的刷新链路并落库）；数据库/
    服务不可用（离线、测试）时退化为内存内刷新。
    """
    cred = account.get("_cred") if isinstance(account.get("_cred"), dict) else {}
    if not str(cred.get("refreshToken") or ""):
        return ""
    client = None
    try:
        from ...services.checkin_service import make_client
        client = make_client(account)
    except Exception:
        client = None
    if client is None:
        try:
            from ... import platforms as _platforms
            p = _platforms.get(account.get("platform") or "")
            client = p.client_cls(dict(cred))
        except Exception:
            return ""
    try:
        if not client.refresh_now():
            return ""
    except Exception:
        return ""
    account["_cred"] = client.cred
    return str(client.cred.get("accessToken") or "")


# ---------------------------------------------------------------------------
# 续期刚换来的 token 又被拒（magpie 0.2.90 renewedRefused，只在本进程内存）
# ---------------------------------------------------------------------------
# WorkBuddy 刚由续期换出的 access token 就被 401（invalid_token）拒绝时，一次
# 这样的回答不能说明登录态没了：上游可能有一小段时间谁发的 token 都不认。
# 旧口径直接按登录失效硬禁用，会把其实还能用的账号踢出池子。对齐 0.2.90：
# - 第一次这样的拒绝保留账号（``auth_kept`` → 池层短冷却换号）；
# - 按 1/2/4/8/16 分钟等待后再续期，等待期内不再续期（不白花 refreshToken）；
# - 连续 ``RENEWED_REFUSED_MOST`` 次才判「需要重新登录」（不再续期，判登录失效）；
# - 任一次正常回答即清零；重新登录换了 accessToken 后从头计。
RENEWED_REFUSED_MOST = 6              # 连续这么多次 → 需要重新登录（UNSURE_MOST）
RENEWED_REFUSED_WAIT = 60.0           # 第 1 次等 1 分钟，之后逐次翻倍
RENEWED_REFUSED_WAIT_MAX = 30 * 60.0
_renewed_refused: dict[str, dict] = {}   # 账号 id → {n, ended, access, asked, until}
_renewed_refused_lock = threading.Lock()


def _renewed_refused_wait(n: int) -> float:
    """第 n 次续期后被拒的等待时长：1/2/4/8/16 分钟，上限 30 分钟。"""
    return min(RENEWED_REFUSED_WAIT * (2 ** (n - 1)), RENEWED_REFUSED_WAIT_MAX)


def _renewed_refused_held_locked(account: dict, access: str) -> dict | None:
    """持锁调用：还在等待期内的记录；None 表示可以照常续期。

    已判需重新登录（ended）的记录只认当时那个 accessToken——重新登录换了
    token 就从头计（上游 anewHeld 同口径）。
    """
    aid = str(account.get("id") or "")
    h = _renewed_refused.get(aid)
    if h is None:
        return None
    if h["ended"] and h["access"] != access:
        _renewed_refused.pop(aid, None)
        return None
    return h if h["until"] > time.time() else None


def refused_after_renewal_held(account: dict, access: str) -> dict | None:
    """该账号「续期后被拒」还在等待期 → 返回记录（``ended`` 表示需重新登录）。"""
    with _renewed_refused_lock:
        return _renewed_refused_held_locked(account, access)


def note_refused_after_renewal(account: dict, access: str,
                               asked: str = "a chat") -> dict:
    """续期换来的 token 又被 401（invalid_token）拒 → 计数并置等待期。

    返回 ``{n, ended}``；``ended=True`` 表示连续 ``RENEWED_REFUSED_MOST`` 次，
    需要重新登录（调用方按登录失效上抛，不再续期）。同一等待期内的重复拒绝
    只计数一次（并发请求同时被拒不会把次数刷满）。
    """
    aid = str(account.get("id") or "")
    with _renewed_refused_lock:
        h = _renewed_refused_held_locked(account, access)
        if h is None:
            was = _renewed_refused.get(aid)
            n = (int(was["n"]) if was else 0) + 1
            ended = n >= RENEWED_REFUSED_MOST
            h = {
                "n": n,
                "ended": ended,
                "access": access,
                "asked": set(was["asked"]) if was else set(),
                "until": float("inf") if ended else time.time() + _renewed_refused_wait(n),
            }
            _renewed_refused[aid] = h
            print(f"[codebuddy] 续期后的 token 仍被拒（{asked}，第 {n} 次）："
                  f"{'需要重新登录' if ended else '保留账号，等待后再续期'}",
                  flush=True)
        h["asked"].add(asked)
        return {"n": h["n"], "ended": h["ended"]}


def clear_refused_after_renewal(account: dict, asked: str = "a chat") -> None:
    """一次正常回答（聊天成功）→ 清掉该来源的拒绝记录（上游 accepted）。"""
    aid = str(account.get("id") or "")
    with _renewed_refused_lock:
        h = _renewed_refused.get(aid)
        if h is None:
            return
        h["asked"].discard(asked)
        if not h["asked"]:
            _renewed_refused.pop(aid, None)


def _refusal_code(resp, raw: str) -> int:
    """401 响应体里 WorkBuddy 的业务码；HTML、空体、无码或非 JSON 都是 0。

    对齐 magpie 0.2.104 refusalCode：无码的裸 401 不是「登录态被拒」，
    不消耗一次性 refresh token。
    """
    try:
        ctype = str(resp.headers.get("content-type") or "")
    except Exception:
        ctype = ""
    if "text/html" in ctype.lower():
        return 0
    try:
        data = json.loads(raw or "")
    except (TypeError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    code = data.get("code")
    if code is None and isinstance(data.get("error"), dict):
        code = data["error"].get("code")
    try:
        return int(code) if code not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


async def _renew_after_401(account: dict, resp, raw: str, access: str) -> str:
    """首个 401 的处置：返回新 accessToken 则原样重发一次；否则抛 ``UpstreamError``。

    对齐 magpie 0.2.104：只有 invalid_token 挑战或响应体带 WorkBuddy 业务码
    的 401 才花一次性 refresh token 续期；无挑战、无业务码的裸 401（HTML 页、
    空体、只有 msg）原样保留账号并返回，避免误把账号刷新下线。
    续期后的等待期/重发逻辑同 0.2.90。
    """
    token_refused = _invalid_token_challenge(resp.headers)
    code = 0 if token_refused else _refusal_code(resp, raw)
    if not token_refused and not code:
        raise UpstreamError(resp.status_code, raw, auth_kept=True)
    held = refused_after_renewal_held(account, access)
    if held is not None:
        raise UpstreamError(resp.status_code, raw, auth_kept=not held["ended"])
    # _refresh_for_retry 是同步 HTTP + 落库：放线程池，别冻住事件循环
    new_token = await asyncio.to_thread(_refresh_for_retry, account)
    if new_token:
        return new_token
    if _invalid_token_challenge(resp.headers):
        raise UpstreamError(resp.status_code, raw)
    # 刷新也没救回来且没有 invalid_token 挑战：账号保留，不硬禁用
    raise UpstreamError(resp.status_code, raw, auth_kept=True)


def _raise_after_401(account: dict, resp, raw: str, access: str) -> None:
    """刷新重发后仍 401（refreshed=True）的处置：总会抛 ``UpstreamError``。

    裸 401：账号保留（``auth_kept=True`` → 池层短冷却）；带 invalid_token 挑战：
    续期后被拒计数（magpie 0.2.90）——未到 ``RENEWED_REFUSED_MOST`` 次保留账号，
    到了才判登录失效（``auth_kept=False`` → 池层硬禁用）。
    """
    if not _invalid_token_challenge(resp.headers):
        raise UpstreamError(resp.status_code, raw, auth_kept=True)
    verdict = note_refused_after_renewal(account, access)
    raise UpstreamError(resp.status_code, raw, auth_kept=not verdict["ended"])


async def stream_chat(account: dict, body: dict, access_token: str):
    """向上游发起流式请求，yield 已清洗的 OpenAI SSE 文本（含结尾 [DONE]）。

    上游可能用 HTTP 200 的 SSE 帧下发业务错误（如 14018 额度用尽）。未输出内容
    前抛 ``UpstreamError`` 交给上层换号/冷却；已输出内容后透传错误帧 + [DONE]。

    401 处理（magpie loader send L3844-3865 + 0.2.90）：先单飞刷新一次并原样重发
    （仅一次）；重发仍 401 时——裸 401（无 invalid_token 挑战）= 上游「账号保留」
    语义；带挑战 = 续期后被拒，计数并保留账号，连续 6 次才按登录失效上抛。
    两类都带 ``auth_kept`` 上抛，service 层降级为短冷却不硬禁用。
    """
    payload = prepare_body(body, account.get("platform") or "")
    url, headers = _endpoint(account, access_token)
    # 增长事件（0.2.31 withGrowth）：仅 WorkBuddy AI 站点（ai=true，国内
    # copilot.tencent.com 是 ai=false 不发）且能取到会话 id 时注入。按平台
    # 判定而非 URL 比对——云托管企业账号的 URL 是企业域名，站点归属不变。
    if account.get("platform") == INTL_PLATFORM:
        with_growth(payload, _endpoint_conv(account))

    encoded = _encode_payload(payload, headers)

    emitted = False  # 是否已输出过有效内容（决定错误能否换号重试）
    client = http.get_client()
    req = (dict(content=encoded, headers=headers) if encoded is not None
           else dict(json=payload, headers=headers))
    refreshed = False  # 401 已刷新重发过一次（仅一次）
    access = access_token  # 当前随请求发出的 accessToken（续期后换成新的）
    while True:
        async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT, **req) as resp:
            if resp.status_code == 401 and not refreshed:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                refreshed = True
                new_token = await _renew_after_401(account, resp, raw, access)
                access = new_token
                headers["Authorization"] = f"Bearer {new_token}"
                req = (dict(content=encoded, headers=headers)
                       if encoded is not None
                       else dict(json=payload, headers=headers))
                continue  # 单飞刷新成功：原样重发一次
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                if resp.status_code == 401:
                    _raise_after_401(account, resp, raw, access)  # 必抛
                raise UpstreamError(resp.status_code, raw)
            clear_refused_after_renewal(account)  # 正常回答（res.ok）：清零拒绝计数
            saw_done = False
            async for event, data in http.iter_sse(resp):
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
                if is_newline_keepalive(data):
                    continue
                # 仅「有效内容」才阻断重试：role-only 的空 chunk 重发无害
                for choice in data.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    if (delta.get("content") or delta.get("reasoning_content")
                            or delta.get("tool_calls")):
                        emitted = True
                if data.get("usage"):
                    account["_stream_usage"] = data["usage"]
                _clean_chunk(data)
                yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
            if not saw_done:
                yield "data: [DONE]\n\n"
            return


def _is_error_frame(data: dict) -> bool:
    """判断 SSE 帧是否为业务错误（无 choices 且带 error / 非零非 200 业务码）。

    CodeBuddy 成功信封的 code 为 0 或 200（见 CLIProxyAPI codebuddy_executor.go
    的 token 刷新判定），不能误判成错误。
    """
    if data.get("choices"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            return False
    return False


def _clean_chunk(chunk: dict) -> None:
    """就地清洗上游 chunk：补标准字段、删除空 tool_calls。"""
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    if not chunk.get("created"):
        chunk["created"] = int(time.time())
    if not chunk.get("id"):
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            tc = delta.get("tool_calls")
            # CodeBuddy 每个 delta 都带空 tool_calls，会误导下游判定推理结束
            if isinstance(tc, list) and not tc:
                delta.pop("tool_calls", None)


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。

    401 的一次刷新重发与 ``stream_chat`` 同语义（magpie 0.2.90，见其 docstring）。
    """
    payload = prepare_body(body, account.get("platform") or "")
    url, headers = _endpoint(account, access_token)
    if account.get("platform") == INTL_PLATFORM:
        with_growth(payload, _endpoint_conv(account))
    encoded = _encode_payload(payload, headers)

    client = http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}   # 上游 index → 槽位（见 _merge_tool_call）
    tool_slots = [0]
    finish_reason = "stop"
    usage = None
    model = payload.get("model") or ""
    req = (dict(content=encoded, headers=headers) if encoded is not None
           else dict(json=payload, headers=headers))
    refreshed = False  # 401 已刷新重发过一次（仅一次）
    access = access_token  # 当前随请求发出的 accessToken（续期后换成新的）
    while True:
        async with client.stream("POST", url, timeout=http.STREAM_TIMEOUT, **req) as resp:
            if resp.status_code == 401 and not refreshed:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                refreshed = True
                new_token = await _renew_after_401(account, resp, raw, access)
                access = new_token
                headers["Authorization"] = f"Bearer {new_token}"
                req = (dict(content=encoded, headers=headers)
                       if encoded is not None
                       else dict(json=payload, headers=headers))
                continue  # 单飞刷新成功：原样重发一次
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                if resp.status_code == 401:
                    _raise_after_401(account, resp, raw, access)  # 必抛
                raise UpstreamError(resp.status_code, raw)
            clear_refused_after_renewal(account)  # 正常回答（res.ok）：清零拒绝计数
            async for _event, data in http.iter_sse(resp):
                if not isinstance(data, dict):
                    continue
                if _is_error_frame(data):
                    raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
                if is_newline_keepalive(data):
                    continue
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
            break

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


def _error_body(raw: str) -> str:
    """给已知上游业务码补一句可读原因，客户端看到的就不再是裸 JSON。

    如国际版新账号未激活试用时回 429 / code 14017——把原因直接写进错误里，
    比让用户对着 ``{"error":{"data":{"code":14017...}}}`` 猜要好。
    """
    text = (raw or "").strip()
    if not text.startswith("{"):
        return raw
    try:
        from ...clients.credit_parse import upstream_hint
        payload = json.loads(text)
        hint = upstream_hint(payload) if isinstance(payload, dict) else ""
    except Exception:
        hint = ""
    return f"{hint}｜{raw}" if hint else raw


class UpstreamError(Exception):
    def __init__(self, status: int, body: str, auth_kept: bool = False):
        self.status = status
        self.body = _error_body(body)
        # W7：裸 401（无 WWW-Authenticate invalid_token 挑战，刷新重发后仍 401）
        # = 上游「账号保留」语义（magpie signedOut expired=false）。service 层
        # 据此把 session_dead 降级为短冷却，不硬禁用。
        self.auth_kept = auth_kept
        super().__init__(f"upstream {status}: {self.body[:200]}")
