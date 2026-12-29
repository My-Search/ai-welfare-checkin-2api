"""DevEco Code（华为）平台清单、凭证规范化与错误分类。

- 登录：华为账号网页授权（回调到本机 127.0.0.1:10101，粘贴回调链接换 JWT）或
  直接粘贴华为 JWT（也支持整段 ``JWT.json``，取其中 ``jwtToken``）。JWT 长期有效，
  换取 30 分钟 accessToken，由 BaseClient 到期前 5 分钟自动续期。
- 额度：优先 Credits 积分（available/totalGranted/totalUsed），未开通时退到
  小时/周/月用量窗口（queryUsageQuota）。
- 模型：``modelConfig`` 动态拉取；推理模型默认打开 thinking。
- 停用：华为返回“账号已封禁/恢复时间”文案时记录 hold 并返回 403 停用提示，
  ``classify_extra`` 归为账号级风控（restricted），不按登录失效硬禁用。
"""
from app.platforms._registry import AuthFlow, PasteSpec, PlatformSpec, QuotaSpec
from . import protocol as P


def normalize_credentials(spec, credentials) -> dict:
    """把粘贴输入统一成 ``{refreshToken: <华为 JWT>, ...}``。

    - 整段 ``JWT.json`` / 带字段的 JSON：取 ``refreshToken``，其次 ``jwtToken`` /
      ``jwt`` / ``refresh``；保留 OAuth 完整凭证（accessToken 等）供直接使用。
    - 只有 accessToken（或 access_token/token）且值为三段 JWT 的旧输入：视为
      粘贴 JWT，提升为 refreshToken 并丢弃过期的 30 分钟 accessToken。
    """
    if not isinstance(credentials, dict):
        return {}
    src = dict(credentials)
    jwt = ""
    for key in ("refreshToken", "jwtToken", "jwt", "refresh"):
        raw = src.get(key)
        if isinstance(raw, str) and raw.strip():
            jwt = raw.strip()
            if jwt.lower().startswith("bearer "):
                jwt = jwt[7:].strip()
            break
    if jwt:
        src.pop("jwtToken", None)
        src.pop("jwt", None)
        src.pop("refresh", None)
        src["refreshToken"] = jwt
        return src
    for key in ("accessToken", "access_token", "token"):
        raw = src.get(key)
        if isinstance(raw, str) and P.is_jwt_shape(raw):
            token = raw.strip()
            if token.lower().startswith("bearer "):
                token = token[7:].strip()
            return {"refreshToken": token}
    return src


def validate_credentials(spec, credentials) -> bool:
    """主凭证是 refreshToken，必须是三段点分的华为 JWT。"""
    if not isinstance(credentials, dict):
        return False
    jwt = credentials.get("refreshToken")
    return isinstance(jwt, str) and P.is_jwt_shape(jwt)


def uid_of_credentials(credentials) -> str:
    """凭证里的华为 uid：显式 uid 优先，否则从 JWT 的 userId/username 取。"""
    if not isinstance(credentials, dict):
        return ""
    uid = credentials.get("uid")
    if uid is not None and str(uid).strip():
        return str(uid).strip()
    jwt = ""
    for key in ("refreshToken", "jwtToken", "jwt", "refresh", "accessToken"):
        raw = credentials.get(key)
        if isinstance(raw, str) and raw.strip():
            jwt = raw.strip()
            break
    claims = P.decode_jwt(jwt) if jwt else {}
    for key in ("userId", "userName", "username", "uid"):
        value = claims.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def account_view(a: dict) -> dict:
    """账号列表视图：JWT 掩码 + JWT 自身到期时间（accessToken 30 分钟不展示）。"""
    from app.platforms.base import creds_of, mask_secret
    cred = creds_of(a)
    jwt = str(cred.get("refreshToken") or "")
    return {
        "token_masked": mask_secret(jwt or str(cred.get("accessToken") or "")),
        "token_expires_at": P.jwt_expiry(jwt) or None,
    }


def classify_extra(status: int, body: str):
    """DevEco 私有错误语义：停用 → 账号风控；华为新会话限流 → 软限流。"""
    from app.services.proxy import pool
    text = body if isinstance(body, str) else (body or "")
    if "account_suspended" in text:
        return pool.ERR_RESTRICTED
    if "UserSessionLimitExceeded" in text:
        return pool.ERR_SOFT_RATE
    if P.suspension_of(text) is not None:
        return pool.ERR_RESTRICTED
    return None


SPEC = PlatformSpec(
    key="deveco",
    version="1.0.3",
    label="DevEco Code（华为）",
    name_prefix="DevEco",
    aliases=("deveco-code",),
    backup_provider="deveco",
    backup_aliases=("deveco-code",),
    logo="logo.svg",
    glyph="stat-points",
    add_order=98,
    has_checkin=False,
    renewable=True,
    token_field="refreshToken",
    credential_display="mask_token",
    client_class="plugins.deveco.client:DevEcoClient",
    proxy_module="plugins.deveco.proxy",
    credit_parser="plugins.deveco.credits:parse_deveco",
    account_view_hook="plugins.deveco.spec:account_view",
    uid_extractor="plugins.deveco.spec:uid_of_credentials",
    credential_normalizer="plugins.deveco.spec:normalize_credentials",
    credential_validator="plugins.deveco.spec:validate_credentials",
    classify_extra="plugins.deveco.spec:classify_extra",
    models_fetch="client",
    static_models=(),
    context_fallback=128_000,
    max_concurrency=4,
    routers=("plugins.deveco.router",),
    auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/deveco/start",
        poll="/api/oauth/deveco/poll",
        interval=2000,
        manual=True,
        callback_paste={
            "endpoint": "/api/oauth/deveco/callback",
            "postOnly": True,
            "localPort": 10101,
            "localPath": "/callback",
            "tip": "DevEco Code 的华为登录页会把登录结果以 POST 表单提交到本机 "
                   "<code>http://localhost:10101/callback</code>，浏览器地址栏里不会带回调参数。"
                   "请先运行下方本地回调助手，再打开授权页面完成登录。",
            "placeholder": "回调形式为 POST，无需手动粘贴",
            "validate": {
                "hosts": ["127.0.0.1", "localhost"],
                "paths": ["/callback"],
                "schemes": ["http", "https"],
            },
        },
        hint="使用华为账号登录 DevEco Code（仅支持中国大陆华为账号）。华为登录结果会 POST 到"
             "你本机 10101 端口，请先运行下方本地回调助手，再打开授权页面完成登录；"
             "也可以改用「粘贴凭证添加」直接粘贴 JWT。",
        reauth_hint="重新使用华为账号登录 DevEco Code：请先运行本地回调助手，再打开授权页面完成登录"
                    "（仅支持中国大陆华为账号）。",
    ),
    paste=PasteSpec(
        enabled=True,
        tip="粘贴华为账号的 DevEco Code JWT（三段点分，长期有效），或整段 <code>JWT.json</code>"
            "（取其中的 <code>jwtToken</code>）。系统会用 JWT 换取 30 分钟 accessToken 并自动续期；"
            "仅支持中国大陆华为账号。",
        placeholder="粘贴 JWT（eyJ...）或 JWT.json 内容",
        token_field="refreshToken",
        check="/api/accounts/probe",
    ),
    quota=QuotaSpec(evidence="parsed"),
)