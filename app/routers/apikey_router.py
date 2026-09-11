"""反代管理接口：API Key 管理、账号池状态、调用日志（需登录）。"""
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..core.auth import require_user
from ..services.proxy import catalog, pool

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


def _key_view(k: dict) -> dict:
    return {
        "id": k["id"],
        "name": k["name"],
        "key": k["key"],
        "enabled": bool(k["enabled"]),
        "created_at": k["created_at"],
        "last_used_at": k["last_used_at"],
        "request_count": k["request_count"],
    }


# ---------------------------------------------------------------------------
# API Key
# ---------------------------------------------------------------------------
@router.get("/apikeys")
async def list_keys(user=Depends(require_user)):
    return {"keys": [_key_view(k) for k in db.list_api_keys()]}


@router.post("/apikeys")
async def create_key(body: dict, user=Depends(require_user)):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "名称过长")
    key = "sk-" + secrets.token_urlsafe(32)
    kid = db.create_api_key(name, key)
    return {"key": _key_view(db.get_api_key(kid))}


@router.patch("/apikeys/{kid}")
async def update_key(kid: str, body: dict, user=Depends(require_user)):
    if not db.get_api_key(kid):
        raise HTTPException(404, "Key 不存在")
    name = None
    enabled = None
    if "name" in body:
        name = str(body["name"]).strip()
        if not name:
            raise HTTPException(400, "名称不能为空")
    if "enabled" in body:
        enabled = 1 if body["enabled"] else 0
    db.update_api_key(kid, name, enabled)
    return {"key": _key_view(db.get_api_key(kid))}


@router.delete("/apikeys/{kid}")
async def delete_key(kid: str, user=Depends(require_user)):
    db.delete_api_key(kid)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 账号池状态 / 日志
# ---------------------------------------------------------------------------
@router.get("/proxy/status")
async def proxy_status(refresh_models: bool = Query(False), user=Depends(require_user)):
    accounts = pool.status()
    if refresh_models:
        # 主动刷新两个平台的动态模型；同步网络 IO 放线程池
        await run_in_threadpool(catalog.refresh_all)
    return {
        "accounts": accounts,
        "healthy": sum(1 for a in accounts if a["healthy"]),
        "total": len(accounts),
        "models": catalog.openai_model_list(),
        "catalog": catalog.catalog_snapshot(),
    }


@router.get("/proxy/logs")
async def proxy_logs(limit: int = Query(100, ge=1, le=500),
                     page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=200),
                     user=Depends(require_user)):
    total = db.count_proxy_logs()
    logs = db.list_proxy_logs_page(page, page_size)
    return {"logs": logs, "total": total, "page": page, "page_size": page_size}


@router.delete("/proxy/logs")
async def clear_proxy_logs(user=Depends(require_user)):
    db.clear_proxy_logs()
    return {"ok": True}
