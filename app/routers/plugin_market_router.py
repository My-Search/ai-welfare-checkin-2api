"""插件市场 API（仅管理员）。

所有安装/卸载动作都放线程池：压缩包解压、GitHub 下载、注册表重扫都是
同步阻塞调用，直接放在事件循环里会拖垮其它请求。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import runtime_settings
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


@router.post("/check-updates")
async def check_updates(body: dict | None = None):
    """检查插件独立发行版更新（联网请求 GitHub Releases，失败不抛 500）。"""
    force = bool((body or {}).get("force", True))
    try:
        return await run_in_threadpool(service.check_updates, force)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.get("/auto-update")
async def get_auto_update():
    """自动插件更新设置（默认开启）与最近一轮自动检查/更新结果。"""
    return runtime_settings.plugin_auto_update_snapshot()


@router.post("/auto-update")
async def save_auto_update(body: dict):
    """开启/关闭自动插件更新（存 meta 表，立即生效、无需重启）。"""
    enabled = (body or {}).get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "缺少 enabled 字段（布尔值）")
    runtime_settings.set_auto_plugin_update(enabled)
    return {"ok": True, **runtime_settings.plugin_auto_update_snapshot()}


@router.post("/update")
async def update_plugin(body: dict, request: Request,
                        user=Depends(require_admin)):
    """升级单个已安装插件到独立发行版最新版本（内置覆盖包 / 外部来源）。"""
    entry_id = str(body.get("id") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        return await run_in_threadpool(
            service.update_plugin, entry_id, user["id"], request.app)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/revert")
async def revert_plugin(body: dict, request: Request,
                        user=Depends(require_admin)):
    """移除独立更新覆盖包，还原为软件主体随附版本。"""
    entry_id = str(body.get("id") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        return await run_in_threadpool(
            service.revert_plugin, entry_id, user["id"], request.app)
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