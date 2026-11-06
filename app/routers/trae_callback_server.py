"""Trae OAuth 本地回调服务。

Trae 授权页（www.trae.cn/authorization）会校验 auth_callback_url，自定义回调地址
会被判定为非法登录请求，页面报「网络错误，请刷新页面重试」。官方客户端与
auto-checkin-master/login.py 均使用固定回调 http://127.0.0.1:18080/authorize，
因此这里内嵌一个与 login.py 完全一致的回调 HTTP 服务（标准库 http.server）。

流程：
  1. /api/oauth/trae/start 生成登录 URL（auth_callback_url=127.0.0.1:18080/authorize）
  2. 应用启动时常驻线程监听 18080；用户在 trae.cn 登录成功后浏览器跳转回调
  3. 回调处理器把 query 参数交给 TraeCallbackBridge 定位到对应的 oauth flow
  4. 服务端用 refreshToken 调 ExchangeToken 换 accessToken，前端轮询拿结果
"""
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import config, db
from ..platforms.base import http_request, user_id_from_jwt

TRAE_AUTH_BASE = "https://api.trae.com.cn"
TRAE_CLIENT_ID = "en1oxy7wnw8j9n"

CALLBACK_URL_DISPLAY = f"http://127.0.0.1:{config.TRAE_CALLBACK_PORT}/authorize"

# 收到的回调：带 state 的按 state 分发；Trae 平台实测**不回传** login URL 上的
# 自定义参数（state），所以无 state 的回调进 _stateless 队列，由当前最新的
# 活跃 Trae 流程认领（与 login.py 单流程行为一致）。
_bridge_lock = threading.Lock()
_pending: dict[str, dict] = {}
_stateless: list[dict] = []
# 小浣熊 loopback 回调：/auth/callback?code=…&state=…（state 为 64 位十六进制）
_raccoon_pending: dict[str, dict] = {}
# AutoClaw 国际版：/auth/callback-google|zai?code=…&state=…
_autoclaw_pending: dict[str, dict] = {}
# CodeArts：/oauth/callback?code=…&state=…（华为云门户授权回调）
_codearts_pending: dict[str, dict] = {}


def take_callback(state: str) -> dict | None:
    """取走指定 state 的回调参数（一次性）。"""
    with _bridge_lock:
        return _pending.pop(state, None)


def take_raccoon_callback(state: str) -> dict | None:
    """取走小浣熊 loopback 回调（一次性）。"""
    with _bridge_lock:
        return _raccoon_pending.pop(state, None)


def take_autoclaw_callback(state: str) -> dict | None:
    """取走 AutoClaw 国际版 loopback 回调（一次性）。"""
    with _bridge_lock:
        return _autoclaw_pending.pop(state, None)


def take_codearts_callback(state: str) -> dict | None:
    """取走 CodeArts（华为云门户）loopback 回调（一次性）。"""
    with _bridge_lock:
        return _codearts_pending.pop(state, None)


def take_stateless() -> dict | None:
    """取走最早一个无 state 回调（一次性）。"""
    with _bridge_lock:
        if _stateless:
            return _stateless.pop(0)
        return None


def exchange_token(refresh_token: str, user_id: str = "") -> dict:
    """用 refreshToken 换 accessToken（完整原始响应）。"""
    return http_request(
        "POST", f"{TRAE_AUTH_BASE}/cloudide/api/v3/trae/oauth/ExchangeToken",
        {"Content-Type": "application/json"},
        {"ClientID": TRAE_CLIENT_ID, "RefreshToken": refresh_token,
         "ClientSecret": "-", "UserID": user_id or ""})


class _CallbackHandler(BaseHTTPRequestHandler):
    """与 login.py 的 CallbackHandler 一致：捕获回调 query，返回成功页。"""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = {k: (v[0] if v else "") for k, v in
                 urllib.parse.parse_qs(parsed.query).items()}

        # AutoClaw 国际版：/auth/callback-google 或 /auth/callback-zai
        if (parsed.path or "").startswith("/auth/callback-"):
            vendor = parsed.path.rsplit("-", 1)[-1].strip().lower()
            code = query.get("code") or ""
            state = query.get("state", "")
            if code and state:
                with _bridge_lock:
                    _autoclaw_pending[state] = query
                print(f"[autoclaw-callback] 捕获 {vendor} 回调（state={state[:8]}…）",
                      flush=True)
                self._respond_ok("AutoClaw 登录成功，已捕获授权码")
            else:
                self._respond_ok("回调参数不完整，请从原页面重新发起登录", ok=False)
            return

        # CodeArts：华为云门户授权回调 /oauth/callback?code=…&state=…
        if (parsed.path or "").rstrip("/") == "/oauth/callback":
            code = query.get("code") or ""
            state = query.get("state", "")
            if code and state:
                with _bridge_lock:
                    _codearts_pending[state] = query
                print(f"[codearts-callback] 捕获回调（state={state[:8]}…）",
                      flush=True)
                # 门户自己的登录结果页（307 跳转，参数不可控）
                self.send_response(307)
                self.send_header("Location",
                                 "https://codearts.huaweicloud.com/portal/login"
                                 "?login_succeed=1&uri_scheme=codearts-agent&locale=zh-cn")
                self.end_headers()
            else:
                self._respond_ok("回调参数不完整，请从原页面重新发起登录", ok=False)
            return

        # 小浣熊：授权页 desktop_callback=loopback 会跳到这里
        if (parsed.path or "").rstrip("/") == "/auth/callback":
            code = query.get("code") or query.get("authorization_code") or ""
            state = query.get("state", "")
            if code and state:
                with _bridge_lock:
                    _raccoon_pending[state] = query
                print(f"[raccoon-callback] 捕获回调（state={state[:8]}…）", flush=True)
                self._respond_ok("小浣熊登录成功，已捕获授权码")
            else:
                self._respond_ok("回调参数不完整，请从原页面重新发起登录", ok=False)
            return

        state = query.get("state", "")
        has_token = bool(query.get("refreshToken") or query.get("refresh_token")
                         or query.get("data"))
        if state and has_token:
            with _bridge_lock:
                _pending[state] = query
            hint = ""
            print(f"[trae-callback] 捕获回调（state={state[:8]}…）", flush=True)
        elif has_token:
            # 平台不回传 state：进入无 state 队列，由最新活跃流程认领
            with _bridge_lock:
                _stateless.append(query)
            hint = ""
            print(f"[trae-callback] 捕获回调（无 state，入队等待认领）", flush=True)
        else:
            hint = "<p style='color:#c33'>回调参数中没有 token（可能是重复跳转），请从原页面重新发起。</p>"
            print(f"[trae-callback] 收到无 token 回调: keys={list(query.keys())}", flush=True)

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        html = (
            "<html><body style='font-family:system-ui,sans-serif;text-align:center;"
            "padding:60px;background:#f6f7fb'>"
            "<div style='display:inline-block;background:#fff;padding:40px 56px;"
            "border-radius:16px;box-shadow:0 8px 30px rgba(0,0,0,.08)'>"
            "<div style='font-size:44px'>&#9989;</div>"
            "<h2>登录成功，已捕获凭证</h2>"
            "<p style='color:#888'>可关闭此窗口，回到原页面查看结果。</p>" + hint +
            "</div></body></html>"
        )
        self.wfile.write(html.encode("utf-8"))

    def _respond_ok(self, message: str, ok: bool = True) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        icon = "&#9989;" if ok else "&#9888;&#65039;"
        html = (
            "<html><body style='font-family:system-ui,sans-serif;text-align:center;"
            "padding:60px;background:#f6f7fb'>"
            "<div style='display:inline-block;background:#fff;padding:40px 56px;"
            "border-radius:16px;box-shadow:0 8px 30px rgba(0,0,0,.08)'>"
            f"<div style='font-size:44px'>{icon}</div>"
            f"<h2>{message}</h2>"
            "<p style='color:#888'>可关闭此窗口，回到原页面查看结果。</p>"
            "</div></body></html>"
        )
        self.wfile.write(html.encode("utf-8"))

    def log_message(self, fmt, *args):
        pass  # 静默访问日志


_server: ThreadingHTTPServer | None = None
_server_lock = threading.Lock()


def _get_server() -> ThreadingHTTPServer | None:
    """惰性启动回调服务（端口占用时返回 None，由调用方降级）。"""
    global _server
    with _server_lock:
        if _server is not None:
            return _server
        try:
            _server = ThreadingHTTPServer(
                (config.TRAE_CALLBACK_HOST, config.TRAE_CALLBACK_PORT),
                _CallbackHandler)
            _server.daemon_threads = True
        except OSError as e:
            print(f"[trae-callback] 端口 {config.TRAE_CALLBACK_PORT} 启动失败: {e}", flush=True)
            print("[trae-callback] !! 若已有其他进程占用 18080，Trae 回调将进入旧进程，", flush=True)
            print("[trae-callback] !! 本服务将收不到回调。请结束占用进程后重启本服务。", flush=True)
            return None
        t = threading.Thread(target=_server.serve_forever, daemon=True,
                             name="trae-callback-server")
        t.start()
        print(f"[trae-callback] 监听 http://{config.TRAE_CALLBACK_HOST}:"
              f"{config.TRAE_CALLBACK_PORT}/authorize", flush=True)
        return _server


def ensure_callback_server() -> None:
    """应用启动时调用；失败仅告警，不阻塞主服务。"""
    _get_server()


def build_login_url(flow_id: str) -> tuple[str, str, str]:
    """构造 Trae 登录 URL，返回 (login_url, device_id, machine_id)。

    参数与 auto-checkin-master/login.py 的 login_trae 完全一致（多余参数会
    导致授权页校验失败），仅追加 state=<flow_id> 用于多流程分发。
    """
    import secrets

    # 授权页的 device_id 必须是 **15-16 位纯数字**（Aha 形态）：回调绑定的
    # BoundDeviceID 会写进凭证，而客户端 _resolve_device_id 只认数字形态——
    # 旧实现发 32 位 hex，客户端判非法后另起随机号，两侧不一致触发 9004。
    device_id = "".join([str(secrets.randbelow(9) + 1)]
                        + [str(secrets.randbelow(10)) for _ in range(14)])
    machine_id = device_id

    params = {
        "client_id": TRAE_CLIENT_ID,
        "auth_from": "solo",
        "login_channel": "native_ide",
        "plugin_version": "2.3.62834",
        "auth_callback_url": f"http://127.0.0.1:{config.TRAE_CALLBACK_PORT}/authorize",
        "x_app_version": "0.1.43",
        "x_app_type": "stable",
        "device_id": device_id,
        "machine_id": machine_id,
        "state": flow_id,
    }
    login_url = "https://www.trae.cn/authorization?" + urllib.parse.urlencode(params)
    return login_url, device_id, machine_id


def process_callback(query: dict, fallback_device_id: str = "") -> dict:
    """处理回调 query，换取 token，返回凭证 dict（与 login.py 逻辑一致）。

    fallback_device_id：发起登录 URL 时使用的 device_id。ExchangeToken 未返回
    BoundDeviceID 时用它兜底——服务端已把该 refreshToken 绑定到这个设备，
    签到 claim 的 x-device-id 必须一致，否则返回 9004 参数错误。
    返回 {"ok": bool, "credentials"?: dict, "user_id"?, "screen_name"?, "error"?}
    """
    refresh_token = query.get("refreshToken") or query.get("refresh_token") \
        or query.get("data")
    user_info_raw = query.get("userInfo")
    user_jwt_raw = query.get("userJwt")

    user_info = {}
    if user_info_raw:
        try:
            user_info = json.loads(urllib.parse.unquote(user_info_raw))
        except Exception:
            pass
    user_jwt = {}
    if user_jwt_raw:
        try:
            user_jwt = json.loads(urllib.parse.unquote(user_jwt_raw))
        except Exception:
            pass

    access_token = user_jwt.get("Token") or user_jwt.get("token") \
        or user_jwt.get("AccessToken")
    user_id = str(user_info.get("UserID") or user_jwt.get("UserID") or "")
    screen_name = str(user_info.get("ScreenName") or user_info.get("screenName") or "")
    bound_device_id = fallback_device_id or ""

    expire_at = None
    if not access_token and refresh_token:
        try:
            exch = exchange_token(refresh_token, user_id)
        except Exception as e:
            return {"ok": False, "error": f"换取 token 失败: {e}"}
        result = exch.get("Result") or exch.get("data") or {}
        access_token = result.get("Token") or result.get("AccessToken")
        new_refresh = result.get("RefreshToken")
        if new_refresh:
            refresh_token = new_refresh
        # BoundDeviceID 是服务端绑定到该 refreshToken 的设备 ID；
        # 未返回时保持登录 URL 使用的 device_id（服务端已按它绑定）
        bound_device_id = result.get("BoundDeviceID") or fallback_device_id or ""
        expire_at = result.get("TokenExpireAt")

        if not access_token:
            err = ((exch.get("ResponseMetadata") or {}).get("Error") or {}).get("Code", "")
            msg = ((exch.get("ResponseMetadata") or {}).get("Error") or {}).get("Message", "")
            return {"ok": False,
                    "error": f"未获取到 Token（{err or '未知错误'}）{(': ' + msg) if msg else ''}"}
    elif access_token:
        expire_at = user_jwt.get("TokenExpireAt") or query.get("refreshExpireAt")
    else:
        return {"ok": False, "error": f"回调缺少 token 参数（keys={list(query.keys())}）"}

    expires_at = time.time() + 3600
    try:
        expire_at = float(expire_at) if expire_at else None
        if expire_at:
            expires_at = expire_at / 1000 if expire_at > 1e12 else expire_at
    except (TypeError, ValueError):
        pass

    if not user_id:
        user_id = user_id_from_jwt(access_token)

    credentials = {
        "userId": user_id,
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": expires_at,
        "deviceId": bound_device_id,
        "screenName": screen_name,
    }
    return {"ok": True, "user_id": user_id, "screen_name": screen_name,
            "credentials": credentials}
