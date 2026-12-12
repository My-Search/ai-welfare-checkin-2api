"""OfficeAce 免费体验套餐的查询与显式开通入口。

只读预览与开通分开；开通必须由前端携带 ``confirm_agreements=true``，
后端仍会复核零价、身份、订单与不续费状态。

WASM 果办账号复用内置 OfficeAce 的控制面客户端：插件的
``subscription.ensure`` 会先签署云端新增的 OfficeAce 隐私声明，而当前
网关的 ``POST /v1/agreement`` 对这些声明返回 ``AgentArts.00000126``；
官方 Agent2API 走的是已生效的 ``officeclaw`` 声明并直接下单。这里沿用
同一条已验证路径，避免把「签署失败」误报成套餐开通失败。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import db
from ...core.auth import require_user
from ..base import PlatformError
from . import activation
from .client import ControlError, OfficeAceClient

router = APIRouter(prefix="/api/officeace",
                   dependencies=[Depends(require_user)])


def _account(aid: str, user) -> dict:
    account = db.get_account(aid, user["id"])
    if not account or account["platform"] not in ("officeace", "wasm-officeace"):
        raise HTTPException(404, "OfficeAce 账号不存在")
    return account


def _is_wasm(account: dict) -> bool:
    return account["platform"] == "wasm-officeace"


def _wasm_client(account: dict) -> OfficeAceClient:
    """把 WASM 账号的控制面凭据包装成内置客户端，续期结果写回 wasmSecret。"""
    try:
        wrapper = json.loads(account.get("credentials") or "{}")
    except (TypeError, ValueError):
        wrapper = {}
    secret = wrapper.get("wasmSecret") if isinstance(wrapper, dict) else None
    if not isinstance(secret, dict) or not secret:
        raise PlatformError("WASM 果办账号缺少控制面凭据，请重新登录或导入")

    expected = account.get("credentials") or ""

    def on_change(updated: dict) -> None:
        nonlocal expected
        wrapper["wasmSecret"] = updated
        written = db.update_account_credentials_if_current(
            account["id"], account["user_id"], wrapper, expected)
        if written is not None:
            expected = written

    client = OfficeAceClient(dict(secret), on_change)
    client.account_id = account["id"]
    return client


def _native_call(account: dict, aid: str, action: str, consent=False):
    client = _wasm_client(account)
    original = dict(client.cred)
    try:
        if action == "preview":
            return activation.preview(client, aid)
        return activation.ensure(client, aid, consent)
    finally:
        # 只有续期/刷新改过 secret 才回写，避免每次预览都做一次等价写。
        if client.cred != original:
            client._persist_safely()


def _prepare(account: dict, aid: str) -> dict:
    from ...services import checkin_service
    if _is_wasm(account):
        return _native_call(account, aid, "preview")
    return activation.preview(checkin_service.make_client(account), aid)


def _activate(account: dict, aid: str, consent: bool) -> dict:
    from ...services import checkin_service
    if _is_wasm(account):
        return _native_call(account, aid, "activate", consent)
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
