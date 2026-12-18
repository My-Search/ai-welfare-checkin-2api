"""签到触发 + 日志查询 + 设置接口（按用户隔离）。"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import config, db, runtime_settings
from ..core import auth
from ..core.auth import require_user
from ..services import checkin_service, scheduler

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])


@router.post("/checkin/run")
async def run_checkin(body: dict | None = None, user=Depends(require_user)):
    body = body or {}
    account_ids = body.get("account_ids")
    if account_ids is not None and not isinstance(account_ids, list):
        raise HTTPException(400, "account_ids 应为列表")
    # 签到是同步网络 I/O（每账号一个 urllib 请求 + 账号间错峰 sleep），
    # 放线程池执行，避免独占事件循环把整个服务的请求全部卡住。
    try:
        results = await run_in_threadpool(
            checkin_service.run_checkin_all, account_ids, user["id"])
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"results": results}


@router.post("/checkin/run/{account_id}")
async def run_checkin_one(account_id: str, user=Depends(require_user)):
    a = db.get_account(account_id, user["id"])
    if not a:
        raise HTTPException(404, "账号不存在")
    if checkin_service.account_checking(account_id):
        raise HTTPException(409, "该账号签到正在执行中")
    # 单账号后台执行（只取该账号自己的锁，不排批量签到锁），前端轮询账号状态
    checkin_service.run_account_async(account_id, user["id"])
    return {"ok": True}


@router.get("/checkin/progress")
async def checkin_progress(user=Depends(require_user)):
    """前端「全部签到」轮询：当前批量签到进度（只返回本用户自己的任务）。"""
    st = checkin_service.batch_progress()
    if st.get("running") and st.get("user_id") not in ("", user["id"]):
        return {"running": False}
    st.pop("user_id", None)
    return st


@router.get("/accounts/{account_id}/status")
async def account_status(account_id: str, user=Depends(require_user)):
    """前端轮询：签到是否仍在执行 + 最近一次结果。

    ok 优先读落库的真实布尔 last_ok；旧数据无该值（NULL）时回退
    last_status 文案关键字判定。
    """
    a = db.get_account(account_id, user["id"])
    if not a:
        raise HTTPException(404, "账号不存在")
    st = str(a["last_status"] or "")
    last_ok = a.get("last_ok")
    if last_ok is None:
        # 旧数据兜底：关键字只覆盖各平台常见成功文案，宁少勿错——
        # 真正的判据是 last_ok，这里只为让历史行不至于全红。
        ok = any(k in st for k in ("成功", "已签到", "已领取", "完成"))
    else:
        ok = bool(last_ok)
    return {
        "checking": checkin_service.account_checking(account_id),
        "last_status": a["last_status"],
        "last_credits": a["last_credits"],
        "last_checkin_at": a["last_checkin_at"],
        "ok": ok,
    }


@router.get("/logs")
async def get_logs(limit: int = 200, account_id: str | None = None,
                   platform: str | None = None, user=Depends(require_user)):
    limit = max(1, min(limit, 1000))
    return {"logs": db.list_logs(user["id"], limit, account_id, platform)}


@router.delete("/logs")
async def clear_logs(user=Depends(require_user)):
    db.clear_logs(user["id"])
    return {"ok": True}


def _schedule_parts(user_row) -> tuple[str, int]:
    """当前用户的 (cron, 偏移)：未设置时回退环境变量默认值。"""
    expr = (user_row["checkin_schedule"] or "").strip() or config.CHECKIN_SCHEDULE
    raw = user_row["checkin_schedule_offset"]
    if raw is None or str(raw).strip() == "":
        raw = config.CHECKIN_SCHEDULE_OFFSET
    return expr, scheduler.parse_offset(raw)


def _settings_payload(user_row, request=None) -> dict:
    """设置页数据：cron、随机偏移、日志保留期、下次执行预览（带账号信息）。

    另附 ``backup_transport_ok``：当前链路能否用于导入/导出（明文非本机 =
    False）。前端据此在设置页提前提示，而不是等用户点了导出才吃 400。
    """
    expr, offset = _schedule_parts(user_row)
    accounts = db.list_accounts(user_row["id"])
    done = scheduler.parse_done_slots(
        user_row["auto_checkin_done_slots"], datetime.now().date())
    payload = {
        "schedule": expr,
        "offset": offset,
        "max_offset": scheduler.MAX_OFFSET_MINUTES,
        "log_retention_days": scheduler.parse_retention_days(
            user_row["log_retention_days"]),
        "max_retention_days": scheduler.MAX_RETENTION_DAYS,
        "tz": config.TZ_NAME,
        "has_accounts": len(accounts) > 0,
        "last_run_date": user_row["last_auto_checkin_date"],
        "backup_transport_ok": (
            auth.transport_ok_for_sensitive(request) if request is not None else True),
    }
    if not scheduler.validate_cron(expr):
        payload.update(scheduler.preview(expr, offset, datetime.now(), done))
    return payload


@router.get("/settings")
async def get_settings(request: Request, user=Depends(require_user)):
    return _settings_payload(db.get_user(user["id"]), request)


# ---------------------------------------------------------------------------
# WorkBuddy 国际版：全局运行期设置（**仅管理员**）
# ---------------------------------------------------------------------------
# 为什么不放在用户级设置里：这两个模型值影响的是「后台签到链路用哪个模型」与
# 「反代不带模型名时落到哪个模型」，本身没有按用户不同的语义；而反代解析模型名
# 时也拿不到（也不该依赖）请求方身份。故做成全局设置，存 meta 表。
def _wbintl_models_hint(user_id: str) -> list[dict]:
    """给设置页的候选模型（**只读缓存，不打网络**，避免打开设置页就发请求）。"""
    from ..services.proxy import catalog
    try:
        info = catalog.model_entries(user_id, "workbuddy-intl")
    except Exception:
        return []
    out = []
    for m in info.get("models") or []:
        item = {"id": m.get("id") or "", "name": m.get("name") or ""}
        rate = m.get("rate")
        if isinstance(rate, (int, float)):
            item["rate"] = float(rate)
        out.append(item)
    return out


@router.get("/settings/wbintl")
async def get_wbintl_settings(user=Depends(auth.require_admin)):
    return {**runtime_settings.wbintl_snapshot(),
            "models": _wbintl_models_hint(user["id"])}


@router.post("/settings/wbintl")
async def save_wbintl_settings(body: dict, user=Depends(auth.require_admin)):
    err = runtime_settings.validate_wbintl(body)
    if err:
        raise HTTPException(400, err)
    runtime_settings.save_wbintl(body)
    return {"ok": True, **runtime_settings.wbintl_snapshot()}


@router.post("/settings/wbintl/reset")
async def reset_wbintl_settings(user=Depends(auth.require_admin)):
    """全部恢复默认（回到环境变量/内置默认值）。"""
    runtime_settings.reset_wbintl()
    return {"ok": True, **runtime_settings.wbintl_snapshot()}


# ---------------------------------------------------------------------------
# 反代冷却消除（**仅管理员**）：每平台三选一（关闭 / 无差别消除 / 有余额消除）
# ---------------------------------------------------------------------------
@router.get("/settings/cooldown")
async def get_cooldown_settings(user=Depends(auth.require_admin)):
    return runtime_settings.cooldown_clear_snapshot()


@router.post("/settings/cooldown")
async def save_cooldown_settings(body: dict, user=Depends(auth.require_admin)):
    """保存各平台的冷却消除模式。

    ``body.modes`` 为 ``{平台id: off|any|balance}`` 对象；未出现的平台即为关闭
    （前端每次提交全量字典）。白名单外的平台与非法模式由
    ``save_cooldown_clear`` 丢弃，返回值是落库后的真实状态。
    """
    if not isinstance(body, dict) or "modes" not in body:
        raise HTTPException(400, "缺少 modes 字段")
    modes = body.get("modes")
    if not isinstance(modes, dict):
        raise HTTPException(400, "modes 应为 {平台id: 模式} 对象")
    runtime_settings.save_cooldown_clear(modes)
    return {"ok": True, **runtime_settings.cooldown_clear_snapshot()}


@router.get("/settings/plugins")
async def get_plugin_settings(user=Depends(auth.require_admin)):
    """插件自动更新开关（管理员）：Magpie 插件默认开启。"""
    return {"ok": True, **runtime_settings.plugin_autoupdate_snapshot()}


@router.post("/settings/plugins")
async def save_plugin_settings(body: dict, user=Depends(auth.require_admin)):
    err = runtime_settings.save_plugin_autoupdate(body)
    if err:
        raise HTTPException(400, err)
    return {"ok": True, **runtime_settings.plugin_autoupdate_snapshot()}


@router.post("/settings/plugins/reset")
async def reset_plugin_settings(user=Depends(auth.require_admin)):
    """恢复默认：Magpie 插件自动更新开启。"""
    runtime_settings.reset_plugin_autoupdate()
    return {"ok": True, **runtime_settings.plugin_autoupdate_snapshot()}


@router.post("/settings/plugins/check")
async def run_plugin_autoupdate_check(user=Depends(auth.require_admin)):
    """立即执行一轮插件自动更新（管理员）：返回完整检测与执行报告。"""
    from ..plugin_market import autoupdate as plugin_autoupdate
    report = await run_in_threadpool(plugin_autoupdate.trigger_now)
    return {"ok": True, "report": report}


@router.get("/settings/plugins/report")
async def get_plugin_autoupdate_report(user=Depends(auth.require_admin)):
    """最近一轮插件自动更新报告（管理员）：逐插件结果与目录告警。"""
    from ..plugin_market import store
    return {"ok": True, "report": store.load_report()}


@router.post("/settings")
async def save_settings(body: dict, user=Depends(require_user)):
    uid = user["id"]
    if "schedule" in body:
        expr = str(body["schedule"]).strip()
        err = scheduler.validate_cron(expr)
        if err:
            raise HTTPException(400, err)
        db.set_user_schedule(uid, schedule=expr)
    if "offset" in body:
        err = scheduler.validate_offset(body["offset"])
        if err:
            raise HTTPException(400, err)
        off = scheduler.parse_offset(body["offset"])
        db.set_user_schedule(uid, offset=str(off))
    if "log_retention_days" in body:
        err = scheduler.validate_retention_days(body["log_retention_days"])
        if err:
            raise HTTPException(400, err)
        db.set_user_log_retention(
            uid, scheduler.parse_retention_days(body["log_retention_days"]))
    # 返回保存后的完整状态（含下次执行预览），前端可直接刷新提示
    return {"ok": True, **_settings_payload(db.get_user(uid))}
