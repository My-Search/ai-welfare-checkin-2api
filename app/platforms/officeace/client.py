"""OfficeAce 果办客户端：双层凭据、DPoP 续期、模型目录、额度与签到。

上游事实来源：``Agent2Providers`` 的 ``wasm/officeace``（0.1.0）。
两层凭据用途不同：模型网关用 **Basic(appKey:appSecret)**，控制面（额度/签到）
用 **临时 AK/SK/securityToken + 华为云签名**。只有模型凭据时对话与目录可用，
额度/签到会明确提示“未配置控制面，请网页登录补齐”。
"""
import base64
import json
import time
from urllib.parse import urlencode

from ..base import BaseClient, PlatformError, http_request
from . import dpop, endpoints, signer
from . import subscription as sub
from .models import WHITELIST

_BASE_KEYS = ("baseUrl", "base_url", "api_base", "apiBase")
_CONTROL_EXPIRED_CODES = ("APIG.0307", "APIG.0602", "APIG.1002", "APIG.0301")
_EXPIRED_PHRASES = ("security token has expired", "access token is expired",
                    "token expires", "token has expired", "token expired")
_SUBSCRIPTION_REQUIRED = "OfficeAce 尚未开通体验套餐，请先在官方客户端开通后再签到"


class ControlError(Exception):
    def __init__(self, status: int, message: str, code: str = "",
                 expired: bool = False):
        self.status = status
        self.message = message
        self.code = code
        self.expired = expired
        super().__init__(message)


def pick_text(row, keys) -> str:
    if not isinstance(row, dict):
        return ""
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def parse_ms(value) -> int:
    return sub.parse_ms(value)


def _as_seconds(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number / 1000.0 if number > 1e11 else number


def _basic_header(key: str, secret: str) -> str:
    raw = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
    return f"Basic {raw}"


def identity(secret: dict) -> str:
    """稳定身份：``officeace-`` + FNV-1a64(基址|appKey) 前 12 位。"""
    key = pick_text(secret, ("modelAppKey", "appKey", "model_app_key"))
    if not key:
        return ""
    base = endpoints.normalize_base(pick_text(secret, _BASE_KEYS))
    value = 0xCBF29CE484222325
    for byte in f"{base}|{key}".encode("utf-8"):
        value ^= byte
        value = (value * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return "officeace-" + f"{value:016x}"[:12]


def uid_of(credentials) -> str:
    if isinstance(credentials, str):
        try:
            credentials = json.loads(credentials)
        except ValueError:
            return ""
    return identity(credentials if isinstance(credentials, dict) else {})


def _authorization_values(candidate: dict) -> list[str]:
    headers = (candidate.get("custom_headers")
               or candidate.get("customHeaders")
               or candidate.get("headers"))
    values = []
    if isinstance(headers, dict):
        values.extend(value for name, value in headers.items()
                      if str(name).lower() == "authorization"
                      and isinstance(value, str))
    direct = candidate.get("authorization")
    if isinstance(direct, str):
        values.append(direct)
    return values


def _split_basic(value: str) -> tuple[str, str]:
    scheme, _, encoded = str(value or "").strip().partition(" ")
    if scheme.lower() != "basic":
        return "", ""
    try:
        raw = base64.b64decode(encoded.strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError("OfficeAce 模型 Basic 凭据编码无效")
    key, sep, secret = raw.partition(":")
    if not sep:
        raise ValueError("OfficeAce 模型 Basic 凭据不完整")
    return key, secret


def _import_candidates(raw: dict) -> list[dict]:
    direct = (raw.get("model_client_config") or raw.get("modelClientConfig"))
    if isinstance(direct, dict):
        return [direct]
    if pick_text(raw, _BASE_KEYS):
        return [raw]

    candidates: list[dict] = []

    def add_rows(rows) -> None:
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            nested = row.get("entries")
            if isinstance(nested, list):
                add_rows(nested)
            candidate = (row.get("model_client_config")
                         or row.get("modelClientConfig") or row)
            if isinstance(candidate, dict):
                candidates.append(candidate)

    for name, value in raw.items():
        if name == "_meta":
            continue
        if isinstance(value, dict):
            single = (value.get("model_client_config")
                      or value.get("modelClientConfig"))
            if isinstance(single, dict):
                candidates.append(single)
        add_rows(value if isinstance(value, list) else
                 (value.get("entries") if isinstance(value, dict) else None))
    return candidates


def normalize_import(raw) -> dict:
    """把粘贴/导入的凭据归一成客户端凭证（官方 models.json 也可）。

    支持直接字段（``baseUrl/modelAppKey/modelAppSecret``）与官方导出文件里
    ``model_client_config`` / ``entries`` 的嵌套形状；模型鉴权也可来自
    ``Authorization: Basic`` 头。多组不同账号的模型凭据会被拒绝。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as error:
            raise ValueError("OfficeAce 凭据不是合法 JSON") from error
    if not isinstance(raw, dict):
        raise ValueError("OfficeAce 凭据 JSON 格式无效")
    if len(json.dumps(raw, ensure_ascii=False)) > 128 * 1024:
        raise ValueError("OfficeAce 凭据内容过大")

    selected = None
    for candidate in _import_candidates(raw):
        base = pick_text(candidate, _BASE_KEYS)
        if not base:
            continue
        base = endpoints.official_base(base)
        key = pick_text(candidate, ("modelAppKey", "appKey", "model_app_key"))
        secret = pick_text(candidate, ("modelAppSecret", "appSecret",
                                       "model_app_secret"))
        if not key or not secret:
            auths = _authorization_values(candidate)
            if not auths or any(value.strip() != auths[0].strip()
                                for value in auths):
                raise ValueError("OfficeAce JSON 包含相互冲突的模型鉴权头")
            key, secret = _split_basic(auths[0])
        if not key or not secret:
            continue

        common = {"baseUrl": base, "modelAppKey": key,
                  "modelAppSecret": secret}
        for target, keys in (
            ("accessKeyId", ("accessKeyId", "access_key_id", "accessKey")),
            ("secretAccessKey", ("secretAccessKey", "secret_access_key",
                                 "secretKey")),
            ("securityToken", ("securityToken", "security_token")),
            ("projectId", ("projectId", "project_id")),
            ("refreshToken", ("refreshToken", "refresh_token")),
            ("accountId", ("accountId",)),
            ("principalId", ("principalId",)),
            ("accountName", ("accountName",)),
        ):
            value = pick_text(candidate, keys)
            if value:
                common[target] = value
        expires = candidate.get("expiresAt")
        if expires is not None:
            seconds = _as_seconds(expires)
            if seconds:
                common["expiresAt"] = seconds
        pair = candidate.get("dpopKeyPair")
        if isinstance(pair, dict):
            dpop.load_pair(pair)
            common["dpopKeyPair"] = pair
        name = pick_text(candidate, ("name", "accountName"))
        if name:
            common["name"] = name

        if selected is not None and (
                selected["baseUrl"] != common["baseUrl"]
                or selected["modelAppKey"] != common["modelAppKey"]
                or selected["modelAppSecret"] != common["modelAppSecret"]):
            raise ValueError("此 JSON 包含多组不同账号的模型凭据，"
                             "请单独选择要导入的账号")
        selected = common
    if selected is None:
        raise ValueError("OfficeAce JSON 未包含完整官方模型网关与 Basic 凭据")
    selected["uid"] = identity(selected)
    return selected


def signing_credential(secret: dict) -> dict:
    return {
        "accessKeyId": pick_text(secret, ("accessKeyId",)),
        "secretAccessKey": pick_text(secret, ("secretAccessKey",)),
        "securityToken": pick_text(secret, ("securityToken",)),
        "projectId": pick_text(secret, ("projectId",)),
    }


def _header_case(headers: dict) -> dict:
    known = {
        "authorization": "Authorization",
        "content-type": "Content-Type",
        "accept": "Accept",
        "host": "Host",
        "x-sdk-date": "X-Sdk-Date",
        "x-security-token": "X-Security-Token",
        "x-project-id": "X-Project-Id",
        "x-subscription-type": "X-Subscription-Type",
    }
    return {known.get(str(name).lower(), name): value
            for name, value in headers.items()}


def _read_control(response: dict, method: str) -> dict:
    status = int(response.get("_status") or 200)
    code = pick_text(response, ("error_code", "code"))
    detail = pick_text(response, ("error_msg", "error_message",
                                  "failed_reason", "message"))
    has_error = "error" in response and response["error"] is not None \
        and response["error"] != ""
    numeric = None
    for value in (response.get("error_code"), response.get("code")):
        try:
            numeric = float(value)
            break
        except (TypeError, ValueError):
            continue
    accepted = (200 <= status < 300 and code in ("", "0", "200")
                and numeric in (None, 0.0, 200.0)
                and not has_error
                and response.get("success") is not False
                and response.get("status") != "FAILED")
    if accepted:
        return response
    lower = detail.lower()
    expired = code in _CONTROL_EXPIRED_CODES and (
        code == "APIG.0307" or any(part in lower for part in _EXPIRED_PHRASES))
    if not detail:
        detail = "华为云接口拒绝了本次请求"
    if code:
        detail = f"{detail}（HTTP {status} / {code}）"
    elif status >= 400:
        detail = f"{detail}（HTTP {status}）"
    raise ControlError(status, detail, code=code, expired=expired)


def _http(method: str, url: str, headers: dict, body: bytes | None = None,
          timeout: int = 30) -> dict:
    return http_request(method, url, _header_case(headers), body,
                        timeout=timeout, include_status=True)


def _signed_cloud(secret: dict, method: str, path: str, body=None,
                  version: bool = False) -> dict:
    url = endpoints.CLOUD + path
    extra = {}
    if body is not None:
        extra["content-type"] = "application/json;charset=utf8"
    if version:
        extra["x-subscription-type"] = "v2"
    payload = signer.compact_json_body(body) if body is not None else b""
    headers = signer.sign(signing_credential(secret), "SDK", method, url,
                          payload, extra)
    headers["accept"] = "application/json"
    return _read_control(_http(method, url, headers, payload or None), method)


def _signed_gateway(secret: dict, method: str, path: str, body=None,
                    version: bool = False) -> dict:
    url = endpoints.gateway(pick_text(secret, _BASE_KEYS), path)
    extra = {}
    if body is not None:
        extra["content-type"] = "application/json;charset=utf8"
    if version:
        extra["x-subscription-type"] = "v2"
    payload = signer.compact_json_body(body) if body is not None else b""
    headers = signer.sign(signing_credential(secret), "V11", method, url,
                          payload, extra)
    headers["accept"] = "application/json"
    return _read_control(_http(method, url, headers, payload or None), method)


def cloud_call(secret: dict, method: str, path: str, body=None,
               version: bool = False) -> dict:
    return _signed_cloud(secret, method, path, body, version)


def gateway_call(secret: dict, method: str, path: str, body=None,
                 version: bool = False) -> dict:
    return _signed_gateway(secret, method, path, body, version)


def resolve_project(secret: dict) -> str:
    value = _signed_cloud(secret, "GET", "/v3/projects")
    for row in value.get("projects") if isinstance(value.get("projects"), list) else []:
        if isinstance(row, dict) and row.get("name") == endpoints.REGION \
                and row.get("enabled") is not False:
            project = pick_text(row, ("id",))
            if project:
                return project
    raise PlatformError("果办所在区域尚未初始化，请先在官方客户端登录；"
                        "这里不会创建云资源")


def permission(secret: dict) -> dict:
    value = _signed_cloud(secret, "GET", "/v1/claw/client-permission-validate",
                          version=True)
    model = (value.get("model_info")
             or (value.get("subscription") or {}).get("model_info")
             or value.get("modelInfo"))
    return {
        "account": pick_text(value, ("account_id",)),
        "principal": pick_text(value, ("principal_id",)),
        "model": model if isinstance(model, dict) else {},
    }


def apply_model(secret: dict, model: dict) -> None:
    auth = (model or {}).get("model_auth_info")
    key = pick_text(auth, ("model_app_key", "modelAppKey"))
    password = pick_text(auth, ("model_app_secret", "modelAppSecret"))
    if not key or not password:
        raise PlatformError("果办返回的模型信息缺少网关 Basic 凭据")
    raw = pick_text(model, ("model_api_url_base", "modelApiUrlBase"))
    if not raw:
        raise PlatformError("果办返回的模型信息缺少网关地址")
    if "://" not in raw:
        raw = "https://" + raw
    secret["baseUrl"] = endpoints.official_base(raw)
    secret["modelAppKey"] = key
    secret["modelAppSecret"] = password


def _parse_models(payload: dict) -> list[dict]:
    rows = payload.get("data") if isinstance(payload.get("data"), list) else payload
    if not isinstance(rows, list) or len(rows) > 4096:
        raise PlatformError("OfficeAce 模型目录格式未知，已保留旧清单")
    models, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        ident = str(row.get("id") or "").strip()
        if not ident or len(ident) > 512 or any(ord(ch) < 32 for ch in ident):
            raise PlatformError("OfficeAce 模型条目缺少有效名称，已保留旧清单")
        low = ident.lower()
        if low in seen:
            continue
        seen.add(low)
        model = {
            "id": ident,
            "name": str(row.get("display_name") or ident),
            "max_input_tokens": int(row.get("context_window") or 0),
        }
        for key in ("owned_by", "developer"):
            if isinstance(row.get(key), str):
                model[key] = row[key]
        models.append(model)
    return _whitelist(models)


def _whitelist(models: list[dict]) -> list[dict]:
    kept: list[tuple[str, bool, dict]] = []
    for model in models:
        ident = str(model.get("id") or "")
        variant = ident.lower().endswith("-zx")
        name = ident[:-3] if variant else ident
        key = name.lower()
        if key not in WHITELIST:
            continue
        row = dict(model)
        if variant:
            row["id"] = row["name"] = name
        index = next((i for i, (old, _, _) in enumerate(kept) if old == key), None)
        if index is None:
            kept.append((key, variant, row))
        elif kept[index][1] and not variant:
            kept[index] = (key, False, row)
    return [row for _, _, row in kept] if kept else models


def _attach_rates(models: list[dict], rates: list[tuple[str, float]]) -> None:
    index = {name: rate for name, rate in rates}
    for model in models:
        name = str(model.get("name") or "").lower()
        if name in index:
            model["rate"] = index[name]


def _parse_rate_rows(payload: dict) -> list[tuple[str, float]]:
    """解析 ``/v1/model-token-rates`` 的倍率表（模型名小写 → 倍率）。"""
    out = []
    rows = payload.get("models") if isinstance(payload, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("model_name") or "").strip().lower()
        try:
            rate = float(row.get("cost_coefficient"))
        except (TypeError, ValueError):
            continue
        if name and rate >= 0:
            out.append((name, rate))
    return out


def _models_from_rate_rows(rates: list[tuple[str, float]]) -> list[dict]:
    """倍率表 → 模型目录：按官方展示白名单收窄，空结果回退完整倍率表。"""
    rows = [{"id": name, "name": name, "rate": rate} for name, rate in rates]
    return _whitelist(rows) if rows else []


def models_from_rates(secret: dict) -> list[dict]:
    """从控制面倍率接口取模型目录（不经过模型网关 Basic 密钥）。

    ``/v2/models`` 走模型网关的 Basic 密钥，密钥会被上游按积分/套餐停用；
    而 ``/v1/model-token-rates`` 是控制面签名接口，返回同一批模型与倍率，
    与模型密钥是否可用、剩余积分是否为 0 无关。模型列表因此不应被后者拖垮。
    """
    value = gateway_call(secret, "GET", "/v1/model-token-rates")
    return _models_from_rate_rows(_parse_rate_rows(value))


def classify_extra(status: int, body: str):
    text = body or ""
    lower = text.lower()
    if "apig.1009" in lower or '"code":"1009"' in lower \
            or '"code":1009' in lower or '"error_code":1009' in lower:
        return "plan_limit"
    # 结构化错误帧（WASM 桥透传的 providerCode / upstream_code）：报文被截断
    # 或改写时仍能判定为额度/套餐问题，不再依赖 message 里有没有原话。
    code, upstream = _structured_error(text)
    if upstream == 1009 or code in ("officeace_points_exhausted",
                                     "officeace_subscription_required"):
        return "plan_limit"
    if status == 429 or any(code in lower for code in
                            ("81111", "81112", "81114", "apig.0308")):
        return "soft_rate"
    if "officeace_content_filter" in lower \
            or '"finish_reason":"content_filter"' in lower:
        return "client"
    return None


def _structured_error(text: str) -> tuple[str, int | None]:
    """错误帧里的 (providerCode, upstream_code)；不是 JSON 时返回空。"""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return "", None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "", None
    code = str(error.get("providerCode") or error.get("code") or "")
    try:
        upstream = error.get("upstream_code")
        return code, int(upstream) if upstream is not None else None
    except (TypeError, ValueError):
        return code, None


class OfficeAceClient(BaseClient):
    platform = "officeace"
    display_name = "OfficeAce 果办"
    refresh_margin = 30 * 60

    @property
    def uid(self) -> str:
        return identity(self.cred)

    def primary_token(self) -> str:
        # 模型网关用 Basic(appKey:appSecret)，没有 accessToken；编排层只要求
        # 主凭证非空，真正鉴权在 proxy 模块按 modelAppKey/Secret 组头。
        return pick_text(self.cred, ("modelAppKey",))

    def ensure_token(self) -> bool:
        # 对话只需模型 Basic，不因控制面 STS 临期而轮换 refreshToken；
        # 控制面方法（subscription/bonus）在明确过期时自行续期一次。
        if pick_text(self.cred, ("modelAppKey",)) \
                and pick_text(self.cred, ("modelAppSecret",)):
            return True
        return super().ensure_token()

    @property
    def access_expired(self) -> bool:
        # expiresAt 只描述控制面 STS 临时凭据；模型 Basic 口令没有到期机制，
        # 控制面临时凭据过期不能让已在模型网关可用的对话被 503 拦下。
        return False

    def has_control(self) -> bool:
        signing = signing_credential(self.cred)
        return bool(signing["accessKeyId"] and signing["secretAccessKey"])

    def control(self) -> dict:
        signing = signing_credential(self.cred)
        if not signing["accessKeyId"] or not signing["secretAccessKey"]:
            raise PlatformError("未配置控制面临时凭据（AK/SK）；对话仍可用，"
                                "请网页登录补齐余额与签到授权")
        if not signing["securityToken"]:
            raise PlatformError("缺少临时安全令牌，请重新登录补齐授权")
        return signing

    def can_refresh(self) -> bool:
        if not pick_text(self.cred, ("refreshToken",)):
            return False
        try:
            dpop.load_pair(self.cred.get("dpopKeyPair"))
        except ValueError:
            return False
        return True

    def refresh(self) -> bool:
        token = pick_text(self.cred, ("refreshToken",))
        if not token or not self.can_refresh():
            return False
        try:
            proof = dpop.proof(self.cred.get("dpopKeyPair"), "POST",
                               endpoints.TOKEN)
        except ValueError:
            self.mark_refresh_rejected(True)
            return False
        form = urlencode({
            "client_id": endpoints.CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": token,
        }).encode("ascii")
        headers = {"DPoP": proof,
                   "Content-Type": "application/x-www-form-urlencoded",
                   "Accept": "application/json"}
        try:
            response = http_request("POST", endpoints.TOKEN, headers, form,
                                    include_status=True, timeout=30)
        except PlatformError:
            return False
        status = int(response.get("_status") or 200)
        if status >= 400 or ("error" in response and response["error"] is not None
                             and response["error"] != ""):
            if status in (400, 401) or "invalid_grant" in str(response).lower():
                self.mark_refresh_rejected(True)
            return False
        temporary = response.get("credentials")
        if not isinstance(temporary, dict):
            return False
        ak = pick_text(temporary, ("access_key_id", "accessKeyId"))
        sk = pick_text(temporary, ("secret_access_key", "secretAccessKey"))
        security = pick_text(temporary, ("security_token", "securityToken"))
        refresh = pick_text(response, ("refresh_token", "refreshToken"))
        if not ak or not sk or not security or not refresh:
            return False
        self.cred["accessKeyId"] = ak
        self.cred["secretAccessKey"] = sk
        self.cred["securityToken"] = security
        self.cred["refreshToken"] = refresh
        project = pick_text(temporary, ("project_id", "projectId"))
        if project:
            self.cred["projectId"] = project
        expires = parse_ms(temporary.get("expiration"))
        self.cred["expiresAt"] = (expires / 1000.0 if expires > 0
                                  else time.time() + 2 * 3600)
        for target, keys in (("accountName", ("account_name",)),
                             ("principalId", ("principal_id",))):
            value = pick_text(response, keys)
            if value:
                self.cred[target] = value
        self.cred["_refresh_rejected"] = False
        return True

    def _retry(self, call):
        try:
            return call()
        except ControlError as error:
            if error.expired and self.can_refresh() and self.refresh_now():
                try:
                    return call()
                except ControlError as again:
                    raise PlatformError(again.message) from again
            raise PlatformError(error.message) from error

    def cloud(self, method: str, path: str, body=None, version: bool = False):
        """云接口调用；保留 ControlError 的状态码/业务码供开通流程判定。"""
        self.control()
        try:
            return cloud_call(self.cred, method, path, body, version)
        except ControlError as error:
            if error.expired and self.can_refresh() and self.refresh_now():
                return cloud_call(self.cred, method, path, body, version)
            raise

    def gateway(self, method: str, path: str, body=None, version: bool = False):
        self.control()
        try:
            return gateway_call(self.cred, method, path, body, version)
        except ControlError as error:
            if error.expired and self.can_refresh() and self.refresh_now():
                return gateway_call(self.cred, method, path, body, version)
            raise

    def permission_info(self) -> dict:
        self.control()
        try:
            return permission(self.cred)
        except ControlError as error:
            if error.expired and self.can_refresh() and self.refresh_now():
                return permission(self.cred)
            raise

    def subscription(self) -> dict:
        self.control()
        return self._retry(lambda: gateway_call(
            self.cred, "GET", "/v1/subscription", version=True))

    def rates(self) -> list[tuple[str, float]]:
        self.control()
        value = self._retry(lambda: gateway_call(
            self.cred, "GET", "/v1/model-token-rates"))
        return _parse_rate_rows(value)

    def _models_from_control(self) -> list[dict]:
        """控制面倍率表 → 模型目录；失败返回空表而不是抛错。"""
        try:
            return _models_from_rate_rows(self.rates())
        except (PlatformError, ControlError):
            return []

    def bonus(self) -> dict:
        self.control()
        return self._retry(lambda: gateway_call(
            self.cred, "POST", "/v1/subscription/bonus/claim", body={},
            version=True))

    def _ensure_project(self) -> None:
        if pick_text(self.cred, ("projectId",)):
            return
        try:
            project = resolve_project(self.cred)
        except Exception:  # noqa: BLE001 - 与参考一致：项目查询是 best-effort
            return
        if project:
            self.cred["projectId"] = project
            self._persist_safely()

    def fetch_models(self) -> list[dict]:
        base = endpoints.official_base(pick_text(self.cred, _BASE_KEYS))
        key = pick_text(self.cred, ("modelAppKey", "model_app_key"))
        secret = pick_text(self.cred, ("modelAppSecret", "model_app_secret"))
        if not key or not secret:
            raise PlatformError("OfficeAce 缺少模型网关 Basic 凭据")
        headers = {"Authorization": _basic_header(key, secret),
                   "Accept": "application/json"}
        response = http_request("GET", f"{base}/models", headers,
                                include_status=True, timeout=30)
        status = int(response.get("_status") or 200)
        if status >= 400 or ("error" in response and response["error"] is not None
                             and response["error"] != "") \
                or response.get("error_code") not in (None, "", "0", 0, "200", 200):
            message = pick_text(response, ("error_msg", "message", "msg"))
            code = pick_text(response, ("error_code", "code"))
            if status == 401 and code == "APIG.1009":
                # 模型网关 Basic 密钥被停用（常见于积分耗尽）并不影响控制面：
                # 倍率接口返回同一批模型，用它继续给出目录，不再把列表失败
                # 归因成「没有积分」。
                models = self._models_from_control()
                if models:
                    return models
                raise PlatformError(self._apig_1009_hint())
            raise PlatformError(message or f"OfficeAce 模型目录请求失败"
                                           f"（HTTP {status}）")
        models = _parse_models(response)
        try:
            _attach_rates(models, self.rates())
        except (PlatformError, ControlError):
            pass
        return models

    def _apig_1009_hint(self) -> str:
        # 这是「模型网关基本目录」与「控制面倍率表」都失败后的兜底文案；
        # 不再断言模型列表依赖积分（控制面已证明二者独立）。
        if not self.has_control():
            return ("果办模型网关拒绝当前密钥（APIG.1009），且账号缺少控制面凭据，"
                    "无法从倍率接口补取目录；请网页登录补齐授权")
        return ("果办模型网关拒绝了当前模型密钥（APIG.1009），控制面倍率表也未能"
                "返回模型；请核对套餐状态与剩余积分后重试")

    def query_credits_detail(self) -> dict:
        return self.subscription()

    def query_credits_only(self) -> str:
        try:
            report = sub.summarize(self.subscription())
        except (PlatformError, ControlError):
            return ""
        available = report.get("available")
        if isinstance(available, (int, float)):
            return f"当前积分: {int(available)}"
        return ""

    def run_checkin(self) -> dict:
        result = {"platform": self.platform, "uid": self.uid}
        try:
            if self.needs_refresh() and self.can_refresh():
                self.refresh_now()
            before = self.subscription()
        except (PlatformError, ControlError) as error:
            result["ok"] = False
            result["status"] = f"查询套餐失败: {error}"
            return result

        status = str(before.get("subscribe_status") or "")
        if status == "UNSUBSCRIBED":
            result["ok"] = False
            result["status"] = _SUBSCRIPTION_REQUIRED
            return result
        if status in ("EXPIRED", "FROZEN"):
            result["ok"] = False
            result["status"] = "果办套餐已到期或被冻结，请在官方客户端处理；这里不会自动续费"
            return result
        if status != "SUBSCRIBED":
            result["ok"] = False
            result["status"] = "无法确认果办套餐状态，未执行签到，请先查询套餐"
            return result
        if sub.checked_in_today(before):
            result["ok"] = True
            result["status"] = "今日已签到"
            result["credits"] = self.query_credits_only()
            return result

        before_bonuses = sub.bonuses(before)
        try:
            self._ensure_project()
            after = self.bonus()
        except ControlError as error:
            result["ok"] = False
            result["status"] = (f"签到失败: {error.message}"
                                if not error.expired else "临时凭据已过期，请重新登录后重试")
            return result
        except PlatformError as error:
            result["ok"] = False
            result["status"] = f"签到失败: {error}"
            return result

        rows = after.get("bonus_skus")
        if not isinstance(rows, list):
            result["ok"] = False
            result["status"] = "官方没有返回有效奖励结算结果，请先查询积分后重试"
            return result
        new_bonuses = sub.bonuses(after)
        if len(new_bonuses) != len(rows):
            result["ok"] = False
            result["status"] = "官方奖励条目格式未知，请先查询明细，不要重复提交"
            return result

        gained = 0.0
        old_by_id = {row["id"]: row for row in before_bonuses}
        for row in new_bonuses:
            remaining = row.get("remaining")
            if remaining is None:
                result["ok"] = False
                result["status"] = "官方奖励余额未能确认，请先查询积分明细"
                return result
            previous = old_by_id.get(row["id"])
            delta = (remaining if previous is None
                     else remaining - (previous.get("remaining") or 0.0))
            gained += max(0.0, delta)
        result["ok"] = True
        result["status"] = (f"已领取 {gained:.0f} 积分" if gained > 0
                            else "今天没有可领的奖励（或已领过）")
        result["credits"] = self.query_credits_only()
        return result

    def probe(self) -> dict:
        try:
            normalized = normalize_import(self.cred)
        except ValueError as error:
            raise PlatformError(str(error)) from error
        self.cred.clear()
        self.cred.update(normalized)
        self.fetch_models()
        return self.to_cred()

    def to_cred(self) -> dict:
        out = {key: value for key, value in self.cred.items()
               if not str(key).startswith("_")}
        if out.get("modelAppKey"):
            out.setdefault("uid", identity(out))
        return out


def parse_quota(payload) -> dict:
    from ...clients.credit_parse import parse_officeace
    return parse_officeace(payload)