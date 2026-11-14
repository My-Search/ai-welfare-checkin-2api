"""ZCode 上游常量收口。

模块代码禁止再硬编码上游 URL / 版本号 / 判定关键字，一律 import 本模块。
值来自两个参考项目的源码实证：

- ``三方项目参考`` 同级的 ``zcode2api``（app/constants.py）与 ``zcode-switch``
  （src-tauri/src/quota.rs）实测。
- 关键风险点：上游按**客户端版本门槛**投放活动套餐，钉旧版会让
  ``billing/preview`` 恒空（ineligible）。发现 preview 空先核对
  ``CLIENT_APP_VERSION`` 是否落后于官方现行版。
"""

# ── 上游 origin ──────────────────────────────────────────────────────────────
ZCODE_ORIGIN = "https://zcode.z.ai"          # Plan 通道 + billing + OAuth
ZAI_API_ORIGIN = "https://api.z.ai"          # API Key 通道 + 业务 token 交换
BIGMODEL_ORIGIN = "https://open.bigmodel.cn"  # 智谱开放平台

# ── OAuth（CLI server-mediated，headless 友好）───────────────────────────────
OAUTH_CLI_INIT_URL = f"{ZCODE_ORIGIN}/api/v1/oauth/cli/init"
OAUTH_CLI_POLL_URL = f"{ZCODE_ORIGIN}/api/v1/oauth/cli/poll"   # + /{flow_id}
OAUTH_TOKEN_URL = f"{ZCODE_ORIGIN}/api/v1/oauth/token"
# OAuth access_token → 业务 JWT（ZCode 用的 zcodejwttoken）
ZAI_BUSINESS_LOGIN_URL = f"{ZAI_API_ORIGIN}/api/auth/z/login"

# ── 对话（Plan 通道，需验证码）──────────────────────────────────────────────
PLAN_MESSAGES_URL = f"{ZCODE_ORIGIN}/api/v1/zcode-plan/anthropic/v1/messages"
# API Key 回退通道（免验证码）
ZAI_ANTHROPIC_URL = f"{ZAI_API_ORIGIN}/api/anthropic/v1/messages"
BIGMODEL_ANTHROPIC_URL = f"{BIGMODEL_ORIGIN}/api/anthropic/v1/messages"

# ── 计费 / 额度 ─────────────────────────────────────────────────────────────
BILLING_BASE = f"{ZCODE_ORIGIN}/api/v1/zcode-plan"
BILLING_BALANCE_PATH = "/billing/balance"
BILLING_CURRENT_PATH = "/billing/current"
BILLING_PREVIEW_PATH = "/billing/preview"
BILLING_CLAIM_PATH = "/billing/claim"

# ── v3.17 可领套餐发现源：marketing/touch banner feed ──────────────────────
# 桌面端 v3.17 起「old preview polling is gone」，可领套餐（WEEKEND /
# GLOBAL BUILD 等 banner 专属）只出现在 feed 的 deliveries 里，按钮 action
# 形如 {"type":"claim_zcode_plan","args":{"plan_id":…}}。seq 是客户端自进程
# 启动起的 feed 请求计数（仅供服务端日志定位，不改变投放判断），一轮签到
# 只问一次（magpie packages/zcode 0.1.50 index.mjs:758-838）。
MARKETING_TOUCH_PATH = "/api/v1/marketing/touch"
CLAIM_ACTION = "claim_zcode_plan"

# ── 免鉴权客户端配置（验证码 scene/region/prefix 的来源）────────────────────
CLIENT_CONFIGS_URL = f"{ZCODE_ORIGIN}/api/v1/client/configs"

# ── 官方更新 manifest（最新版本号的权威来源）───────────────────────────────
# 与官方桌面端检查更新同一端点（app.asar 实证：stable→channel=1、preview→3；
# platform 形如 windows-x86_64 / darwin-aarch64）。响应 YAML 首行
# ``version: x.y.z``。⚠️ GitHub 仓库（zai-org/ZCode）tags 落后于闭源桌面端，
# 不能当版本源。
RELEASES_MANIFEST_URL = f"{ZCODE_ORIGIN}/api/v1/releases/electron/manifest"

# ── 激活上报（活动套餐投放的资格信号）──────────────────────────────────────
EVENT_REPORT_URL = f"{ZCODE_ORIGIN}/api/v1/event/report"
ACTIVATION_ELEMENTS = ("app_launch", "app_daily_active")

# ── 客户端版本（bill 族动态跟官方 manifest；此值仅作兜底与聊天着装基准）──────
# 2026-11-04 起 ZCode 桌面端 v3.17 把「可领套餐发现」从 billing/preview 换成
# marketing/touch banner feed，且该 feed 与 claim 都按 X-ZCode-App-Version 卡
# 投放：钉在 3.16.3 时 feed 恒空、claim 全员 1004（magpie packages/zcode
# 0.1.50 的 11-04 六账号实证，换 3.17.2 后领取成功）。
# 2026-11-14 实证：官方桌面端已升 3.18.2，钉死 3.17.2 的 claim 被拒（用户
# 报告「官方客户端升级后领不了」）——bill 族（feed/preview/claim/balance/
# configs/activation）改由 ``billing.billing_app_version`` 动态跟随官方
# manifest（双通道 6h 缓存），本值降级为 manifest 不可达时的兜底 + 聊天着装
# 基准（聊天 3.17.2 校准过，勿跟版；magpie 0.1.61 聊天亦钉 3.17.2）。
CLIENT_APP_VERSION = "3.17.2"
# preview 兜底探测的高版本候选（仅影响 preview 的 app_version 参数与对应请求
# 头；manifest 不可达时仍以 CLIENT_APP_VERSION 为准）。
APP_VERSION_FALLBACKS = ("3.30.0", "3.20.0")
USER_AGENT = f"ZCode/{CLIENT_APP_VERSION}"
BILLING_TITLE = "Z Code@electron"
RELEASE_CHANNEL = "stable"
HTTP_REFERER = "https://zcode.z.ai"
ANTHROPIC_VERSION = "2023-06-01"
X_ZCODE_AGENT = "glm"

# 无账号路径（billing 自检等）的伪装平台：官方桌面端形态。
# 有账号时 X-Platform 一律跟该号 DeviceProfile 走（一号一台）。
CLIENT_PLATFORM = "darwin-arm64"

# ── 验证码 ─────────────────────────────────────────────────────────────────
# 请求头（与 claim / Plan 通道对话成对下发，缺失易 3007）
CAPTCHA_HEADER = "X-Aliyun-Captcha-Verify-Param"
CAPTCHA_REGION_HEADER = "X-Aliyun-Captcha-Verify-Region"
# region 头的备用名（TraeSign 2026-10-23 在用并实测可用；两参考项目用上行主名。
# claim 时两个名字都带上，上游读哪个都能对上）
CAPTCHA_REGION_HEADER_ALT = "Verify-Region"
# client/configs 拉取失败时的兜底（region 实测线上为 cn）
CAPTCHA_DEFAULTS = {"enabled": True, "prefix": "no8xfe", "region": "cn",
                    "sceneId": "11xygtvd"}

# ── 模型 ───────────────────────────────────────────────────────────────────
# 上游模型名大小写敏感（``GLM-5.3`` / ``GLM-5-Turbo``），小写别名在此归一。
MODEL_NAME_MAP = {
    "glm-5.3-flash": "GLM-5.3-Flash",
    "glm-5.3": "GLM-5.3",
    "glm-5.2": "GLM-5.2",
    "glm-5-turbo": "GLM-5-Turbo",
    "glm-turbo": "GLM-5-Turbo",
    "glm-5.1": "GLM-5.1",
    "glm-4.7": "GLM-4.7",
}
# 静态兜底模型表（无账号 / 拉取失败时公告）
ZCODE_MODELS = ["GLM-5.3", "GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo",
                "GLM-5.1", "GLM-4.7"]
ZCODE_DEFAULT_MODEL = "GLM-5.3"
# 上游 max_tokens 合法区间（超限报 400 code 1210）
MAX_TOKENS_LIMIT = 131072

# ── 被拒信号 → 账号动作 ────────────────────────────────────────────────────
# 额度耗尽
EXHAUST_HTTP_STATUSES = (402,)
EXHAUST_KEYWORDS = ("quota", "insufficient", "balance", "exhaust", "额度", "余额不足")
# 验证码挑战：HTTP 403 + 文案，或 HTTP 400/403 + body {"code":3007}
# 403 不得无条件判登录失效：必须先排除验证码挑战，否则一次人机校验续期
# 就把账号错杀成「登录已失效」。
CAPTCHA_BODY_MARKERS = ('"code":3007', '"code": 3007')
# 风控「unusual activity」（HTTP 405 承载，业务码 3012）
RISK_CONTROL_HTTP_STATUSES = (405,)
RISK_CONTROL_MARKERS = ('"code":3012', '"code": 3012', "unusual activity")
# 业务码语义（billing 族与账号状态判定共用）
BIZ_AUTH_FAIL = (401, 1006)          # 凭证失效
BIZ_QUOTA_EXHAUSTED = (1005,)
BIZ_RATE_LIMITED = (3002, 3008, 3009, 3010)
# 「并发位没轮到」的忙码（上游 BUSY_CODES，0.1.61 L2059：3008 user / 3009 model
# 并发超限 + 3010）——不是额度用尽（1113/1005）也不是限流（1302/1303），官方
# 客户端对它们隔 1s/2s 重问同字节请求后放弃（BUSY_WAITS，L2061-2067）
BIZ_BUSY = (3008, 3009, 3010)
BIZ_SECURITY_REJECT = (3007,)
BIZ_PARAM = (3001, 3006, 3102)
BIZ_SERVER = (2007,)


def biz_code(body) -> int:
    """从响应体取业务码并归一为 int；缺失/非数字返回 -1。

    ⚠️ 与 ``business_ok`` 的区别：这里把「缺失」也记成 -1（便于日志与状态判定），
    而 ``business_ok`` 把「缺失」当成功（上游部分端点不带 code）。
    """
    if not isinstance(body, dict):
        return -1
    code = body.get("code")
    if code is None:
        return -1
    try:
        return int(code)
    except (TypeError, ValueError):
        return -1


def business_ok(code) -> bool:
    """上游业务码是否表示成功。

    ⚠️ **不是只有 0**：z.ai 的 ``api/auth/z/login`` 实测返回 ``code: 200
    "Operation successful"``（真实账号 2026-10-04 实证），billing 族同样可能用
    200。判定对齐参考实现：**缺 code / 0 / 200 都算成功**。

    曾因只认 0，把成功的业务凭证兑换误判成失败（表现为「续期被上游拒绝
    （code=200 Operation successful）」），并连带让登录时的 API Key 兑换静默失败。
    """
    if code is None:
        return True
    try:
        return int(code) in (0, 200)
    except (TypeError, ValueError):
        return False
