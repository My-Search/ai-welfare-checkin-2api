"""登录/登出 + 首次初始化（/setup）+ 当前用户 + 用户管理 API。

- 系统不开放注册：只有当数据库中没有任何用户时，/setup 才允许创建账号，
  该账号自动成为管理员。
- 登录后由管理员在「设置 → 用户管理」中添加/修改/删除普通账号。
- 页面（/login、/setup）由单页应用托管；本模块仅提供认证接口与 JSON API。
"""
import os
import threading
import time
from collections import deque
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import db, spa
from ..core import auth
from ..core.security import hash_password, verify_password

router = APIRouter()

# ---------------------------------------------------------------------------
# 登录失败限速：同一来源 IP 在窗口期内失败次数达到上限后暂时拒绝（防暴力破解与 CPU DoS）
# ---------------------------------------------------------------------------
LOGIN_FAIL_WINDOW = int(os.environ.get("LOGIN_FAIL_WINDOW_SEC", "300"))
LOGIN_FAIL_LIMIT = int(os.environ.get("LOGIN_FAIL_LIMIT", "10"))

_login_failures: dict[str, deque[float]] = {}
_login_lock = threading.Lock()


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _too_many_failures(key: str) -> bool:
    now = time.time()
    with _login_lock:
        q = _login_failures.get(key)
        if q is None:
            return False
        while q and now - q[0] > LOGIN_FAIL_WINDOW:
            q.popleft()
        return len(q) >= LOGIN_FAIL_LIMIT


def _record_failure(key: str) -> None:
    now = time.time()
    with _login_lock:
        _login_failures.setdefault(key, deque()).append(now)
        # 防止被大量随机来源 IP 撑爆内存：超过 4096 个来源时清掉过期项
        if len(_login_failures) > 4096:
            for k in list(_login_failures):
                q = _login_failures[k]
                while q and now - q[0] > LOGIN_FAIL_WINDOW:
                    q.popleft()
                if not q:
                    _login_failures.pop(k, None)


def _clear_failures(key: str) -> None:
    with _login_lock:
        _login_failures.pop(key, None)


def _user_public(user) -> dict:
    return {"id": user["id"], "username": user["username"], "is_admin": bool(user["is_admin"])}


def _check_password(username: str, password: str) -> tuple[object | None, str | None]:
    """校验用户名口令。返回 (user, error_message)。"""
    if not username or not password:
        return None, "请输入用户名和密码"
    user = db.get_user_by_name(username)
    if user is None or not verify_password(password, user["password_hash"]):
        # data/need-reset-pwd.req 只能重置管理员密码，该指引仅对管理员账号展示；
        # 普通用户（含用户名不存在）提示联系管理员重置。
        if user is not None and user["is_admin"]:
            return None, ("用户名或密码错误，如需重置请创建data/need-reset-pwd.req文件"
                          "直接输入新密码保存并重启服务。")
        return None, "用户名或密码错误，请联系管理员重置密码"
    return user, None


def _start_session(user, request: Request) -> JSONResponse:
    token = auth.create_session_cookie(user["id"])
    resp = JSONResponse({"ok": True, "user": _user_public(user)})
    auth.set_session_cookie(resp, token, request)
    return resp


# ---------------------------------------------------------------------------
# 页面（单页应用入口）
# ---------------------------------------------------------------------------
@router.get("/login")
async def login_page(request: Request, user=Depends(auth.current_user)):
    if user:
        return RedirectResponse("/", status_code=302)
    return spa.render_index()


@router.get("/setup")
async def setup_page(request: Request, user=Depends(auth.current_user)):
    if db.user_count() > 0:
        # 已初始化：入口一律关闭
        return RedirectResponse("/login", status_code=302)
    return spa.render_index()


# ---------------------------------------------------------------------------
# JSON 认证接口（单页应用使用）
# ---------------------------------------------------------------------------
@router.get("/api/auth/mode")
async def auth_mode(request: Request, user=Depends(auth.current_user)):
    return {"first": db.user_count() == 0, "logged_in": user is not None}


@router.get("/api/me")
async def me(user=Depends(auth.require_user)):
    return _user_public(user)


@router.post("/api/auth/login")
async def api_login(request: Request):
    body = await request.json()
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    if not username or not password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")

    key = _client_key(request)
    if _too_many_failures(key):
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")

    user, error = _check_password(username, password)
    if error:
        _record_failure(key)
        raise HTTPException(status_code=401, detail=error)
    _clear_failures(key)
    return _start_session(user, request)


def _validate_credentials(username: str, password: str, password2: str) -> str | None:
    if not username or not password:
        return "请输入用户名和密码"
    if len(username) > 32:
        return "用户名最长 32 字符"
    if len(password) < 6:
        return "密码至少 6 位"
    if password != password2:
        return "两次输入的密码不一致"
    return None


@router.post("/api/auth/setup")
async def api_setup(request: Request):
    if db.user_count() > 0:
        raise HTTPException(status_code=403, detail="系统已初始化，不开放注册")
    body = await request.json()
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    password2 = str(body.get("password2", ""))
    error = _validate_credentials(username, password, password2)
    if error:
        raise HTTPException(status_code=400, detail=error)
    db.create_user(username, hash_password(password), is_admin=1)
    user = db.get_user_by_name(username)
    return _start_session(user, request)


# ---------------------------------------------------------------------------
# 兼容旧入口：表单 POST（脚本/书签仍可用；浏览器页面已由单页应用接管）
# ---------------------------------------------------------------------------
@router.post("/login")
async def login(request: Request):
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    key = _client_key(request)
    if _too_many_failures(key):
        return RedirectResponse("/login?error=" + quote("登录失败次数过多，请稍后再试"), status_code=303)
    user, error = _check_password(username, password)
    if error:
        _record_failure(key)
        return RedirectResponse("/login?error=" + quote(error), status_code=303)

    _clear_failures(key)
    token = auth.create_session_cookie(user["id"])
    resp = RedirectResponse("/", status_code=302)
    auth.set_session_cookie(resp, token, request)
    return resp


@router.post("/setup")
async def setup(request: Request):
    if db.user_count() > 0:
        raise HTTPException(status_code=403, detail="系统已初始化，不开放注册")
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    password2 = str(form.get("password2", ""))
    error = _validate_credentials(username, password, password2)
    if error:
        return RedirectResponse("/setup?error=" + quote(error), status_code=303)

    db.create_user(username, hash_password(password), is_admin=1)
    user = db.get_user_by_name(username)
    token = auth.create_session_cookie(user["id"])
    resp = RedirectResponse("/", status_code=302)
    auth.set_session_cookie(resp, token, request)
    return resp


# 兼容旧入口：/register 仅在系统未初始化时等同 /setup，否则一律跳转登录页
@router.get("/register")
async def register_redirect(user=Depends(auth.current_user)):
    return RedirectResponse("/setup" if db.user_count() == 0 else "/login", status_code=302)


# ---------------------------------------------------------------------------
# 用户管理 API（仅管理员）
# ---------------------------------------------------------------------------
@router.get("/api/users")
async def list_users(user=Depends(auth.require_admin)):
    users = []
    for u in db.list_users():
        users.append({
            "id": u["id"],
            "username": u["username"],
            "is_admin": bool(u["is_admin"]),
            "created_at": u["created_at"],
        })
    return {"users": users, "current_id": user["id"]}


@router.post("/api/users")
async def create_user(request: Request, user=Depends(auth.require_admin)):
    body = await request.json()
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    if not username or not password:
        raise HTTPException(400, "请输入用户名和密码")
    if len(username) > 32:
        raise HTTPException(400, "用户名最长 32 字符")
    if len(password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    if db.get_user_by_name(username):
        raise HTTPException(400, "用户名已存在")
    db.create_user(username, hash_password(password), is_admin=0)
    return {"ok": True}


@router.patch("/api/users/{uid}")
async def update_user(uid: str, request: Request, user=Depends(auth.require_admin)):
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404, "用户不存在")
    body = await request.json()
    username = str(body.get("username", "")).strip() if "username" in body else None
    password = str(body.get("password", "")) if "password" in body else None

    if username is not None:
        if not username:
            raise HTTPException(400, "用户名不能为空")
        if len(username) > 32:
            raise HTTPException(400, "用户名最长 32 字符")
        exists = db.get_user_by_name(username)
        if exists and exists["id"] != uid:
            raise HTTPException(400, "用户名已存在")
    if password is not None and password and len(password) < 6:
        raise HTTPException(400, "密码至少 6 位")

    db.update_user(uid,
                   username=username,
                   password_hash=hash_password(password) if password else None)
    return {"ok": True}


@router.delete("/api/users/{uid}")
async def delete_user(uid: str, user=Depends(auth.require_admin)):
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404, "用户不存在")
    if u["is_admin"]:
        raise HTTPException(400, "管理员账号不允许删除")
    if u["id"] == user["id"]:
        raise HTTPException(400, "不能删除当前登录账号")
    db.delete_user(uid)
    return {"ok": True}


@router.post("/logout")
async def logout(request: Request):
    token = getattr(request.state, "session_token", None) \
        or request.cookies.get(auth.SESSION_COOKIE)
    if token:
        db.delete_session(token)
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp