"""反代管理接口：API Key 管理、模型目录、调用日志（需登录，按用户隔离）。"""
import re
import secrets
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..core.auth import require_user
from ..services.proxy import catalog, pool

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])

# 自定义 Key：sk- 前缀 + 8~64 位 URL 安全字符（反代按值全局反查，故必须唯一）
CUSTOM_KEY_RE = re.compile(r"^sk-[A-Za-z0-9_-]{8,64}$")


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
    return {"keys": [_key_view(k) for k in db.list_api_keys(user["id"])]}


@router.post("/apikeys")
async def create_key(body: dict, user=Depends(require_user)):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "名称过长")
    custom = str(body.get("key") or "").strip()
    if custom:
        if not CUSTOM_KEY_RE.match(custom):
            raise HTTPException(400, "自定义 Key 需以 sk- 开头，后缀为 8~64 位字母、数字、_ 或 -")
        if db.find_api_key_by_value(custom):
            raise HTTPException(409, "该 Key 已存在，请更换")
        key = custom
    else:
        key = "sk-" + secrets.token_urlsafe(32)
    try:
        kid = db.create_api_key(user["id"], name, key)
    except sqlite3.IntegrityError:
        # 唯一索引兜底：并发创建同一 Key 时可能晚于上面的查重命中
        raise HTTPException(409, "该 Key 已存在，请更换")
    return {"key": _key_view(db.get_api_key(kid, user["id"]))}


@router.patch("/apikeys/{kid}")
async def update_key(kid: str, body: dict, user=Depends(require_user)):
    if not db.get_api_key(kid, user["id"]):
        raise HTTPException(404, "Key 不存在")
    name = None
    enabled = None
    if "name" in body:
        name = str(body["name"]).strip()
        if not name:
            raise HTTPException(400, "名称不能为空")
    if "enabled" in body:
        enabled = 1 if body["enabled"] else 0
    db.update_api_key(kid, user["id"], name, enabled)
    return {"key": _key_view(db.get_api_key(kid, user["id"]))}


@router.delete("/apikeys/{kid}")
async def delete_key(kid: str, user=Depends(require_user)):
    if not db.get_api_key(kid, user["id"]):
        raise HTTPException(404, "Key 不存在")
    db.delete_api_key(kid, user["id"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# 模型目录 / 日志
# ---------------------------------------------------------------------------
@router.get("/proxy/status")
async def proxy_status(refresh_models: bool = Query(False),
                       platform: str | None = Query(None),
                       user=Depends(require_user)):
    uid = user["id"]
    accounts = pool.status(uid)
    if refresh_models:
        # 主动刷新动态模型；同步网络 IO 放线程池。带 platform 时只刷新该平台，
        # 添加账号完成后精准刷新对应模型列表，避免全平台拉取拖慢响应。
        if platform:
            if platform not in catalog.user_platforms(uid):
                raise HTTPException(400, f"不支持的平台: {platform}")
            await run_in_threadpool(catalog.refresh_platforms, uid, [platform])
        else:
            await run_in_threadpool(catalog.refresh_all, uid)
    # 模型目录/清单会触发动态拉取（同步网络 IO）：一律放线程池，
    # 否则打开反代页时事件循环被占住，整个服务的请求一起卡住。
    models, snapshot = await run_in_threadpool(
        lambda: (catalog.openai_model_list(uid), catalog.catalog_snapshot(uid)))
    return {
        "accounts": accounts,
        "healthy": sum(1 for a in accounts if a["healthy"]),
        "total": len(accounts),
        "models": models,
        "catalog": snapshot,
    }


@router.post("/proxy/reset/{aid}")
async def proxy_reset_account(aid: str, user=Depends(require_user)):
    """手动恢复账号反代状态：清除冷却期与登录失效标记（重新调度立即生效）。

    登录失效的账号应在重新授权后调用；若凭证确实已过期，恢复后
    下次上游 401 会再次禁用。

    无账号平台的虚拟账号（``virtual:*``，如 opencode-zen）不在 accounts 表里、
    冷却状态全站共享：放行其 id，否则文档承诺的 429 兜底恢复入口会 404。
    """
    is_virtual = any(v["id"] == aid for v in pool.VIRTUAL_ACCOUNTS.values())
    if not is_virtual and not db.get_account(aid, user["id"]):
        raise HTTPException(404, "账号不存在")
    changed = pool.reset(aid)
    return {"ok": True, "changed": changed}


@router.get("/proxy/logs")
async def proxy_logs(limit: int = Query(100, ge=1, le=500),
                     page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=200),
                     user=Depends(require_user)):
    uid = user["id"]
    total = db.count_proxy_logs(uid)
    logs = db.list_proxy_logs_page(uid, page, page_size)
    return {"logs": logs, "total": total, "page": page, "page_size": page_size}


@router.delete("/proxy/logs")
async def clear_proxy_logs(user=Depends(require_user)):
    db.clear_proxy_logs(user["id"])
    return {"ok": True}
