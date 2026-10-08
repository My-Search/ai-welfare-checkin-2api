"""登录态依赖：从 Cookie 中解析会话，校验有效期。"""
from fastapi import Depends, Request
from fastapi.responses import RedirectResponse

from .. import config, db
from .security import new_token

SESSION_COOKIE = "wc_session"


def current_user(request: Request):
    """返回当前登录用户(Row)，未登录返回 None。"""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    sess = db.get_session(token)
    if not sess:
        return None
    if sess["expires_at"] < db.now_ts():
        db.delete_session(token)
        return None
    user = db.get_user(sess["user_id"])
    if not user:
        return None
    # 把会话 token 挂到 request 上，登出时使用
    request.state.session_token = token
    return user


def require_user(user=Depends(current_user)):
    if user is None:
        # 页面请求：重定向到登录页
        raise RedirException()
    return user


def require_admin(user=Depends(require_user)):
    """仅管理员可访问（API 调用返回 403）。"""
    if not user["is_admin"]:
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


class RedirException(Exception):
    pass


async def redir_exception_handler(request: Request, exc: RedirException):
    return RedirectResponse("/login", status_code=302)


def create_session_cookie(user_id: str) -> str:
    token = new_token(32)
    db.create_session(token, user_id, config.SESSION_TTL_HOURS)
    return token


def request_is_https(request: Request) -> bool:
    """判断当前请求是否走 HTTPS（含反代终止 TLS 的情形）。

    反代转发 ``X-Forwarded-Proto: https`` 时也算 HTTPS —— 否则反代部署下
    Secure Cookie / HSTS 都不会生效。
    """
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "")
    return proto.split(",")[0].strip().lower() == "https"


def set_session_cookie(resp, token: str, request: Request):
    """下发会话 Cookie。

    ``Secure`` 按配置决定：``COOKIE_SECURE=auto``（默认）时仅当本次请求是
    HTTPS 才加，避免明文部署下浏览器不回传 Cookie 导致登录失效。
    """
    secure = config.COOKIE_SECURE
    if config.COOKIE_SECURE_AUTO:
        secure = request_is_https(request)
    resp.set_cookie(SESSION_COOKIE, token, httponly=True,
                    samesite="lax", secure=secure,
                    max_age=config.SESSION_TTL_HOURS * 3600)
    return resp
