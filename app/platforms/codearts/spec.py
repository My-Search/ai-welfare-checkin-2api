"""平台清单与代码钩子声明（注册表按包目录自动发现）。"""
from .. import AuthFlow, CallbackRoute, PasteSpec, PlatformSpec, QuotaSpec

SPEC = PlatformSpec(
    key="codearts",
    version="1.0.0",
    label="CodeArts（华为云码道）",
    name_prefix="CodeArts",
    aliases=("huawei-codearts", "codearts-agent"),
    backup_provider="codearts",
    logo="codearts.png",             # Agent2API 同款官方图标
    add_order=95,
    # 主凭证键是 AK/SK/STS 三元组（没有 accessToken 家族）：保存/导入校验、
    # 掩码展示都按它走；客户端 primary_token 已覆盖为同一键
    token_field="access_key_id",
    credential_display="mask_token",
    client_class="app.platforms.codearts.client:CodeArtsClient",
    proxy_module="app.platforms.codearts.proxy",
    credit_parser="app.clients.credit_parse:parse_codearts",
    account_view_hook="app.platforms.codearts.spec:account_view",
    uid_extractor="app.platforms.codearts.spec:uid_of_credentials",
    models_fetch="client",
    static_models=(
        "deepseek-v4.1-flash", "glm-5.3-flash", "kimi-k2.6", "openpangu-2.0-flash",
    ),
    routers=("app.platforms.codearts.router",),
    callback_route=CallbackRoute(
        paths=("/oauth/callback",),
        take="app.routers.trae_callback_server:take_codearts_callback",
    ),
    auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/codearts/start",
        poll="/api/oauth/codearts/poll",
        interval=2000,
        manual=True,
        callback_paste={
            "endpoint": "/api/oauth/codearts/callback",
            "validate": {"hosts": ["127.0.0.1", "localhost"],
                         "paths": ["/oauth/callback"]},
        },
        hint="1. 已打开华为云授权页（若被拦截，点击下方链接）。<br>"
             "2. 登录过程可能有两次跳转（门户中转），最后浏览器会回到 "
             "<code>http://127.0.0.1:18080/oauth/callback?code=…</code>。<br>"
             "3. <b>本机部署</b>时本窗口会自动检测并保存；<b>服务器部署</b>时该地址落在你本机、"
             "页面打不开是正常的——把<b>浏览器地址栏里的完整链接</b>粘贴到下方，"
             "点「提交回调完成添加」。<br>"
             "4. 若复制的链接里是 <code>secret=…</code> 而没有 <code>code</code>（登录页"
             "「复制链接」给的形态）也直接粘贴，同样能完成——但该通道拿不到刷新令牌，"
             "账号约一小时后需重新登录。",
        reauth_hint="将打开华为云授权页，登录后把浏览器地址栏里 <code>/oauth/callback?code=…</code> "
                    "（或 <code>secret=…</code>）完整链接粘贴回来，完成后覆盖该账号，"
                    "<b>不会新建账号</b>。",
    ),
    paste=PasteSpec(
        enabled=True,
        tip="也可以直接粘贴华为云 STS 凭证 JSON（含 <code>access_key_id</code>/"
            "<code>secret_access_key</code>/<code>security_token</code>/"
            "<code>refresh_token</code>/<code>dpop_private_jwk</code>）。"
            "<br>支持逐行 <code>键=值</code> 或整段 JSON。",
        placeholder='{"access_key_id": "...", "secret_access_key": "...", ...}',
        token_field="access_key_id",
        check="/api/accounts/probe",
    ),
    quota=QuotaSpec(evidence="parsed"),
    # 每账号 3 并发会话（constants.py 顶部注释 / magpie TM.00001041「并发会话数
    # 已达上限(3个)」）：反代选号按在途数跳过满载账号，第 4 路不再撞上游 429。
    max_concurrency=3,
)


def account_view(a: dict) -> dict:
    """树账号行：AK 掩码 + 手机尾号 + 到期时间。"""
    from ..base import creds_of, mask_secret
    cred = creds_of(a)
    view = {"token_masked": mask_secret(cred.get("access_key_id") or ""),
            "token_expires_at": cred.get("expiresAt") or None}
    if cred.get("user_phone"):
        view["phone_tail"] = _mask_phone(cred["user_phone"])
    elif cred.get("user_name"):
        view["user_name"] = cred["user_name"]
    return view


def uid_of_credentials(credentials) -> str:
    """OAuth 去重键：IAM 域 id（principal_urn / account_id / user_id）。"""
    from ..base import creds_of
    cred = creds_of(credentials)
    for key in ("uid", "domain_id", "user_id"):
        value = str(cred.get(key) or "").strip()
        if value:
            return value
    urn = str(cred.get("principal_urn") or "").strip()
    if urn:
        return urn
    return str(cred.get("access_key_id") or "").strip()


def _mask_phone(raw: str) -> str:
    """``0086-13800138000`` → ``138****8000``（区码剥掉；过短不编造）。"""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) > 11:
        digits = digits[-11:]
    if len(digits) != 11:
        return ""
    return f"{digits[:3]}****{digits[-4:]}"
