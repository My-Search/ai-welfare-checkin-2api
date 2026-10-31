"""商汤小浣熊网页登录（``office-raccoon://auth/callback`` 授权码换凭证）。

流程（参考 Agent2API ``providers/raccoon/oauth.rs``）：

1. 打开 ``{主站}/code/authorize?login_source=desktop&appname=办公小浣熊客户端&state=<state>``
2. 登录成功 → 官方页面跳 ``office-raccoon://auth/callback?code=…&state=…``
   （自定义协议，浏览器打开会失败，但地址栏里有完整链接）
3. 用户把该链接粘贴回来；服务端校验 state 后
   ``POST {authBase}/login_with_authorization_code`` body ``{"authorization_code": code}``

网页部署无法注册自定义协议，所以回调走「粘贴链接」——与 Trae 手动回调同一形态。
"""
import secrets
import urllib.parse

from ... import config
from ..base import PlatformError, http_request
from .client import (auth_api_base, main_site_url, name_of_token,
                      user_id_of_token)

CALLBACK_SCHEME = "office-raccoon"
CALLBACK_HOST = "auth"
CALLBACK_PATH = "/callback"
APP_NAME = "办公小浣熊客户端"
LOGIN_SOURCE = "desktop"
CODE_EXPIRED = 200035

#: loopback 回调：授权页支持 ``desktop_callback=loopback``，会把 code 跳到
#: ``http://127.0.0.1:<端口>/auth/callback``（页面侧只接受 127.0.0.1 + 该路径，
#: 且 state 必须是 64 位小写十六进制）。
#: 本机部署时 18080 回调服务能直接接住；远程部署时浏览器地址栏会留下完整
#: 回调链接，用户复制回来即可。
RACCOON_CALLBACK_PATH = "/auth/callback"
RACCOON_CALLBACK_URL = (
    f"http://127.0.0.1:{config.TRAE_CALLBACK_PORT}{RACCOON_CALLBACK_PATH}")


def new_state() -> str:
    # 授权页对 loopback 回调要求 state 为 64 位小写十六进制
    return secrets.token_hex(32)


def build_authorize_url(state: str) -> str:
    query = urllib.parse.urlencode({
        "login_source": LOGIN_SOURCE,
        "appname": APP_NAME,
        "state": state,
        "desktop_callback": "loopback",
        "redirect": RACCOON_CALLBACK_URL,
    })
    return f"{main_site_url()}/code/authorize?{query}"


def parse_callback(raw_url: str, expected_state: str) -> str:
    """校验回调链接并取出授权码。

    两种形态都接受：
    - ``office-raccoon://auth/callback?code=…&state=…``（官方默认协议）
    - ``http://127.0.0.1:<端口>/auth/callback?code=…&state=…``（loopback 回调）
    """
    try:
        parsed = urllib.parse.urlparse(str(raw_url or "").strip())
    except ValueError:
        raise PlatformError("登录回调地址无效")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")
    custom = (parsed.scheme == CALLBACK_SCHEME
              and host in (CALLBACK_HOST, "")
              and path == CALLBACK_PATH)
    loopback = (parsed.scheme in ("http", "https")
                and host in ("127.0.0.1", "localhost", "::1")
                and path == RACCOON_CALLBACK_PATH)
    if not (custom or loopback):
        raise PlatformError(
            "登录回调地址无效（应为 office-raccoon://auth/callback… 或 "
            "http://127.0.0.1:<端口>/auth/callback…）")
    params = urllib.parse.parse_qs(parsed.query)
    code = (params.get("code") or params.get("authorization_code") or [""])[0].strip()
    state = (params.get("state") or [""])[0].strip()
    if not code:
        raise PlatformError("登录回调里没有授权码")
    if len(code) > 8192:
        raise PlatformError("授权码过长")
    if not state:
        raise PlatformError("登录回调里没有 state，请重新发起登录")
    if state != expected_state:
        raise PlatformError("登录回调 state 校验失败，请重新发起登录")
    return code


def exchange_code(code: str) -> dict:
    """授权码换凭证，返回可直接落库的 credentials。"""
    resp = http_request(
        "POST", f"{auth_api_base()}/login_with_authorization_code",
        {"Content-Type": "application/json"},
        body={"authorization_code": code.strip()}, timeout=30)
    status = resp.get("_status") or 200
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    try:
        code_num = int(resp.get("code")) if resp.get("code") is not None else None
    except (TypeError, ValueError):
        code_num = None
    if code_num == CODE_EXPIRED:
        raise PlatformError("授权码已失效，请重新发起网页登录")
    access = str(data.get("access_token") or "").strip()
    refresh = str(data.get("refresh_token") or "").strip()
    if status != 200 or not access or not refresh:
        message = (resp.get("message") or resp.get("msg") or "")
        if str(message) == "internal_server_error":
            message = "登录服务异常，请稍后重试"
        raise PlatformError(str(message) or f"网页登录换取凭证失败（HTTP {status}）")
    credentials = {
        "accessToken": access,
        "refreshToken": refresh,
        "uid": user_id_of_token(access),
    }
    name = name_of_token(access)
    if name:
        credentials["name"] = name
    for key in ("office_identity", "office_org_name", "office_org_role"):
        value = str(data.get(key) or "").strip()
        if value:
            credentials[key] = value
    return credentials