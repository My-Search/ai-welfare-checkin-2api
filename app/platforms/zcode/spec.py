"""平台清单与代码钩子声明。

额度：上游以 token 计量，按 config.ZCODE_TOKENS_PER_CREDIT 折算积分（换算比
唯一真相源在 config，前端经模板注入同值）。Plan JWT（zcodejwttoken）不可续期。
"""
from .. import AuthFlow, PlatformSpec, QuotaSpec
from .protocol.constants import ZCODE_MODELS

SPEC = PlatformSpec(
    key="zcode",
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
)


def account_view(a: dict) -> dict:
    """树账号行：Plan JWT 到期时间（该 JWT 通常不带 exp，未声明属正常）。"""
    from ..base import creds_of
    from .protocol import oauth as zcode_oauth
    cred = creds_of(a)
    exp = zcode_oauth.jwt_expiry(cred.get("zcodejwttoken") or "")
    return {"zcode_jwt_expires_at": exp or cred.get("expiresAt") or None}
