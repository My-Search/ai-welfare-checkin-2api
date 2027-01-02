"""Free Code 本机连接路由（url-poll）。

账号不是网页 OAuth：开始添加后后端持续只读探测本机 Free Code 桌面端的
opencode.json 与 relay 端口，检测到可用后自动完成流程并返回占位凭证；
桌面端未启动时在后台尝试自动拉起（仅 Windows 本机后端，可用
FREECODE_AUTOSTART=0 关闭）。授权弹窗打开的 /guide 是纯说明页，不需要登录操作。
"""
import json
import secrets
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from app import db
from app.core.auth import require_user
from app.platforms.oauth_common import (_assert_platform_match, _claim_or_result,
                                        _new_flow_id, _reauth_account, FLOW_TTL)
from . import relay

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])

PLACEHOLDER_TOKEN = "local-freecode"
_AUTOSTART: dict[str, float] = {}
_AUTOSTART_LOCK = threading.Lock()
_AUTOSTART_INTERVAL = 10.0


def _maybe_autostart(flow_id: str) -> None:
    """每个流程最多每 10 秒触发一次后台拉起，避免轮询请求被桌面端启动阻塞。"""
    if not relay.autostart_enabled():
        return
    now = time.monotonic()
    with _AUTOSTART_LOCK:
        last = _AUTOSTART.get(flow_id, 0.0)
        if last and now - last < _AUTOSTART_INTERVAL:
            return
        if len(_AUTOSTART) > 256:
            cutoff = now - 600.0
            for key in [k for k, at in _AUTOSTART.items() if at < cutoff]:
                _AUTOSTART.pop(key, None)
        _AUTOSTART[flow_id] = now

    def run() -> None:
        try:
            relay.ensure_relay()
        except Exception:  # noqa: BLE001 - 后台拉起失败不影响轮询继续探测
            pass

    threading.Thread(target=run, name="freecode-autostart", daemon=True).start()


def _result_from_status(status: dict) -> dict:
    account = status.get("account") if isinstance(status.get("account"), dict) else {}
    name = str(account.get("name") or "").strip()
    email = str(account.get("email") or "").strip()
    uid = email or name or "freecode-local"
    credentials = {"accessToken": PLACEHOLDER_TOKEN, "uid": uid}
    if email:
        credentials["email"] = email
    if name:
        credentials["name"] = name
    result = {"uid": uid, "credentials": credentials}
    if name or email:
        result["name"] = name or email
    return result


@router.post("/freecode/start")
async def freecode_start(body: dict | None = None, user=Depends(require_user)):
    account = _reauth_account((body or {}).get("account_id"), user["id"])
    _assert_platform_match(account, "freecode")
    flow_id = _new_flow_id()
    state = secrets.token_urlsafe(16)
    db.create_oauth_flow(
        user["id"], "freecode", state, flow_id,
        ttl_seconds=FLOW_TTL,
        context=json.dumps({"account_id": account.get("id", "")}, ensure_ascii=False))
    return {"flow_id": flow_id, "auth_url": "/api/oauth/freecode/guide", "state": state}


@router.get("/freecode/poll")
async def freecode_poll(flow_id: str, user=Depends(require_user)):
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != "freecode":
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        return {"status": "done", **json.loads(flow["result"] or "{}")}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    status = await run_in_threadpool(relay.probe_connection)
    if not status.get("ok"):
        _maybe_autostart(flow_id)
        return {"status": "pending"}
    claimed = _claim_or_result(flow, flow_id, user)
    if claimed is not None:
        return claimed
    result = _result_from_status(status)
    db.finish_oauth_flow(flow["state"], "done", json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


def _guide_page() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>连接本机 Free Code</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#f8fafc;color:#0f172a;font:15px/1.7 system-ui,-apple-system,"Segoe UI",sans-serif}
.box{max-width:520px;margin:24px;padding:32px;border-radius:16px;background:#fff;
box-shadow:0 8px 30px rgba(15,23,42,.08)}
.badge{display:inline-flex;align-items:center;gap:8px;padding:4px 12px;border-radius:999px;
background:#eef2ff;color:#4338ca;font-size:12px;font-weight:600;letter-spacing:.02em}
h1{margin:14px 0 6px;font-size:20px}
p.lead{margin:0 0 18px;color:#475569}
ol{margin:0;padding-left:20px;color:#334155}
li{margin:8px 0}
.note{margin-top:20px;padding:12px 14px;border-radius:12px;background:#f8fafc;
border:1px solid #e2e8f0;color:#64748b;font-size:13px}
b{color:#0f172a}
</style>
</head>
<body><div class="box">
<span class="badge">Free Code · 本机连接</span>
<h1>正在等待 Free Code 桌面端连接…</h1>
<p class="lead">本窗口会自动检测这台电脑上的 Free Code 桌面端，连接成功后添加流程会自动完成并关闭本窗口，无需在此操作。</p>
<ol>
<li>保持 <b>Free Code 桌面端</b> 已打开并登录（仅支持与当前应用运行在同一台电脑上）。</li>
<li>首次使用请先在 <b>Free Code 官方窗口</b> 里发一条消息，登记可从本机借用的原生会话。</li>
<li>回到添加账号的页面等待自动连接即可；若桌面端尚未打开，应用会尝试自动拉起。</li>
</ol>
<div class="note">FreeCode 的本地 relay 只在运行桌面端的电脑上可访问，因此该平台仅支持桌面版 / 本机后端使用；
网页版部署在服务器上时无法连接你电脑里的 Free Code。</div>
</div></body></html>"""


@router.get("/freecode/guide", response_class=HTMLResponse)
async def freecode_guide(user=Depends(require_user)):
    return HTMLResponse(_guide_page())
