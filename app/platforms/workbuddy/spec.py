"""平台清单与代码钩子声明（纯数据；钩子用点路径延迟解析，见 platforms/_registry.py）。

静态模型表来源：9router open-sse/providers/registry/codebuddy-cn.js。
注意：kimi-k3-1 是客户端思考变体后缀，上游只认 kimi-k3。
"""
from .. import AuthFlow, PlatformSpec

SPEC = PlatformSpec(
    key="workbuddy",
    version="1.0.2",
    label="WorkBuddy",
    name_prefix="WorkBuddy",
    aliases=("codebuddy", "codebuddy-cn", "cbcn"),
    backup_provider="codebuddy-cn",
    backup_aliases=("codebuddy", "codebuddy_cn", "workbuddy"),
    glyph="stat-workbuddy",
    logo="workbuddy.svg",            # 官方圆角方形 app 图标（与国际版圆形 logo 区分）
    add_order=10,
    token_field="accessToken",
    credential_display="none",
    client_class="app.platforms.workbuddy.client:WorkBuddyClient",
    proxy_module="app.platforms.workbuddy.proxy",
    credit_parser="app.clients.credit_parse:parse_workbuddy",
    context_fallback_env="PROXY_WORKBUDDY_CONTEXT_LENGTH",
    static_models=(
        "glm-5.2", "glm-5.1", "glm-5v-turbo", "minimax-m3",
        "kimi-k2.7", "kimi-k2.6", "kimi-k3", "hy3", "hy4-preview",
        "glm-5.3", "glm-5.3-flash", "deepseek-v4-pro", "deepseek-v4.1-flash",
    ),
    routers=("app.platforms.workbuddy.oauth",),
        auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/workbuddy/start",
        poll="/api/oauth/workbuddy/poll",
        interval=3000,
        hint="1. 已在新窗口打开腾讯授权页面（若被拦截，点击下方链接）。"
             "<br>2. 完成登录后本窗口会自动检测并保存凭证。",
    ),
)
