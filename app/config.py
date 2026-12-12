import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool) -> bool:
    """环境变量按布尔解析：0/false/no/off/空 视为 False，其余为 True。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")

# 数据文件
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
AUTHS_DIR = Path(os.environ.get("AUTHS_DIR", BASE_DIR / "auths"))
LOG_DIR = Path(os.environ.get("LOG_DIR", BASE_DIR / "logs"))
for _d in (DATA_DIR, AUTHS_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.environ.get("DB_PATH", DATA_DIR / "checkin.db"))

# 外部平台插件（插件中心「本地安装 / GitHub 安装」的落盘位置）。
# 放 DATA_DIR 下随数据卷持久化：镜像重建不丢，卸载即删目录。
EXT_PLUGINS_DIR = Path(os.environ.get("EXT_PLUGINS_DIR", DATA_DIR / "plugins"))
EXT_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)

# 安全
SECRET_KEY = os.environ.get("SECRET_KEY", "") or None   # None -> 自动生成并持久化
SESSION_TTL_HOURS = int(os.environ.get("SESSION_TTL_HOURS", "168"))  # 会话有效期，默认 7 天

# GitHub 安装插件的可选令牌：私有仓库 / 放宽 API 限流。留空只用匿名下载。
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()

# 会话 Cookie 是否带 Secure 标志（只经 HTTPS 发送）。
# 默认「自动」：请求本身是 HTTPS 时才加，明文 HTTP 部署（本机/局域网直连）
# 加了会让浏览器完全不回传 Cookie，等于登录失效。反代终止 TLS 的场景由
# COOKIE_SECURE=1 显式开启（反代需转发 X-Forwarded-Proto）。
# 取值：auto（默认）| 1/true（强制开）| 0/false（强制关）
_COOKIE_SECURE_RAW = os.environ.get("COOKIE_SECURE", "auto").strip().lower()
COOKIE_SECURE = _COOKIE_SECURE_RAW not in ("0", "false", "no", "off")
COOKIE_SECURE_AUTO = _COOKIE_SECURE_RAW in ("", "auto")

# 是否给响应加 HSTS 头（Strict-Transport-Security）。仅在确定全站 HTTPS 时开启，
# 否则浏览器会把后续 http:// 访问也强制升级，明文部署会直接打不开。
HSTS_ENABLED = _env_bool("HSTS_ENABLED", False)

# 是否把明文 HTTP 请求 302 跳转到 HTTPS（反代场景由反代自己做更稳妥，这里作为兜底）。
HTTPS_REDIRECT = _env_bool("HTTPS_REDIRECT", False)

# 服务自身直接终止 TLS（不经反代）。填证书/私钥路径即启用，uvicorn 直接以
# https 监听；留空则维持 HTTP（由反代做 TLS 终止）。
# 这是「无反向代理也能安全暴露」的路径：备份口令、登录密码、账号凭证都在
# 浏览器 ↔ 本服务之间明文过网，只有 TLS 能整体覆盖。
TLS_CERTFILE = os.environ.get("TLS_CERTFILE", "").strip()
TLS_KEYFILE = os.environ.get("TLS_KEYFILE", "").strip()

# 导入/导出是否强制加密传输（HTTPS）。**默认关闭**：常见部署是「反代/CDN
# 终止 TLS」，容器内的 uvicorn 只看得到明文 HTTP + 非回环对端，无法自证
# 外层已加密，误拒不等于安全，反而会把浏览器明明是 https 的正常用户挡在
# 门外。需要加固时（例如把 8765 公网明文直暴露）显式设 BACKUP_REQUIRE_TLS=1：
# 届时仅接受 HTTPS（uvicorn 可信判定）或白名单回环直连，其余明文请求一律
# 400 拒绝，伪造 X-Forwarded-Proto 也不能绕过。
BACKUP_REQUIRE_TLS = _env_bool("BACKUP_REQUIRE_TLS", False)

# 本机直连（回环地址）白名单：明文访问这些地址时不判为「不安全链路」。
# 逗号分隔，按 IP/CIDR 匹配远端地址。
BACKUP_TRUSTED_PLAINTEXT_HOSTS = os.environ.get(
    "BACKUP_TRUSTED_PLAINTEXT_HOSTS", "127.0.0.0/8,::1")

# 签到调度
# 默认每天 3 次：07:00 / 14:00 / 18:00（一条 cron 用小时列表表达多时段）。
# 每个时段各自独立随机偏移、各自最多执行一次；改这里即改「新用户默认值」，
# 已保存过设置的用户不受影响（网上设置页可自行修改）。
CHECKIN_SCHEDULE = os.environ.get("CHECKIN_SCHEDULE", "0 7,14,18 * * *")
# 随机偏移（分钟）：在每个时段的 cron 时间基础上随机提前（负）/延后（正），
# 0 表示不随机。默认提前 30 分钟内随机。随机量按「(日期, 时段)」确定性生成，
# 同一时段当天固定，容器重启不会改变当天已定的时刻。
try:
    CHECKIN_SCHEDULE_OFFSET = int(os.environ.get("CHECKIN_SCHEDULE_OFFSET", "-30"))
except ValueError:
    CHECKIN_SCHEDULE_OFFSET = -30
TZ_NAME = os.environ.get("TZ", "Asia/Shanghai")

# Token 临期刷新余量（秒）：默认平台统一用这个窗口；AutoClaw 等短寿命 token
# 在客户端里用更窄的 refresh_margin 覆盖（见 app/clients/autoclaw.py）。
REFRESH_MARGIN = 24 * 3600

# Token 保活巡检间隔（小时）：后台线程每轮遍历**全部**账号（含禁用），
# accessToken 进入临期窗口才用 refreshToken 换新并落库，保证禁用账号
# 重新启用时登录仍有效。设为 0 关闭巡检。
TOKEN_KEEPALIVE_HOURS = int(os.environ.get("TOKEN_KEEPALIVE_HOURS", "6"))

# 保活线程唤醒间隔（分钟）：巡检对健康账号零网络请求，但 AutoClaw 的
# accessToken 只有 24h、临期窗口仅 5 分钟，且需要每小时强制轮换
# refreshToken，6 小时一轮会必然漏掉窗口。实际间隔取
# min(TOKEN_KEEPALIVE_HOURS, 本值)，即本值只能让巡检更频繁，不会更稀疏。
TOKEN_KEEPALIVE_TICK_MINUTES = int(
    os.environ.get("TOKEN_KEEPALIVE_TICK_MINUTES", "10"))

# 日志保留天数（默认值）：超过保留期的签到日志与反代调用日志由后台定时任务
# 清理。用户可在「设置 → 日志清理」中按用户覆盖；0 表示永不清理。
try:
    LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "1"))
except ValueError:
    LOG_RETENTION_DAYS = 1

# 额度全量刷新的并发数。串行刷新在账号多时（如刚导入几十个）耗时过长，
# 前端会误以为"额度刷不出来"；提高到 4 并发可在不触发平台风控的前提下大幅缩短耗时。
QUOTA_REFRESH_WORKERS = int(os.environ.get("QUOTA_REFRESH_WORKERS", "4"))

# Trae OAuth 本地回调服务。
# Trae 授权页校验回调地址，必须与官方客户端/auto-checkin-master 相同：
# http://127.0.0.1:18080/authorize 。Docker 部署时 HOST 设 0.0.0.0 并映射端口。
TRAE_CALLBACK_HOST = os.environ.get("TRAE_CALLBACK_HOST", "127.0.0.1")
TRAE_CALLBACK_PORT = int(os.environ.get("TRAE_CALLBACK_PORT", "18080"))

# ---------------------------------------------------------------------------
# OpenAI 兼容反代
# ---------------------------------------------------------------------------
# 是否启用 /v1 反代接口
PROXY_ENABLED = _env_bool("PROXY_ENABLED", True)
# 是否强制校验 API Key（关闭后任何请求都放行，仅建议本机调试）
PROXY_REQUIRE_KEY = _env_bool("PROXY_REQUIRE_KEY", True)
# 模型名未带平台前缀时的默认平台（workbuddy | trae）
PROXY_DEFAULT_PLATFORM = os.environ.get("PROXY_DEFAULT_PLATFORM", "workbuddy").strip().lower()
# 上游请求超时（秒）：短请求总超时；流式仅限制首字节
PROXY_TIMEOUT = int(os.environ.get("PROXY_TIMEOUT", "120"))
# 出站 HTTP 默认 User-Agent。参考实现统一用 undici：AutoClaw 国际版的阿里云
# 边缘会把 httpx/urllib 的默认 UA 判成异常请求，直接回 405（punish-loc: keepper）。
# 平台客户端自己设置的 UA 优先，这里只兜底没设 UA 的请求。
UPSTREAM_USER_AGENT = (os.environ.get("UPSTREAM_USER_AGENT", "undici").strip()
                       or "undici")
# 流式请求的「空闲读超时」（秒）：不限制整条流的时长（长回答可以跑很久），
# 只限制两个数据块之间的等待。上游返回 200 后静默（网关黑洞 / 内容过滤挂起）
# 时按此超时中断，避免请求永久挂起（表现为页面卡死、只能重启服务）。
# 0 表示关闭（回到旧行为：一直等）。
try:
    PROXY_STREAM_IDLE_TIMEOUT = int(os.environ.get("PROXY_STREAM_IDLE_TIMEOUT", "180"))
except ValueError:
    PROXY_STREAM_IDLE_TIMEOUT = 180

# 各平台上下文窗口大小（token），下游客户端通过 /v1/models 的 context_length
# 字段读取此值并按窗口使用上下文。
# Trae：上游 get_detail_param 会下发真实窗口（官方模型 dev=200000 左右，
# custom_model_1M 系为 1000000），catalog 优先用它；这里只是**上游没给时**
# 的兜底值（默认 200000，与官方模型 dev 窗口一致）。
# WorkBuddy：透传上游 maxInputTokens。
# 设为 0 表示使用该平台的默认值（catalog.py 内的硬编码兜底）。
PROXY_TRAE_CONTEXT_LENGTH = int(os.environ.get("PROXY_TRAE_CONTEXT_LENGTH", "200000"))
PROXY_WORKBUDDY_CONTEXT_LENGTH = int(os.environ.get("PROXY_WORKBUDDY_CONTEXT_LENGTH", "0"))
# WorkBuddy 国际版（www.workbuddy.ai）：与国内版同构，上游同样下发 maxInputTokens；
# 此处只是上游没给时的兜底（0 = 用 catalog 内默认值）。
PROXY_WORKBUDDY_INTL_CONTEXT_LENGTH = int(
    os.environ.get("PROXY_WORKBUDDY_INTL_CONTEXT_LENGTH", "0"))
# OpenCode Zen：上游清单不下发窗口字段，按保守值公告（128K）——低估只让下游
# 提前截断，虚高会让客户端塞爆被上游拒。确认真实窗口后用环境变量覆盖；
# 设 0 退回 catalog.DEFAULT_CONTEXT_LENGTH（1M，不推荐）。
PROXY_ZEN_CONTEXT_LENGTH = int(os.environ.get("PROXY_ZEN_CONTEXT_LENGTH", "131072"))

# Qoder：上游 /model/list 的 context_config.token_count 会下发真实窗口，
# catalog 优先用它；此处为**上游没给时**的兜底值（模板 max_input_tokens 为
# 180000，取相近的 200000 与 Trae 官方模型一致）。
PROXY_QODER_CONTEXT_LENGTH = int(os.environ.get("PROXY_QODER_CONTEXT_LENGTH", "200000"))

# Trae MAX（长上下文）模式：向上游声明完整上下文窗口，按「长上下文」能力计费。
#
# ⚠️ 上游 `get_detail_param` 的 `context_window_tokens` 实测几乎只下发 `dev`
# 键（官方模型 200000），MAX 的真实可用上下文远大于它（实测单请求 900K
# tokens 正常返回、1.1M 报 4026 上下文超限）。**沿用 dev 值声明会把上下文
# 压到 200K/168K**——这就是「反代上下文很小」的根因；桌面端开 MAX 时同样把
# `prompt_max_tokens` 声明为 936000（远高于模型 dev 值），故这里按下面的
# MAX 声明值上报，而不是沿用上游 dev。
#
# all  = 所有 Trae 模型都开（默认；MAX 参数上游实测对各主流模型均接受）
# auto = 仅当请求上下文已超过 dev 窗口时才开（省积分，超长会话才走 MAX）
# off  = 一律不加 MAX 参数（退回 dev 窗口，上下文会被截到 200K）
PROXY_TRAE_MAX_MODE = os.environ.get("PROXY_TRAE_MAX_MODE", "all").strip().lower()
if PROXY_TRAE_MAX_MODE not in ("all", "auto", "off"):
    PROXY_TRAE_MAX_MODE = "all"
# 判定「已超过 dev 窗口」的阈值系数（auto 模式）：估算 token 数超过
# dev_window * 该系数 时启用 MAX。低于 1.0 留出估算误差余量。
try:
    PROXY_TRAE_MAX_MODE_RATIO = float(
        os.environ.get("PROXY_TRAE_MAX_MODE_RATIO", "0.9"))
except ValueError:
    PROXY_TRAE_MAX_MODE_RATIO = 0.9
# MAX 模式下向上游声明 / 向 /v1/models 上报的上下文窗口与 prompt 上限（token）。
# 默认取桌面端实测声明值（prompt_max_tokens=936000）与上游实测上限（~1M）。
# 上游对超限请求回 4026（context length exceeded），若发现某模型被拒可下调。
PROXY_TRAE_MAX_WINDOW = int(os.environ.get("PROXY_TRAE_MAX_WINDOW", "1000000"))
PROXY_TRAE_MAX_PROMPT_TOKENS = int(
    os.environ.get("PROXY_TRAE_MAX_PROMPT_TOKENS", "936000"))

# ZCode：上游不单独下发上下文窗口，按旗舰模型 GLM-5.3 的公开窗口公告（200K）。
# 设 0 退回 catalog.DEFAULT_CONTEXT_LENGTH（1M，不推荐：虚高会被上游拒）。
PROXY_ZCODE_CONTEXT_LENGTH = int(os.environ.get("PROXY_ZCODE_CONTEXT_LENGTH", "200000"))

# ZCode 激活事件上报（活动套餐投放疑似以当日激活信号为资格）。领取前
# best-effort 上报 app_launch / app_daily_active；关闭即不上报。
ZCODE_ACTIVATION_REPORT = _env_bool("ZCODE_ACTIVATION_REPORT", True)

# ZCode 自动领取（签到/调度时发现可领套餐即自动 claim）。⚠️ 2026-10-24 实证：
# 通过 API 领取活动套餐后，该账号的 messages 通道会被上游账号级风控立即拦截
# （405/3012 unusual activity；billing 与官方客户端不受影响）——即「领了积分
# 反代用不了」。设 ZCODE_AUTO_CLAIM=0 可让签到只「发现」不「领取」。
ZCODE_AUTO_CLAIM = _env_bool("ZCODE_AUTO_CLAIM", True)

# ---------------------------------------------------------------------------
# WorkBuddy 国际版（www.workbuddy.ai）
# ---------------------------------------------------------------------------
# 每日活跃（签到）用的对话模型。上游把它标为免费档（credits x0.00），跑它不消耗
# 积分，也是**账号额度耗尽时唯一还能调通的档位**（实测免费额度用尽后
# deepseek-v4.1-flash / hy3 仍 200，glm-5.2 / gpt-5.6-luna 直接 429）。
# 所以别随便换成收费模型：换了之后没额度的账号连每日活跃都跑不动。
# 上游改名/下线时改这个环境变量即可，不用动代码。
WBINTL_DAILY_MODEL = os.environ.get("WBINTL_DAILY_MODEL", "deepseek-v4.1-flash").strip() \
    or "deepseek-v4.1-flash"

# 国际版没有每日签到接口：它的「签到」= 每日活跃对话（官方口径 30/50 积分），
# 且**只有真跑完一次网页端云 agent 会话**才计入活跃。关掉这个开关就退化为
# 「只发一条桌面身分对话」——不会拿到活跃积分，仅用于沙箱链路不可用的环境。
WBINTL_DAILY_WEB = _env_bool("WBINTL_DAILY_WEB", True)
# 网页会话单轮等待上限（秒）：沙箱要等 agent 把话说完，官方客户端同样等得比较久。
WBINTL_WEB_TURN_TIMEOUT = int(os.environ.get("WBINTL_WEB_TURN_TIMEOUT", "120"))

# ZCode 上游额度以 **token** 计量，而其它平台以「积分」计量。为在**统计块/账号树**
# 里与其它平台同口径展示，按「1 积分 ≈ N Token」把 token 折算成积分
# （`credits = tokens / N`）。这是**平台内部展示口径**，不用于与其它平台真实比价。
# 唯一真相源：后端 `quota_service.summary` 用它把 zcode 折算后计入总积分；
# 前端经模板 `window.ZCODE_TOKENS_PER_CREDIT` 注入，保证两侧永远一致。
try:
    ZCODE_TOKENS_PER_CREDIT = float(os.environ.get("ZCODE_TOKENS_PER_CREDIT", "31874"))
except ValueError:
    ZCODE_TOKENS_PER_CREDIT = 31874.0
if ZCODE_TOKENS_PER_CREDIT <= 0:
    ZCODE_TOKENS_PER_CREDIT = 31874.0



# ---------------------------------------------------------------------------
# 插件市场（统一目录 + 运行时适配）
# ---------------------------------------------------------------------------
# 插件子系统数据（市场目录、Magpie 运行时、WASM 宿主）都落 DATA_DIR 下，
# 随数据卷持久化。目录名沿用 plugin_market，避免已有本机数据搬迁。
PLUGIN_MARKET_DIR = Path(os.environ.get("PLUGIN_MARKET_DIR",
                                        DATA_DIR / "plugin_market"))

# 目录缓存有效期（秒）。Magpie / GitHub 都是公开源，失败时回退旧缓存。
try:
    PLUGIN_MARKET_CACHE_TTL = int(
        os.environ.get("PLUGIN_MARKET_CACHE_TTL", str(6 * 3600)))
except ValueError:
    PLUGIN_MARKET_CACHE_TTL = 6 * 3600

# Magpie 官方分发索引：dist 分支的 index.json（tgz + sha512），以及包元数据
# registry.json（providers / 官方推荐标记 / 多语言简介）。两者都可被镜像
# 覆盖；索引地址的父目录同时作为 tgz 的下载基址。
PLUGIN_MARKET_MAGPIE_INDEX = os.environ.get(
    "PLUGIN_MARKET_MAGPIE_INDEX",
    "https://raw.githubusercontent.com/magpie-community/plugins/dist/index.json"
).strip()
PLUGIN_MARKET_MAGPIE_REGISTRY = os.environ.get(
    "PLUGIN_MARKET_MAGPIE_REGISTRY",
    "https://raw.githubusercontent.com/magpie-community/plugins/main/registry.json"
).strip()
# CDN 兜底：raw.githubusercontent 在部分网络不可达时改走 Agent2API 的社区镜像。
PLUGIN_MARKET_MAGPIE_INDEX_FALLBACK = os.environ.get(
    "PLUGIN_MARKET_MAGPIE_INDEX_FALLBACK",
    "https://cdn.agent2api.dev/agent2api/feeds/community/distribution.json"
).strip()
PLUGIN_MARKET_MAGPIE_REGISTRY_FALLBACK = os.environ.get(
    "PLUGIN_MARKET_MAGPIE_REGISTRY_FALLBACK",
    "https://cdn.agent2api.dev/agent2api/feeds/community/registry.json"
).strip()
PLUGIN_MARKET_MAGPIE_DIST_BASE = os.environ.get(
    "PLUGIN_MARKET_MAGPIE_DIST_BASE",
    "https://raw.githubusercontent.com/magpie-community/plugins/dist"
).strip().rstrip("/")

# Agent2Providers 官方商店目录（WASM provider 插件）。
#
# 我们**只读它的目录与发行包**，插件由本仓库自研的 wasm 宿主执行：
# 不要求本机装 Agent2API，也不连它的 3065。目录结构见官方
# ``plugin_host::update::read_index_result``：``{schema:1, plugins:[...]}``，
# 每项带 ``releases[0].assets[].browser_download_url``，其中
# ``*-wasm32-unknown-unknown.zip`` 就是可直接安装的插件包。
PLUGIN_MARKET_AGENT2PROVIDERS_INDEX = os.environ.get(
    "PLUGIN_MARKET_AGENT2PROVIDERS_INDEX",
    "https://cdn.agent2api.dev/agent2api/feeds/plugins/catalog.json"
).strip()
PLUGIN_MARKET_AGENT2PROVIDERS_INDEX_FALLBACK = os.environ.get(
    "PLUGIN_MARKET_AGENT2PROVIDERS_INDEX_FALLBACK",
    "https://agent2api.dev/api/plugins/catalog"
).strip()

# GitHub 上的第三方 Magpie 包（topic:magpie-plugin）。匿名 Search API 限流
# 严格，默认开启但失败静默；配置 GITHUB_TOKEN 可放宽。
PLUGIN_MARKET_GITHUB_ENABLED = _env_bool("PLUGIN_MARKET_GITHUB_ENABLED", True)
PLUGIN_MARKET_GITHUB_TOPIC = os.environ.get(
    "PLUGIN_MARKET_GITHUB_TOPIC", "magpie-plugin").strip() or "magpie-plugin"

# npm registry：只用于「仅在 npm 发布、没进 Magpie 分发索引」的提供商包。
# 可指向自建镜像；安装时只认该主机的 tarball，且必须带完整性值（sha512）。
PLUGIN_MARKET_NPM_REGISTRY = (
    os.environ.get("PLUGIN_MARKET_NPM_REGISTRY", "").strip().rstrip("/")
    or "https://registry.npmjs.org")

# 单包/解压/下载上限（三类插件共用；见 app/core/archive.py、download.py）。
PLUGIN_PACKAGE_MAX = int(
    os.environ.get("PLUGIN_PACKAGE_MAX", str(20 * 1024 * 1024)))
PLUGIN_UNPACK_MAX = int(
    os.environ.get("PLUGIN_UNPACK_MAX", str(100 * 1024 * 1024)))
PLUGIN_MAX_ENTRIES = int(
    os.environ.get("PLUGIN_MAX_ENTRIES", "4000"))
PLUGIN_DOWNLOAD_MAX = int(
    os.environ.get("PLUGIN_DOWNLOAD_MAX", str(50 * 1024 * 1024)))

# 已安装插件的自动更新检查间隔（小时）。0 = 关闭后台检查线程。
try:
    PLUGIN_AUTOUPDATE_INTERVAL_HOURS = max(
        0, int(os.environ.get("PLUGIN_AUTOUPDATE_INTERVAL_HOURS", "6")))
except ValueError:
    PLUGIN_AUTOUPDATE_INTERVAL_HOURS = 6

# Magpie 运行时（Bun/Node sidecar）监听端口与自动启动开关。
try:
    MAGPIE_RUNTIME_PORT = int(os.environ.get("MAGPIE_RUNTIME_PORT", "18765"))
except ValueError:
    MAGPIE_RUNTIME_PORT = 18765
MAGPIE_RUNTIME_AUTOSTART = _env_bool("MAGPIE_RUNTIME_AUTOSTART", True)
# 显式指定运行时二进制；留空则依次找 node（≥18）、bun。
MAGPIE_RUNTIME_BIN = os.environ.get("MAGPIE_RUNTIME_BIN", "").strip()

# Agent2API WASM 插件运行时（我们自己的 Node 宿主，见 plugin_runtime/wasm/host.mjs）。
# 与 Magpie 并列：Magpie 跑 ESM 插件，这里跑 wasm32 provider 插件。
try:
    WASM_RUNTIME_PORT = int(os.environ.get("WASM_RUNTIME_PORT", "18766"))
except ValueError:
    WASM_RUNTIME_PORT = 18766
WASM_RUNTIME_AUTOSTART = _env_bool("WASM_RUNTIME_AUTOSTART", True)
# 留空自动找 node（Worker + Atomics 需要 node 18+）。
WASM_RUNTIME_BIN = os.environ.get("WASM_RUNTIME_BIN", "").strip()
# 本机官方 wasm 插件库（Agent2API 桌面端的安装目录）。首次启动会从这里**复制**
# 一份到我们自己的数据卷；只读文件、不连接其进程，也不需要它保持运行。
WASM_LOCAL_PLUGIN_DIR = Path(
    os.environ.get("WASM_LOCAL_PLUGIN_DIR", "").strip()
    or (Path.home() / ".agent2api" / "plugins"))
# 打开后把每次宿主调用打进 wasm-runtime.log（排障用，默认关）。
WASM_RUNTIME_DEBUG = _env_bool("WASM_RUNTIME_DEBUG", False)

