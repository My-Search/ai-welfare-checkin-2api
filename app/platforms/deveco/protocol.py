"""DevEco Code（华为）协议常量与纯逻辑工具（无网络/无 IO）。

协议来源：magpie-community/plugins ``packages/deveco/index.mjs``（0.1.9，基于
DevEco Code ``0.3.1-stable`` 实测）。这里只放与 IO 无关的规则：

- DevEco Code 自己的 30 位 id 形状（``ses_``/``msg_`` + 12 位 hex + 14 位
  base62）；华为会对超过 32 位的 ``Session-Id`` / ``X-DevEco-Task`` 回 400。
- 会话/任务亲和：同一个对话开头（首条 user 消息及之前）映射同一个
  ``Session-Id``，同一轮用户消息（含其工具步骤）映射同一个 ``X-DevEco-Task``。
- 账号停用识别：华为只在文案里说明封禁与恢复时间（无固定状态码/字段），
  按文案正则提取并把恢复时间按北京时间解析。
- 模型清单（``/codeGenie/modelConfig``）到模型行的映射（推理开关、默认
  reasoning_effort、输入模态、上下文/输出上限、黑名单排除）。
"""
import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# 端与常量
# ---------------------------------------------------------------------------
STUDIO = "https://cn.devecostudio.huawei.com"
MAAS_BASE = f"{STUDIO}/sse/codeGenie/maas/v2"
CHAT_PATH = "/sse/codeGenie/maas/v2/chat/completions"
NO_STREAM_CHAT_PATH = "/sse/codeGenie/maas/v2/no-stream/chat/completions"
MODEL_CONFIG_PATH = (
    "/codeGenie/modelConfig?localVersion=0&pluginVersion=CLI.0.3.1-stable")
CREDIT_QUERY_PATH = "/codeGenie/credit/query"
USAGE_QUOTA_PATH = "/sse/codeGenie/queryUsageQuota"
EXIT_QUEUE_PATH = "/sse/codeGenie/exitSessionQueue"
TEMP_TOKEN_CHECK_PATH = "/authrouter/auth/api/temptoken/check"
JW_TOKEN_CHECK_PATH = "/authrouter/auth/api/jwToken/check"
LOGIN_APPLY_PATH = "/console/DevEcoIDE/apply"

CLIENT_VERSION = "0.3.1-stable"
APP_ID = "1008"
ACCESS_TTL_SECONDS = 30 * 60
REFRESH_LEAD_SECONDS = 5 * 60
LOGIN_FLOW_TTL_SECONDS = 10 * 60
# DevEco Code 自己的登录回调端口（按序尝试；服务端部署只需展示首个标准端口）
PORTS = (10101, 34567, 34568, 34569, 34570)
PRODUCT_AGREEMENT_VERSION = "1"

AUTH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "accept-language": "zh-CN",
}

#: DevEco Code 拒绝服务的欧洲时区（region-policy.ts 同款清单）。
EUROPEAN_TIMEZONES = frozenset({
    "Atlantic/Azores", "Atlantic/Canary", "Atlantic/Faroe", "Atlantic/Faeroe",
    "Atlantic/Madeira", "Atlantic/Reykjavik", "Arctic/Longyearbyen",
    "Atlantic/Jan_Mayen", "Africa/Ceuta", "Asia/Nicosia", "Asia/Famagusta",
    "America/Cayenne", "America/Guadeloupe", "America/Marigot",
    "America/Martinique", "America/Miquelon", "America/St_Barthelemy",
    "Indian/Kerguelen", "Indian/Mayotte", "Indian/Reunion",
    "Pacific/Gambier", "Pacific/Marquesas", "Pacific/Noumea",
    "Pacific/Tahiti", "Pacific/Wallis", "Antarctica/DumontDUrville",
    "America/Danmarkshavn", "America/Nuuk", "America/Godthab",
    "America/Scoresbysund", "America/Thule", "America/Aruba",
    "America/Curacao", "America/Kralendijk", "America/Lower_Princes",
    "America/Anguilla", "America/Cayman", "America/Grand_Turk",
    "America/Montserrat", "America/Tortola", "Atlantic/Bermuda",
    "Atlantic/South_Georgia", "Atlantic/Stanley", "Atlantic/St_Helena",
    "Indian/Chagos", "Pacific/Pitcairn", "Antarctica/Rothera",
    "Antarctica/Troll", "Asia/Yerevan", "Asia/Baku", "Asia/Tbilisi",
    "Asia/Almaty", "Asia/Aqtau", "Asia/Aqtobe", "Asia/Atyrau", "Asia/Oral",
    "Asia/Qostanay", "Asia/Qyzylorda", "Asia/Anadyr", "Asia/Barnaul",
    "Asia/Chita", "Asia/Irkutsk", "Asia/Kamchatka", "Asia/Khandyga",
    "Asia/Krasnoyarsk", "Asia/Magadan", "Asia/Novokuznetsk",
    "Asia/Novosibirsk", "Asia/Omsk", "Asia/Sakhalin",
    "Asia/Srednekolymsk", "Asia/Tomsk", "Asia/Ust-Nera",
    "Asia/Vladivostok", "Asia/Yakutsk", "Asia/Yekaterinburg",
    "CET", "EET", "WET", "MET", "GB", "GB-Eire", "Eire", "Iceland",
    "Poland", "Portugal", "Turkey", "Asia/Istanbul", "W-SU",
})

MAINLAND_ONLY = (
    "DevEco Code 的模型仅在中国大陆可用，不接受来自欧洲时区的请求。")
CHINA_ACCOUNT_ONLY = "DevEco Code 仅支持中国大陆（CN）的华为账号。"
REAL_NAME = "请先完成该华为账号的实名认证，然后再登录 DevEco Code。"
AGREEMENTS_HINT = (
    "需已在 DevEco Code 中同意产品协议：在 DevEco Studio 中使用过 DevEco Code，"
    "或本机执行过 <code>deveco auth consent --accept</code>。")

# ---------------------------------------------------------------------------
# 时区 / 小工具
# ---------------------------------------------------------------------------
BEIJING_TZ = timezone(timedelta(hours=8))


def european_timezone(tz) -> bool:
    return isinstance(tz, str) and (
        tz.startswith("Europe/") or tz in EUROPEAN_TIMEZONES)


def local_timezone() -> str:
    """尽力读取本机 IANA 时区名（TZ 环境变量 / /etc/timezone / /etc/localtime）。"""
    env = os.environ.get("TZ", "").strip()
    if env:
        return env.lstrip(":")
    for path in ("/etc/timezone",):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                name = fh.read().strip()
            if name:
                return name
        except OSError:
            pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in target:
            return target.split(marker, 1)[1]
    except OSError:
        pass
    return ""


def _js_json(value) -> str:
    """对齐 JS ``JSON.stringify`` 的常用形态（紧凑、非 ASCII 原样）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _js_truthy(value) -> bool:
    """JS 真值语义（注意空对象/空数组在 JS 为真，这里用于结构字段判断）。"""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and value == value
    if isinstance(value, str):
        return value != ""
    return True


# ---------------------------------------------------------------------------
# DevEco Code 原生 id：prefix + "_" + 12 hex + 14 base62（共 30 位）
# ---------------------------------------------------------------------------
B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
ID_SHAPE_SES = re.compile(r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")
ID_SHAPE_MSG = re.compile(r"^msg_[0-9a-f]{12}[0-9A-Za-z]{14}$")


def decode_jwt(token) -> dict:
    """解码 JWT payload（不验签）；失败返回 {}。"""
    part = str(token or "").split(".")
    if len(part) < 2 or not part[1]:
        return {}
    try:
        raw = part[1].replace("-", "+").replace("_", "/")
        raw += "=" * (-len(raw) % 4)
        parsed = json.loads(base64.b64decode(raw).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def is_jwt_shape(raw) -> bool:
    """上游口径：三段点分即视为 JWT 形态（粘贴校验只判这个）。"""
    return isinstance(raw, str) and len(raw.strip().split(".")) == 3


def jwt_from_input(raw) -> str:
    """接受裸 JWT 或 JWT.json 文本（含 ``jwtToken``/``jwt``/``refresh``）。"""
    t = str(raw or "").strip()
    if not t:
        return ""
    if t.startswith("{"):
        try:
            obj = json.loads(t)
        except (ValueError, TypeError):
            return ""
        if isinstance(obj, dict):
            for key in ("jwtToken", "jwt", "refresh"):
                v = obj.get(key)
                if isinstance(v, str):
                    return v.strip()
        return ""
    return t


def jwt_expiry(token) -> float | None:
    """JWT 自带的 exp（秒）；没有/非法返回 None。"""
    exp = decode_jwt(token).get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= 0:
        return None
    return float(exp) / 1000.0 if exp > 1e11 else float(exp)


def _base62(data: bytes) -> str:
    return "".join(B62[b % 62] for b in data)


def id_from(prefix: str, seed: str) -> str:
    """固定种子映射为稳定 DevEco 原生 id（30 位），不同种子不撞。"""
    digest = hashlib.sha256(str(seed).encode("utf-8")).digest()
    return f"{prefix}_{digest[:6].hex()}{_base62(digest[6:20])}"


_id_lock = threading.Lock()
_last_ms = 0
_id_counter = 0


def fresh_id(prefix: str, ms: int | None = None) -> str:
    """按时间递增生成新的 DevEco 原生 id（随机会话/任务 id）。"""
    global _last_ms, _id_counter
    now_ms = int(time.time() * 1000) if ms is None else int(ms)
    with _id_lock:
        if now_ms != _last_ms:
            _last_ms = now_ms
            _id_counter = 0
        _id_counter += 1
        n = (now_ms * 0x1000 + _id_counter) & 0xFFFFFFFFFFFF
    return f"{prefix}_{n:012x}{_base62(os.urandom(14))}"


def opening_of(messages, account) -> str:
    """对话开头指纹：首条 user 消息（含）之前的内容 + 账号种子。

    同一轮 agent 任务的每一步都发送同样的开头，从而共用同一个 Session-Id；
    没有 user 消息返回空串（调用方生成一次性会话）。
    """
    if not isinstance(messages, list):
        return ""
    first = -1
    for i, m in enumerate(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            first = i
            break
    if first < 0:
        return ""
    pairs = []
    for m in messages[: first + 1]:
        role = m.get("role") if isinstance(m, dict) else None
        content = m.get("content") if isinstance(m, dict) else None
        if content is None:
            content = ""
        pairs.append([role, content])
    return f"opening\n{account or ''}\n{_js_json(pairs)}"


def session_of(caller: str) -> str:
    """把调用方会话标识映射为 DevEco 原生 ses_ id（空则新建）。"""
    ident = str(caller or "").strip()
    if not ident:
        return fresh_id("ses")
    if ID_SHAPE_SES.match(ident):
        return ident
    return id_from("ses", ident)


def task_of(session: str, messages) -> str:
    """X-DevEco-Task：同一用户消息（含其工具步骤）稳定，新消息换新。"""
    if not isinstance(messages, list):
        return fresh_id("msg")
    users = [m for m in messages
             if isinstance(m, dict) and m.get("role") == "user"]
    if not users:
        return fresh_id("msg")
    content = users[-1].get("content")
    if content is None:
        content = ""
    seed = f"{session}\n{len(users)}\n{_js_json(content)}"
    return id_from("msg", seed)


# ---------------------------------------------------------------------------
# 账号停用（suspension）：只在文案里说明封禁与恢复时间
# ---------------------------------------------------------------------------
SUSPENDED = re.compile(
    r"account has been (?:temporarily )?suspended"
    r"|(?:账号|账户|帐号|帐户)[^。\n]{0,20}(?:封禁|封停|冻结|暂停使用)",
    re.IGNORECASE)
RESTORED_AT = re.compile(
    r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?")
SUSPEND_HOLD_SECONDS = 24 * 60 * 60
SUSPEND_MAX_SECONDS = 60 * 24 * 60 * 60
SUSPEND_PAST_SECONDS = 10 * 60


def said_in(text) -> str:
    """拒绝/错误正文里华为自己说的那句话（任意 JSON 包装/纯文本）。"""
    raw = str(text if text is not None else "")
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return raw.strip()
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    candidates = (
        err.get("message") if isinstance(err, dict) else None,
        err,
        body.get("message"),
        body.get("msg"),
        body.get("errorMsg"),
    )
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def suspension_of(text, now: float | None = None) -> dict | None:
    """从拒绝文案识别账号停用，返回 ``{said, until}``（until 为 Unix 秒）。"""
    said = said_in(text)[:500]
    if not SUSPENDED.search(said):
        return None
    match = RESTORED_AT.search(said)
    at = None
    if match:
        try:
            year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
            hour, minute = int(match.group(4)), int(match.group(5))
            second = int(match.group(6) or 0)
            at = datetime(year, month, day, hour, minute, second,
                          tzinfo=BEIJING_TZ).timestamp()
        except (ValueError, OverflowError):
            at = None
    now_ts = time.time() if now is None else float(now)
    if at is not None and at > now_ts:
        until = min(at, now_ts + SUSPEND_MAX_SECONDS)
    elif at is not None:
        until = now_ts + SUSPEND_PAST_SECONDS
    else:
        until = now_ts + SUSPEND_HOLD_SECONDS
    return {"said": said, "until": until}


def beijing_time(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), BEIJING_TZ).strftime("%Y-%m-%d %H:%M")


def suspended_words(hold: dict) -> str:
    said = str(hold.get("said") or "")
    until = float(hold.get("until") or 0)
    return (
        f"{said} — 华为已暂停该华为账号使用 DevEco Code 的模型，只有华为可以解除限制。"
        f"在 {beijing_time(until)}（北京时间 / Beijing time）之前不会为该账号发送对话请求；"
        f"重新登录后可立即再试。"
    )


def suspended_reply(hold: dict) -> dict:
    return {
        "error": {
            "type": "permission_error",
            "code": "account_suspended",
            "message": suspended_words(hold),
        }
    }


def suspended_key(jwt: str) -> str:
    """一次登录（JWT）的停用记录键：换新 JWT 重新登录即不再受限。"""
    return hashlib.sha256(str(jwt).encode("utf-8")).hexdigest()[:16]


def hex32() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# 模型清单映射（GET /codeGenie/modelConfig → 模型行）
# ---------------------------------------------------------------------------
MODEL_MODALITIES = frozenset({"text", "audio", "image", "video", "pdf"})


def _js_number(value) -> float | None:
    """尽量对齐 JS ``Number(x)``；无法转数值返回 None（对应 NaN）。"""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return 0.0
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _output_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = re.match(r"^\s*([+-]?\d+)", value)
        return float(m.group(1)) if m else None
    return None


def parse_efforts(raw) -> tuple[list[str], str | None]:
    """解析 ``reasoning_effort`` JSON 串：数组或 ``{level:[], default}``。"""
    if not isinstance(raw, str):
        return [], None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return [], None
    if isinstance(parsed, list):
        return [s for s in parsed if isinstance(s, str) and s], None
    if isinstance(parsed, dict):
        raw_levels = parsed.get("level")
        levels = ([s for s in raw_levels if isinstance(s, str) and s]
                  if isinstance(raw_levels, list) else [])
        default = parsed.get("default")
        return levels, (default if isinstance(default, str) and default in levels else None)
    return [], None


def models_of(body) -> dict[str, dict]:
    """解析模型配置响应，返回 ``{model_id: 模型行}``（保序）。"""
    if (not isinstance(body, dict) or body.get("code") != 200
            or not isinstance((body.get("body") or {}).get("inner_models"), list)):
        raise ValueError("DevEco Code 未返回模型列表")
    groups = body["body"]["inner_models"]
    default_map = {}
    for group in groups:
        if isinstance(group, dict) and _js_truthy(group.get("task_default_model_map")):
            default_map = group.get("task_default_model_map") or {}
    blacklist_raw = default_map.get("blacklist") if isinstance(default_map, dict) else ""
    if not isinstance(blacklist_raw, str):
        blacklist_raw = "" if blacklist_raw is None else str(blacklist_raw)
    excluded = {s.strip() for s in blacklist_raw.split(",") if s.strip()}
    rows: dict[str, dict] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        configs = group.get("model_configs")
        if not isinstance(configs, list):
            continue
        family = group.get("group_name_cn") or group.get("group_name")
        for cfg in configs:
            if not isinstance(cfg, dict):
                continue
            model_id = cfg.get("model_id") if isinstance(cfg.get("model_id"), str) else ""
            if not model_id or model_id in excluded or model_id in rows:
                continue
            reasoning = cfg.get("thinking_mode") == "on"
            tools = cfg.get("tool_call_mode") == "tool_calls"
            raw_inputs = cfg.get("input_modalities")
            inputs = ([m for m in raw_inputs if isinstance(m, str) and m in MODEL_MODALITIES]
                      if isinstance(raw_inputs, list) else [])
            if not inputs:
                inputs = ["text"]
            output = _output_number(cfg.get("output"))
            limit_output = int(output) if output is not None and output > 0 else 8192
            ctx = _js_number(cfg.get("context_window"))
            limit_context = int(ctx) if ctx is not None and ctx != 0 else 32768
            levels, default_effort = parse_efforts(cfg.get("reasoning_effort"))
            has_variants = bool(reasoning and levels)
            row = {
                "id": model_id,
                "name": model_id,
                "context_window": limit_context,
                "limit": {"context": limit_context, "output": limit_output},
                "reasoning": reasoning,
                "tool_call": tools,
                "attachment": "image" in inputs,
                "modalities": {"input": inputs, "output": ["text"]},
                "capabilities": {
                    "reasoning": reasoning,
                    "toolcall": tools,
                    "attachment": "image" in inputs,
                    "input": {m: True for m in inputs},
                    "output": {"text": True},
                },
                "cost": {"input": 0, "output": 0},
            }
            if family:
                row["family"] = family
            if has_variants:
                row["variants"] = {level: {"reasoningEffort": level} for level in levels}
            if reasoning and default_effort:
                row["options"] = {"reasoningEffort": default_effort}
            rows[model_id] = row
    return rows


_known_lock = threading.Lock()
_known_models: dict[str, dict] = {}


def remember_models(rows: dict[str, dict]) -> None:
    """更新进程内“最近一次拉到的模型清单”，供反代注入推理参数。"""
    with _known_lock:
        _known_models.clear()
        _known_models.update(rows or {})


def known_model(model_id: str) -> dict | None:
    with _known_lock:
        row = _known_models.get(str(model_id or ""))
        return dict(row) if isinstance(row, dict) else None


def reset_models_cache() -> None:
    with _known_lock:
        _known_models.clear()