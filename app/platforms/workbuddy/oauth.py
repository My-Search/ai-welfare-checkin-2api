"""WorkBuddy 设备授权（国内版 + 国际版共用骨架，原 routers/oauth_router.py）。

双区域是国内/国际**两套独立上游**，但授权协议同形，故端点共居本模块。

**登录身份是 WorkBuddy 桌面版，不是 CodeBuddy CLI**（magpie 0.2.34
browserSignIn L1883-1905）：授权端点按 ``platform`` 参数区分客户端形态——
``CLI`` 是旧 CodeBuddy CLI 的形态，登录页与换取的会话都按 CLI 画像走；桌面
版发 ``platform=workbuddy``（国内）/ ``platform=workbuddy-ai``（国际），并把
授权页 URL 改写上桌面版本号（官方 openAuthUrl 带 CLIENT_INFO_PLUGIN_VERSION；
国内站对 version < 5.8.0 隐藏企业微信入口，旧 CLI 形态因此少一种登录方式）。
"""
import base64
import json
import secrets
import time
import urllib.parse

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
# 身份：不以 WorkBuddy/<版本> 开头回 error 10085（client.py W6）。直接引用
# client 常量做单一来源，防止下次版本升级再漂移。
WORKBUDDY_AUTH_BASE = workbuddy_client.AUTH_BASE
WORKBUDDY_UA = workbuddy_client.UA
WORKBUDDY_APP_VERSION = workbuddy_client.APP_VERSION
WORKBUDDY_INTL_AUTH_BASE = workbuddy_intl.AUTH_BASE
WORKBUDDY_INTL_UA = workbuddy_intl.BILLING_UA

# 授权端点（上游按 platform= 查询参数区分客户端形态：workbuddy = 国内桌面版，
# workbuddy-ai = 国际桌面版；CLI 是旧 CodeBuddy CLI 形态，已弃用——见模块注释）
AUTH_STATE_PATH = "/v2/plugin/auth/state"
AUTH_TOKEN_PATH = "/v2/plugin/auth/token"
LOGIN_ACCOUNT_PATH = "/v2/plugin/login/account"
ACCOUNTS_PATH = "/v2/plugin/accounts"

# 授权轮询的「仍在等待」业务码（magpie browserSignIn poll L1884-1908）：
# 11217 = token 还没就绪（用户未完成浏览器登录）；12151 = 登录账号还没绑定到
# state（token 已发、账号信息晚一步）。非等待类业务码 = 流程失败，不再傻等。
TOKEN_PENDING_CODE = 11217
ACCOUNT_PENDING_CODE = 12151
# 网关层面同样视为「还没好」的 HTTP 状态（上游 poll 对 408/429 原地重试）
PENDING_HTTP_STATUSES = (408, 429)

# 授权页请求头（magpie browserSignIn L1884-1889）：X-No-* 家族告诉上游「本次
# 授权不带既有会话/账号上下文」——插件宿主没有要代入的登录态，缺了会拿宿主
# 自身的账号上下文渲染登录页（企业/部门预选错）。
AUTH_STATE_EXTRA_HEADERS = {
    "X-No-Authorization": "true",
    "X-No-User-Id": "true",
    "X-No-Enterprise-Id": "true",
    "X-No-Department-Info": "true",
}


def _auth_url_of(raw: str, app_version: str) -> str:
    """改写上游给的授权页 URL：补桌面版本号 + 登录会话 id。

    官方桌面 openAuthUrl 以自身版本打开授权页（version =
    CLIENT_INFO_PLUGIN_VERSION）；国内站对 version < 5.8.0 隐藏企业微信入口
    （magpie L1893-1897，shenyebuwu 实证），CLI 形态的 2.0.0 版本号因此少
    一种登录方式。loginSessionId 是官方同步带的随机 hex。
    """
    url = urllib.parse.urlparse(str(raw or ""))
    if url.scheme != "https":
        raise HTTPException(502, f"授权页不是 https: {raw!r}")
    query = dict(urllib.parse.parse_qsl(url.query))
    query["version"] = app_version
    query["loginSessionId"] = secrets.token_hex(16)
    return urllib.parse.urlunparse(url._replace(query=urllib.parse.urlencode(query)))


def _pending(resp: dict) -> bool:
    """轮询响应是否属「还没好」：等待类业务码或网关 408/429。"""
    status = resp.get("_status")
    if isinstance(status, int) and status in PENDING_HTTP_STATUSES:
        return True
    try:
        code = int(resp.get("code")) if resp.get("code") is not None else 0
    except (TypeError, ValueError):
        code = 0
    return code in (0, TOKEN_PENDING_CODE)


def _login_account(auth_base: str, state: str, access: str, domain: str,
                   ua: str) -> dict:
    """按 state 取登录账号（magpie browserSignIn callback L1908-1916）。

    返回 ``{"who": {...}, "pending": bool}``：pending = 账号还没绑定到 state
    （12151），调用方决定等待还是按 JWT 兜底；其余网络异常按不可得处理。
    """
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Authorization": f"Bearer {access}",
        "X-Domain": domain,
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
    }
    try:
        resp = http_request(
            "GET", f"{auth_base}{LOGIN_ACCOUNT_PATH}?state={state}",
            headers, include_status=True)
    except Exception:
        return {"who": {}, "pending": False}
    # 「还没绑定到 state」= 业务码 12151 或网关 408/429（magpie poll retry
    # [12151]）；其余响应按数据读——code 0 + 有 data 是**成功**，不是等待。
    status = resp.get("_status")
    if isinstance(status, int) and status in PENDING_HTTP_STATUSES:
        return {"who": {}, "pending": True}
    try:
        code = int(resp.get("code")) if resp.get("code") is not None else 0
    except (TypeError, ValueError):
        code = 0
    if code == ACCOUNT_PENDING_CODE:
        return {"who": {}, "pending": True}
    who = resp.get("data")
    return {"who": who if isinstance(who, dict) else {}, "pending": False}


def _enterprise_of(auth_base: str, access: str, domain: str, who: dict,
                   ua: str) -> str:
    """登录账号的企业归属（magpie enterpriseOf L487-520）。

    /login/account 直接给了 enterpriseId 就用它；个人账号（type 空/personal
    且无 enterpriseId）不查。非个人但缺 id 时查账号列表：同 uid 的企业条目
    里按「同 type 唯一 → lastLogin 唯一 → 唯一条目」挑（与官方客户端
    mergeCurrentAccountDetails 同款选择）。查不到/异常回空串（个人处理）。
    """
    own = str(who.get("enterpriseId") or "").strip()
    type_ = str(who.get("type") or "").strip().lower()
    if not own and (not type_ or type_ == "personal"):
        return ""
    if own:
        return own
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Authorization": f"Bearer {access}",
        "X-Domain": domain,
    }
    try:
        resp = http_request("GET", f"{auth_base}{ACCOUNTS_PATH}", headers)
    except Exception:
        return ""
    accounts = (resp.get("data") or {}).get("accounts")
    if not isinstance(accounts, list):
        return ""
    uid = str(who.get("uid") or "").strip()
    mine = [a for a in accounts if isinstance(a, dict)
            and str(a.get("uid") or "").strip() == uid
            and str(a.get("enterpriseId") or "").strip()]
    same = [a for a in mine
            if str(a.get("type") or "").strip().lower() == type_]
    last = [a for a in mine if a.get("lastLogin")]
    pick = (same[0] if len(same) == 1
            else last[0] if len(last) == 1
            else mine[0] if len(mine) == 1 else None)
    return str(pick.get("enterpriseId") or "").strip() if pick else ""


def _wb_start(auth_base: str, platform: str, body: dict | None,
              user, desktop_platform: str, app_version: str, ua: str) -> dict:
    """发起设备授权：拿 state + authUrl，落一条 oauth flow，返回 flow_id。

    ``desktop_platform`` 是桌面客户端形态参数（workbuddy / workbuddy-ai），
    随 ``platform=`` 查询参数发给上游——授权页与换取的会话按桌面客户端走，
    不再以 CodeBuddy CLI 形态发起（见模块注释）。
    """
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, platform)

    try:
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json",
                   "User-Agent": ua, **AUTH_STATE_EXTRA_HEADERS}
        resp = http_request(
            "POST", f"{auth_base}{AUTH_STATE_PATH}?platform={desktop_platform}",
            headers, {}, timeout=30)
        data = resp.get("data") or {}
        state, auth_url = data.get("state"), data.get("authUrl")
        if not state or not auth_url:
            raise HTTPException(
                502, f"无法获取授权 state: "
                     f"{json.dumps(resp, ensure_ascii=False)[:300]}")
        auth_url = _auth_url_of(auth_url, app_version)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"请求授权失败: {e}")

    flow_id = _new_flow_id()
    db.create_oauth_flow(user["id"], platform, state, flow_id, ttl_seconds=FLOW_TTL)
    return {"flow_id": flow_id, "auth_url": auth_url}


def _wb_poll_token_cn(auth_base: str, state: str) -> dict:
    """国内版：用 state 向 copilot.tencent.com 轮询 token 并整理凭证。

    对齐 magpie browserSignIn callback（0.2.34）：token 就绪后再按 state 取
    登录账号（uid/昵称/企业归属）——uid 不再只从 JWT 猜，企业账号据此补
    enterpriseId（meter/刷新都要带企业头，缺了企业 meter 直接 400）。
    """
    token_resp = http_request(
        "GET", f"{auth_base}{AUTH_TOKEN_PATH}?state={state}",
        {"User-Agent": WORKBUDDY_UA, "Accept": "application/json"},
        include_status=True)
    if not _pending(token_resp) and not _has_token(token_resp):
        # 非等待类业务码 = 流程失败（state 过期/被拒），不再傻等
        code = token_resp.get("code")
        msg = str(token_resp.get("msg") or token_resp.get("message")
                  or f"code={code}")[:160]
        return {"error": msg}
    token_data = token_resp.get("data") or {}
    access_token = token_data.get("accessToken") or token_data.get("access_token")
    if not access_token:
        return {}

    refresh_token = token_data.get("refreshToken") or token_data.get("refresh_token")
    expires_in = token_data.get("expiresIn") or token_data.get("expires_in", 0)
    domain = token_data.get("domain", "codebuddy.cn")

    # 从 JWT 提取 uid（兜底）
    uid = "workbuddy"
    jwt_payload = {}
    try:
        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        jwt_payload = json.loads(base64.urlsafe_b64decode(payload))
        uid = str(jwt_payload.get("preferred_username") or jwt_payload.get("uid")
                  or jwt_payload.get("userId") or jwt_payload.get("sub")
                  or "workbuddy")
    except Exception:
        pass

    # 登录账号（uid/昵称/企业归属）。账号信息晚于 token 到（12151）：短轮询
    # 几次；仍不就绪按 JWT 兜底收尾，不让整个授权卡死在这步。
    who: dict = {}
    for _ in range(3):
        got = _login_account(auth_base, state, access_token, domain, WORKBUDDY_UA)
        if got["who"]:
            who = got["who"]
            break
        if not got["pending"]:
            break   # 网络异常等不可得：直接兜底
        time.sleep(1.0)
    if who.get("uid"):
        uid = str(who["uid"])

    credentials = {
        "uid": uid,
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": time.time() + (expires_in or 7 * 24 * 3600),
        "domain": domain,
    }
    enterprise = _enterprise_of(auth_base, access_token, domain, who,
                                WORKBUDDY_UA)
    if not enterprise and who:
        enterprise = str(who.get("enterpriseId") or "").strip()
    if not enterprise:
        # JWT 里带企业归属时兜底（who 不可得的场景）
        enterprise = str(jwt_payload.get("enterpriseId")
                         or jwt_payload.get("enterprise_id") or "").strip()
    if enterprise:
        credentials["enterpriseId"] = enterprise

    result = {"uid": uid, "credentials": credentials}
    name = str(who.get("nickname") or who.get("name") or "").strip()
    if name:
        result["name"] = name
    return result


def _has_token(resp: dict) -> bool:
    data = resp.get("data") or {}
    return bool(data.get("accessToken") or data.get("access_token"))


@router.post("/workbuddy/start")
async def workbuddy_start(body: dict | None = None, user=Depends(require_user)):
    """发起 WorkBuddy 国内版设备授权，返回登录 URL + flow_id。

    ``body.account_id`` 非空时表示「重新授权已有账号」，流程结束后前端改调
    /api/accounts/{id}/reauth 覆盖凭证。
    """
    return await run_in_threadpool(
        _wb_start, WORKBUDDY_AUTH_BASE, "workbuddy", body, user,
        "workbuddy", WORKBUDDY_APP_VERSION, WORKBUDDY_UA)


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
        _wb_start, WORKBUDDY_INTL_AUTH_BASE, "workbuddy-intl", body, user,
        "workbuddy-ai", workbuddy_intl.APP_VERSION, WORKBUDDY_INTL_UA)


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
            if result.get("error"):
                return {"status": "failed", "error": result["error"]}
            if not result:
                return {"status": "pending"}
    except Exception:
        return {"status": "pending"}

    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}
