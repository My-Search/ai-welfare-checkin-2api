"""Qoder OAuth（设备授权 PKCE）与 PAT 交换。

移植自 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）的 ``account/oauth.go`` 与 ``internal/cosy/auth.go``：

**OAuth 设备授权**（服务端轮询，适合服务器部署）：
  1. 生成 PKCE（verifier/challenge=S256）+ nonce；
  2. 用户在 ``qoder.com.cn/device/selectAccounts?...`` 完成登录；
  3. 服务端轮询 ``openapi.qoder.com.cn/api/v1/deviceToken/poll``（404=未授权），
     成功后拿到 ``token``（device token, dt-...）与 ``refresh_token``（drt-...）；
  4. 用 device token 调 ``/api/v1/userinfo`` 补 uid/name。

**PAT 交换**：``drt-`` 前缀视为 refreshToken，其余为 personalToken；经
``/algo/api/v3/user/jobToken``（旧版签名）换出 ``securityOauthToken`` 等身份。
"""
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.request

from . import cosy, fingerprint, region
from .transport import _get_opener  # 复用直连 opener


# ---------------------------------------------------------------------------
# PKCE / nonce
# ---------------------------------------------------------------------------
def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


def _new_simple_id() -> str:
    return secrets.token_hex(16)


def build_login_url() -> tuple[str, str, str]:
    """构造登录 URL 与 PKCE 参数。

    返回 ``(login_url, verifier, nonce)``。
    """
    verifier, challenge = _pkce()
    nonce = _new_simple_id()
    params = {
        "nonce": nonce,
        "challenge": challenge,
        "challenge_method": "S256",
        "client_id": region.OAUTH_CLIENT_ID,
    }
    from urllib.parse import urlencode
    login_url = f"{region.DEVICE_LOGIN_BASE}?{urlencode(params)}"
    return login_url, verifier, nonce


def poll_token(nonce: str, verifier: str, timeout: int = 15) -> tuple[str, str, str]:
    """轮询 device token。未授权返回 ``("", "", "")``（404）；成功返回
    ``(device_token, refresh_token, expires_at)``。网络/其它错误抛 RuntimeError。"""
    from urllib.parse import urlencode
    url = f"{region.POLL_ENDPOINT}?{urlencode({'nonce': nonce, 'verifier': verifier, 'challenge_method': 'S256'})}"
    req = urllib.request.Request(url, method="GET")
    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "", "", ""       # 尚未授权
        raise RuntimeError(f"poll HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"poll 网络失败: {e.reason}") from e
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise RuntimeError("poll 响应不是合法 JSON") from None
    device_token = str(data.get("token") or "")
    refresh_token = str(data.get("refresh_token") or "")
    return device_token, refresh_token, data.get("expires_at")


def parse_expires_at(value) -> float:
    """把上游 ``expires_at``（ISO8601 字符串 / epoch 秒 / 毫秒）归一为 epoch 秒。

    无法识别或为长期哨兵（9999 年）时返回 0.0（表示「不下发明确过期」）。
    """
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts / 1000.0 if ts > 1e11 else ts
    s = str(value).strip()
    try:
        ts = float(s)
        return ts / 1000.0 if ts > 1e11 else ts
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def refresh_device_token(refresh_token: str, timeout: int = 15) -> dict:
    """用 ``drt-`` refresh token 换新的 device token / refresh token。

    实测（2026-09-30）：``POST /api/v1/deviceToken/refresh``，body
    ``{"refresh_token": "drt-..."}``，普通 JSON 即可（无需 cosy 签名）。
    返回 ``{"device_token","refresh_token","expires_at",...}``，二者均会轮换。

    凭据被平台明确拒绝（401）抛 ``RuntimeError`` 且 ``.rejected = True``，
    调用方据此把账号标记为「登录已失效」；网络等异常不加该标记，可下轮重试。
    """
    rt = (refresh_token or "").strip()
    if not rt:
        raise RuntimeError("refresh token 为空")
    data = json.dumps({"refresh_token": rt}).encode("utf-8")
    req = urllib.request.Request(region.DEVICE_REFRESH_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace") if e.fp else ""
        err = RuntimeError(f"refresh HTTP {e.code}: {detail[:200]}")
        # 401/403 = 刷新凭据本身失效（实测无效 drt- 返回 401 User not authenticated）
        # → 需重新登录；其它状态（如 5xx）只当作瞬时故障，下轮重试。
        err.rejected = e.code in (401, 403)  # noqa: B010
        raise err from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"refresh 网络失败: {e.reason}") from e
    try:
        out = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise RuntimeError("refresh 响应不是合法 JSON") from None
    if not isinstance(out, dict) or not out.get("device_token"):
        err = RuntimeError(f"refresh 响应缺少 device_token: {raw[:200]}")
        err.rejected = True  # noqa: B010
        raise err
    return out


# ---------------------------------------------------------------------------
# userinfo / plan
# ---------------------------------------------------------------------------
def fetch_userinfo(device_token: str, timeout: int = 15) -> dict:
    """用 device token 拉取用户信息（Bearer）。"""
    req = urllib.request.Request(region.USERINFO_BASE, method="GET")
    req.add_header("Authorization", f"Bearer {device_token}")
    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"userinfo HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"userinfo 网络失败: {e.reason}") from e
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise RuntimeError("userinfo 响应不是合法 JSON") from None


def _resolve_user_id(info: dict) -> str:
    for k in ("id", "userId", "uid"):
        v = info.get(k)
        if v:
            return str(v)
    return ""


# ---------------------------------------------------------------------------
# PAT → jobToken 交换
# ---------------------------------------------------------------------------
def exchange_job_token(pat: str, timeout: int = 15) -> dict:
    """PAT（或 drt- refresh token）换取身份信息（含 securityOauthToken）。

    ``drt-`` 前缀视为 refreshToken，其余为 personalToken。机器头按凭证稳定派生。
    """
    pat = (pat or "").strip()
    if not pat:
        raise RuntimeError("PAT 为空")
    date = cosy.current_date()
    sig = cosy.sign_legacy(date)

    if pat.startswith("drt-"):
        personal_token, refresh_token = "", pat
    else:
        personal_token, refresh_token = pat, ""

    inner = {
        "personalToken": personal_token,
        "securityOauthToken": "",
        "refreshToken": refresh_token,
        "needRefresh": refresh_token != "",
        "authInfo": {},
    }
    outer = {"payload": json.dumps(inner, ensure_ascii=False), "encodeVersion": "1"}
    body = cosy.encode(json.dumps(outer, ensure_ascii=False).encode("utf-8"))

    seed = fingerprint.fingerprint_seed("", pat)
    headers = {
        "cosy-machinetoken": fingerprint.derive_machine_token(seed),
        "cosy-machinetype": fingerprint.derive_machine_type(seed),
        "cosy-machineid": fingerprint.derive_machine_id(seed),
        "login-version": "v2",
        "appcode": cosy.APP_CODE,
        "accept": "application/json",
        "accept-encoding": "identity",
        "cosy-version": cosy.COSY_VERSION,
        "cosy-clienttype": "5",
        "date": date,
        "signature": sig,
        "content-type": "application/json",
        "user-agent": "Qoder/3.8.0 (Windows NT 10.0; Win64; x64)",
    }
    req = urllib.request.Request(region.JOB_TOKEN_URL, data=body.encode("utf-8"),
                                 method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise RuntimeError(f"jobToken HTTP {e.code}: {detail[:200]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"jobToken 网络失败: {e.reason}") from e
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise RuntimeError("jobToken 响应不是合法 JSON") from None


def build_account_from_device_token(device_token: str, refresh_token: str,
                                    expires_at=None) -> dict:
    """device token → 账号信息 dict（uid/name/credentials）。"""
    info = fetch_userinfo(device_token)
    uid = _resolve_user_id(info) or "qoder"
    name = str(info.get("name") or info.get("email") or uid)
    credentials = {
        "uid": uid,
        "name": name,
        "email": str(info.get("email") or ""),
        "userType": str(info.get("userType") or "personal_standard"),
        "deviceToken": device_token,
        "refreshToken": refresh_token,
        "region": "cn",
    }
    exp = parse_expires_at(expires_at)
    if exp > 0:
        credentials["expiresAt"] = exp
    return {"uid": uid, "name": name, "credentials": credentials}


def build_account_from_pat(pat: str) -> dict:
    """PAT → 账号信息 dict。"""
    jt = exchange_job_token(pat)
    uid = str(jt.get("id") or jt.get("uid") or "qoder")
    name = str(jt.get("name") or jt.get("email") or uid)
    security = str(jt.get("securityOauthToken") or "")
    refresh = str(jt.get("refreshToken") or "")
    # jobToken 换出的 securityOauthToken 即后续 cosy 会话的 device token；
    # 若上游只回 refreshToken（drt-），同样保存以备刷新。
    credentials = {
        "uid": uid,
        "name": name,
        "email": str(jt.get("email") or ""),
        "userType": str(jt.get("userType") or "personal_standard"),
        "deviceToken": security or pat,
        "refreshToken": refresh,
        "authMode": "pat",
        "region": "cn",
    }
    return {"uid": uid, "name": name, "credentials": credentials}
