"""平台清单与代码钩子声明（注册表按包目录自动发现）。"""
from .. import AuthFlow, PasteSpec, PlatformSpec

SPEC = PlatformSpec(
    key="loomy",
    version="1.0.0",
    label="Loomy（讯飞）",
    name_prefix="Loomy",
    aliases=("loomyad", "xfyun-loomy"),
    backup_provider="loomy",
    logo="loomy.png",                # Agent2API 同款官方图标
    add_order=90,
    renewable=False,                 # session 14 天无续期，保活跳过刷新
    token_field="accessToken",
    credential_display="mask_token",
    client_class="app.platforms.loomy.client:LoomyClient",
    proxy_module="app.services.proxy.openai_compat",
    credit_parser="app.clients.credit_parse:parse_loomy",
    account_view_hook="app.platforms.loomy.spec:account_view",
    uid_extractor="app.platforms.loomy.spec:uid_of_credentials",
    models_fetch="client",
    static_models=(
        "DeepSeek-V4.1-Flash", "deepseek-v4-flash-0731", "MiniMax-M3",
        "Kimi-k2.6", "qwen-3.8-max", "GLM-5.3-Flash", "qwen3.8-flash",
        "spark-x", "mimo-v2.5", "auto",
    ),
    routers=("app.platforms.loomy.router",),
    auth=AuthFlow(
        type="sms",
        sms={"send": "/api/oauth/loomy/sms/send",
             "login": "/api/oauth/loomy/sms/login",
             # 发送响应里的会话字段（msgid）+ 登录请求体里回传它的键名
             "session_field": "msgid", "session_body": "msgid"},
    ),
    paste=PasteSpec(
        enabled=True,
        tip="也可以不收验证码、直接粘贴 Loomy 客户端登录态里的 "
            "<code>session</code>（即 <code>token</code> 头的值，14 天有效）。"
            "<br>支持裸 session、逐行 <code>键=值</code>，或整段 JSON。",
        placeholder="session=...（或直接粘贴 session 值）",
        token_field="accessToken",
        check="/api/accounts/probe",
    ),
)


def account_view(a: dict) -> dict:
    """树账号行：session 掩码 + 手机尾号 + 到期时间。"""
    from ..base import creds_of, mask_secret
    cred = creds_of(a)
    view = {"token_masked": mask_secret(cred.get("accessToken") or ""),
            "token_expires_at": cred.get("expiresAt") or None}
    if cred.get("phoneTail"):
        view["phone_tail"] = cred["phoneTail"]
    return view


def uid_of_credentials(credentials) -> str:
    """OAuth 去重键：登录链存的 uid（userid），缺失回退手机尾号。"""
    from ..base import creds_of
    cred = creds_of(credentials)
    uid = str(cred.get("uid") or "").strip()
    if uid:
        return uid
    return str(cred.get("phoneTail") or "").strip()
