"""AutoClaw 国际版 OAuth（阿里云滑块 + Zai/Google + loopback 回调助手）。"""
import json
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ... import db
from .. import oauth_common as _oc
from ..base import PlatformError
from ..oauth_local import callback_page, completed_or_rejected, flow_for_user
from ..autoclaw import oauth as autoclaw_oauth
from ...core.auth import require_user
from ...routers import trae_callback_server

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

_reauth_account = _oc._reauth_account
_assert_platform_match = _oc._assert_platform_match
_new_flow_id = _oc._new_flow_id
FLOW_TTL = _oc.FLOW_TTL
_flow_context = _oc._flow_context
_claim_or_result = _oc._claim_or_result


@router.get("/autoclaw-intl/captcha-config")
async def autoclaw_intl_captcha_config(user=Depends(require_user)):
    """前端拉取阿里云验证码配置（scene/region/prefix），在浏览器里跑滑块。"""
    try:
        return await run_in_threadpool(autoclaw_oauth.captcha_config, "intl")
    except PlatformError as e:
        raise HTTPException(502, f"获取 AutoClaw 风控配置失败：{e}")


@router.post("/autoclaw-intl/start")
async def autoclaw_intl_start(body: dict | None = None, user=Depends(require_user)):
    body = body or {}
    account = _reauth_account(body.get("account_id"), user["id"])
    _assert_platform_match(account, "autoclaw-intl")
    vendor = str(body.get("vendor") or "zai").strip().lower()
    if vendor not in ("zai", "google"):   # google 兼容旧前端，登录方式已固定 zai
        raise HTTPException(400, "vendor 只能是 zai 或 google")

    # AutoClaw 的验证码是交互式滑块，只能由用户在浏览器里完成；这里接收前端
    # 跑出来的 ali_captcha_verify_param，不再尝试服务端静默求解。
    captcha_param = str(body.get("captcha_param") or "").strip()
    if not captcha_param:
        raise HTTPException(400, "缺少风控验证参数：请先完成滑块验证")

    try:
        device_id = autoclaw_oauth.new_device_id()
        navigate = autoclaw_oauth.navigate_uri(vendor)
        result = await run_in_threadpool(
            autoclaw_oauth.request_oauth_url, vendor, navigate, captcha_param, device_id)
    except PlatformError as e:
        raise HTTPException(502, f"AutoClaw 登录初始化失败：{e}")
    except Exception as e:
        raise HTTPException(502, f"AutoClaw 登录初始化失败：{e}")

    flow_id = _new_flow_id()
    context = {
        "vendor": vendor,
        "device_id": device_id,
        "navigate_uri": navigate,
        "upstream_state": result.get("state", ""),
        "account_id": account.get("id", ""),
    }
    db.create_oauth_flow(
        user["id"], "autoclaw-intl", flow_id, flow_id, ttl_seconds=FLOW_TTL,
        context=json.dumps(context, ensure_ascii=False))
    return {"flow_id": flow_id, "auth_url": result["oauth_url"],
            "callback_uri": navigate, "vendor": vendor}


@router.post("/autoclaw-intl/callback")
async def autoclaw_intl_callback(body: dict, user=Depends(require_user)):
    """粘贴浏览器地址栏里的 ``http://localhost:<端口>/auth/callback-…`` 链接。"""
    flow_id = str(body.get("flow_id") or "").strip()
    url = str(body.get("url") or "").strip()
    if not flow_id or not url:
        raise HTTPException(400, "缺少 flow_id 或回调链接")
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "autoclaw-intl":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    context = _flow_context(flow)
    vendor = context.get("vendor", "zai")
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    try:
        code, state = autoclaw_oauth.parse_callback(url, vendor)
        expected = context.get("upstream_state") or ""
        if expected and state and state != expected:
            error = "回调链接不属于本次登录（state 不匹配），请使用最新打开的登录页回调"
            db.finish_oauth_flow(flow["state"], "failed",
                                 json.dumps({"error": error}, ensure_ascii=False))
            return {"status": "failed", "error": error}
        credentials = await run_in_threadpool(
            autoclaw_oauth.exchange_code, vendor, code, state,
            context.get("navigate_uri", ""), context.get("device_id", ""))
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.get("/autoclaw-intl/poll")
async def autoclaw_intl_poll(flow_id: str, user=Depends(require_user)):
    """本机部署：18080 回调服务接住 Google 回调后自动换码。"""
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "autoclaw-intl":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    context = _flow_context(flow)
    upstream_state = context.get("upstream_state", "")
    callback = (trae_callback_server.take_autoclaw_callback(upstream_state)
                if upstream_state else None)
    if not callback:
        return {"status": "pending"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    code = callback.get("code") or ""
    state = callback.get("state") or upstream_state
    try:
        credentials = await run_in_threadpool(
            autoclaw_oauth.exchange_code, context.get("vendor", "zai"),
            code, state, context.get("navigate_uri", ""),
            context.get("device_id", ""))
    except PlatformError as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(e)}, ensure_ascii=False))
        return {"status": "failed", "error": str(e)}
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.get("/autoclaw-intl/callback", response_class=HTMLResponse)
async def autoclaw_intl_browser_callback(request: Request, user=Depends(require_user)):
    """本机回调助手转发进来的 loopback GET 回调：校验 state 后换码并返回提示页。"""
    params = {k: v for k, v in request.query_params.items() if v}
    flow_id = params.pop("__flow_id", "")
    flow = flow_for_user(flow_id, user["id"], "autoclaw-intl")
    if not flow:
        return HTMLResponse(callback_page(
            "授权失败", "授权流程不存在或与当前账号不匹配，请回到应用重新发起。", False), status_code=400)
    ended = completed_or_rejected(flow)
    if ended is not None:
        return ended
    context = _flow_context(flow)
    vendor = context.get("vendor", "zai")
    navigate = context.get("navigate_uri", "")
    nav = urllib.parse.urlparse(navigate or "http://localhost:18432/auth/callback-zai")
    port = nav.port or 18432
    try:
        url = (f"http://localhost:{port}/auth/callback-{vendor}?"
               + urllib.parse.urlencode(params))
        code, state = autoclaw_oauth.parse_callback(url, vendor)
        expected = context.get("upstream_state") or ""
        if expected and state and state != expected:
            raise PlatformError("回调链接不属于本次登录（state 不匹配），请使用最新打开的登录页回调")
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return HTMLResponse(callback_page("授权失败", str(exc), False), status_code=400)
    if not db.claim_oauth_flow(flow["state"]):
        fresh = db.get_oauth_flow_by_flow_id(flow["flow_id"], user["id"])
        if fresh and fresh["status"] == "failed":
            result = json.loads(fresh.get("result") or "{}")
            return HTMLResponse(callback_page(
                "授权失败", str(result.get("error") or "未知错误"), False), status_code=400)
        return HTMLResponse(callback_page(
            "登录成功", "该授权正在处理或已完成，请返回原页面查看结果。", True))
    try:
        credentials = await run_in_threadpool(
            autoclaw_oauth.exchange_code, vendor, code, state, navigate,
            context.get("device_id", ""))
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return HTMLResponse(callback_page("授权失败", str(exc), False), status_code=400)
    result = {"uid": credentials.get("uid", ""), "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return HTMLResponse(callback_page("登录成功", "请返回原页面，账号会自动保存并关闭弹窗。", True))


