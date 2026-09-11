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
