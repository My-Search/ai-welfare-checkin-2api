"""MiniMax Code 平台清单（CN ``minimax`` + 国际 ``minimax-global``）。

两站共用 client / proxy / router 机器（与 autoclaw / autoclaw_intl 同款做法），
差异只在站点主机与语言，故 spec 拆成「共用基线 + 站点覆盖」。

登录是 **OAuth 设备码 + PKCE**（client ``mcode-public``）：前端展示上游给的
``user_code`` 与验证地址，用户确认后本服务轮询自动收尾——没有回调端口，也不
需要粘贴回调链接。粘贴兜底仍开启（直接粘 accessToken/refreshToken 整包）。
"""
from .. import AuthFlow, PasteSpec, PlatformSpec
from . import constants as C

#: 两站共用的声明（token 家族、钩子、模型表、额度口径）
_SHARED = dict(
    token_field="accessToken",
    credential_display="mask_token",
    client_class="app.platforms.minimax.client:MiniMaxClient",
    proxy_module="app.platforms.minimax.proxy",
    credit_parser="app.clients.credit_parse:parse_minimax",
    account_view_hook="app.platforms.minimax.spec:account_view",
    uid_extractor="app.platforms.minimax.spec:uid_of_credentials",
    models_fetch="client",
    static_models=C.model_ids(),
    context_fallback=200_000,
    paste=PasteSpec(
        enabled=True,
        tip="也可以粘贴 MiniMax Code 客户端登录态里的 <code>accessToken</code>"
            "（可含 <code>refreshToken</code>）。<br>支持裸 token、逐行 "
            "<code>键=值</code>，或整段 JSON。",
        placeholder="accessToken=...\nrefreshToken=...",
        token_field="accessToken",
        check="/api/accounts/probe",
    ),
)

#: 设备码提示（静态兜底文案；验证码本身由前端 HINT_BUILDERS[minimax*] 动态拼入
#: ——start 响应里的 user_code 是本次登录的确认码，前端展示比静态文案更准）
_HINT = (
    "1. 已打开 MiniMax Code 授权页（若被拦截，点击下方链接）。<br>"
    "2. 在浏览器里确认页面显示的验证码（见下方提示）。<br>"
    "3. 确认后本窗口会自动检测并保存凭证，无需粘贴任何链接。"
)
_REAUTH_HINT = (
    "将打开 MiniMax Code 授权页重新登录，完成后自动用新凭证覆盖该账号，"
    "<b>不会新建账号</b>，原分组、备注名与启用状态均保留。"
)


SPEC = PlatformSpec(
    key="minimax",
    version="1.0.0",
    label="MiniMax Code",
    name_prefix="MiniMax",
    aliases=("minimax-code", "mcode"),
    backup_provider="minimax",
    backup_aliases=("minimax-code", "mcode"),
    logo="minimax.svg",               # magpie chat 模型图标同款
    add_order=96,
    routers=("app.platforms.minimax.router",),
    auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/minimax/start",
        poll="/api/oauth/minimax/poll",
        interval=5000,
        url_field="auth_url",
        hint=_HINT,
        reauth_hint=_REAUTH_HINT,
    ),
    **_SHARED,
)

#: 国际站（minimax.io）：同一套机器，差异只在站点与客户端类——
#: 复制共用基线后覆盖 client_class（dict 解包不能有重复键，用更新而非再传）
_GLOBAL_OVERRIDES = dict(
    client_class="app.platforms.minimax.client:MiniMaxGlobalClient",
)
_SHARED_GLOBAL = {**_SHARED, **_GLOBAL_OVERRIDES}

SPEC_GLOBAL = PlatformSpec(
    key="minimax-global",
    version="1.0.0",
    label="MiniMax Code 国际版",
    name_prefix="MiniMax-Global",
    aliases=("minimax-code-global", "mcode-global"),
    backup_provider="minimax-global",
    backup_aliases=("minimax-code-global",),
    logo="minimax.svg",
    add_order=97,
    routers=("app.platforms.minimax.router",),
    auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/minimax-global/start",
        poll="/api/oauth/minimax-global/poll",
        interval=5000,
        url_field="auth_url",
        hint=_HINT,
        reauth_hint=_REAUTH_HINT,
    ),
    **_SHARED_GLOBAL,
)


def account_view(a: dict) -> dict:
    """树账号行：token 掩码 + 账号邮箱/到期时间。"""
    from ..base import creds_of, mask_secret
    cred = creds_of(a)
    view = {"token_masked": mask_secret(cred.get("accessToken") or ""),
            "token_expires_at": cred.get("expiresAt") or None}
    if cred.get("email"):
        view["email"] = cred["email"]
    return view


def uid_of_credentials(credentials) -> str:
    """OAuth 去重键：realUserID → accountId → JWT subject → 邮箱。"""
    from ..base import creds_of
    cred = creds_of(credentials)
    for key in ("realUserID", "accountId", "subject"):
        value = str(cred.get(key) or "").strip()
        if value:
            return value
    return str(cred.get("email") or "").strip()
