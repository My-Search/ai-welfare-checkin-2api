"""百度搭子（DuMate）登录辅助端点。

本平台没有 OAuth 授权码流程（百度网页会话 Cookie 是唯一凭据），所以自有
路由只提供两件事：

1. ``GET /api/oauth/dumate/login-url``：返回百度登录页地址，供前端「打开登录
   页面」按钮使用（人工登录后从 DevTools 复制 Cookie 粘贴回来）；
2. ``POST /api/oauth/dumate/check``：**用粘贴的 Cookie 换一次 gateway token**
   做测活——Cookie 拼错、已过期、缺关键键都能立刻得到明确报错，而不是等到
   第一次签到才失败。

前端契约（static/app-*.js）：``GET {login_url}`` → ``{login_url}``；
``POST {check}`` → ``{ok, uid, name, credentials, error?}``。
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ...core.auth import require_user
from ..base import PlatformError
from . import constants as C
from .client import DuMateClient

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.get("/dumate/login-url")
async def dumate_login_url(user=Depends(require_user)):
    """百度登录页地址（人工登录后复制 Cookie）。"""
    return {"login_url": C.LOGIN_URL}


@router.post("/dumate/check")
async def dumate_check(body: dict, user=Depends(require_user)):
    """用粘贴的 Cookie 测活：换一次 gateway token，并回传可用凭证。"""
    cookie = str((body or {}).get("cookie") or "").strip()
    if not cookie:
        raise HTTPException(400, "请填写百度搭子的 Cookie")
    cookies = C.parse_cookie_string(cookie)
    if not cookies:
        raise HTTPException(400, "Cookie 格式无法解析（应形如 name=value; name2=value2）")
    # 缺 httpOnly 会话键时上游对所有接口都回登录页：这里先给出可操作提示，
    # 避免用户对着「登录态已失效」反复重试同一份复制方式错误的 Cookie。
    missing = C.missing_required_cookies(cookies)
    if missing:
        raise HTTPException(
            400, f"Cookie 缺少关键字段：{', '.join(missing)}。{C.MISSING_COOKIE_HINT}")
    client = DuMateClient({"cookie": cookie})
    try:
        token = await run_in_threadpool(client.fetch_gateway_token)
    except PlatformError as e:
        raise HTTPException(400, str(e))
    identity = client.fetch_identity()
    credentials = {"cookie": cookie, **token}
    return {"ok": True, "uid": identity.get("uid", ""),
            "name": identity.get("name", ""), "credentials": credentials}
