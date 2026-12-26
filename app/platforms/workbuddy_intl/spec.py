"""平台清单与代码钩子声明（纯数据；钩子用点路径延迟解析）。

静态模型表来源：wb-proxy 的 intl 目录（workbuddy.ai 桌面端模型快照的 UI 顺序子集）。
区域独占：gpt-*/gemini-*/grok-* 只在国际版可用；deepseek-v4-pro 等只在（国内版）可用。
"""
from .. import AuthFlow, PlatformSpec

SPEC = PlatformSpec(
    key="workbuddy-intl",
    version="1.0.0",
    label="WorkBuddy 国际版",
    name_prefix="WorkBuddy-Intl",
    aliases=("workbuddy-ai", "codebuddy-ai", "wbintl", "wbi"),
    backup_provider="codebuddy-ai",
    backup_aliases=("codebuddy_ai", "workbuddy-ai", "workbuddy-intl", "codebuddy-intl"),
    glyph="stat-workbuddy",
    # 官方 workbuddy.ai 圆形 logo（workbuddy.svg 是圆角方形；两版图形同源、
    # 底板形状不同，插件中心不再同标）
    logo="workbuddy-intl.svg",
    add_order=20,
    token_field="accessToken",
    credential_display="none",
    client_class="app.platforms.workbuddy_intl.client:WorkBuddyIntlClient",
    proxy_module="app.platforms.workbuddy.proxy",
    credit_parser="app.clients.credit_parse:parse_workbuddy",
    post_process_models="app.platforms.workbuddy_intl.models:curate_and_merge",
    context_fallback_env="PROXY_WORKBUDDY_INTL_CONTEXT_LENGTH",
    static_models=(
        "deepseek-v4.1-flash", "hy4-preview-f", "hy3",
        "gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
        "gpt-5.5", "gpt-5.4", "gpt-5.3-codex", "grok-4.7", "gemini-3.5-flash",
        "glm-5.3-flash", "glm-5.3", "glm-5.2",
        "kimi-k3", "kimi-k2.8-preview", "kimi-k2.6",
    ),
    auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/workbuddy-intl/start",
        poll="/api/oauth/workbuddy-intl/poll",
        interval=3000,
        hint="1. 已在新窗口打开 <b>workbuddy.ai</b> 国际版授权页面（若被拦截，点击下方链接）。<br>"
             "2. 用国际版账号完成登录，本窗口会自动检测并保存凭证。<br>"
             "3. 注意：国际版与国内版账号不通用，请勿在此页登录国内版账号。",
        reauth_hint="将打开 <b>workbuddy.ai</b> 国际版授权页重新登录，完成后自动用新凭证覆盖该账号，"
                    "<b>不会新建账号</b>，原分组、备注名与启用状态均保留。<br>"
                    "注意：国际版与国内版账号不通用，请勿在此页登录国内版账号。",
    ),
    extra={"settingsPanel": "wbintl"},
)
