"""MiniMax Code 设备码登录端点（AuthFlow.type=device-poll 的平台自有路由）。

前端契约（static/app-*.js，端点取自平台 manifest 的 ``auth``）：
``POST {start}`` → ``{flow_id, auth_url, user_code}``；
``GET  {poll}?flow_id=`` → ``{status: pending|done|expired|failed, uid, name, credentials}``。

流程上下文存 ``oauth_flows.context``（JSON）：PKCE verifier、轮询体
（device_code / user_code 二选一）、验证地址、截止时刻、站点 id。``state`` 存
``flow_id`` 派生的随机串（设备码没有回调，state 只作库内主键）。
"""
import json
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from ...core.auth import require_user
from ..base import PlatformError
from ..oauth_common import _assert_platform_match, _reauth_account
from . import constants as C
from . import oauth as mm_oauth
from .client import MiniMaxClient, MiniMaxGlobalClient

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

#: 两个站点共用本模块的路由，端点前缀按平台 key 区分
PLATFORMS = ("minimax", "minimax-global")


def _new_flow_id() -> str:
    return secrets.token_urlsafe(16)


def _site_of(platform: str) -> dict:
    if platform not in PLATFORMS:
        raise HTTPException(404, "不支持的平台")
    return C.site_of(platform)


def _start(platform: str, body: dict | None, user) -> dict:
    site = _site_of(platform)
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, platform)
    flow_ctx = mm_oauth.start_device(site)
    flow_id = _new_flow_id()
    state = secrets.token_urlsafe(16)
    db.create_oauth_flow(
        user["id"], platform, state, flow_id,
        ttl_seconds=mm_oauth.FLOW_TTL,
        context=json.dumps({**flow_ctx, "state": state,
                            "account_id": account.get("id", "")},
                           ensure_ascii=False))
    return {"flow_id": flow_id, "auth_url": flow_ctx["url"],
            "user_code": flow_ctx["user_code"],
            "expires_in": int(max(0, flow_ctx["deadline"] - time.time()))}


def _poll(platform: str, flow_id: str, user) -> dict:
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != platform:
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    ctx = json.loads(flow.get("context") or "{}")
    site = C.site_of(ctx.get("site") or platform)
    try:
        outcome = mm_oauth.poll_token(site, ctx)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}

    if outcome.get("status") == "pending":
        return {"status": "pending"}
    if outcome.get("status") == "expired":
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    credentials = outcome["credentials"]
    # 补身份（realUserID 是签到/额度的必备字段；失败不阻断登录）
    try:
        client = MiniMaxGlobalClient(credentials) if platform == "minimax-global" \
            else MiniMaxClient(credentials)
        who = client.fetch_identity()
        credentials.update({
            "realUserID": who["realUserID"],
            "email": who.get("email") or "",
            "name": who.get("name") or "",
        })
    except PlatformError:
        pass

    uid = credentials.get("realUserID") or credentials.get("accountId") \
        or credentials.get("subject") or ""
    name = credentials.get("email") or credentials.get("name") or uid
    result = {"uid": uid, "name": name, "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/minimax/start")
async def minimax_start(body: dict | None = None, user=Depends(require_user)):
    return await run_in_threadpool(_start, "minimax", body, user)


@router.get("/minimax/poll")
async def minimax_poll(flow_id: str, user=Depends(require_user)):
    return await run_in_threadpool(_poll, "minimax", flow_id, user)


@router.post("/minimax-global/start")
async def minimax_global_start(body: dict | None = None, user=Depends(require_user)):
    return await run_in_threadpool(_start, "minimax-global", body, user)


@router.get("/minimax-global/poll")
async def minimax_global_poll(flow_id: str, user=Depends(require_user)):
    return await run_in_threadpool(_poll, "minimax-global", flow_id, user)
