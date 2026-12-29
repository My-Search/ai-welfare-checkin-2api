"""平台清单与代码钩子声明。

模型：官方客户端选择器当前提供 GLM-5.3 / GLM-5.3-Flash + 服务端自动选型 auto
（免费额度用完仍可用）；路由前缀（zaicoding_/zai_）由代理层解析，对外只暴露裸模型名。
国内版上游没有 OAuth：手机验证码登录（agent-send-code → agent-login）+ 粘贴凭证。
"""
from .. import AuthFlow, PasteSpec, PlatformSpec

_SPEC_BASE = dict(
    token_field="accessToken",
    credential_display="mask_token",
    proxy_module="app.services.proxy.openai_compat",
    credit_parser="app.clients.credit_parse:parse_autoclaw",
    models_fetch="client",
    static_models=("auto", "glm-5.3", "glm-5.3-flash"),
    context_fallback=1_048_576,   # 官方目录：GLM-5.3 窗口 1M（与客户端设置页一致）
)


def account_view(a: dict) -> dict:
    """树账号行：accessToken 掩码 + 到期时间（autoclaw 国内/国际共用）。"""
    from ..base import creds_of, mask_secret
    cred = creds_of(a)
    return {"token_masked": mask_secret(cred.get("accessToken") or ""),
            "token_expires_at": cred.get("expiresAt") or None}


def uid_from_jwt(credentials) -> str:
    """凭证 JWT 里的 user_id（OAuth 去重用；autoclaw 国内/国际共用）。"""
    from ...clients import jwt_util
    if not isinstance(credentials, dict):
        return ""
    token = str(credentials.get("accessToken") or "").strip()
    claims = jwt_util.decode_claims(token) or {}
    return str(claims.get("user_id") or claims.get("userId") or "").strip()


SPEC = PlatformSpec(
    key="autoclaw",
    version="1.0.1",
    label="AutoClaw 国内版",
    name_prefix="AutoClaw",
    aliases=("autoglm",),
    backup_provider="autoclaw",
    backup_aliases=("autoglm",),
    logo="autoclaw.png",
    add_order=70,
    client_class="app.platforms.autoclaw.client:AutoClawClient",
    account_view_hook="app.platforms.autoclaw.spec:account_view",
    uid_extractor="app.platforms.autoclaw.spec:uid_from_jwt",
    **_SPEC_BASE,
    routers=("app.platforms.autoclaw.oauth",),
        auth=AuthFlow(
        type="sms",
        sms={"send": "/api/oauth/autoclaw/sms/send",
             "login": "/api/oauth/autoclaw/sms/login",
             # 发送响应里的会话字段名 + 登录请求体里回传它的键名
             # （loomy 是 msgid/msgid；前端据此通用组装登录请求）
             "session_field": "device_id", "session_body": "device_id"},
    ),
    paste=PasteSpec(
        enabled=True,
        tip="AutoClaw 国内版可以用上方手机验证码登录；也可以粘贴官方客户端登录态里的 "
            "<code>accessToken</code>（JWT）。有 <code>refreshToken</code> 与 <code>deviceId</code> "
            "时一并粘贴，可自动续期。<br>支持裸 token、逐行 <code>键=值</code>，或整段 JSON。",
        placeholder="accessToken=...\nrefreshToken=...\ndeviceId=...",
        token_field="accessToken",
        check="/api/accounts/probe",
    ),
)
