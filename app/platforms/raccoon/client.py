"""商汤小浣熊（xiaohuanxiong.com）客户端。

* **模型/对话**：``POST {llmBase}/chat/completions``，``Authorization: Bearer``；
  模型清单 ``GET {llmBase}/model_catalog``。
* **额度**：``GET {main}/api/web/points/v1/balance``，钱包字段
  ``daily_points`` / ``monthly_points`` / ``reward_points`` / ``topup_points``。
* **每日「签到」**：小浣熊没有签到接口，福利走**桌面端登录积分**链路——
  官方客户端启动时打 ``GET /api/web/office/v3/setting_info``（按天幂等发放），
  签到链再读 ``GET /api/web/points/v1/bills`` 核对今日实际入账。
* **续期**：``POST {auth}/refresh``（body ``{"refresh_token": ...}``），
  响应 ``data.access_token`` / ``data.refresh_token``。

参考：Agent2API ``providers/raccoon``。
"""
import os
from datetime import datetime, timedelta, timezone

from ..base import BaseClient, PlatformError, http_request
from ...clients import jwt_util

DEFAULT_MAIN_SITE = "https://xiaohuanxiong.com"
DEFAULT_AUTH_API = "https://xiaohuanxiong.com/api/web/auth/v1"
DEFAULT_LLM_BASE = "https://xiaohuanxiong.com/api/web/llm/v2"

WALLET_LABELS = (
    ("daily_points", "每日积分"),
    ("monthly_points", "每月会员积分"),
    ("reward_points", "奖励积分"),
    ("topup_points", "充值积分"),
)

DESKTOP_CLIENT_HEADERS = {
    "X-Client-Platform": "desktop-windows",
    "X-Client-Version": "v1.0.0",
}


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip().rstrip("/") or default


def main_site_url() -> str:
    return _env("RACCOON_MAIN_SITE_URL", DEFAULT_MAIN_SITE)


def auth_api_base() -> str:
    return _env("RACCOON_AUTH_API_BASE", DEFAULT_AUTH_API)


def llm_base_url() -> str:
    return _env("RACCOON_LLM_BASE_URL", DEFAULT_LLM_BASE)


def beijing_today() -> str:
    """上游自然日按北京时间（UTC+8 零点）切分，与机器时区无关。"""
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def user_id_of_token(token: str) -> str:
    claims = jwt_util.decode_claims(token)
    if not claims:
        return ""
    for key in ("sid", "iss"):
        value = jwt_util.hex_id_to_decimal(claims.get(key))
        if value:
            return value
    for key in ("sub", "id", "user_id"):
        text = jwt_util.js_text(claims.get(key)).strip()
        if text:
            return text
    return ""


def name_of_token(token: str) -> str:
    claims = jwt_util.decode_claims(token) or {}
    return str(claims.get("name") or "").strip()


def _to_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or abs(num) == float("inf"):
        return None
    return int(num // 1)


class RaccoonClient(BaseClient):
    platform = "raccoon"
    display_name = "商汤小浣熊"

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        token = str(self.cred.get("accessToken") or self.cred.get("token") or "").strip()
        token = jwt_util.strip_bearer(token)
        if token:
            self.cred["accessToken"] = token
        if not self.cred.get("uid") and token:
            uid = user_id_of_token(token)
            if uid:
                self.cred["uid"] = uid
        if not self.cred.get("name") and token:
            name = name_of_token(token)
            if name:
                self.cred["name"] = name

    @property
    def token(self) -> str:
        return str(self.cred.get("accessToken") or "")

    def primary_token(self) -> str:
        return self.token

    # --- token 刷新 --------------------------------------------------------
    def refresh(self) -> bool:
        refresh_token = str(self.cred.get("refreshToken") or "").strip()
        if not refresh_token:
            return False
        try:
            resp = http_request(
                "POST", f"{auth_api_base()}/refresh",
                {"Content-Type": "application/json"},
                body={"refresh_token": jwt_util.strip_bearer(refresh_token)},
                timeout=30,
            )
        except PlatformError:
            return False

        status = resp.get("_status")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        access = jwt_util.strip_bearer(str(data.get("access_token") or ""))
        if not access:
            if status in (401, 403) or str(resp.get("code") or "") not in ("", "0"):
                self.mark_refresh_rejected(True)
            return False

        next_refresh = jwt_util.strip_bearer(str(data.get("refresh_token") or "")) \
            or refresh_token
        self.cred["accessToken"] = access
        self.cred["refreshToken"] = next_refresh
        self.cred["expiresAt"] = jwt_util.expiry_seconds(access, self.expires_at)
        uid = user_id_of_token(access)
        if uid:
            self.cred["uid"] = uid
        self.cred["_refresh_rejected"] = False
        return True

    # --- 请求封装 ----------------------------------------------------------
    def _request(self, method: str, url: str, extra_headers: dict | None = None,
                 body: dict | None = None, timeout: int = 20) -> dict:
        headers = {"Accept": "application/json",
                   "Authorization": f"Bearer {jwt_util.strip_bearer(self.token)}"}
        headers.update(extra_headers or {})
        return http_request(method, url, headers, body=body, timeout=timeout)

    def _get_data(self, path: str, extra_headers: dict | None = None,
                  timeout: int = 20) -> dict:
        resp = self._request("GET", f"{main_site_url()}{path}", extra_headers,
                             timeout=timeout)
        if resp.get("_status") == 401:
            raise PlatformError("登录态已过期，请重新授权")
        if resp.get("_status") and resp["_status"] != 200:
            raise PlatformError(f"小浣熊接口返回 HTTP {resp['_status']}")
        code = resp.get("code")
        if code not in (None, 0, "0"):
            raise PlatformError(str(resp.get("message") or resp.get("msg")
                                    or f"小浣熊接口返回 code={code}"))
        data = resp.get("data")
        return data if isinstance(data, dict) else resp

    # --- 额度 --------------------------------------------------------------
    def query_credits_detail(self) -> dict:
        return self._request("GET", f"{main_site_url()}/api/web/points/v1/balance",
                             timeout=20)

    def query_entitlement(self) -> dict | None:
        try:
            return self._get_data("/api/web/auth/v1/entitlement_info")
        except PlatformError:
            return None

    def query_credits_only(self) -> str:
        try:
            data = self.query_balance()
        except PlatformError:
            return ""
        if data.get("available_points") is None:
            return ""
        return f"当前积分: {_to_int(data.get('available_points')) or 0}"

    def query_balance(self) -> dict:
        return self._get_data("/api/web/points/v1/balance")

    # --- 每日签到（桌面登录积分）-------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "raccoon", "uid": self.cred.get("uid", "")}
        if not self.token:
            result.update(ok=False, status="凭证缺少 accessToken")
            return result
        if not self.ensure_token():
            result.update(ok=False, status="登录态已过期，请重新授权")
            return result

        # ① 每日积分发放触发器（按天幂等）；失败不阻断账单核对
        try:
            self._get_data("/api/web/office/v3/setting_info",
                           {**DESKTOP_CLIENT_HEADERS, "X-Raccoon-Language": "zh"},
                           timeout=20)
            grant_error = ""
        except PlatformError as e:
            grant_error = str(e)
            if "登录态" in grant_error:
                result.update(ok=False, status=grant_error)
                return result

        # ② 账单核对今日入账（慢接口独立超时；失败降级）
        today = beijing_today()
        try:
            bills = self._get_data(
                "/api/web/points/v1/bills?paging.limit=20&paging.offset=0",
                timeout=25)
            items = bills.get("items") if isinstance(bills.get("items"), list) else []
            granted = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                points = _to_int(item.get("points")) or 0
                created = str(item.get("created_at") or "")
                if points > 0 and created[:10] == today:
                    granted += points
            bills_error = ""
        except PlatformError as e:
            granted, bills_error = 0, str(e)

        if granted > 0:
            status = f"今日积分 +{granted}"
        elif bills_error:
            status = "未能核对今日入账"
        else:
            status = "今日未见积分入账（可能已领取）"
        extra = [x for x in (grant_error, bills_error) if x]
        if extra:
            status += "；" + "；".join(extra)
        result["ok"] = granted > 0
        result["status"] = status
        try:
            data = self.query_balance()
            available = _to_int(data.get("available_points"))
            result["credits"] = f"当前积分: {available}" if available is not None else ""
        except PlatformError:
            result["credits"] = ""
        return result

    # --- 模型清单 ----------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        resp = http_request("GET", f"{llm_base_url()}/model_catalog", {
            "Accept": "application/json",
            "Authorization": f"Bearer {jwt_util.strip_bearer(self.token)}",
        }, timeout=15)
        if resp.get("_status") and resp["_status"] != 200:
            raise PlatformError(f"模型接口返回 HTTP {resp['_status']}")
        if resp.get("code") not in (None, 0, "0"):
            raise PlatformError(f"模型接口返回 code={resp.get('code')}")

        found: list[dict] = []
        seen: set[str] = set()

        def walk(node):
            if isinstance(node, dict):
                # /model_catalog 的模型条目字段是 model_name；不要拿分类对象的
                # ``name`` 当模型（那会把「对话」「办公」这类类目名混进清单）。
                mid = str(node.get("model_name") or "").strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    item = {"id": mid,
                            "name": str(node.get("display_name")
                                        or node.get("displayName") or mid)}
                    ctx = node.get("context_window") or node.get("contextWindow")
                    if isinstance(ctx, (int, float)) and ctx > 0:
                        item["max_input_tokens"] = int(ctx)
                    found.append(item)
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(resp.get("data") if isinstance(resp.get("data"), (dict, list)) else resp)
        if not found:
            raise PlatformError("模型接口返回空列表")
        return found

    def to_cred(self) -> dict:
        out = {
            "accessToken": self.token,
            "refreshToken": str(self.cred.get("refreshToken") or ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            "uid": self.cred.get("uid", ""),
        }
        if self.cred.get("name"):
            out["name"] = self.cred["name"]
        for key in ("office_identity", "office_org_name", "office_org_role", "email"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out