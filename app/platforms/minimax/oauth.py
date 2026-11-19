"""MiniMax Code 登录：OAuth 设备码 + PKCE S256（client ``mcode-public``）。

流程（对齐 mcode ``/login`` 与 magpie ``startDevice``/``pollDevice``）：

1. ``start_device``：``POST {account}/oauth2/device/code``（client_id/scope/
   audience + code_challenge S256）→ ``user_code`` + 验证地址；
2. 用户在浏览器确认 code，本服务 ``poll_token`` 轮询 ``POST {account}/oauth2/token``
   （``grant_type=device_code``）：``authorization_pending`` / ``slow_down`` 继续，
   成功即得 access + **一次性** refresh；
3. ``identity`` 补 ``realUserID``（账号 API 签名调用，签到/额度都要它）。

MiniMax 自己的变体（magpie 实测）：响应可能**不给 ``device_code``**，只给
``user_code`` + ``expired_in``（毫秒绝对时刻），此时轮询体用 ``user_code``
而非 ``device_code``，``interval`` 单位也是毫秒。

刷新：refresh token **一次性**（换新即作废旧），故只在 :class:`BaseClient`
的单账号刷新互斥里花一次；被拒的终态只有 ``invalid_grant`` + HTTP 400，
其它失败（5xx/超时）都保留登录态。
"""
import base64
import hashlib
import json
import secrets
import time
import urllib.parse

from ..base import PlatformError, http_request
from . import constants as C

#: 流程有效期（router 落库用；设备码本身通常 10 分钟）
FLOW_TTL = C.DEVICE_CODE_TTL


def _now_ms() -> int:
    return int(time.time() * 1000)


def _pkce_pair() -> tuple[str, str]:
    """PKCE S256：``(verifier, challenge)``。

    verifier 是 32 字节随机数的 base64url（无填充）；challenge 是
    ``sha256(verifier)`` 的 base64url——注意 JS 侧 ``update(verifier, "ascii")``，
    verifier 本身全在 ASCII 范围内，两者等价。
    """
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def _post_form(site: dict, path: str, fields: dict,
               timeout: int = 30) -> tuple[dict, int]:
    """POST 表单到 OAuth 端点 → ``(响应体, HTTP 状态)``；非 JSON 抛错。"""
    body = urllib.parse.urlencode(fields).encode("utf-8")
    resp = http_request(
        "POST", f"{site['account']}{path}",
        {"Accept": "application/json",
         "Content-Type": "application/x-www-form-urlencoded",
         "Content-Length": str(len(body))},
        body=body, timeout=timeout, include_status=True)
    if not isinstance(resp, dict):
        raise PlatformError("MiniMax 登录服务响应格式异常")
    status = int(resp.get("_status") or 200)
    if resp.get("_raw") is not None and "_raw" in resp:
        raise PlatformError(f"MiniMax 登录服务返回非 JSON（HTTP {status}）")
    return resp, status


def _token_of(body: dict, refresh: str = "") -> dict:
    """token 应答归一：``{access, refresh, expiresAt, subject, accountId}``。"""
    access = str(body.get("access_token") or "").strip()
    expires_in = body.get("expires_in")
    try:
        expires_in = int(expires_in)
    except (TypeError, ValueError):
        expires_in = 0
    if not access or expires_in <= 0:
        raise PlatformError("MiniMax 登录服务返回的 token 不完整")
    claims = _jwt_claims(access)
    return {
        "accessToken": access,
        "refreshToken": str(body.get("refresh_token") or refresh or "").strip(),
        "expiresAt": time.time() + expires_in,
        "subject": str(claims.get("sub") or ""),
        "accountId": str(claims.get("account_id") or ""),
    }


def _jwt_claims(token: str) -> dict:
    """JWT payload（解不开就返回空 dict；token 结构变化不该炸登录）。"""
    try:
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# 设备码
# ---------------------------------------------------------------------------
def start_device(site: dict) -> dict:
    """申请设备码 → 流程上下文（verifier / 轮询体 / 验证地址 / 截止时刻）。"""
    verifier, challenge = _pkce_pair()
    body, status = _post_form(site, "/oauth2/device/code", {
        "client_id": C.CLIENT_ID,
        "scope": C.SCOPE,
        "audience": C.AUDIENCE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    if status >= 400 or body.get("error"):
        said = body.get("error_description") or body.get("error") or f"HTTP {status}"
        raise PlatformError(f"MiniMax 设备码申请失败：{said}")

    user_code = str(body.get("user_code") or "").strip()
    device_code = str(body.get("device_code") or "").strip()
    uri = str(body.get("verification_uri") or body.get("verification_url") or "").strip()
    if not user_code or not uri:
        raise PlatformError("MiniMax 设备码响应缺少 user_code / 验证地址")

    # MiniMax 变体：无 device_code、有 user_code + expired_in（绝对毫秒）
    by_user = not device_code
    expires_in = _positive_int(body.get("expires_in"))
    expired_in = _positive_int(body.get("expired_in"))
    interval = _positive_int(body.get("interval"))
    if by_user:
        ttl = (_seconds_until(expired_in) if expired_in else 0) or C.DEVICE_CODE_TTL
        interval_ms = interval if interval else 5000
    else:
        ttl = expires_in or C.DEVICE_CODE_TTL
        interval_ms = (interval or 5) * 1000
    poll = {"user_code": user_code} if by_user else {"device_code": device_code}
    return {
        "site": site["id"],
        "code_verifier": verifier,
        "user_code": user_code,
        "poll": poll,
        "url": str(body.get("verification_uri_complete") or uri),
        "interval_ms": max(1000, interval_ms),
        "deadline": time.time() + ttl,
    }


def _positive_int(value) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _seconds_until(ms: int) -> int:
    """绝对毫秒时刻 → 距现在的秒数（``expired_in`` 的两种口径都兼容）。"""
    if ms >= 10 ** 12:                     # 绝对毫秒
        return max(0, int((ms - _now_ms()) / 1000))
    return ms                              # 已是秒数


def poll_token(site: dict, flow: dict) -> dict:
    """轮询一次 token 端点。

    返回 ``{"status": "pending"}`` / ``{"status": "expired"}`` /
    ``{"status": "ready", "credentials": {...}}``；显式拒绝抛 PlatformError。
    """
    if time.time() >= float(flow.get("deadline") or 0):
        return {"status": "expired"}
    fields = {
        "grant_type": C.DEVICE_GRANT,
        **(flow.get("poll") or {}),
        "client_id": C.CLIENT_ID,
        "code_verifier": str(flow.get("code_verifier") or ""),
    }
    try:
        body, status = _post_form(site, "/oauth2/token", fields, timeout=30)
    except PlatformError:
        # 网络/非 JSON：当作临时失败继续等（设备码轮询重试语义）
        return {"status": "pending"}

    error = str(body.get("error") or "").strip()
    if error in C.DEVICE_PENDING_ERRORS:
        return {"status": "pending"}
    if error in C.DEVICE_FATAL_ERRORS:
        said = body.get("error_description") or error
        if error == "access_denied":
            said = "登录被拒绝"
        elif error == "expired_token":
            return {"status": "expired"}
        raise PlatformError(f"MiniMax 登录失败：{said}")
    if error:
        raise PlatformError(f"MiniMax 登录失败：{error}")
    if status >= 400:
        raise PlatformError(f"MiniMax 登录服务返回 HTTP {status}")
    if not body.get("access_token"):
        return {"status": "pending"}
    return {"status": "ready", "credentials": _token_of(body)}


def refresh_access(site: dict, refresh_token: str) -> dict:
    """refresh token 换新 token 包（**一次性**：换完旧的即作废）。"""
    refresh_token = str(refresh_token or "").strip()
    if not refresh_token:
        raise PlatformError("MiniMax 凭证缺少 refreshToken，请重新登录")
    body, status = _post_form(site, "/oauth2/token", {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": C.CLIENT_ID,
        "scope": C.SCOPE,
        "audience": C.AUDIENCE,
    })
    error = str(body.get("error") or "").strip()
    if error or status >= 400:
        said = body.get("error_description") or error or f"HTTP {status}"
        # 只有 invalid_grant + 400 是终态；其它保留登录态（等下次再试）
        dead = error == C.DEAD_REFRESH_ERROR and status == 400
        raise PlatformError(f"MiniMax 刷新失败：{said}" + ("（请重新登录）" if dead else ""))
    return _token_of(body, refresh_token)


def is_dead_refresh_error(exc: Exception) -> bool:
    """异常是否为「登录已被拒」的终态（而不是这次没换成）。"""
    text = str(exc)
    return "请重新登录" in text and C.DEAD_REFRESH_ERROR in text
