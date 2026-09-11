"""WorkBuddy (腾讯 CodeBuddy 国内版) 客户端。

移植自 auto-checkin-master/checkin.py 的 WorkBuddy 类，逻辑保持一致。
"""
import json
import time
from datetime import datetime

from .base import BaseClient, PlatformError, http_request

AUTH_BASE = "https://copilot.tencent.com"
CHECKIN_BASE = "https://www.codebuddy.cn"
UA = "CLI/2.63.2 CodeBuddy/2.63.2"

# 会话失效特征
DEAD_MARKERS = ("Offline user session not found", "12153")


def build_credit_resource_body(now: datetime | None = None) -> dict:
    """构造个人资源查询请求体（移植自 WorkDaddy credit-resource-queries.js）。

    ``PackageEndTimeRangeEnd`` 取 now+101 年，确保覆盖所有有效权益包。
    """
    now = now or datetime.now()
    pad = lambda v: str(v).zfill(2)
    fmt = lambda d: (f"{d.year}-{pad(d.month)}-{pad(d.day)} "
                     f"{pad(d.hour)}:{pad(d.minute)}:{pad(d.second)}")
    try:
        end = now.replace(year=now.year + 101)
    except ValueError:  # 2/29 等边界
        end = now.replace(year=now.year + 101, day=28)
    return {
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": "p_tcaca",
        "Status": [0, 3],
        "PackageEndTimeRangeBegin": fmt(now),
        "PackageEndTimeRangeEnd": fmt(end),
    }


class WorkBuddyClient(BaseClient):
    platform = "workbuddy"
    display_name = "WorkBuddy"

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        headers = {"User-Agent": UA, "Content-Type": "application/json"}
        body = {"refreshToken": self.cred.get("refreshToken")}
        try:
            data = http_request("POST", f"{AUTH_BASE}/v2/plugin/auth/token/refresh",
                                headers, body)
        except PlatformError as e:
            return False

        d = data.get("data") or {}
        new_access = d.get("accessToken") or d.get("access_token")
        new_refresh = d.get("refreshToken") or d.get("refresh_token") \
            or self.cred.get("refreshToken")
        expires_in = d.get("expiresIn") or d.get("expires_in", 0)

        if not new_access:
            # 响应含错误码说明被明确拒绝（需重新登录）
            code = data.get("code")
            if code not in (0, 200, None):
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        self.cred["refreshToken"] = new_refresh
        self.cred["expiresAt"] = time.time() + (expires_in or 7 * 24 * 3600)
        self.cred["_refresh_rejected"] = False
        return True

    # --- 业务接口 -----------------------------------------------------------
    def _auth_headers(self) -> dict:
        return {
            "User-Agent": UA,
            "Authorization": f"Bearer {self.cred.get('accessToken')}",
            "Content-Type": "application/json",
        }

    def check_status(self) -> dict:
        return http_request(
            "POST", f"{CHECKIN_BASE}/v2/billing/meter/checkin-activity-status",
            self._auth_headers(), body={})

    def do_checkin(self) -> dict:
        return http_request(
            "POST", f"{CHECKIN_BASE}/v2/billing/meter/daily-checkin",
            self._auth_headers(), body={})

    def query_credits(self) -> dict:
        return http_request(
            "POST", f"{CHECKIN_BASE}/v2/billing/meter/get-user-resource",
            self._auth_headers(), body={})

    # --- 额度明细（结构化，供可视化） ---------------------------------------
    def query_credits_detail(self) -> dict:
        """查询额度明细，返回平台原始响应。

        企业账号（凭证含 enterpriseId）走企业用量接口，其余走个人资源接口。
        注意：企业接口必须带 ``x-enterprise-id`` / ``x-tenant-id``，否则网关 400。
        """
        headers = self._auth_headers()
        enterprise_id = str(self.cred.get("enterpriseId") or "").strip()
        if enterprise_id:
            headers["x-enterprise-id"] = enterprise_id
            headers["x-tenant-id"] = enterprise_id
            return http_request(
                "POST", f"{CHECKIN_BASE}/v2/billing/meter/get-enterprise-user-usage",
                headers, body={})

        body = build_credit_resource_body()
        return http_request(
            "POST", f"{CHECKIN_BASE}/v2/billing/meter/get-user-resource",
            headers, body=body)

    # --- 主流程 -------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "workbuddy", "uid": self.cred.get("uid", "")}

        if self.needs_refresh():
            if not self.refresh():
                if self.token_dead():
                    result["ok"] = False
                    result["status"] = "token 失效，请重新登录"
                    return result
            else:
                self._persist()

        try:
            st = self.check_status()
        except PlatformError as e:
            result["ok"] = False
            result["status"] = f"查询状态失败: {e}"
            return result

        raw = json.dumps(st, ensure_ascii=False)
        if st.get("_status") == 401 or any(m in raw for m in DEAD_MARKERS):
            result["ok"] = False
            result["status"] = "会话已失效，请重新登录"
            return result

        try:
            r = self.do_checkin()
        except PlatformError as e:
            result["ok"] = False
            result["status"] = f"签到请求失败: {e}"
            return result
        result["status"] = self._parse_checkin_result(r)
        result["ok"] = ("签到成功" in result["status"]) or ("今日已签到" in result["status"])

        try:
            cr = self.query_credits()
            parsed = self._parse_credits(cr)
            result["credits"] = parsed if parsed and parsed != "{}" else ""
        except PlatformError as e:
            result["credits"] = f"查询积分失败: {e}"

        return result

    def query_credits_only(self) -> str:
        try:
            return self._parse_credits(self.query_credits())
        except PlatformError:
            return ""

    @staticmethod
    def _parse_checkin_result(r: dict) -> str:
        code = r.get("code")
        msg = r.get("message") or r.get("msg") or ""
        data = r.get("data") or {}
        if code in (0, 200) or r.get("success"):
            credit = data.get("credit")
            streak = data.get("streak_days")
            if credit is not None:
                extra = f"，连续{streak}天" if streak else ""
                return f"签到成功 +{credit}积分{extra}"
            return "签到成功"
        for kw in ("已签到", "已领取", "明日", "already", "claimed", "checked",
                   "today_checked_in"):
            if kw in str(msg) or kw in str(r):
                if data.get("today_checked_in") or data.get("checked_in"):
                    return "今日已签到"
                return f"今日已签到 ({msg})"
        return f"签到结果: code={code} msg={msg}"

    @staticmethod
    def _parse_credits(r: dict) -> str:
        data = r.get("data") or {}
        resp = data.get("Response") or {}
        resp_data = resp.get("Data") or {}
        total = resp_data.get("TotalDosage")
        if total is not None:
            return f"当前积分: {total}"
        credits = (data.get("credits") or data.get("totalCredits")
                   or data.get("balance") or data.get("TotalCount"))
        if credits is None:
            return ""
        return f"当前积分: {credits}"

    def to_cred(self) -> dict:
        out = {
            "uid": self.cred.get("uid", ""),
            "accessToken": self.cred.get("accessToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "expiresAt": self.cred.get("expiresAt", 0),
            "domain": self.cred.get("domain", "codebuddy.cn"),
        }
        # 企业账号标识：额度查询需据此走企业接口，刷新凭证时必须保留
        if self.cred.get("enterpriseId"):
            out["enterpriseId"] = self.cred["enterpriseId"]
        return out
