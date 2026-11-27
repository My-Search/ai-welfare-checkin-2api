"""MiniMax Code（mcode）站点常量、请求签名与模型表。

参考 magpie ``packages/minimax``（``index.mjs`` 0.2.9，2026-11-12）：协议细节
以其实测注释与 ``sign.test.mjs`` 的黄金向量为准。本模块只放**纯数据与纯函数**，
不发网络请求（client / proxy / oauth 各自负责 I/O）。

三个平面（全部靠路径区分，同一站点两个主机）：

=============  ====================================  ==========================
平面           主机                                   用途
=============  ====================================  ==========================
account        ``account.minimax.cn``（CN）            OAuth 设备码 / token
               ``account.minimax.io``（国际）
llm            ``agent.minimax.cn``（CN）              聊天 + 模型清单
               ``agent.minimax.io``（国际）
agent          ``agent.minimaxi.com``（CN）            账号 API（额度/签到/身份）
               ``agent.minimax.io``（国际）
=============  ====================================  ==========================

CN 站的账号 API 在 ``agent.minimaxi.com`` 与 ``agent.minimax.cn`` 上是同一套
（同 token 同响应）：前者不可达（TLS 链/连接被拒）时**只补发一次**到后者，
任何 HTTP 应答（含 401/超时）都不重发（magpie ``accountCall``）。

国际站与 CN 站 token **互不通用**：大陆网络访问 ``agent.minimax.io`` 会被
Akamai 307 到 ``agent.minimaxi.com``（CN 站），跟随重定向会把「跨站」误读成
「登录被拒」，故所有请求 ``redirect=manual``：同主机跳转自己跟（≤5 跳），
跨主机跳转抛 :class:`OtherSite`，绝不因此花掉一次 refresh token。
"""
import hashlib
import re
import time
import urllib.parse

# ---------------------------------------------------------------------------
# 站点
# ---------------------------------------------------------------------------
#: 站点 key → 主机族。``id`` 同时是平台 key（``minimax`` / ``minimax-global``）。
SITES: dict[str, dict] = {
    "minimax": {
        "id": "minimax",
        "name": "MiniMax Code",
        "region": "cn",
        "lang": "zh",
        "account": "https://account.minimax.cn",
        "llm": "https://agent.minimax.cn",
        "agent": "https://agent.minimaxi.com",
        "agent_fallback": "https://agent.minimax.cn",
        "platform": "https://www.minimaxi.com",
    },
    "minimax-global": {
        "id": "minimax-global",
        "name": "MiniMax Code (Global)",
        "region": "en",
        "lang": "en",
        "account": "https://account.minimax.io",
        "llm": "https://agent.minimax.io",
        "agent": "https://agent.minimax.io",
        "agent_fallback": "",
        "platform": "https://platform.minimax.io",
    },
}

#: 默认站点（平台 key 与站点 id 一致，便于反代/额度侧直接按账号 platform 取）
DEFAULT_SITE = "minimax"


def site_of(platform: str) -> dict:
    """平台 key → 站点配置；未知平台回落默认站点（不抛，调用方都带 platform）。"""
    return SITES.get(str(platform or ""), SITES[DEFAULT_SITE])


def api_base(site: dict) -> str:
    """聊天 / 模型清单的 API 前缀。"""
    return f"{site['llm']}/mavis/api/v1/llm/v1"


def models_url(site: dict) -> str:
    """模型配置清单（mcode 启动时拉的那个，带 region/buildEnv 查询串）。"""
    return f"{site['llm']}/mavis/api/v1/models?region={site['region']}&buildEnv=prod"


# ---------------------------------------------------------------------------
# OAuth（设备码 + PKCE）
# ---------------------------------------------------------------------------
CLIENT_ID = "mcode-public"
SCOPE = "agent.default"
AUDIENCE = "agent-backend"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
#: 设备码没给有效期时的兜底（magpie SIGN_IN_MS）
DEVICE_CODE_TTL = 10 * 60

#: access token 临期窗口：**提前 10 分钟**换。
#: 上游 magpie 0.2.10 的 ``LEAD_MS`` 就是 10 分钟（"and this close, magpie
#: renews it ahead of time"）；原来的 2 分钟（EARLY_MS，只是请求前那道检查）
#: 小于保活巡检的 10 分钟节拍，token 会在两次巡检之间过期 → 那段时间全是 401。
ACCESS_MARGIN = 10 * 60

#: 刷新被明确拒绝（= 登录失效）的唯一口径：invalid_grant + HTTP 400。
#: 5xx / 超时 / 其它错误都只是「这次没换成」，登录态保留（magpie signedOut）。
DEAD_REFRESH_ERROR = "invalid_grant"

#: 设备码轮询的临时失败（可重试）；显式拒绝类不重试（magpie transientDeviceError）
DEVICE_FATAL_ERRORS = frozenset({
    "invalid_grant", "access_denied", "expired_token", "invalid_client",
    "unauthorized_client",
})
DEVICE_PENDING_ERRORS = frozenset({"authorization_pending", "slow_down"})


# ---------------------------------------------------------------------------
# 账号 API 签名（mcode 0.6.2 口径）
# ---------------------------------------------------------------------------
#: 请求签名密钥（客户端内置常量，指纹复现而非安全边界；magpie SIGN_SECRET）
SIGN_SECRET = "I*7Cf%WZ#S&%1RlZJ&C2"
UA_ACCOUNT = "MiniMaxCode"
UA_CHAT = "MiniMaxAgent"

#: 账号 API 固定查询串（顺序即签名输入顺序，勿重排）
_QUERY_FIXED = (
    ("device_platform", "mcode"),
    ("biz_id", "3"),
    ("app_id", "3001"),
    ("version_code", "22201"),
)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _encode_component(text: str) -> str:
    """JS ``encodeURIComponent`` 等价（Python 默认不转义 ``!'()*``）。

    ``yy`` 的签名输入是 JS 语义的百分号编码，少转义一个字符就会整体失配；
    ``-_.`` 三个字符 JS 也不转义，与 ``quote(safe="-_.!~*'()")`` 差异只在
    后四个，逐个替换即可。
    """
    return urllib.parse.quote(text, safe="-_.!~*'()")


def account_query(site: dict, user_id: str = "", now_ms: int | None = None,
                  tz_offset: int | None = None, extra: dict | None = None,
                  platform: str = "linux") -> str:
    """拼账号 API 的查询串（不含 ``?``）。

    顺序固定：固定参数 → ``extra``（签到/账本专用）→ unix/timezone/语言 →
    ``device_id/os_name/browser_name/user_id/client``。**顺序参与签名**，
    必须与 :func:`sign_account` 的入参同源（调用方只拼一次再复用）。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if tz_offset is None:
        tz_offset = -time.timezone if not time.daylight else -time.altzone
    pairs = list(_QUERY_FIXED)
    for key, value in (extra or {}).items():
        pairs.append((str(key), str(value)))
    pairs.extend((
        ("unix", str(now_ms)),
        ("timezone_offset", str(int(tz_offset))),
        ("sys_language", site["lang"]),
        ("lang", site["lang"]),
        ("device_id", "0"),
        ("os_name", platform),
        ("browser_name", "mcode"),
        ("user_id", str(user_id or "").strip() or "0"),
        ("client", "mcode"),
    ))
    return urllib.parse.urlencode(pairs)


def sign_account(site: dict, path: str, query: str, access: str,
                 body_json: str | None = None,
                 now_ms: int | None = None) -> tuple[str, dict]:
    """账号 API 的签名请求 → ``(url, headers)``。

    GET（``body_json is None``）::

        yy          = md5(f"{enc(path?query)}_{{}}{md5(ms)}ooui")
        x-signature = md5(f"{s}{SIGN_SECRET}")

    POST::

        yy          = md5(f"{enc(path?query)}_{body}{md5(ms)}ooui")
        x-signature = md5(f"{s}{SIGN_SECRET}{body}")

    其中 ``s = floor(ms/1000)``、``enc`` 是 JS ``encodeURIComponent``。
    ``body_json`` 必须是**实际发出的字节**（序列化一次后复用），否则签名失配。
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    at = f"{path}?{query}" if query else path
    encoded = _encode_component(at)
    stamp = _md5(str(now_ms))
    seconds = str(now_ms // 1000)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": UA_ACCOUNT,
        "Authorization": f"Bearer {access}",
        "x-timestamp": seconds,
    }
    if body_json is None:
        headers["yy"] = _md5(f"{encoded}_{{}}{stamp}ooui")
        headers["x-signature"] = _md5(f"{seconds}{SIGN_SECRET}")
    else:
        headers["yy"] = _md5(f"{encoded}_{body_json}{stamp}ooui")
        headers["x-signature"] = _md5(f"{seconds}{SIGN_SECRET}{body_json}")
    url = f"{site['agent']}{path}?{query}" if query else f"{site['agent']}{path}"
    return url, headers


def with_origin(url: str, origin: str) -> str:
    """把签名 URL 的 origin 换成另一个主机（CN 站 agent→agentFallback 补发用）。

    签名只覆盖 ``path?query``，换主机不影响签名，故可直接替换 origin。
    """
    rest = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(
        (*(urllib.parse.urlsplit(origin)[:2]), rest.path, rest.query, rest.fragment))


# ---------------------------------------------------------------------------
# 签到 / 积分账本
# ---------------------------------------------------------------------------
#: 签到的客户端口径（mcode 桌面端 0.6.12；magpie CHECKIN_QUERY）
CHECKIN_QUERY = {
    "device_platform": "web",
    "is_desktop": "1",
    "desktop_version": "0.6.12",
}
SIGNIN_STATUS_PATH = "/minimax-cloud/api/v1/signin/status"
SIGNIN_CLAIM_PATH = "/minimax-cloud/api/v1/signin/claim"
CREDIT_DETAILS_PATH = "/minimax-cloud/api/v1/credit/details"
CREDIT_PAGE_SIZE = 20
CREDIT_MAX_PAGES = 10
#: 积分账本拉到「空列表」时的重读等待秒数：刚签到上游积分入账有延迟
#: （国际站实测 ~10-20 秒，CN 站基本同步），立即快照会把空账本当「没有额度」。
CREDIT_EMPTY_RETRY_DELAY = 8

#: 签到面板日状态（magpie checkinOf）
SIGNIN_CLAIMABLE = 2
SIGNIN_CLAIMED = 3
SIGNIN_UNAVAILABLE = 4
#: claim 应答的 claim_result：1 = 本次领到，2 = 今天已领
CLAIM_OK = 1
CLAIM_ALREADY = 2

IDENTITY_PATH = "/v1/api/user/info"
WORKSPACE_PATH = "/matrix/api/v1/user/get_user_extra_info"
MEMBERSHIP_PATH = "/matrix/api/v1/commerce/get_membership_info"
#: M Plan 窗口（console 口径 + coding_plan 兜底）与套餐名
PLAN_WINDOWS_PATH = "/backend/account/token_plan/remains_percent"
PLAN_FALLBACK_PATH = "/v1/api/openplatform/coding_plan/remains"
PLAN_TITLE_PATH = ("/v1/api/openplatform/charge/combo/cycle_audio_resource_package"
                   "?biz_line=2&cycle_type=1&resource_package_type=7")

#: 额度接口被拒（= 登录失效）的账号 API 业务码：1000048「登录被拒」
ACCOUNT_REFUSED_CODE = 1000048


# ---------------------------------------------------------------------------
# 聊天（Anthropic Messages 上游）
# ---------------------------------------------------------------------------
#: Anthropic SDK 在 mcode 里的占位 key（真账号走 Authorization）
PLACEHOLDER_API_KEY = "sk-xxx"
ANTHROPIC_VERSION = "2023-06-01"
MAVIS_AGENT_ID = "main"
#: 不带会话 id 时用的固定会话（与 magpie 同：一个进程一个 id）
FALLBACK_SESSION_ID = "00000000-0000-4000-8000-000000000001"

#: 拒绝语义（额度/积分耗尽 → 429，好让池换号）；magpie QUOTA 正则
QUOTA_REFUSAL = re.compile(
    r"insufficient|balance|credit|quota|exhaust|limit|余额|积分|额度|不足|用完|上限",
    re.IGNORECASE,
)
#: Anthropic stop_reason → OpenAI finish_reason
STOP_REASON_MAP = {
    "end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
    "tool_use": "tool_calls", "refusal": "content_filter",
}

#: 内置模型表（实时清单拉不到时用；magpie MODELS）。
#: ``efforts`` 为 None = 不可调档；空元组 = 可开关但无档位。
MODELS = (
    {"id": "MiniMax-M3.1-Flash-Preview", "name": "M3.1-Flash-Preview",
     "context": 1048576, "output": 524288, "images": True,
     "efforts": ("low", "medium", "high", "xhigh", "max")},
    {"id": "MiniMax-M3", "name": "MiniMax-M3",
     "context": 1048576, "output": 524288, "images": True, "efforts": ()},
    {"id": "MiniMax-M2.7", "name": "MiniMax-M2.7",
     "context": 200000, "output": 128000, "images": False, "efforts": None},
    {"id": "MiniMax-M2.7-highspeed", "name": "MiniMax-M2.7-highspeed",
     "context": 200000, "output": 128000, "images": False, "efforts": None},
)

#: 实测真实上限（上游目录声明的 512K/128K 偏保守，端点接受 1M/512K）
VERIFIED_LIMITS = {
    "MiniMax-M3.1-Flash": (1048576, 524288),
    "MiniMax-M3.1-Flash-Preview": (1048576, 524288),
    "MiniMax-M3": (1048576, 524288),
}

#: 思考档位（reasoning_effort）→ 上游 ``output_config.effort``；none 走 disabled
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def limits_of(model_id: str, context=None, output=None) -> tuple[int, int]:
    """模型上下文/输出上限：实测值优先，其次目录声明，最后内置表。

    ``VERIFIED_LIMITS`` 只覆盖 M3 家族（上游声明保守的那批）；M2.7 的 200K/128K
    是真实上限（实测拒绝更大值），从内置表取。
    """
    verified = VERIFIED_LIMITS.get(str(model_id or ""))
    if verified:
        return verified
    for model in MODELS:
        if model["id"] == model_id:
            return (int(model["context"]), int(model["output"]))
    return (int(context or 0), int(output or 0))


def model_ids() -> tuple[str, ...]:
    return tuple(m["id"] for m in MODELS)


def supports_images(model_id: str) -> bool:
    """内置表里的图片能力（目录清单缺失时兜底）。"""
    for model in MODELS:
        if model["id"] == model_id:
            return bool(model["images"])
    return False


def apply_effort(payload: dict, level: str) -> None:
    """把 OpenAI 侧 ``reasoning_effort`` 落成上游 Anthropic 请求字段。

    mcode 的口径：档位 = 自适应思考 + ``output_config.effort``；``none`` 才是
    关闭思考（``thinking: {"type": "disabled"}``）。只认 :data:`EFFORT_LEVELS`，
    其它值（含 OpenAI 的 ``minimal``）原样丢弃——宁可不注入，也不发上游不认
    的档位（magpie variants 同语义）。
    """
    level = str(level or "").strip().lower()
    if level == "none":
        payload["thinking"] = {"type": "disabled"}
        return
    if level in EFFORT_LEVELS:
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {**(payload.get("output_config") or {}),
                                    "effort": level}
