"""插件市场 API（仅管理员）。

所有安装/卸载动作都放线程池：压缩包解压、GitHub 下载、注册表重扫都是
同步阻塞调用，直接放在事件循环里会拖垮其它请求。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from ..core.auth import require_admin
from ..plugin_market import service
from ..plugin_market.errors import MarketError

router = APIRouter(prefix="/api/plugin-market",
                    dependencies=[Depends(require_admin)])


def _market_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, (MarketError, ValueError)):
        return HTTPException(400, str(exc))
    return HTTPException(500, str(exc))


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
@router.get("/entries")
async def entries(q: str = "", source: str = "", refresh: str = ""):
    try:
        return await run_in_threadpool(
            service.catalog, refresh in ("1", "true", "yes"), q, source)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/refresh")
async def refresh():
    try:
        return await run_in_threadpool(service.catalog, True, "", "")
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/install")
async def install_plugin(body: dict, request: Request,
                         user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    version = str(body.get("version") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        result = await run_in_threadpool(
            service.install, entry_id, version, user["id"], request.app)
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/uninstall")
async def uninstall_plugin(body: dict, user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        return await run_in_threadpool(
            service.uninstall, entry_id, user["id"], bool(body.get("force")))
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/enable")
async def enable_plugin(body: dict, request: Request,
                        user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    enabled = body.get("enabled")
    if not entry_id or not isinstance(enabled, bool):
        raise HTTPException(400, "缺少插件 id / enabled")
    try:
        return await run_in_threadpool(
            service.set_enabled, entry_id, enabled, user["id"], request.app)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/cleanup-unused")
async def cleanup_unused_plugins(body: dict | None = None,
                                 user=Depends(require_admin)):
    """一键清理所有没有账号的已安装平台插件；dry_run 只返回候选清单。"""
    dry_run = bool((body or {}).get("dryRun"))
    try:
        return await run_in_threadpool(service.cleanup_unused, dry_run)
    except Exception as exc:
        raise _market_error(exc) from exc