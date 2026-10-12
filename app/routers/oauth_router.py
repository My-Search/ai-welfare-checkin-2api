"""Web 端 OAuth 添加账号 / 重新授权。

WorkBuddy（设备授权流程，服务端轮询）：
  1. POST <区域上游>/v2/plugin/auth/state 拿 state + authUrl
  2. 前端展示/打开 authUrl，用户完成 SSO 登录
  3. 前端轮询 GET /api/oauth/<平台>/poll?flow_id=... → 服务端用 state 查 token

  **双区域**：国内版走 ``copilot.tencent.com``（``/api/oauth/workbuddy/*``），
  国际版走 ``www.workbuddy.ai``（``/api/oauth/workbuddy-intl/*``）。两者是独立
  上游、独立凭证，但授权协议同形，故共用同一套流程骨架。

Trae（本地回调流程，与 auto-checkin-master/login.py 一致）：
  Trae 授权页校验 auth_callback_url，必须使用官方回调 http://127.0.0.1:18080/authorize，
  自定义回调地址会导致授权页报「网络错误」。因此：
  1. /trae/start 生成登录 URL（回调指向内嵌 18080 回调服务，见 trae_callback_server.py）
  2. 用户在 trae.cn 登录 → 平台跳转 127.0.0.1:18080/authorize → 回调服务捕获参数
  3. 前端轮询 /trae/poll 时，服务端取走回调参数、ExchangeToken 换 accessToken

**重新授权**：start 接口可带 ``account_id``（已存在的待重新授权账号），启动时校验
平台一致并写入 flow，前端授权完成后改调 /api/accounts/{id}/reauth 覆盖凭证，
不再新建账号（详见 accounts_router.reauth_account）。
"""
import base64
import json
import secrets
import time
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..clients import workbuddy_intl
from ..clients.base import http_request
from ..core.auth import require_user
from . import trae_callback_server

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

FLOW_TTL = 600  # 流程有效期 10 分钟

WORKBUDDY_AUTH_BASE = "https://copilot.tencent.com"
WORKBUDDY_UA = "CLI/2.63.2 CodeBuddy/2.63.2"
WORKBUDDY_INTL_AUTH_BASE = workbuddy_intl.AUTH_BASE


def _new_flow_id() -> str:
    return secrets.token_urlsafe(16)


def _reauth_account(account_id, user_id: str) -> dict:
    """重新授权场景：解析待更新的已有账号（无 account_id 时返回空 dict）。

    账号必须属于当前用户，否则按不存在处理（404）。
    """
    aid = str(account_id or "").strip()
    if not aid:
        return {}
    a = db.get_account(aid, user_id)
    if not a:
        raise HTTPException(404, "待重新授权的账号不存在（可能已被删除）")
    # 停用账号也允许重新授权，授权完成后仍保持停用状态
    return a


def _assert_platform_match(account: dict, platform: str) -> None:
    if account and account["platform"] != platform:
        raise HTTPException(400, f"该账号属于 {account['platform']}，不能在此平台重新授权")


# ---------------------------------------------------------------------------
# WorkBuddy（国内版 / 国际版，同一套设备授权骨架）
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Trae
# ---------------------------------------------------------------------------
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
