"""Loomy（讯飞）协议常量与账号域 HMAC-SHA1 签名。

三方参考：magpie-community/plugins ``packages/loomy`` 0.1.x（index.mjs），
其请求形态移植自 aimod-cc/agent2api ``providers/loomy``。

三个平面（agent2api endpoints.rs）：

- **账号域** ``https://account.xfinfr.com``：短信登录两步
  （``/login/phone/sendMsgCode`` → ``/login/phone/checkCode``），每个请求都带
  客户端 HMAC-SHA1 签名头（九段 ``\\n`` 拼接待签串，AK/SK 为客户端内置常量——
  这是客户端指纹复现，不是安全边界）；
- **积分网关** ``https://loomyad.xunfei.cn``：``/api/v1/points/first-login``
  （每日赠送刷新=签到）、``/api/v2/points/records``（双积分钱包）、
  ``/api/v1/models``；
- **聊天网关** 同积分网关：``/api/v1/chat/completions``（OpenAI 形态）。

会话形态：**双头**（``token`` + ``Authorization: Bearer``，两个网关偏好的头名
不同，客户端两个都发，我方照做）。session 有效期 14 天，**无续期接口**——
业务码 ``020002`` / ``100002`` 表示登录态失效，需重新短信登录或粘贴。
"""
import base64
import hashlib
import hmac
import json
import re
import uuid
from urllib.parse import quote

# ── 域名与客户端常量（与 magpie/agent2api 同名环境变量，缺省一致）──────────
XFYUN_BASE = "https://account.xfinfr.com"
POINTS_BASE = "https://loomyad.xunfei.cn"

ACCESS_KEY_ID = "2thryby66wxi53sk"
ACCESS_KEY_SECRET = "zsak6eadrbawz683wf5r3m2snrwj868r"
APP_ID = "GM3LOOMY"

MODEL_BASE = f"{POINTS_BASE}/api/v1"

# ── 业务码 ──────────────────────────────────────────────────────────────────
OK = "000000"
AUTH_CODES = ("020002", "100002")     # 登录态失效（账号域/积分网关两套口径）

SESSION_TTL = 14 * 24 * 3600          # 客户端请求的 session 有效期（14 天）

TIMEOUT = 20

# 静态模型（2026-10-16 实抓 /api/v1/models 的 chat 模型；登录后以实时目录为准，
# 静态表只保证首次登录前选择器可用）。名称含展示倍率。
STATIC_MODELS = (
    "DeepSeek-V4.1-Flash", "deepseek-v4-flash-0731", "MiniMax-M3",
    "Kimi-k2.6", "qwen-3.8-max", "GLM-5.3-Flash", "qwen3.8-flash",
    "spark-x", "mimo-v2.5", "auto",
)


# ── 账号域签名（agent2api sign.rs，源自客户端 electron/xfyun/sign.js）──────
def _escape_segment(segment: str) -> str:
    """OAuth 1.0 形态的百分号转义（``!'()*`` 转大写 %XX）。"""
    return quote(str(segment), safe="").replace(
        "!", "%21").replace("'", "%27").replace("(", "%28").replace(
        ")", "%29").replace("*", "%2A")


def escaped_path(path: str) -> str:
    """逐段转义的请求路径（首尾斜杠归一）。"""
    clean = path if path.startswith("/") else f"/{path}"
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean[:-1]
    return "/".join(_escape_segment(seg) for seg in clean.split("/"))


def content_md5(body_string: str) -> str:
    """请求体的 base64 MD5；空体返回空串（不参与头）。"""
    if not body_string:
        return ""
    return base64.b64encode(hashlib.md5(body_string.encode("utf-8")).digest()).decode()


def _utc_date_string() -> str:
    """RFC 7231 形态的 GMT 时间（邮件式，如 ``Thu, 06 Nov 2026 04:00:00 GMT``）。

    用strftime %a/%b 依赖 C locale 的英文星期/月份名；显式用元组映射避免
    容器 locale 非英文时输出中文（上游按 RFC 7231 校验）。
    """
    from email.utils import formatdate
    return formatdate(usegmt=True)


def sign_headers(method: str, path: str, body_string: str) -> dict:
    """账号域请求签名头：九段待签串 HMAC-SHA1。

    九段 = METHOD、转义路径、空段（query 占位）、Content-MD5、Content-Type、
    Date、Nonce、空（signed headers）、空（canonicalized headers）——末两段
    恒空（对齐 magpie signHeaders 与 fake.mjs 的重签校验）。
    """
    md5 = content_md5(body_string)
    date = _utc_date_string()
    nonce = str(uuid.uuid4())          # 带连字符，与客户端一致
    string_to_sign = "\n".join([
        method.upper(), escaped_path(path), "", md5,
        "application/json", date, nonce, "", "",
    ])
    digest = hmac.new(ACCESS_KEY_SECRET.encode("utf-8"),
                      string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode()
    headers = {
        "Authorization": f"account {ACCESS_KEY_ID}:{signature}",
        "Date": date,
        "Nonce": nonce,
        "Content-Type": "application/json",
    }
    if md5:
        headers["Content-MD5"] = md5
    return headers


# ── 积分网关请求形态 ────────────────────────────────────────────────────────
def token_headers(session: str, body: dict | None = None) -> dict:
    """积分/模型/聊天网关的双头会话（token + Bearer）。

    带 body 时 Content-Type 必须 **charset=utf-8**：上游对无 charset 的 body
    按 GBK 解码，中文内容会乱码（magpie 注释 load-bearing）。
    """
    headers = {"token": session, "Authorization": f"Bearer {session}"}
    if body is not None:
        headers["Content-Type"] = "application/json;charset=utf-8"
    return headers


def make_base(traceid: str = "") -> dict:
    """账号域请求体外的 ``base`` 信封（客户端 _makeBase() 同款）。"""
    tid = traceid or uuid.uuid4().bytes.hex()[:32]
    return {
        "appid": APP_ID,
        "modelid": "Web",
        "version": "1.0.0",
        "devid": "web",
        "ua": "Loomy|Desktop|Electron|macOS",
        "traceid": tid,
    }


def login_body(param: dict) -> dict:
    """账号域登录请求体：``{"base": …, "param": {…}}``。"""
    return {"base": make_base(), "param": param}


# ── 解析工具 ────────────────────────────────────────────────────────────────
def code_of(payload: dict) -> str:
    """业务码（恒字符串化去空白；缺省空串）。"""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("code") or "").strip()


def message_of(payload: dict) -> str:
    """上游可读消息（desc 优先，message 兜底）。"""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("desc") or payload.get("message") or "").strip()


def normalize_phone(raw: str) -> str | None:
    """手机号归一（客户端 login.rs 同款）：去空白/连字符/+86/86 前缀。"""
    trimmed = str(raw or "").replace(" ", "").replace("-", "")
    digits = trimmed
    if digits.startswith("+86"):
        digits = digits[3:]
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if len(digits) == 11 and digits[0] == "1" and digits[1] in "3456789" \
            and digits.isdigit():
        return digits
    return None


def mask_phone(phone: str) -> str:
    """手机号脱敏（``138****8000``）；过短原样返回。按字符切，防多字节截断。"""
    chars = list(str(phone or ""))
    if len(chars) < 7:
        return str(phone or "")
    return f"{''.join(chars[:3])}****{''.join(chars[-4:])}"


def split_rate_suffix(name: str) -> tuple[str, str]:
    """拆显示名尾部的积分倍率：``DeepSeek V4.1 Flash (x2.0)`` → ``(名称, 'x2.0')``。

    全角括号同办；括号内容不是倍率形态（如 ``(免费)``）时整体返回。
    """
    trimmed = str(name or "").rstrip()
    for close, open_ in ((")", "（"), ("）", "（")):
        if close == ")":
            open_ = "("
        if not trimmed.endswith(close):
            continue
        body = trimmed[:-1]
        at = body.rfind(open_)
        if at < 0:
            continue
        inner = body[at + 1:].strip().lower()
        if len(inner) > 1 and inner.startswith("x") and inner[1:].replace(".", "", 1).isdigit():
            return (body[:at].rstrip() or trimmed, inner)
        break
    return (trimmed, "")


def dumps(body: dict) -> str:
    """账号域签名体序列化：签名必须覆盖发出的确切字节，只序列化一次。"""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


# ── 聊天请求体适配（Loomy 客户端自身的两种改写）─────────────────────────────
def fold_reasoning(body: dict) -> bool:
    """reasoning 档位折叠：上游只认 low/medium/high，宽档并档、未知剔除。

    ``reasoning_effort`` 与 ``reasoning.effort`` 两处都处理；就地修改。
    """
    changed = False

    def fold(value):
        if value in ("minimal", "low"):
            return "low"
        if value == "medium":
            return "medium"
        if value in ("high", "max"):
            return "high"
        return None

    if isinstance(body.get("reasoning_effort"), str):
        folded = fold(body["reasoning_effort"])
        if folded != body["reasoning_effort"]:
            if folded:
                body["reasoning_effort"] = folded
            else:
                body.pop("reasoning_effort", None)
            changed = True
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
        folded = fold(reasoning["effort"])
        if folded != reasoning["effort"]:
            if folded:
                reasoning["effort"] = folded
            else:
                reasoning.pop("effort", None)
            changed = True
    return changed


def prefers_tag_format(model: str) -> bool:
    """该模型是否要把图片转成 ``<image_base64>`` 标记。

    判据是**上游目录 /api/v1/models 自己声明的 vision 位**，不是模型名
    （2026-10-17 Agent2API 修正的同款口径，magpie loomy 0.1.4 亦然）：
    `DeepSeek-V4.1-Flash` 声明 vision，保持标准 image_url（图片按视觉 token
    计费、与 base64 长度无关）；按名字一把抓会把它误转成几十万字符的
    base64 文本塞进 prompt（「切到 Loomy 上下文翻倍」）。
    目录里有这条记录 → 按声明的图片输入位取反；查不到（本进程还没拉过
    目录 / 模型已下线）→ 回落旧的模型名字面量判据，冷启动不静默改变
    转发形态。
    """
    wire = str(model or "").strip().lower()
    if not wire:
        return False
    supported = _SUPPORTS_IMAGES.get(wire)
    if supported is not None:
        return not supported
    return _legacy_prefers_tag_format(wire)


#: 上游目录 id（小写）→ 是否声明图片输入；client.fetch_models 刷新（进程内，
#: 目录是平台全局的，与账号无关）
_SUPPORTS_IMAGES: dict[str, bool] = {}


def remember_catalog_supports_images(rows) -> None:
    """client.fetch_models 拉到目录后回填能力表。"""
    table: dict[str, bool] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or "").strip()
        if not mid:
            continue
        caps = row.get("capabilities")
        caps = caps if isinstance(caps, dict) else {}
        mods = caps.get("input_modalities")
        mods = [str(m).strip().lower() for m in mods] if isinstance(mods, list) else []
        # vision 位与 input_modalities 双读，防一端缺失时静默丢能力
        table[mid.lower()] = bool(caps.get("vision")) or ("image" in mods)
    if table:
        _SUPPORTS_IMAGES.clear()
        _SUPPORTS_IMAGES.update(table)


def _legacy_prefers_tag_format(model: str) -> bool:
    """旧判据（模型名里含 deepseek）：目录查不到这个模型时兜底。

    magpie loomy 0.1.4 的字面判据还带一条**排除项**（index.mjs L245-249
    prefersTagFormat）：``/v4[.-]1(?![0-9])/`` 命中则不转——``DeepSeek-V4.1-Flash``
    收标准 image_url 分段，目录没拉到时也不能按名字误转成 base64 标记
    （转了会被当纯文本塞进 prompt）；负向先行保证 v4.10 这类后续编号
    不被误排除。
    """
    wire = str(model or "").lower()
    if "deepseek" not in wire:
        return False
    return not re.search(r"v4[.-]1(?![0-9])", wire)


def _image_tag(part: dict) -> str | None:
    kind = str(part.get("type") or "").strip().lower()
    if kind not in ("image_url", "input_image"):
        return None
    image_url = part.get("image_url")
    url = image_url if isinstance(image_url, str) else (image_url or {}).get("url")
    if isinstance(url, str) and url.startswith("data:"):
        return f"<image_base64>{url}</image_base64>"
    return None


def rewrite_images_to_tags(body: dict) -> int:
    """data-URI 图片转 ``<image_base64>`` 标记并并入相邻文本（就地修改）。

    返回转换数。倒序遍历：删除/插入不移位未处理的分段。
    """
    converted = 0
    for message in body.get("messages") or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for i in range(len(content) - 1, -1, -1):
            part = content[i]
            if not isinstance(part, dict):
                continue
            tag = _image_tag(part)
            if not tag:
                continue
            del content[i]
            prev = content[i - 1] if i > 0 else None
            if isinstance(prev, dict) and prev.get("type") == "text" \
                    and isinstance(prev.get("text"), str):
                prev["text"] += f"\n{tag}"
            elif isinstance(content[i], dict) and content[i].get("type") == "text":
                content[i]["text"] = f"{tag}\n{content[i]['text']}"
            else:
                content.insert(i, {"type": "text", "text": tag})
            converted += 1
    return converted


def adapt_chat_body(payload: dict) -> None:
    """把调用方发来的 OpenAI body 整成 Loomy 客户端自己的出站形态。"""
    try:
        fold_reasoning(payload)
        if prefers_tag_format(payload.get("model")):
            rewrite_images_to_tags(payload)
    except Exception:  # noqa: BLE001 - 适配失败不拦截转发（magpie 同款容错）
        pass
