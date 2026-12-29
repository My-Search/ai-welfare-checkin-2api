"""DevEco Code 网页登录路由（url-poll + 本机回调助手转发）。

华为授权页会向用户本机 ``http://localhost:10101/callback`` 提交 POST 表单
（``code/tempToken/siteId``），服务端部署无法监听用户本机端口：前端给用户
一条本机回调助手命令，助手收到 POST 后 302 跳回本应用的 GET 回调端点，由
本路由校验 state、换取 JWT 与 accessToken；轮询端看到 done 后保存账号。
粘贴 JWT（JWT.json）走账号页的「粘贴凭证」通道。
"""
import html
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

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


def _callback_page(title: str, message: str, ok: bool) -> str:
    color = "#16a34a" if ok else "#dc2626"
    mark = "✓" if ok else "✕"
    close = "<script>setTimeout(function(){window.close()},1800)</script>" if ok else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#f8fafc;color:#0f172a;font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}}
.box{{max-width:420px;margin:24px;padding:32px;border-radius:16px;background:#fff;
box-shadow:0 8px 30px rgba(15,23,42,.08);text-align:center}}
.mark{{width:56px;height:56px;margin:0 auto 14px;border-radius:50%;display:flex;
align-items:center;justify-content:center;font-size:28px;color:{color};background:#f1f5f9}}
h1{{margin:0 0 8px;font-size:20px}}
p{{margin:0;color:#475569}}
</style>
</head>
<body><div class="box"><div class="mark">{mark}</div><h1>{html.escape(title)}</h1>
<p>{html.escape(message)}</p></div>{close}</body></html>"""


@router.get("/deveco/callback", response_class=HTMLResponse)
async def deveco_browser_callback(request: Request, user=Depends(require_user)):
    """本机回调助手转发进来的 GET 回调：校验 state 后完成流程，返回提示页。

    浏览器在同源应用里已带登录 Cookie，因此仍走 require_user 并校验流程归属。
    原页面仍在轮询 ``/deveco/poll``，看到 done 后会保存账号并关闭弹窗。
    """
    params = {k: v for k, v in request.query_params.items() if v}
    state = str(params.get("code") or "").strip()
    if not state:
        return HTMLResponse(_callback_page("授权失败", "回调缺少 state 参数。", False), status_code=400)
    flow = db.get_oauth_flow(state)
    if not flow or flow["platform"] != "deveco" or flow["user_id"] != user["id"]:
        return HTMLResponse(_callback_page("授权失败", "授权流程不存在或与当前账号不匹配，请回到应用重新发起。", False), status_code=400)
    if flow["status"] == "done":
        return HTMLResponse(_callback_page("登录成功", "账号授权已完成，请返回原页面查看结果。", True))
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return HTMLResponse(_callback_page("授权失败", str(result.get("error") or "未知错误"), False))
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return HTMLResponse(_callback_page("授权已过期", "本次授权已超时，请回到应用重新发起。", False), status_code=400)
    try:
        temp_token = deveco_oauth.validate_callback(params, flow["state"])
    except deveco_oauth.CallbackMismatch as exc:
        return HTMLResponse(_callback_page("授权失败", str(exc), False), status_code=400)
    except PlatformError as exc:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": str(exc)}, ensure_ascii=False))
        return HTMLResponse(_callback_page("授权失败", str(exc), False), status_code=400)
    if not db.claim_oauth_flow(flow["state"]):
        return HTMLResponse(_callback_page("登录成功", "该授权正在处理或已完成，请返回原页面查看结果。", True))
    result = await run_in_threadpool(_finish, flow, temp_token)
    if result.get("status") == "done":
        return HTMLResponse(_callback_page("登录成功", "请返回原页面，账号会自动保存并关闭弹窗。", True))
    return HTMLResponse(_callback_page("授权失败", str(result.get("error") or "未知错误"), False), status_code=400)


@router.get("/deveco/poll")
async def deveco_poll(flow_id: str, user=Depends(require_user)):
    """轮询流程状态（回调由本机助手转发到 GET /deveco/callback 完成）。"""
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
