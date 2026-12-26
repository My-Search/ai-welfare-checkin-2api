"""平台清单与代码钩子声明（纯数据；钩子用点路径延迟解析）。

官方目录白名单只用于展示；名单外模型仍可点名调用。模型网关凭据是
Basic(appKey:appSecret)，控制面（额度/签到）另需网页登录得到的临时 AK/SK。
"""
from .. import AuthFlow, PasteSpec, PlatformSpec
from .models import WHITELIST

SPEC = PlatformSpec(
    key="officeace",
    version="1.0.0",
    label="OfficeAce 果办",
    name_prefix="OfficeAce",
    aliases=("officeace", "office-ace", "guoban"),
    backup_provider="officeace",
    glyph="",
    logo="officeace.png",
    add_order=12,
    token_field="modelAppKey",
    credential_display="none",
    client_class="app.platforms.officeace.client:OfficeAceClient",
    proxy_module="app.platforms.officeace.proxy",
    credit_parser="app.clients.credit_parse:parse_officeace",
    uid_extractor="app.platforms.officeace.client:uid_of",
    classify_extra="app.platforms.officeace.client:classify_extra",
    static_models=WHITELIST,
    routers=("app.platforms.officeace.oauth",
             "app.platforms.officeace.router"),
    auth=AuthFlow(
        type="url-poll",
        start="/api/oauth/officeace/start",
        poll="/api/oauth/officeace/poll",
        interval=5000,
        url_field="auth_url",
        hint="1. 已在新窗口打开华为云授权页面（若被拦截，点击下方链接）。"
             "<br>2. 完成授权后本窗口会自动轮询并保存凭据；模型访问需先在官方客户端初始化。"
             "<br>3. 华为云授权状态约 2 分钟有效；若提示过期，请重新点「网页登录」发起。",
    ),
    paste=PasteSpec(
        enabled=True,
        token_field="modelAppKey",
        check="/api/accounts/probe",
        tip="粘贴官方模型凭据 JSON（含 baseUrl / modelAppKey / modelAppSecret），"
            "也可直接粘贴官方 models.json；完整登录凭据还包含 AK/SK 时支持额度与签到。",
        placeholder='{"baseUrl":"https://<id>.officeace.cn-southwest-2.huaweicloud-agentarts.com/v2",'
                    '"modelAppKey":"...","modelAppSecret":"..."}',
    ),
)