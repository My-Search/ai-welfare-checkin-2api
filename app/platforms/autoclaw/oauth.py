"""AutoClaw 登录：国际版 OAuth（Zai / Google）+ 国内版手机验证码。

国际版 OAuth（参考 Agent2API ``providers/autoclaw/oauth.rs``）：

1. ``POST {userapi}/userapi/overseasv1/oauth-captcha-config`` → 阿里云验证码配置
   （国内版返回 ``enabled: false``，即国内版没有 OAuth）
2. 服务端用真浏览器求解无痕验证（复用 ``zcode.captcha.solve_param``）得到
   ``ali_captcha_verify_param``
3. ``POST .../{zai|google}-oauth-url`` → ``oauth_url``
4. 浏览器登录 → 跳 ``http://localhost:<登记端口>/auth/callback-{zai|google}?code=…&state=…``
   （网页部署收不到 loopback 回调，用户把地址栏链接粘贴回来）
5. ``POST .../{zai|google}-oauth-login`` → access_token / refresh_token

国内版没有 OAuth（上游开关关闭），登录走手机验证码：
``agent-send-code`` → ``agent-login``。
"""
import re
import secrets
import urllib.parse

from ... import config
from ..base import PlatformError, http_request
from .client import signed_auth_headers, userapi_base

CAPTCHA_CONFIG_PATH = "/userapi/overseasv1/oauth-captcha-config"
ZAI_PORTS = (18432, 19654, 19723, 53699)
DEFAULT_ZAI_PORT = 18432

SEND_CODE_PATH = "/userapi/v1/agent-send-code"
# 上游现在把带尾斜杠的路径 307 到无尾斜杠（2026-10 实测），直接用规范路径；
# 下方 _post_signed 仍保留 307/308 跟随兜底。
LOGIN_PATH = "/userapi/v1/agent-login"


def _paths(vendor: str) -> tuple[str, str]:
    if vendor == "google":
        return ("/userapi/overseasv1/google-oauth-url",
                "/userapi/overseasv1/google-oauth-login")
    return ("/userapi/overseasv1/zai-oauth-url",
            "/userapi/overseasv1/zai-oauth-login")


def new_device_id() -> str:
    return secrets.token_hex(32)


def navigate_uri(vendor: str) -> str:
    """官方客户端登记的回调地址。

    Google 按 RFC 8252 接受任意 loopback 端口，因此复用项目已监听的 18080，
    本机部署可以自动接住回调；Zai 只认官方登记的四个端口，仍走 18432
    （网页部署收不到时前端粘贴链接兜底）。
    """
    if vendor == "google":
        return (f"http://127.0.0.1:{config.TRAE_CALLBACK_PORT}"
                "/auth/callback-google")
    return f"http://localhost:{DEFAULT_ZAI_PORT}/auth/callback-zai"


def describe_error(code, upstream_msg: str = "") -> str:
    try:
        code_num = int(code) if code is not None else 0
    except (TypeError, ValueError):
        code_num = 0
    table = {
        631002: "本次登录缺少风控验证（验证码未通过或已过期），请重新点击登录再试一次",
        630014: "风控验证未通过，请重新点击登录再试一次",
        631001: "授权码无效或已过期，请重新点击登录",
        400001: "请求参数有误（登录链路内部错误，请重试）",
        400002: "请求签名校验失败（本机时钟可能有偏差），请校准系统时间后重试",
        630202: "验证码不正确，请检查后重试",
        630101: "获取验证码过于频繁，请稍后再试",
    }
    if code_num in table:
        return table[code_num]
    msg = str(upstream_msg or "").strip()
    if msg:
        return f"登录失败：{msg}"
    return f"登录失败（上游 code={code}）"


def _post_signed(region: str, path: str, body: dict, what: str) -> dict:
    url = f"{userapi_base(region)}{path}"
    post = lambda proxy=False: http_request(
        "POST", url, signed_auth_headers(""), body=body, timeout=25,
        use_env_proxy=proxy)
    resp = post(False)
    status = resp.get("_status") or 200
    # POST 的 307/308 是「保持方法重发」；urllib 不跟随，这里手动跟一跳
    if status in (307, 308) and resp.get("_location"):
        target = urllib.parse.urljoin(url, resp["_location"])
        print(f"[autoclaw-oauth] {what} {status} 重定向 → {target}", flush=True)
        resp = http_request("POST", target, signed_auth_headers(""), body=body,
                            timeout=25)
        status = resp.get("_status") or 200
    # 405：当前网络下直连会被国际站边缘风控拒绝，走系统代理可正常返回
    # （2026-10 实测：同参数直连 405、经代理 200）。仅在 405 时切换，避免
    # 默认把国内站的请求也带去代理。
    if status == 405:
        try:
            via_proxy = post(True)
            if (via_proxy.get("_status") or 200) != 405:
                print(f"[autoclaw-oauth] {what} 直连 405，已改走系统代理", flush=True)
                resp, status = via_proxy, (via_proxy.get("_status") or 200)
        except PlatformError:
            pass
    if status != 200:
        if status == 405:
            raise PlatformError(
                f"{what}被上游边缘风控拒绝（HTTP 405）：请确认服务器能通过代理访问 "
                "AutoClaw 国际站（设置 HTTPS_PROXY 后重启），或改用粘贴凭证")
        raise PlatformError(f"{what}返回 HTTP {status}")
    try:
        code = int(resp.get("code")) if resp.get("code") is not None else 0
    except (TypeError, ValueError):
        code = 0
    if code != 0:
        raise PlatformError(describe_error(code, resp.get("msg") or resp.get("message")))
    return resp


# ---------------------------------------------------------------------------
# 国际版 OAuth
# ---------------------------------------------------------------------------
def captcha_config(region: str = "intl") -> dict:
    resp = _post_signed(region, CAPTCHA_CONFIG_PATH, {}, "获取风控验证配置")
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    return {
        "enabled": bool(data.get("enabled")),
        "region": str(data.get("region") or ""),
        "prefix": str(data.get("prefix") or ""),
        "sceneId": str(data.get("scene_id") or ""),
        "supplier": str(data.get("captcha_supplier") or ""),
    }


def solve_captcha(config: dict) -> str:
    """服务端过阿里云无痕验证（与 ZCode 共用 captcha_node/solver.js）。"""
    from ..zcode.protocol import captcha as zcode_captcha
    try:
        return zcode_captcha.solve_param(
            config.get("sceneId", ""), config.get("region", ""),
            config.get("prefix", ""))
    except zcode_captcha.CaptchaError as e:
        raise PlatformError(f"风控验证码求解失败：{e}")


def request_oauth_url(vendor: str, navigate: str, captcha_param: str,
                      device_id: str, region: str = "intl") -> dict:
    """返回 ``{"oauth_url": ..., "state": ...}``。

    上游在 ``data.state`` 里同时下发本次登录的 state（oauth_url 的 state 参数
    就是它）——落进流程上下文后，loopback 回调可以按 state 精确匹配到账号。
    """
    if not str(captcha_param or "").strip():
        raise PlatformError("缺少风控验证参数，请先完成验证码")
    url_path, _ = _paths(vendor)
    body = {
        "source_id": "autoclaw",
        "device_id": device_id,
        "navigate_uri": navigate,
        "ali_captcha_verify_param": captcha_param.strip(),
    }
    resp = _post_signed(region, url_path, body, f"获取 {vendor} 授权地址")
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    oauth_url = str(data.get("oauth_url") or "").strip()
    if not oauth_url:
        raise PlatformError("上游没有返回授权地址，请重试")
    return {"oauth_url": oauth_url, "state": str(data.get("state") or "").strip()}


def parse_callback(raw_url: str, vendor: str) -> tuple[str, str]:
    """从 loopback 回调链接取 ``(code, state)``。"""
    try:
        parsed = urllib.parse.urlparse(str(raw_url or "").strip())
    except ValueError:
        raise PlatformError("登录回调地址无效")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in ("localhost", "127.0.0.1"):
        raise PlatformError("登录回调地址无效（应为 http://localhost:<端口>/auth/callback-…）")
    expected_path = f"/auth/callback-{vendor}"
    if parsed.path != expected_path:
        raise PlatformError(f"登录回调路径不对（应为 {expected_path}）")
    try:
        port = parsed.port
    except ValueError:
        raise PlatformError("登录回调端口无效")
    if vendor == "zai" and port not in ZAI_PORTS:
        raise PlatformError(f"Zai 回调端口必须是 {ZAI_PORTS} 之一，当前是 {port}")
    params = urllib.parse.parse_qs(parsed.query)
    code = (params.get("code") or [""])[0].strip()
    state = (params.get("state") or [""])[0].strip()
    if not code:
        raise PlatformError("登录回调里没有授权码")
    return code, state


def exchange_code(vendor: str, code: str, state: str, navigate: str,
                  device_id: str, region: str = "intl") -> dict:
    _, login_path = _paths(vendor)
    resp = _post_signed(region, login_path, {
        "source_id": "autoclaw",
        "device_id": device_id,
        "code": code,
        "state": state,
        "navigate_uri": navigate,
    }, f"{vendor} 登录换取凭证")
    try:
        code_num = int(resp.get("code")) if resp.get("code") is not None else 0
    except (TypeError, ValueError):
        code_num = 0
    if code_num != 0:
        print(f"[autoclaw-oauth] {vendor} 换码失败 code={code_num} "
              f"state={(state or '')[:12]}… navigate={navigate}", flush=True)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise PlatformError("登录成功但上游没有返回 access_token")
    credentials = {
        "accessToken": token,
        "refreshToken": str(data.get("refresh_token") or "").strip(),
        "deviceId": device_id,
        "uid": str(data.get("user_id") or "").strip(),
        "region": "intl",
    }
    name = str(data.get("user_name") or "").strip()
    if name:
        credentials["name"] = name
    return credentials


# ---------------------------------------------------------------------------
# 国内版手机验证码
# ---------------------------------------------------------------------------
def normalize_phone(raw: str) -> str:
    digits = re.sub(r"[\s-]", "", str(raw or "").strip())
    if digits.startswith("+86"):
        digits = digits[3:]
    elif digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if re.fullmatch(r"1[2-9]\d{9}", digits or ""):
        return digits
    raise PlatformError("请填写 11 位中国大陆手机号")


def normalize_code(raw: str) -> int:
    text = str(raw or "").strip()
    if re.fullmatch(r"\d{6}", text):
        return int(text)
    raise PlatformError("请填写 6 位数字验证码")


def mask_phone(phone: str) -> str:
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 7 else "***"


def send_code(phone: str, region: str = "cn") -> str:
    digits = normalize_phone(phone)
    device_id = new_device_id()
    resp = _post_signed(region, SEND_CODE_PATH, {
        "phone": digits, "source_id": "autoclaw", "device_id": device_id,
    }, "发送验证码")
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    if not data.get("result"):
        raise PlatformError("验证码发送失败，请稍后重试")
    return device_id


def login_with_code(phone: str, code: str, device_id: str = "",
                    region: str = "cn") -> dict:
    digits = normalize_phone(phone)
    code_num = normalize_code(code)
    device = device_id or new_device_id()
    resp = _post_signed(region, LOGIN_PATH, {
        "phone": digits,
        "code": code_num,          # 上游契约要求 JSON 数字
        "platform": "web",
        "source_id": "autoclaw",
        "device_id": device,
    }, "登录")
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise PlatformError("登录成功但上游没有返回 access_token")
    credentials = {
        "accessToken": token,
        "refreshToken": str(data.get("refresh_token") or "").strip(),
        "deviceId": device,
        "region": "cn",
        "phoneTail": mask_phone(digits),
    }
    return credentials

# ---------------------------------------------------------------------------
# 手机验证码登录端点（上游没有 OAuth；原 routers/oauth_router.py 段）
# ---------------------------------------------------------------------------
from fastapi import APIRouter, Depends, HTTPException          # noqa: E402
from fastapi.concurrency import run_in_threadpool              # noqa: E402
from ...core.auth import require_user                          # noqa: E402

router = APIRouter(prefix="/api/oauth", dependencies=[Depends(require_user)])


@router.post("/autoclaw/sms/send")
async def autoclaw_sms_send(body: dict, user=Depends(require_user)):
    phone = str(body.get("phone") or "").strip()
    try:
        device_id = await run_in_threadpool(send_code, phone, "cn")
    except PlatformError as e:
        raise HTTPException(400, str(e))
    return {"device_id": device_id}


@router.post("/autoclaw/sms/login")
async def autoclaw_sms_login(body: dict, user=Depends(require_user)):
    phone = str(body.get("phone") or "").strip()
    code = str(body.get("code") or "").strip()
    device_id = str(body.get("device_id") or "").strip()
    try:
        credentials = await run_in_threadpool(
            login_with_code, phone, code, device_id, "cn")
    except PlatformError as e:
        raise HTTPException(400, str(e))
    return {"status": "done", "uid": credentials.get("uid", ""),
            "credentials": credentials}
