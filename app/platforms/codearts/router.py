"""CodeArts 网页登录（华为云 OAuth；AuthFlow.type=url-poll + callback_paste）。

端点契约与 raccoon 同构（``{login_url, flow_id}`` / ``GET poll?flow_id=`` /
POST callback 粘贴回调链接）。回调由共享 18080 服务捕获
（``/oauth/callback?code=…``，带 state 落在 ``_pending``），网页部署收不到
loopback 时由用户粘贴浏览器地址栏链接完成。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from ...core.auth import require_user
from ...routers import trae_callback_server
from ..base import PlatformError
from ..oauth_common import (_assert_platform_match, _claim_or_result,
                            _new_flow_id, _reauth_account)
from . import oauth as codearts_oauth

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.post("/codearts/start")
async def codearts_start(body: dict | None = None, user=Depends(require_user)):
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "codearts")
    flow_ctx = await run_in_threadpool(codearts_oauth.new_flow)
    flow_id = _new_flow_id()
    state = codearts_oauth.C.random_hex(16)
    db.create_oauth_flow(
        user["id"], "codearts", state, flow_id,
        ttl_seconds=codearts_oauth.FLOW_TTL,
        context=json.dumps({**flow_ctx, "state": state,
                            "account_id": account.get("id", "")},
                           ensure_ascii=False))
    return {"flow_id": flow_id, "auth_url": flow_ctx["login_url"], "state": state}


def _finish(flow: dict, flow_id: str, user_id: str, code: str) -> dict:
    """换码并落库（一次性授权码的执行权由 _claim_or_result 保证）。"""
    try:
        credentials = codearts_oauth.exchange_flow(
            json.loads(flow.get("context") or "{}"), code)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/codearts/callback")
async def codearts_callback(body: dict, user=Depends(require_user)):
    """粘贴 ``http://127.0.0.1:<port>/oauth/callback?code=…`` 完成登录。"""
    flow_id = str(body.get("flow_id") or "").strip()
    url = str(body.get("url") or "").strip()
    if not flow_id or not url:
        raise HTTPException(400, "缺少 flow_id 或回调链接")
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "codearts":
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
        code = codearts_oauth.parse_callback(url)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    return await run_in_threadpool(_finish, flow, flow_id, user["id"], code)


@router.get("/codearts/poll")
async def codearts_poll(flow_id: str, user=Depends(require_user)):
    """本机部署：18080 回调服务接住 ``/oauth/callback`` 后自动换码。"""
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "codearts":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    callback = trae_callback_server.take_callback(flow["state"])
    if not callback:
        return {"status": "pending"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    code = callback.get("code") or ""
    if not code:
        error = "回调缺少授权码：" + str(
            callback.get("error_description") or callback.get("error") or "未知原因")
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": error}, ensure_ascii=False))
        return {"status": "failed", "error": error}
    return await run_in_threadpool(_finish, flow, flow_id, user["id"], code)
