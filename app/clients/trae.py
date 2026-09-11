"""Trae (字节 Trae Work 积分) 客户端。

移植自 auto-checkin-master/checkin.py 的 Trae 类，逻辑保持一致：
- 鉴权头 Authorization: Cloud-IDE-JWT + x-device-id + X-User-Region
- 1001 认证失败自动刷新重试；9074 服务端限流自动重试

设备号（x-device-id）优先级：
  1. 本机 Trae 桌面客户端 storage.json 的 Aha 数字号（iCubeAuthInfo://icube-dc:，
     15~16 位纯数字）。claim 会校验设备标识，hex/UUID 会被风控判为非客户端设备，
     返回误导性 9074「当前参与用户太多」——实测 Aha 数字号 claim 直接成功。
  2. 凭证中保存的 deviceId（OAuth 登录时绑定）
"""
import re
import time
import uuid
from pathlib import Path

from .base import BaseClient, PlatformError, http_request, user_id_from_jwt
from .trae_device import get_trae_device

BASE = "https://api.trae.cn"
AUTH_BASE = "https://api.trae.com.cn"
UA = "Trae/0.1.43"
CLIENT_ID = "en1oxy7wnw8j9n"

# 额度/签到类接口（api.trae.cn）的客户端指纹 UA 与版本。
# 实测：2026-09 起新签发 JWT 会校验设备指纹，仅带 Authorization 会 401，
# 必须携带完整指纹头（见 TraeWorkAssistant src-tauri/commands/accounts.rs）。
QUOTA_UA = "VSCode 1.107.1 (TRAE SOLO CN)"
QUOTA_APP_VERSION = "0.1.45"

CLAIM_RETRIES = 3

_aha_key_re = re.compile(r"iCubeAuthInfo://icube-dc:(\d{15,16})(?!\d)")
_storage_candidates = [
    Path.home() / "AppData" / "Roaming" / "TRAE SOLO CN",
    Path.home() / "AppData" / "Roaming" / "Trae CN",
    Path.home() / "AppData" / "Roaming" / "Trae",
]


def resolve_aha_device_id(fallback: str = "") -> str:
    """优先取本机 Trae 桌面客户端的 Aha 数字号；否则用 fallback。"""
    for base in _storage_candidates:
        storage = base / "User" / "globalStorage" / "storage.json"
        try:
            if not storage.is_file():
                continue
            m = _aha_key_re.search(storage.read_text(encoding="utf-8",
                                                      errors="replace"))
            if m:
                return m.group(1)
        except OSError:
            continue
    return fallback


class TraeClient(BaseClient):
    platform = "trae"
    display_name = "Trae"

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.user_id = self.cred.get("userId", "") or ""
        if not self.user_id:
            self.user_id = user_id_from_jwt(self.cred.get("accessToken", ""))
        self.refresh_rejected = False
        # 设备号：本机 Aha 数字号优先（风控关键），否则用登录绑定的 deviceId
        self.device_id = resolve_aha_device_id(self.cred.get("deviceId", "") or "")

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        self.refresh_rejected = False
        headers = {"Content-Type": "application/json"}
        body = {
            "ClientID": CLIENT_ID,
            "RefreshToken": self.cred.get("refreshToken", ""),
            "ClientSecret": "-",
            "UserID": self.user_id or "",
        }
        try:
            data = http_request(
                "POST", f"{AUTH_BASE}/cloudide/api/v3/trae/oauth/ExchangeToken",
                headers, body)
        except PlatformError:
            return False

        result = data.get("Result") or data.get("data") or {}
        new_access = result.get("Token") or result.get("AccessToken") \
            or result.get("access_token")
        new_refresh = result.get("RefreshToken") or result.get("refresh_token") \
            or self.cred.get("refreshToken")
        expire_at = result.get("TokenExpireAt") or result.get("expiresAt")

        if not new_access:
            err = ((data.get("ResponseMetadata") or {}).get("Error") or {}).get("Code")
            if err:
                self.refresh_rejected = True
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        self.cred["refreshToken"] = new_refresh
        if expire_at:
            self.cred["expiresAt"] = expire_at / 1000 if expire_at > 1e12 else expire_at
        else:
            self.cred["expiresAt"] = time.time() + 3600
        self.cred["_refresh_rejected"] = False
        return True

    # --- 业务接口 -----------------------------------------------------------
    def _auth_headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Cloud-IDE-JWT {self.cred.get('accessToken', '')}",
            "x-device-id": self.device_id,
            "X-User-Region": "CN",
            "User-Agent": UA,
        }

    def check_status(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/ug/checkin_credits/status",
            self._auth_headers(), body={})

    def do_claim(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/ug/checkin_credits/claim",
            self._auth_headers(), body={})

    def query_credits(self) -> dict:
        return http_request(
            "POST", f"{BASE}/trae/api/v2/pay/ide_user_ent_usage",
            self._auth_headers(), body={})

    # --- 额度明细（结构化，供可视化） ---------------------------------------
    def _quota_headers(self) -> dict:
        """额度/签到类接口所需的完整客户端指纹头。

        api.trae.cn 会校验设备指纹，缺头会 401。设备三元组按 uid 确定性派生，
        跨重启稳定（见 trae_device.get_trae_device）。
        """
        dev = get_trae_device(self.cred)
        at = self.cred.get("accessToken", "")
        return {
            "accept": "*/*",
            "accept-language": "zh-CN",
            "authorization": f"Cloud-IDE-JWT {at}",
            "content-type": "application/json",
            "user-agent": QUOTA_UA,
            "x-market-client-id": QUOTA_UA,
            "x-market-user-id": dev["market_user_id"],
            "x-user-region": "CN",
            "x-device-id": dev["device_id"],
            "x-lgw-req-sdk-type": "3",
            "package-type": "stable_cn",
            "x-request-id": uuid.uuid4().hex,
            "x-lscbd-aid": "787976",
            "x-lscbd-platform": "windows",
            "app-version": QUOTA_APP_VERSION,
            "x-tt-trace-id": f"00-{uuid.uuid4().hex[:16]}-01",
            "vscode-sessionid": dev["session_id"],
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "no-cors",
            "sec-fetch-site": "none",
        }

    def query_credits_detail(self) -> dict:
        """查询额度明细，返回平台原始响应。

        必须带 ``{"require_usage": true, "req_source": 2}`` 请求体与完整指纹头。
        """
        return http_request(
            "POST", f"{BASE}/trae/api/v2/pay/ide_user_ent_usage",
            self._quota_headers(), body={"require_usage": True, "req_source": 2})

    # --- 主流程 -------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "trae", "userId": self.user_id}

        if self.needs_refresh():
            if self.refresh():
                if not self.user_id:
                    self.user_id = user_id_from_jwt(self.cred["accessToken"])
                self._persist()
            elif self.refresh_rejected and self.cred.get("expiresAt", 0) <= time.time():
                result["ok"] = False
                result["status"] = "token 失效，请重新登录"
                return result
            elif self.refresh_rejected:
                # refreshToken 已失效，但 accessToken 尚未过期：继续用旧 token
                self._persist()
            else:
                self._persist()
        else:
            self._persist()

        # 先查状态（免费请求）。已签到立即收手，不消耗 claim。
        try:
            st = self.check_status()
        except PlatformError as e:
            result["ok"] = False
            result["status"] = f"查询状态失败: {e}"
            return result

        if st.get("code") == 1001:
            fail = self._handle_auth_failure("查询状态")
            if fail:
                result["ok"] = False
                result["status"] = fail
                return result
            try:
                st = self.check_status()
            except PlatformError as e:
                result["ok"] = False
                result["status"] = f"查询状态失败: {e}"
                return result
            if st.get("code") == 1001:
                result["ok"] = False
                result["status"] = "认证失败，无法确认领取状态"
                return result

        if st.get("checked_in"):
            cr = st.get("credits", 0)
            result["status"] = "今日已领取（status 确认）"
            if cr:
                result["status"] += f" +{cr}"
            result["ok"] = True
            self._query_credits_safe(result)
            return result

        # 领取积分（服务端可能限流返回 9074，重试几次）
        r = None
        auth_retried = False
        status = None
        for attempt in range(1, CLAIM_RETRIES + 1):
            try:
                if attempt > 1:
                    st2 = self.check_status()
                    if st2 and st2.get("checked_in"):
                        result["status"] = "今日已领取（重试前确认）"
                        result["ok"] = True
                        self._query_credits_safe(result)
                        return result
                r = self.do_claim()
                code = r.get("code")
                if code == 9074 and attempt < CLAIM_RETRIES:
                    wait = 20 * attempt
                    status = f"服务端限流(9074)，{wait}秒后重试({attempt}/{CLAIM_RETRIES})"
                    time.sleep(wait)
                    continue
                if code == 1001 and not auth_retried:
                    fail = self._handle_auth_failure("领取")
                    if fail:
                        result["ok"] = False
                        result["status"] = fail
                        return result
                    auth_retried = True
                    continue
                break
            except PlatformError as e:
                result["ok"] = False
                result["status"] = f"领取请求失败: {e}"
                return result

        result["status"] = self._parse_claim_result(r)
        result["ok"] = ("领取成功" in result["status"]) or ("今日已领取" in result["status"])

        self._query_credits_safe(result)
        return result

    def _handle_auth_failure(self, where: str) -> str | None:
        """1001 时刷新一次。返回 None 表示刷新成功可重试；返回字符串表示应结束。"""
        if self.refresh_rejected:
            return "token 失效，请重新登录"
        if self.refresh():
            if not self.user_id:
                self.user_id = user_id_from_jwt(self.cred["accessToken"])
            self._persist()
            return None
        if self.refresh_rejected:
            return "token 失效，请重新登录"
        return f"认证失败，无法确认领取状态（{where}刷新未成功）"

    def _query_credits_safe(self, result: dict) -> None:
        try:
            parsed = self._parse_credits(self.query_credits())
            if str(parsed).startswith("当前积分"):
                result["credits"] = parsed
        except PlatformError as e:
            result["credits"] = f"查询积分失败: {e}"

    def query_credits_only(self) -> str:
        try:
            parsed = self._parse_credits(self.query_credits())
            return parsed if str(parsed).startswith("当前积分") else ""
        except PlatformError:
            return ""

    @staticmethod
    def _parse_claim_result(r: dict) -> str:
        if not r:
            return "领取请求无响应"
        code = r.get("code")
        msg = r.get("message") or r.get("Message") or ""
        data = r.get("data") or r.get("Result") or {}
        if code in (0, 200) or r.get("success") or data.get("success"):
            return "领取成功"
        if code == 9074:
            return f"服务端限流，领取失败 ({msg})"
        for kw in ("已签到", "已领取", "明日再来", "already", "checked", "claimed"):
            if kw in str(msg) or kw in str(r):
                return f"今日已领取 ({msg})"
        if code == 1001:
            return f"认证失败，无法确认领取状态 ({msg})"
        return f"领取结果: code={code} msg={msg}"

    @staticmethod
    def _parse_credits(r: dict) -> str:
        if r.get("_status"):
            return ""
        packs = r.get("user_entitlement_pack_list") or []
        if packs:
            total = 0
            parts = []
            for pk in packs:
                quota = (pk.get("entitlement_base_info") or {}).get("quota") \
                    or pk.get("quota") or {}
                limit = quota.get("credits_limit") or 0
                if limit:
                    name = pk.get("group_name") or pk.get("display_desc") or ""
                    parts.append(f"{name}={limit}")
                    total += limit
            if parts:
                return f"当前积分: {total} ({', '.join(parts[:3])})"
            return str(packs[0])[:120]
        data = r.get("data") or r.get("Result") or {}
        credits = (data.get("credits") or data.get("balance")
                   or data.get("totalCredits") or data.get("workCredits"))
        if credits is None:
            return ""
        return f"当前积分: {credits}"

    def to_cred(self) -> dict:
        out = {
            "userId": self.user_id,
            "accessToken": self.cred.get("accessToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            # 保存解析后的设备号（Aha 号优先），Docker 等无本机客户端环境直接可用
            "deviceId": self.device_id,
            "screenName": self.cred.get("screenName", ""),
        }
        # 额度/反代用的稳定设备指纹，需随凭证一起持久化
        fp = self.cred.get("deviceFingerprint")
        if isinstance(fp, dict) and fp:
            out["deviceFingerprint"] = fp
        return out
