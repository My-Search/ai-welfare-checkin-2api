"""登录/登出 + 首次初始化（/setup）+ 用户管理 API。

- 系统不开放注册：只有当数据库中没有任何用户时，/setup 才允许创建账号，
  该账号自动成为管理员。
- 登录后由管理员在「设置 → 用户管理」中添加/修改/删除普通账号。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from .. import db
from ..core import auth
from ..core.security import hash_password, verify_password

router = APIRouter()
# 共享 Jinja2 环境（含 static_ver 破缓存全局函数）
from ..templating import templates as TEMPLATES


@router.get("/login")
async def login_page(request: Request, user=Depends(auth.current_user)):
    if user:
        return auth_redir("/")
    first = db.user_count() == 0
    return TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {"first": first, "error": None},
    )


def auth_redir(path: str):
    from fastapi.responses import RedirectResponse
    return RedirectResponse(path, status_code=302)


@router.post("/login")
async def login(request: Request):
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    first = db.user_count() == 0
    if not username or not password:
        return TEMPLATES.TemplateResponse(
            request, "login.html",
            {"first": first, "error": "请输入用户名和密码"},
            status_code=400,
        )

    user = db.get_user_by_name(username)
    if user is None or not verify_password(password, user["password_hash"]):
        # data/need-reset-pwd.req 只能重置管理员密码，该指引仅对管理员账号展示；
        # 普通用户（含用户名不存在）提示联系管理员重置。
        if user is not None and user["is_admin"]:
            error = ("用户名或密码错误，如需重置请创建data/need-reset-pwd.req文件"
                     "直接输入新密码保存并重启服务。")
        else:
            error = "用户名或密码错误，请联系管理员重置密码"
        return TEMPLATES.TemplateResponse(
            request, "login.html",
            {"first": first, "error": error},
            status_code=401,
        )

    token = auth.create_session_cookie(user["id"])
    resp = auth_redir("/")
    resp.set_cookie(auth.SESSION_COOKIE, token, httponly=True,
                    samesite="lax", max_age=config_session_ttl())
    return resp


def config_session_ttl() -> int:
    from .. import config
    return config.SESSION_TTL_HOURS * 3600


# ---------------------------------------------------------------------------
# 首次初始化（代替注册：仅当系统中没有任何用户时可用）
# ---------------------------------------------------------------------------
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


@router.get("/setup")
async def setup_page(request: Request, user=Depends(auth.current_user)):
    if db.user_count() > 0:
        # 已初始化：入口一律关闭
        return auth_redir("/login")
    return TEMPLATES.TemplateResponse(
        request, "login.html", {"first": True, "error": None},
    )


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
        return TEMPLATES.TemplateResponse(
            request, "login.html", {"first": True, "error": error},
            status_code=400,
        )

    db.create_user(username, hash_password(password), is_admin=1)

    user = db.get_user_by_name(username)
    token = auth.create_session_cookie(user["id"])
    resp = auth_redir("/")
    resp.set_cookie(auth.SESSION_COOKIE, token, httponly=True,
                    samesite="lax", max_age=config_session_ttl())
    return resp


# 兼容旧入口：/register 仅在系统未初始化时等同 /setup，否则一律跳转登录页
@router.get("/register")
async def register_redirect(user=Depends(auth.current_user)):
    return auth_redir("/setup" if db.user_count() == 0 else "/login")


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
    resp = auth_redir("/login")
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp
