"""平台清单与代码钩子声明（与国内版共用 client/oauth 机器；上游是两套域名）。"""
from .. import AuthFlow, PasteSpec, PlatformSpec
from ..autoclaw.spec import account_view, uid_from_jwt

_SPEC_BASE = dict(
    token_field="accessToken",
    credential_display="mask_token",
    proxy_module="app.services.proxy.openai_compat",
    credit_parser="app.clients.credit_parse:parse_autoclaw",
    models_fetch="client",
    static_models=("auto", "glm-5.3", "glm-5.3-flash"),
    context_fallback=1_048_576,   # 官方目录：GLM-5.3 窗口 1M（与客户端设置页一致）
)

SPEC = PlatformSpec(
    key="autoclaw-intl",
    version="1.0.0",
    label="AutoClaw 国际版",
    name_prefix="AutoClaw-Intl",
    aliases=("autoglm-intl",),
    backup_provider="autoclaw-intl",
    backup_aliases=("autoglm-intl",),
    logo="autoclaw.png",
    add_order=80,
    client_class="app.platforms.autoclaw.client:AutoClawIntlClient",
    account_view_hook="app.platforms.autoclaw.spec:account_view",
    uid_extractor="app.platforms.autoclaw.spec:uid_from_jwt",
    **_SPEC_BASE,
    routers=("app.platforms.autoclaw_intl.oauth",),
        auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/autoclaw-intl/start",
        poll="/api/oauth/autoclaw-intl/poll",
        interval=2000,
        manual=True,
        slow_prepare=True,
        captcha="slider",
        prestart={"captchaConfig": "/api/oauth/autoclaw-intl/captcha-config"},
        # 登录方式固定 Zai（Google 下拉已移除）；hint 由前端按上游返回的
        # callback_uri 动态拼，见 generic 流
        callback_paste={
            "endpoint": "/api/oauth/autoclaw-intl/callback",
            "localPort": 18432,
            "localPath": "/auth/callback-zai",
            "validate": {"hosts": ["127.0.0.1", "localhost"],
                         "paths": ["/auth/callback-zai"]},
            "tip": "AutoClaw 国际版登录后会跳回本机 <code>http://localhost:18432/auth/callback-zai?code=…</code>，"
                   "服务器收不到。请先运行下方本地回调助手，再打开授权页面完成登录，回调会自动转交并完成添加。",
        },
        reauth_hint="将打开 AutoClaw 国际版网页登录（Z.ai）：请先运行本地回调助手，再打开授权页面完成登录，"
                    "完成后覆盖该账号。",
    ),
    paste=PasteSpec(
        enabled=True,
        tip="也可以粘贴官方客户端登录态里的 <code>accessToken</code>（JWT）；"
            "有 <code>refreshToken</code> 与 <code>deviceId</code> 时一并粘贴可自动续期。"
            "<br>支持裸 token、逐行 <code>键=值</code>，或整段 JSON。",
        placeholder="accessToken=...\nrefreshToken=...\ndeviceId=...",
        token_field="accessToken",
        check="/api/accounts/probe",
    ),
    extra={"quotaMergeWith": "autoclaw"},
)
