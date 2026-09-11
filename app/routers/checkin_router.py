"""签到触发 + 日志查询 + 设置接口。"""
from fastapi import APIRouter, Depends, HTTPException

from .. import config, db
from ..core.auth import require_user
from ..services import checkin_service, scheduler

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


@router.post("/checkin/run")
async def run_checkin(body: dict | None = None, user=Depends(require_user)):
    body = body or {}
    account_ids = body.get("account_ids")
    if account_ids is not None and not isinstance(account_ids, list):
        raise HTTPException(400, "account_ids 应为列表")
    try:
        results = checkin_service.run_checkin_all(account_ids)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"results": results}


@router.post("/checkin/run/{account_id}")
async def run_checkin_one(account_id: str, user=Depends(require_user)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    if not a["enabled"]:
        raise HTTPException(400, "账号已停用")
    if checkin_service.account_checking(account_id):
        raise HTTPException(409, "该账号签到正在执行中")
    # 单账号后台执行，前端轮询账号状态
    checkin_service.run_account_async(account_id)
    return {"ok": True}


@router.get("/accounts/{account_id}/status")
async def account_status(account_id: str, user=Depends(require_user)):
    """前端轮询：签到是否仍在执行 + 最近一次结果。"""
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(404, "账号不存在")
    st = str(a["last_status"] or "")
    ok = any(k in st for k in ("成功", "已签到", "已领取"))
    return {
        "checking": checkin_service.account_checking(account_id),
        "last_status": a["last_status"],
        "last_credits": a["last_credits"],
        "last_checkin_at": a["last_checkin_at"],
        "ok": ok,
    }


@router.get("/logs")
async def get_logs(limit: int = 200, account_id: str | None = None,
                   platform: str | None = None, user=Depends(require_user)):
    limit = max(1, min(limit, 1000))
    return {"logs": db.list_logs(limit, account_id, platform)}


@router.delete("/logs")
async def clear_logs(user=Depends(require_user)):
    db.clear_logs()
    return {"ok": True}


@router.get("/settings")
async def get_settings(user=Depends(require_user)):
    return {
        "schedule": db.meta_get("checkin_schedule", config.CHECKIN_SCHEDULE),
        "tz": config.TZ_NAME,
        "has_accounts": len(db.list_accounts()) > 0,
    }


@router.post("/settings")
async def save_settings(body: dict, user=Depends(require_user)):
    if "schedule" in body:
        expr = str(body["schedule"]).strip()
        err = scheduler.validate_cron(expr)
        if err:
            raise HTTPException(400, err)
        db.meta_set("checkin_schedule", expr)
    return {"ok": True}
