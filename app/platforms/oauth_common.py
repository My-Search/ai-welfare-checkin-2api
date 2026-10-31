"""平台鉴权流共享骨架（原 routers/oauth_router.py 的公共部分）。"""
import json
import secrets

from fastapi import HTTPException

from .. import db

FLOW_TTL = 600  # 流程有效期 10 分钟


def _new_flow_id() -> str:
    return secrets.token_urlsafe(16)


def _reauth_account(account_id, user_id: str) -> dict:
    """重新授权场景：解析待更新的已有账号（无 account_id 时返回空 dict）。

    账号必须属于当前用户，否则按不存在处理（404）。
    """
    aid = str(account_id or "").strip()
    if not aid:
        return {}
    a = db.get_account(aid, user_id)
    if not a:
        raise HTTPException(404, "待重新授权的账号不存在（可能已被删除）")
    # 停用账号也允许重新授权，授权完成后仍保持停用状态
    return a


def _assert_platform_match(account: dict, platform: str) -> None:
    if account and account["platform"] != platform:
        raise HTTPException(400, f"该账号属于 {account['platform']}，不能在此平台重新授权")


def _flow_context(flow: dict) -> dict:
    try:
        data = json.loads(flow.get("context") or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _claim_or_result(flow: dict, flow_id: str, user) -> dict | None:
    """抢占流程执行权；抢不到时返回对方的结果/待定状态（None = 可以继续）。

    授权码是一次性的：轮询与手动粘贴可能同时到达，必须只有一个执行者去换码。
    """
    if db.claim_oauth_flow(flow["state"]):
        return None
    fresh = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if fresh and fresh["status"] == "done":
        return {"status": "done", **json.loads(fresh["result"] or "{}")}
    if fresh and fresh["status"] == "failed":
        result = json.loads(fresh["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    return {"status": "pending"}
