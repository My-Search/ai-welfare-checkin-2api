"""WebDAV 数据同步 API（所有登录用户可用，只操作自己的数据）。

端点：
- GET  /api/sync/settings          读取配置（口令只回「是否已设置」，绝不回明文）
- POST /api/sync/settings          保存配置（口令留空 = 保持原值）
- POST /api/sync/test              测试连接（可用未保存的表单值）
- POST /api/sync/run               立即同步一次（删除按意图自动判定，无需确认）
- POST /api/sync/restore-snapshot  撤销上一轮含删除的同步（回滚到删除前快照）
- POST /api/sync/reset             清除本地同步配置与水位（不动远端文件）
- GET  /api/sync/status            状态摘要（供设置页轮询/展示）

安全设计见 ``services/webdav_sync`` 与 ``services/webdav_client``：
链路强制 https（本机回环除外）+ 不跟随重定向 + 同步文件端到端 AES-256-GCM
加密 + 口令用 SECRET_KEY 派生的密钥加密后落盘。因此这里**不需要**再要求
step-up 重输登录密码：同步是后台常驻行为（每 5 分钟自动跑），要求每次重输
密码等于让自动同步不可用；而单次「立即同步」最坏后果是把自己的数据同步到
自己配置的 WebDAV，不涉及跨用户。
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..core import at_rest
from ..core.auth import require_secure_transport, require_user
from ..services import webdav_client, webdav_sync

router = APIRouter(prefix="/api/sync", dependencies=[Depends(require_user)])

MIN_PASSPHRASE = 8
MAX_INTERVAL = 1440
MIN_INTERVAL = 1


def _settings_view(user_id: str) -> dict:
    """配置视图：口令只回布尔，不回明文（也不回密文）。"""
    row = db.get_sync_settings(user_id) or {}
    state = db.get_sync_state(user_id)
    meta = state.get("meta") or {}
    prev = meta.get("prev") if isinstance(meta.get("prev"), dict) else {}
    return {
        "configured": bool(row),
        "enabled": bool(row.get("enabled")),
        "url": row.get("url") or "",
        "username": row.get("username") or "",
        "has_password": bool(row.get("password_enc")),
        "has_passphrase": bool(row.get("passphrase_enc")),
        "directory": row.get("directory") or "",
        "filename": row.get("filename") or webdav_client.DEFAULT_FILENAME,
        "auth_type": row.get("auth_type") or "basic",
        "ca_bundle": row.get("ca_bundle") or "",
        "allow_plain_http": bool(row.get("allow_plain_http")),
        "allow_insecure_tls": bool(row.get("allow_insecure_tls")),
        "interval_minutes": int(row.get("interval_minutes") or 5),
        "last_run_at": row.get("last_run_at"),
        "last_ok_at": row.get("last_ok_at"),
        "last_error": row.get("last_error") or "",
        "last_sync_at": state.get("last_sync_at"),
        "records": len((meta.get("records") or {}) if isinstance(meta.get("records"), dict) else {}),
        "has_snapshot": bool(prev.get("records")),
        "snapshot_at": prev.get("at"),
    }


def _validate(body: dict, *, has_password: bool, has_passphrase: bool) -> None:
    """保存前校验；抛 HTTPException(400) 说明原因。"""
    url = str(body.get("url") or "").strip()
    allow_plain = bool(body.get("allow_plain_http"))
    err = webdav_client.validate_url(url, allow_plain_http=allow_plain)
    if err:
        raise HTTPException(400, err)
    passphrase = body.get("passphrase")
    if passphrase is not None:
        text = str(passphrase)
        if text and len(text) < MIN_PASSPHRASE:
            raise HTTPException(
                400, f"同步口令至少 {MIN_PASSPHRASE} 位（它是同步文件的加密密钥）")
        if not text and not has_passphrase:
            raise HTTPException(400, "同步口令不能为空（用于加密同步文件）")
    if body.get("enabled") and not has_passphrase and not str(passphrase or ""):
        raise HTTPException(400, "启用同步前请先设置同步口令")
    try:
        raw_interval = body.get("interval_minutes")
        interval = 5 if raw_interval in (None, "") else int(raw_interval)
    except (TypeError, ValueError):
        raise HTTPException(400, "同步间隔应为整数分钟") from None
    if not (MIN_INTERVAL <= interval <= MAX_INTERVAL):
        raise HTTPException(400, f"同步间隔应在 {MIN_INTERVAL}~{MAX_INTERVAL} 分钟之间")
    filename = str(body.get("filename") or "").strip()
    if filename and ("/" in filename or "\\" in filename or filename in (".", "..")):
        raise HTTPException(400, "文件名不能包含路径分隔符")


def _save(user_id: str, body: dict) -> dict:
    existing = db.get_sync_settings(user_id) or {}
    has_password = bool(existing.get("password_enc"))
    has_passphrase = bool(existing.get("passphrase_enc"))
    _validate(body, has_password=has_password, has_passphrase=has_passphrase)

    fields: dict = {
        "url": str(body.get("url") or "").strip(),
        "username": str(body.get("username") or ""),
        "directory": str(body.get("directory") or "").strip().strip("/"),
        "filename": str(body.get("filename") or "").strip()
                    or webdav_client.DEFAULT_FILENAME,
        "auth_type": (str(body.get("auth_type") or "basic").strip().lower()
                      if str(body.get("auth_type") or "basic").strip().lower()
                      in ("basic", "digest") else "basic"),
        "ca_bundle": str(body.get("ca_bundle") or "").strip(),
        "allow_plain_http": 1 if body.get("allow_plain_http") else 0,
        "allow_insecure_tls": 1 if body.get("allow_insecure_tls") else 0,
        "interval_minutes": (5 if body.get("interval_minutes") in (None, "")
                             else int(body.get("interval_minutes"))),
        "enabled": 1 if body.get("enabled") else 0,
    }
    # 口令：留空/未传 = 保持原值（前端不回显，不能因为「没填」就把已存的清掉）
    password = body.get("password")
    if password is not None and str(password) != "":
        fields["password_enc"] = at_rest.encrypt(
            str(password), webdav_sync.AT_REST_PURPOSE_PASSWORD)
    passphrase = body.get("passphrase")
    if passphrase is not None and str(passphrase) != "":
        fields["passphrase_enc"] = at_rest.encrypt(
            str(passphrase), webdav_sync.AT_REST_PURPOSE_PASSPHRASE)
    db.save_sync_settings(user_id, **fields)
    return _settings_view(user_id)


@router.get("/settings")
async def get_settings(user=Depends(require_user)):
    return await run_in_threadpool(_settings_view, user["id"])


@router.post("/settings")
async def save_settings(body: dict, user=Depends(require_user)):
    return await run_in_threadpool(_save, user["id"], body)


@router.post("/test")
async def test_connection(body: dict | None = None, request: Request = None,
                          user=Depends(require_user)):
    """测试连通性：不写远端、不改本地数据。

    允许用**尚未保存**的表单值测试，方便「先测通再保存」；口令留空则沿用
    已保存的（前端不回显口令，用户不必为了测一次重新输入）。
    """
    if request is not None:
        require_secure_transport(request)
    body = body or {}
    overrides = {
        "url": body.get("url"), "username": body.get("username"),
        "directory": body.get("directory"), "filename": body.get("filename"),
        "auth_type": body.get("auth_type"), "ca_bundle": body.get("ca_bundle"),
        "allow_plain_http": 1 if body.get("allow_plain_http") else 0,
        "allow_insecure_tls": 1 if body.get("allow_insecure_tls") else 0,
        "password": body.get("password"), "passphrase": body.get("passphrase"),
    }
    try:
        return await run_in_threadpool(
            webdav_sync.test_connection, user["id"], overrides)
    except (webdav_sync.SyncError, webdav_client.WebDAVError) as e:
        raise HTTPException(400, str(e))


@router.post("/run")
async def run_now(body: dict | None = None, user=Depends(require_user)):
    """立即同步一次（人工触发）。

    删除按意图自动判定（见 ``services/webdav_sync``）：本机删除时已记录
    意图日志，无需人工确认；误清库自动从远端自愈；远端文件回退自动修复。
    ``body`` 仅作兼容保留，不再接收 allow_deletes。
    """
    try:
        return await run_in_threadpool(
            webdav_sync.run_sync_locked, user["id"], manual=True)
    except (webdav_sync.SyncError, webdav_client.WebDAVError) as e:
        webdav_sync.record_error(user["id"], str(e))
        raise HTTPException(400, str(e))
    except Exception as e:      # 兜底：把原因落库，设置页能直接看到
        webdav_sync.record_error(user["id"], f"同步异常: {e}")
        raise HTTPException(500, f"同步异常：{e}")


@router.post("/restore-snapshot")
async def restore_snapshot(body: dict | None = None, user=Depends(require_user)):
    """撤销上一轮含删除的同步（回滚本地与远端到删除前快照）。

    需要显式确认（confirm=true）：这是一次覆盖写远端的显式回滚操作，
    与自动同步的静默自愈不同。
    """
    if not (body or {}).get("confirm"):
        raise HTTPException(400, "撤销删除需要确认（confirm=true）")
    lock = webdav_sync.user_lock(user["id"])
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "该用户已有同步任务在执行，请稍后再试")
    try:
        return await run_in_threadpool(webdav_sync.restore_snapshot, user["id"])
    except (webdav_sync.SyncError, webdav_client.WebDAVError) as e:
        webdav_sync.record_error(user["id"], str(e))
        raise HTTPException(400, str(e))
    finally:
        lock.release()


@router.get("/status")
async def status(user=Depends(require_user)):
    return await run_in_threadpool(_settings_view, user["id"])


@router.post("/reset")
async def reset(body: dict | None = None, user=Depends(require_user)):
    """清除本地同步配置与水位。远端文件不动（另一台机器还在用它）。"""
    if not (body or {}).get("confirm"):
        raise HTTPException(400, "清除同步配置需要确认（confirm=true）")
    db.delete_sync_data(user["id"])
    return {"ok": True}
