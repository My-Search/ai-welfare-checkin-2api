"""数据导入/导出 API（所有登录用户可用，只操作自己的数据）。

- POST /api/backup/export  → 下载兼容 9router 的 JSON 备份（**必须提供加密口令**）
- POST /api/backup/import  → 导入 JSON（本系统 / 9router / 裸凭证），写入本人名下；
                             加密备份需附 ``password``
- GET  /api/backup/orphans → 预览本人名下的「孤儿账号」（平台已不受支持、不在账号树里）
- POST /api/backup/orphans/cleanup → 清理这些孤儿账号（危险操作，需 confirm）

权限说明：本系统登录即可操作账号（增删签到、反代 Key 等），导入/导出同样
对所有登录用户开放；仅「用户管理」保留管理员限制。备份文件含账号凭证，
因此**导出强制加密**：用户在浏览器输入口令，服务端用 PBKDF2+AES-256-GCM
加密后再下载；导入时识别到加密信封则要求同一口令解密。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from ..core import backup_crypto
from ..core.auth import require_user
from ..services import backup_service

router = APIRouter(prefix="/api/backup", dependencies=[Depends(require_user)])

MAX_FILES = 50
MAX_FILE_BYTES = 8 * 1024 * 1024  # 单文件 8MB


@router.post("/export")
async def export_data(body: dict | None = None, user=Depends(require_user)):
    """导出本人数据（加密）。

    请求体：``{"password": "..."}`` —— 口令必填，至少 6 位。导出文件为
    ``checkin-backup-<时间>.wcenc.json``，含格式标识，导入时据此索要口令。
    """
    password = str((body or {}).get("password") or "")
    if len(password) < backup_crypto.MIN_PASSWORD_LEN:
        raise HTTPException(
            400, f"请设置至少 {backup_crypto.MIN_PASSWORD_LEN} 位的导出加密口令")

    envelope = backup_service.export_backup_encrypted(user["id"], password)
    body_bytes = json.dumps(envelope, ensure_ascii=False, indent=2).encode("utf-8")
    filename = backup_service.export_filename(encrypted=True)
    return Response(
        content=body_bytes,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/import")
async def import_data(body: dict, user=Depends(require_user)):
    raw_files = body.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise HTTPException(400, "请至少选择一个备份文件")
    if len(raw_files) > MAX_FILES:
        raise HTTPException(400, f"一次最多导入 {MAX_FILES} 个文件")

    files = []
    for f in raw_files:
        if not isinstance(f, dict):
            continue
        content = f.get("content")
        # 兼容前端直接传对象/数组或 JSON 字符串
        size = len(content.encode("utf-8")) if isinstance(content, str) else len(
            json.dumps(content, ensure_ascii=False).encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise HTTPException(400, f"文件 {f.get('name') or ''} 超过 8MB 限制")
        files.append({"name": f.get("name") or "", "content": content})

    if not files:
        raise HTTPException(400, "没有有效的文件内容")

    mode = body.get("mode") or "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"

    # 覆盖模式是危险操作，需显式确认
    if mode == "replace" and not body.get("confirm"):
        raise HTTPException(400, "覆盖导入需要确认（confirm=true）")

    password = str(body.get("password") or "")
    try:
        result = backup_service.import_payloads(
            files, mode=mode, user_id=user["id"], password=password)
    except backup_service.ImportPasswordRequired as e:
        raise HTTPException(400, str(e))
    except backup_crypto.BackupCryptoError as e:
        raise HTTPException(400, f"解密失败：{e}")
    return result


@router.get("/orphans")
async def list_orphans(user=Depends(require_user)):
    """预览「孤儿账号」：平台不在当前支持列表，因而不显示在账号管理树里。"""
    return backup_service.list_orphans(user["id"])


@router.post("/orphans/cleanup")
async def cleanup_orphans(body: dict | None = None, user=Depends(require_user)):
    """清理本人名下的全部孤儿账号（凭证与签到记录一并删除）。

    属不可逆操作，必须显式 ``confirm=true``，避免误触。
    """
    if not (body or {}).get("confirm"):
        raise HTTPException(400, "清理孤儿账号需要确认（confirm=true）")
    return backup_service.cleanup_orphans(user["id"])
