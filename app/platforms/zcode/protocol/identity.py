"""上游请求头构造 —— 身份头（pio 头集）与追踪头。

官方客户端对上游发的每个请求都携带一组 companion 头（指纹层），缺失或形状
不对都会提高 WAF 关注度。此处按序复刻：

    HTTP-Referer, User-Agent, X-ZCode-App-Version, X-Title, X-ZCode-Agent,
    X-Platform, X-Release-Channel, X-Client-Language, X-Client-Timezone,
    X-Os-Category, X-Os-Version, X-Device-Mid

有账号时 ``X-Platform`` / ``X-Device-Mid`` / 语言 / 时区取自该号 DeviceProfile
（一号一台），无账号路径回退全局伪装常量。

**通道差异**（``x-session-id`` 结论随官方版本演进，勿回退）：
  - 3.14.3 口径：Plan 通道只发 ``x-request-id`` / ``x-zcode-session-type`` /
    ``x-zcode-trace-id`` 三个追踪头（当时实证多发 ``x-session-id`` 会 3012）；
  - 3.16+ 官方每请求带 ``x-session-id``（会话稳定裸 UUID），3.17.2 着装包已
    同步（``plan_source_headers`` / ``api_key_trace_headers`` 均派生稳定值）。
"""
import hashlib
import re
import uuid

from . import constants
from .fingerprint import DeviceProfile

# 打印可见 ASCII 门（官方 bundle 同款）：任何头值不含此形态即丢弃该头
_ASCII_PRINTABLE = re.compile(r"^[\x20-\x7e]+$")

# 裸 UUID 门（官方客户端同款，magpie 插件 sessionOf 逐字对齐）：会话键本身就是
# UUID 时原样（小写）透传，否则由它 sha256 派生一个 v4 形态 UUID
_SESSION_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _uuid_of(seed: str) -> str:
    """sha256(seed) 裁出一个 v4 形态 UUID（上游 magpie 插件 ``uuidOf`` 逐字对齐）：
    同一 seed 恒得同一 UUID；第 3 组首字符钉 ``4``、第 4 组首字符按 variant 位
    取 8-b，与官方客户端派生结果完全一致。"""
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    variant = format((int(h[16], 16) & 0x3) | 0x8, "x")
    return (f"{h[0:8]}-{h[8:12]}-4{h[13:16]}-{variant}{h[17:20]}-"
            f"{h[20:32]}")


def session_uuid(session_key: str = "", device: str = "") -> str:
    """会话键 → 稳定裸 UUID（上游 magpie 插件 ``sessionOf`` 逐字对齐）。

    - 会话键本身是 UUID：原样（小写）透传；
    - 其它会话键（magpie-<hex>、ses_xxx 等）：由 ``"zcode-session\\0" + 键``
      sha256 派生，同一会话恒同值；
    - 无会话键：由设备号派生（``"zcode-session-device\\0" + 设备号``），
      同一台机器恒同值——对齐上游「无会话退设备」的口径。
    """
    own = (session_key or "").strip()
    if own and _SESSION_UUID.match(own):
        return own.lower()
    seed = (f"zcode-session\x00{own}" if own
            else f"zcode-session-device\x00{device or ''}")
    return _uuid_of(seed)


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
    ``X-ZCode-App-Version``（preview 版本探测时与 URL 参数保持一致），
    **UA 同步跟随**——官方客户端 UA 与版本头永远同号，两者漂移会呈现
    「改出来的客户端」画像。未传时维持钉定版本（聊天着装按 3.17.2 校准，
    勿跟版）。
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
        "User-Agent": (f"ZCode/{app_version}" if app_version
                       else constants.USER_AGENT),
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


def query_id_of(messages, session_key: str = "", device: str = "") -> str:
    """按官方 3.17.2 ``queryOf``（magpie 0.1.55）生成 ``x-query-id``。

    官方语义（createModelRequestAttributionHeaders）：**每一「问」一个
    UUID**——最后一条**带文本**的用户消息（非纯 tool_result）开启新一轮，
    其后该轮内模型侧的所有请求（含工具调用回环）共用同一 id。服务端按它
    归因一轮对话；每请求随机会把它变成「每请求一问」的异常画像。
    解析不出轮次（无消息/无文本轮）时不发（上游同款：body 读不出就没有）。
    """
    turn_key = None
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content")
            if isinstance(content, str):
                if content.strip():
                    turn_key = content
            elif isinstance(content, list):
                # 分段数组：只要有一段不是 tool_result 就算文本轮
                texts = [b.get("text") for b in content
                         if isinstance(b, dict) and b.get("type") == "text"]
                if texts and any(t for t in texts if isinstance(t, str) and t.strip()):
                    turn_key = "\n".join(t for t in texts if isinstance(t, str))
    if not turn_key:
        return ""
    # 轮次 UUID：与 session_uuid 同构派生（"zcode-query" 种子 + 轮次键），
    # 同一「问」恒同值；官方是裸随机 UUID，派生值形状一致且轮内稳定。
    seed = f"zcode-query\x00{turn_key}"
    if session_key:
        seed += f"\x00{session_key}"
    if device:
        seed += f"\x00{device}"
    return str(uuid.UUID(hashlib.sha256(seed.encode()).hexdigest()[:32]))


def plan_trace_headers() -> dict:
    """Plan 通道追踪头：``x-request-id`` / ``x-zcode-trace-id`` 每请求全新。

    ``x-session-id`` 不在此处（见 ``plan_source_headers``）：3.14.3 口径曾实证
    多发会触发 3012；3.16+ 官方每请求都带（会话稳定裸 UUID），3.17.2 着装包
    已同步，勿回退为禁发。"""
    return {
        "x-request-id": str(uuid.uuid4()),
        "x-zcode-session-type": "main",
        "x-zcode-trace-id": str(uuid.uuid4()),
    }


# Start Plan（messages）通道：与官方 CLI「着装形态」逐项对齐（参考项目
# D:\data\users\zhuangjie\Downloads\xfs\zcode 与上游 magpie 插件
# packages/zcode 的 startHeaders 实证可用；3.16+ 起官方每请求还带
# x-session-id——会话稳定裸 UUID，见 session_uuid）。
# 与 billing 头的差异点：
#   - **不带 X-Device-Mid**（官方 messages 不带；设备号进 body 的 metadata）；
#   - X-Release-Channel 为 ``production``；
#   - User-Agent 带 ai-sdk 后缀；
#   - 多 ``x-zcode-query-source: main_turn`` 与 ``x-session-id``；
#   - **不带验证码头**（着装正确的请求不会被挑战；验证码只用于 claim）。
# X-Title 口径（0.1.55 上游实证）：3.17.2 的 zcode-protocol-entrypoint 传
# sourceTitle "electron"，app-server 裸跑亦然——``Z Code@electron`` 是桌面端
# 的自我归属；``@cli`` 只属于 zcode 命令行（不发 X-Device-Mid、不带桌面
# prompt 文本），与本插件着装形态不符。故 Plan 通道跟桌面端用 @electron。
def plan_source_headers(profile: DeviceProfile | None = None,
                        session_key: str = "", messages=None,
                        device: str = "") -> dict:
    plat, arch = ((profile.platform, profile.arch) if profile
                  else ("win32", "x64"))
    os_ver = (profile.os_version if profile else None) or "10.0.26200"
    language = (profile.language if profile else None) or "zh-CN"
    timezone = (profile.timezone if profile else None) or "Asia/Shanghai"
    device = (profile.device_mid if profile else None) or device
    headers = {
        "content-type": "application/json",
        "anthropic-version": constants.ANTHROPIC_VERSION,
        "HTTP-Referer": constants.HTTP_REFERER,
        "User-Agent": f"ZCode/{constants.CLIENT_APP_VERSION} ai-sdk/anthropic/3.0.81",
        "X-ZCode-App-Version": constants.CLIENT_APP_VERSION,
        "X-Title": "Z Code@electron",
        "X-Release-Channel": "production",
        "X-Client-Language": _clean(language) or "unknown",
        "X-Client-Timezone": _clean(timezone) or "unknown",
        "X-ZCode-Agent": constants.X_ZCODE_AGENT,
        "X-Platform": f"{plat}-{arch}",
        "X-Os-Category": _os_category(plat),
        "X-Os-Version": os_ver,
        **plan_trace_headers(),
        "x-zcode-query-source": "main_turn",
        # 会话头（3.16+ 官方每请求带）：会话键派生稳定 UUID，无会话退设备——
        # 3.14.3 口径曾实证禁发（3012），勿回退
        "x-session-id": session_uuid(session_key, device),
    }
    # 每轮 x-query-id（0.1.55）：能从请求体读出「问」才发（官方同款语义）
    qid = query_id_of(messages, session_key, device) if messages else ""
    if qid:
        headers["x-query-id"] = qid
    return headers


def api_key_trace_headers(session_key: str = "", device: str = "",
                          messages=None) -> dict:
    """API Key 通道追踪头：额外带 x-query-id / x-session-id。

    ``x-session-id`` 会话稳定（3.16+ 口径）：优先从调用方会话键派生；该通道
    拿不到会话键时退用设备号派生的稳定值（同账号恒同值，不再每请求随机——
    对齐官方「会话内一 UUID」画像）；两者皆缺（无账号上下文的直调）才保留
    每请求随机兜底。``x-query-id`` 每轮稳定（0.1.55 官方 queryOf 语义）：
    传入消息时由最后一条文本用户消息派生（同一问恒同值）；读不出轮次
    （无消息/无文本轮）不发，与官方一致。
    """
    own = (session_key or "").strip()
    if own:
        sid = session_uuid(own, device)
    elif (device or "").strip():
        sid = session_uuid("", device)
    else:
        sid = str(uuid.uuid4())
    out = {
        **plan_trace_headers(),
        "x-session-id": sid,
    }
    qid = query_id_of(messages, session_key, device) if messages else ""
    if qid:
        out["x-query-id"] = qid
    return out
