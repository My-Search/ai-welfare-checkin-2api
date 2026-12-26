"""平台清单与代码钩子声明（注册表按包目录自动发现）。

百度搭子（DuMate）的登录态是**百度网页会话 Cookie**，没有 OAuth 授权码流程
（magpie-dumate 0.3.0 的三种登录方式在本项目收敛为「粘贴 Cookie」）：

- 浏览器登录：打开 ``login.bce.baidu.com`` 登录后，从 DevTools → Network
  复制任一请求的 ``Cookie`` 整行（关键 Cookie 是 httpOnly，
  ``document.cookie`` 拿不到）；
- 桌面端复用：DuMate 客户端把会话存成 AES-256-GCM 加密的 ``auth.json``
  （密钥在 ``.cookie-key``）——那是**用户本机**的文件，服务器部署读不到，
  所以本平台只支持粘贴，不做桌面端读取。
"""
from .. import AuthFlow, PasteSpec, PlatformSpec

SPEC = PlatformSpec(
    key="dumate",
    version="1.0.0",
    label="百度搭子（DuMate）",
    name_prefix="DuMate",
    aliases=("dumate", "baidu-dumate", "qianfan"),
    backup_provider="dumate",
    logo="dumate.svg",
    add_order=95,
    # gateway token 由 Cookie 换取（约 14 小时），Cookie 本身不可续期
    token_field="cookie",
    credential_display="mask_token",
    client_class="app.platforms.dumate.client:DuMateClient",
    proxy_module="app.platforms.dumate.proxy",
    credit_parser="app.clients.credit_parse:parse_dumate",
    account_view_hook="app.platforms.dumate.spec:account_view",
    uid_extractor="app.platforms.dumate.spec:uid_of_credentials",
    models_fetch="client",
    static_models=("model-text", "dm-auto-model/text.L0"),
    routers=("app.platforms.dumate.router",),
    auth=AuthFlow(
        type="paste-only",
    ),
    paste=PasteSpec(
        enabled=True,
        tip="粘贴百度搭子（DuMate）的浏览器 <code>Cookie</code> 整行"
            "（形如 <code>name=value; name2=value2</code>）。<br>"
            "获取方式：先打开 <code>https://login.bce.baidu.com</code> 登录，"
            "再在 DevTools → Network 里点任一请求，复制请求头里的 "
            "<code>Cookie</code> 整行（关键 Cookie 是 httpOnly，"
            "<code>document.cookie</code> 拿不到）。",
        placeholder="name=value; name2=value2",
        token_field="cookie",
        check="/api/oauth/dumate/check",
    ),
)


def account_view(a: dict) -> dict:
    """树账号行：Cookie 掩码 + gateway token 到期时间。"""
    from ..base import creds_of, mask_secret
    from . import constants as C
    cred = creds_of(a)
    view = {"token_masked": C.mask_cookie(C.parse_cookie_string(
        str(cred.get("cookie") or cred.get("accessToken") or ""))),
        "token_expires_at": cred.get("expiresAt") or None}
    token = str(cred.get("gatewayToken") or "")
    if token:
        view["gateway_masked"] = mask_secret(token)
    return view


def uid_of_credentials(credentials) -> str:
    """去重键：Cookie 摘要（同一份 Cookie 不重复添加）。"""
    import hashlib
    from ..base import creds_of
    cred = creds_of(credentials)
    raw = str(cred.get("cookie") or cred.get("accessToken") or "")
    if not raw.strip():
        return ""
    return "dumate-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
