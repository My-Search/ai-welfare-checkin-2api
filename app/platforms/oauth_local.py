"""本机 loopback 回调助手转发端点的公共响应与流程校验。"""
import html
import json

from .. import db


def callback_page(title: str, message: str, ok: bool) -> str:
    """本机回调转发后给浏览器展示的结果页（成功页自动关闭）。"""
    color = "#16a34a" if ok else "#dc2626"
    mark = "✓" if ok else "✕"
    close = "<script>setTimeout(function(){window.close()},1800)</script>" if ok else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#f8fafc;color:#0f172a;font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}}
.box{{max-width:420px;margin:24px;padding:32px;border-radius:16px;background:#fff;
box-shadow:0 8px 30px rgba(15,23,42,.08);text-align:center}}
.mark{{width:56px;height:56px;margin:0 auto 14px;border-radius:50%;display:flex;
align-items:center;justify-content:center;font-size:28px;color:{color};background:#f1f5f9}}
h1{{margin:0 0 8px;font-size:20px}}
p{{margin:0;color:#475569}}
</style>
</head>
<body><div class="box"><div class="mark">{mark}</div><h1>{html.escape(title)}</h1>
<p>{html.escape(message)}</p></div>{close}</body></html>"""


def flow_for_user(flow_id: str, user_id: str, platform: str) -> dict | None:
    """按 flow_id 取当前用户的本平台流程（不存在/跨用户/跨平台均返回 None）。"""
    fid = str(flow_id or "").strip()
    if not fid:
        return None
    flow = db.get_oauth_flow_by_flow_id(fid, user_id)
    if not flow or flow.get("platform") != platform:
        return None
    return flow


def flow_by_state(state: str, user_id: str, platform: str) -> dict | None:
    """按 state 取当前用户的本平台流程（开发/旧链接未携带 flow_id 时兜底）。"""
    st = str(state or "").strip()
    if not st:
        return None
    flow = db.get_oauth_flow(st)
    if not flow or flow.get("platform") != platform or flow.get("user_id") != user_id:
        return None
    return flow


def completed_or_rejected(flow: dict):
    """流程已结束/过期时返回对应 HTMLResponse；流程可继续返回 None。"""
    from fastapi.responses import HTMLResponse
    if flow["status"] == "done":
        return HTMLResponse(callback_page("登录成功", "账号授权已完成，请返回原页面查看结果。", True))
    if flow["status"] == "failed":
        result = json.loads(flow.get("result") or "{}")
        return HTMLResponse(callback_page(
            "授权失败", str(result.get("error") or "未知错误"), False), status_code=400)
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return HTMLResponse(callback_page(
            "授权已过期", "本次授权已超时，请回到应用重新发起。", False), status_code=400)
    return None
