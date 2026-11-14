"""WorkBuddy 国际版（www.workbuddy.ai）客户端。

国际版与国内版（copilot.tencent.com / codebuddy.cn）是**两套独立上游**：授权、
刷新、额度、对话都在 www.workbuddy.ai 上，凭证互不通用（区域由 token 的 iss
与 domain 区分，见 realm_of_credentials）。

最大的行为差异在「签到」：国际版**没有**每日签到接口（国内版
``/v2/billing/meter/daily-checkin`` 在国际版不存在）。它的福利是「每日活跃」
（官方口径 30/50 积分），按**网页端云 agent 会话**计数——只发一条对话请求不算，
必须真跑完一次网页会话（见 wb_webagent.py）。因此本客户端的 ``run_checkin()``
语义是「跑完每日活跃对话」，与其它平台的签到在界面上等价。

协议来源：wb-proxy（WorkBuddy2API-Hub）的 intl realm 实现。
"""
import base64
import gzip
import hashlib
import io
import json
import os
import secrets
import time
import uuid

from ... import runtime_settings
from ...clients import credit_parse
from . import webagent as wb_webagent
from ..base import BaseClient, PlatformError, http_request
from ...clients.credit_parse import upstream_hint
from ..workbuddy.client import (build_credit_resource_body, normalize_model_list,
                        parse_credits_text)
from ..workbuddy.identity import APP_NAME_INTL, chat_identity_headers

BASE = "https://www.workbuddy.ai"
AUTH_BASE = BASE
BILLING_BASE = BASE
WEB_ORIGIN = BASE

# 身份与 UA：计费/刷新走「桌面版」身分，对话走「桌面 CLI」身分，与官方客户端
# 一致。对话身份头由 workbuddy.identity.chat_identity_headers 统一给出（W1，
# 对齐 magpie 0.2.24 的 5.9.3 桌面形态：两 build 同版本，仅 product.json 的
# applicationName 不同——国内 WorkBuddy / 国际 workbuddy-ai）。
# meter 族 UA 同步对齐 meterAsked（magpie L1919：UA=WorkBuddy/site.app=5.9.3）。
BILLING_UA = "WorkBuddy/5.9.3"
# 桌面客户端版本（与国内 build 同版本，仅 product.json 不同）。OAuth 授权页
# 改写（workbuddy.oauth）引用此常量做单一来源。
APP_VERSION = "5.9.3"
# 网页端会话（console）用真实浏览器 UA：沙箱通道对 UA 敏感。
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0")

DOMAIN = "www.workbuddy.ai"

# 授权（设备码流程）与凭证路径
AUTH_STATE_PATH = "/v2/plugin/auth/state"
AUTH_TOKEN_PATH = "/v2/plugin/auth/token"
LOGIN_ACCOUNT_PATH = "/v2/plugin/login/account"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"

# 业务路径
RESOURCE_PATH = "/v2/billing/meter/get-user-resource"
MODELS_PATH = "/v2/enterprises/personal/models"
CHAT_PATH = "/v2/chat/completions"

# 网页端云 agent 会话
CONVERSATIONS_URL = WEB_ORIGIN + "/console/as/conversations/"

# 每日活跃对话用的模型：上游把它标为免费档（credits x0.00），跑它不消耗积分，
# 也是账号额度耗尽时唯一还能调通的档位。取值可在「设置」页由管理员改
# （存 meta 表），环境变量 WBINTL_DAILY_MODEL 只是首次默认值/兜底。
DAILY_CHAT_PROMPT = "Hi"
# 上游**强制要求**首条消息是 system：缺了直接 HTTP 400
# ``code 11-128 first message is not system prompt``（实测各模型一致），
# 所以轻量对话也必须带一条（与参考实现补 SYSTEM_PROMPT 同源）。
DAILY_CHAT_SYSTEM_PROMPT = "You are a helpful assistant."

# 会话失效特征（与国内版同源：12153 = 会话失效）
DEAD_MARKERS = ("Offline user session not found", "12153")

# 账号级风控限制（HTTP 403 + code 11140「账号存在异常行为，已被限制使用」）。
# 与「会话失效」必须分开：凭证是好的，重新登录救不了，只有等上游解封/申诉。
# 漏了这条会把风控误报成「会话已失效，请重新登录」，用户反复重登反而加重判定。
# 判据与文案统一放在 credit_parse（额度链路同源），本模块只做转发。
RESTRICTED_HINT = credit_parse.RESTRICTED_HINT

# 上游授权轮询的「仍在等待」业务码
LOGIN_PENDING = 11217
# 登录账号晚于 token 到（magpie browserSignIn poll retry [12151]）
LOGIN_ACCOUNT_PENDING = 12151
# 授权端点的桌面客户端形态：workbuddy-ai = 国际桌面版（CLI 是旧 CodeBuddy
# CLI 形态，已弃用——授权页按 CLI 画像走，换取的会话不是桌面会话）。
DESKTOP_PLATFORM = "workbuddy-ai"


# ---------------------------------------------------------------------------
# 身份派生（设备指纹）
# ---------------------------------------------------------------------------
def derive_id(uid: str, salt: str) -> str:
    """以账号 UID 稳定派生机器码/会话标识（md5 前 36 位）。

    同一账号每次派生结果一致（上游按机器码做风控关联），不同账号互不关联。
    """
    raw = f"{salt}:{uid or 'anonymous'}".encode("utf-8")
    return hashlib.md5(raw).hexdigest()[:36]


def generate_request_id(uid: str) -> str:
    return derive_id(uid, "req") + "-" + str(time.time_ns() % 1000000).zfill(6)


# ---------------------------------------------------------------------------
# 会话头族（渠道校验）
# ---------------------------------------------------------------------------
# 上游对「没有会话标识」的请求回 HTTP 400 ``code 11128``（displayTips：
# 「这次调用没通过渠道校验，可能不是官方客户端发出的」）——实测缺的是
# **整套**会话头族，只补其中一个仍 400（2026-10-20 消融：A 基线 400，
# 单补 -Request-ID / -Message-ID / -Root-Request-ID 均 400，四个一起才 200）。
# 官方 CLI 的语义：X-Conversation-ID 是会话 id（带连字符 UUID），
# X-Request-ID = X-Conversation-Message-ID（每请求新生成），
# X-Conversation-Request-ID = X-Root-Request-ID（一轮 send 内复用）。
def uuid7() -> uuid.UUID:
    """RFC 9562 UUIDv7（与官方客户端 id 形态一致，便于离线对拍）。"""
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    return uuid.UUID(int=(ms << 80) | (0x7 << 76) | (rand_a << 64)
                     | (0b10 << 62) | rand_b)


def new_message_id() -> str:
    """32 位无连字符 hex（X-Request-ID / -Message-ID / -Root-Request-ID 形态）。"""
    return uuid7().hex


def conversation_id_for(uid: str, session_key: str = "") -> str:
    """按「账号 + 会话键」稳定派生 X-Conversation-ID（带连字符 UUID）。

    官方客户端在同一会话里复用同一个会话 id；反代每次请求现生成等于把一次
    多轮对话拆成一堆一次性会话，与人类客户端画像不符。没有会话键时按每请求
    新生成（与官方「每次新会话」等价）。
    """
    key = str(session_key or "").strip()
    if not key:
        return str(uuid7())
    digest = hashlib.sha256(f"{uid or ''}|{key}".encode("utf-8")).hexdigest()
    h = list(digest[:32])
    h[12], h[16] = "4", "a"      # UUID 版本位 / 变体位
    h = "".join(h)
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def trace_headers() -> dict:
    """链路头族（X-Trace-ID / traceparent / b3 / X-B3-*），CLI 身分带父 span。"""
    trace, span, parent = new_message_id(), secrets.token_hex(8), secrets.token_hex(8)
    return {
        "X-Trace-ID": trace,
        "traceparent": f"00-{trace}-{span}-01",
        "b3": f"{trace}-{span}-1-{parent}",
        "X-B3-TraceId": trace,
        "X-B3-SpanId": span,
        "X-B3-ParentSpanId": parent,
        "X-B3-Sampled": "1",
    }


# ---------------------------------------------------------------------------
# CLI 请求体契约（官方 CLI 的 chat body 形态；反代与活跃对话共用）
# ---------------------------------------------------------------------------
# 官方 CLI（product.json RequestBodyGzip=true）的 chat 请求：body 剔掉
# Responses API 的字段 / 客户端 metadata、注入 ``cache_retention``、紧凑
# JSON（Node JSON.stringify 无空格）后整体 gzip（带 ``Content-Encoding``）。
# 对齐 wb-proxy 上游 main（CLI 身份 wire 形态），缺了这些是「非官方 SDK」
# 的机器特征。
CLI_BODY_DROP_FIELDS = ("metadata", "conversation_id", "previous_response_id")
CLI_CACHE_RETENTION = "long"
REQUEST_CONTENT_ENCODING = "gzip"


def prepare_cli_body(body: dict) -> bytes:
    """把已规整的 OpenAI chat body 序列化成官方 CLI 的线上字节形态。

    步骤：深拷贝剔除（metadata 等客户端字段）→ 注入 cache_retention →
    紧凑 JSON（token 间无空格，对齐 JSON.stringify）→ gzip（mtime=0，
    同一 body 每次压出同样字节）。调用方配套发
    ``Content-Encoding: gzip``（``REQUEST_CONTENT_ENCODING``）。
    """
    out = json.loads(json.dumps(body, ensure_ascii=False))
    for field in CLI_BODY_DROP_FIELDS:
        out.pop(field, None)
    out.setdefault("cache_retention", CLI_CACHE_RETENTION)
    compact = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as fh:
        fh.write(compact)
    return buf.getvalue()


def session_headers(conv_id: str) -> dict:
    """一轮对话的会话头族（``conv_id`` 由调用方按会话粘性给出）。

    上游对缺这套头的请求回 400 ``code 11128``，且**四个一起**才过（实测单补
    任一个仍 400）。语义对齐官方 CLI：``X-Request-ID`` =
    ``X-Conversation-Message-ID``（每请求新生成）；``X-Conversation-Request-ID``
    = ``X-Root-Request-ID``（一轮 send 内复用）。
    """
    turn, msg = new_message_id(), new_message_id()
    return {
        "X-Conversation-ID": conv_id,
        "X-Conversation-Request-ID": turn,
        "X-Root-Request-ID": turn,
        "X-Conversation-Message-ID": msg,
        "X-Request-ID": msg,
    }


# ---------------------------------------------------------------------------
# 请求头
# ---------------------------------------------------------------------------
def billing_headers(cred: dict, extra: dict | None = None) -> dict:
    """计费/刷新类接口的头（桌面身分 + 设备指纹）。"""
    uid = str(cred.get("uid") or "")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": BILLING_UA,
        "Origin": WEB_ORIGIN,
        "Referer": WEB_ORIGIN + "/",
        "Authorization": f"Bearer {cred.get('accessToken') or ''}",
        "X-User-Id": uid,
        "X-Domain": str(cred.get("domain") or DOMAIN),
        "X-CodeBuddy-Request": "1",
        "Accept-Language": "en-US",
        "X-Request-ID": generate_request_id(uid),
        "X-Machine-ID": derive_id(uid, "machine"),
        "X-Session-ID": derive_id(uid, "session"),
    }
    enterprise = str(cred.get("enterpriseId") or "").strip()
    if enterprise:
        headers["X-Enterprise-Id"] = enterprise
        headers["X-Tenant-Id"] = enterprise
    else:
        headers["X-No-Enterprise-Id"] = "1"
    if extra:
        headers.update(extra)
    return headers


def chat_headers(cred: dict, conversation_id: str = "",
                 session_key: str = "", enterprise: bool | None = None) -> dict:
    """对话接口的头（桌面 CLI 身分；反代与国际版活跃对话共用）。

    这一组头是**上游渠道校验**的输入：缺会话头族直接 HTTP 400 ``code 11128``
    （「不是官方客户端发出的」），缺 ``x-stainless-*`` 也会被当成非官方 SDK。
    身份头（UA ``WorkBuddy/5.9.3 workbuddy-ai/5.9.3 CLI/2.165.0``、
    X-IDE-Type/Name WorkBuddy、X-Agent-Runtime local-agent、x-stainless 整族）
    由共享生成器 ``identity.chat_identity_headers`` 统一给出（W1，国内/国际同
    源，见 workbuddy/identity.py）。

    - ``enterprise``：None 时按凭证里有没有 ``enterpriseId`` 判定（官方语义是
      个人号 false、企业号 true），调用方不必重复判断；
    - 官方 CLI 的对话请求**不带** ``X-Machine-ID`` / ``X-Session-ID``（那两个
      只用于反馈上报），带上反而是一处网关特征，故不再发送；
    - 官方 CLI 的对话请求也**不带浏览器头**（``Origin`` / ``Referer`` /
      ``Accept-Language`` / ``X-CodeBuddy-Request``）。``Accept`` 用官方聊天
      的 ``application/json``，流式调用方自行覆盖为 ``text/event-stream``。
    """
    uid = str(cred.get("uid") or "")
    conv = conversation_id or conversation_id_for(uid, session_key)
    if enterprise is None:
        enterprise = bool(str(cred.get("enterpriseId") or "").strip())
    headers = chat_identity_headers(APP_NAME_INTL)
    headers.update({
        "X-Domain": str(cred.get("domain") or DOMAIN),
        "X-User-Id": uid,
        "Authorization": f"Bearer {cred.get('accessToken') or ''}",
        "X-Private-Data": "true" if enterprise else "false",
    })
    enterprise_id = str(cred.get("enterpriseId") or "").strip()
    if enterprise_id:
        # 企业号聊天也带企业头（magpie sign L362 对每个请求统一带
        # enterpriseHeaders；缺了按个人账号回答）
        headers["X-Enterprise-Id"] = enterprise_id
        headers["X-Tenant-Id"] = enterprise_id
    headers.update(session_headers(conv))
    headers.update(trace_headers())
    return headers


def web_headers(cred: dict) -> dict:
    """网页端 console 接口的头（沙箱会话创建/查询用）。"""
    return {
        "Authorization": f"Bearer {cred.get('accessToken') or ''}",
        "X-User-Id": str(cred.get("uid") or ""),
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Origin": WEB_ORIGIN,
        "Referer": WEB_ORIGIN + "/app",
        "User-Agent": WEB_UA,
    }


# ---------------------------------------------------------------------------
# JWT / 区域判定
# ---------------------------------------------------------------------------
def _jwt_payload(token: str) -> dict:
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def jwt_expiry(token: str) -> float:
    """取 JWT 的 ``exp``（秒）；解析不出返回 0。"""
    exp = _jwt_payload(token).get("exp")
    try:
        return float(exp or 0)
    except (TypeError, ValueError):
        return 0.0


def jwt_uid(token: str) -> str:
    """取国际版账号的用户 ID（国际版 JWT 用 ``sub``）。"""
    payload = _jwt_payload(token)
    for key in ("sub", "userId", "uid", "preferred_username"):
        val = payload.get(key)
        if val:
            return str(val)
    return ""


#: 区域特征：国际版域名与国内版域名（含 codebuddy.ai 旧称）
INTL_MARKERS = ("workbuddy.ai", "codebuddy.ai")
CN_MARKERS = ("copilot.tencent.com", "codebuddy.cn", "workbuddy.cn")


def realm_of_credentials(cred: dict) -> str:
    """按凭证判定区域：``"intl"`` / ``"cn"``。

    先看 token 的 ``iss``（最可靠），再看 domain；都认不出按国际版处理
    （导入裸凭证时的默认落点，与参考实现一致）。
    """
    token = str((cred or {}).get("accessToken") or "")
    iss = str(_jwt_payload(token).get("iss") or "")
    for marker in CN_MARKERS:
        if marker in iss:
            return "cn"
    for marker in INTL_MARKERS:
        if marker in iss:
            return "intl"
    domain = str((cred or {}).get("domain") or "")
    for marker in CN_MARKERS:
        if marker in domain:
            return "cn"
    for marker in INTL_MARKERS:
        if marker in domain:
            return "intl"
    return "intl"


def is_restricted(resp: dict) -> bool:
    """响应是否表示**账号级风控限制**（403 + code 11140）。

    判据来自共用层 ``credit_parse.is_restricted``（额度链路同源），避免同一个
    结论各处各写一套。**必须在 ``_is_dead`` 之前判**：两者的 HTTP 状态都是 403，
    混在一起会把风控说成「会话失效」。
    """
    return credit_parse.is_restricted(resp)


def _is_dead(resp: dict) -> bool:
    """响应是否表示登录态失效。

    ⚠️ 403 不再一律算失效：账号级风控（11140）也是 403，但它不是凭证问题
    （重新登录没用，只有等解封）。混判会让签到状态显示「会话已失效，请重新
    登录」，把用户引向错误动作。
    ⚠️ 裸 401 也不算失效（W7，magpie invalidToken L1987-1996 / refreshRefused
    L1998-2003）：上游对**已接受**的登录态也会回裸 401（部分路径如此），真正的
    失效以「刷新被拒」为准——``refresh()`` 在被拒时 ``mark_refresh_rejected``，
    ``token_dead()`` 据此判定，错误文案与池层语义不变。
    """
    if not isinstance(resp, dict):
        return False
    if is_restricted(resp):
        return False
    if resp.get("_status") == 403:
        return True
    if str(resp.get("code")) == "12153":
        return True
    raw = json.dumps(resp, ensure_ascii=False)
    return any(m in raw for m in DEAD_MARKERS)


class WorkBuddyIntlClient(BaseClient):
    platform = "workbuddy-intl"
    display_name = "WorkBuddy 国际版"

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        """刷新 accessToken。

        国际版把 refreshToken 放在 ``X-Refresh-Token`` 头里（不在 body），
        且声明来源为 ``plugin``；响应可能多包一层 ``data.data``。
        """
        headers = billing_headers(self.cred, {
            "X-Refresh-Token": str(self.cred.get("refreshToken") or ""),
            "X-Auth-Refresh-Source": "plugin",
        })
        headers.pop("Authorization", None)
        # 云托管企业账号的刷新发企业主机（magpie 0.2.32 renew → at(site, a)）；
        # 官方 product.json 的 cloudHostedDomain 两 build 同表。
        from ..workbuddy.client import endpoint_of
        base = endpoint_of(AUTH_BASE, self.cred)
        try:
            data = http_request("POST", f"{base}{REFRESH_PATH}", headers, body={})
        except PlatformError:
            return False

        d = data.get("data") or {}
        if isinstance(d.get("data"), dict):
            d = d["data"]
        new_access = d.get("accessToken") or d.get("access_token")
        if not new_access:
            code = data.get("code")
            if code not in (0, 200, None):
                self.mark_refresh_rejected(True)
            elif data.get("_status") == 401 or "invalid_grant" in str(data).lower():
                # W7（magpie refreshRefused L1998-2003）：HTTP 401 或
                # invalid_grant = 刷新令牌本身被拒，与报文是否 JSON 无关，
                # 都要标记（否则非 JSON 报文的 401 会被当成瞬时失败）。
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        # 上游会轮换 refreshToken：响应里没给就保留旧的
        self.cred["refreshToken"] = (d.get("refreshToken") or d.get("refresh_token")
                                     or self.cred.get("refreshToken"))
        self.cred["expiresAt"] = (jwt_expiry(new_access)
                                 or time.time() + 7 * 24 * 3600)
        self.cred["_refresh_rejected"] = False
        return True

    # --- 业务接口 -----------------------------------------------------------
    def check_status(self) -> dict:
        """国际版没有签到状态接口：用额度接口探活（能取到积分即会话有效）。"""
        return self.query_credits()

    def query_credits(self) -> dict:
        # 云托管企业账号的 meter 发企业主机（magpie 0.2.32 meterAsked →
        # endpointOf）；普通账号 endpoint_of 原样回 BILLING_BASE。
        from ..workbuddy.client import endpoint_of
        base = endpoint_of(BILLING_BASE, self.cred)
        return http_request("POST", f"{base}{RESOURCE_PATH}",
                            billing_headers(self.cred),
                            body=build_credit_resource_body())

    def query_credits_detail(self) -> dict:
        """额度明细（供可视化）：国际版只有这一个资源接口，无企业/包拆分变体。"""
        return self.query_credits()

    # --- 模型清单（动态拉取） -----------------------------------------------
    def fetch_models(self) -> list[dict]:
        """拉取账号真实可用模型。

        国际版窄端点的响应把模型挂在 ``data.agents[].models`` 下（国内版是
        ``data.models``），两种形状都兼容。云托管企业账号发企业域名（magpie
        0.2.32 liveModels → at(site, a)）。
        """
        from ..workbuddy.client import endpoint_of
        resp = http_request("GET", f"{endpoint_of(BASE, self.cred)}{MODELS_PATH}",
                            chat_headers(self.cred))
        code = resp.get("code")
        if code not in (0, None):
            raise PlatformError(f"模型接口业务错误 code={code}: "
                                f"{str(resp.get('msg') or '')[:120]}")
        data = resp.get("data")
        if not isinstance(data, dict):
            raise PlatformError("模型接口响应缺少 data")

        raw = data.get("models")
        if not isinstance(raw, list):
            raw = []
            for agent in data.get("agents") or []:
                if isinstance(agent, dict) and isinstance(agent.get("models"), list):
                    raw.extend(agent["models"])
        if not raw:
            raise PlatformError("模型接口响应缺少模型列表")

        out = normalize_model_list(raw)
        if not out:
            raise PlatformError("模型接口返回空列表")
        return out

    # --- 每日活跃（国际版的「签到」） ---------------------------------------
    def _daily_desktop_chat(self) -> None:
        """桌面身分的轻量对话。

        官方口径下这条**不单独计数**（计数只认网页端会话），但它是活跃链路的
        第一步；失败不阻断网页通道。

        注意：http_request 对非 2xx 只把状态码塞进 ``_status`` 而不抛异常，
        所以这里必须自己判——否则上游拒了（如模型不可用）会被静默当成成功。
        """
        body = {
            "model": runtime_settings.wbintl_daily_model(),
            "messages": [
                {"role": "system", "content": DAILY_CHAT_SYSTEM_PROMPT},
                {"role": "user", "content": DAILY_CHAT_PROMPT},
            ],
            "stream": True,
            "max_tokens": 10,
            "reasoning_effort": "none",
        }
        headers = chat_headers(self.cred)
        # CLI 身分的线上字节契约：剔客户端字段 + cache_retention + 紧凑 JSON +
        # gzip（官方 RequestBodyGzip=true）。缺这套是「非官方 SDK」的机器特征，
        # 上游按此做账号级风控（11140）关联（对齐 wb-proxy 上游 main）。
        data = prepare_cli_body(body)
        headers["Content-Encoding"] = REQUEST_CONTENT_ENCODING
        resp = http_request("POST", f"{BASE}{CHAT_PATH}", headers,
                            body=data, timeout=20)
        if is_restricted(resp):
            raise PlatformError(RESTRICTED_HINT)
        if _is_dead(resp):
            raise PlatformError("会话已失效，请重新登录")
        status = resp.get("_status")
        code = resp.get("code")
        if (status is not None and status >= 400) or code not in (0, 200, None):
            # 已知业务码（如 14017 试用版未激活）给可读原因，其余保留原始片段供排查
            hint = upstream_hint(resp)
            head = f"HTTP {status or code}"
            if hint:
                raise PlatformError(f"{hint}（{head}）")
            raise PlatformError(
                f"{head}: {json.dumps(resp, ensure_ascii=False)[:120]}")

    def _web_conversation_create(self) -> str:
        body = {
            "prompt": DAILY_CHAT_PROMPT,
            "model": runtime_settings.wbintl_daily_model(),
            "conversationOrigin": "workbuddy-app",
            "plugins": [{"name": "weixinpay", "marketplace": "codebuddy-builtin"}],
        }
        resp = http_request("POST", CONVERSATIONS_URL, web_headers(self.cred),
                            body=body, timeout=30)
        if is_restricted(resp):
            raise PlatformError(RESTRICTED_HINT)
        if _is_dead(resp):
            raise PlatformError("会话已失效，请重新登录")
        data = resp.get("data") or {}
        if resp.get("code") not in (0, None) or not data.get("id"):
            raise PlatformError(
                f"创建会话失败: {json.dumps(resp, ensure_ascii=False)[:160]}")
        return str(data["id"])

    def _web_conversation_session(self, cid: str) -> dict:
        resp = http_request("GET", f"{CONVERSATIONS_URL}{cid}/session",
                            web_headers(self.cred), timeout=30)
        if is_restricted(resp):
            raise PlatformError(RESTRICTED_HINT)
        if _is_dead(resp):
            raise PlatformError("会话已失效，请重新登录")
        data = resp.get("data") or {}
        link = str(data.get("link") or data.get("endpoint") or "")
        token = str(data.get("token") or "")
        if not link or not token:
            raise PlatformError("沙箱未就绪（会话未返回 link/token）")
        return {
            "link": link,
            "token": token,
            "session_id": str(data.get("sessionId") or data.get("session_id") or ""),
            "cwd": str(data.get("cwd") or "/workspace"),
        }

    def _web_conversation_status(self, cid: str) -> str:
        resp = http_request("GET", f"{CONVERSATIONS_URL}{cid}",
                            web_headers(self.cred), timeout=30)
        return str((resp.get("data") or {}).get("status") or "")

    def _daily_activity(self) -> tuple[bool, str]:
        """跑完一次每日活跃：桌面轻量对话 + 网页端会话。

        只有网页端会话真跑到 ``completed`` 才算成功（那时上游才计活跃奖励）；
        返回 ``(ok, status_text)``。
        """
        desktop_note = ""
        try:
            self._daily_desktop_chat()
        except PlatformError as e:
            desktop_note = f"（桌面对话失败：{str(e)[:80]}）"

        if not runtime_settings.wbintl_daily_web():
            return True, "已发送每日活跃对话（网页通道未启用，不计入官方活跃奖励）"

        try:
            cid = self._web_conversation_create()
        except PlatformError as e:
            return False, f"创建网页会话失败: {e}"

        try:
            sess = self._web_conversation_session(cid)
        except PlatformError as e:
            return False, f"网页会话未就绪: {e}"

        turn = wb_webagent.run_turn(
            sess["link"], sess["token"], sess["session_id"], sess["cwd"],
            DAILY_CHAT_PROMPT, WEB_UA,
            poll_status=lambda: self._web_conversation_status(cid),
            wait_seconds=runtime_settings.wbintl_web_turn_timeout(),
        )
        if turn["ok"]:
            # 只有网页通道跑完才记「当天已完成」：失败时不记，当天后续巡检会重试
            self.cred["lastDailyActivity"] = time.strftime("%Y-%m-%d")
            self._persist()
            return True, (f"每日活跃完成（网页通道 {turn['chunks']} 段输出，"
                          f"{turn['elapsed_ms']}ms）{desktop_note}")
        return False, f"网页会话未跑完: {turn['error']}{desktop_note}"

    # --- 主流程 -------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": self.platform, "uid": self.cred.get("uid", "")}

        if self.needs_refresh():
            if not self.refresh():
                if self.token_dead():
                    result["ok"] = False
                    result["status"] = "token 失效，请重新登录"
                    return result
            else:
                self._persist()

        today = time.strftime("%Y-%m-%d")
        if str(self.cred.get("lastDailyActivity") or "")[:10] == today:
            result["ok"] = True
            result["status"] = "今日已完成每日活跃"
            result["credits"] = self.query_credits_only()
            return result

        ok, status = self._daily_activity()
        result["ok"] = ok
        result["status"] = status

        credits = self.query_credits_only()
        if credits:
            result["credits"] = credits
        return result

    def query_credits_only(self) -> str:
        try:
            return parse_credits_text(self.query_credits())
        except PlatformError:
            return ""

    def to_cred(self) -> dict:
        out = {
            "uid": self.cred.get("uid", ""),
            "accessToken": self.cred.get("accessToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            "domain": self.cred.get("domain", DOMAIN),
            "realm": "intl",
        }
        for key in ("name", "nickname", "email", "enterpriseId", "lastDailyActivity"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out


# ---------------------------------------------------------------------------
# 授权流程辅助（oauth_router 用）
# ---------------------------------------------------------------------------
def auth_headers(extra: dict | None = None) -> dict:
    """授权接口的头（尚无 token，走桌面身分）。

    对齐 magpie ``call``（0.2.34 L199-206）+ ``browserSignIn``（L1884-1889）：
    授权端点只认 Content-Type/Accept/UA ``WorkBuddy/<版本>`` 加 X-No-* 家族
    （告诉上游本次授权不带既有会话/账号上下文）；Origin/Referer/
    X-CodeBuddy-Request 是网页端会话的链路头，设备授权端点不需要（旧形态
    会把请求伪装成网页端发起，与 platform= 的桌面客户端形态自相矛盾）。
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": BILLING_UA,
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
    }
    if extra:
        headers.update(extra)
    return headers


def normalize_epoch(value) -> float:
    """把上游的过期时间统一成秒级时间戳（兼容毫秒/秒/ISO 字符串）。"""
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        return v / 1000.0 if v > 1e12 else v
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        v = float(text)
        return v / 1000.0 if v > 1e12 else v
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return time.mktime(time.strptime(text[:len(fmt) + 4].strip(), fmt))
        except (ValueError, OverflowError):
            continue
    return 0.0


def build_login_state(platform: str = DESKTOP_PLATFORM) -> dict:
    """发起设备授权：返回上游给的 ``{state, auth_url}``。

    ``platform=`` 用桌面客户端形态 ``workbuddy-ai``（CLI 是旧 CodeBuddy CLI
    形态，已弃用）；授权页由调用方（workbuddy.oauth）改写版本号后发给用户。
    """
    url = f"{AUTH_BASE}{AUTH_STATE_PATH}?platform={platform}"
    resp = http_request("POST", url, auth_headers(), body={}, timeout=30)
    data = resp.get("data") or {}
    state = data.get("state")
    auth_url = data.get("authUrl")
    if not state or not auth_url:
        raise PlatformError(
            f"无法获取授权 state: {json.dumps(resp, ensure_ascii=False)[:200]}")
    return {"state": str(state), "auth_url": str(auth_url)}


def poll_login_token(state: str) -> dict:
    """轮询授权结果。

    返回 ``{"status": "pending"}`` / ``{"status": "done", "credentials": {...},
    "uid", "name"}`` / ``{"status": "error", "error": msg}``。

    对齐 magpie browserSignIn callback（0.2.34）：token 就绪后按 state 取登录
    账号（uid/昵称/企业归属），uid 不再只从 JWT 猜，企业账号据此补
    enterpriseId。账号信息晚于 token 到（12151）时短轮询几次，仍不就绪按
    JWT 兜底收尾，不让整个授权卡死在这步。
    """
    resp = http_request("GET", f"{AUTH_BASE}{AUTH_TOKEN_PATH}?state={state}",
                        {"User-Agent": BILLING_UA, "Accept": "application/json"},
                        timeout=30)
    code = resp.get("code")
    if code == LOGIN_PENDING:
        return {"status": "pending"}
    data = resp.get("data") or {}
    access = data.get("accessToken") or data.get("access_token")
    if not access:
        if code not in (0, None):
            return {"status": "error",
                    "error": str(resp.get("msg") or resp.get("message")
                                 or f"code={code}")[:160]}
        return {"status": "pending"}

    uid = jwt_uid(access)
    expires = normalize_epoch(data.get("expiresAt"))
    if not expires:
        try:
            expires_in = float(data.get("expiresIn") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        expires = (time.time() + expires_in if expires_in > 0
                   else jwt_expiry(access)) or (time.time() + 7 * 24 * 3600)
    credentials = {
        "uid": uid,
        "accessToken": access,
        "refreshToken": data.get("refreshToken") or data.get("refresh_token") or "",
        "expiresAt": expires,
        "domain": str(data.get("domain") or DOMAIN),
        "realm": "intl",
    }

    # 登录账号：Bearer + X-Domain + X-No-User-Id/X-No-Enterprise-Id（magpie
    # L1908-1916）；12151 = 还没绑定到 state，短轮询几次后兜底。
    who: dict = {}
    for _ in range(3):
        try:
            acc = http_request(
                "GET", f"{AUTH_BASE}{LOGIN_ACCOUNT_PATH}?state={state}",
                {"User-Agent": BILLING_UA, "Accept": "application/json",
                 "Authorization": f"Bearer {access}",
                 "X-Domain": credentials["domain"],
                 "X-No-User-Id": "true", "X-No-Enterprise-Id": "true"},
                timeout=20)
        except PlatformError:
            break
        if acc.get("code") == LOGIN_ACCOUNT_PENDING:
            time.sleep(1.0)
            continue
        node = acc.get("data")
        if isinstance(node, dict):
            who = node
        break
    if who.get("uid"):
        uid = str(who["uid"])
        credentials["uid"] = uid

    # 企业归属：/login/account 直接给了就用；非个人但缺 id 查账号列表按
    # 「同 type 唯一 → lastLogin 唯一 → 唯一条目」挑（magpie enterpriseOf）。
    enterprise = str(who.get("enterpriseId") or "").strip()
    type_ = str(who.get("type") or "").strip().lower()
    if not enterprise and who and type_ and type_ != "personal":
        try:
            lst = http_request(
                "GET", f"{AUTH_BASE}/v2/plugin/accounts",
                {"User-Agent": BILLING_UA, "Accept": "application/json",
                 "Authorization": f"Bearer {access}",
                 "X-Domain": credentials["domain"]}, timeout=20)
            accounts = (lst.get("data") or {}).get("accounts")
            if isinstance(accounts, list):
                mine = [a for a in accounts if isinstance(a, dict)
                        and str(a.get("uid") or "").strip() == uid
                        and str(a.get("enterpriseId") or "").strip()]
                same = [a for a in mine
                        if str(a.get("type") or "").strip().lower() == type_]
                last = [a for a in mine if a.get("lastLogin")]
                pick = (same[0] if len(same) == 1
                        else last[0] if len(last) == 1
                        else mine[0] if len(mine) == 1 else None)
                enterprise = str(pick.get("enterpriseId") or "").strip() if pick else ""
        except PlatformError:
            pass
    if enterprise:
        credentials["enterpriseId"] = enterprise

    # 昵称是 best-effort：取不到不影响授权
    name = str(who.get("nickname") or who.get("name") or "").strip()
    if name:
        credentials["name"] = name
    return {"status": "done", "uid": uid, "name": name, "credentials": credentials}
