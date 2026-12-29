"""平台清单与代码钩子声明。静态兜底（参考实现 FALLBACK_MODELS 的 10 条，
magpie packages/raccoon/index.mjs L34-45）。"""
from .. import AuthFlow, PasteSpec, PlatformSpec

SPEC = PlatformSpec(
    key="raccoon",
    version="1.0.0",
    label="商汤小浣熊",
    name_prefix="小浣熊",
    aliases=("xiaohuanxiong", "xhx"),
    backup_provider="raccoon",
    backup_aliases=("xiaohuanxiong",),
    logo="raccoon.png",
    add_order=60,
    token_field="accessToken",
    credential_display="mask_token",
    client_class="app.platforms.raccoon.client:RaccoonClient",
    proxy_module="app.services.proxy.openai_compat",
    credit_parser="app.clients.credit_parse:parse_raccoon",
    account_view_hook="app.platforms.raccoon.spec:account_view",
    uid_extractor="app.platforms.raccoon.client:user_id_of_token",
    models_fetch="client",
    static_models=(
        # magpie FALLBACK_MODELS 全表（packages/raccoon/index.mjs L34-45）：
        # 原 5 条补齐到 10 条（缺的 sn-glm-5-3 / sn-kimi-k3 / sn-glm-5-3-flash /
        # sn-deepseek-v4-1-flash / sn-sensenova-6-8-flash 以上游静态表为准）
        "raccoon-8c4485", "raccoon-19b265", "raccoon-405a1c",
        "sn-sensenova-6-8-flash", "sn-sensenova-6-8-flash-lite",
        "sn-glm-5-3", "sn-kimi-k3", "sn-glm-5-3-flash", "sn-deepseek-v4-1-flash",
        "raccoon-chat-ml-5-5",
    ),
    routers=("app.platforms.raccoon.router",),
        auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/raccoon/start",
        poll="/api/oauth/raccoon/poll",
        interval=2000,
        manual=True,
        callback_paste={
            "endpoint": "/api/oauth/raccoon/callback",
            "localPort": 18080,
            "localPath": "/auth/callback",
            "validate": {"hosts": ["127.0.0.1"], "paths": ["/auth/callback"],
                         "schemes": ["office-raccoon:"]},
            "tip": "小浣熊登录后会跳到本机 <code>http://127.0.0.1:18080/auth/callback?code=…&amp;state=…</code>，"
                   "服务器收不到。请先运行下方本地回调助手，再打开授权页面完成登录，回调会自动转交并完成添加。",
        },
        hint="1. 复制并运行下方<b>本地回调助手</b>（保持窗口打开），再点击「打开授权页面」完成登录。<br>"
             "2. 小浣熊登录成功后浏览器会跳转到 <code>http://127.0.0.1:18080/auth/callback?code=…&amp;state=…</code>，"
             "本机回调助手会自动把结果转交回本页面。<br>"
             "3. 若无法运行助手（非 Windows），可把浏览器地址栏里的完整回调链接粘贴到下方提交。",
        reauth_hint="将打开小浣熊网页登录：请先运行本地回调助手，再打开授权页面完成登录，"
                    "完成后覆盖该账号，<b>不会新建账号</b>。",
    ),
    paste=PasteSpec(
        enabled=True,
        tip="也可以不网页登录、直接粘贴 <code>accessToken</code>（JWT）；"
            "有 <code>refreshToken</code> 时一并粘贴可自动续期。"
            "<br>支持裸 token、逐行 <code>键=值</code>，或整段 JSON。",
        placeholder="eyJhbGciOi...（accessToken）或 accessToken=... / refreshToken=...",
        token_field="accessToken",
        check="/api/accounts/probe",
    ),
)


def account_view(a: dict) -> dict:
    """树账号行：accessToken 掩码 + 到期时间。"""
    from ..base import creds_of, mask_secret
    cred = creds_of(a)
    return {"token_masked": mask_secret(cred.get("accessToken") or ""),
            "token_expires_at": cred.get("expiresAt") or None}
