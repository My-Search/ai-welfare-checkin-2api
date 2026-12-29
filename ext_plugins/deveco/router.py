"""DevEco Code 网页登录路由（url-poll + 手动粘贴本机回调链接）。

华为授权页会把浏览器跳回用户本机 ``http://127.0.0.1:10101/callback?...``，
服务端部署无法监听用户本机端口：前端拿到 ``auth_url`` 打开授权页，用户把
地址栏里的回调链接粘贴回来，由本路由解析 ``code/tempToken/siteId`` 并换取
JWT 与 accessToken。粘贴 JWT（JWT.json）走账号页的「粘贴凭证」通道。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from app import db
from app.core.auth import require_user
from app.platforms.base import PlatformError
from app.platforms.oauth_common import (_assert_platform_match, _claim_or_result,
                                        _new_flow_id, _reauth_account)
from . import oauth as deveco_oauth
from .protocol import LOGIN_FLOW_TTL_SECONDS, PORTS

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.post("/deveco/start")
async def deveco_start(body: dict | None = None, user=Depends(require_user)):
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "deveco")
    state = deveco_oauth.new_state()
    flow_id = _new_flow_id()
    port = PORTS[0]
    db.create_oauth_flow(
        user["id"], "deveco", state, flow_id,
        ttl_seconds=LOGIN_FLOW_TTL_SECONDS,
        context=json.dumps({"account_id": account.get("id", ""),
                            "state": state, "port": port}, ensure_ascii=False))
    return {"flow_id": flow_id,
            "auth_url": deveco_oauth.build_authorize_url(state, port),
            "state": state, "port": port}


def _finish(flow: dict, temp_token: str) -> dict:
    try:
        credentials = deveco_oauth.complete_login(temp_token)
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return {"status": "failed", "error": str(exc)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/deveco/callback")
async def deveco_callback(body: dict, user=Depends(require_user)):
    """粘贴本机回调链接：解析校验后换取 JWT，一次性流程由 _claim_or_result 抢占。"""
    flow_id = str(body.get("flow_id") or "").strip()
    url = str(body.get("url") or "").strip()
    if not flow_id or not url:
        raise HTTPException(400, "缺少 flow_id 或回调链接")
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "deveco":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    try:
        params = deveco_oauth.parse_callback(url)
        temp_token = deveco_oauth.validate_callback(params, flow["state"])
    except deveco_oauth.CallbackMismatch as exc:
        # 与上游一致：code 不匹配不是失败，流程保持 pending 让用户重贴正确链接
        raise HTTPException(400, str(exc))
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return {"status": "failed", "error": str(exc)}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    return await run_in_threadpool(_finish, flow, temp_token)


@router.get("/deveco/poll")
async def deveco_poll(flow_id: str, user=Depends(require_user)):
    """轮询流程状态（回调由用户手动粘贴，服务端不会自动收到）。"""
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "deveco":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    return {"status": "pending"}
