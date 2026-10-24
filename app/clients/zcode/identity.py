"""上游请求头构造 —— 身份头（pio 头集）与追踪头。

官方客户端对上游发的每个请求都携带一组 companion 头（指纹层），缺失或形状
不对都会提高 WAF 关注度。此处按序复刻：

    HTTP-Referer, User-Agent, X-ZCode-App-Version, X-Title, X-ZCode-Agent,
    X-Platform, X-Release-Channel, X-Client-Language, X-Client-Timezone,
    X-Os-Category, X-Os-Version, X-Device-Mid

有账号时 ``X-Platform`` / ``X-Device-Mid`` / 语言 / 时区取自该号 DeviceProfile
（一号一台），无账号路径回退全局伪装常量。

**通道差异**（关键，误发会触发上游 3012 "unusual activity"）：
  - Plan 通道（JWT）：只发 ``x-request-id`` / ``x-zcode-session-type`` /
    ``x-zcode-trace-id`` 三个追踪头；
  - API Key 通道：额外发 ``x-query-id`` / ``x-session-id``。
"""
import re
import uuid

from . import constants
from .fingerprint import DeviceProfile

# 打印可见 ASCII 门（官方 bundle 同款）：任何头值不含此形态即丢弃该头
_ASCII_PRINTABLE = re.compile(r"^[\x20-\x7e]+$")


def _clean(value) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    return v if v and _ASCII_PRINTABLE.match(v) else None


def identity_headers(profile: DeviceProfile | None = None,
                     app_version: str | None = None) -> dict:
    """构造完整身份头（保持官方字段顺序）。

    ``profile`` 为 None 时使用全局伪装常量（darwin-arm64），仅供无账号路径
    （billing 自检 / 验证码配置拉取）使用。``app_version`` 覆盖
    ``X-ZCode-App-Version``（preview 版本探测时与 URL 参数保持一致）。
    """
    if profile is None:
        plat_arch = constants.CLIENT_PLATFORM.split("-")
        plat = plat_arch[0]
        arch = plat_arch[1] if len(plat_arch) > 1 else "arm64"
        os_version = None
        language = "zh-CN"
        timezone = "Asia/Shanghai"
        device_mid = None
    else:
        plat, arch = profile.platform, profile.arch
        os_version = profile.os_version
        language = profile.language
        timezone = profile.timezone
        device_mid = profile.device_mid

    headers: dict = {
        "HTTP-Referer": constants.HTTP_REFERER,
        "User-Agent": constants.USER_AGENT,
        "X-ZCode-App-Version": app_version or constants.CLIENT_APP_VERSION,
        "X-Title": constants.BILLING_TITLE,
        "X-ZCode-Agent": constants.X_ZCODE_AGENT,
        "X-Platform": f"{plat}-{arch}",
        "X-Release-Channel": constants.RELEASE_CHANNEL,
    }
    for name, value in (("X-Client-Language", language),
                        ("X-Client-Timezone", timezone),
                        ("X-Os-Category", _os_category(plat)),
                        ("X-Os-Version", os_version),
                        ("X-Device-Mid", device_mid)):
        cleaned = _clean(value)
        if cleaned:
            headers[name] = cleaned
    return headers


def _os_category(platform: str) -> str:
    if platform in ("darwin", "macos"):
        return "macos"
    if platform in ("win32", "windows"):
        return "windows"
    return "linux"


def billing_headers(token: str, profile: DeviceProfile | None = None,
                    extra: dict | None = None,
                    app_version: str | None = None) -> dict:
    """billing 族（balance/current/preview/claim）请求头。

    ``Authorization: Bearer <JWT>``；每次请求全新 ``x-request-id``。
    ``app_version`` 覆盖 ``X-ZCode-App-Version``（preview 版本探测用）。
    """
    headers = {
        "Content-Type": "application/json",
        **identity_headers(profile, app_version=app_version),
        "Authorization": f"Bearer {token}",
        "x-request-id": str(uuid.uuid4()),
    }
    if extra:
        headers.update(extra)
    return headers


def api_key_headers(api_key: str, profile: DeviceProfile | None = None) -> dict:
    """API Key 回退通道请求头（免验证码）。"""
    headers = {
        "Content-Type": "application/json",
        **identity_headers(profile),
        "x-api-key": api_key,
    }
    return headers


def plan_trace_headers() -> dict:
    """Plan 通道追踪头：只发三个（多发 x-query-id / x-session-id 会触发 3012）。"""
    return {
        "x-request-id": str(uuid.uuid4()),
        "x-zcode-session-type": "main",
        "x-zcode-trace-id": str(uuid.uuid4()),
    }


# Start Plan（messages）通道：与官方 CLI「着装形态」逐项对齐（参考项目
# D:\data\users\zhuangjie\Downloads\xfs\zcode 的 startHeaders 实证可用）。
# 与 billing 头的差异点：
#   - **不带 X-Device-Mid**（官方 messages 不带；设备号进 body 的 metadata）；
#   - X-Title 为 ``Z Code@cli``、X-Release-Channel 为 ``production``；
#   - User-Agent 带 ai-sdk 后缀；
#   - 多 ``x-zcode-query-source: main_turn``；
#   - **不带验证码头**（着装正确的请求不会被挑战；验证码只用于 claim）。
def plan_source_headers(profile: DeviceProfile | None = None) -> dict:
    plat, arch = ((profile.platform, profile.arch) if profile
                  else ("win32", "x64"))
    os_ver = (profile.os_version if profile else None) or "10.0.26200"
    language = (profile.language if profile else None) or "zh-CN"
    timezone = (profile.timezone if profile else None) or "Asia/Shanghai"
    return {
        "content-type": "application/json",
        "anthropic-version": constants.ANTHROPIC_VERSION,
        "HTTP-Referer": constants.HTTP_REFERER,
        "User-Agent": f"ZCode/{constants.CLIENT_APP_VERSION} ai-sdk/anthropic/3.0.81",
        "X-ZCode-App-Version": constants.CLIENT_APP_VERSION,
        "X-Title": "Z Code@cli",
        "X-Release-Channel": "production",
        "X-Client-Language": _clean(language) or "unknown",
        "X-Client-Timezone": _clean(timezone) or "unknown",
        "X-ZCode-Agent": constants.X_ZCODE_AGENT,
        "X-Platform": f"{plat}-{arch}",
        "X-Os-Category": _os_category(plat),
        "X-Os-Version": os_ver,
        **plan_trace_headers(),
        "x-zcode-query-source": "main_turn",
    }


def api_key_trace_headers() -> dict:
    """API Key 通道追踪头：额外带 x-query-id / x-session-id。"""
    return {
        **plan_trace_headers(),
        "x-query-id": str(uuid.uuid4()),
        "x-session-id": str(uuid.uuid4()),
    }
