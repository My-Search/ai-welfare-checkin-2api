"""DevEco Code 华为账号登录与令牌校验（网页授权回调 / 粘贴 JWT 共用）。

流程（DevEco Code 0.3.1-stable 实测）：
1. 浏览器打开 ``{studio}/console/DevEcoIDE/apply?port=10101&appid=1008&code=<state>``；
2. 华为登录页向本机 ``http://localhost:10101/callback`` 提交 POST 表单（``code`` /
   ``tempToken`` / ``siteId``；``quit=true|access_denied`` 表示取消），地址栏不带参数，
   因此服务端部署需要靠本地回调助手把表单参数转发回应用；
3. 用 ``tempToken`` 调 ``temptoken/check`` 换回 JWT；
4. 用 JWT 调 ``jwToken/check``（``jwtToken`` / ``refresh`` 都放请求头）拿 30 分钟
   accessToken；JWT 本身是长期凭证，续期只是再次 ``refresh: true`` 校验。
"""
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

from app.platforms.base import PlatformError, http_request

from .protocol import (
    ACCESS_TTL_SECONDS,
    APP_ID,
    AUTH_HEADERS,
    CHINA_ACCOUNT_ONLY,
    JW_TOKEN_CHECK_PATH,
    LOGIN_APPLY_PATH,
    PORTS,
    REAL_NAME,
    STUDIO,
    TEMP_TOKEN_CHECK_PATH,
    decode_jwt,
)


class JwtExpired(PlatformError):
    """华为明确拒绝了该 JWT（登录已失效，需要重新登录）。"""


class CallbackMismatch(PlatformError):
    """回调链接的 code 与当前登录流程不匹配（流程不应被结束）。"""


def new_state() -> str:
    return uuid.uuid4().hex


def build_authorize_url(state: str, port: int = PORTS[0]) -> str:
    query = urlencode({"port": port, "appid": APP_ID, "code": state})
    return f"{STUDIO}{LOGIN_APPLY_PATH}?{query}"


def parse_callback(raw: str) -> dict:
    """解析粘贴的回调链接或查询串；只接受本机 ``/callback`` 链接。"""
    text = str(raw or "").strip()
    if not text:
        raise PlatformError("回调链接为空")
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme not in ("http", "https"):
            raise PlatformError("回调链接协议不正确（应为 http://127.0.0.1:10101/callback?...）")
        if (parts.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
            raise PlatformError("回调链接不是本机地址（应形如 http://127.0.0.1:10101/callback?...）")
        if parts.path != "/callback":
            raise PlatformError("回调链接路径不是 /callback")
        query = parts.query
    else:
        query = text
        if query.startswith("/callback"):
            query = query[len("/callback"):]
        query = query.lstrip("?")
        if "=" not in query:
            raise PlatformError("无法解析回调链接（需要 /callback?code=…&tempToken=…&siteId=…）")
    parsed = parse_qs(query, keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items() if v}


def validate_callback(params: dict, state: str) -> str:
    """校验回调参数，返回 tempToken；不匹配抛 CallbackMismatch。"""
    if str(params.get("code") or "") != str(state or ""):
        raise CallbackMismatch(
            "回调链接的 code 与本次登录不匹配（可能粘贴了旧的授权链接），请重新获取授权链接后再试")
    quit_flag = params.get("quit")
    if quit_flag in ("true", "access_denied"):
        raise PlatformError("已在浏览器中取消登录")
    temp_token = str(params.get("tempToken") or "").strip()
    site_id = params.get("siteId")
    if not temp_token or not site_id:
        raise PlatformError("登录页没有返回 tempToken（请确认已用华为账号完成授权）")
    if str(site_id) != "1":
        raise PlatformError(CHINA_ACCOUNT_ONLY)
    return temp_token


def _status_and_text(resp: dict) -> tuple[int, str]:
    """http_request 返回值 → (HTTP 状态, 文本)。"""
    status = int(resp.get("_status", 200) or 200)
    if "_raw" in resp:
        return status, str(resp.get("_raw") or "")
    data = resp.get("_data")
    if isinstance(data, str):
        return status, data
    return status, ""


def jwt_for(temp_token: str) -> str:
    """用回调 tempToken 换取 JWT（响应为纯文本 JWT）。"""
    query = urlencode({
        "tempToken": str(temp_token).split("&")[0],
        "site": "CN",
        "version": "1.0.0",
        "appid": APP_ID,
    })
    resp = http_request("GET", f"{STUDIO}{TEMP_TOKEN_CHECK_PATH}?{query}",
                        dict(AUTH_HEADERS), timeout=30, include_status=True)
    status, text = _status_and_text(resp)
    if status != 200:
        raise PlatformError(f"华为账号登录：换取令牌返回 HTTP {status}")
    jwt = text.strip()
    if len(jwt.split(".")) != 3:
        raise PlatformError("华为账号登录：换取令牌未返回 JWT")
    return jwt


def check_jwt(jwt: str, refresh: bool = False) -> dict:
    """校验 JWT 并取 accessToken；返回 ``{access, real_name}``。

    JWT 被拒（401/403、``status`` 非真、缺 accessToken、非大陆账号）抛
    :class:`JwtExpired`；其它 HTTP/解析错误抛普通 :class:`PlatformError`。
    """
    headers = dict(AUTH_HEADERS)
    headers.update({
        "refresh": "true" if refresh else "false",
        "jwtToken": str(jwt or ""),
    })
    resp = http_request("GET", f"{STUDIO}{JW_TOKEN_CHECK_PATH}", headers,
                        timeout=30, include_status=True)
    status = int(resp.get("_status", 200) or 200)
    if status in (401, 403):
        raise JwtExpired(f"华为账号拒绝了该登录（HTTP {status}），请重新登录")
    if status != 200:
        raise PlatformError(f"华为账号令牌校验返回 HTTP {status}")
    if "_raw" in resp:
        raise PlatformError("华为账号令牌校验未返回 JSON")
    body = {k: v for k, v in resp.items() if k != "_status"}
    info = body.get("userInfo")
    if not body.get("status") or not isinstance(info, dict) or not info.get("accessToken"):
        raise JwtExpired("华为账号不再接受该登录，请重新登录")
    national = str(info.get("nationalCode") or "").strip().upper()
    if national != "CN":
        raise JwtExpired(CHINA_ACCOUNT_ONLY)
    raw_real = info.get("realName")
    real_name = raw_real is True or (
        isinstance(raw_real, str) and raw_real.strip().lower() == "true")
    return {"access": str(info["accessToken"]), "real_name": real_name}


def signed_in(jwt: str, now: float | None = None) -> dict:
    """用 JWT 完成登录：校验（必要时带 refresh 复查实名）→ 返回完整凭证。"""
    result = check_jwt(jwt, False)
    real_name = result["real_name"]
    if not real_name:
        # 不带 refresh 时华为可能回 JWT 签发时的旧实名状态：再带 refresh 复查一次
        result = check_jwt(jwt, True)
        real_name = result["real_name"]
    if not real_name:
        raise PlatformError(REAL_NAME)
    claims = decode_jwt(jwt)
    raw_uid = claims.get("userId")
    user_id = ""
    if isinstance(raw_uid, str):
        user_id = raw_uid
    elif isinstance(raw_uid, (int, float)) and not isinstance(raw_uid, bool):
        user_id = str(raw_uid)
    raw_name = claims.get("userName")
    username = raw_name.strip() if isinstance(raw_name, str) else ""
    now_ts = time.time() if now is None else float(now)
    credentials = {
        "accessToken": result["access"],
        "refreshToken": jwt,
        "expiresAt": now_ts + ACCESS_TTL_SECONDS,
        "issuedAt": now_ts,
    }
    uid = user_id or username
    if uid:
        credentials["uid"] = uid
    if username:
        credentials["username"] = username
    return credentials


def complete_login(temp_token: str) -> dict:
    """回调 tempToken → JWT → 完整登录凭证（含 accessToken/uid）。"""
    return signed_in(jwt_for(temp_token), time.time())
