"""应用版本与面板更新 API。

端点：
- GET  /api/update/status           公开：当前版本 + 更新进度（容器重启期间页面靠它轮询恢复）
- GET  /api/update/current          登录：当前版本与运行环境（容器/本机/桌面，是否支持一键更新）
- POST /api/update/check            管理员：检查 GitHub 最新 Release 与「更新了啥」变更记录
- POST /api/update/apply            管理员：启动面板一键更新（仅容器部署可用）
- POST /api/update/ack              管理员：确认更新结果，清除 done/failed 提示
- POST /api/update/desktop/download 管理员：桌面版下载最新安装包（后台线程，带进度）
- GET  /api/update/desktop/status   管理员：桌面版安装包下载状态
- POST /api/update/desktop/cancel   管理员：取消桌面版安装包下载
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ..core.auth import require_admin, require_user
from ..services import desktop_update, updater

router = APIRouter(prefix="/api/update", tags=["update"])


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("/status")
async def update_status():
    """公开状态：不要求登录，重启期间前端轮询它判断更新是否完成。"""
    return await run_in_threadpool(updater.status)


@router.get("/current")
async def update_current(user=Depends(require_user)):
    if desktop_update.is_desktop():
        return await run_in_threadpool(desktop_update.current_info)
    env = await run_in_threadpool(updater.detect_environment)
    return {"version": updater.current_version(), **env}


@router.post("/check")
async def update_check(body: dict | None = None, user=Depends(require_admin)):
    force = bool((body or {}).get("force")) if isinstance(body, dict) else False
    try:
        if desktop_update.is_desktop():
            return await run_in_threadpool(desktop_update.check_updates, force)
        return await run_in_threadpool(updater.check_updates, force)
    except updater.UpdateError as exc:
        raise _bad_request(exc) from None


@router.post("/apply")
async def update_apply(user=Depends(require_admin)):
    if desktop_update.is_desktop():
        raise HTTPException(status_code=400, detail="桌面版请使用安装包下载接口进行更新")
    try:
        return await run_in_threadpool(updater.apply_update)
    except updater.UpdateError as exc:
        raise _bad_request(exc) from None


@router.post("/ack")
async def update_ack(user=Depends(require_admin)):
    ok = await run_in_threadpool(updater.ack)
    if not ok:
        raise HTTPException(status_code=409, detail="更新进行中，暂时无法确认")
    return {"ok": True}


@router.post("/desktop/download")
async def desktop_download(user=Depends(require_admin)):
    if not desktop_update.is_desktop():
        raise HTTPException(status_code=400, detail="当前不是桌面版运行环境")
    try:
        return await run_in_threadpool(desktop_update.start_download)
    except updater.UpdateError as exc:
        raise _bad_request(exc) from None


@router.get("/desktop/status")
async def desktop_status(user=Depends(require_admin)):
    return await run_in_threadpool(desktop_update.status)


@router.post("/desktop/cancel")
async def desktop_cancel(user=Depends(require_admin)):
    return await run_in_threadpool(desktop_update.cancel_download)
