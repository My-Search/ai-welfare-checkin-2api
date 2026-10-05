"""ZCode OAuth 登录（CLI server-mediated）与业务 JWT 兑换/续期。

登录链路（对齐官方 CLI ``createZaiCliOAuthClient`` 与 zcode-switch oauth.rs）::

    POST zcode.z.ai/api/v1/oauth/cli/init     {"provider": "zai"}
      → data.{flow_id, authorize_url, poll_token?, expires_at, poll_interval_sec}
    浏览器打开 authorize_url 完成登录
    GET  zcode.z.ai/api/v1/oauth/cli/poll/{flow_id}   (Bearer poll_token)
      → data.status ∈ pending|ready|failed；ready 带 token + zai.access_token

**init / poll 只带 Authorization 与 Content-Type**：官方 CLI 就是这么发的，
额外伪装头反而会让上游对 OAuth 会话产生异常的设备/上下文绑定限制。

2026-09 起服务端会在 init 响应下发 ``poll_token``，后续 poll 必须采用该值；
未下发时回落到本地随机值（兼容旧协议）。

业务 JWT 兑换（换 ``zcodejwttoken``）::

    POST api.z.ai/api/auth/z/login   {"token": "<access_token>"}
      → data.access_token | data.accessToken

**这是本服务唯一可用的免交互续期路径**：只要 OAuth access_token 未失效，
就能反复换出新的业务 JWT（JWT 是短期的，access_token 更长命）。
两个参考项目都只在登录那一刻兑换一次，JWT 过期后只能重新授权；
本服务把它接进保活巡检，JWT 临期即自动重换。
"""
import json
import secrets
import time

import httpx

from . import constants


class ZCodeAuthError(Exception):
    """OAuth / 凭证交换失败（面向用户的文案）。"""


# 业务成功码判定收口在 constants.business_ok（0 / 200 / 缺 code 都算成功）
_business_ok = constants.business_ok


def _init_or_poll_headers(poll_token: str = "", with_auth: bool = True) -> dict:
    headers = {"Content-Type": "application/json"}
    if with_auth and poll_token:
        headers["Authorization"] = f"Bearer {poll_token}"
    return headers


def init_flow(provider: str = "zai", timeout: float = 30) -> dict:
    """发起 CLI OAuth 流程，返回 ``{flow_id, authorize_url, poll_token, expires_at}``。

    同步实现（调用方放线程池）。
    """
    poll_token = secrets.token_hex(32)
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        res = client.post(constants.OAUTH_CLI_INIT_URL,
                          headers=_init_or_poll_headers(poll_token),
                          json={"provider": provider})
    if res.status_code >= 400:
        raise ZCodeAuthError(f"发起授权失败 HTTP {res.status_code}: {res.text[:200]}")
    try:
        body = res.json()
    except ValueError:
        raise ZCodeAuthError("发起授权失败：上游响应非 JSON") from None
    data = body.get("data") or {}
    flow_id = str(data.get("flow_id") or "").strip()
    authorize_url = str(data.get("authorize_url") or "").strip()
    if not flow_id or not authorize_url:
        raise ZCodeAuthError("发起授权失败：返回的流程数据不完整")
    # 新协议：服务端下发 poll_token，后续 poll 必须采用该值
    server_poll_token = str(data.get("poll_token") or "").strip()
    if server_poll_token:
        poll_token = server_poll_token
    expires_at = data.get("expires_at")
    return {
        "flow_id": flow_id,
        "authorize_url": authorize_url,
        "poll_token": poll_token,
        "expires_at": float(expires_at) if isinstance(expires_at, (int, float)) else 0.0,
    }


def poll_flow(flow_id: str, poll_token: str, timeout: float = 30) -> dict:
    """轮询一次授权状态。

    返回 ``{"status": "pending"|"ready"|"failed"}``；ready 时附
    ``{credentials, uid, name, email, api_key}``。

    官方 poll 的 4xx 语义：``code == 3004`` 表示会话过期（须重新发起）；
    其余 4xx 为终态失败。5xx / 网络抖动按 pending 处理（调用方继续轮询）。
    """
    url = f"{constants.OAUTH_CLI_POLL_URL}/{flow_id}"
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            res = client.get(url, headers=_init_or_poll_headers(poll_token))
    except httpx.HTTPError:
        return {"status": "pending"}

    if res.status_code >= 400:
        body = _safe_json(res.text)
        if isinstance(body, dict) and body.get("code") == 3004:
            return {"status": "expired"}
        if 500 <= res.status_code < 600:
            return {"status": "pending"}
        return {"status": "failed",
                "error": f"授权失败 HTTP {res.status_code}: {res.text[:160]}"}

    body = _safe_json(res.text)
    if not isinstance(body, dict):
        return {"status": "pending"}
    if not _business_ok(body.get("code")):
        return {"status": "failed",
                "error": f"授权失败 code={body.get('code')} {body.get('msg') or ''}".strip()}
    data = body.get("data") or {}
    status = str(data.get("status") or "").strip()
    if status == "pending":
        return {"status": "pending"}
    if status == "failed":
        return {"status": "failed", "error": "上游报告授权失败，请重试"}
    if status != "ready":
        return {"status": "pending"}

    token = str(data.get("token") or "").strip()          # 业务 JWT
    provider_block = data.get("zai") or data.get("bigmodel") or {}
    access_token = str(provider_block.get("access_token")
                       or provider_block.get("accessToken") or "").strip()
    user = data.get("user") or {}
    uid = str(user.get("user_id") or user.get("id") or "").strip()
    if not token:
        return {"status": "failed", "error": "授权成功但未返回凭证"}

    name = str(user.get("name") or user.get("email") or "").strip()
    credentials = build_credentials(
        jwt=token, access_token=access_token, provider="zai",
        uid=uid, name=name, email=str(user.get("email") or "").strip(),
        refresh_token=_extract_refresh_token(data))
    return {"status": "ready", "credentials": credentials, "uid": uid,
            "name": name, "email": credentials.get("email", "")}


def _extract_refresh_token(data: dict) -> str:
    """提取 bigmodel 的 refresh_token（zai 上游不下发）。"""
    for block in ("bigmodel", "zai"):
        node = data.get(block) or {}
        if not isinstance(node, dict):
            continue
        rt = node.get("refresh_token") or node.get("refreshToken")
        if isinstance(rt, str) and rt.strip():
            return rt.strip()
    return ""


def build_credentials(jwt: str, access_token: str = "", provider: str = "zai",
                      uid: str = "", name: str = "", email: str = "",
                      refresh_token: str = "") -> dict:
    """组装本服务存储的 ZCode 凭证。

    形状与官方 ``credentials.json`` 对齐（键名一致，便于与 zcode-switch 的
    ``.zsb`` 包互导），另加本服务自用的便捷字段：

    - ``zcodejwttoken``      业务 JWT（Plan 通道 + billing 鉴权）
    - ``accessToken``        OAuth access_token（JWT 续期的唯一凭据）
    - ``refreshToken``       仅 bigmodel 下发
    - ``provider``           ``zai`` | ``bigmodel``
    - ``expiresAt``          业务 JWT 的 ``exp``（本地解析，缺失记 0）
    """
    cred = {
        "provider": provider or "zai",
        "zcodejwttoken": jwt or "",
        "accessToken": access_token or "",
        "uid": uid or "",
        "name": name or "",
        "email": email or "",
        "expiresAt": jwt_expiry(jwt) or 0.0,
    }
    if refresh_token:
        cred["refreshToken"] = refresh_token
    return cred


def jwt_expiry(token: str) -> float | None:
    """解出 JWT 的 ``exp``（Unix 秒）；解析失败返回 None。

    ZCode 业务 JWT 的 payload 里 ``exp`` 是标准 JWT 声明，官方客户端就是
    用它判断「Login expired」（带 30s 时钟偏差）。
    """
    claims = jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, bool):
        return None
    if isinstance(exp, (int, float)) and exp > 0:
        return float(exp)
    return None


def jwt_claims(token: str) -> dict:
    """解出 JWT payload（不校验签名）；失败返回空 dict。"""
    if not token or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        import base64
        obj = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def jwt_user_id(token: str) -> str:
    """从 JWT 取 user_id（``user_id`` 优先，``sub`` 兜底）。

    激活事件上报需要它（官方客户端事件以 user_id 标识用户）。
    """
    claims = jwt_claims(token)
    for key in ("user_id", "sub", "userId"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def resolve_business_token(access_token: str, timeout: float = 30) -> str:
    """用 OAuth access_token 换取 **BigModel/Z.AI 业务 token**。

    ⚠️ **这不是 Plan 通道的 ``zcodejwttoken``，两者不可互换**（2026-10-04 实证）：

    - 本函数换出的业务 token：payload 形如 ``{user_type, user_id:<int>,
      customer_id, customer:{...}}``（实测 ~1400 字符），用途是**兑换 API Key**
      （``getCustomerInfo`` / ``api_keys`` 的 Bearer）与 API Key 回退通道。
    - Plan 通道的 ``zcodejwttoken``：payload 形如 ``{user_id:<uuid>, sub,
      token_version, iat}``（实测 ~255 字符），只能由 OAuth 登录流程下发，
      **没有任何免交互续期途径**——过期只能重新授权（两个参考项目一致）。

    曾误把它当 JWT 续期用，会把 Plan 凭证覆盖成业务 token 并破坏 Plan 通道；
    现仅作为 ``resolve_api_key`` 的内部步骤。
    """
    token = (access_token or "").strip()
    if not token:
        raise ZCodeAuthError("缺少 OAuth access_token，无法兑换业务凭证")
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            res = client.post(constants.ZAI_BUSINESS_LOGIN_URL,
                              headers={"Content-Type": "application/json"},
                              json={"token": token})
    except httpx.HTTPError as e:
        raise ZCodeAuthError(f"业务凭证请求失败: {e}") from e
    if res.status_code in (401, 403):
        raise ZCodeAuthError("OAuth 凭证已失效，请重新授权")
    if res.status_code >= 400:
        raise ZCodeAuthError(f"业务凭证请求失败 HTTP {res.status_code}: {res.text[:160]}")
    body = _safe_json(res.text)
    if not isinstance(body, dict):
        raise ZCodeAuthError("业务凭证请求失败：上游响应非 JSON")
    code = body.get("code")
    if not _business_ok(code):
        if code in constants.BIZ_AUTH_FAIL:
            raise ZCodeAuthError("OAuth 凭证已失效，请重新授权")
        raise ZCodeAuthError(
            f"业务凭证被上游拒绝（code={code} {body.get('msg') or ''}）".strip())
    data = body.get("data") or {}
    biz = str(data.get("access_token") or data.get("accessToken") or "").strip()
    if not biz:
        raise ZCodeAuthError("业务凭证请求失败：返回数据中不含凭证")
    return biz


def fetch_userinfo(access_token: str, provider: str = "zai",
                   timeout: float = 20) -> dict:
    """拉取用户资料（uid / 昵称 / 邮箱），失败返回空 dict。

    zai 走 ``chat.z.ai/api/oauth/userinfo``（Bearer）；bigmodel 走
    ``bigmodel.cn/api/biz/customer/getCustomerInfo``。
    """
    token = (access_token or "").strip()
    if not token:
        return {}
    if provider == "bigmodel":
        url = "https://bigmodel.cn/api/biz/customer/getCustomerInfo"
        auth = token
    else:
        url = "https://chat.z.ai/api/oauth/userinfo"
        auth = f"Bearer {token}"
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            res = client.get(url, headers={"Authorization": auth,
                                           "Content-Type": "application/json"})
        if res.status_code >= 400:
            return {}
        body = _safe_json(res.text)
    except httpx.HTTPError:
        return {}
    if not isinstance(body, dict):
        return {}
    if not _business_ok(body.get("code")):
        return {}
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    pick = lambda *keys: next(  # noqa: E731
        (str(data[k]).strip() for k in keys
         if isinstance(data.get(k), str) and str(data[k]).strip()), "")
    return {
        "uid": pick("id", "user_id", "customerNumber", "sub"),
        "name": pick("username", "name", "displayName", "preferred_username"),
        "email": pick("email"),
    }


def resolve_api_key(access_token: str, provider: str = "zai",
                    timeout: float = 25) -> str:
    """从 OAuth access_token 兑换 BigModel/Z.AI 的 API Key（回退通道用）。

    流程（对齐 zcode-switch ``resolve_biz_api_key``）::

        getCustomerInfo                       → 默认机构 / 默认项目
        GET  .../api_keys                     → 名为 zcode-api-key 的键
        POST .../api_keys {"name": ...}        （不存在则创建）
        GET  .../api_keys/copy/{key}          → secretKey
        → "{apiKey}.{secretKey}"

    zai 需要先用 access_token 换业务 token 再带 ``Bearer``；bigmodel 直接用
    access_token。任何一步失败返回空串（账号仍可用 JWT 通道，不阻断登录）。
    """
    token = (access_token or "").strip()
    if not token:
        return ""
    base = constants.BIGMODEL_ORIGIN if provider == "bigmodel" else constants.ZAI_API_ORIGIN
    try:
        if provider == "bigmodel":
            headers = {"Authorization": token, "Content-Type": "application/json"}
        else:
            biz = resolve_business_token(token, timeout=timeout)
            headers = {"Authorization": f"Bearer {biz}",
                       "Content-Type": "application/json"}
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            cust = _safe_json(client.get(
                f"{base}/api/biz/customer/getCustomerInfo", headers=headers).text)
            org_project = _pick_org_project(cust)
            if not org_project:
                return ""
            org_id, proj_id = org_project
            keys_url = (f"{base}/api/biz/v1/organization/{org_id}"
                        f"/projects/{proj_id}/api_keys")
            listing = _safe_json(client.get(keys_url, headers=headers).text)
            key_obj = None
            for item in _keys_array(listing):
                if isinstance(item, dict) and item.get("name") == "zcode-api-key":
                    key_obj = item
                    break
            if key_obj is None:
                created = client.post(keys_url, headers=headers,
                                      json={"name": "zcode-api-key"})
                key_obj = _safe_json(created.text)
                if isinstance(key_obj, dict) and isinstance(key_obj.get("data"), dict):
                    key_obj = key_obj["data"]
            api_key = str((key_obj or {}).get("apiKey") or "").strip()
            if not api_key:
                return ""
            copy = _safe_json(client.get(
                f"{keys_url}/copy/{api_key}", headers=headers).text)
            secret = str(((copy or {}).get("data") or {}).get("secretKey")
                         or (copy or {}).get("secretKey") or "").strip()
    except (httpx.HTTPError, ZCodeAuthError):
        return ""
    except Exception:
        return ""
    return f"{api_key}.{secret}" if secret else api_key


def _pick_org_project(customer) -> tuple[str, str] | None:
    """挑默认机构 / 默认项目（名字含「默认」优先，否则取第一个）。"""
    if not isinstance(customer, dict):
        return None
    root = customer.get("data") if isinstance(customer.get("data"), dict) else customer
    orgs = root.get("organizations") if isinstance(root, dict) else None
    if not isinstance(orgs, list):
        return None
    candidates = []
    for org in orgs:
        if not isinstance(org, dict):
            continue
        org_id = _id_of(org.get("organizationId"))
        if not org_id:
            continue
        projects = [p for p in (org.get("projects") or [])
                    if isinstance(p, dict) and _id_of(p.get("projectId"))]
        if projects:
            candidates.append((org, org_id, projects))
    if not candidates:
        return None
    org, org_id, projects = next(
        (c for c in candidates
         if "默认机构" in str(c[0].get("organizationName") or "")),
        candidates[0])
    proj = next((p for p in projects
                 if "默认项目" in str(p.get("projectName") or "")), projects[0])
    return org_id, _id_of(proj.get("projectId"))


def _id_of(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value))
    return ""


def _keys_array(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    return []


def _safe_json(text: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def now() -> float:
    return time.time()
