"""CodeArts 网页登录（华为云 OAuth；AuthFlow.type=url-poll + callback_paste）。

端点契约与 raccoon 同构（``{login_url, flow_id}`` / ``GET poll?flow_id=`` /
POST callback 粘贴回调链接）。回调由共享 18080 服务捕获，门户真实行为是
**两段式**（Agent2API login/codearts.rs 实测）：第一段 ``secret``+``redirect``
必须 307 跳回门户、第二段才有 ``code`` 且可能不带任何配对信息 —— 配对键用
授权 URL 里的 ``ticket_id``（= 流程 state），无配对回调进无配对队列由活跃
流程认领；粘贴 secret 链接走 ticket 兜底通道（无 refresh token）。
"""
import json
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import db
from ...core.auth import require_user
from ...routers import trae_callback_server
from ..base import PlatformError
from ..oauth_common import (_assert_platform_match, _claim_or_result,
                            _new_flow_id, _reauth_account)
from ..oauth_local import callback_page, completed_or_rejected, flow_for_user
from . import oauth as codearts_oauth
from .constants import is_trusted_redirect

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.post("/codearts/start")
async def codearts_start(body: dict | None = None, user=Depends(require_user)):
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "codearts")
    flow_ctx = await run_in_threadpool(codearts_oauth.new_flow)
    flow_id = _new_flow_id()
    # 配对键 = ticket_id：门户把它原样带回回调；我们自己的 state 门户不认
    state = flow_ctx["ticket_id"]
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


def _finish_ticket(flow: dict) -> dict:
    """ticket 通道换凭据并落库（无 refresh token，到期需重新登录）。"""
    state = flow["state"]
    try:
        secret = trae_callback_server.peek_codearts_secret(state)
        if not secret:
            return {"status": "pending"}
        credentials = codearts_oauth.credential_from_ticket(
            codearts_oauth.exchange_ticket(state, secret))
    except codearts_oauth.TicketNotReady:
        return {"status": "pending"}     # 门户没就绪是常态，继续等
    except PlatformError as e:
        db.finish_oauth_flow(state, "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        trae_callback_server.drop_codearts_secret(state)
        return {"status": "failed", "error": str(e)}
    trae_callback_server.drop_codearts_secret(state)
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(state, "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/codearts/callback")
async def codearts_callback(body: dict, user=Depends(require_user)):
    """粘贴 ``http://127.0.0.1:<port>/oauth/callback?code=…`` 完成登录。

    code 链接当场换码；secret 链接（门户登录页教复制的那个）挂进队列走
    ticket 通道，由前端轮询收尾 —— 两条路与浏览器回调完全同构。
    """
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
        trae_callback_server.drop_codearts_secret(flow["state"])
        return {"status": "expired"}
    try:
        params = codearts_oauth.parse_callback(url)
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    if not params.get("code"):
        # secret 链接：挂 peek 表走 ticket 通道（浏览器不在了，无需再 307）
        trae_callback_server.submit_codearts_callback(flow["state"], params)
        return {"status": "pending"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    return await run_in_threadpool(_finish, flow, flow_id, user["id"],
                                   params["code"])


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
        trae_callback_server.drop_codearts_secret(flow["state"])
        return {"status": "expired"}
    state = flow["state"]

    # 1) 带 ticket_id 配对的回调（code 段）
    callback = trae_callback_server.take_codearts_callback(state)
    # 2) 门户没带配对信息的回调：由活跃流程认领（换码失败不影响别人重试）
    if not callback:
        stateless = trae_callback_server.take_codearts_stateless()
        if stateless:
            if stateless.get("code"):
                callback = stateless
            elif stateless.get("secret"):
                # 无配对 secret：挂到本流程的 peek 表（先到先得）
                trae_callback_server.submit_codearts_callback(
                    state, {"secret": stateless["secret"]})
    if callback and callback.get("code"):
        claimed = _claim_or_result(flow, flow_id, user)
        if claimed is not None:
            return claimed
        return await run_in_threadpool(_finish, flow, flow_id, user["id"],
                                       callback["code"])
    # 3) ticket 通道：已有 secret（配对或认领来的）就试着换一次
    return await run_in_threadpool(_finish_ticket, flow)


@router.get("/codearts/callback", response_class=HTMLResponse)
async def codearts_browser_callback(request: Request, user=Depends(require_user)):
    """本机回调助手转发进来的 loopback GET 回调（支持 secret 中转与 code 换码）。"""
    params = {k: v for k, v in request.query_params.items() if v}
    flow_id = params.pop("__flow_id", "")
    flow = flow_for_user(flow_id, user["id"], "codearts")
    if not flow:
        return HTMLResponse(callback_page(
            "授权失败", "授权流程不存在或与当前账号不匹配，请回到应用重新发起。", False), status_code=400)
    ended = completed_or_rejected(flow)
    if ended is not None:
        return ended
    try:
        url = "http://127.0.0.1:18080/oauth/callback?" + urllib.parse.urlencode(params)
        parsed = codearts_oauth.parse_callback(url)
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return HTMLResponse(callback_page("授权失败", str(exc), False), status_code=400)

    if not parsed.get("code"):
        redirect = parsed.get("redirect") or ""
        if redirect and not is_trusted_redirect(redirect):
            error = "回调要求跳转的地址不是华为云站点，已拒绝"
            db.finish_oauth_flow(flow["state"], "failed",
                                 json.dumps({"error": error}, ensure_ascii=False))
            return HTMLResponse(callback_page("授权失败", error, False), status_code=400)
        trae_callback_server.submit_codearts_callback(flow["state"], parsed)
        if redirect:
            return RedirectResponse(redirect, status_code=307)
        return HTMLResponse(callback_page(
            "已收到门户凭证",
            "正在通过 ticket 通道换取凭证，请返回原页面等待结果；该通道不返回刷新令牌，账号约一小时后需重新登录。",
            True))

    if not db.claim_oauth_flow(flow["state"]):
        fresh = db.get_oauth_flow_by_flow_id(flow["flow_id"], user["id"])
        if fresh and fresh["status"] == "failed":
            result = json.loads(fresh.get("result") or "{}")
            return HTMLResponse(callback_page(
                "授权失败", str(result.get("error") or "未知错误"), False), status_code=400)
        return HTMLResponse(callback_page(
            "登录成功", "该授权正在处理或已完成，请返回原页面查看结果。", True))
    result = await run_in_threadpool(_finish, flow, flow["flow_id"], user["id"],
                                     parsed["code"])
    if result.get("status") == "done":
        return HTMLResponse(callback_page("登录成功", "请返回原页面，账号会自动保存并关闭弹窗。", True))
    return HTMLResponse(callback_page(
        "授权失败", str(result.get("error") or "未知错误"), False), status_code=400)
