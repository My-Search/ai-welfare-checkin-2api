"""WorkBuddy (腾讯 CodeBuddy 国内版) 客户端。

移植自 auto-checkin-master/checkin.py 的 WorkBuddy 类，逻辑保持一致。
"""
import json
import re
import time
from datetime import datetime

from ..base import BaseClient, PlatformError, http_request

AUTH_BASE = "https://copilot.tencent.com"
CHECKIN_BASE = "https://www.codebuddy.cn"
UA = "CLI/2.63.2 CodeBuddy/2.63.2"

# 模型清单接口（国内站走 copilot.tencent.com，与推理同主机）。
# 参考：CodeRelay-tools CLIProxyAPI internal/auth/codebuddy/codebuddy.go
#   ModelsPath = "/v2/enterprises/personal/models"
MODELS_PATH = "/v2/enterprises/personal/models"
# 模型清单接口要求「同推理一致」的 IDE 头，与签到头的 UA 不同。
MODELS_UA = "CodeBuddyIDE"

# 客户端会在模型 ID 上追加思考变体后缀（如 kimi-k3-1 = kimi-k3 的思考模式），
# 后端只按基础 ID 路由；不过滤会导致 auth_not_found。
THINKING_SUFFIXES = ("-1",)

# 非对话模型（图片生成等）需从列表剔除，与官方客户端 listAvailableModels 一致。
NON_CHAT_TAGS = {"text-to-image"}

# 会话失效特征
DEAD_MARKERS = ("Offline user session not found", "12153")

# 模型倍率串：上游 ``credits`` 形如 "x0.79 credits" / "x0.79" / "x0.00"，
# 数字部分即积分消耗倍率（x0.00 = 不扣积分）。前缀 x 与后缀 credits 都可能缺失，
# 故用正则抽取数字而非按固定格式切分（参考 workbuddy-openai-proxy src/router.mjs）。
_CREDITS_RE = re.compile(r"x\s*([0-9]*\.?[0-9]+)", re.I)


def parse_credits_multiplier(raw) -> float | None:
    """把上游倍率串解析成数值；无倍率（如 ``auto`` 浮动计价的模型）返回 None。"""
    if raw is None:
        return None
    m = _CREDITS_RE.search(str(raw))
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return val if val >= 0 else None


def normalize_model_list(raw_models: list) -> list[dict]:
    """把上游模型数组归一成 ``[{"id","name","supports_images",...}, ...]``。

    国内版与国际版的模型接口返回同一套字段（国际版多一层 ``agents[].models``
    包裹，取数组的事由各自客户端做），清洗规则也一致，故在这里共用。
    """
    out, seen = [], set()
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        tags = [str(t).strip().lower() for t in (m.get("tags") or [])
                if isinstance(t, (str, int, float))]
        if any(t in NON_CHAT_TAGS for t in tags):
            continue
        for suffix in THINKING_SUFFIXES:
            if mid.endswith(suffix) and len(mid) > len(suffix):
                mid = mid[: -len(suffix)]
                break
        if not mid or mid in seen:
            continue
        seen.add(mid)
        entry = {
            "id": mid,
            "name": str(m.get("name") or "").strip(),
            "supports_images": bool(m.get("supportsImages")),
            "max_input_tokens": m.get("maxInputTokens") or 0,
            "max_output_tokens": m.get("maxOutputTokens") or 0,
            "tags": [t for t in (m.get("tags") or []) if isinstance(t, str)],
        }
        mult = parse_credits_multiplier(m.get("credits"))
        if mult is not None:
            entry["rate"] = mult
        out.append(entry)
    return out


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


def parse_credits_text(r: dict) -> str:
    """从 ``get-user-resource`` 响应里取一个可读的积分文本（国内版/国际版同构）。"""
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


class WorkBuddyClient(BaseClient):
    platform = "workbuddy"
    display_name = "WorkBuddy"

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        """刷新 accessToken（对齐 magpie 2026-10-23 实测的 wire 形态）。

        refreshToken 走 **X-Refresh-Token 头**（+ X-Auth-Refresh-Source: plugin
        + X-Domain）；body 里保留一份做旧形态兼容——两种形态服务端均接受。
        """
        headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "X-Refresh-Token": str(self.cred.get("refreshToken") or ""),
            "X-Auth-Refresh-Source": "plugin",
            "X-Domain": str(self.cred.get("domain") or "codebuddy.cn"),
        }
        body = {"refreshToken": self.cred.get("refreshToken")}
        try:
            data = http_request("POST", f"{AUTH_BASE}/v2/plugin/auth/token/refresh",
                                headers, body)
        except PlatformError as e:
            return False

        d = data.get("data") or {}
        if isinstance(d.get("data"), dict):
            d = d["data"]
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
        """billing/meter 族请求头（对齐 magpie workbuddy 0.2.20 meterAsked）。

        签到/额度端点与聊天端点同主机，官方客户端在这族请求上同样带身份与
        归因头族；此前只发 UA/Authorization，实测可用但比官方形态少四个头，
        按主参考补齐（domain 以 token 返回为准，缺省 codebuddy.cn）。
        """
        headers = {
            "User-Agent": UA,
            "Authorization": f"Bearer {self.cred.get('accessToken')}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Domain": str(self.cred.get("domain") or "codebuddy.cn"),
            "X-Product": "SaaS",
            "X-IDE-Type": "WorkBuddy",
        }
        uid = str(self.cred.get("uid") or self.cred.get("userId") or "").strip()
        if uid:
            headers["X-User-Id"] = uid
        return headers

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

    # --- 模型清单（动态拉取） -----------------------------------------------
    def _models_headers(self) -> dict:
        """模型清单接口所需头（与推理请求一致，区别于签到头）。

        参考 CodeRelay-tools ``codebuddy.ApplyHeaders``：除 Bearer 外还需
        X-Product / X-IDE-Name / X-Requested-With，以及可选的 UID / Domain。
        """
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.cred.get('accessToken', '')}",
            "X-Product": "SaaS",
            "X-IDE-Name": MODELS_UA,
            "X-Requested-With": "XMLHttpRequest",
            "User-Agent": MODELS_UA,
        }
        uid = str(self.cred.get("uid") or self.cred.get("userId") or "").strip()
        if uid:
            headers["X-User-Id"] = uid
        enterprise = str(self.cred.get("enterpriseId") or self.cred.get("tenantId") or "").strip()
        if enterprise:
            headers["X-Enterprise-Id"] = enterprise
            headers["X-Tenant-Id"] = enterprise
        domain = str(self.cred.get("domain") or "").strip()
        if domain:
            headers["X-Domain"] = domain
        return headers

    def fetch_models(self) -> list[dict]:
        """从官方后端拉取账号真实可用模型清单。

        返回 ``[{"id", "name", "supports_images", "max_input_tokens",
        "max_output_tokens", "tags", "rate"}, ...]``；业务错误或空列表抛
        PlatformError。``rate`` 为积分消耗倍率（上游 ``credits`` 串解析而来）。

        参考：CodeRelay-tools ``codebuddy.go`` ``syncCodebuddyModelsFromBackend``。
        """
        resp = http_request("GET", f"{AUTH_BASE}{MODELS_PATH}", self._models_headers())
        code = resp.get("code")
        if code not in (0, None):
            raise PlatformError(f"模型接口业务错误 code={code}: "
                                f"{str(resp.get('msg') or '')[:120]}")
        data = resp.get("data")
        if not isinstance(data, dict):
            raise PlatformError("模型接口响应缺少 data")
        raw_models = data.get("models")
        if not isinstance(raw_models, list):
            raise PlatformError("模型接口响应缺少 data.models")

        out = normalize_model_list(raw_models)
        if not out:
            raise PlatformError("模型接口返回空列表")
        return out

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
        return parse_credits_text(r)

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
