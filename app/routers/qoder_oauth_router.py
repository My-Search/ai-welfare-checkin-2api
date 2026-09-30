"""Qoder OAuth / PAT 添加账号与重新授权。

与 WorkBuddy / Trae 的授权流程并列，单独成模块（避免改动 oauth_router 的
CRLF 文件与既有流程）：

**设备授权（PKCE，服务端轮询）**：
  1. ``POST /api/oauth/qoder/start`` 生成 PKCE 登录 URL（qoder.com.cn）；
  2. 用户在新窗口完成登录，本服务轮询 ``/api/oauth/qoder/poll``；
  3. 拿到 device token 后调 userinfo 补 uid/name 并返回 credentials。

**PAT 直连**：``POST /api/oauth/qoder/pat`` 用 PAT 走 jobToken 交换。

发起流程复用 ``oauth_flows`` 表（platform='qoder'）：state 存 PKCE verifier，
device_id 存 nonce，flow_id 对外。凭据由前端拿到后调 ``/api/accounts`` 落库。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..clients.qoder import oauth as qoder_oauth
from ..core.auth import require_user

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

FLOW_TTL = 600  # 流程有效期 10 分钟


def _new_flow_id() -> str:
    import secrets
    return secrets.token_urlsafe(16)


def _reauth_account(account_id, user_id: str) -> dict:
    aid = str(account_id or "").strip()
    if not aid:
        return {}
    a = db.get_account(aid, user_id)
    if not a:
        raise HTTPException(404, "待重新授权的账号不存在（可能已被删除）")
    if a["platform"] != "qoder":
        raise HTTPException(400, f"该账号属于 {a['platform']}，不能在此平台重新授权")
    return a


@router.post("/qoder/start")
async def qoder_start(body: dict | None = None, user=Depends(require_user)):
    """发起 Qoder 设备授权：生成 PKCE 登录 URL，返回 flow_id。"""
    _reauth_account((body or {}).get("account_id"), user["id"])
    login_url, verifier, nonce = qoder_oauth.build_login_url()
    flow_id = _new_flow_id()
    # 复用 oauth_flows：state 存 verifier（poll 回填），device_id 存 nonce。
    db.create_oauth_flow(user["id"], "qoder", verifier, flow_id,
                         device_id=nonce, ttl_seconds=FLOW_TTL)
    return {"flow_id": flow_id, "login_url": login_url}


@router.get("/qoder/poll")
async def qoder_poll(flow_id: str, user=Depends(require_user)):
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "qoder":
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

    # state=verifier，device_id=nonce
    try:
        device_token, refresh_token, expires_at = await run_in_threadpool(
            qoder_oauth.poll_token, flow["device_id"] or "", flow["state"] or "")
    except Exception:
        return {"status": "pending"}
    if not device_token:
        return {"status": "pending"}

    try:
        acct = await run_in_threadpool(
            qoder_oauth.build_account_from_device_token, device_token, refresh_token,
            expires_at)
    except Exception as e:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": f"获取账号信息失败: {e}"},
                                        ensure_ascii=False))
        return {"status": "failed", "error": f"获取账号信息失败: {e}"}

    result = {"uid": acct["uid"], "name": acct["name"],
              "credentials": acct["credentials"]}
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


@router.post("/qoder/pat")
async def qoder_pat(body: dict, user=Depends(require_user)):
    """用 PAT 添加/重新授权 Qoder 账号（成功返回 credentials，前端落库）。"""
    pat = str((body or {}).get("pat") or "").strip()
    if not pat:
        raise HTTPException(400, "缺少 PAT")
    _reauth_account((body or {}).get("account_id"), user["id"])
    try:
        acct = await run_in_threadpool(qoder_oauth.build_account_from_pat, pat)
    except Exception as e:
        raise HTTPException(502, f"PAT 校验失败: {e}") from e
    return {"uid": acct["uid"], "name": acct["name"],
            "credentials": acct["credentials"]}
