"""数据导入/导出 API（仅管理员）。

- GET  /api/backup/export  → 下载兼容 9router 的 JSON 备份
- POST /api/backup/import  → 导入 JSON（本系统 / 9router / 裸凭证）
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from ..core.auth import require_admin
from ..services import backup_service

router = APIRouter(prefix="/api/backup", dependencies=[Depends(require_admin)])

MAX_FILES = 50
MAX_FILE_BYTES = 8 * 1024 * 1024  # 单文件 8MB


@router.get("/export")
async def export_data(user=Depends(require_admin)):
    payload = backup_service.export_backup()
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    filename = backup_service.export_filename()
    return Response(
        content=body,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/import")
async def import_data(body: dict, user=Depends(require_admin)):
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

    result = backup_service.import_payloads(files, mode=mode)
    return result
