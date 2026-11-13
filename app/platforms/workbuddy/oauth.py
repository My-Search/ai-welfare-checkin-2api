"""WorkBuddy 设备授权（国内版 + 国际版共用骨架，原 routers/oauth_router.py）。

双区域是国内/国际**两套独立上游**，但授权协议同形，故端点共居本模块。
"""
import base64
import json
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from . import client as workbuddy_client
from .. import oauth_common as _oc
from ..base import http_request
from ..workbuddy_intl import client as workbuddy_intl
from ...core.auth import require_user

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

_reauth_account = _oc._reauth_account
_assert_platform_match = _oc._assert_platform_match
_new_flow_id = _oc._new_flow_id
FLOW_TTL = _oc.FLOW_TTL

# 授权端点与 meter / refresh 同属 /v2/plugin/auth 族，上游按 UA 校验客户端
# 身份：不以 WorkBuddy/<版本> 开头回 error 10085（client.py W6）。旧
# CLI/2.63.2 CodeBuddy/2.63.2 是 auto-checkin 时代的 CodeBuddy CLI 形态，
# 已统一改用桌面身分 WorkBuddy/5.9.3——与 refresh（client.UA）、国际版
# OAuth（workbuddy_intl.auth_headers 的 BILLING_UA）三方一致；直接引用
# client 常量做单一来源，防止下次版本升级再漂移。
WORKBUDDY_AUTH_BASE = workbuddy_client.AUTH_BASE
WORKBUDDY_UA = workbuddy_client.UA
WORKBUDDY_INTL_AUTH_BASE = workbuddy_intl.AUTH_BASE


def _wb_start(auth_base: str, platform: str, body: dict | None,
              user) -> dict:
    """发起设备授权：拿 state + authUrl，落一条 oauth flow，返回 flow_id。"""
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, platform)

    try:
        if platform == "workbuddy-intl":
            # 国际版必须带完整身分头（Origin/Referer/X-CodeBuddy-Request…）
            info = workbuddy_intl.build_login_state("CLI")
            state, auth_url = info["state"], info["auth_url"]
        else:
            # http_request 是同步网络调用：放线程池，避免阻塞事件循环
            resp = http_request(
                "POST", f"{auth_base}/v2/plugin/auth/state?platform=CLI",
                {"User-Agent": WORKBUDDY_UA, "Content-Type": "application/json"}, {})
            data = resp.get("data") or {}
            state, auth_url = data.get("state"), data.get("authUrl")
            if not state or not auth_url:
                raise HTTPException(
                    502, f"无法获取授权 state: "
                         f"{json.dumps(resp, ensure_ascii=False)[:300]}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"请求授权失败: {e}")

    flow_id = _new_flow_id()
    db.create_oauth_flow(user["id"], platform, state, flow_id, ttl_seconds=FLOW_TTL)
    return {"flow_id": flow_id, "auth_url": auth_url}


def _wb_poll_token_cn(auth_base: str, state: str) -> dict:
    """国内版：用 state 向 copilot.tencent.com 轮询 token 并整理凭证。"""
    token_resp = http_request(
        "GET", f"{auth_base}/v2/plugin/auth/token?state={state}",
        {"User-Agent": WORKBUDDY_UA})
    token_data = token_resp.get("data") or {}
    access_token = token_data.get("accessToken") or token_data.get("access_token")
    if not access_token:
        return {}

    refresh_token = token_data.get("refreshToken") or token_data.get("refresh_token")
    expires_in = token_data.get("expiresIn") or token_data.get("expires_in", 0)
    domain = token_data.get("domain", "codebuddy.cn")

    # 从 JWT 提取 uid
    uid = "workbuddy"
    try:
        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload))
        uid = str(decoded.get("preferred_username") or decoded.get("uid")
                  or decoded.get("userId") or decoded.get("sub") or "workbuddy")
    except Exception:
        pass

    credentials = {
        "uid": uid,
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": time.time() + (expires_in or 7 * 24 * 3600),
        "domain": domain,
    }
    return {"uid": uid, "credentials": credentials}


@router.post("/workbuddy/start")
async def workbuddy_start(body: dict | None = None, user=Depends(require_user)):
    """发起 WorkBuddy 国内版设备授权，返回登录 URL + flow_id。

    ``body.account_id`` 非空时表示「重新授权已有账号」，流程结束后前端改调
    /api/accounts/{id}/reauth 覆盖凭证。
    """
    return await run_in_threadpool(
        _wb_start, WORKBUDDY_AUTH_BASE, "workbuddy", body, user)


@router.get("/workbuddy/poll")
async def workbuddy_poll(flow_id: str, user=Depends(require_user)):
    return await _wb_poll(flow_id, user, "workbuddy", WORKBUDDY_AUTH_BASE)


@router.post("/workbuddy-intl/start")
async def workbuddy_intl_start(body: dict | None = None, user=Depends(require_user)):
    """发起 WorkBuddy 国际版（www.workbuddy.ai）设备授权。

    国际版与国内版是两套独立上游：这里拿到的是 workbuddy.ai 的授权页，
    登录后写入的凭证 domain 为 www.workbuddy.ai。
    """
    return await run_in_threadpool(
        _wb_start, WORKBUDDY_INTL_AUTH_BASE, "workbuddy-intl", body, user)


@router.get("/workbuddy-intl/poll")
async def workbuddy_intl_poll(flow_id: str, user=Depends(require_user)):
    return await _wb_poll(flow_id, user, "workbuddy-intl",
                          WORKBUDDY_INTL_AUTH_BASE)


async def _wb_poll(flow_id: str, user, platform: str, auth_base: str) -> dict:
    """轮询授权结果（国内版 / 国际版共用）。

    授权页未完成时上游回「仍在等待」，这里统一映射成 pending，让前端继续轮询。
    """
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != platform:
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        result = json.loads(flow["result"] or "{}")
        return {"status": "done", **result}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    # 向平台轮询 token（同步网络调用：放线程池）
    try:
        if platform == "workbuddy-intl":
            result = await run_in_threadpool(
                workbuddy_intl.poll_login_token, flow["state"])
            if result.get("status") == "error":
                return {"status": "failed", "error": result.get("error", "授权失败")}
            if result.get("status") != "done":
                return {"status": "pending"}
            result.pop("status", None)
        else:
            result = await run_in_threadpool(
                _wb_poll_token_cn, auth_base, flow["state"])
            if not result:
                return {"status": "pending"}
    except Exception:
        return {"status": "pending"}

    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


