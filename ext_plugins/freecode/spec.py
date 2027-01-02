"""Free Code（freecode）平台外部插件：连接本机 Free Code 桌面端，借用其官方本地 relay 免费使用 DeepSeek 4.1 Flash、Muse Ember 等模型。

工作方式与限制（对齐 qxzs2021/magpie-freecode-relay）：
- 账号不是云端 OAuth 登录，而是自动发现「同一台电脑上正在运行的 Free Code 桌面端」：
  读取其写出的 ~/.freecode/native/desktop/config/opencode/opencode.json（relay 端口与
  随机密钥），从官方 opencode.db 只读借用已登记的原生会话；桌面端重启换了端口/密钥
  会自动跟上，因此仅能在运行 Free Code 桌面端的同一台电脑上使用（桌面版本机后端）。
- 无签到任务；额度不限量（免费账号受上游频率限制，约 2 次模型请求/分钟，插件按
  retry-after / 「Try again in N seconds」自动等待重试）。
- 模型目录实时取自桌面端配置（上下文窗口按 1M 兜底）；上游为 Anthropic Messages
  协议，由本插件转换为宿主统一的 OpenAI Chat Completions 协议。
- 首次使用需先在 Free Code 官方窗口至少发一条消息（登记原生会话），否则云端 403。
"""
from app.platforms._registry import AuthFlow, PlatformSpec, QuotaSpec


def uid_of_credentials(credentials) -> str:
    """凭证里的账号标识：uid 优先，其次 FreeCode 账号邮箱/昵称，最后本机占位 id。"""
    if not isinstance(credentials, dict):
        return ""
    for key in ("uid", "email", "name"):
        value = credentials.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def validate_credentials(spec, credentials) -> bool:
    """本机连接凭证只需要一个非空的占位 accessToken。"""
    if not isinstance(credentials, dict):
        return False
    return bool(str(credentials.get("accessToken") or "").strip())


def account_view(account: dict) -> dict:
    """账号列表视图：展示 FreeCode 账号邮箱（无邮箱时展示本机标识），无到期时间。"""
    from app.platforms.base import creds_of
    cred = creds_of(account)
    email = str(cred.get("email") or "").strip()
    name = str(cred.get("name") or "").strip()
    return {
        "token_masked": email or name or "本机 Free Code",
        "token_expires_at": None,
    }


SPEC = PlatformSpec(
    key="freecode",
    version="1.0.0",
    label="Free Code",
    name_prefix="FreeCode",
    aliases=("free-code",),
    logo="logo.png",
    glyph="stat-points",
    add_order=96,
    has_checkin=False,
    renewable=False,
    token_field="accessToken",
    credential_display="mask_token",
    client_class="plugins.freecode.client:FreecodeClient",
    proxy_module="plugins.freecode.proxy",
    credit_parser="plugins.freecode.credits:parse_freecode",
    account_view_hook="plugins.freecode.spec:account_view",
    uid_extractor="plugins.freecode.spec:uid_of_credentials",
    credential_validator="plugins.freecode.spec:validate_credentials",
    models_fetch="client",
    static_models=("free", "muse-ember"),
    context_fallback=1_000_000,
    max_concurrency=1,
    routers=("plugins.freecode.router",),
    auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/freecode/start",
        poll="/api/oauth/freecode/poll",
        interval=1500,
        hint="点击后将自动检测<b>这台电脑上</b>的 Free Code 桌面端：请确保 Free Code 已打开并登录，"
             "无需填写任何内容；检测到本地 relay 后会自动添加账号。若尚未打开，系统会尝试自动拉起。"
             "首次使用请先在 Free Code 官方窗口发一条消息，以便登记可供借用的原生会话。",
        reauth_hint="重新连接本机 Free Code 桌面端：请确保 Free Code 已打开并登录，"
                    "检测到本地 relay 后会自动完成重新授权。",
    ),
    paste=None,
    quota=QuotaSpec(unit_hint="Free Code 免费模型不限额度，受上游频率限制（免费账号约 2 次请求/分钟）"),
)
