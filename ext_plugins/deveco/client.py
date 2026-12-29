"""DevEco Code 平台客户端（额度查询、模型清单、JWT 续期与凭证测活）。"""
import json
import time

from app.platforms.base import BaseClient, PlatformError, http_request

from . import oauth, store
from .protocol import (
    ACCESS_TTL_SECONDS,
    CREDIT_QUERY_PATH,
    MODEL_CONFIG_PATH,
    REFRESH_LEAD_SECONDS,
    STUDIO,
    USAGE_QUOTA_PATH,
    hex32,
    is_jwt_shape,
    models_of,
    remember_models,
    suspension_of,
    suspended_words,
)


def _num_eq(value, expected) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == expected)


def _resp_text(resp: dict) -> str:
    """http_request 返回体 → 文本（错误文案/停用识别的原文）。"""
    if "_raw" in resp:
        return str(resp.get("_raw") or "")
    if "_data" in resp:
        return json.dumps(resp.get("_data"), ensure_ascii=False)
    return json.dumps({k: v for k, v in resp.items() if k != "_status"},
                      ensure_ascii=False)


def _resp_body(resp: dict) -> dict | None:
    if "_raw" in resp:
        return None
    data = resp.get("_data")
    if isinstance(data, dict):
        return data
    if "_data" in resp:
        return None
    return {k: v for k, v in resp.items() if k != "_status"}


class DevEcoClient(BaseClient):
    """``refreshToken``（华为 JWT）是长期凭证；``accessToken`` 30 分钟自动续期。"""

    platform = "deveco"
    display_name = "DevEco Code"
    refresh_margin = REFRESH_LEAD_SECONDS

    @property
    def jwt(self) -> str:
        return str(self.cred.get("refreshToken") or "").strip()

    # --- 续期 ---------------------------------------------------------------
    def refresh(self) -> bool:
        jwt = self.jwt
        if not jwt:
            self.mark_refresh_rejected(True)
            return False
        try:
            got = oauth.check_jwt(jwt, True)
        except oauth.JwtExpired:
            self.mark_refresh_rejected(True)
            return False
        except PlatformError:
            # 网络/5xx 不算登录失效：保留旧 accessToken，由调用方按 503 暂缓
            return False
        if not got.get("real_name"):
            self.mark_refresh_rejected(True)
            return False
        now = time.time()
        self.cred["accessToken"] = got["access"]
        self.cred["refreshToken"] = jwt
        self.cred["expiresAt"] = now + ACCESS_TTL_SECONDS
        self.cred["issuedAt"] = now
        self.cred["_refresh_rejected"] = False
        return True

    def run_checkin(self) -> dict:
        return {
            "platform": self.platform,
            "uid": str(self.cred.get("uid") or ""),
            "ok": True,
            "status": "DevEco Code 无签到任务",
        }

    # --- 测活（粘贴 JWT 保存前）----------------------------------------------
    def probe(self) -> dict:
        jwt = self.jwt
        if not is_jwt_shape(jwt):
            raise PlatformError(
                "不是有效的 JWT 令牌（需要三段点分的华为 JWT，或包含 jwtToken 的 JWT.json）")
        credentials = oauth.signed_in(jwt, time.time())
        self.cred.clear()
        self.cred.update(credentials)
        self.cred["_refresh_rejected"] = False
        return self.to_cred()

    # --- 模型清单 -----------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        jwt = self.jwt
        hold = store.get_hold(jwt)
        if hold:
            raise PlatformError(suspended_words(hold))
        token = self.primary_token()
        if not token:
            raise PlatformError("缺少 accessToken，请重新登录")
        resp = http_request(
            "GET", f"{STUDIO}{MODEL_CONFIG_PATH}",
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=15, include_status=True)
        status = int(resp.get("_status", 200) or 200)
        if status == 403:
            found = suspension_of(_resp_text(resp), time.time())
            if found:
                store.add_hold(jwt, found)
                raise PlatformError(suspended_words(found))
        if status in (401, 403):
            raise PlatformError(f"DevEco Code 拒绝了该登录（HTTP {status}），请重新登录")
        if status != 200:
            raise PlatformError(f"DevEco Code 模型清单返回 HTTP {status}")
        body = _resp_body(resp)
        if body is None:
            raise PlatformError("DevEco Code 未返回模型列表")
        try:
            rows = models_of(body)
        except ValueError as exc:
            raise PlatformError(str(exc)) from exc
        if not rows:
            raise PlatformError("DevEco Code 返回空模型列表")
        remember_models(rows)
        return [{"id": row["id"], "name": row["name"],
                 "context_window": row["context_window"]} for row in rows.values()]

    # --- 额度 ---------------------------------------------------------------
    def query_credits_detail(self) -> dict:
        """返回 ``credits.parse_deveco`` 的输入载荷（积分或回退用量窗口）。"""
        jwt = self.jwt
        hold = store.get_hold(jwt)
        if hold:
            return {"_deveco_usage": True, "_suspended": hold}
        token = self.primary_token()
        if not token:
            return {"_deveco_usage": True,
                    "credits": {"status": 401, "body": None,
                                "text": "缺少 accessToken"}}
        credit_resp = http_request(
            "POST", f"{STUDIO}{CREDIT_QUERY_PATH}",
            {"Authorization": f"Bearer {token}", "lang": "cn",
             "Content-Type": "application/json;charset=UTF-8"},
            timeout=15, include_status=True)
        status = int(credit_resp.get("_status", 200) or 200)
        body = _resp_body(credit_resp)
        raw = {
            "_deveco_usage": True,
            "credits": {"status": status, "body": body,
                        "text": _resp_text(credit_resp)},
        }
        code = body.get("code") if isinstance(body, dict) else None
        not_built = (status in (404, 501)
                     or (status == 401 and _num_eq(code, 124002)))
        disabled = status == 200 and _num_eq(code, 409)
        if not_built or disabled:
            quota_resp = http_request(
                "POST", f"{STUDIO}{USAGE_QUOTA_PATH}",
                {"Authorization": f"Bearer {token}", "lang": "cn",
                 "Content-Type": "application/json", "Chat-Id": hex32()},
                timeout=15, include_status=True)
            raw["quota"] = {
                "status": int(quota_resp.get("_status", 200) or 200),
                "body": _resp_body(quota_resp),
                "text": _resp_text(quota_resp),
            }
        return raw