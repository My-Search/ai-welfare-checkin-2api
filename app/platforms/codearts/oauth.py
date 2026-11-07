"""CodeArts 登录：华为云 OAuth PKCE + DPoP + 一次性回调码交换。

流程（对齐官方 IDE 与 magpie packages/codearts；回调行为以 Agent2API
``login/codearts.rs`` 的实测注释为准）：

1. ``start``：生成 PKCE 对 + DPoP 密钥对 + ``ticket_id``，拼授权页 URL
   （``port`` + ``auth_callback_url`` 双参；**ticket_id 是门户回传的配对键**，
   我们自己的 state 门户不认也从不回传）；
2. 用户在华为门户登录 → 浏览器跳 loopback 回调 → **18080 共享回调服务**
   接住**两段式**回调：
   - 第一段 ``?secret=…&redirect=…``：原样 307 跳门户给的 redirect（不跳
     永远等不到 code），secret 记下供 ticket 通道兜底；
   - 第二段 ``?code=…``：真正的授权码，**可能不带任何配对信息**（无
     ticket_id 时进无配对队列由活跃流程认领）；
   网页部署收不到 loopback 时用户粘贴链接兜底（code/secret 链接都收）；
3. ``exchange``：授权码 + code_verifier + DPoP 证明头 POST STS 换临时
   AK/SK/security-token + **一次性** refresh_token；粘贴的是 secret 链接时走
   ``/snap-manager/v1/login/ticket`` 通道（**不带 refresh_token**，账号约
   一小时后需重新登录）；
4. 凭证整包（含 verifier/DPoP 私钥/session id）JSON 存进账号
   ``credentials``，刷新复用同一 verifier 与 DPoP 密钥。

刷新令牌是一次性的：续期只写被续的凭证（BaseClient 单账号刷新互斥已保证）；
被 STS 永久拒绝（ExpiredRefreshToken/STS5.1806）才算登录失效，瞬时失败保留。
"""
import json
import urllib.parse

from ... import config
from ..base import PlatformError, http_request
from . import constants as C

TRADE_CALLBACK_PORT = config.TRAE_CALLBACK_PORT
#: 流程有效期（与 oauth_common 一致；避免 import 环）
FLOW_TTL = 600


def build_login_url(port: int, pkce: dict) -> dict:
    """授权页 URL 与本流程的 PKCE 上下文（无 ticket_id 的旧入口，兼容保留）。"""
    return {
        "login_url": C.build_authorize_url(port, pkce["code_challenge"],
                                           C.random_hex(32)),
        "code_verifier": pkce["code_verifier"],
    }


def parse_callback(raw_url: str) -> dict:
    """解析粘贴回来的回调链接 → ``{code, secret, redirect, ticket_id}``。

    门户真实形态（Agent2API login/codearts.rs 实测）：链接可能带 ``code``、
    也可能只有第一段的 ``secret``（+ 可选 ``redirect``/``ticket_id``）——
    登录页界面教用户复制的常是后者。两者都收，由调用方分通道处理。
    """
    text = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in ("localhost", "127.0.0.1"):
        raise PlatformError("登录回调地址无效（应为 http://127.0.0.1:<端口>/oauth/callback）")
    if (parsed.path or "").rstrip("/") != C.REDIRECT_PATH.rstrip("/"):
        raise PlatformError(f"登录回调路径不对（应为 {C.REDIRECT_PATH}）")
    params = urllib.parse.parse_qs(parsed.query)
    if params.get("error"):
        said = (params.get("error_description") or params.get("error") or [""])[0]
        raise PlatformError(f"CodeArts 登录失败：{said or '门户拒绝了本次授权'}")
    out = {key: (params.get(key) or [""])[0].strip()
           for key in ("code", "secret", "redirect", "ticket_id")}
    if not out["code"] and not out["secret"]:
        raise PlatformError("登录回调里没有授权码也没有 secret（两段登录只在浏览器"
                            "里走完一半？请把完整链接粘回来）")
    return out


def _dpop_headers(key_pair: dict) -> dict:
    return {"DPoP": C.sign_dpop_jws(key_pair["private_jwk"], "POST",
                                    C.STS_TOKEN_ENDPOINT),
            "Content-Type": "application/x-www-form-urlencoded"}


def request_token(form: dict, key_pair: dict, label: str = "CodeArts") -> dict:
    """POST STS（DPoP 证明头）：成功返回整包 token 响应。"""
    resp = http_request("POST", C.STS_TOKEN_ENDPOINT, _dpop_headers(key_pair),
                        body=urllib.parse.urlencode(form).encode(),
                        timeout=60)
    status = resp.get("_status")
    if not resp.get("credentials"):
        message = (f"{label} token 请求失败: HTTP {status or 200}"
                   f" {json.dumps(resp, ensure_ascii=False)[:200]}")
        err = str(resp.get("error") or "")
        # 只有 refresh_token 失效是终态；瞬时 DPoP 拒绝不钉死账号
        if err == "invalid_grant" or C.is_dead_refresh_token(message):
            raise PlatformError(f"{message}（请重新登录）")
        raise PlatformError(message)
    return resp


def credential_from_token_response(token: dict, code_verifier: str,
                                   key_pair: dict) -> dict:
    """STS 响应归一为入库凭证（含刷新链所需的 verifier/私钥/session id）。"""
    creds = token.get("credentials") if isinstance(token.get("credentials"), dict) else {}
    session_id = C.random_hex(16)          # 账号恒定上游会话（刷新时保留）
    return {
        "access_key_id": str(creds.get("access_key_id") or ""),
        "secret_access_key": str(creds.get("secret_access_key") or ""),
        "security_token": str(creds.get("security_token") or ""),
        "expiresAt": C.parse_sts_expiry(str(creds.get("expiration") or "")),
        "expires_at_iso": str(creds.get("expiration") or ""),
        "refreshToken": str(token.get("refresh_token") or ""),
        "code_verifier": code_verifier,
        "dpop_private_jwk": key_pair["private_jwk"],
        "session_id": session_id,
    }


def exchange_authorization_code(code: str, code_verifier: str, port: int,
                                key_pair: dict) -> dict:
    return request_token({
        "client_id": C.CLIENT_ID,
        "code": code,
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": f"http://127.0.0.1:{port}{C.REDIRECT_PATH}",
    }, key_pair)


def exchange_refresh_token(refresh_token: str, code_verifier: str,
                           key_pair: dict) -> dict:
    return request_token({
        "client_id": C.CLIENT_ID,
        "code_verifier": code_verifier,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }, key_pair)


def refresh_credential(cred: dict) -> dict:
    """刷新临时三元组：复用同一 verifier + DPoP 私钥，保留账号恒定字段。"""
    refresh_token = str(cred.get("refreshToken") or "").strip()
    verifier = str(cred.get("code_verifier") or "").strip()
    private_jwk = cred.get("dpop_private_jwk")
    if not refresh_token or not verifier or not isinstance(private_jwk, dict):
        raise PlatformError("CodeArts 凭证缺少刷新材料（refresh_token/"
                            "code_verifier/DPoP 私钥），请重新登录")
    key_pair = {"private_jwk": private_jwk}
    token = exchange_refresh_token(refresh_token, verifier, key_pair)
    nxt = credential_from_token_response(token, verifier, key_pair)
    if not nxt["refreshToken"]:
        nxt["refreshToken"] = refresh_token
    # 非轮换字段原样保留（身份/会话属于账号而非 token）
    for key in ("domain_id", "user_id", "user_name", "user_phone", "session_id"):
        if cred.get(key):
            nxt[key] = cred[key]
    return nxt


# ---------------------------------------------------------------------------
# 登录流程编排（router 调用；flow 状态存 oauth_flows 表）
# ---------------------------------------------------------------------------
def new_flow() -> dict:
    """新建一次登录：PKCE 对 + DPoP 密钥对 + 授权 URL（端口=共享回调 18080）。

    ``ticket_id`` 同时充当流程配对键（router 把它当 state 存库）：门户会把
    ticket_id 原样带回回调（带不带看它心情），我们的 state 从不发给门户。
    """
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: F401 确认依赖
    pkce = C.generate_pkce_pair()
    key_pair = C.generate_dpop_key_pair()
    port = TRADE_CALLBACK_PORT
    ticket_id = C.random_hex(32)
    return {
        "login_url": C.build_authorize_url(port, pkce["code_challenge"],
                                           ticket_id),
        "code_verifier": pkce["code_verifier"],
        "dpop_private_jwk": key_pair["private_jwk"],
        "port": port,
        "ticket_id": ticket_id,
    }


def exchange_flow(flow: dict, code: str) -> dict:
    """授权码换凭证（flow context 里取回 verifier/私钥/端口）。"""
    key_pair = {"private_jwk": flow["dpop_private_jwk"]}
    token = exchange_authorization_code(code, flow["code_verifier"],
                                        int(flow.get("port") or TRADE_CALLBACK_PORT),
                                        key_pair)
    return credential_from_token_response(token, flow["code_verifier"], key_pair)


# ---------------------------------------------------------------------------
# ticket 兜底通道（粘贴链接只有 secret 时；Agent2API oauth.rs poll_ticket 口径）
# ---------------------------------------------------------------------------
class TicketNotReady(Exception):
    """门户侧还没就绪（404 是常态：用户可能还没点完登录），继续等即可。"""


def exchange_ticket(ticket_id: str, secret: str) -> dict:
    """``GET /snap-manager/v1/login/ticket``：secret 换临时凭据。

    成功返回票面凭据 JSON；门户还没就绪（404）抛 :class:`TicketNotReady`。
    注意这条通道**不带 refresh_token**，落账后约一小时需重新登录。
    """
    url = (f"{C.TICKET_URL}?ticket_id={urllib.parse.quote(ticket_id, safe='')}"
           f"&secret={urllib.parse.quote(secret, safe='')}")
    headers = {"Content-Type": "application/json;charset=UTF-8",
               "Accept": "application/json",
               "plugin-name": C.LOGIN_PLUGIN_NAME,
               "plugin-version": C.LOGIN_PLUGIN_VERSION}
    resp = http_request("GET", url, headers, timeout=30)
    status = resp.get("_status")
    if status == 404:
        raise TicketNotReady()
    if not (200 <= (status or 200) < 300):
        raise PlatformError(f"CodeArts ticket 通道返回 {status}："
                            f"{json.dumps(resp, ensure_ascii=False)[:200]}")
    return resp


def credential_from_ticket(payload: dict) -> dict:
    """票面响应归一为入库凭证（形状与 STS 不同：``access/secret/securitytoken``
    在 ``credential`` 里、身份在外层、**没有 refresh_token**）。"""
    inner = payload.get("credential") if isinstance(payload.get("credential"), dict) else {}
    read = lambda obj, key: str(obj.get(key) or "").strip()  # noqa: E731
    creds = {
        "access_key_id": read(inner, "access"),
        "secret_access_key": read(inner, "secret"),
        "security_token": read(inner, "securitytoken"),
        "expiresAt": C.parse_sts_expiry(read(inner, "expires_at")),
        "expires_at_iso": read(inner, "expires_at"),
        "refreshToken": "",              # ticket 通道不给：到期重新登录
        "code_verifier": "",
        "dpop_private_jwk": None,
        "session_id": C.random_hex(16),
    }
    for key in ("domain_id", "user_id", "user_name"):
        if read(payload, key):
            creds[key] = read(payload, key)
    if not creds["access_key_id"] or not creds["security_token"]:
        raise PlatformError("CodeArts ticket 响应里的临时凭据不完整")
    return creds


def state_of_flow(flow: dict) -> str:
    return str(flow.get("state") or "")


__all__ = [
    "build_login_url", "new_flow", "exchange_flow", "exchange_authorization_code",
    "exchange_refresh_token", "refresh_credential", "parse_callback",
    "credential_from_token_response", "request_token",
    "exchange_ticket", "credential_from_ticket", "TicketNotReady",
]
