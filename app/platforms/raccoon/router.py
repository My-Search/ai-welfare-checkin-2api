"""小浣熊网页登录（自定义协议回调 → 粘贴链接换码，原 oauth_router 段）。"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from .. import oauth_common as _oc
from ..base import PlatformError
from . import oauth as raccoon_oauth
from ...core.auth import require_user
from ...routers import trae_callback_server

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

_reauth_account = _oc._reauth_account
_assert_platform_match = _oc._assert_platform_match
_new_flow_id = _oc._new_flow_id
FLOW_TTL = _oc.FLOW_TTL
_flow_context = _oc._flow_context
_claim_or_result = _oc._claim_or_result

def _claim_or_result(flow: dict, flow_id: str, user) -> dict | None:
    """抢占流程执行权；抢不到时返回对方的结果/待定状态（None = 可以继续）。

    授权码是一次性的：轮询与手动粘贴可能同时到达，必须只有一个执行者去换码。
    """
    if db.claim_oauth_flow(flow["state"]):
        return None
    fresh = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if fresh and fresh["status"] == "done":
        return {"status": "done", **json.loads(fresh["result"] or "{}")}
    if fresh and fresh["status"] == "failed":
        result = json.loads(fresh["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    return {"status": "pending"}


@router.post("/raccoon/start")
async def raccoon_start(body: dict | None = None, user=Depends(require_user)):
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "raccoon")
    state = raccoon_oauth.new_state()
    flow_id = _new_flow_id()
    db.create_oauth_flow(
        user["id"], "raccoon", state, flow_id, ttl_seconds=FLOW_TTL,
        context=json.dumps({"account_id": account.get("id", "")}, ensure_ascii=False))
    return {"flow_id": flow_id,
            "auth_url": raccoon_oauth.build_authorize_url(state),
            "callback_scheme": "office-raccoon://auth/callback"}


@router.post("/raccoon/callback")
async def raccoon_callback(body: dict, user=Depends(require_user)):
    """粘贴 ``office-raccoon://auth/callback?code=…&state=…`` 完成登录。"""
    flow_id = str(body.get("flow_id") or "").strip()
    url = str(body.get("url") or "").strip()
    if not flow_id or not url:
        raise HTTPException(400, "缺少 flow_id 或回调链接")
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "raccoon":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    try:
        code = raccoon_oauth.parse_callback(url, flow["state"])
        credentials = await run_in_threadpool(raccoon_oauth.exchange_code, code)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.get("/raccoon/poll")
async def raccoon_poll(flow_id: str, user=Depends(require_user)):
    """本机部署：18080 回调服务接住 loopback 回调后，这里自动完成换码。

    远程部署时浏览器打到的是用户本机 127.0.0.1，服务端收不到；前端仍可用
    「粘贴回调链接」手动提交（/raccoon/callback）。
    """
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "raccoon":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    callback = trae_callback_server.take_raccoon_callback(flow["state"])
    if not callback:
        return {"status": "pending"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    code = callback.get("code") or callback.get("authorization_code") or ""
    try:
        credentials = await run_in_threadpool(raccoon_oauth.exchange_code, code)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


