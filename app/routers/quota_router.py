"""额度查询与刷新接口（需登录，按用户隔离）。"""
from fastapi import APIRouter, Depends, HTTPException

from .. import db
from ..core.auth import require_user
from ..services import quota_service

router = APIRouter(prefix="/api/quota", dependencies=[Depends(require_user)])


def _account_rows(user_id: str) -> list[dict]:
    rows = []
    for a in db.list_accounts(user_id):
        view = {
            "id": a["id"],
            "name": a["name"],
            "platform": a["platform"],
            "uid": a["uid"],
            "enabled": bool(a["enabled"]),
        }
        view.update(quota_service.account_quota_view(a))
        rows.append(view)
    return rows


@router.get("")
async def get_quota(refresh: int = 0, user=Depends(require_user)):
    """返回**当前用户**全部账号的额度缓存与汇总；``?refresh=1`` 时后台触发刷新。"""
    uid = user["id"]
    if refresh:
        try:
            quota_service.refresh_all_async(user_id=uid)
        except Exception:
            pass
    else:
        # 额度自动刷新：无需手动触发（防抖限流在服务端，按用户独立计时）
        try:
            quota_service.ensure_auto_refresh(uid)
        except Exception:
            pass
    return {"accounts": _account_rows(uid), "summary": quota_service.summary(uid)}


@router.post("/refresh")
async def refresh_all(user=Depends(require_user)):
    try:
        quota_service.refresh_all_async(user_id=user["id"])
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, "started": True}


@router.post("/refresh-missing")
async def refresh_missing(user=Depends(require_user)):
    """立即补齐当前用户「从未查询过额度」的账号（导入后用）。

    导入新账号后清一色没有额度快照，走这个接口可以立刻针对性刷新，
    不受 auto_refresh 的防抖限制，避免前端"要刷好几次才齐全"。
    """
    uid = user["id"]
    accounts = [a for a in db.list_accounts(uid) if a["enabled"]]
    missing = [a["id"] for a in accounts if not quota_service.has_quota(a)]
    if not missing:
        return {"ok": True, "started": False, "count": 0}
    try:
        quota_service.refresh_all_async(missing, uid)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, "started": True, "count": len(missing)}


@router.post("/refresh/{account_id}")
async def refresh_one(account_id: str, user=Depends(require_user)):
    uid = user["id"]
    a = db.get_account(account_id, uid)
    if not a:
        raise HTTPException(404, "账号不存在")
    if quota_service.account_refreshing(account_id):
        raise HTTPException(409, "该账号额度刷新中")
    quota_service.refresh_account_async(account_id, uid)
    return {"ok": True}


@router.get("/status")
async def refresh_status(user=Depends(require_user)):
    """刷新进度：当前用户仍在校验中的账号 id 列表。"""
    refreshing = [a["id"] for a in db.list_accounts(user["id"])
                  if quota_service.account_refreshing(a["id"])]
    return {"refreshing": refreshing}
