"""应用入口：FastAPI 装配。"""
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, spa
from .core import auth
from .core.security import hash_password
from . import platforms as platform_registry
from .plugin_runtime.magpie.runtime import runtime as magpie_runtime
from .routers import (accounts_router, apikey_router, auth_router, backup_router,
                      checkin_router, entry_router, magpie_accounts_router,
                      platforms_router, plugin_market_router, proxy_router,
                      providers_router, quota_router, sync_router, tree_router,
                      update_router, usage_router)
from .routers.trae_callback_server import ensure_callback_server
from .services import quota_service, updater
from .services.scheduler import start_scheduler

BASE_DIR = Path(__file__).resolve().parent.parent

app = FastAPI(title="Web Auto Checkin", docs_url=None, redoc_url=None)

# 兼容静态资源（style.css / logos / plugin-icons）挂 /static；
# 前端构建产物（index 引用的 /app-assets/assets/*.js|css）挂 dist 根目录，与 Vite 的 base="/app-assets/" 对齐。
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
if spa.SPA_DIR.is_dir():
    app.mount("/app-assets", StaticFiles(directory=str(spa.SPA_DIR)), name="app-assets")

app.include_router(auth_router.router)
app.include_router(accounts_router.router)
app.include_router(providers_router.router)
app.include_router(tree_router.router)
app.include_router(platforms_router.router)
app.include_router(plugin_market_router.router)
app.include_router(magpie_accounts_router.router)
# 平台自有路由（OAuth / 领取 / 验证码等）经注册表统一装配：
# 加平台 = 写 app/platforms/<key>/ 包并在 spec.routers 声明，本文件不再逐个改
for _p in platform_registry.all_platforms():
    platform_registry.mount_routers(app, _p)
app.include_router(checkin_router.router)
app.include_router(quota_router.router)
app.include_router(backup_router.router)
app.include_router(sync_router.router)
app.include_router(update_router.router)
app.include_router(apikey_router.router)
app.include_router(entry_router.router)
app.include_router(usage_router.router)
app.include_router(proxy_router.router)
app.include_router(proxy_router.root_router)


@app.middleware("http")
async def _normalize_double_v1(request: Request, call_next):
    # 兼容客户端把含 /v1 的 Base URL 再拼一次 /v1/... 的情况
    path = request.scope.get("path", "")
    if path.startswith("/v1/v1/"):
        normalized = path[3:]
        request.scope["path"] = normalized
        request.scope["raw_path"] = normalized.encode("ascii")
    return await call_next(request)


@app.middleware("http")
async def _enforce_https(request: Request, call_next):
    """可选的全站 HTTPS 强制：明文跳转 + HSTS 头。

    仅当配置开启时生效（``HTTPS_REDIRECT=1`` / ``HSTS_ENABLED=1``），默认关闭
    以兼容本机/局域网明文部署。TLS 通常在反代终止，这里识别
    ``X-Forwarded-Proto`` 判断浏览器侧的真实协议。
    """
    if config.HTTPS_REDIRECT and not auth.request_is_https(request):
        return RedirectResponse(str(request.url.replace(scheme="https")),
                                status_code=308)
    response = await call_next(request)
    if config.HSTS_ENABLED and auth.request_is_https(request):
        response.headers["Strict-Transport-Security"] = \
            "max-age=31536000; includeSubDomains"
    return response


@app.exception_handler(auth.RedirException)
async def _redir_handler(request: Request, exc: auth.RedirException):
    return RedirectResponse("/login", status_code=302)


@app.get("/")
async def index():
    return RedirectResponse("/dashboard", status_code=302)


@app.get("/dashboard")
async def dashboard(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


@app.get("/logs-view")
async def logs_view(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


@app.get("/usage-view")
async def usage_view(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


@app.get("/proxy-view")
async def proxy_view(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


@app.get("/entries-view")
async def entries_view(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


@app.get("/v1/health")
async def proxy_health():
    return {"ok": True}


@app.get("/plugins-view")
async def plugins_view(request: Request, user=Depends(auth.current_user)):
    if user is None:
        return spa.redirect("/login")
    if not user["is_admin"]:
        return spa.redirect("/dashboard")
    return spa.render_index(user)


@app.get("/settings-view")
async def settings_view(request: Request, user=Depends(auth.require_user)):
    return spa.render_index(user)


def _read_req_password(path: Path) -> str:
    """尽量容忍不同编码读取 req 文件内容（记事本可能保存为 GBK/带 BOM 的 UTF-8）。"""
    for enc in ("utf-8-sig", "gbk"):
        try:
            return path.read_text(encoding=enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return path.read_text(encoding="utf-8", errors="replace").strip()


def apply_password_reset_request() -> None:
    """启动时检查 data/need-reset-pwd.req：存在则用其中的明文密码重置管理员密码。

    文件内容即新密码（自动去首尾空白）。重置成功后会删除该文件；
    失败则保留文件并在控制台打印原因，方便用户修改后重启重试。
    """
    req = config.DATA_DIR / "need-reset-pwd.req"
    if not req.is_file():
        return
    pwd = _read_req_password(req)
    if not pwd:
        print("[密码重置] 检测到 data/need-reset-pwd.req，但内容为空。"
              "请在该文件中直接写入新密码后保存并重启服务。")
        return
    if len(pwd) < 6:
        print("[密码重置] 检测到 data/need-reset-pwd.req，但密码长度不足 6 位。")
        return
    username = db.reset_first_admin_password(hash_password(pwd))
    if username is None:
        print("[密码重置] 系统中没有管理员账号，无法重置；请通过 /setup 初始化。")
        return
    req.unlink(missing_ok=True)
    print(f"[密码重置] 已用 data/need-reset-pwd.req 中的密码重置管理员账号「{username}」的密码，文件已删除。")


def _encrypt_secrets_at_rest() -> None:
    """启动期把存量明文凭据转成密文：数据库账号、反代 API Key、Magpie 运行时的凭据缓存文件。

    幂等：已加密的不动。密钥在这里先落实（首次启动生成 ``DATA_DIR/secret.key``），
    密钥不可用就直接失败——带着坏密钥继续跑，只会把「解不开」写成「没有凭据」。
    """
    from .core import secrets as secret_store
    from . import plugin_paths

    secret_store.master_key()
    changed = db.migrate_credentials()
    if changed:
        print(f"[凭据加密] 已加密 {changed} 条账号凭据")
    changed_keys = db.migrate_api_keys()
    if changed_keys:
        print(f"[凭据加密] 已加密 {changed_keys} 个反代 API Key")
    for path in (plugin_paths.magpie_auth_path(),):
        if secret_store.migrate_json_file(path):
            print(f"[凭据加密] 已加密 {path.name}（{path.parent.name}）")


@app.on_event("startup")
async def on_startup():
    db.init_db()
    _encrypt_secrets_at_rest()
    # 面板更新：启动时收敛上次更新状态（版本已变=更新成功）
    try:
        updater.on_boot()
    except Exception as exc:  # noqa: BLE001 - 更新状态判断失败不能阻止服务启动
        print(f"[更新] 启动状态检查失败：{exc}")
    from .platforms import installed as platform_installed
    platform_installed.ensure_baseline()
    # 已启用的 Magpie 插件 → 平台启用清单
    # （升级/首次接入时补齐 magpie-* key）
    from .plugin_market import service as plugin_market_service
    plugin_market_service.reconcile_plugin_platforms()
    problems = platform_registry.validate()
    if problems:
        raise RuntimeError("平台注册表自检失败: " + "; ".join(problems))
    db.purge_expired_sessions()
    apply_password_reset_request()
    ensure_callback_server()   # Trae OAuth 本地回调（127.0.0.1:18080）
    # 有已启用的 Magpie 插件才拉起 sidecar；后台线程启动，不阻塞应用就绪
    magpie_runtime.ensure_started_if_installed()
    start_scheduler()
    # 启动后自动刷新一次额度（按用户各自补齐缺失/过期快照），无需手动触发
    for u in db.list_users():
        try:
            quota_service.ensure_auto_refresh(u["id"])
        except Exception:
            pass


@app.on_event("shutdown")
async def on_shutdown():
    magpie_runtime.stop()
