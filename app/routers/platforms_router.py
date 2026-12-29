"""平台清单元数据与插件中心 API。

``GET /api/platforms/meta`` 返回已安装固定平台 + 当前用户的自定义提供商渲染
契约：标签/排序/logo/鉴权流描述/粘贴字段/凭证展示方式/特例标志。前端启动时
拉取一次，不再硬编码任何平台清单。

``/api/platforms/center`` 提供原生平台插件（本仓库平台包与外部 Python 插件）
的清单、本地 zip / GitHub 安装与卸载。
"""
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import db
from .. import platforms as platform_registry
from ..core import auth
from ..core.auth import require_user
from ..services import providers

router = APIRouter(prefix="/api/platforms", dependencies=[Depends(require_user)])


async def _install_key(key: str, request: Request, user: dict) -> dict:
    """启用平台并完成统一收尾（挂自有路由 + 同步聚合路由入口）。"""
    from ..plugin_market import service
    from ..plugin_market.errors import MarketError

    try:
        return await run_in_threadpool(
            service.install_native_key, key, user["id"], request.app)
    except MarketError as exc:
        raise HTTPException(400, str(exc)) from exc


def _own_account_counts(user_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for a in db.list_accounts(user_id):
        counts[a["platform"]] = counts.get(a["platform"], 0) + 1
    return counts


@router.get("/center")
async def plugin_center(user=Depends(require_user)):
    """插件中心：全部可用平台包 + 安装状态 + 账号占用（卸载守卫用）。

    卸载守卫数的是**全部用户**的账号：管理员看到的占用数也按全部用户合计，
    才和守卫拒绝时说的数字对得上；普通用户只读展示，仍只看自己名下的。
    """
    from ..platforms import installed as installed_store
    from ..plugin_market import service

    chosen = set(installed_store.load_installed() or [])
    counts = (await run_in_threadpool(service.account_counts)
              if user["is_admin"] else _own_account_counts(user["id"]))
    items = []
    for p in platform_registry.available_platforms():
        items.append({
            "key": p.key,
            "label": p.label,
            "logo": p.spec.logo,
            "glyph": p.spec.glyph,
            "installed": p.key in chosen,
            "hasCheckin": p.spec.has_checkin,
            "accounts": counts.get(p.key, 0),
            "authType": (p.spec.auth.type if p.spec.auth else "paste-only"),
            "external": p.external,
        })
    return {"plugins": items}


@router.post("/center/install-zip")
async def install_plugin_zip(request: Request, zip_file: UploadFile = File(...),
                             user=Depends(auth.require_admin)):
    """上传压缩包安装外部平台插件（单插件目录含 spec.py）。"""
    from ..platforms import ext_install, installed as installed_store

    data = await zip_file.read()
    try:
        p = await run_in_threadpool(
            ext_install.install_from_zip, data,
            source={"kind": "zip", "filename": zip_file.filename or ""})
    except ext_install.PluginInstallError as e:
        raise HTTPException(400, str(e))
    was_installed = p.key in set(installed_store.load_installed() or [])
    try:
        result = await _install_key(p.key, request, user)
        return {"ok": True, "key": p.key, "external": True,
                "installed": result.get("installed", True)}
    except Exception:
        # 首次安装启用失败时回收刚落盘的目录；升级已有插件失败时不动它，
        # 避免把原有可用插件目录一并删掉。
        if not was_installed:
            try:
                ext_install.remove_external(p.key)
            except Exception:
                pass
        raise


@router.post("/center/install-github")
async def install_plugin_github(request: Request, body: dict | None = None,
                                user=Depends(auth.require_admin)):
    """从 GitHub 仓库（主页 / tree 子目录）或 zip 直链安装外部插件。"""
    from ..platforms import ext_install, installed as installed_store

    url = str((body or {}).get("url") or "")
    try:
        p = await run_in_threadpool(ext_install.install_from_github, url)
    except ext_install.PluginInstallError as e:
        raise HTTPException(400, str(e))
    was_installed = p.key in set(installed_store.load_installed() or [])
    try:
        result = await _install_key(p.key, request, user)
        return {"ok": True, "key": p.key, "external": True,
                "installed": result.get("installed", True)}
    except Exception:
        if not was_installed:
            try:
                ext_install.remove_external(p.key)
            except Exception:
                pass
        raise


@router.post("/center/{key}/install")
async def install_plugin(key: str, request: Request,
                         user=Depends(auth.require_admin)):
    if platform_registry.available(key) is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    result = await _install_key(key, request, user)
    return {"ok": True, "installed": platform_registry.keys(),
            "platforms": result.get("platforms", [key])}


@router.post("/center/{key}/uninstall")
async def uninstall_plugin(key: str, body: dict | None = None,
                           user=Depends(auth.require_admin)):
    """卸载平台插件——与插件市场的卸载是同一条路径（同一套账号守卫）。

    平台下仍有账号（**全部用户**合计）时默认 409 拒绝；``force: true`` 由管理员
    确认后**级联删除**全部用户的该平台数据（账号 + 签到日志 + 分组）再卸载——
    删除不可恢复。外部插件（DATA_DIR/plugins）额外删除其插件目录与文件。
    """
    from ..plugin_market import service
    from ..plugin_market.errors import MarketError

    p = platform_registry.available(key)
    if p is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    try:
        result = await run_in_threadpool(
            service.uninstall_native, key, user["id"],
            bool((body or {}).get("force")))
    except MarketError as exc:
        raise HTTPException(409 if "账号" in str(exc) else 400, str(exc))
    return {"ok": True, "installed": result["installed"]}


@router.get("/meta")
async def platforms_meta(user=Depends(require_user)):
    """已安装固定平台（注册表）+ 当前用户的自定义提供商（custom:<id>）渲染契约。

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


_LOGO_MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}


@router.get("/logo/{key}")
async def platform_logo(key: str):
    """外部插件包自带的平台图标（内置平台仍走 /static/logos/）。"""
    p = platform_registry.available(key)
    path = p.logo_file if p else None
    if path is None:
        raise HTTPException(404, "平台图标不存在")
    data = await run_in_threadpool(path.read_bytes)
    return Response(
        content=data,
        media_type=_LOGO_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        headers={"Cache-Control": "private, max-age=300"},
    )
