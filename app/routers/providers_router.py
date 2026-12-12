"""自定义提供商 CRUD：每个提供商是树上的一个动态平台根（custom:<id>）。

删除为**级联删除**（分组 + 账号 + 签到日志），前端须先向用户确认。
"""
from fastapi import APIRouter, Depends, HTTPException

from ..core.auth import require_user
from ..services import providers
from ..services.proxy import entry_sync

router = APIRouter(prefix="/api/providers", dependencies=[Depends(require_user)])


@router.get("")
async def list_providers(user=Depends(require_user)):
    return {"providers": providers.list_providers(user["id"])}


@router.post("")
async def create_provider(body: dict, user=Depends(require_user)):
    from fastapi.concurrency import run_in_threadpool

    try:
        provider = providers.create_provider(
            user["id"],
            name=str(body.get("name") or ""),
            base_url=str(body.get("baseUrl") or ""),
            slug=str(body.get("slug") or ""),
            static_models=body.get("staticModels"),
        )
        # 顺带批量添加初始账号（每行一个 API Key）：可选并发测活后落库。
        # 测活是同步网络 IO，放线程池避免阻塞事件循环。
        accounts = {"created": 0, "failed": []}
        keys = providers.parse_initial_keys(body.get("initialKeys"))
        if keys:
            accounts = await run_in_threadpool(
                providers.create_initial_accounts,
                user["id"], provider, keys, bool(body.get("checkKeys", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    # 新平台加入：后台同步命中该平台的规则方式入口（新 provider 可能带初始 Key）。
    entry_sync.platform_joined(user["id"], provider["platform"])
    return {"provider": provider, "accounts": accounts, "ok": True}


@router.patch("/{pid}")
async def update_provider(pid: str, body: dict, user=Depends(require_user)):
    kwargs = {}
    for key in ("name", "baseUrl", "slug"):
        if key in body:
            kwargs[{"baseUrl": "base_url"}.get(key, key)] = body.get(key)
    if "staticModels" in body:
        kwargs["static_models"] = body.get("staticModels")
    try:
        provider = providers.update_provider(user["id"], pid, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not provider:
        raise HTTPException(404, "提供商不存在")
    if "static_models" in kwargs or "base_url" in kwargs:
        # 模型清单来源变化 = 可同步清单变化：后台按规则对齐一次。
        entry_sync.platform_joined(user["id"], provider["platform"])
    return {"provider": provider, "ok": True}


@router.delete("/{pid}")
async def delete_provider(pid: str, user=Depends(require_user)):
    deleted = providers.delete_provider(user["id"], pid)
    if not deleted:
        raise HTTPException(404, "提供商不存在")
    return {"ok": True, "deleted_accounts": True}


@router.get("/{pid}/icon")
async def provider_icon(pid: str, user=Depends(require_user)):
    """提供商标图（自动抓取的 favicon 缓存）；无缓存时限频触发后台补抓。"""
    from fastapi.responses import FileResponse

    if not providers.db.get_custom_provider(pid, user["id"]):
        raise HTTPException(404, "提供商不存在")
    path = providers.icon_path(pid)
    if not path:
        providers.lazy_fetch_if_stale(pid, user["id"])
        raise HTTPException(404, "图标尚未就绪")
    return FileResponse(
        path, media_type=providers.icon_content_type(pid),
        headers={"Cache-Control": "public, max-age=300"})


@router.post("/{pid}/refresh-icon")
async def refresh_icon(pid: str, user=Depends(require_user)):
    """强制重抓图标（编辑弹窗「重新获取」按钮）。"""
    from fastapi.concurrency import run_in_threadpool

    if not providers.db.get_custom_provider(pid, user["id"]):
        raise HTTPException(404, "提供商不存在")
    ok = await run_in_threadpool(providers.fetch_icon_sync, pid, user["id"])
    return {"ok": ok, "has_icon": bool(providers.icon_path(pid))}


@router.post("/{pid}/check-key")
async def check_key(pid: str, body: dict, user=Depends(require_user)):
    """用某 API Key 实际请求一次 ``{base}/models``，验证连通性。

    添加账号前的前置测活（前端「添加账号」对 custom 平台调用）；
    独立于账号存在，便于在入库前给出明确报错。
    """
    provider = providers.get_provider(user["id"], pid)
    if not provider:
        raise HTTPException(404, "提供商不存在")
    api_key = str((body or {}).get("apiKey") or "").strip()
    if not api_key:
        raise HTTPException(400, "缺少 API Key")
    from fastapi.concurrency import run_in_threadpool
    from ..platforms.base import PlatformError
    from ..clients.custom_provider import CustomProviderClient

    client = CustomProviderClient({"apiKey": api_key,
                                   "baseUrl": provider["baseUrl"]})
    try:
        models = await run_in_threadpool(client.fetch_models)
    except PlatformError as e:
        return {"ok": False, "error": str(e), "models": []}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "models": []}
    return {"ok": True, "models": [m["id"] for m in models], "error": ""}
