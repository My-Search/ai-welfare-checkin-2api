"""OfficeAce 网页登录（华为云 OAuth + PKCE + DPoP）。

流程与插件 ``wasm/officeace/src/login.rs`` 一致：
1. ``POST {CLOUD}/v1/claw/auth/state`` 取云端 state；
2. 打开华为云授权页（回调由官方云端接收，无需用户粘贴回调地址）；
3. 轮询 ``GET {CLOUD}/v1/claw/auth/code?state=`` 取一次性授权码；
4. 用 PKCE + DPoP 到 STS 换临时 AK/SK/securityToken 与 refreshToken；
5. 解析项目、校验身份与模型访问，得到模型网关 Basic 凭据。

模型访问未初始化时**不自动**调用 ``client-subscription``（会产生云端副作用），
直接提示用户先在官方客户端完成初始化后重新登录。
"""
import json
import secrets
import time
from hashlib import sha256
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from ...core.auth import require_user
from .. import oauth_common as _oc
from ..base import PlatformError, http_request
from . import client, dpop, endpoints

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

FLOW_TTL = _oc.FLOW_TTL
_PENDING_CODES = ("AgentArts.11000009", "AgentArts.11000011")
_RATE_HOST = "agentarts"


def _b64url(data: bytes) -> str:
    return dpop.b64url(data)


def _auth_url(state: str, challenge: str) -> str:
    inner = (
        f"{endpoints.AUTH}/authui/v1/oauth2/authorize"
        f"?client_id={endpoints.CLIENT_ID}"
        f"&code_challenge={quote(challenge, safe='')}"
        f"&code_challenge_method=SHA-256"
        f"&state={quote(state, safe='')}"
        f"&scope=openid"
        f"&redirect_uri={quote(endpoints.CALLBACK, safe='')}"
        f"&response_type=code")
    return (f"{endpoints.AUTH}/authui/login.html"
            f"?service={quote(inner, safe='')}")


def _start(body: dict | None, user) -> dict:
    account = _oc._reauth_account((body or {}).get("account_id"), user["id"])
    _oc._assert_platform_match(account, "officeace")
    try:
        response = http_request(
            "POST", f"{endpoints.CLOUD}/v1/claw/auth/state",
            {"Content-Type": "application/json", "Accept": "application/json"},
            {}, timeout=30, include_status=True)
    except PlatformError as error:
        raise HTTPException(502, f"请求果办授权失败: {error}") from error
    status = int(response.get("_status") or 200)
    state = str(response.get("state") or "").strip()
    if status < 200 or status >= 300 or not state:
        raise HTTPException(
            502, f"果办云端未能创建授权状态（HTTP {status}）")

    pair = dpop.generate_pair()
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(sha256(verifier.encode("ascii")).digest())
    flow_id = _oc._new_flow_id()
    db.create_oauth_flow(
        user["id"], "officeace", state, flow_id, ttl_seconds=FLOW_TTL,
        context=json.dumps({"verifier": verifier, "pair": pair}))
    return {"flow_id": flow_id, "auth_url": _auth_url(state, challenge)}


def _flow_context(flow: dict) -> dict:
    try:
        value = json.loads(flow.get("context") or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _code_of(state: str) -> tuple[str, str, dict]:
    """返回 ``(value, kind, meta)``。

    ``kind``：``pending`` / ``code`` / ``failed``。``meta`` 携带给前端的轮询建议：
    - ``not_ready``：云端尚未收到授权码，5 秒后再试；
    - ``rate_limited``：同一 state 轮询过密（429），由调用方指数退避；
    - ``network``：本次请求失败，按短间隔重试；
    - ``failed``：授权状态已过期/无效，必须重新发起登录，不能继续等。
    """
    url = (f"{endpoints.CLOUD}/v1/claw/auth/code"
           f"?state={quote(state, safe='')}")
    try:
        response = http_request(
            "GET", url, {"Accept": "application/json"},
            timeout=30, include_status=True)
    except PlatformError:
        return "", "pending", {"reason": "network", "retry_after_ms": 5000}
    status = int(response.get("_status") or 200)
    code = client.pick_text(response, ("error_code",))
    detail = client.pick_text(response, ("error_msg", "error_message", "message"))
    lower = detail.lower()
    if status == 429 or code == "AgentArts.11000011" \
            or "too many requests" in lower:
        return "", "pending", {"reason": "rate_limited"}
    if status in (503, 408) or status >= 500:
        return "", "pending", {"reason": "rate_limited"}
    if status == 404:
        return "", "failed", {
            "error": "授权状态已失效或已过期，请重新发起网页登录"}
    if status == 202 or code in _PENDING_CODES or "not ready" in lower:
        return "", "pending", {"reason": "not_ready", "retry_after_ms": 5000}
    if status < 200 or status >= 300 or response.get("error") \
            or code not in ("", "0", "200"):
        return "", "failed", {"error": f"果办云端拒绝授权取码（HTTP {status}）"}
    value = client.pick_text(response, ("code", "authorization_code"))
    if not value or len(value) > 8192:
        return "", "failed", {"error": "云端未返回有效授权码"}
    return value, "code", {}


def _exchange(flow: dict, code: str) -> dict:
    context = _flow_context(flow)
    verifier = str(context.get("verifier") or "")
    pair = context.get("pair")
    if not verifier or not isinstance(pair, dict):
        raise PlatformError("授权流程上下文缺失，请重新网页登录")
    proof = dpop.proof(pair, "POST", endpoints.TOKEN)
    form = urlencode({
        "client_id": endpoints.CLIENT_ID,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": endpoints.CALLBACK,
    }).encode("ascii")
    headers = {"DPoP": proof,
               "Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json"}
    response = http_request("POST", endpoints.TOKEN, headers, form,
                            timeout=30, include_status=True)
    status = int(response.get("_status") or 200)
    if status < 200 or status >= 300 \
            or ("error" in response and response["error"] is not None
                and response["error"] != ""):
        detail = client.pick_text(
            response, ("error_description", "error_msg", "error"))
        raise PlatformError(f"果办授权换码被拒（HTTP {status}）：{detail or '未知原因'}")
    temporary = response.get("credentials")
    if not isinstance(temporary, dict):
        raise PlatformError("果办令牌响应缺少临时凭据")
    ak = client.pick_text(temporary, ("access_key_id", "accessKeyId"))
    sk = client.pick_text(temporary, ("secret_access_key", "secretAccessKey"))
    security = client.pick_text(temporary, ("security_token", "securityToken"))
    refresh = client.pick_text(response, ("refresh_token", "refreshToken"))
    if not ak or not sk or not security or not refresh:
        raise PlatformError("果办令牌响应缺少完整临时凭据或刷新令牌，请重新登录")
    expires = client.parse_ms(temporary.get("expiration"))
    secret = {
        "accessKeyId": ak,
        "secretAccessKey": sk,
        "securityToken": security,
        "refreshToken": refresh,
        "expiresAt": (expires / 1000.0 if expires > 0
                      else time.time() + 2 * 3600),
        "dpopKeyPair": pair,
    }
    project = client.pick_text(temporary, ("project_id", "projectId"))
    if project:
        secret["projectId"] = project
    return secret


def _authorize(flow: dict, code: str) -> dict:
    try:
        secret = _exchange(flow, code)
    except PlatformError:
        raise
    except Exception as error:  # noqa: BLE001 - DPoP/JSON 等异常也要可读
        raise PlatformError(f"换码失败：{error}") from error
    # 参考实现的登录链不依赖 project_id：IAM `/v3/projects` 查不到时留空即可，
    # 权限校验不需要它；后续额度/签到时再按需补查。把它当登录硬门槛会把
    # 一次可用的授权误判成添加失败。
    if not secret.get("projectId"):
        try:
            secret["projectId"] = client.resolve_project(secret)
        except Exception:  # noqa: BLE001 - 项目查询是 best-effort
            secret.pop("projectId", None)
    try:
        permission = client.permission(secret)
    except Exception as error:  # noqa: BLE001 - 把失败步骤带进用户错误
        raise PlatformError(f"权限校验失败：{error}") from error
    claimed = client.pick_text(secret, ("principalId",))
    if claimed and permission["principal"] and claimed != permission["principal"]:
        raise PlatformError("果办授权身份与权限校验身份不一致，未添加账号")
    secret["accountId"] = permission["account"]
    if not claimed:
        secret["principalId"] = permission["principal"]
    model = permission["model"]
    try:
        client.apply_model(secret, model)
    except PlatformError as error:
        raise PlatformError(
            "果办尚未返回模型访问凭据。请先在官方客户端打开一次果办完成模型访问"
            "初始化，再重新网页登录；这里不会自动购买或开通套餐。") from error
    secret["uid"] = client.identity(secret)
    name = (client.pick_text(secret, ("accountName", "name"))
            or client.pick_text(secret, ("principalId",))
            or secret["uid"])
    secret.setdefault("name", name)
    return {"uid": secret["uid"], "credentials": secret, "name": name}


@router.post("/officeace/start")
async def officeace_start(body: dict | None = None, user=Depends(require_user)):
    return await run_in_threadpool(_start, body, user)


@router.get("/officeace/poll")
async def officeace_poll(flow_id: str, user=Depends(require_user)):
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "officeace":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        return {"status": "failed",
                "error": json.loads(flow["result"] or "{}").get("error", "授权失败")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    if flow["status"] != "pending":
        return {"status": "pending"}

    code_value, kind, meta = await run_in_threadpool(_code_of, flow["state"])
    if kind == "failed":
        message = meta.get("error") or code_value or "授权失败"
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": message}, ensure_ascii=False))
        return {"status": "failed", "error": message}
    if kind != "code":
        context = _flow_context(flow)
        if meta.get("reason") == "rate_limited":
            backoff = int(context.get("poll_backoff_ms") or 0)
            backoff = min(backoff * 2, 60000) if backoff >= 10000 else 10000
            context["poll_backoff_ms"] = backoff
            db.update_oauth_flow_context(flow["state"],
                                         json.dumps(context, ensure_ascii=False))
            meta["retry_after_ms"] = backoff
        else:
            if context.get("poll_backoff_ms"):
                context.pop("poll_backoff_ms", None)
                db.update_oauth_flow_context(
                    flow["state"], json.dumps(context, ensure_ascii=False))
            meta.setdefault("retry_after_ms", 5000)
        return {"status": "pending", **meta}
    if not db.claim_oauth_flow(flow["state"]):
        fresh = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
        if fresh and fresh["status"] == "done":
            return {"status": "done", **json.loads(fresh["result"] or "{}")}
        return {"status": "pending"}

    try:
        result = await run_in_threadpool(_authorize, flow, code_value)
    except Exception as error:  # noqa: BLE001 - 授权失败要落库成可读错误
        message = str(error) or "授权失败"
        print(f"[officeace] 授权失败 flow={flow_id}: {message}", flush=True)
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": message}, ensure_ascii=False))
        return {"status": "failed", "error": message}
    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}