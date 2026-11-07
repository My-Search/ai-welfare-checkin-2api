"""模型用量统计接口（需登录，按用户隔离）。

数据源是 ``usage_daily``（账号级日聚合，反代成功调用后同步累加，
见 ``services/proxy/service.py`` 的 ``_log``），固定保留 7 天。
维度：平台 → 账号 → 模型，页面按账号分组展示并附 7 天趋势。
"""
from collections import defaultdict

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..core.auth import require_user
from .. import platforms as platform_registry

router = APIRouter(prefix="/api/usage", dependencies=[Depends(require_user)])


def _platform_label(platform: str) -> str:
    if not platform:
        return "—"
    p = platform_registry.get(platform)
    return p.label if p and getattr(p, "label", None) else platform


def _summary_rows(rows: list[dict]) -> dict:
    """把明细行折叠成三层结构：days 趋势 → 平台 → 账号 → 模型。"""
    by_day: dict[str, dict] = defaultdict(
        lambda: {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0})
    platforms: dict[str, dict] = {}
    accounts: dict[tuple, dict] = {}
    models: dict[tuple, dict] = {}

    for r in rows:
        day = r["day"]
        req = r["requests"] or 0
        pt = r["prompt_tokens"] or 0
        ct = r["completion_tokens"] or 0
        d = by_day[day]
        d["requests"] += req
        d["prompt_tokens"] += pt
        d["completion_tokens"] += ct

        p = platforms.setdefault(r["platform"], {
            "platform": r["platform"], "requests": 0,
            "prompt_tokens": 0, "completion_tokens": 0})
        p["requests"] += req
        p["prompt_tokens"] += pt
        p["completion_tokens"] += ct

        akey = (r["platform"], r["account_id"])
        a = accounts.setdefault(akey, {
            "platform": r["platform"], "account_id": r["account_id"],
            "account_name": r.get("account_name") or "",
            "requests": 0, "prompt_tokens": 0, "completion_tokens": 0})
        a["requests"] += req
        a["prompt_tokens"] += pt
        a["completion_tokens"] += ct
        if r.get("account_name") and not a["account_name"]:
            a["account_name"] = r["account_name"]

        mkey = (r["platform"], r["account_id"], r["model"])
        m = models.setdefault(mkey, {
            "platform": r["platform"], "account_id": r["account_id"],
            "model": r["model"], "requests": 0,
            "prompt_tokens": 0, "completion_tokens": 0})
        m["requests"] += req
        m["prompt_tokens"] += pt
        m["completion_tokens"] += ct

    # 账号下挂模型、平台下挂账号
    account_list = sorted(accounts.values(),
                          key=lambda a: (-a["completion_tokens"], a["account_name"]))
    for a in account_list:
        a["models"] = sorted(
            (m for (p, aid, _), m in models.items()
             if p == a["platform"] and aid == a["account_id"]),
            key=lambda m: -m["completion_tokens"])
    platform_list = sorted(platforms.values(),
                           key=lambda p: -p["completion_tokens"])
    for p in platform_list:
        p["accounts"] = [a for a in account_list if a["platform"] == p["platform"]]

    days = [{"day": k, **v} for k, v in sorted(by_day.items())]
    total = {"requests": sum(d["requests"] for d in days),
             "prompt_tokens": sum(d["prompt_tokens"] for d in days),
             "completion_tokens": sum(d["completion_tokens"] for d in days)}
    return {"days": days, "platforms": platform_list, "total": total}


@router.get("/summary")
async def usage_summary(
        days: int = Query(7, ge=1, le=7),
        platform: str = Query(""),
        account_id: str = Query(""),
        user=Depends(require_user)):
    """最近 N 天（≤7）的账号级模型用量：趋势、平台汇总、账号明细。

    统计表固定只保留 7 天（purge_expired_usage 随日志清理线程执行），
    这里把 days 上限同样钳到 7，口径一致。
    """
    uid = user["id"]
    rows = await run_in_threadpool(
        db.list_usage_daily, uid, days, platform, account_id)
    summary = _summary_rows(rows)
    summary["platform_label"] = _platform_label(platform) if platform else ""
    return summary
