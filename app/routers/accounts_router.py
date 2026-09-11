"""账号落库：OAuth 流程完成后由前端调用保存。"""
from fastapi import APIRouter, Depends, HTTPException

from .. import db
from ..core.auth import require_user

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])

PLATFORMS = ("workbuddy", "trae")


@router.post("/accounts")
async def create_account(body: dict, user=Depends(require_user)):
    platform = body.get("platform")
    if platform not in PLATFORMS:
        raise HTTPException(400, f"不支持的平台: {platform}")
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "账号名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "账号名称过长")
    credentials = body.get("credentials") or {}
    if not credentials.get("accessToken"):
        raise HTTPException(400, "凭证缺少 accessToken")

    uid = str(body.get("uid") or credentials.get("uid")
              or credentials.get("userId") or credentials.get("screenName") or "")

    # 同一平台下已存在相同用户 ID 则拒绝，避免 OAuth 重复添加（手动回调/重复提交场景）
    if uid and uid.strip().lower() not in ("workbuddy", "trae") and len(uid.strip()) >= 4:
        existed = db.find_account_by_uid(platform, uid.strip())
        if existed:
            raise HTTPException(
                409, f"该平台下已存在相同账号「{existed['name'] or uid}」，未重复添加")

    group_id = body.get("group_id")
    if group_id in (None, "", f"root:{platform}"):
        group_id = f"root:{platform}"
    elif str(group_id).startswith("root:"):
        raise HTTPException(400, "账号不能跨平台存放")
    else:
        g = db.get_group(group_id)
        if not g:
            raise HTTPException(404, "目标分组不存在")
        if g["platform"] != platform:
            raise HTTPException(400, "账号不能跨平台存放")

    aid = db.create_account(platform, name, uid, credentials, group_id)

    # 添加成功后立即触发一次首次签到（后台执行，失败不影响账号保存）
    from ..services import checkin_service
    checkin_service.run_account_async(aid)

    return {"id": aid, "ok": True}
