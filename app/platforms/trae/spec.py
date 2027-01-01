"""平台清单与代码钩子声明。静态模型表来源：trae2api handler.go staticModels。"""
from .. import AuthFlow, PlatformSpec

SPEC = PlatformSpec(
    key="trae",
    version="1.2.0",
    label="Trae",
    name_prefix="Trae",
    aliases=("trae-work",),
    backup_provider="trae",
    backup_aliases=("trae-cn", "trae_cn"),
    logo="trae.svg",
    glyph="stat-trae",
    add_order=30,
    token_field="accessToken",
    credential_display="device",
    client_class="app.platforms.trae.client:TraeClient",
    proxy_module="app.platforms.trae.proxy_solo",
    credit_parser="app.clients.credit_parse:parse_trae",
    account_view_hook="app.platforms.trae.spec:account_view",
    context_hook="app.platforms.trae.proxy_solo:context_window",
    context_fallback_env="PROXY_TRAE_CONTEXT_LENGTH",
    channels=("solo", "work"),
    models_fetch="sync:app.platforms.trae.proxy_solo:fetch_models_sync",
    static_models=(
        "DeepSeek-V4-Flash-Official", "Doubao-Seed-2.1-Pro", "seed-code-pro-0430",
        "Doubao-Seed-2.1-Turbo", "Doubao-Seed-2.0-Code", "glm-5.2", "glm-5-turbo",
        "glm-5", "DeepSeek-V4-Pro", "DeepSeek-V4-Flash", "kimi-k3",
        "kimi-k2.7-code", "kimi-k2.6", "minimax-m3", "qwen-3.7-plus",
    ),
    routers=("app.platforms.trae.oauth",),
        auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/trae/start",
        poll="/api/oauth/trae/poll",
        interval=2000,
        url_field="login_url",
        manual=True,
        callback_paste={
            "endpoint": "/api/oauth/trae/manual-callback",
            "localEndpoint": "/api/oauth/trae/callback",
            "localPort": 18080,
            "localPath": "/authorize",
            "validate": {"hosts": ["127.0.0.1"], "paths": ["/authorize"]},
            "tip": "Trae 登录成功后会跳回本机 <code>http://127.0.0.1:18080/authorize?refreshToken=…</code>，"
                   "服务器收不到。请先运行下方本地回调助手，再打开授权页面完成登录，回调会自动转交并完成添加。",
        },
        hint="1. 复制并运行下方<b>本地回调助手</b>（保持窗口打开），再点击「打开授权页面」。<br>"
             "2. 用手机号验证码完成登录，成功后浏览器会跳到 <code>127.0.0.1:18080/authorize</code>，"
             "助手会自动把回调转交回本页面。<br>"
             "3. 若无法运行助手（非 Windows），可把地址栏里的完整回调链接粘贴到下方手动提交。",
        reauth_hint="将打开 Trae 登录页：请先运行本地回调助手，再打开授权页面完成登录，"
                    "完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。",
    ),
    extra={"deviceReset": True, "quotaSplit": True},
)


def account_view(a: dict) -> dict:
    """树账号行：Trae 设备号（签到按设备去重，重置可绕开当日限制）。"""
    from .device import device_id_of, mask_device_id
    full = device_id_of(a)
    return {"device_id": full, "device_id_masked": mask_device_id(full)}
