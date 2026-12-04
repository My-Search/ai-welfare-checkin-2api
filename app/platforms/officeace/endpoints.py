"""OfficeAce（华为云果办）端点与模型网关地址校验。

上游事实来源：``Agent2Providers`` 的 ``wasm/officeace/src/endpoints.rs``。
模型网关基址是**账号凭据的一部分**（每个账号一个子域），因此这里只接受
官方 ``*.officeace.cn-southwest-2.huaweicloud-agentarts.com`` 的 ``/v2``
基址，绝不把模型 Basic 凭据发往自定义地址。
"""
from urllib.parse import urlsplit

CLOUD = "https://agentarts.cn-southwest-2.myhuaweicloud.com"
AUTH = "https://auth.huaweicloud.com"
IAM = "https://iam.myhuaweicloud.com"
TOKEN = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
CLIENT_ID = "pdp5_for_agentarts"
CALLBACK = "https://agentarts.cn-southwest-2.myhuaweicloud.com/v1/claw/auth/callback"
REGION = "cn-southwest-2"

HOST_SUFFIX = ".officeace.cn-southwest-2.huaweicloud-agentarts.com"

#: 模型网关允许的路径（与插件 wasm.json 的 account_origin.routes 一致）。
GATEWAY_PATHS = (
    "/v2/models",
    "/v2/chat/completions",
    "/v1/subscription",
    "/v1/model-token-rates",
    "/v1/subscription/bonus/claim",
)


def normalize_base(raw: str) -> str:
    """去掉尾斜杠并补 ``/v2``；空串保持空串。"""
    base = str(raw or "").strip().rstrip("/")
    if not base or base.endswith("/v2"):
        return base
    return base + "/v2"


def official_base(raw: str) -> str:
    """校验并返回官方模型网关基址（含 ``/v2``）。

    拒绝：非 https、带用户信息/端口/query/fragment、路径不是 ``/v2``、
    主机不匹配官方后缀、含空白/控制字符/反斜杠。异常文案直接面向用户。
    """
    base = normalize_base(raw)
    if not base:
        raise ValueError("OfficeAce 模型网关地址为空")
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in base):
        raise ValueError("OfficeAce 模型网关地址包含无效字符")
    parts = urlsplit(base)
    if (parts.scheme != "https"
            or parts.username is not None or parts.password is not None
            or parts.port is not None
            or parts.query or parts.fragment
            or parts.path != "/v2"):
        raise ValueError("OfficeAce 只接受官方 HTTPS 模型网关（/v2）")
    host = (parts.hostname or "").lower()
    if not host.endswith(HOST_SUFFIX) or len(host) <= len(HOST_SUFFIX):
        raise ValueError("OfficeAce 只接受官方果办模型网关地址，"
                         "不会把凭据发送到自定义地址")
    return base


def gateway(base: str, path: str) -> str:
    """把 ``{base}/v1/...`` 拼成模型网关控制面地址（校验路径白名单）。"""
    if path not in GATEWAY_PATHS:
        raise ValueError("OfficeAce 模型网关请求路径未获允许")
    base = official_base(base)
    root = base[:-3] if base.endswith("/v2") else base
    return f"{root}{path}"


def is_gateway(url: str) -> bool:
    """URL 是否指向官方模型网关（用于禁止静态接口误发模型凭据）。"""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host.endswith(HOST_SUFFIX)