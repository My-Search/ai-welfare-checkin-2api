"""AutoClaw（智谱 autoglm）客户端：国内版 / 国际版。

* **userapi 域**（账号、积分、签到、刷新都在这里）：
  - 国内：``https://autoglm-acceleration-api.zhipuai.cn``
  - 国际：``https://autoglm-api.autoglm.ai``
* **LLM 代理**：``{userapi}/autoclaw-proxy/proxy/autoclaw/chat/completions``。
* **鉴权头**：``X-Auth-Appid`` / ``X-Auth-TimeStamp``（秒）/
  ``X-Auth-Sign = MD5("{appId}&{ts}&{appKey}")``，外加品牌头与
  ``Authorization: Bearer``。这是客户端指纹（appId/appKey 内嵌在官方客户端里）。
* **签到**：``POST /autoclaw-proxy/proxy/autoclaw-task-complete``
  body ``{"task_id": "daily_signin"}``；「今天已签」回 ``already_completed``。
* **额度**：``GET /agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw``
  （v2 失败回退 v1 ``wallet-instances``）。
* **续期**：``POST /userapi/v1/refresh``，400002 时降级 ``/userapi/v1/agent-refresh``。

参考：Agent2API ``providers/autoclaw``。
"""
import hashlib
import os
import re
import threading
import time
import uuid

from ..base import BaseClient, PlatformError, http_request
from ...clients import jwt_util

AUTH_APP_ID = "100003"
AUTH_APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
CLIENT_VERSION = "1.18.5"
REFRESH_FALLBACK_CODE = 400002
AUTH_EXPIRED_CODES = (410000, 400000)
#: 400000 是通用码，只有带这句才说明 refresh token 对应的登录态也没了（magpie 0.2.50）。
NOT_SIGNED_IN_RE = re.compile(r"用户未登录|请重新登录|not (?:logged|signed) in", re.I)

#: AutoClaw 2.6 的「连续签到卡片」（magpie-plugins packages/autoclaw/index.mjs
#: checkinCard L1808-1875）。旧版 ``autoclaw-task-complete`` 路由已下线（实测
#: 2026-12-30 国内双 host 均 404），签到改走 identity_gateway 的卡片领取。
CHECKIN_CARD_PATH = "/asset-operation/api/v1/checkin/card"
CHECKIN_CLAIM_PATH = "/asset-operation/api/v1/checkin/claim"
CHECKIN_CN_VERSION = "2.6.0"
CHECKIN_INTL_VERSION = "2.6.1"
CHECKIN_CN_FALLBACK_BASE = "https://autoglm-api.zhipuai.cn"
CHECKIN_PROCESSING_CODE = 650302
CHECKIN_ALREADY_CLAIMED_CODE = 650304

REGION_BASES = {
    "cn": {
        "userapi": "https://autoglm-acceleration-api.zhipuai.cn",
        "upstream": ("https://autoglm-acceleration-api.zhipuai.cn"
                     "/autoclaw-proxy/proxy/autoclaw"),
    },
    "intl": {
        "userapi": "https://autoglm-api.autoglm.ai",
        "upstream": "https://autoglm-api.autoglm.ai/autoclaw-proxy/proxy/autoclaw",
    },
}

#: 静态模型路由表：目录 id → 完整路由 id / 展示名
#: ``auto`` 走服务端自动选型（zai_auto），在 ``glm-5.3`` 免费额度用完时仍可用；
#: 参考运行时同样把 auto/auto-fast 暴露给客户端。
MODEL_ROUTES = (
    ("auto", "zai_auto", "Auto"),
    ("glm-5.3", "zaicoding_glm-5.3", "GLM-5.3"),
    ("glm-5.3-flash", "zai_glm-5.3-flash", "GLM-5.3-Flash"),
)
DEFAULT_ROUTE = "zai_auto"
_KNOWN_ROUTE_PREFIXES = ("zaicoding_", "zai_")

#: 远程模型目录缓存（按 region 分桶，5 分钟；失败保留上次成功结果）
_MODEL_CACHE_TTL = 300
_MODEL_CACHE: dict[str, tuple[float, list[dict]]] = {}
_REMOTE_ROUTES: dict[str, str] = {}
_REMOTE_LOCK = threading.Lock()


def catalog_url(region: str = "cn") -> str:
    """``{...}/proxy/autoclaw-model-config``（配置基址保留 ``/proxy/``）。"""
    base = upstream_base(region).rstrip("/")
    idx = base.rfind("/proxy/")
    return (base[:idx + 7] if idx >= 0 else base + "/") + "autoclaw-model-config"


def _remember_routes(models: list[dict]) -> None:
    """把远程目录里的可路由名记进内存，供 ``resolve_route`` 命中新模型。"""
    routes = {}
    for model in models:
        route = str(model.get("routeId") or "").strip()
        if not route:
            continue
        for key in (model.get("id"), model.get("name"), route):
            name = str(key or "").strip().lower()
            if name:
                routes[name] = route
    with _REMOTE_LOCK:
        _REMOTE_ROUTES.clear()
        _REMOTE_ROUTES.update(routes)


def _normalize_catalog_entry(entry) -> dict | None:
    """目录条目：裸字符串或对象 → ``{id,name,routeId,...}``。"""
    if isinstance(entry, str):
        mid = entry.strip()
        if not mid:
            return None
        out = {"id": mid, "name": mid}
        if _is_route_id(mid):
            out["routeId"] = mid
        return out
    if not isinstance(entry, dict):
        return None
    mid = str(entry.get("id") or entry.get("model") or "").strip()
    route = str(entry.get("routeId") or entry.get("route_id") or "").strip()
    if not mid:
        mid = route
    if not mid:
        return None
    out = {"id": mid, "name": str(entry.get("name") or mid)}
    if route:
        out["routeId"] = route
    if isinstance(entry.get("input"), dict) and entry["input"].get("image"):
        out["vision"] = True
    if entry.get("reasoning") is not None:
        out["reasoning"] = bool(entry.get("reasoning"))
    for src, dst in (("contextWindow", "context_window"),
                     ("context_window", "context_window"),
                     ("maxTokens", "max_tokens"),
                     ("max_tokens", "max_tokens")):
        value = entry.get(src)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            out[dst] = int(value)
    # 倍率原样透传（低/中/高字符串），不换算数字——展示端按上游口径显示
    level = entry.get("creditConsumptionLevel")
    if level is not None:
        out["creditConsumptionLevel"] = level
    return out


def userapi_base(region: str = "cn") -> str:
    env = ("AUTOCLAW_INTL_USERAPI_BASE_URL" if region == "intl"
           else "AUTOCLAW_USERAPI_BASE_URL")
    return (_base_from_env(env) or REGION_BASES.get(region, REGION_BASES["cn"])["userapi"])


def upstream_base(region: str = "cn") -> str:
    env = ("AUTOCLAW_INTL_UPSTREAM_BASE_URL" if region == "intl"
           else "AUTOCLAW_UPSTREAM_BASE_URL")
    return (_base_from_env(env) or REGION_BASES.get(region, REGION_BASES["cn"])["upstream"])


def _base_from_env(name: str) -> str:
    return (os.environ.get(name) or "").strip().rstrip("/")


def signed_auth_headers(token: str) -> dict:
    """userapi 域的签名头（刷新 / 积分 / 签到 / 模型目录共用）。"""
    timestamp = str(int(time.time()))
    sign = hashlib.md5(f"{AUTH_APP_ID}&{timestamp}&{AUTH_APP_KEY}".encode()).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "X-Version": CLIENT_VERSION,
        "X-Product": "autoclaw",
        "X-Client-Type": "pc",
        "X-Harness-Type": "zcode",
        "X-Tm": "win",
        "X-Lang": "zh-CN",
        "X-Channel": "official",
        "X-Auth-Appid": AUTH_APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Trace-Id": uuid.uuid4().hex[:16],
    }
    token = jwt_util.strip_bearer(token)
    if token:
        headers["authorization"] = f"Bearer {token}"
    return headers


#: user-info 的活动奖励指纹（magpie callUserInfo，packages/autoclaw/index.mjs
#: L806-831）：服务端只在这套「AutoClaw20 渠道 / 2.2.0 / win-x64」桌面指纹下
#: 记录 ``autoclaw_user_active`` 并发放「登录领积分」类活动奖励。2026-11-06
#: 五账号消融（magpie README）：极简头（official/2.1.0）与旧 biz 头都 code=0
#: 但**不发奖励**；AutoClaw20/2.2.0 头五账号全部到账（国际 +4000 Weekly
#: Perks、国内 +5000 登录奖励）。注意 X-Tm 是 ``win-x64`` 而非 ``win``。
USERINFO_CHANNEL = "AutoClaw20"
USERINFO_CLIENT_VERSION = "2.2.0"


def user_info_headers(token: str) -> dict:
    """user-info 单列一套头：signed_auth_headers 之上覆盖渠道指纹并重签。

    签名族（X-Auth-Appid/TimeStamp/Sign = MD5(appId&ts&appKey)）不参与渠道
    指纹头的取值——参与签名的只有 appId/时间戳/appKey 三者，覆盖
    X-Channel/X-Version/UA/X-Tm 后按新时间戳重算即可。X-Harness-Type 在
    user-info 上不发（magpie callUserInfo 的实证指纹里没有它；Agent2API
    refresh.rs 的口径是 userapi 路保留、chat 路不发，本端点按 magpie 实证
    从严）。
    """
    headers = signed_auth_headers(token)
    timestamp = str(int(time.time()))
    headers.update({
        "User-Agent": f"AutoClaw/{USERINFO_CLIENT_VERSION} (win-x64)",
        "X-Version": USERINFO_CLIENT_VERSION,
        "X-Tm": "win-x64",
        "X-Channel": USERINFO_CHANNEL,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": hashlib.md5(
            f"{AUTH_APP_ID}&{timestamp}&{AUTH_APP_KEY}".encode()).hexdigest(),
    })
    headers.pop("X-Harness-Type", None)
    return headers


def checkin_headers(token: str, region: str = "cn") -> dict:
    """2.6 连续签到卡片请求头：zwork 桌面端指纹 + 每次独立 trace/request id。"""
    cn = region != "intl"
    version = CHECKIN_CN_VERSION if cn else CHECKIN_INTL_VERSION
    timestamp = str(int(time.time()))
    headers = {
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            f"zwork/{version} Chrome/152.0.7977.130 Electron/44.7.0 Safari/537.36"
        ),
        "X-Version": version,
        "X-Tm": "win",
        "X-Product": "autoclaw",
        "X-Auth-Appid": AUTH_APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": hashlib.md5(
            f"{AUTH_APP_ID}&{timestamp}&{AUTH_APP_KEY}".encode()).hexdigest(),
        "X-Lang": "zh-CN" if cn else "en",
        "X-Channel": "official",
        "X-Request-ID": str(uuid.uuid4()),
        "x-trace-id": str(uuid.uuid4()),
    }
    token = jwt_util.strip_bearer(token)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def checkin_card_bases(region: str = "cn") -> list[str]:
    """连续签到卡片的主机序列：国内 managed 主站 + zhipuai 备用，国际只有主站。"""
    bases = [userapi_base(region)]
    if region != "intl":
        bases.append(CHECKIN_CN_FALLBACK_BASE)
    out: list[str] = []
    for base in bases:
        clean = str(base or "").strip().rstrip("/")
        if clean and clean not in out:
            out.append(clean)
    return out


def _is_route_id(value: str) -> bool:
    """合法路由 ID：``[a-z][a-z0-9]*_[A-Za-z0-9._:-]{1,127}``。"""
    if not value or not value[0].islower():
        return False
    head, sep, tail = value.partition("_")
    if not sep or not head or not head.isalnum() or not head.islower():
        return False
    if not tail or len(tail) > 127:
        return False
    return all(ch.isalnum() or ch in "._:-" for ch in tail)


def strip_route_prefix(route_id: str) -> str:
    for prefix in _KNOWN_ROUTE_PREFIXES:
        if route_id.startswith(prefix):
            return route_id[len(prefix):]
    return route_id


def resolve_route(raw_model: str) -> tuple[str, str]:
    """客户端模型名 → ``(X-Request-Model 路由 id, body.model)``。"""
    name = str(raw_model or "").strip()
    if not name:
        return DEFAULT_ROUTE, strip_route_prefix(DEFAULT_ROUTE)
    lowered = name.lower()
    with _REMOTE_LOCK:
        remote = _REMOTE_ROUTES.get(lowered)
    if remote:
        return remote, strip_route_prefix(remote)
    for mid, route_id, display in MODEL_ROUTES:
        if lowered in (mid.lower(), display.lower(), route_id.lower()):
            return route_id, strip_route_prefix(route_id)
    for prefix in _KNOWN_ROUTE_PREFIXES:
        if name.startswith(prefix):
            return name, strip_route_prefix(name)
    if _is_route_id(name):
        return name, strip_route_prefix(name)
    return DEFAULT_ROUTE, strip_route_prefix(DEFAULT_ROUTE)


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num and abs(num) != float("inf") else None


class AutoClawClient(BaseClient):
    platform = "autoclaw"
    display_name = "AutoClaw 国内版"
    region = "cn"

    #: 上游 accessToken 实测寿命恰好 24h（JWT iat→exp），用全局 24h 窗口等于
    #: 「签发即临期」，每条路径都会各刷一次。收窄到 5 分钟，对齐 Agent2API
    #: providers/autoclaw/credentials.rs 的 PROACTIVE_REFRESH_MARGIN_MS。
    refresh_margin = 5 * 60
    #: refreshToken 约 30 天；每小时主动轮换一次保持活跃（同上，官方客户端
    #: 语义）。只由保活巡检检查，不能放进 needs_refresh。
    forced_refresh_seconds = 60 * 60
    #: 上游 accessToken 的已知寿命，用于旧凭证没有 iat 时倒推签发时刻。
    token_lifetime = 24 * 60 * 60

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        token = jwt_util.strip_bearer(
            str(self.cred.get("accessToken") or self.cred.get("token") or ""))
        if token:
            self.cred["accessToken"] = token
        if not self.cred.get("uid") and token:
            claims = jwt_util.decode_claims(token) or {}
            uid = str(claims.get("user_id") or claims.get("userId") or "").strip()
            if uid:
                self.cred["uid"] = uid
        if token and not self._issued_at():
            issued = jwt_util.issued_at(token)
            if issued:
                self.cred["issuedAt"] = issued

    def _issued_at(self) -> float:
        issued = super()._issued_at()
        if issued > 0:
            return issued
        issued = jwt_util.issued_at(self.token)
        if issued > 0:
            self.cred["issuedAt"] = issued
            return issued
        # 极旧凭证可能解不出 iat：按已知 24h 寿命从过期时间倒推。
        lifetime = float(self.token_lifetime or 0)
        return self.expires_at - lifetime if lifetime and self.expires_at else 0.0

    @property
    def token(self) -> str:
        return str(self.cred.get("accessToken") or "")

    def primary_token(self) -> str:
        return self.token

    def _device_id(self) -> str:
        return str(self.cred.get("deviceId") or self.cred.get("device_id") or "")

    # --- token 刷新 --------------------------------------------------------
    def refresh(self) -> bool:
        refresh_token = str(self.cred.get("refreshToken") or "").strip()
        if not refresh_token:
            return False
        body = {"refresh_token": jwt_util.strip_bearer(refresh_token),
                "source_id": "autoclaw"}
        if self._device_id():
            body["device_id"] = self._device_id()
        try:
            resp = self._post("/userapi/v1/refresh", body, timeout=30)
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            code = _num(resp.get("code"))
            if code == REFRESH_FALLBACK_CODE:
                resp = self._post("/userapi/v1/agent-refresh", body, timeout=30)
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        except PlatformError:
            return False

        access = jwt_util.strip_bearer(str(data.get("access_token") or ""))
        if not access:
            code = _num(resp.get("code"))
            msg = str(resp.get("msg") or resp.get("message") or "")
            dead = (resp.get("_status") in (401, 403) or code in (410000, 401)
                    or bool(re.search(r"invalid[_ ]?grant|revoked|expired|登录已失效|token 失效",
                                      msg, re.I)))
            if code == 400000:
                dead = bool(NOT_SIGNED_IN_RE.search(msg))
            if dead:
                self.mark_refresh_rejected(True)
            return False
        next_refresh = jwt_util.strip_bearer(str(data.get("refresh_token") or "")) \
            or refresh_token
        self.cred["accessToken"] = access
        self.cred["refreshToken"] = next_refresh
        self.cred["expiresAt"] = jwt_util.expiry_seconds(access, self.expires_at)
        self.cred["issuedAt"] = jwt_util.issued_at(access) or time.time()
        self.cred["_refresh_rejected"] = False
        return True

    # --- userapi 封装 ------------------------------------------------------
    def _post(self, path: str, body: dict, timeout: int = 20,
              headers: dict | None = None) -> dict:
        return http_request("POST", f"{userapi_base(self.region)}{path}",
                            headers or signed_auth_headers(self.token),
                            body=body, timeout=timeout)

    def _get(self, path: str, timeout: int = 20) -> dict:
        return http_request("GET", f"{userapi_base(self.region)}{path}",
                            signed_auth_headers(self.token), timeout=timeout)

    @staticmethod
    def _code(resp: dict) -> int | None:
        value = _num(resp.get("code"))
        return int(value) if value is not None else None

    def _auth_expired(self, resp: dict) -> bool:
        return resp.get("_status") == 401 or self._code(resp) in AUTH_EXPIRED_CODES

    # --- 额度 --------------------------------------------------------------
    def query_credits_detail(self) -> dict:
        path = "/agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw"
        try:
            resp = self._get(path)
        except PlatformError:
            raise
        code = self._code(resp)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if self._auth_expired(resp):
            resp["_status"] = 401
            return resp
        wallets = data.get("wallets")
        if code != 0 or not isinstance(wallets, list):
            legacy = self._get(
                "/agent-assetmgr/api/v1/wallet-instances"
                "?wallet_type=all&wallet_scope=all")
            if self._auth_expired(legacy):
                legacy["_status"] = 401
                return legacy
            if self._code(legacy) == 0 and isinstance(legacy.get("data"), dict):
                resp = legacy
        try:
            expiring = self._get("/agent-assetmgr/api/v1/points/expiring"
                                 "?biz_app_id=autoclaw")
            resp["_expiring"] = expiring
        except PlatformError:
            resp["_expiring"] = None
        return resp

    def query_credits_only(self) -> str:
        try:
            resp = self.query_credits_detail()
        except PlatformError:
            return ""
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        total = _num(data.get("total_balance"))
        return f"当前积分: {int(total)}" if total is not None else ""

    def probe(self) -> dict:
        """保存前测活：签名头 + 钱包接口，401/业务失效码直接抛。"""
        if not self.token:
            raise PlatformError("凭证缺少 accessToken")
        if not self.ensure_token():
            raise PlatformError("AutoClaw 登录态已失效，请重新登录")
        resp = self.query_credits_detail()
        if self._auth_expired(resp):
            raise PlatformError("AutoClaw 登录态已失效，请重新登录")
        return self.to_cred()

    # --- 签到 --------------------------------------------------------------
    @staticmethod
    def _streak_days(payload: dict) -> int:
        """兼容领奖响应（streak 对象）与卡片响应（daily.streak 对象）。"""
        streak = payload.get("streak")
        if not isinstance(streak, dict):
            daily = payload.get("daily")
            streak = daily.get("streak") if isinstance(daily, dict) else None
        if not isinstance(streak, dict):
            return 0
        return int(_num(streak.get("current_streak_days")) or 0)

    def _checkin_request(self, method: str, path: str, body: dict | None = None) -> dict:
        """卡片/领取请求：主 host 失败时切国内备用 host，返回第一个合法 envelope。"""
        last_error: PlatformError | None = None
        for base in checkin_card_bases(self.region):
            try:
                resp = http_request(
                    method, base + path,
                    checkin_headers(self.token, self.region),
                    body=body, timeout=20)
            except PlatformError as e:
                last_error = e
                continue
            status = resp.get("_status")
            if status in (401, 403):
                return resp
            if status and status != 200:
                last_error = PlatformError(f"AutoClaw 签到返回 HTTP {status}")
                continue
            if "code" in resp or isinstance(resp.get("data"), dict):
                return resp
            last_error = PlatformError("AutoClaw 签到响应格式异常")
        raise last_error or PlatformError("AutoClaw 签到接口无响应")

    def _run_checkin_card(self) -> tuple[bool, str]:
        """领取 AutoClaw 2.6 连续签到卡片（旧 task-complete 接口已下线）。

        返回 ``(ok, status)``；只负责签到动作，积分刷新仍由 run_checkin 统一追加。
        """
        try:
            resp = self._checkin_request("GET", CHECKIN_CARD_PATH)
        except PlatformError as e:
            return False, f"签到请求失败: {e}"
        if self._auth_expired(resp) or self._code(resp) in AUTH_EXPIRED_CODES:
            return False, "登录态已过期，请重新授权"
        code = self._code(resp)
        if code not in (None, 0):
            msg = str(resp.get("msg") or resp.get("message") or "签到失败")
            return False, msg
        card = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if not card:
            return False, "签到卡片数据异常"
        if card.get("card_visible") is not True:
            return True, "当前没有签到活动"

        claim_status = str(card.get("claim_status") or "")
        streak = self._streak_days(card)
        if claim_status == "claimed":
            points = int(_num(card.get("claimed_amount")) or 0)
            suffix = f"（+{points} 积分）" if points > 0 else ""
            return True, f"今天已签到{suffix}"
        if claim_status == "processing":
            return False, "签到奖励发放中，请稍后重试"

        try:
            claimed = self._checkin_request(
                "POST", CHECKIN_CLAIM_PATH,
                {"client_request_id": str(uuid.uuid4())})
        except PlatformError as e:
            return False, f"签到请求失败: {e}"
        if self._auth_expired(claimed) or self._code(claimed) in AUTH_EXPIRED_CODES:
            return False, "登录态已过期，请重新授权"
        code = self._code(claimed)
        if code == CHECKIN_ALREADY_CLAIMED_CODE:
            return True, "今天已签到"
        if code != 0:
            msg = str(claimed.get("msg") or claimed.get("message")
                      or ("连续签到奖励发放中，请稍后重试"
                          if code == CHECKIN_PROCESSING_CODE else "签到失败"))
            return False, msg

        data = claimed.get("data") if isinstance(claimed.get("data"), dict) else {}
        result = str(data.get("result") or "")
        points = int(_num(data.get("claimed_amount")) or 0)
        streak = self._streak_days(data) or streak
        if result == "partial_success":
            suffix = f" +{points} 积分" if points > 0 else ""
            return False, f"连续签到部分到账{suffix}，其余稍后重试"
        if result and result != "success":
            return False, f"连续签到领取失败（{result}）"
        items = data.get("items") if isinstance(data.get("items"), list) else []
        if items and all(isinstance(it, dict) and it.get("replayed") is True for it in items):
            return True, "今天已签到"
        status = f"签到成功，获得 {points} 积分" if points > 0 else "签到成功"
        if streak > 0:
            status += f"（连续 {streak} 天）"
        return True, status

    def run_checkin(self) -> dict:
        result = {"platform": self.platform, "uid": self.cred.get("uid", "")}
        if not self.token:
            result.update(ok=False, status="凭证缺少 accessToken")
            return result
        if not self.ensure_token():
            result.update(ok=False, status="登录态已过期，请重新授权")
            return result

        ok, status = self._run_checkin_card()
        result.update(ok=ok, status=status)

        # 活动福利（Weekly Perks / 登录奖励）挂在「登录」动作上：补一次 user-info
        # 让服务端把当天福利发出来。**必须带 user_info_headers 的活动奖励指纹**
        # （AutoClaw20 渠道 / 2.2.0 / win-x64）：2026-11-06 五账号消融实证，
        # 极简头与旧 biz 头都 code=0 但不发奖励（magpie callUserInfo L806-831）。
        # 幂等；失败不影响签到结论。
        try:
            body = {"source_id": "autoclaw"}
            if self._device_id():
                body["device_id"] = self._device_id()
            self._post("/userapi/v1/user-info", body, timeout=15,
                       headers=user_info_headers(self.token))
        except PlatformError:
            pass

        try:
            resp = self.query_credits_detail()
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            total = _num(data.get("total_balance"))
            result["credits"] = f"当前积分: {int(total)}" if total is not None else ""
        except PlatformError:
            result["credits"] = ""
        return result

    # --- 模型清单 ----------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        """远程目录 ``autoclaw-model-config``（5 分钟缓存，失败回上次/静态表）。

        参考 Agent2API ``providers/autoclaw/catalog.rs``：响应顶层 ``models``，
        条目可为裸字符串或对象；``routeId`` 是真正的 ``X-Request-Model``，
        ``creditConsumptionLevel`` 原样透传。缓存按 region 分桶，避免国内/国际
        互相覆盖；失败不抛——目录拉不到时仍可用静态路由表。
        """
        region = self.region
        now = time.time()
        with _REMOTE_LOCK:
            cached = _MODEL_CACHE.get(region)
        if cached and now - cached[0] < _MODEL_CACHE_TTL:
            return [dict(item) for item in cached[1]]

        try:
            resp = http_request(
                "GET", catalog_url(region), signed_auth_headers(self.token),
                timeout=10)
            status = resp.get("_status")
            if status and status != 200:
                raise PlatformError(f"模型目录返回 HTTP {status}")
            raw = resp.get("models")
            if not isinstance(raw, list):
                raise PlatformError("模型目录缺少 models 列表")
            models = [m for m in (_normalize_catalog_entry(item) for item in raw) if m]
            if not models:
                raise PlatformError("模型目录为空")
            _remember_routes(models)
            with _REMOTE_LOCK:
                _MODEL_CACHE[region] = (now, models)
            return [dict(item) for item in models]
        except Exception:
            with _REMOTE_LOCK:
                cached = _MODEL_CACHE.get(region)
            if cached:
                return [dict(item) for item in cached[1]]
            return [{"id": mid, "name": display}
                    for mid, _route, display in MODEL_ROUTES]

    def to_cred(self) -> dict:
        out = {
            "accessToken": self.token,
            "refreshToken": str(self.cred.get("refreshToken") or ""),
            "deviceId": self._device_id(),
            "expiresAt": self.cred.get("expiresAt", 0),
            "issuedAt": self.cred.get("issuedAt", 0),
            "uid": self.cred.get("uid", ""),
            "region": self.region,
        }
        for key in ("name", "email"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out


class AutoClawIntlClient(AutoClawClient):
    platform = "autoclaw-intl"
    display_name = "AutoClaw 国际版"
    region = "intl"