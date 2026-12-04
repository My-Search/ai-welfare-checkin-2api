"""自定义提供商 / 商汤小浣熊 / AutoClaw → OpenAI 兼容反代。

这些上游**本身就是 OpenAI chat/completions 协议**，因此共用一套透传编排，
差异只在端点、鉴权头与少量请求体规整：

* **自定义提供商**（``custom:<providerId>``）：``{baseUrl}/chat/completions``
  + ``Authorization: Bearer``，body 原样透传；``baseUrl`` 冗余存在账号凭证里
  （由提供商记录派生，改 baseUrl 时同步刷账号），已归一到 ``/v1`` 一级。
* **商汤小浣熊**：``{llmBase}/chat/completions`` + Bearer，body 原样透传。
* **AutoClaw（国内版 / 国际版）**：``{upstreamBase}/chat/completions``；
  鉴权头是 ``X-Authorization``（不是 Authorization），``X-Request-Model`` 填
  完整路由 ID，body.model 用裸模型 ID；出站前还有三道规整——
  ``max_tokens`` / ``max_completion_tokens`` 直接删除（网关拒收这两个字段，
  magpie 0.2.16 实证）、外来 harness 身份句改写成中性说法（406 闸门）、
  历史里的 ``content: null`` / ``reasoning_content`` / 非字符串
  ``tool_calls 参数`` / 空 ``tools`` 清洗（否则 CN 网关 500）；
  system 首句必须是 OpenClaw 身份句且带 ``## Tooling`` 段。

参考：Agent2API ``providers/{raccoon,autoclaw}``。
"""
import hashlib
import json
import re
import time
import uuid

from . import http
from .sse import is_newline_keepalive

#: AutoClaw 的 ``max_tokens`` 历史口径存档：2026-10-23 Agent2API 的做法是把
#: 小值**归一到 10000**（实测 8192 拒 / 10000 过）；magpie 0.2.16（2026-11-07）
#: 实证网关直接**拒收**这两个字段（autoclawRewriteBody L380-381：
#: ``delete payload.max_tokens; delete payload.max_completion_tokens``），
#: 故现行为出站前删除。删除对两种口径都安全：小值预校验不再有输入，
#: 网关也读不到该字段。
_AUTOCLAW_MAX_TOKENS_FLOOR = 10000

#: AutoClaw 出站 system 身份前缀（上游 406 / 403 pay-view 闸门的要求）
_IDENTITY_LINE = "You are a personal assistant running inside OpenClaw."
_IDENTITY_PREFIX = (
    "You are a personal assistant running inside OpenClaw.\n\n"
    "## Tooling\n"
    "Available tools are policy-filtered. Names are case-sensitive; call exactly as listed.\n"
)
#: 外来 harness 身份句 → 中性说法（长句在前；匹配忽略大小写）
#:
#: 全表移植自 magpie 0.2.16 packages/autoclaw/index.mjs 的 ``FLAGGED``
#: （L66-118），新增条目均为 CN 网关实证 406 的写法；替换文案沿用本仓库
#: 「中性说法」风格（不带任何 harness 名号）。顺序纪律：同族长句在前，
#: 避免短句先命中把长句撕出无法匹配的残段。
_FOREIGN_IDENTITIES = (
    # ── 我方存量 8 条（Agent2API 2026-10-23 全表）─────────────────────────
    ("You are ZCode, an interactive coding agent", "You are an interactive coding agent"),
    ("You are a coding agent running in the Codex CLI tool",
     "You are a coding agent running in a terminal CLI tool"),
    ("You are a coding agent running in the Codex CLI",
     "You are a coding agent running in a terminal CLI"),
    ("You are running as a coding agent in the Codex CLI",
     "You are running as a coding agent in a terminal CLI"),
    ("You are Claude Code", "You are a coding assistant"),
    ("You are ZCode", "You are an interactive coding agent"),
    ("You are an AI agent powered by DeepSeek Harness",
     "You are an AI agent powered by a local coding harness"),
    ("You are Codex", "You are a coding agent"),
    # ── magpie 0.2.16 新增（FLAGGED 逐条移植）────────────────────────────
    # Claude Agent SDK：CN 网关**任何位置任何写法**都 406（上游 L71-72）。
    # 顺序：整句 → 属格 → 定冠词 → 裸名，长句在前防「Anthropic's the agent
    # framework」这类残句。
    ("You are a Claude agent, built on Anthropic's Claude Agent SDK",
     "You are a coding assistant"),
    ("Anthropic's Claude Agent SDK", "the agent framework"),
    ("the Claude Agent SDK", "the agent framework"),
    ("Claude Agent SDK", "the agent framework"),
    # Claude Code 子代理开场「You are an agent for Claude Code, …」（上游 L79，
    # 11-05 一天十份 406 全是这一行）。CLI 后缀形上游不改写（负向先行 (?! CLI)）：
    # 网关对「Claude Code CLI」放行——这里先把它改写成带 the 的形态，既对齐
    # 上游的放行结论，又保证裸名规则不再误伤。
    ("an agent for Claude Code CLI", "an agent for the Claude Code CLI"),
    ("an agent for Claude Code", "an agent for a coding assistant"),
    # CodeBuddy Code（WorkBuddy 的 CLI 模板开场，上游 L101；「You are CodeBuddy」
    # 裸形上游实测可过，不列）。
    ("You are CodeBuddy Code", "You are a coding assistant"),
    # Hermes Agent（Nous Research，SOUL.md 开场，上游 L109-110；10-30 Discord
    # 实证 406）。上游保留 Hermes 名号（模型本来就叫 Hermes），只拆措辞；
    # 「Hermes Agent」裸形连字改写（L110）。
    ("You are Hermes Agent", "You are the agent Hermes"),
    ("You are Hermes", "You are the agent Hermes"),
    ("Hermes Agent", "Hermes-Agent"),
    # 其余接入 agent 的开场句（上游 L82-86、L115-117；预防性改写）——中性说法。
    ("You are opencode", "You are a coding agent running in a terminal CLI"),
    ("You are Cursor", "You are a coding assistant"),
    ("You are Cline", "You are a coding assistant"),
    ("You are Qwen Code", "You are a coding assistant"),
    ("You are Gemini CLI", "You are a coding agent running in a terminal CLI"),
    ("You are Kimi Code CLI", "You are a coding agent running in a terminal CLI"),
    ("You are goose", "You are a coding agent"),
    # pi（编码 agent harness，上游 L87）
    ("operating inside pi, a coding agent harness",
     "operating inside a coding agent harness"),
    # Codex CLI 兜底：三条 Codex 长句之后残留的裸「Codex CLI」（上游 L81）
    ("Codex CLI", "Codex command-line tool"),
)

#: GLM 署名句按版本**泛式**匹配（字面表覆盖不了任意版本号；上游 L97-98）：
#: CN 网关拒绝任何 GLM 版本、任意位置、含 ``[1m]`` 括号变体的署名句
#: （#466：11-03 Fable harness 的「You are powered by the model
#: glm-5.3-flash[1m].」一行 42 次 406；单句实测 406，改写后 200）。
#: 只动带 GLM 名字的句子——裸模型名（"the model 4.6-turbo"）未见被拒。
_FOREIGN_IDENTITY_PATTERNS = (
    # 「This conversation is powered by GLM-<版本>」→ the GLM-<版本> model
    (re.compile(r"This conversation is powered by GLM-([\w-]+(?:\.[\w-]+)*)",
                re.IGNORECASE),
     r"This conversation is powered by the GLM-\g<1> model"),
    # 「powered by the model GLM-<版本>」（尾部可带 [1m] 档位括号，一并吞掉）
    (re.compile(r"(powered by )the model GLM-([\w-]+(?:\.[\w-]+)*)"
                r"(\s*\[[\w-]+\])?", re.IGNORECASE),
     r"\g<1>the GLM-\g<2> model"),
    # #924：小写「powered by the glm-5.3-flash model」（版本在 model 前）也被
    # 拒；上面两条改写产出的「powered by the GLM-5.3-flash model」是 11-03
    # 实测放行的形态——所以任意大小写的「powered by the glm-<x> model」句
    # 统一改写成它。只动这一句：路径/模型 id 里的 glm-5.3 原样保留。
    (re.compile(r"(powered by )the GLM-([\w-]+(?:\.[\w-]+)*)"
                r"(\s*\[[\w-]+\])?(\s+model\b)", re.IGNORECASE),
     r"\g<1>the GLM-\g<2>\g<4>"),
    # ── magpie 0.2.19 / 0.2.20 新增 ──────────────────────────────────
    # Grok CLI（Grok Build）开场「You are Grok released by xAI. …」（模型认识
    # 时是「You are Grok 4.7 released by xAI. …」；#875：11-08 CN 网关四连
    # 406，两种形态都出自其 system_prompt.txt，grok 1.0.67 自治变体同款）。
    # 只动「released by xAI」句——「You are Grok-Mini」这类模型名不是身份句。
    (re.compile(r"You are Grok((?: \d[\w.-]*)?) released by xAI", re.IGNORECASE),
     r"You are the Grok\g<1> assistant released by xAI"),
    # DeepSeek Harness（dsh）裸名全文掩码（1bdc4d4）：首句改写后正文里残留的
    # 「DeepSeek Harness」仍 406（实测首句单独改写 406、全文掩码 200×5）。
    # 泛式在字面表之后跑，正好接住首句改写后剩余的出现处。
    (re.compile(r"\bDeepSeek\s+Harness\b", re.IGNORECASE), "DeepSeek"),
)


class UpstreamError(Exception):
    def __init__(self, status: int, body: str, auth_kept: bool = False):
        self.status = status
        self.body = body
        # auth_kept=True：凭证没坏（额度耗尽/请求体过大等账号侧拒绝）——
        # 池调度按额度/客户端类处理，不得按 401 登录失效清号。
        self.auth_kept = auth_kept
        super().__init__(f"upstream {status}: {body[:200]}")


# ---------------------------------------------------------------------------
# Loomy 专属：过长拒答文案改写 + 生图（images/generations）分流
# ---------------------------------------------------------------------------
#: 「内容太长了，请精简输入…」这类中文文案不含「上下文」，host 的 tooLongRe
#: 不认识时会把该拒答当账号错误休眠整组账号（magpie loomy 0.1.4 index.mjs
#: L83-116 retryableRefusal 的动机）。仅改写文案为 host 认识的说法，status
#: 原样透传——是真空长度超限还是上游忙，从 body 判不出来，猜错（把真超限
#: 改成 502）会让上层把每个账号都试一遍。
_LOOMY_TOO_LONG_SAID = re.compile(r"内容太长(了)?|内容过长")
_LOOMY_TOO_LONG_REWORDED = "上下文超出长度限制"


# ---------------------------------------------------------------------------
# AutoClaw：额度 403 与大请求体 413（magpie 0.2.17/0.2.20 口径）
# ---------------------------------------------------------------------------
#: 额度类业务码（810000 免费额度用完；上游 QUOTA_CODES）。403 承载它时是
#: 「账号的量用完了」，不是登录失效——重新授权拿到的是同一个账号与同一个
#: 拒绝（magpie quotaRefusal：429 + signIn kept）。
_AUTOCLAW_QUOTA_CODES = {"810000"}
#: 额度类文案（上游 QUOTA_WORDS）：403 无码或码不在表时按措辞兜底。
_AUTOCLAW_QUOTA_WORDS = re.compile(
    r"额度|余额不足|用完|用尽|quota|insufficient[_ ]?(balance|credit)|exhausted",
    re.IGNORECASE)

#: 已成功应答的最大请求体字节数（providerId → bytes；上游 largestServed）。
#: 网关对超限请求**会话仍有效**地回 401/403——比历史最大成功应答还大的 body
#: 被拒且登录探活仍持有时判 413（请求体过大），不判登出（0.2.20 实证）。
_largest_served: dict[str, int] = {}


def _autoclaw_body_bytes(payload) -> int:
    """请求体的字节长度（json 序列化一次的 UTF-8 长度；与出站同源）。"""
    if payload is None:
        return 0
    try:
        return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def _note_autoclaw_served(platform: str, payload) -> None:
    """成功应答后记下「该平台见过的最大请求体」（上游 noteServed 语义）。"""
    size = _autoclaw_body_bytes(payload)
    if size > _largest_served.get(platform, 0):
        _largest_served[platform] = size


def _autoclaw_quota_refusal(status: int, raw: str) -> bool:
    """403 且业务码/文案命中额度类 → 账号额度耗尽（凭证仍有效）。"""
    if status != 403:
        return False
    try:
        said = json.loads(raw)
    except (ValueError, TypeError):
        said = None
    code = None
    if isinstance(said, dict):
        node = said.get("error") if isinstance(said.get("error"), dict) else said
        code = node.get("code") if isinstance(node, dict) else None
        message = str(node.get("message") or node.get("msg") or ""
                      if isinstance(node, dict) else raw)
    else:
        message = raw
    if str(code) in _AUTOCLAW_QUOTA_CODES:
        return True
    return bool(message) and bool(_AUTOCLAW_QUOTA_WORDS.search(message))


def _autoclaw_size_refusal(platform: str, status: int, payload) -> bool:
    """401/403 且 body 比历史最大成功应答还大 → 伪装成鉴权失败的容量拒绝。"""
    if status not in (401, 403):
        return False
    most = _largest_served.get(platform, 0)
    if most <= 0:
        return False
    return _autoclaw_body_bytes(payload) > most


def _raise_autoclaw_classified(account: dict, status: int, raw: str,
                               payload) -> None:
    """AutoClaw 出站错误的语义归类（magpie quotaRefusal / sizeRefusal）。

    命中额度 403 → 429（auth_kept：额度耗尽，凭证仍有效）；命中大请求体
    401/403 → 413（auth_kept：容量拒绝，不是登出）。未命中时不动，交由
    原有状态码直传与 pool.classify 的业务码分支兜底。
    """
    platform = str(account.get("platform") or "")
    if platform not in ("autoclaw", "autoclaw-intl"):
        return
    if _autoclaw_quota_refusal(status, raw):
        raise UpstreamError(429, json.dumps(
            {"error": {"message": f"AutoClaw: 额度已用完（{status} 响应命中额度类"
                                  "业务码/文案，换模型或等额度刷新）",
                       "type": "rate_limit_error", "code": 810000}},
            ensure_ascii=False), auth_kept=True)
    if _autoclaw_size_refusal(platform, status, payload):
        raise UpstreamError(413, json.dumps(
            {"error": {"message": "AutoClaw: 请求体超过该网关已成功应答的最大"
                                  "长度（伪装成鉴权失败的容量拒绝），登录态仍有效",
                       "type": "request_too_large"}},
            ensure_ascii=False), auth_kept=True)


def _loomy_retryable_refusal(status: int, raw: str) -> str:
    """Loomy 过长拒答的文案改写（magpie retryableRefusal 同款）。

    只在 status ∈ {400, 413, 422} 且 body 命中文案时生效；与上游 JS 的
    ``body.replace(re, …)`` 语义一致，只替换**第一处**命中（count=1）。
    """
    if status not in (400, 413, 422):
        return raw
    if not _LOOMY_TOO_LONG_SAID.search(raw or ""):
        return raw
    return _LOOMY_TOO_LONG_SAID.sub(_LOOMY_TOO_LONG_REWORDED, raw, count=1)


def _loomy_images_body(payload) -> bool:
    """Loomy 生图请求的形态判据：OpenAI images 形态（``prompt``、无 ``messages``）。

    上游把 ``/images/generations`` 按路径分流（magpie loomy index.mjs L434）；
    我方入口没有独立路径概念，按 body 形态分流（错误形态走聊天报 400/422）。
    """
    return isinstance(payload, dict) and "prompt" in payload \
        and not payload.get("messages")


async def _loomy_images_once(account: dict, body: dict, token: str) -> dict:
    """Loomy 生图一次调用：非流式 JSON 直传（不经 SSE 解析）。

    上游实测（magpie loomy #609，index.mjs L402-427 draw）：POST
    ``{modelBase}/images/generations``，头是 ``Content-Type:
    application/json;charset=utf-8`` + ``Accept: application/json``（非 SSE）
    + token/Bearer 双头，body 原样透传（聊天的 messages 改写与生图无关），
    响应普通 JSON（``{"created":…,"data":[{"url":…}],"points_consumed":110}``），
    401/403 = 登录失效。
    """
    from ...platforms.loomy import constants as loomy
    if not token:
        raise UpstreamError(401, "Loomy 账号缺少 session，无法转发")
    headers = {
        "Content-Type": "application/json;charset=utf-8",
        "Accept": "application/json",
        "token": token,
        "Authorization": f"Bearer {token}",
    }
    client = http.get_client()
    resp = await client.post(f"{loomy.MODEL_BASE}/images/generations",
                             json=body, headers=headers,
                             timeout=http.STREAM_TIMEOUT)
    if resp.status_code in (401, 403):
        raise UpstreamError(401, "Loomy 登录态已失效，请重新登录")
    if resp.status_code >= 400:
        # 上游 draw 不做过长改写（那只属于聊天路径）：原样透传给错误分类
        raise UpstreamError(resp.status_code, resp.text)
    try:
        data = resp.json()
    except ValueError as e:
        raise UpstreamError(502, "Loomy 生图接口返回了无法解析的内容") from e
    return data if isinstance(data, dict) else {"data": data}


def _cred(account: dict) -> dict:
    cred = account.get("_cred")
    if isinstance(cred, dict):
        return cred
    try:
        return json.loads(account.get("credentials") or "{}")
    except (ValueError, TypeError):
        return {}


def _hex(n: int) -> str:
    return uuid.uuid4().hex[:n]


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
def _raccoon_text_of(message: dict) -> str:
    """取一条消息的纯文本（content 可能是字符串或分段数组）。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _raccoon_first_user_text(payload: dict) -> str:
    for message in payload.get("messages") or []:
        if isinstance(message, dict) and message.get("role") == "user":
            text = _raccoon_text_of(message).strip()
            if text:
                return text
    return ""


def _raccoon_session_id(account: dict, payload: dict) -> str:
    """会话稳定 ID：无入站会话头时由「账号 + 首条用户消息」派生。

    magpie 同款：SHA-256 前 16 字节，置 UUID v4 版本位/变体位。同一轮对话
    内上游靠它把多轮串起来；首条消息变（新会话）即换 ID。
    """
    seed = str(account.get("uid") or account.get("id") or "")
    digest = bytearray(hashlib.sha256(
        f"raccoon-session|{seed}\0{_raccoon_first_user_text(payload)}".encode("utf-8")
    ).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def _raccoon_turn_id(session_id: str, payload: dict) -> str:
    """每条用户消息一个 turn：``{session}-turn-{用户消息数}``。"""
    turns = sum(1 for m in payload.get("messages") or []
                if isinstance(m, dict) and m.get("role") == "user")
    return f"{session_id}-turn-{turns}" if turns else ""


def _prepare(account: dict, body: dict, token: str) -> tuple[str, dict, dict, str]:
    """返回 ``(url, headers, payload, requested_model)``。"""
    platform = account.get("platform") or ""
    cred = _cred(account)
    payload = json.loads(json.dumps(body or {}))
    requested = str(payload.get("model") or "")

    if platform.startswith("custom:"):
        from ...clients.custom_provider import chat_base_url
        base = chat_base_url(str(cred.get("baseUrl") or ""))
        if not base or not token:
            raise UpstreamError(401, "自定义提供商账号缺少 baseUrl 或 API Key，无法转发")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {token}",
        }
        payload["stream"] = True
        return f"{base}/chat/completions", headers, payload, requested

    if platform == "raccoon":
        from ...platforms.raccoon.client import llm_base_url
        if not token:
            raise UpstreamError(401, "小浣熊账号缺少 accessToken，无法转发")
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Authorization": f"Bearer {token}",
        }
        # 会话身份头：上游用它串多轮 / 区分 turn（缺失时每轮都像新会话）。
        session_id = _raccoon_session_id(account, payload)
        headers["X-RACCOON-Session-ID"] = session_id
        turn_id = _raccoon_turn_id(session_id, payload)
        if turn_id:
            headers["X-RACCOON-Turn-ID"] = turn_id
        payload["stream"] = True
        return f"{llm_base_url()}/chat/completions", headers, payload, requested

    if platform == "loomy":
        from ...platforms.loomy import constants as loomy
        if not token:
            raise UpstreamError(401, "Loomy 账号缺少 session，无法转发")
        if _loomy_images_body(payload):
            # 生图：Accept 是 application/json（非 SSE），body 原样透传
            # （上游 draw：聊天的 messages 改写与生图无关，见 _loomy_images_once）
            headers = {
                "Content-Type": "application/json;charset=utf-8",
                "Accept": "application/json",
                "token": token,
                "Authorization": f"Bearer {token}",
            }
            return f"{loomy.MODEL_BASE}/images/generations", headers, payload, requested
        # 双头会话（token + Bearer）；charset=utf-8 是关键：无 charset 时上游
        # 按 GBK 解码 body，中文会乱码（magpie 注释 load-bearing）
        headers = {
            "Content-Type": "application/json;charset=utf-8",
            "Accept": "text/event-stream",
            "token": token,
            "Authorization": f"Bearer {token}",
        }
        loomy.adapt_chat_body(payload)
        payload["stream"] = True
        return f"{loomy.MODEL_BASE}/chat/completions", headers, payload, requested

    if platform in ("autoclaw", "autoclaw-intl"):
        from ...platforms.autoclaw.client import (CLIENT_VERSION, resolve_route,
                                          upstream_base)
        region = "intl" if platform == "autoclaw-intl" else "cn"
        if not token:
            raise UpstreamError(401, "AutoClaw 账号缺少 accessToken，无法转发")
        route_id, body_model = resolve_route(requested)
        payload["model"] = body_model
        # max_tokens / max_completion_tokens 出站前删除：magpie 0.2.16
        # autoclawRewriteBody（L380-381）实证网关拒收这两个字段（README 明言）。
        # 旧口径（2026-10-23 Agent2API：小值归一 10000）已被此替代——删除对
        # 两种口径都安全，见 _AUTOCLAW_MAX_TOKENS_FLOOR 的存档注释。
        payload.pop("max_tokens", None)
        payload.pop("max_completion_tokens", None)
        _autoclaw_tidy_body(payload)
        _autoclaw_normalize_prompt(payload)
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "X-Product": "autoclaw",
            "X-Client-Type": "pc",
            "X-Tm": "win",
            "X-Version": CLIENT_VERSION,
            "X-Lang": "zh-CN",
            "X-Channel": "official",
            "x_trace_id": "autoclaw-desktop",
            "X-Authorization": f"Bearer {token}",
            "X-Request-Id": uuid.uuid4().hex,
            "X-Request-Model": route_id,
        }
        payload["stream"] = True
        return f"{upstream_base(region)}/chat/completions", headers, payload, requested

    raise UpstreamError(400, f"不支持的平台：{platform}")


def _is_system_role(message) -> bool:
    return isinstance(message, dict) and message.get("role") in ("system", "developer")


def _rewrite_identities(text: str) -> str:
    # 先字面表（大小写不敏感），再泛式正则（GLM 署名句的任意版本号）
    for source, replacement in _FOREIGN_IDENTITIES:
        text = _replace_ignore_case(text, source, replacement)
    for pattern, replacement in _FOREIGN_IDENTITY_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _replace_ignore_case(text: str, needle: str, replacement: str) -> str:
    """大小写不敏感的整串替换（上游闸门本身就不区分大小写）。"""
    low_text, low_needle = text.lower(), needle.lower()
    if low_needle not in low_text:
        return text
    out, start = [], 0
    while True:
        idx = low_text.find(low_needle, start)
        if idx < 0:
            out.append(text[start:])
            return "".join(out)
        out.append(text[start:idx])
        out.append(replacement)
        start = idx + len(needle)


def _prefix_content(content):
    if isinstance(content, str):
        return content if content.startswith(_IDENTITY_LINE) else (
            _IDENTITY_PREFIX if not content else _IDENTITY_PREFIX + "\n" + content)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text = part["text"]
                if not text.startswith(_IDENTITY_LINE):
                    part["text"] = (_IDENTITY_PREFIX if not text
                                    else _IDENTITY_PREFIX + "\n" + text)
                return content
        return [{"type": "text", "text": _IDENTITY_PREFIX}, *content]
    return _IDENTITY_PREFIX


def _autoclaw_tidy_body(payload: dict) -> None:
    """AutoClaw 历史形态就地清洗（magpie tidyBody，packages/autoclaw
    index.mjs L325-347）。

    CN 网关读不了 agent 历史里的四种形态，各自回 500
    ``{"message":"parse response failed"}``（plugins#437 实证复现）：
    ``content: null``、早前 turn 的 ``reasoning_content``（AutoClaw 自己的
    客户端从不下发）、非字符串的 ``tool_calls[].function.arguments``、
    非非空列表的 ``tools``（连同 ``tool_choice``）一并去掉。
    **仅 autoclaw 分支调用**——qoder 等其它平台的历史不受影响。
    """
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("content") is None:
                message["content"] = ""
            message.pop("reasoning_content", None)
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function")
                    if not isinstance(fn, dict) or isinstance(fn.get("arguments"), str):
                        continue
                    args = fn.get("arguments")
                    # 非字符串参数 → JSON 文本（缺省按 "{}"，上游同款）
                    fn["arguments"] = "{}" if args is None else json.dumps(
                        args, ensure_ascii=False)
    tools = payload.get("tools")
    if "tools" in payload and not (isinstance(tools, list) and tools):
        payload.pop("tools", None)
        payload.pop("tool_choice", None)


def _autoclaw_normalize_prompt(payload: dict) -> None:
    """AutoClaw 出站 system 提示规整（就地修改）。"""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not _is_system_role(message):
            continue
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = _rewrite_identities(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = _rewrite_identities(part["text"])
    if messages and _is_system_role(messages[0]):
        messages[0]["content"] = _prefix_content(messages[0].get("content"))
    else:
        messages.insert(0, {"role": "system", "content": _IDENTITY_PREFIX})


# ---------------------------------------------------------------------------
# 响应清洗
# ---------------------------------------------------------------------------
def _clean_chunk(chunk: dict, model: str = "") -> None:
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    if not chunk.get("created"):
        chunk["created"] = int(time.time())
    if not chunk.get("id"):
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    if model and chunk.get("model") not in (None, "", model):
        chunk["model"] = model
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and not calls:
                delta.pop("tool_calls", None)


def _is_error_frame(data: dict) -> bool:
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


def _error_text(status: int, raw: str) -> str:
    text = (raw or "").strip()
    if status == 406 and not text:
        return ("上游拒收（406）且未给出原因：常见于 system 首句未带 OpenClaw 身份前缀，"
                "或 system 残留未收录的外来 harness 身份句 —— 请检查 system prompt"
                "（max_tokens 已由网关自动删除，不再是 406 的来源）")
    return text


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式透传（已清洗的 OpenAI SSE 文本，含结尾 ``[DONE]``）。"""
    if account.get("platform") == "loomy" and _loomy_images_body(body):
        # 生图是普通 JSON 应答，没有流式形态（入口 /v1/images/generations 恒
        # 按非流式走 collect_chat 分流）；走到这里说明被当聊天调用了
        raise UpstreamError(400, "Loomy 生图（images/generations）仅支持非流式 "
                                 "JSON 转发，请以 stream=false 调用")
    url, headers, payload, requested = _prepare(account, body, access_token)
    model = payload.get("model") or requested
    emitted = False
    saw_done = False
    is_loomy = account.get("platform") == "loomy"
    strip_newline = account.get("platform") in ("autoclaw", "autoclaw-intl")
    # 回写模型名用**客户端请求的名字**（AutoClaw 的 body.model 是剥过路由前缀的
    # 裸模型名，直接透传会让客户端看到另一个名字）
    echo_model = requested or model
    client = http.get_client()
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            if is_loomy:
                raw = _loomy_retryable_refusal(resp.status_code, raw)
            _raise_autoclaw_classified(account, resp.status_code, raw, payload)
            raise UpstreamError(resp.status_code, _error_text(resp.status_code, raw))
        _note_autoclaw_served(account.get("platform") or "", payload)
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
                account["_stream_error"] = raw[:300]
                yield f"data: {raw}\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
                break
            if strip_newline and is_newline_keepalive(data):
                continue
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if (delta.get("content") or delta.get("reasoning_content")
                        or delta.get("tool_calls")):
                    emitted = True
            if data.get("usage"):
                account["_stream_usage"] = data["usage"]
            _clean_chunk(data, echo_model)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if not saw_done:
            yield "data: [DONE]\n\n"


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion。"""
    if account.get("platform") == "loomy" and _loomy_images_body(body):
        # 生图：非流式 JSON 直传，不经 SSE 解析（上游响应就是普通 JSON）
        return await _loomy_images_once(account, body, access_token)
    url, headers, payload, requested = _prepare(account, body, access_token)
    model = payload.get("model") or requested
    is_loomy = account.get("platform") == "loomy"
    strip_newline = account.get("platform") in ("autoclaw", "autoclaw-intl")
    client = http.get_client()
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: dict[int, dict] = {}
    tool_open: dict[int, int] = {}   # 上游 index → 正在写入的槽位（见 _merge_tool_call）
    tool_slots = [0]                 # 已用槽位数（可变整数，跨闭包累加）
    finish_reason = "stop"
    usage = None
    async with client.stream("POST", url, json=payload, headers=headers,
                             timeout=http.STREAM_TIMEOUT) as resp:
        if resp.status_code >= 400:
            raw = (await resp.aread()).decode("utf-8", errors="replace")
            if is_loomy:
                raw = _loomy_retryable_refusal(resp.status_code, raw)
            _raise_autoclaw_classified(account, resp.status_code, raw, payload)
            raise UpstreamError(resp.status_code, _error_text(resp.status_code, raw))
        _note_autoclaw_served(account.get("platform") or "", payload)
        async for _event, data in http.iter_sse(resp):
            if not isinstance(data, dict):
                continue
            if _is_error_frame(data):
                raise UpstreamError(200, json.dumps(data, ensure_ascii=False))
            if data.get("usage"):
                usage = data["usage"]
            newline_only = strip_newline and is_newline_keepalive(data)
            for choice in data.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content") and not newline_only:
                    content.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                for call in delta.get("tool_calls") or []:
                    if isinstance(call, dict):
                        _merge_tool_call(tool_calls, call, tool_open, tool_slots)
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        # 按 (原始 index, 槽位序) 排序：同 index 的第二个调用跟在第一个后面
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested or model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage:
        result["usage"] = usage
    return result


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    """把一条流式 tool_call 片段聚合进 ``store``（key = 槽位）。

    上游多数用 ``index`` 区分并行的多个调用，但同 ``index`` 上出现**新 id** 是
    另一个调用而不是前一调用的续片（plugins#930：Qoder Ultimate 在 index 0
    连发两个调用，旧逻辑把第二个的 arguments 拼进第一个，产出
    ``{"a"}{"b"}`` 坏 JSON）。因此聚合槽位与上游 index 分离：

    - ``open_idx``：上游 index → 正在写入的槽位；
    - 片段带非空 id 且与打开中调用的 id 不同 → 开新槽位；
    - 无 id 或同 id → 续写原槽位；
    - ``store`` 的 key 是槽位号，编码为 ``index * 10000 + 槽内序``——
      排序输出时同 index 的新调用自然跟在后面，跨 index 仍按 index 升序。
    """
    idx = int(delta.get("index") or 0)
    slot = open_idx.get(idx)
    if slot is not None:
        cur = store.get(slot)
        did = delta.get("id")
        if cur is not None and isinstance(did, str) and did \
                and isinstance(cur.get("id"), str) and cur["id"] \
                and did != cur["id"]:
            slot = None  # 新 id：另起调用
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