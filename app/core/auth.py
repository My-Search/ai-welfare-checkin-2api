"""登录态依赖：从 Cookie 中解析会话，校验有效期。"""
import ipaddress

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from .. import config, db
from .security import new_token

SESSION_COOKIE = "wc_session"


def current_user(request: Request):
    """返回当前登录用户(Row)，未登录返回 None。"""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    sess = db.get_session(token)
    if not sess:
        return None
    if sess["expires_at"] < db.now_ts():
        db.delete_session(token)
        return None
    user = db.get_user(sess["user_id"])
    if not user:
        return None
    # 把会话 token 挂到 request 上，登出时使用
    request.state.session_token = token
    return user


def require_user(user=Depends(current_user)):
    if user is None:
        # 页面请求：重定向到登录页
        raise RedirException()
    return user


def require_admin(user=Depends(require_user)):
    """仅管理员可访问（API 调用返回 403）。"""
    if not user["is_admin"]:
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


class RedirException(Exception):
    pass


async def redir_exception_handler(request: Request, exc: RedirException):
    return RedirectResponse("/login", status_code=302)


def create_session_cookie(user_id: str) -> str:
    token = new_token(32)
    db.create_session(token, user_id, config.SESSION_TTL_HOURS)
    return token


def request_is_https(request: Request) -> bool:
    """判断当前请求是否走 HTTPS（含反代终止 TLS 的情形）。

    反代转发 ``X-Forwarded-Proto: https`` 时也算 HTTPS —— 否则反代部署下
    Secure Cookie / HSTS 都不会生效。**仅供 Cookie Secure / HSTS 这类
    「误判只会导致功能退化」的场景使用**：它直接读客户端可控的请求头，
    不能用来做安全判定（能用的话就说明「自填 XFP 即可绕过」）。需要安全
    判定时用 `transport_ok_for_sensitive()`。
    """
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "")
    return proto.split(",")[0].strip().lower() == "https"


def _trusted_plaintext_host(host: str) -> bool:
    """明文链路的某一跳是否属于「本机直连」白名单（默认回环网段）。

    本机内部（127.0.0.1 / ::1）不存在中间人，明文可接受；一旦涉及局域网/公网
    地址，明文就等于把凭证摊在别人面前。
    """
    if not host:
        return False
    host = host.strip().split(",")[0].strip()
    if host.startswith("[") and "]" in host:          # [::1]:5678
        host = host[1:host.index("]")]
    elif host.count(":") == 1:                        # 1.2.3.4:5678
        host = host.split(":")[0]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host.lower() == "localhost"
    for raw in config.BACKUP_TRUSTED_PLAINTEXT_HOSTS.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            if addr in ipaddress.ip_network(raw, strict=False):
                return True
        except ValueError:
            continue
    return False


def transport_ok_for_sensitive(request: Request) -> bool:
    """当前请求的链路能否用于「含凭证/口令」的敏感接口。

    判定只看**服务端可信的**协议判定结果，不看原始请求头：

    1. 检查未启用（默认 ``BACKUP_REQUIRE_TLS=0``）→ 放行；启用（``=1``）时
       才继续以下判定；
    2. ``request.url.scheme == "https"`` → 放行。uvicorn 的 proxy 中间件
       **只当直接对端在 ``forwarded_allow_ips``（默认 127.0.0.1）内**才会按
       ``X-Forwarded-Proto`` 改写 scheme，因此这个值既可覆盖「反代终止 TLS」，
       又不会被客户端伪造；
    3. 否则明文：直接对端是本机回环（本机自用，无中间人）→ 放行；
    4. 其余一律拒绝。

    ⚠️ 不要改成读 ``X-Forwarded-Proto`` 头来判断：该头由客户端完全可控，
    局域网里直连并自填 ``X-Forwarded-Proto: https`` 就能绕过本检查（而
    ``request_is_https()`` 因为要兼容旧行为是读头的，**不能**拿来做安全判定）。
    反代部署若没配 ``FORWARDED_ALLOW_IPS``，启用后会把合法 HTTPS 请求误判成
    明文 → 报错引导配置，方向是安全的（误拒而非误放）——也正因为无法从
    容器内自证外层 TLS，本检查默认关闭、仅作显式加固项。
    """
    if not config.BACKUP_REQUIRE_TLS:
        return True
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else ""
    return bool(peer) and _trusted_plaintext_host(peer)


def require_secure_transport(request: Request) -> None:
    """敏感接口（含凭证/口令的备份导出导入）的传输层守卫。

    仅当 ``BACKUP_REQUIRE_TLS=1``（默认关）时才会真正拦截。不满足时抛 400
    并给出可执行的修复建议，而不是静默放行——这条链路一旦明文，加密口令
    与整份凭证备份同时暴露，后续所有加密都白做。
    """
    if transport_ok_for_sensitive(request):
        return
    raise HTTPException(400, (
        "当前是明文 HTTP 链路（非本机访问），导入/导出备份已被拒绝："
        "请求体含口令、响应体含全部账号凭证，明文传输等同于凭证外泄。"
        "请改用 HTTPS 访问本服务：配置 TLS_CERTFILE/TLS_KEYFILE 直接开 TLS，"
        "或在前置反代做 TLS 终止——后者还需让 uvicorn 信任该反代"
        "（设 FORWARDED_ALLOW_IPS），否则协议判定不会生效。"
        "确认链路已由外层加密后，可设 BACKUP_REQUIRE_TLS=0 关闭此检查"
    ))


def set_session_cookie(resp, token: str, request: Request):
    """下发会话 Cookie。

    ``Secure`` 按配置决定：``COOKIE_SECURE=auto``（默认）时仅当本次请求是
    HTTPS 才加，避免明文部署下浏览器不回传 Cookie 导致登录失效。
    """
    secure = config.COOKIE_SECURE
    if config.COOKIE_SECURE_AUTO:
        secure = request_is_https(request)
    resp.set_cookie(SESSION_COOKIE, token, httponly=True,
                    samesite="lax", secure=secure,
                    max_age=config.SESSION_TTL_HOURS * 3600)
    return resp
