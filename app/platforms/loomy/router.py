"""Loomy 短信验证码登录端点（AuthFlow.type=sms 的平台自有路由）。

前端契约（static/app-*.js，端点取自平台 manifest 的 ``auth.sms``）：
``POST {send}`` → ``{msgid}``；``POST {login}`` → ``{status, uid, credentials}``。
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ...core.auth import require_user
from ..base import PlatformError
from . import constants as C
from .client import LoomyClient

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.post("/loomy/sms/send")
async def loomy_sms_send(body: dict, user=Depends(require_user)):
    phone = C.normalize_phone(str(body.get("phone") or ""))
    if phone is None:
        raise HTTPException(400, "请填写 11 位中国大陆手机号")
    try:
        msgid = await run_in_threadpool(LoomyClient({}).send_sms, phone)
    except PlatformError as e:
        raise HTTPException(400, str(e))
    return {"msgid": msgid, "phone_masked": C.mask_phone(phone)}


@router.post("/loomy/sms/login")
async def loomy_sms_login(body: dict, user=Depends(require_user)):
    phone = C.normalize_phone(str(body.get("phone") or ""))
    if phone is None:
        raise HTTPException(400, "请填写 11 位中国大陆手机号")
    code = str(body.get("code") or "").strip()
    if not code.isdigit() or len(code) != 6:
        raise HTTPException(400, "请输入 6 位数字验证码")
    msgid = str(body.get("msgid") or "").strip()
    if not msgid:
        raise HTTPException(400, "验证码会话缺失，请重新发送验证码")
    try:
        credentials = await run_in_threadpool(
            LoomyClient({}).login_with_code, phone, code, msgid)
    except PlatformError as e:
        raise HTTPException(400, str(e))
    return {"status": "done", "uid": credentials.get("uid", ""),
            "phone_masked": C.mask_phone(phone), "credentials": credentials}
