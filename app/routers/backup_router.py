"""数据导入/导出 API（所有登录用户可用，只操作自己的数据）。

- POST /api/backup/export  → 下载兼容 9router 的 JSON 备份（**必须加密**）
- POST /api/backup/import  → 导入 JSON（本系统 / 9router / 裸凭证），写入本人名下
- GET  /api/backup/orphans → 预览本人名下的「孤儿账号」（平台已不受支持、不在账号树里）
- POST /api/backup/orphans/cleanup → 清理这些孤儿账号（危险操作，需 confirm）

权限说明：本系统登录即可操作账号（增删签到、反代 Key 等），导入/导出同样
对所有登录用户开放；仅「用户管理」保留管理员限制。

两道闸门（缺一不可，理由见下）：
1. **传输层**（`auth.require_secure_transport`）：请求体含口令、响应体含整份
   凭证备份，明文链路上等于把两者同时摊开。非 HTTPS 且非本机直连一律 400。
2. **step-up**（`core.stepup.verify_or_raise`）：会话 Cookie 只证明「浏览器里
   有个登录态」，可能被 XSS 窃取 / CSRF 借用 / 留在旧设备上。导出会吐出全部
   账号凭证、覆盖导入会清空并重写全部账号，因此要求重输登录密码，把「持有
   会话」提升为「确实知道密码」。

备份文件本身另有第三层：口令 → PBKDF2 → AES-256-GCM 加密（`backup_crypto`），
保证文件落盘/流转时不含明文凭证。加密口令默认沿用登录密码，可自定义。
"""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from ..core import backup_crypto, stepup
from ..core.auth import require_secure_transport, require_user
from ..services import backup_service

router = APIRouter(prefix="/api/backup", dependencies=[Depends(require_user)])

MAX_FILES = 50
MAX_FILE_BYTES = 8 * 1024 * 1024  # 单文件 8MB


class _PassphraseMissing(Exception):
    """自定义口令留空（导出时）；导入时留空表示「没有口令」，由服务层按需报错。"""


def _resolve_passphrase(body: dict, login_password: str, *, required: bool) -> str:
    """确定本次要用的加密/解密口令。

    默认沿用登录密码（用户只需输一次）；``use_login_password=false`` 时改用
    ``password`` 字段里的自定义口令。

    ``required=True``（导出）：口令必须非空且至少 ``MIN_PASSWORD_LEN`` 位。
    ``required=False``（导入）：允许为空——明文备份（9router / 裸凭证）根本用
    不到口令，不该逼用户填一个用不上的东西；非空时仍要求达到最短长度，因为比
    MIN 短的口令不可能由本系统导出（导出侧同样有限制），提前报错比回头报
    「解密失败」准确。
    """
    if body.get("use_login_password") is False:
        custom = str(body.get("password") or "")
        if not custom and not required:
            return ""
        if len(custom) < backup_crypto.MIN_PASSWORD_LEN:
            raise _PassphraseMissing(
                f"自定义口令至少 {backup_crypto.MIN_PASSWORD_LEN} 位")
        return custom
    return login_password


def _do_export(user, login_password: str, passphrase: str) -> dict:
    """step-up 校验 + 取数 + 加密。整体同步，由线程池执行。

    顺序不能反：先验密码，通过才动数据、才加密；PBKDF2 600k 迭代是纯 CPU 计算，
    和整库导出一样会阻塞事件循环，因此整个函数丢进线程池。
    """
    stepup.verify_or_raise(user, login_password)
    return backup_service.export_backup_encrypted(user["id"], passphrase)


def _do_import(user, files: list, mode: str, passphrase: str,
               login_password: str) -> dict:
    """step-up 校验 + 导入。整体同步，由线程池执行。

    校验在 `import_payloads` 之前：密码不对时不得先清空（replace）再失败。
    """
    stepup.verify_or_raise(user, login_password)
    return backup_service.import_payloads(
        files, mode=mode, user_id=user["id"], password=passphrase)


@router.post("/export")
async def export_data(request: Request, body: dict | None = None,
                      user=Depends(require_user)):
    """导出本人数据（加密）。

    请求体：
    - ``login_password``：登录密码（step-up 必填）
    - ``use_login_password``：默认 true，口令沿用登录密码
    - ``password``：``use_login_password=false`` 时的自定义加密口令（至少 6 位）

    导出文件为 ``checkin-backup-<时间>.wcenc.json``，含格式标识，导入时据此
    索要口令。响应带 ``Cache-Control: no-store``，避免备份被中间缓存留存。
    """
    require_secure_transport(request)
    login_password = str((body or {}).get("login_password") or "")
    try:
        passphrase = _resolve_passphrase(body or {}, login_password, required=True)
    except _PassphraseMissing as e:
        raise HTTPException(400, str(e))

    envelope = await run_in_threadpool(
        _do_export, user, login_password, passphrase)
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
async def import_data(body: dict, request: Request, user=Depends(require_user)):
    """导入备份。加密备份需口令（默认沿用登录密码，可自定义）。

    与导出一致，先过传输层守卫与 step-up 校验；``password`` 为空时视为
    「口令就是登录密码」（导出时的默认行为）。
    """
    require_secure_transport(request)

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

    login_password = str(body.get("login_password") or "")
    try:
        passphrase = _resolve_passphrase(body, login_password, required=False)
    except _PassphraseMissing as e:
        raise HTTPException(400, str(e))

    try:
        return await run_in_threadpool(
            _do_import, user, files, mode, passphrase, login_password)
    except backup_service.ImportPasswordRequired as e:
        raise HTTPException(400, str(e))
    except backup_crypto.BackupCryptoError as e:
        raise HTTPException(400, f"解密失败：{e}")


@router.get("/orphans")
async def list_orphans(user=Depends(require_user)):
    """预览「孤儿账号」：平台不在当前支持列表，因而不显示在账号管理树里。"""
    return await run_in_threadpool(backup_service.list_orphans, user["id"])


@router.post("/orphans/cleanup")
async def cleanup_orphans(body: dict | None = None, user=Depends(require_user)):
    """清理本人名下的全部孤儿账号（凭证与签到记录一并删除）。

    属不可逆操作，必须显式 ``confirm=true``，避免误触。
    """
    if not (body or {}).get("confirm"):
        raise HTTPException(400, "清理孤儿账号需要确认（confirm=true）")
    return await run_in_threadpool(backup_service.cleanup_orphans, user["id"])
