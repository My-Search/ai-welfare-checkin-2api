"""OfficeAce 果办（华为云 OfficeClaw / jiuwenclaw）客户端。

上游本身就是 OpenAI 兼容网关：

* **网关凭据**：``baseUrl`` + ``modelAppKey`` / ``modelAppSecret``，拼成
  ``Authorization: Basic base64(key:secret)``，**不过期**，用于转发与模型清单。
* **控制面凭据**：``accessKeyId`` / ``secretAccessKey`` / ``securityToken`` /
  ``projectId``，临时 AK/SK 约 2 小时过期，用于额度与签到（V11 签名）。

签到 = ``POST /v1/subscription/bonus/claim``（body ``{}``，幂等；一天一次，
重复领不报错）。额度 = ``GET /v1/subscription``。两者都挂在网关根
（``https://host``）而不是 chat 的 ``/v2`` 下。

参考：Agent2API ``providers/officeace``（signer / subscription / checkin）。
"""
import base64
import hashlib
import hmac
import json
import time

from .base import BaseClient, PlatformError, http_request

DEFAULT_REGION = "cn-southwest-2"
SCOPE_SERVICE = "apic"
EMPTY_BODY_SHA256 = ("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")

_SDK = "SDK-HMAC-SHA256"
_V11 = "V11-HMAC-SHA256"
_HEX = "0123456789ABCDEF"


# ---------------------------------------------------------------------------
# 华为云签名（SDK / V11）：与 officeace2api 的 signV4 / signV11 逐字节一致
# ---------------------------------------------------------------------------
def _unreserved(byte: int) -> bool:
    return (48 <= byte <= 57 or 65 <= byte <= 90 or 97 <= byte <= 122
            or byte in (45, 46, 95, 126))  # - . _ ~


def _encode_component(data: bytes) -> str:
    out = []
    for byte in data:
        if _unreserved(byte):
            out.append(chr(byte))
        else:
            out.append("%" + _HEX[byte >> 4] + _HEX[byte & 0x0F])
    return "".join(out)


def _unhex(byte: int) -> int | None:
    if 48 <= byte <= 57:
        return byte - 48
    if 97 <= byte <= 102:
        return byte - 97 + 10
    if 65 <= byte <= 70:
        return byte - 65 + 10
    return None


def _decode_component(text: str) -> bytes:
    raw = text.encode("utf-8")
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == 0x25 and i + 2 < len(raw):
            high, low = _unhex(raw[i + 1]), _unhex(raw[i + 2])
            if high is not None and low is not None:
                out.append(high << 4 | low)
                i += 3
                continue
        out.append(raw[i])
        i += 1
    return bytes(out)


def _canonical_uri(path: str) -> str:
    path = path or "/"
    escaped = "/".join(_encode_component(_decode_component(seg))
                       for seg in path.split("/"))
    return escaped if escaped.endswith("/") else escaped + "/"


def _decode_form(text: str) -> str:
    return _decode_component(text.replace("+", " ")).decode("utf-8", "replace")


def _canonical_query(raw_query: str) -> str:
    if not raw_query:
        return ""
    pairs = []
    for part in raw_query.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        pairs.append((_decode_form(key), _decode_form(value)))
    pairs.sort()
    return "&".join(f"{_encode_component(k.encode())}={_encode_component(v.encode())}"
                    for k, v in pairs)


def _split_path_query(url: str) -> tuple[str, str]:
    if "://" not in url:
        raise PlatformError(f"地址缺少 scheme：{url}")
    rest = url.split("://", 1)[1]
    rest = rest.split("#", 1)[0]
    idx = rest.find("/")
    path_query = rest[idx:] if idx >= 0 else "/"
    path, _, query = path_query.partition("?")
    return path, query


def _authority_of(url: str) -> str:
    if "://" not in url:
        raise PlatformError(f"地址缺少 scheme：{url}")
    rest = url.split("://", 1)[1]
    end = len(rest)
    for ch in "/?#":
        pos = rest.find(ch)
        if 0 <= pos < end:
            end = pos
    authority = rest[:end]
    return authority.rsplit("@", 1)[-1]


class _HeaderBag:
    """大小写不敏感的 header 集合（后到覆盖前值、位置不变）。"""

    def __init__(self):
        self.items: list[tuple[str, str]] = []

    def set(self, name: str, value: str) -> None:
        lower = name.lower()
        for i, (existing, _) in enumerate(self.items):
            if existing.lower() == lower:
                self.items[i] = (existing, value)
                return
        self.items.append((name, value))

    def has(self, name: str) -> bool:
        lower = name.lower()
        return any(existing.lower() == lower for existing, _ in self.items)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def _hmac_hex(key: bytes, message: bytes) -> str:
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def format_sdk_date(seconds: float | None = None) -> str:
    """UTC 的 ``yyyyMMddTHHmmssZ``（与 JS ``toISOString`` 同形）。"""
    ts = time.time() if seconds is None else seconds
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))


def sign_request(method: str, url: str, headers, body: bytes, credential: dict,
                 region: str = DEFAULT_REGION, algorithm: str = "V11",
                 date_override: str | None = None,
                 ) -> tuple[list[tuple[str, str]], str, str, str]:
    """给请求签名。

    ``credential`` 需含 ``accessKeyId`` / ``secretAccessKey``（可选
    ``securityToken`` / ``projectId``）。返回
    ``(最终头列表, 规范请求串, 待签串, 签名)``——后三项供测试/排障比对。
    """
    access_key = str(credential.get("accessKeyId") or "").strip()
    secret_key = str(credential.get("secretAccessKey") or "").strip()
    if not access_key or not secret_key:
        raise PlatformError("凭据不完整：access key 与 secret key 都得有")

    path, raw_query = _split_path_query(url)
    bag = _HeaderBag()
    if isinstance(headers, dict):
        headers = list(headers.items())
    for name, value in headers or []:
        bag.set(str(name), str(value))
    security_token = str(credential.get("securityToken") or "").strip()
    project_id = str(credential.get("projectId") or "").strip()
    if security_token:
        bag.set("X-Security-Token", security_token)
    if project_id:
        bag.set("X-Project-ID", project_id)
    if date_override:
        bag.set("X-Sdk-Date", date_override)
    elif not bag.has("X-Sdk-Date"):
        bag.set("X-Sdk-Date", format_sdk_date())
    if not bag.has("Host"):
        bag.set("Host", _authority_of(url))

    date = ""
    for name, value in bag.items:
        if name.lower() == "x-sdk-date":
            date = value
            break

    canonical = sorted(
        ((name.lower(), " ".join(value.split())) for name, value in bag.items),
        key=lambda pair: pair[0],
    )
    canonical_headers = "".join(f"{name}:{value}\n" for name, value in canonical)
    signed_headers = ";".join(name for name, _ in canonical)
    payload_hash = EMPTY_BODY_SHA256 if not body else _sha256_hex(body)
    canonical_request = "\n".join([
        method.upper(), _canonical_uri(path), _canonical_query(raw_query),
        canonical_headers, signed_headers, payload_hash,
    ])

    if algorithm == "SDK":
        string_to_sign = "\n".join([_SDK, date, _sha256_hex(canonical_request.encode())])
        signature = _hmac_hex(secret_key.encode(), string_to_sign.encode())
        authorization = (f"{_SDK} Access={access_key}, "
                         f"SignedHeaders={signed_headers}, Signature={signature}")
    else:
        scope = f"{date[:8]}/{region}/{SCOPE_SERVICE}"
        string_to_sign = "\n".join([
            _V11, date, scope, _sha256_hex(canonical_request.encode()),
        ])
        step1 = _hmac(access_key.encode(), secret_key.encode())
        derived = _hmac(step1, scope.encode() + b"\x01")
        # ⚠️ 派生密钥按**十六进制字符串**参与 HMAC（不是那 32 个字节）
        signature = _hmac_hex(derived.hex().encode(), string_to_sign.encode())
        authorization = (f"{_V11} Credential={access_key}/{scope}, "
                         f"SignedHeaders={signed_headers}, Signature={signature}")

    bag.set("Authorization", authorization)
    return bag.items, canonical_request, string_to_sign, signature


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def gateway_base(base_url: str) -> str:
    """账号里的 ``https://host/v2`` → 网关根 ``https://host``。"""
    trimmed = str(base_url or "").strip().rstrip("/")
    if trimmed.endswith("/v2"):
        trimmed = trimmed[:-3]
    return trimmed.rstrip("/")


def normalize_base(base_url: str) -> str:
    """chat 基址规范形态：``https://host`` / ``https://host/v2`` → 都带 ``/v2``。"""
    trimmed = str(base_url or "").strip().rstrip("/")
    if not trimmed:
        return ""
    return trimmed if trimmed.endswith("/v2") else trimmed + "/v2"


def basic_authorization(app_key: str, app_secret: str) -> str:
    raw = f"{app_key}:{app_secret}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def _num(value) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_ts(value) -> float | None:
    """毫秒/秒/RFC3339 → Unix 秒；解不出返回 None。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            n = float(text)
        except ValueError:
            try:
                from datetime import datetime
                return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError):
                return None
    if n != n:
        return None
    return n / 1000.0 if abs(n) > 1e11 else n


def _bonus_of(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    key = (item.get("activity_id") or item.get("cbc_resource_id")
           or item.get("activity_name"))
    if not key:
        return None
    return {
        "activity_id": str(key),
        "name": str(item.get("activity_name") or key),
        "total": _num(item.get("points")),
        "used": _num(item.get("current_value")),
        "expires_at": parse_ts(item.get("expired_time")),
    }


def bonuses_of(subscription: dict) -> list[dict]:
    items = subscription.get("bonus_skus") if isinstance(subscription, dict) else None
    return [b for b in (_bonus_of(i) for i in (items or [])) if b]


def _whole(value: float) -> float:
    if value != value or value <= 0:
        return 0.0
    return float(int(value))


def summarize_subscription(subscription: dict, now: float | None = None) -> dict:
    """把 ``/v1/subscription`` 归一成项目通用的额度读数 + 分片。"""
    now = time.time() if now is None else now
    plan_total = plan_used = search_total = search_used = 0.0
    plan_name = ""
    plan_expire = 0.0
    segments: list[dict] = []

    for sku in (subscription.get("skus") or []) if isinstance(subscription, dict) else []:
        if not isinstance(sku, dict):
            continue
        sku_name = str(sku.get("sku_name") or "").strip()
        for quota in sku.get("quotas") or []:
            if not isinstance(quota, dict):
                continue
            expired = parse_ts(quota.get("expired_time"))
            if expired and expired <= now:
                continue
            code = quota.get("sku_attr_code")
            total = _num(quota.get("sku_value"))
            used = _num(quota.get("current_value"))
            if code == "officeace_points":
                plan_total += total
                plan_used += used
                remain = _whole(total - used)
                if remain > 0:
                    segments.append({
                        "remaining": remain,
                        "total": _whole(total),
                        "expires_at": expired,
                        "source": sku_name or "套餐积分",
                        "kind": "",
                        "package_code": "",
                    })
            elif code == "online_search_count":
                search_total += total
                search_used += used
        if not plan_name and sku_name:
            plan_name = sku_name
        expire = parse_ts(sku.get("expired_time"))
        if expire and (not plan_expire or expire < plan_expire):
            plan_expire = expire

    bonuses = bonuses_of(subscription)
    active = [b for b in bonuses if not b["expires_at"] or b["expires_at"] > now]
    bonus_total = sum(b["total"] for b in active)
    bonus_used = sum(b["used"] for b in active)
    for bonus in active:
        remain = _whole(bonus["total"] - bonus["used"])
        if remain > 0:
            segments.append({
                "remaining": remain,
                "total": _whole(bonus["total"]),
                "expires_at": bonus["expires_at"],
                "source": bonus["name"],
                "kind": "奖励",
                "package_code": bonus["activity_id"],
            })

    plan_remaining = _whole(plan_total - plan_used)
    bonus_remaining = _whole(bonus_total - bonus_used)
    segments.sort(key=lambda s: (1, 0.0) if not s.get("expires_at")
                  else (0, float(s["expires_at"])))
    return {
        "remaining": plan_remaining + bonus_remaining,
        "capacity": plan_total + bonus_total,
        "used": plan_used + bonus_used,
        "segments": segments,
        "plan_name": plan_name or "OfficeAce 果办",
        "plan_expire": plan_expire or None,
        "subscription_status": str((subscription or {}).get("subscribe_status") or ""),
        "search_total": search_total,
        "search_used": search_used,
    }


def gained_between(before: dict, after: dict) -> float:
    """两次订阅快照之间「这次多了多少」（按奖励余额增量求和）。"""
    previous = {b["activity_id"]: b["total"] - b["used"] for b in bonuses_of(before)}
    gained = 0.0
    for bonus in bonuses_of(after):
        remain = bonus["total"] - bonus["used"]
        prev = previous.get(bonus["activity_id"])
        gained += max(0.0, remain - prev) if prev is not None else remain
    return gained


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class OfficeAceClient(BaseClient):
    platform = "officeace"
    display_name = "OfficeAce 果办"

    # --- 凭据 --------------------------------------------------------------
    @staticmethod
    def _pick(cred: dict, keys: tuple[str, ...]) -> str:
        for key in keys:
            value = cred.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @property
    def base_url(self) -> str:
        return self._pick(self.cred, ("baseUrl", "base_url", "api_base", "apiBase"))

    @property
    def model_app_key(self) -> str:
        return self._pick(self.cred, ("modelAppKey", "appKey", "model_app_key"))

    @property
    def model_app_secret(self) -> str:
        return self._pick(self.cred, ("modelAppSecret", "appSecret", "model_app_secret"))

    def can_forward(self) -> bool:
        return bool(self.base_url and self.model_app_key and self.model_app_secret)

    def has_control_plane(self) -> bool:
        return bool(self._pick(self.cred, ("accessKeyId", "access_key_id", "accessKey"))
                    and self._pick(self.cred, ("secretAccessKey", "secret_access_key",
                                               "secretKey")))

    def _signing_credential(self) -> dict:
        return {
            "accessKeyId": self._pick(self.cred, ("accessKeyId", "access_key_id", "accessKey")),
            "secretAccessKey": self._pick(self.cred, ("secretAccessKey", "secret_access_key",
                                                      "secretKey")),
            "securityToken": self._pick(self.cred, ("securityToken", "security_token")),
            "projectId": self._pick(self.cred, ("projectId", "project_id")),
        }

    # 控制面临时 AK/SK 约 2 小时过期；有 refreshToken + DPoP 私钥时可自动续期
    # （OAuth 登录的那条路会给齐；手工只导入 Basic 的账号没有）。
    def needs_refresh(self) -> bool:
        if not (self.cred.get("refreshToken") and isinstance(self.cred.get("dpopKey"), dict)):
            return False
        expires = float(self.cred.get("expiresAt") or 0)
        return bool(expires and expires - 30 * 60 <= time.time())

    def refresh(self) -> bool:
        refresh_token = str(self.cred.get("refreshToken") or "")
        dpop = self.cred.get("dpopKey")
        if not refresh_token or not isinstance(dpop, dict):
            return False
        from . import officeace_oauth
        try:
            fresh = officeace_oauth.refresh(dpop, refresh_token)
        except PlatformError:
            return False
        except Exception:
            return False
        self.cred["accessKeyId"] = fresh["accessKeyId"]
        self.cred["secretAccessKey"] = fresh["secretAccessKey"]
        self.cred["securityToken"] = fresh["securityToken"]
        if fresh.get("projectId"):
            self.cred["projectId"] = fresh["projectId"]
        self.cred["expiresAt"] = fresh["expiresAt"]
        self.cred["refreshToken"] = fresh.get("refreshToken") or refresh_token
        if fresh.get("user_name"):
            self.cred["name"] = fresh["user_name"]
        self.cred["_refresh_rejected"] = False
        return True

    def primary_token(self) -> str:
        return self.model_app_key

    # --- 控制面调用（V11 签名）---------------------------------------------
    def _control_call(self, method: str, path: str, body: dict | None = None,
                      extra_headers: dict | None = None, raw_errors: bool = False) -> dict:
        if not self.has_control_plane():
            raise PlatformError("OfficeAce 账号缺少控制面凭据（AK/SK），无法查询额度/签到"
                                "（仅网关 Basic 凭据时只能反代）")
        # 控制面临时凭据临期：先续期（失败也继续，由上游 401 暴露）
        if self.needs_refresh():
            self.ensure_token()
        base = gateway_base(self.base_url)
        if not base:
            raise PlatformError("OfficeAce 账号缺少模型网关基址 baseUrl")
        url = f"{base}{path}"
        headers = dict(extra_headers or {})
        payload = b""
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            headers.setdefault("Content-Type", "application/json")
        signed, _, _, _ = sign_request(
            method, url, headers, payload, self._signing_credential(), DEFAULT_REGION, "V11")
        resp = http_request(method, url, dict(signed), body=payload or None, timeout=25)
        status = resp.get("_status")
        if status in (401, 403):
            msg = "OfficeAce 控制面凭据已失效（临时 AK/SK 约 2 小时过期）：请重新登录/导入凭据"
            if raw_errors:
                resp.setdefault("_error", msg)
                return resp
            raise PlatformError(msg)
        if status and status != 200:
            msg = f"OfficeAce 订阅接口返回 HTTP {status}"
            if raw_errors:
                resp.setdefault("_error", msg)
                return resp
            raise PlatformError(msg)
        return resp

    def fetch_subscription(self) -> dict:
        return self._control_call("GET", "/v1/subscription",
                                  extra_headers={"x-subscription-type": "v2"})

    def claim_bonus(self) -> dict:
        return self._control_call("POST", "/v1/subscription/bonus/claim", body={},
                                  extra_headers={"x-subscription-type": "v2"})

    def query_credits_detail(self) -> dict:
        """额度查询：HTTP 错误以 ``_status`` 回传，由 quota_service 判「登录失效」。"""
        if not self.has_control_plane():
            # 只导入网关 Basic 凭据的账号：反代可用，额度/签到不可用。
            # 返回带说明的伪响应，界面显示成「未配置」而不是笼统的网络失败。
            return {"_status": 400, "_error": "未配置控制面凭据（AK/SK），无法查询额度"
                                              "（仅网关 Basic 凭据时可反代）"}
        return self._control_call("GET", "/v1/subscription", raw_errors=True,
                                  extra_headers={"x-subscription-type": "v2"})

    def query_credits_only(self) -> str:
        try:
            data = self.fetch_subscription()
        except PlatformError:
            return ""
        summary = summarize_subscription(data)
        return f"当前积分: {int(summary['remaining'])}"

    # --- 模型清单 ----------------------------------------------------------
    def fetch_model_rates(self) -> dict[str, float]:
        """每模型消耗倍率：``GET /v1/model-token-rates``（控制面，V11 签名）。

        响应形如 ``{"models": [{"model_name": "glm-5.3", "cost_coefficient": 0.3}]}``；
        ``cost_coefficient`` 就是官方客户端显示的 ``0.30x``。没有控制面凭据
        （只导入网关 Basic）时返回空表——反代仍可用，只是不显示倍率。
        """
        if not self.has_control_plane():
            return {}
        try:
            resp = self._control_call("GET", "/v1/model-token-rates",
                                      raw_errors=True)
        except PlatformError:
            return {}
        rows = resp.get("models")
        if not isinstance(rows, list):
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            rows = data.get("models") if isinstance(data.get("models"), list) else []
        out: dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("model_name") or "").strip().lower()
            raw = row.get("cost_coefficient")
            if isinstance(raw, bool) or raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if not name or value != value or value < 0:
                continue
            out[name] = value
        return out

    def fetch_models(self) -> list[dict]:
        base = normalize_base(self.base_url)
        if not base:
            raise PlatformError("OfficeAce 账号缺少模型网关基址 baseUrl")
        if not self.model_app_key or not self.model_app_secret:
            raise PlatformError("OfficeAce 账号缺少网关凭据 modelAppKey/modelAppSecret")
        resp = http_request("GET", f"{base}/models", {
            "Authorization": basic_authorization(self.model_app_key,
                                                 self.model_app_secret),
            "Accept": "application/json",
        })
        if resp.get("_status") and resp["_status"] != 200:
            raise PlatformError(f"模型接口返回 HTTP {resp['_status']}")
        rows = resp.get("data")
        if not isinstance(rows, list):
            rows = resp.get("models")
        if not isinstance(rows, list):
            rows = resp if isinstance(resp, list) else None
        if not isinstance(rows, list):
            raise PlatformError("模型接口响应格式异常")
        rates = self.fetch_model_rates()
        out, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            item = {"id": mid, "name": str(row.get("display_name") or mid)}
            ctx = row.get("context_window")
            if isinstance(ctx, (int, float)) and ctx > 0:
                item["max_input_tokens"] = int(ctx)
            if mid.lower() in rates:
                item["rate"] = rates[mid.lower()]
            out.append(item)
        if not out:
            raise PlatformError("模型接口返回空列表")
        return out

    # --- 签到 --------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "officeace", "uid": self.cred.get("uid", "")}
        if not self.can_forward():
            result.update(ok=False, status="凭证缺少 baseUrl 或 modelAppKey/modelAppSecret")
            return result
        if self.needs_refresh():
            self.ensure_token()
        if not self.has_control_plane():
            result.update(ok=False,
                          status="未配置控制面凭据（AK/SK），无法签到（仅可反代）")
            return result
        try:
            before = self.fetch_subscription()
        except PlatformError:
            before = None
        try:
            after = self.claim_bonus()
        except PlatformError as e:
            result.update(ok=False, status=str(e))
            return result

        gained = gained_between(before, after) if isinstance(before, dict) else None
        if gained is not None:
            if gained > 0:
                status = f"已领取 {int(gained)} 积分"
            else:
                status = "今天没有可领的奖励（或已领过）"
        else:
            status = "已签到"
        result["ok"] = True
        result["status"] = status
        try:
            summary = summarize_subscription(after)
            result["credits"] = f"当前积分: {int(summary['remaining'])}"
        except Exception:
            result["credits"] = ""
        return result

    def to_cred(self) -> dict:
        out = {
            "baseUrl": self.base_url,
            "modelAppKey": self.model_app_key,
            "modelAppSecret": self.model_app_secret,
            "accessKeyId": self._pick(self.cred, ("accessKeyId", "access_key_id", "accessKey")),
            "secretAccessKey": self._pick(self.cred, ("secretAccessKey", "secret_access_key",
                                                      "secretKey")),
            "securityToken": self._pick(self.cred, ("securityToken", "security_token")),
            "projectId": self._pick(self.cred, ("projectId", "project_id")),
            "expiresAt": self.cred.get("expiresAt", 0),
            "uid": self.cred.get("uid", ""),
            "name": self.cred.get("name", ""),
        }
        # OAuth 登录的长期材料：refreshToken + DPoP 私钥（续期必需，丢了只能重登）
        for key in ("refreshToken", "dpopKey", "accountId", "principalId", "email"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out