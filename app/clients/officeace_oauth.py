"""OfficeAce 果办 OAuth 登录（华为云 PKCE + DPoP + STS）。

流程（参考 Agent2API ``providers/officeace/oauth.rs``）：

1. ``POST {CLOUD}/v1/claw/auth/state`` → ``state``（免鉴权）
2. 生成 PKCE verifier/challenge 与 P-256 DPoP 密钥对，拼授权地址
3. 用户在华为云登录后，云端回调页落库授权码；服务端轮询
   ``GET {CLOUD}/v1/claw/auth/code?state=``（202 = 还在等，200 = 拿到 code）
4. ``POST {STS}/v1/oauth2/tokens``（表单 + ``DPoP`` 头）→ 临时 AK/SK/STS + refresh_token
5. ``GET {CLOUD}/v1/claw/client-permission-validate``（SDK-HMAC）→ 身份 + model_info
6. ``model_info`` 为空 → ``POST /v1/claw/client-subscription`` 自动开通
7. 从 model_info 解出网关 Basic 凭据（baseUrl / modelAppKey / modelAppSecret）

续期用第 3 步落盘的 refresh_token + 同一把 DPoP 私钥（``refresh``）。
"""
import base64
import hashlib
import json
import os
import time
import uuid
from urllib.parse import quote, urlencode

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .base import PlatformError, http_request
from .officeace import parse_ts, sign_request

CLOUD_BASE = os.environ.get(
    "OFFICEACE_CLOUD_BASE",
    "https://agentarts.cn-southwest-2.myhuaweicloud.com").rstrip("/")
AUTH_BASE = os.environ.get("OFFICEACE_AUTH_BASE", "https://auth.huaweicloud.com").rstrip("/")
CLIENT_ID = "pdp5_for_agentarts"
REDIRECT_URI = f"{CLOUD_BASE}/v1/claw/auth/callback"
TOKEN_URL = os.environ.get(
    "OFFICEACE_TOKEN_URL", "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens")
REGION = "cn-southwest-2"
IAM_BASE = os.environ.get("OFFICEACE_IAM_BASE", "https://iam.myhuaweicloud.com").rstrip("/")
LOGIN_TTL = 600

_UA = {"Accept": "application/json", "Content-Type": "application/json"}


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    text = str(text or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_pkce() -> tuple[str, str]:
    verifier = _b64u(os.urandom(32))
    challenge = _b64u(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def generate_dpop() -> dict:
    """生成一把 P-256 密钥，返回可落盘的私有 JWK（含公钥字段）。"""
    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.private_numbers()
    public = numbers.public_numbers
    return {
        "kty": "EC", "crv": "P-256",
        "x": _b64u(public.x.to_bytes(32, "big")),
        "y": _b64u(public.y.to_bytes(32, "big")),
        "d": _b64u(numbers.private_value.to_bytes(32, "big")),
    }


def _public_jwk(private_jwk: dict) -> dict:
    return {k: private_jwk[k] for k in ("kty", "crv", "x", "y")}


def _load_key(private_jwk: dict):
    d = private_jwk.get("d") or ""
    if not d:
        raise PlatformError("OfficeAce DPoP 私钥缺失，请重新登录")
    return ec.derive_private_key(int.from_bytes(_b64u_decode(d), "big"), ec.SECP256R1())


def dpop_proof(private_jwk: dict, method: str, url: str, now_ms: int | None = None) -> str:
    """生成 DPoP proof（ES256，header 内嵌公钥）。"""
    header = {"alg": "ES256", "typ": "dpop+jwt", "jwk": _public_jwk(private_jwk)}
    payload = {
        "htm": method.upper(),
        "htu": url,
        "iat": int((now_ms if now_ms is not None else time.time() * 1000) // 1000),
        "jti": uuid.uuid4().hex + uuid.uuid4().hex,  # 32 字节十六进制
    }
    signing_input = (
        _b64u(json.dumps(header, separators=(",", ":")).encode())
        + "." + _b64u(json.dumps(payload, separators=(",", ":")).encode()))
    der = _load_key(private_jwk).sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return signing_input + "." + _b64u(signature)


# ---------------------------------------------------------------------------
# 第一步：state / 授权地址
# ---------------------------------------------------------------------------
def fetch_state() -> str:
    resp = http_request("POST", f"{CLOUD_BASE}/v1/claw/auth/state", _UA, body={}, timeout=30)
    if resp.get("_status") and resp["_status"] != 200:
        raise PlatformError(f"云端申请 state 失败（HTTP {resp['_status']}）")
    state = str(resp.get("state") or "").strip()
    if not state:
        raise PlatformError("云端没返回 state")
    return state


def build_authorize_url(state: str, challenge: str) -> str:
    inner = (
        f"{AUTH_BASE}/authui/v1/oauth2/authorize?client_id={CLIENT_ID}"
        f"&code_challenge={quote(challenge, safe='')}"
        f"&code_challenge_method=SHA-256"
        f"&state={quote(state, safe='')}"
        f"&scope=openid"
        f"&redirect_uri={quote(REDIRECT_URI, safe='')}"
        f"&response_type=code")
    return f"{AUTH_BASE}/authui/login.html?service={quote(inner, safe='')}"


def start_flow() -> dict:
    """发起一轮登录：返回 state / auth_url / verifier / dpopKey。"""
    state = fetch_state()
    verifier, challenge = new_pkce()
    dpop = generate_dpop()
    return {
        "state": state,
        "auth_url": build_authorize_url(state, challenge),
        "code_verifier": verifier,
        "dpopKey": dpop,
    }


def poll_code(state: str) -> str | None:
    """取一次授权码：``None`` = 用户还没登完（202 / 200 空响应）；拿到 code 返回字符串。"""
    resp = http_request(
        "GET", f"{CLOUD_BASE}/v1/claw/auth/code?state={quote(state, safe='')}",
        {"Accept": "application/json"}, timeout=30, include_status=True)
    status = resp.get("_status") or 200
    if status == 202:
        return None
    if status == 404:
        raise PlatformError("授权码已失效或 state 不认识，请重新发起登录")
    if status != 200:
        raise PlatformError(f"取授权码返回 HTTP {status}")
    if resp.get("error"):
        raise PlatformError(f"云端拒绝：{resp.get('error_msg') or resp['error']}")
    # 上游不同版本把码放在顶层或 data 下，两种都收
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    code = str(resp.get("code") or resp.get("authorization_code")
               or data.get("code") or data.get("authorization_code") or "").strip()
    if not code:
        # 200 但还没有码：当作「仍在等待」，避免一次空响应就把整轮登录判失败。
        # 真正的作废由 404 表达；超过流程 TTL 后前端会收到 expired。
        print(f"[officeace-oauth] 轮询未取到授权码（HTTP {status}）："
              f"{str(resp)[:200]}", flush=True)
        return None
    return code


# ---------------------------------------------------------------------------
# 第四步：授权码 → 临时 AK/SK
# ---------------------------------------------------------------------------
def _token_request(form: list[tuple[str, str]], dpop_jwk: dict) -> dict:
    proof = dpop_proof(dpop_jwk, "POST", TOKEN_URL)
    body = urlencode(form).encode()
    resp = http_request("POST", TOKEN_URL, {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "DPoP": proof,
    }, body=body, timeout=30)
    status = resp.get("_status") or 200
    if status != 200:
        detail = (resp.get("error_description") or resp.get("error_msg")
                  or resp.get("error") or "")
        raise PlatformError(f"令牌端点被拒（HTTP {status}）{('：' + str(detail)) if detail else ''}")
    creds = resp.get("credentials") or {}
    if not (creds.get("access_key_id") and creds.get("secret_access_key")):
        raise PlatformError("令牌端点没返回临时凭据")
    return resp


def _identity_of(payload: dict) -> dict:
    """从响应里的 id_token / refresh_token 解身份（名字常在 refresh_token 里）。"""
    out = {"user_name": "", "account_id": "", "principal_id": ""}
    for token_key in ("id_token", "refresh_token"):
        token = payload.get(token_key)
        if not isinstance(token, str) or token.count(".") < 2:
            continue
        try:
            claims = json.loads(_b64u_decode(token.split(".")[1]))
        except Exception:
            continue
        profile = claims.get("user_profile") if isinstance(claims, dict) else None
        if isinstance(profile, dict):
            out["user_name"] = out["user_name"] or str(profile.get("account_name") or "")
            out["account_id"] = out["account_id"] or str(profile.get("account_id") or "")
            out["principal_id"] = out["principal_id"] or str(
                profile.get("principal_id") or "")
        if not out["user_name"]:
            out["user_name"] = str(claims.get("preferred_username")
                                     or claims.get("name") or "")
    return out


def exchange_code(code: str, verifier: str, dpop_jwk: dict) -> dict:
    """授权码换临时凭据（含 refresh_token / 到期时刻 / 身份）。"""
    payload = _token_request([
        ("client_id", CLIENT_ID),
        ("code", code.strip()),
        ("code_verifier", verifier),
        ("grant_type", "authorization_code"),
        ("redirect_uri", REDIRECT_URI),
    ], dpop_jwk)
    creds = payload.get("credentials") or {}
    expires_at = parse_ts(creds.get("expiration")) or (time.time() + 2 * 3600)
    identity = _identity_of(payload)
    return {
        "accessKeyId": str(creds.get("access_key_id") or ""),
        "secretAccessKey": str(creds.get("secret_access_key") or ""),
        "securityToken": str(creds.get("security_token") or ""),
        "projectId": str(creds.get("project_id") or ""),
        "expiresAt": expires_at,
        "refreshToken": str(payload.get("refresh_token") or ""),
        **identity,
    }


def refresh(dpop_jwk: dict, refresh_token: str) -> dict:
    """refresh_token → 新临时 AK/SK（token 一次性轮换，必须把 nextRefreshToken 落盘）。"""
    if not str(refresh_token or "").strip():
        raise PlatformError("OfficeAce 账号没有 refresh token，无法续期")
    payload = _token_request([
        ("client_id", CLIENT_ID),
        ("grant_type", "refresh_token"),
        ("refresh_token", refresh_token.strip()),
    ], dpop_jwk)
    creds = payload.get("credentials") or {}
    identity = _identity_of(payload)
    return {
        "accessKeyId": str(creds.get("access_key_id") or ""),
        "secretAccessKey": str(creds.get("secret_access_key") or ""),
        "securityToken": str(creds.get("security_token") or ""),
        "projectId": str(creds.get("project_id") or ""),
        "expiresAt": parse_ts(creds.get("expiration")) or (time.time() + 2 * 3600),
        "refreshToken": str(payload.get("refresh_token") or refresh_token),
        **identity,
    }


# ---------------------------------------------------------------------------
# 第五 ~ 七步：权限校验 / 开通 / 网关凭据
# ---------------------------------------------------------------------------
def _sdk_call(method: str, url: str, headers: dict, body: bytes,
              credential: dict) -> dict:
    signed, _, _, _ = sign_request(
        method, url, headers, body, credential, REGION, "SDK")
    resp = http_request(method, url, dict(signed), body=body or None, timeout=30)
    status = resp.get("_status") or 200
    if status != 200:
        detail = resp.get("error_msg") or resp.get("error_message") or resp.get("error") or ""
        raise PlatformError(f"控制面请求失败（HTTP {status}）"
                            f"{('：' + str(detail)) if detail else ''}")
    return resp


def resolve_project_id(cred: dict) -> str:
    try:
        payload = _sdk_call("GET", f"{IAM_BASE}/v3/projects", {}, b"", cred)
    except PlatformError:
        return ""
    for item in payload.get("projects") or []:
        if not isinstance(item, dict):
            continue
        if item.get("name") == REGION and item.get("enabled", True) and item.get("id"):
            return str(item["id"])
    return ""


def fetch_permission(cred: dict) -> tuple[dict, dict]:
    """返回 ``(model_info, identity)``；model_info 可能为空（= 尚未开通）。"""
    payload = _sdk_call(
        "GET", f"{CLOUD_BASE}/v1/claw/client-permission-validate",
        {"x-subscription-type": "v2"}, b"", cred)
    model_info = payload.get("model_info")
    if not isinstance(model_info, dict):
        sub = payload.get("subscription")
        model_info = sub.get("model_info") if isinstance(sub, dict) else None
    if not isinstance(model_info, dict):
        model_info = payload.get("modelInfo")
    identity = {
        "account_id": str(payload.get("account_id") or "").strip(),
        "principal_id": str(payload.get("principal_id") or "").strip(),
    }
    return (model_info if isinstance(model_info, dict) else {}), identity


def subscribe_model_info(cred: dict) -> dict:
    body = b"{}"
    payload = _sdk_call(
        "POST", f"{CLOUD_BASE}/v1/claw/client-subscription",
        {"Content-Type": "application/json;charset=utf8",
         "x-subscription-type": "v2"}, body, cred)
    model_info = payload.get("model_info")
    if not isinstance(model_info, dict):
        raise PlatformError("开通成功但云端仍未返回模型网关信息，请稍后重试")
    return model_info


def gateway_of(model_info: dict) -> tuple[str, str, str]:
    auth = model_info.get("model_auth_info") or {}
    key = str(auth.get("model_app_key") or "").strip()
    secret = str(auth.get("model_app_secret") or "").strip()
    if not key or not secret:
        raise PlatformError("云端返回的模型信息缺少 model_app_key / model_app_secret")
    host = str(model_info.get("model_api_url_base") or "").strip()
    host = host.removeprefix("https://").removeprefix("http://").rstrip("/")
    if not host:
        raise PlatformError("云端返回的模型信息缺少 model_api_url_base")
    base = f"https://{host}"
    if not base.endswith("/v2"):
        base += "/v2"
    return base, key, secret


def finish_flow(context: dict, code: str) -> dict:
    """完整收尾：换码 → 补 project_id → 权限校验 → 开通（如需）→ 网关凭据。"""
    dpop = context.get("dpopKey") or {}
    verifier = context.get("code_verifier") or ""
    temp = exchange_code(code, verifier, dpop)
    cred = {
        "accessKeyId": temp["accessKeyId"],
        "secretAccessKey": temp["secretAccessKey"],
        "securityToken": temp["securityToken"],
        "projectId": temp["projectId"],
    }
    if not cred["projectId"]:
        cred["projectId"] = resolve_project_id(cred)
    model_info, identity = fetch_permission(cred)
    if not model_info:
        model_info = subscribe_model_info(cred)
    base_url, app_key, app_secret = gateway_of(model_info)
    return {
        "baseUrl": base_url,
        "modelAppKey": app_key,
        "modelAppSecret": app_secret,
        "accessKeyId": cred["accessKeyId"],
        "secretAccessKey": cred["secretAccessKey"],
        "securityToken": cred["securityToken"],
        "projectId": cred["projectId"],
        "expiresAt": temp["expiresAt"],
        "refreshToken": temp.get("refreshToken", ""),
        "dpopKey": dpop,
        "uid": identity.get("account_id") or temp.get("account_id") or "",
        "accountId": identity.get("account_id") or temp.get("account_id") or "",
        "principalId": identity.get("principal_id") or temp.get("principal_id") or "",
        "name": temp.get("user_name", ""),
    }