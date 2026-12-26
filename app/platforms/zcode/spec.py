"""平台清单与代码钩子声明。

额度：上游以 token 计量，按 config.ZCODE_TOKENS_PER_CREDIT 折算积分（换算比
唯一真相源在 config，前端经模板注入同值）。Plan JWT（zcodejwttoken）不可续期。

另承载 **Edge WAF 封锁页的平台级停打**（``classify_extra`` / ``edge_held``）：
封锁是出口维度的（每账号共享出口地址），不是账号维度，状态只能放这里这类
平台包级的模块里。
"""
import re
import threading
import time

from .. import AuthFlow, PlatformSpec, QuotaSpec
from .protocol.constants import ZCODE_MODELS

SPEC = PlatformSpec(
    key="zcode",
    version="1.0.0",
    label="ZCode",
    name_prefix="ZCode",
    aliases=("z-code", "zai", "bigmodel", "glm"),
    backup_provider="zcode",
    backup_aliases=("zcode-cn", "zai", "bigmodel"),
    logo="zcode.svg",
    glyph="stat-zcode",
    add_order=50,
    token_field="zcodejwttoken",
    credential_display="jwt_expiry",
    client_class="app.platforms.zcode.client:ZCodeClient",
    proxy_module="app.platforms.zcode.proxy",
    credit_parser="app.clients.credit_parse:parse_zcode",
    account_view_hook="app.platforms.zcode.spec:account_view",
    renewable=False,
    context_fallback_env="PROXY_ZCODE_CONTEXT_LENGTH",
    quota=QuotaSpec(evidence="parsed"),
    static_models=tuple(ZCODE_MODELS),
    routers=("app.platforms.zcode.router",),
        auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/zcode/start",
        poll="/api/oauth/zcode/poll",
        interval=3000,
        hint="1. 已在新窗口打开 ZCode 授权页（若被拦截，点击下方链接）。<br>"
             "2. 用 z.ai 账号完成登录并授权，本窗口会自动检测并保存凭证。<br>"
             "3. 授权同时会兑换 API Key（额度用尽时的回退通道），稍等片刻即可。",
        reauth_hint="将打开 ZCode 授权页重新登录，完成后自动用新凭证覆盖该账号，"
                    "<b>不会新建账号</b>，原分组、备注名与启用状态均保留。授权同时会重新兑换 API Key。",
    ),
    extra={"claimGift": True, "jwtRow": True, "quotaTokenSub": True},
    classify_extra="app.platforms.zcode.spec:classify_extra",
    # Plan 通道每账号 3 并发位（上游 magpie DEFAULT_CONCURRENCY=3，3008/3009/3010
    # 忙码即并发位没轮到）。按 3 预留调度，等忙码习得再动态收窄（未实现）。
    max_concurrency=3,
)


def account_view(a: dict) -> dict:
    """树账号行：Plan JWT 到期时间（该 JWT 通常不带 exp，未声明属正常）。"""
    from ..base import creds_of
    from .protocol import oauth as zcode_oauth
    cred = creds_of(a)
    exp = zcode_oauth.jwt_expiry(cred.get("zcodejwttoken") or "")
    return {"zcode_jwt_expires_at": exp or cred.get("expiresAt") or None}


# ── Edge WAF 封锁页 → 平台级停打 3 分钟 ────────────────────────────────────
# 上游 magpie index.mjs:2043 EDGE_PAGE / 2061 EDGE_HOLD：ZCode 的阿里云边缘
# 防火墙按**出口 IP** 拦截（通常 405 + 空洞 HTML：无 "code":3012、无
# "unusual activity" 文本，与账号级风控 3012 区分开）。README 41-48 给出动机：
# 每账号共享出口地址，封锁期间继续敲只会让防火墙继续计数（封锁约 7 分钟，
# plugins#649/#369 实证）。故命中后 zcode.z.ai 的请求**平台级**（不分账号）
# 停打 3 分钟，期间本地快速失败、不发网络请求；3 分钟后的第一个请求再真实
# 探测。hold 是进程内存时间戳（服务重启即复位），与上游 edge.until 同构；
# API Key 通道（api.z.ai）不受影响。
EDGE_PAGE = re.compile(r"errors\.aliyun\.com|<html", re.IGNORECASE)
# 上游 START_REFUSED（index.mjs:2044）：带这些文本的是**账号级**风控 3012，
# 账号判定走 pool.classify 的 3012 分支，不能误标平台 hold。
_START_REFUSED = re.compile(
    r"unusual activity|request has been blocked|\"code\"\s*:\s*\"?3012\b",
    re.IGNORECASE)
EDGE_HOLD_SECONDS = 3 * 60

_edge_lock = threading.Lock()
_edge_until = [0.0]     # list 包一层：函数内赋值免 global（与 billing._rate_limit_until 同款）


def is_edge_block_page(status: int, body: str) -> bool:
    """判定 (status, body) 是否上游 Edge WAF 封锁页（只判定，不落任何状态）。

    封锁页 = status>=400 且响应体是防火墙拦截页（errors.aliyun.com 或 HTML），
    且**不是**验证码挑战（挑战页也可能是 HTML，语义必须留给既有验证码链路）
    与 3012 账号风控（见 _START_REFUSED）。
    """
    if status < 400:
        return False
    text = body or ""
    low = text.lower()
    if "captcha" in low or "verify" in low:
        return False        # 验证码挑战：走既有验证码语义，不当封锁页
    if _START_REFUSED.search(text):
        return False        # 账号级风控 3012：交回中央业务码表
    return bool(EDGE_PAGE.search(text))


def mark_edge_blocked() -> None:
    """命中封锁页：整平台停打 zcode.z.ai 至 now + EDGE_HOLD_SECONDS（顺延式）。"""
    with _edge_lock:
        _edge_until[0] = max(_edge_until[0], time.time() + EDGE_HOLD_SECONDS)


def edge_held() -> bool:
    """当前是否处于封锁 hold 期（期间请求应本地快速失败，不发网络请求）。"""
    with _edge_lock:
        return time.time() < _edge_until[0]


def edge_hold_message() -> str:
    """hold 期快速失败的错误文案（带剩余恢复分钟数）。"""
    with _edge_lock:
        remain = _edge_until[0] - time.time()
    minutes = max(1, int(remain // 60) + (1 if remain % 60 > 0 else 0))
    return (f"出口被临时封锁（上游防火墙拦截页），已暂停请求 zcode.z.ai，"
            f"约 {minutes} 分钟后自动恢复")


def classify_extra(status: int, body: str) -> str | None:
    """平台私有业务码判定钩子（pool.classify 在中央业务码表之前调用）。

    Edge WAF 封锁页判定（上游 index.mjs:2043/2061 + README 41-48）：命中即
    标记平台级 3 分钟 hold（``mark_edge_blocked``），随后的请求在反代发送前
    （service 层）与签到/领取/额度层（billing._request）本地快速失败；当前
    账号按限流短档（``ERR_SOFT_RATE``）短冷却——封锁是出口维度的，凭证没坏，
    短冷却到点后配合 hold 自然恢复「约 3 分钟一探」的节奏，不会把账号错杀成
    登录失效或 2h 风控。
    """
    if not is_edge_block_page(status, body):
        return None
    mark_edge_blocked()
    from ...services.proxy import pool     # 延迟导入：避免注册表装载期拉起反代层
    return pool.ERR_SOFT_RATE


# ── 忙码持续撞墙 → 平台级停打（busyHold，上游 magpie 同名机制）─────────────
# 上游 index.mjs:2230-2277 实证链路：出口持续 ~18 req/min、在途 ~10 路打 3 路
# 上限的账号，3008 持续出现后 3-7.5 分钟内边缘防火墙 405 封整个出口 IP（1-2h）。
# 重问节奏（1s/2s）吸收掉 ~90% 的忙码，所以「重问打满仍忙」的剩余事件是饱和
# 信号：1 分钟内累计 N 次 → 整平台停打 BUSY_HOLD 3 分钟（本地快速失败 429，
# 不发网络请求），让出口冷却、防火墙不计数。命中过 busyHold 的请求不计入
# （hold 自身的 429 与 hold 后的首批撞墙不能反复续期 hold）。hold 只管 Plan
# 通道（zcode.z.ai）；API Key 通道（api.z.ai）是另一台主机，永不受 hold
# （上游 README 48 "on api.z.ai, is never held"）。签到/额度读数也不受 hold
# ——只有模型请求需要让路。
BUSY_N = 5                # 1 分钟窗口内的持续撞墙次数阈值（上游 BUSY_N）
BUSY_WINDOW = 60.0        # 滑动窗口秒数（上游 BUSY_WINDOW 60_000ms）
BUSY_HOLD_SECONDS = 3 * 60

_busy_lock = threading.Lock()
_busy_hits: list[float] = []
_busy_until = 0.0


def busy_held() -> bool:
    """当前是否处于忙码停打 hold 期（Plan 通道模型请求应本地快速失败）。"""
    with _busy_lock:
        return time.time() < _busy_until


def note_busy_cap() -> None:
    """记录一次「重问打满仍忙」的持续撞墙；窗口内够 N 次则武装平台级 hold。

    只做计数与武装，不判定单次忙码（忙码识别在 proxy 的重问循环里）：
    hold 生效期间的事件不计入（不能被自己的 429 续期），武装后清窗。
    """
    global _busy_until
    now = time.time()
    with _busy_lock:
        if now < _busy_until:
            return              # hold 生效中：本次撞墙不计（防自我续期）
        _busy_hits.append(now)
        while _busy_hits and now - _busy_hits[0] > BUSY_WINDOW:
            _busy_hits.pop(0)
        if len(_busy_hits) >= BUSY_N:
            _busy_until = now + BUSY_HOLD_SECONDS
            _busy_hits.clear()


def busy_hold_message() -> str:
    """hold 期快速失败的错误文案（带剩余恢复秒数，429 语义带 Retry-After 用）。"""
    with _busy_lock:
        remain = max(1, int(_busy_until - time.time()))
    return (f"ZCode 并发撞墙过于频繁（{BUSY_N} 次/分钟仍忙），已暂停 Plan 通道请求 "
            f"{BUSY_HOLD_SECONDS // 60} 分钟以保护出口（上游防火墙会封持续超载的地址），"
            f"约 {remain} 秒后自动恢复；可先改用其它平台或 API Key 通道")
