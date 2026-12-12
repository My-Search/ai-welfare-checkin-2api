"""平台清单元数据：前端通用渲染的唯一数据源（manifest）。

``GET /api/platforms/meta`` 返回固定平台 + （无）自定义提供商的渲染契约：
标签/排序/logo/鉴权流描述/粘贴字段/凭证展示方式/特例标志。前端启动时拉取
一次，不再硬编码任何平台清单。
"""
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import db
from .. import platforms as platform_registry
from ..core import auth
from ..core.auth import require_user
from ..services import providers

router = APIRouter(prefix="/api/platforms", dependencies=[Depends(require_user)])


def _activate(request: Request, key: str) -> None:
    """启用平台并把它自有路由挂到运行中的 app（装完即用，无需重启）。"""
    from .. import platforms as registry

    registry.install(key)
    p = registry.available(key)
    if p is not None:
        registry.mount_routers(request.app, p)


@router.get("/center")
async def plugin_center(user=Depends(require_user)):
    """插件中心：全部可用平台包 + 安装状态 + 账号占用（卸载守卫用）。"""
    from .. import platforms as registry
    from ..platforms import installed as installed_store

    chosen = set(installed_store.load_installed() or [])
    items = []
    for p in registry.available_platforms():
        count = sum(1 for a in db.list_accounts(user["id"])
                    if a.get("platform") == p.key)
        items.append({
            "key": p.key,
            "label": p.label,
            "logo": p.spec.logo,
            "glyph": p.spec.glyph,
            "installed": p.key in chosen,
            "hasCheckin": p.spec.has_checkin,
            "accounts": count,
            "authType": (p.spec.auth.type if p.spec.auth else "paste-only"),
            "external": p.external,
            # 第三方插件市场映射出来的平台：安装/启停/卸载只能在插件市场做，
            # 插件中心在这里只读展示（否则会与市场登记表打架）。
            "managed": str((p.spec.extra or {}).get("pluginRuntime") or ""),
            "pluginId": str((p.spec.extra or {}).get("pluginId") or ""),
        })
    return {"plugins": items}


@router.post("/center/install-zip")
async def install_plugin_zip(request: Request, zip_file: UploadFile = File(...),
                             user=Depends(auth.require_admin)):
    """上传压缩包安装外部平台插件（单插件目录含 spec.py）。"""
    from ..platforms import ext_install

    data = await zip_file.read()
    try:
        p = ext_install.install_from_zip(data)
    except ext_install.PluginInstallError as e:
        raise HTTPException(400, str(e))
    _activate(request, p.key)
    return {"ok": True, "key": p.key, "external": True}


@router.post("/center/install-github")
async def install_plugin_github(request: Request, body: dict | None = None,
                                user=Depends(auth.require_admin)):
    """从 GitHub 仓库（主页 / tree 子目录）或 zip 直链安装外部插件。"""
    from ..platforms import ext_install

    url = str((body or {}).get("url") or "")
    try:
        p = await run_in_threadpool(ext_install.install_from_github, url)
    except ext_install.PluginInstallError as e:
        raise HTTPException(400, str(e))
    _activate(request, p.key)
    return {"ok": True, "key": p.key, "external": True}


@router.post("/center/{key}/install")
async def install_plugin(key: str, request: Request,
                         user=Depends(auth.require_admin)):
    from .. import platforms as registry

    if registry.available(key) is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    p = registry.available(key)
    if (p.spec.extra or {}).get("pluginRuntime"):
        raise HTTPException(400, "该平台由插件市场管理，请在「插件市场」里安装/启用")
    _activate(request, key)
    return {"ok": True, "installed": registry.keys()}


@router.post("/center/{key}/uninstall")
async def uninstall_plugin(key: str, request: Request, body: dict | None = None,
                           user=Depends(auth.require_admin)):
    """卸载平台插件。

    平台下仍有账号时默认 409 拒绝；``force: true`` 由管理员确认后**级联删除**
    全部用户的该平台数据（账号 + 签到日志 + 分组）再卸载——删除不可恢复。
    外部插件（DATA_DIR/plugins）额外删除其插件目录与文件。
    """
    from .. import platforms as registry

    p = registry.available(key)
    if p is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    if (p.spec.extra or {}).get("pluginRuntime"):
        raise HTTPException(400, "该平台由插件市场管理，请在「插件市场」里停用/卸载")
    if registry.get(key) is None:
        return {"ok": True, "installed": registry.keys()}
    count = sum(1 for a in db.list_accounts(user["id"])
                if a.get("platform") == key)
    if count and not (body or {}).get("force"):
        raise HTTPException(409, f"该平台下仍有 {count} 个账号，请先删除账号再卸载")
    if count:
        db.delete_platform_data(key)
    external = p.external
    registry.uninstall(key)
    if external:
        from ..platforms import ext_install

        ext_install.remove_external(key)
    # 平台没了：摘掉所有用户聚合路由里指向它的成员。
    from ..services.proxy import entry_sync

    entry_sync.platform_removed([key])
    return {"ok": True, "installed": registry.keys()}


@router.get("/meta")
async def platforms_meta(user=Depends(require_user)):
    """固定平台（注册表）+ 当前用户的自定义提供商（custom:<id>）渲染契约。

    custom 平台的 auth.type 为 ``paste-only``（粘贴 Key，check-key 测活），
    其余字段与固定平台同构，前端一套代码渲染两种来源。
    """
    items = platform_registry.meta()
    # opencode-zen 等无账号平台不进添加入口，但树/目录仍需其 label —— 保留全部
    for p in providers.list_providers(user["id"]):
        items.append({
            "key": p["platform"],
            "label": p["name"],
            "namePrefix": p["name"],
            "aliases": [],
            "order": 5,
            "addable": True,
            "hasCheckin": False,
            "renewable": False,
            "tokenField": "apiKey",
            "credentialDisplay": "api_key",
            "channels": ["solo"],
            "quota": None,
            "auth": {"type": "paste-only"},
            "paste": {
                "tip": "直接粘贴该提供商的 API Key（Bearer 鉴权），保存时会先请求 "
                       "<code>{baseUrl}/models</code> 校验连通性。"
                       "<br>支持裸 Key、逐行 <code>apiKey=值</code>，或整段 JSON。",
                "placeholder": "sk-...（API Key）或 apiKey=...",
                "tokenField": "apiKey",
            },
            "extra": {"customProvider": True, "providerId": p["id"]},
        })
    return {"platforms": items}
