"""CodeArts（华为云码道）协议常量、华为 SDK-HMAC-SHA256 签名与 DPoP/PKCE。

三方参考：magpie ``packages/codearts``（index.mjs，源自 yuweihao17/codearts
及社区实测）。纯函数无 IO：签名/密钥/规整工具被 client（同步 urllib）与
proxy（异步 httpx）共用。

三个平面：

- **账号域**：华为云 IAM/STS——OAuth PKCE + DPoP（ES256 P-256 的
  ``dpop+jwt`` 证明头），向 STS 换临时 AK/SK/security-token 与 refresh_token
  （**一次性**，轮换语义，刷新只写被刷的那条凭证）；
- **积分/网关域** ``snap-access.cn-north-4.myhuaweicloud.com``：模型/签到/
  统计/聊天，全部请求用临时三元组做 SDK-HMAC-SHA256 签名；
- **开放网关** ``opengw.developer.huaweicloud.com``：每日免费权益
  （gateway/config 模型 + benefit/claim 领取 + tokens/balance 池）。

安全边界：**只签这两个主机**（:data:`SIGNED_HOSTS`）——请求发往别处时在
凭证发出前就拒绝（ refusing to sign ），签名请求不跟随重定向。

聊天计量：网关**只对流式回答计积分**，出站恒 ``stream: true``，调用方要
非流式时由 proxy 折叠回 JSON。每账号最多 3 并发会话（``x-ot-session-id``），
超限业务码 ``TM.00001041``。
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from datetime import datetime, timezone
import urllib.parse
from urllib.parse import quote, urlsplit, parse_qsl

# ── 端点（与 magpie/agent2api 同名常量，缺省一致）────────────────────────────
SNAP_HOST = "https://snap-access.cn-north-4.myhuaweicloud.com"
OPENGW_HOST = "https://opengw.developer.huaweicloud.com"
#: 只给这两个主机签名（host 精确匹配，https 默认端口）
SIGNED_HOSTS = frozenset({
    "snap-access.cn-north-4.myhuaweicloud.com",
    "opengw.developer.huaweicloud.com",
})

SNAP_MODEL_BUILTIN_URL = f"{SNAP_HOST}/v1/model/builtin"
SNAP_STATISTICS_URL = f"{SNAP_HOST}/snap-manager/v1/statistics/plugin"
OPENGW_GATEWAY_CONFIG_URL = f"{OPENGW_HOST}/api/v1/gateway/config"
BENEFIT_BALANCE_URL = f"{OPENGW_HOST}/api/v1/user/tokens/balance"
BENEFIT_CLAIM_URL = f"{OPENGW_HOST}/api/v1/benefit/claim"
BENEFIT_OK = "0000"

AGENT_LIST_URL = f"{SNAP_HOST}/v1/agent-center/agents/useragents?offset=0&limit=100"
AGENT_DETAIL_URL = lambda agent_id: \
    f"{SNAP_HOST}/v1/agent-center/agents/detail?agent_id={quote(str(agent_id), safe='')}"
#: 主智能体（模型清单来源）：账号自己的 build/CodeAgent，兜底固定 id
MAIN_AGENT_ORIGINAL_IDS = ("build", "CodeAgent")
MAIN_AGENT_FALLBACK_ID = "a8bcb36232554267a5142361cc25a393"
AGENT_DETAIL_TRIES = 3
AGENT_CENTER_HEADERS = {"Content-Type": "application/json",
                        "Agent-Type": "AgentCenter", "X-Language": "zh-cn"}
SNAP_EXTRA_HEADERS = {"Agent-Type": "PromptCenter", "X-Language": "zh-cn"}

OPS_DELIVERY_URL = f"{SNAP_HOST}/v1/ops/delivery?channel=IDE"
OPS_CLAIM_URL = f"{SNAP_HOST}/v1/ops/claim"
OPS_CONFIRM_URL = f"{SNAP_HOST}/v1/ops/confirm"
DAILY_CHECKIN_TYPE = "USER_LOGIN"
CLAIMED_STATUSES = ("CLAIMED", "CONFIRMED", "CONSUMED")
CHECKIN_CREDIT_DAYS = 30            # 签到积分自领取日起的有效天数（账本兜底）

# ── OAuth（华为云 STS）───────────────────────────────────────────────────────
PORTAL_AUTHORIZE_BASE = "https://codearts.huaweicloud.com/portal/authorize"
PORTAL_LOGIN_BASE = "https://codearts.huaweicloud.com/portal/login"
STS_TOKEN_ENDPOINT = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
CLIENT_ID = "codearts-agent"
REDIRECT_PATH = "/oauth/callback"
OAUTH_THEME = "2"                   # activeColorTheme.kind: 2 = Dark
OAUTH_LOCALE = "zh-cn"
LOGIN_PLUGIN_NAME = "snap_AIIDE"
LOGIN_PLUGIN_VERSION = "5.2.0"
IAM_HOST = "https://iam.cn-north-4.myhuaweicloud.com"

TIMEOUT = 30
MAX_OUTPUT_TOKENS = 65_536
SESSION_LIMIT_ERROR = "TM.00001041"
SESSION_HEADER = "x-ot-session-id"
ENABLE_THINKING = {"type": "enabled"}
DISABLE_THINKING = {"type": "disabled"}
NO_THINKING = frozenset({"none", "off", "disabled"})

#: 未登录前的静态兜底（实时清单来自 gateway/config + builtin + agent detail）
STATIC_MODELS = (
    "deepseek-v4.1-flash", "glm-5.3-flash", "kimi-k2.6", "openpangu-2.0-flash",
)


def portal_login_result_url(ok: bool) -> str:
    """华为门户自己的登录结果页（回调服务的重定向目标）。"""
    return (f"{PORTAL_LOGIN_BASE}?login_succeed={1 if ok else 0}"
            f"&uri_scheme={CLIENT_ID}&locale={OAUTH_LOCALE}")


#: ticket 兜底通道：粘贴回来的链接可能带门户下发的 ``secret`` 而非 ``code``
#: （登录页界面教用户复制的那个），用它换临时凭据。响应形状与 STS 不同
#: （``{credential:{access,secret,securitytoken,...}}`` + 外层身份），且**不带
#: refresh token** —— 经它落账的账号约一小时后需重新登录（Agent2API
#: login/codearts.rs 实测口径）。
TICKET_URL = f"{SNAP_HOST}/snap-manager/v1/login/ticket"


def is_trusted_redirect(url: str) -> bool:
    """门户第一段回调给的 ``redirect`` 目的地只认华为云自己的站点。

    判定用解析后的 host（``huaweicloud.com.evil.tld`` 骗不过后缀判定之外的
    朴素写法）；不校验就把本服务做成开放重定向。端口不参与判定。
    """
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("https", "http"):
        return False
    host = (parsed.hostname or "").lower()
    return host == "huaweicloud.com" or host.endswith(".huaweicloud.com")


def build_authorize_url(port: int, code_challenge: str, ticket_id: str) -> str:
    """授权页 URL（参数对齐真实 IDE）。

    ``ticket_id`` 是门户回传时的**配对键**（门户把它原样带回调询串，Agent2API
    即以它当 state 用）；``auth_callback_url`` 官方 IDE 额外携带（只给 port
    门户也会自己拼回调地址，两个都带与其对齐）。**不要**额外发 ``state``
    参数 —— 门户不认它，回调里也永远不会出现我们自己造的 state。
    """
    callback_url = f"http://127.0.0.1:{port}{REDIRECT_PATH}"
    return (f"{PORTAL_AUTHORIZE_BASE}?theme={OAUTH_THEME}&locale={OAUTH_LOCALE}"
            f"&uri_scheme={CLIENT_ID}&client_id={CLIENT_ID}&port={port}"
            f"&code_challenge={quote(code_challenge, safe='')}"
            f"&code_challenge_method=SHA-256"
            f"&ticket_id={quote(ticket_id, safe='')}"
            f"&auth_callback_url={quote(callback_url, safe='')}"
            f"&plugin-name={LOGIN_PLUGIN_NAME}&plugin-version={LOGIN_PLUGIN_VERSION}")


# ── 字节工具 ────────────────────────────────────────────────────────────────
def random_hex(n: int) -> str:
    return secrets.token_hex(n)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hmac_sha256_hex(key: str, data: str) -> str:
    return hmac.new(key.encode(), data.encode(), hashlib.sha256).hexdigest()


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


# ── PKCE ────────────────────────────────────────────────────────────────────
def generate_pkce_pair() -> dict:
    """48 字节 base64url verifier + 其 S256 challenge。"""
    verifier = b64url(secrets.token_bytes(48))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    return {"code_verifier": verifier, "code_challenge": challenge}


# ── DPoP（ES256 P-256，dpop+jwt 证明头）─────────────────────────────────────
def _b64url_int(value: int) -> str:
    size = (value.bit_length() + 7) // 8
    return b64url(value.to_bytes(size, "big"))


def _b64url_int_decode(text: str) -> int:
    return int.from_bytes(b64url_decode(text), "big")


def generate_dpop_key_pair() -> dict:
    """生成 ES256（P-256）密钥对，JWK 形态（private 含 d）。"""
    from cryptography.hazmat.primitives.asymmetric import ec
    private_key = ec.generate_private_key(ec.SECP256R1())
    numbers = private_key.private_numbers()
    pub = numbers.public_numbers
    public_jwk = {"kty": "EC", "crv": "P-256",
                  "x": _b64url_int(pub.x), "y": _b64url_int(pub.y)}
    private_jwk = {**public_jwk, "d": _b64url_int(numbers.private_value)}
    return {"private_jwk": private_jwk, "public_jwk": public_jwk}


def sign_dpop_jws(private_jwk: dict, htm: str, htu: str) -> str:
    """签 ``dpop+jwt`` 证明（htm=方法，htu=URL；WebCrypto 的 raw r||s 同构）。"""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    private_key = ec.derive_private_key(_b64url_int_decode(private_jwk["d"]),
                                        ec.SECP256R1())
    header = {"alg": "ES256", "typ": "dpop+jwt",
              "jwk": {k: private_jwk[k] for k in ("kty", "crv", "x", "y")}}
    payload = {"htm": htm, "htu": htu,
               "iat": int(time.time()), "jti": random_hex(32)}
    signing_input = (f"{b64url(json.dumps(header, separators=(',', ':')).encode())}"
                     f".{b64url(json.dumps(payload, separators=(',', ':')).encode())}")
    der = private_key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{b64url(raw)}"


# ── 华为 SDK-HMAC-SHA256 请求签名 ────────────────────────────────────────────
def _rfc3986(text: str) -> str:
    """RFC 3986 严格转义（``!'()*`` 转大写 %XX，与网关校验一致）。"""
    return quote(str(text), safe="").replace("!", "%21").replace("'", "%27") \
        .replace("(", "%28").replace(")", "%29").replace("*", "%2A")


def canonical_query(query: str) -> str:
    """查询串按 (key, value) 排序后逐段转义（重复键各自成对）。"""
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{_rfc3986(k)}={_rfc3986(v)}" for k, v in pairs)


def sdk_date(now: float | None = None) -> str:
    """``20261030T081500Z`` 形态的 X-Sdk-Date。"""
    moment = datetime.fromtimestamp(now if now is not None else time.time(),
                                    tz=timezone.utc)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def is_signed_host_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.netloc in SIGNED_HOSTS


def sign_huawei(ak: str, sk: str, security_token: str, method: str, url: str,
                body: bytes, extra_headers: dict | None = None,
                date_stamp: str | None = None) -> dict:
    """华为云 SDK-HMAC-SHA256 签名：返回除 ``host`` 外待合并的头。

    参与规范请求的头按名排序：host、x-sdk-date、x-sdk-content-sha256、
    x-security-token、调用方附加头（如 ``maas_type``）、非 GET 的
    content-type。待签串三行：算法名、X-Sdk-Date、规范请求的 SHA-256。
    """
    parts = urlsplit(url)
    uri = parts.path or "/"
    if not uri.endswith("/"):
        uri += "/"
    date_stamp = date_stamp or sdk_date()
    payload_hash = sha256_hex(body or b"")

    headers_map = {
        "host": parts.netloc,
        "x-sdk-date": date_stamp,
        "x-sdk-content-sha256": payload_hash,
        "x-security-token": security_token,
    }
    for key, value in (extra_headers or {}).items():
        headers_map[str(key).lower()] = str(value)
    if method.upper() != "GET":
        headers_map.setdefault("content-type", "application/json")

    signed = sorted(headers_map)
    canonical_request = "\n".join([
        method.upper(), uri, canonical_query(parts.query),
        "\n".join(f"{k}:{headers_map[k]}" for k in signed),
        "", ";".join(signed), payload_hash,
    ])
    canonical_hash = sha256_hex(canonical_request.encode())
    string_to_sign = f"SDK-HMAC-SHA256\n{date_stamp}\n{canonical_hash}"
    signature = hmac_sha256_hex(sk, string_to_sign)
    headers_map["authorization"] = (
        f"SDK-HMAC-SHA256 Access={ak},"
        f"SignedHeaders={';'.join(signed)},Signature={signature}")
    return {k: v for k, v in headers_map.items() if k != "host"}


# ── 刷新判定 ────────────────────────────────────────────────────────────────
#: STS 拒绝刷新且不可恢复：token 过期 / 一次性 token 已被消费
DEAD_REFRESH_RE = re.compile(
    r"ExpiredRefreshToken|STS5\.1806|invalid refresh token|refresh token has been used",
    re.IGNORECASE)


def is_dead_refresh_token(text: str) -> bool:
    return bool(DEAD_REFRESH_RE.search(str(text or "")))


# ── 福利（免费额度）模型 ────────────────────────────────────────────────────
#: 已知免费模型的兜底清单（magpie ``BENEFIT_MODEL_FALLBACK``，index.mjs
#: L262-267）。**带日期的 id 才是注册的免费模型**（实测：带 benefit 头
#: ``deepseek-v4-flash-0731`` 走免费池 200，裸 ``deepseek-v4-flash`` 是另一个
#: 付费模型，带这个头反而被 ``InferHub.4005.200`` 拒），照发不动。
BENEFIT_MODEL_FALLBACK = (
    "glm-5.3-flash", "deepseek-v4.1-flash", "deepseek-v4-flash-0731",
    "deepseek-v4-pro-0813",
)
#: benefit 头被拒的判据（magpie signedFetch L1862）：``InferHub.4004.200`` =
#: 该账号当天没有这条免费权益（no benefit），``4005`` = 该模型不吃这个头；
#: 也收 ``benefit not found`` 文本兜底。
BENEFIT_ERROR_RE = re.compile(r"InferHub\.400[45]\.200|benefit not found",
                              re.IGNORECASE)
#: 领取被拒后的重试窗口（magpie ``CLAIM_RETRY_MS``）：当天一次，失败一小时后再试
CLAIM_RETRY_SECONDS = 60 * 60

# 账号级福利状态（进程内，与 loomy constants._SUPPORTS_IMAGES 同款纪律）：
# 「哪些模型吃免费池」是**每个账号自己的答案**（账号间不共享，magpie
# index.mjs L268-273），兜底清单只在账号的 gateway/config 还没读到时顶用。
# 可重入锁：remember_*/note_* 内部会再调 _benefit_entry 取条目。
_BENEFIT_LOCK = threading.RLock()
_CLAIM_LOCK = threading.Lock()
#: 种子（账号恒定身份）→ {"benefit": set|None, "regular": set|None,
#: "no_benefit": set, "claim": {"day","ok","at"}|None}
#: benefit/regular 为 None = 该账号的对应清单还没读到过（判据回落兜底表）。
_BENEFIT_STATE: dict[str, dict] = {}


def benefit_seed(cred: dict) -> str:
    """账号福利状态的种子：跨刷新恒定的身份优先（session_id 一注册就定死，
    AK/SK 每小时轮换），缺失时逐级回落。"""
    for key in ("session_id", "user_id", "domain_id", "uid", "access_key_id"):
        value = str((cred or {}).get(key) or "").strip()
        if value:
            return value
    return "codearts"


def _benefit_entry(seed: str) -> dict:
    with _BENEFIT_LOCK:
        entry = _BENEFIT_STATE.get(seed)
        if entry is None:
            entry = {"benefit": None, "regular": None,
                     "no_benefit": set(), "claim": None}
            _BENEFIT_STATE[seed] = entry
        return entry


def remember_benefit_models(seed: str, ids) -> None:
    """gateway/config 读取成功后回填该账号的免费模型集合（含空表——
    没有免费活动的账号就以空表为准，magpie fetchRemoteModels L2387-2390）。"""
    entry = _benefit_entry(seed)
    with _BENEFIT_LOCK:
        entry["benefit"] = {str(i) for i in (ids or [])}


def remember_regular_models(seed: str, ids) -> None:
    """builtin/agent 清单读取成功后回填该账号的普通（builtin）模型集合。"""
    entry = _benefit_entry(seed)
    with _BENEFIT_LOCK:
        entry["regular"] = {str(i) for i in (ids or [])}


def is_benefit_model(seed: str, model_id: str) -> bool:
    """该模型在该账号上是否吃免费池（magpie isBenefitModel，index.mjs
    L999-1003 同口径：账号集合优先，兜底静态表，扣掉 no_benefit）。"""
    entry = _benefit_entry(seed)
    mid = str(model_id or "").strip()
    with _BENEFIT_LOCK:
        known = entry["benefit"]
        free = mid in known if known is not None else mid in BENEFIT_MODEL_FALLBACK
        return free and mid not in entry["no_benefit"]


def is_regular_model(seed: str, model_id: str) -> bool:
    """该模型能否不带 benefit 头调用（magpie isRegularModel L1006-1008：
    builtin 集合没读到前按「可以」处理）。"""
    entry = _benefit_entry(seed)
    with _BENEFIT_LOCK:
        regular = entry["regular"]
        return regular is None or str(model_id or "").strip() in regular


def note_benefit_refused(seed: str, model_id: str) -> None:
    """benefit 头被拒且已按 builtin 重发过：当天别再对这个模型带头。"""
    with _BENEFIT_LOCK:
        _benefit_entry(seed)["no_benefit"].add(str(model_id or "").strip())


def claim_record(seed: str) -> dict | None:
    """该账号当日领取结论：``{"day","ok","at"}`` 或 None。"""
    return _benefit_entry(seed)["claim"]


def claim_due(seed: str) -> bool:
    """是否需要（重新）领取：当天没领过、或上次失败已超一小时
    （magpie ensureBenefitClaimed L2239-2242 同口径）。"""
    rec = claim_record(seed)
    if rec and rec.get("day") == beijing_day() and (
            rec.get("ok") or time.time() - float(rec.get("at") or 0) < CLAIM_RETRY_SECONDS):
        return False
    return True


def note_claim(seed: str, ok: bool) -> None:
    """记录领取结论；成功则当日作废全部 no_benefit（新的一天重新问，
    magpie L2246-2247）。"""
    entry = _benefit_entry(seed)
    with _BENEFIT_LOCK:
        entry["claim"] = {"day": beijing_day(), "ok": bool(ok), "at": time.time()}
        if ok:
            entry["no_benefit"].clear()


def claim_lock() -> threading.Lock:
    """领取去重锁：并发触发时只发一次领取请求。"""
    return _CLAIM_LOCK


#: 图片发给纯文本模型（magpie isNotMultimodal，index.mjs L1323-1330）：
#: 请求内容的问题，任何重试/换号都无解 → 400 才是正确语义（502 会让上层
#: 反复换号重试整池）。
NOT_MULTIMODAL_RE = re.compile(r"InferHub\.001001020\.406|not multimodal",
                               re.IGNORECASE)


# ── 业务规整工具 ────────────────────────────────────────────────────────────
def to_num(value) -> float:
    """数值归一（失败回 0，magpie num 同款语义：缺失当 0 处理）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def beijing_day(at: float | None = None) -> str:
    """上游自然日按北京时间切分，与机器时区无关。"""
    moment = time.gmtime((at if at is not None else time.time()) + 8 * 3600)
    return time.strftime("%Y-%m-%d", moment)


def next_beijing_midnight(at: float | None = None) -> float:
    """下一个北京时间零点的 Unix 秒（每日免费池的重置点）。"""
    day = beijing_day(at)
    try:
        base = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return (time.time() + 8 * 3600) // 86400 * 86400 + 86400 - 8 * 3600
    return base.timestamp() + 86400 - 8 * 3600


def vendor_date(value) -> float | None:
    """上游日期归一为 Unix 秒：epoch 秒/毫秒、ISO、无时区（按北京）皆可。

    无时区文本**显式按 +08:00 解释**（Python 的 naive ``timestamp()`` 按机器
    本地时区解释，跨时区部署会漂移——必须显式挂时区）。
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value <= 0:
            return None
        return value / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return vendor_date(int(text))
    local = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?$", text)
    try:
        if local:
            moment = datetime.strptime(
                f"{local.group(1)} {local.group(2) or '00:00:00'}", "%Y-%m-%d %H:%M:%S")
            from datetime import timedelta
            return moment.replace(
                tzinfo=timezone(timedelta(hours=8))).timestamp()
        from datetime import datetime as dt
        parsed = dt.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp()
    except (ValueError, OverflowError):
        return None


def prettify(model_id: str) -> str:
    """模型 id 转展示名：``openpangu-2.0-flash`` → ``Openpangu 2.0 Flash``。"""
    words = [w for w in re.split(r"[-_]", str(model_id or "")) if w]
    return " ".join(w[0].upper() + w[1:] for w in words)


def normalize_model_id(model_id: str) -> str:
    """剥尾部 4 位日期版本号（仅用于上下文窗口查找/视觉判定；带日期 id
    本身是独立模型，id 与显示名都保留日期）。"""
    text = str(model_id or "")
    if len(text) > 5:
        suffix = text[-5:]
        if suffix.startswith("-") and re.fullmatch(r"\d{4}", suffix[1:]):
            return text[:-5]
    return text


def upstream_model_id(model_id: str) -> str:
    """剥调用方加的 ``codearts/`` 前缀（网关只认裸 id）。"""
    text = str(model_id or "")
    prefix = "codearts/"
    return text[len(prefix):] if text.startswith(prefix) else text


def credit_rate_of(credit) -> float:
    """模型积分倍率（官方「消耗系数」，``ratio_display``）。无则 0。"""
    tier = credit[0] if isinstance(credit, list) and credit else credit
    if not isinstance(tier, dict):
        return 0.0
    raw = tier.get("ratio_display", tier.get("ratioDisplay"))
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def format_credit(value: float) -> str:
    """积分展示：12345 → ``1.2万``。"""
    v = max(0.0, to_num(value))
    if v >= 1e8:
        return f"{v / 1e8:.1f}亿"
    if v >= 1e4:
        return f"{v / 1e4:.1f}万"
    return str(round(v))


def parse_sts_expiry(expiration: str) -> float:
    """STS ``credentials.expiration``（ISO）→ Unix 秒；解析失败回 0。"""
    at = vendor_date(expiration)
    return at or 0.0
