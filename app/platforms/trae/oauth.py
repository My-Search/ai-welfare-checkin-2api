"""Trae 本地回调授权（原 routers/oauth_router.py Trae 段）。"""
import json
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ... import db
from .. import oauth_common as _oc
from ..oauth_local import callback_page, completed_or_rejected, flow_by_state, flow_for_user
from ...core.auth import require_user
from ...routers import trae_callback_server

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

_reauth_account = _oc._reauth_account
_assert_platform_match = _oc._assert_platform_match
_new_flow_id = _oc._new_flow_id
FLOW_TTL = _oc.FLOW_TTL


@router.post("/trae/start")
async def trae_start(body: dict | None = None, user=Depends(require_user)):
    """构造 Trae 登录 URL。回调指向本机 18080 回调服务（与官方客户端一致）。

    ``body.account_id`` 非空时表示「重新授权已有账号」。
    """
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "trae")

    flow_id = _new_flow_id()
    login_url, device_id, machine_id = trae_callback_server.build_login_url(flow_id)

    # 确保回调服务已启动
    trae_callback_server.ensure_callback_server()

    db.create_oauth_flow(user["id"], "trae", flow_id, flow_id,
                         device_id=device_id, machine_id=machine_id,
                         ttl_seconds=FLOW_TTL)
    return {"flow_id": flow_id, "login_url": login_url,
            "callback_url": trae_callback_server.CALLBACK_URL_DISPLAY}


@router.get("/trae/poll")
async def trae_poll(flow_id: str, user=Depends(require_user)):
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "trae":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        result = json.loads(flow["result"] or "{}")
        return {"status": "done", **result}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    # 从内嵌回调服务取走本流程的回调参数（若有）。
    # Trae 平台不回传 state：优先按 state 匹配；无 state 回调只在系统内**仅有一个**
    # 活跃 Trae 流程时认领（多用户并发授权时无法区分归属，强行认领会让 A 的回调
    # 落到 B 的流程；此时用户可用「手动粘贴回调链接」兜底）。
    query = trae_callback_server.take_callback(flow_id)
    if not query and db.count_active_flows("trae") <= 1:
        query = trae_callback_server.take_stateless()
        if query:
            print(f"[oauth] flow {flow_id[:8]}… 认领了无 state 回调", flush=True)
    if not query:
        return {"status": "pending"}

    # process_callback 内部会同步调用 ExchangeToken 换 accessToken：放线程池
    processed = await run_in_threadpool(
        trae_callback_server.process_callback,
        query, flow["device_id"] or "")
    if not processed.get("ok"):
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": processed.get("error", "处理失败")},
                                        ensure_ascii=False))
        return {"status": "failed", "error": processed.get("error")}

    result = {"user_id": processed["user_id"], "screen_name": processed["screen_name"],
              "credentials": processed["credentials"]}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/trae/manual-callback")
async def trae_manual_callback(body: dict, user=Depends(require_user)):
    """服务器部署兜底：Trae 会把浏览器重定向到用户*本机*的 127.0.0.1:18080，
    线上部署时该地址落在浏览器所在机器，服务器上的回调服务收不到。
    此时让用户把地址栏中 ``127.0.0.1:18080/authorize?refreshToken=...`` 的
    完整链接粘贴过来，服务端直接解析 query 参数走同一套换 token 流程。"""
    flow_id = str(body.get("flow_id") or "").strip()
    url = str(body.get("url") or "").strip()
    if not flow_id or not url:
        raise HTTPException(400, "缺少 flow_id 或回调 URL")

    query = url.split("?", 1)[1] if "?" in url else url
    query = {k: (v[0] if v else "") for k, v in
             urllib.parse.parse_qs(query).items()}
    if not (query.get("refreshToken") or query.get("refresh_token") or query.get("data")):
        raise HTTPException(400, "回调链接中没有 token 参数，请复制地址栏的完整链接")

    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "trae":
        raise HTTPException(404, "流程不存在")

    # process_callback 内部会同步调用 ExchangeToken 换 accessToken：放线程池
    processed = await run_in_threadpool(
        trae_callback_server.process_callback,
        query, flow["device_id"] or "")
    if not processed.get("ok"):
        error = processed.get("error", "处理失败")
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": error}, ensure_ascii=False))
        return {"status": "failed", "error": error}

    result = {"user_id": processed["user_id"], "screen_name": processed["screen_name"],
              "credentials": processed["credentials"]}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.get("/trae/callback", response_class=HTMLResponse)
async def trae_browser_callback(request: Request, user=Depends(require_user)):
    """本机回调助手转发进来的 loopback GET 回调：处理 token 参数并返回提示页。"""
    params = {k: v for k, v in request.query_params.items() if v}
    flow_id = params.pop("__flow_id", "")
    flow = (flow_for_user(flow_id, user["id"], "trae") if flow_id
            else flow_by_state(params.get("state", ""), user["id"], "trae"))
    if not flow:
        return HTMLResponse(callback_page(
            "授权失败", "授权流程不存在或与当前账号不匹配，请回到应用重新发起。", False), status_code=400)
    ended = completed_or_rejected(flow)
    if ended is not None:
        return ended
    if not (params.get("refreshToken") or params.get("refresh_token")
            or params.get("data") or params.get("userJwt")):
        return HTMLResponse(callback_page(
            "授权失败", "回调参数中没有 token，请从原页面重新发起登录。", False), status_code=400)
    processed = await run_in_threadpool(
        trae_callback_server.process_callback, params, flow["device_id"] or "")
    if not processed.get("ok"):
        error = processed.get("error", "处理失败")
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": error}, ensure_ascii=False))
        return HTMLResponse(callback_page("授权失败", error, False), status_code=400)
    result = {"user_id": processed["user_id"], "screen_name": processed["screen_name"],
              "credentials": processed["credentials"]}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return HTMLResponse(callback_page("登录成功", "请返回原页面，账号会自动保存并关闭弹窗。", True))


