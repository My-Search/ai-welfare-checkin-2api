"""OfficeAce 免费体验套餐的查询与显式开通入口。

只读预览与开通分开；开通必须由前端携带 ``confirm_agreements=true``，
后端仍会复核零价、身份、订单与不续费状态。
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from ...core.auth import require_user
from ..base import PlatformError
from . import activation
from .client import ControlError

router = APIRouter(prefix="/api/officeace",
                   dependencies=[Depends(require_user)])


def _account(aid: str, user) -> dict:
    account = db.get_account(aid, user["id"])
    if not account or account["platform"] != "officeace":
        raise HTTPException(404, "OfficeAce 账号不存在")
    return account


def _prepare(account: dict, aid: str) -> dict:
    from ...services import checkin_service
    return activation.preview(checkin_service.make_client(account), aid)


def _activate(account: dict, aid: str, consent: bool) -> dict:
    from ...services import checkin_service
    return activation.ensure(checkin_service.make_client(account), aid, consent)


@router.get("/accounts/{aid}/subscription")
async def officeace_subscription(aid: str, user=Depends(require_user)):
    account = _account(aid, user)
    try:
        return await run_in_threadpool(_prepare, account, aid)
    except (PlatformError, ControlError) as error:
        raise HTTPException(502, str(error)) from error


@router.post("/accounts/{aid}/subscription")
async def officeace_subscribe(aid: str, body: dict | None = None,
                              user=Depends(require_user)):
    account = _account(aid, user)
    consent = bool((body or {}).get("confirm_agreements"))
    try:
        return await run_in_threadpool(
            _activate, account, aid, consent)
    except (PlatformError, ControlError) as error:
        raise HTTPException(409 if consent else 400, str(error)) from error