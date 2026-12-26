"""平台清单与代码钩子声明。

⚠️ 静态表只放**国内站真实可用**的 key：ultimate/performance/efficient 是
国际站独占档位，CN 请求会被 invalid_model_error 直接拒（2026-10-20 实测）。
表对齐 2026-10-20 实拉 GET /algo/api/v2/model/list 的 assistant 类目；
上游上新由动态拉取自动带出，静态表只负责冷启动/拉取失败时的可用性。
"""
from .. import AuthFlow, PlatformSpec

SPEC = PlatformSpec(
    key="qoder",
    version="1.0.0",
    label="Qoder",
    name_prefix="Qoder",
    aliases=("qoder-cn", "qd"),
    backup_provider="qoder",
    backup_aliases=("qoder-cn", "qoder_cn"),
    logo="qoder.svg",
    add_order=40,
    token_field="deviceToken",
    credential_display="mask_token",
    client_class="app.platforms.qoder.client:QoderClient",
    proxy_module="app.platforms.qoder.proxy",
    credit_parser="app.clients.credit_parse:parse_qoder",
    account_view_hook="app.platforms.qoder.spec:account_view",
    context_fallback_env="PROXY_QODER_CONTEXT_LENGTH",
    models_fetch="sync:app.platforms.qoder.proxy:fetch_models_sync",
    static_models=(
        "auto", "qmodel_38max", "qfmodel", "qmodel_latest", "qmodel", "q37fmodel",
        "dmodel", "dfmodel", "gmodel", "gfmodel", "gm51model", "kmodel_latest",
        "kmodel", "mmodel",
    ),
    routers=("app.platforms.qoder.oauth",),
        extra={"statLogo": "qoder-light.svg"},
    auth=AuthFlow(
        type="device-poll",
        start="/api/oauth/qoder/start",
        poll="/api/oauth/qoder/poll",
        interval=3000,
        url_field="login_url",
        hint="1. 已在新窗口打开 Qoder 登录页（若被拦截，点击下方链接）。<br>"
             "2. 用手机号/邮箱完成登录并授权，本窗口会自动检测并保存凭证。<br>"
             "3. <b>无浏览器可授权时</b>，也可直接粘贴 PAT（个人访问令牌）添加。",
        reauth_hint="将打开 Qoder 登录页重新登录，完成后自动用新凭证覆盖该账号，"
                    "<b>不会新建账号</b>，原分组、备注名与启用状态均保留。",
    ),
)


def account_view(a: dict) -> dict:
    """树账号行：Qoder deviceToken 掩码（无设备号概念）。"""
    from ..base import creds_of, mask_secret
    from .client import device_token_of
    return {"token_masked": mask_secret(device_token_of(creds_of(a)))}
