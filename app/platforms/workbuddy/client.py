"""WorkBuddy (腾讯 CodeBuddy 国内版) 客户端。

移植自 auto-checkin-master/checkin.py 的 WorkBuddy 类，逻辑保持一致。
"""
import json
import re
import time
from datetime import datetime

from ..base import BaseClient, PlatformError, http_request

AUTH_BASE = "https://copilot.tencent.com"
# 官方 meter 前门是 copilot.tencent.com（magpie SITES L66）；本项目实测
# www.codebuddy.cn 这条前门同样可用且更稳，故保持不动——出问题（404/405/10085
# 之类）第一切换点就是改回 copilot.tencent.com（W6，2026-11-07 记录）。
CHECKIN_BASE = "https://www.codebuddy.cn"
# meter 族（签到/额度/活动状态）与刷新统一走官方桌面 UA（W6，magpie meterAsked
# L1919 / call L199：UA = "WorkBuddy/" + site.app；5.9.3 = 2026-10-28 更新源当前
# 包）。上游按 UA 校验客户端身份：不以 WorkBuddy/<版本> 开头回 error 10085
# （magpie 文件头注释 L8-10），旧 CLI/2.63.2 CodeBuddy/2.63.2 形态迟早会被卡。
# APP_VERSION 单一来源：OAuth 授权页改写（oauth.py）也用它。
APP_VERSION = "5.9.3"
UA = f"WorkBuddy/{APP_VERSION}"

# 签到协议状态机（W5，magpie checkinOf L2142-2201，0.2.24）：
CHECKIN_CODE_DONE = 1001        # 今日已领取（活动状态 / 领取接口都会用它回答）
CHECKIN_CODE_INELIGIBLE = 1002  # 无资格（含「签到要官方 App」的降级判定）
CHECKIN_CODE_INACTIVE = 1003    # 活动未开启 / 账号不在活动范围
CHECKIN_TRANSIENT_CODE = 10000  # 网关瞬时错误码（与 HTTP 5xx 一样可重试）
# 瞬时失败的重试间隔（秒）：2 次（2s/4s，上游「bounded retry」实测节奏）。
# 测试可 monkeypatch 本常量归零。
CHECKIN_RETRY_WAITS = (2.0, 4.0)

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


def refresh_gone(payload: dict, said: str = "") -> bool:
    """刷新被拒是否**真的**表示登录态已结束（对齐 magpie 0.2.89 signInGone）。

    上游把**所有**刷新失败都回业务码 12153（或 10000），真正原因写在文案里：
    「invalid_grant」「refresh token revoked」才是登录态没了；同一码下的
    瞬时故障（限流、服务端抖动、token format error 等）如果也标记失效，
    账号会被误判登出——而它的 refreshToken 其实还没被花掉，只是再刷一次就
    好了（plugins#2156：五个账号同时被这样误杀）。

    判定口径（与上游逐字对齐）：
    - 文案含 ``invalid_grant`` → 失效；
    - 带 12153 或 HTTP 401，且文案含 ``revoked`` → 失效；
    - 其余一律**不**当失效（保留现凭证，等下一次刷新重试）。
    """
    text = f"{said} {payload}".lower()
    if "invalid_grant" in text:
        return True
    code = payload.get("code")
    try:
        code_num = int(code) if str(code).strip() else None
    except (TypeError, ValueError):
        code_num = None
    if (code_num == 12153 or payload.get("_status") == 401) and "revoked" in text:
        return True
    return False


# ── 云托管企业的请求主机（magpie 0.2.32 endpointOf L240-296）──────────────────
# WorkBuddy 的云托管企业没有自己的端点，客户端把企业域名顶到站点端点的位置
# （applyEnterpriseEndpoint）：此类账号登录时 token 的 domain 就是企业主机，
# 所有请求（刷新/账号列表/meter/聊天/config）都要发往该主机——发站点端点会被
# 拒（该 token 在站点端点无效）。域名形态来自官方 product.json 的
# cloudHostedDomain。<企业>.sso.copilot.tencent.com / <企业>.copilot.qq.com /
# <企业>.sso.codebuddy.cn。腾讯自家 iOA（tencent.sso.*）虽匹配形态但服务在
# copilot.tencent.com（product.ioa.json，客户端先查 iOA），除外。
CLOUD_HOSTED = (
    re.compile(r"^[a-z0-9-]+\.sso\.copilot\.tencent\.com$"),
    re.compile(r"^[a-z0-9-]+\.copilot\.qq\.com$"),
    re.compile(r"^[a-z0-9-]+\.sso\.codebuddy\.cn$"),
)
IOA_DOMAINS = frozenset({
    "tencent.sso.copilot.tencent.com",
    "tencent.sso.codebuddy.cn",
})


def endpoint_of(default: str, cred: dict) -> str:
    """该账号的请求主机：云托管企业用自己的企业域名，其余用站点默认端点。

    ``cred.domain`` 为空 / iOA / API Key 来源账号一律回默认端点。域名不区分
    大小写、首尾空白忽略（上游 endpointOf 同口径）。
    """
    domain = str((cred or {}).get("domain") or "").strip().lower()
    if not domain or domain in IOA_DOMAINS:
        return default
    if any(p.match(domain) for p in CLOUD_HOSTED):
        return f"https://{domain}"
    return default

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


def num_or_none(value) -> float | None:
    """安全转 float（签到 credit/streak 字段可能是字符串 / 缺失）；bool 不算数。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _model_error_text(resp: dict) -> str:
    """抽模型接口错误文本（短串；非 JSON 响应只取开头，避免整段 HTML 入提示）。"""
    for key in ("error_msg", "message", "msg", "error"):
        value = resp.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:160]
    return str(resp.get("_raw") or "").strip()[:160]


def ensure_model_response(resp: dict, label: str) -> dict:
    """模型清单响应统一错误判定。

    WorkBuddy 的 accessToken 可能 ``expiresAt`` 仍写着未来、但会话已被上游
    判死。此时模型接口回 401，若直接去解析 ``data`` 就会误报成「响应缺少
    data」；先按 HTTP 状态判登录失效，才能给出可操作的提示。
    """
    try:
        status = int(resp.get("_status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status in (401, 403):
        raise PlatformError(f"{label} 登录已失效，请重新登录")
    if status >= 400:
        detail = _model_error_text(resp)
        raise PlatformError(f"{label} 模型接口返回 HTTP {status}"
                            + (f"：{detail}" if detail else ""))
    code = resp.get("code")
    if code not in (0, None, "0"):
        detail = _model_error_text(resp)
        raise PlatformError(f"{label} 模型接口业务错误 code={code}"
                            + (f"：{detail}" if detail else ""))
    return resp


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
        企业账号带企业头（W2，magpie renew L267 对 refresh 也统一带
        enterpriseHeaders）。
        """
        headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "X-Refresh-Token": str(self.cred.get("refreshToken") or ""),
            "X-Auth-Refresh-Source": "plugin",
            "X-Domain": str(self.cred.get("domain") or "codebuddy.cn"),
        }
        enterprise = str(self.cred.get("enterpriseId")
                         or self.cred.get("tenantId") or "").strip()
        if enterprise:
            headers["X-Enterprise-Id"] = enterprise
            headers["X-Tenant-Id"] = enterprise
        body = {"refreshToken": self.cred.get("refreshToken")}
        # 云托管企业账号的刷新发企业主机（magpie 0.2.32 renew → at(site, a)；
        # 发站点端点会话无效）。普通账号 endpoint_of 原样回 AUTH_BASE。
        base = endpoint_of(AUTH_BASE, self.cred)
        try:
            data = http_request("POST", f"{base}/v2/plugin/auth/token/refresh",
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
            # 响应含错误码说明被刷新拒绝。但不能只凭业务码判「登录失效」：
            # 上游 12153 是**任何**刷新失败的通用码（含瞬时故障），文案里才写
            # 真正原因（magpie 0.2.89，plugins#2156：有账号因此被误判登出，
            # refreshToken 其实没被花掉）。
            # 判定：invalid_grant，或带 12153 / HTTP 401 且文案含 revoked 才
            # 算会话确实失效；其余（12153 + 其它文案、10000 等）只当瞬时失败
            # 不落标记，保留现有 accessToken 让后续请求继续。
            said = f"{data.get('msg') or ''} {data.get('message') or ''} " \
                   f"{data.get('_raw') or ''} {data}"
            if refresh_gone(data, said):
                self.mark_refresh_rejected(True)
            return False

        self.cred["accessToken"] = new_access
        self.cred["refreshToken"] = new_refresh
        self.cred["expiresAt"] = time.time() + (expires_in or 7 * 24 * 3600)
        self.cred["_refresh_rejected"] = False
        return True

    # --- 业务接口 -----------------------------------------------------------
    def _auth_headers(self) -> dict:
        """billing/meter 族请求头（对齐 magpie workbuddy meterAsked L1916-1925）。

        签到/额度端点与聊天端点同主机，官方客户端在这族请求上同样带身份与
        归因头族（X-User-Id / X-Domain / X-Product / X-IDE-Type）与企业头
        （W2：meterAsked L1921 对**所有** meter 调用统一带 enterpriseHeaders；
        缺企业头时企业号会按个人账号回答，企业 meter 直接 400）。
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
        enterprise = str(self.cred.get("enterpriseId")
                         or self.cred.get("tenantId") or "").strip()
        if enterprise:
            headers["X-Enterprise-Id"] = enterprise
            headers["X-Tenant-Id"] = enterprise
        return headers

    def check_status(self) -> dict:
        return http_request(
            "POST", f"{self._meter_base()}/v2/billing/meter/checkin-activity-status",
            self._auth_headers(), body={})

    def do_checkin(self) -> dict:
        return http_request(
            "POST", f"{self._meter_base()}/v2/billing/meter/daily-checkin",
            self._auth_headers(), body={})

    def query_credits(self) -> dict:
        return http_request(
            "POST", f"{self._meter_base()}/v2/billing/meter/get-user-resource",
            self._auth_headers(), body={})

    def _meter_base(self) -> str:
        """meter 族请求主机：云托管企业发企业域名，其余走实测默认前门。

        CHECKIN_BASE（www.codebuddy.cn）是本项目实测更稳的站点端点（W6 注）；
        magpie meterAsked 同样按账号走 endpointOf（0.2.32）。
        """
        return endpoint_of(CHECKIN_BASE, self.cred)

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
        resp = http_request("GET", f"{endpoint_of(AUTH_BASE, self.cred)}{MODELS_PATH}",
                            self._models_headers())
        resp = ensure_model_response(resp, "WorkBuddy")
        data = resp.get("data")
        if not isinstance(data, dict):
            detail = _model_error_text(resp)
            raise PlatformError("模型接口响应缺少 data"
                                + (f"：{detail}" if detail else ""))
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
                "POST",
                f"{self._meter_base()}/v2/billing/meter/get-enterprise-user-usage",
                headers, body={})

        body = build_credit_resource_body()
        return http_request(
            "POST", f"{self._meter_base()}/v2/billing/meter/get-user-resource",
            headers, body=body)

    # --- 主流程（W5 签到协议状态机，magpie checkinOf L2142-2201） ------------
    @staticmethod
    def _meter_env(resp: dict) -> dict:
        """把 meter 族原始响应归一成 ``{status, code, msg, data, raw}``。

        ``status``：HTTP 状态（http_request 对 2xx 成功响应不带 _status，按 200
        记）；``code``：信封业务码（缺失按 0）。网络层异常（PlatformError）不进
        这里——「没有回信」与「有回信」在上游语义里要分开（前者才可重试/离线退避）。
        """
        resp = resp if isinstance(resp, dict) else {}
        status = resp.get("_status")
        try:
            status = int(status) if status is not None else 200
        except (TypeError, ValueError):
            status = 200
        try:
            code = int(resp.get("code")) if resp.get("code") is not None else 0
        except (TypeError, ValueError):
            code = 0
        msg = str(resp.get("msg") or resp.get("message") or "")
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        return {"status": status, "code": code, "msg": msg, "data": data,
                "raw": resp}

    def _summary_probe_ok(self) -> bool:
        """探一次 get-user-resource-summary（无 /v2 前缀，magpie L2182）是否通着。

        401 降级判定用：探得通（2xx 且信封无错）说明登录态是好的、只是签到入口
        不对网页客户端开放（「签到要官方 App」）；探不通（HTTP 错误 / 业务错误 /
        网络异常）说明会话真失效。
        """
        try:
            resp = http_request(
                "POST", f"{self._meter_base()}/billing/meter/get-user-resource-summary",
                self._auth_headers(), body={})
        except PlatformError:
            return False
        env = self._meter_env(resp)
        return env["status"] < 400 and env["code"] in (0, 200)

    def _claim_verdict(self, env: dict) -> tuple[bool, str]:
        """领取响应 → ``(ok, 文案)``：三码语义 + 401 降级（不含瞬时重试）。

        对齐 magpie checkinOf L2176-2197：1001=已领取（done）、1002=无资格
        （ineligible）、1003=活动未开启（inactive）；401 时探 summary，探得通
        →「签到要官方 App」，探不通 → 会话失效；有回信一律 failed，不抛异常。
        """
        code, msg = env["code"], env["msg"]
        if env["status"] < 400 and code in (0, 200):
            data = env["data"]
            credit = num_or_none(data.get("credit"))
            streak = num_or_none(data.get("streak_days"))
            if credit is not None and credit > 0:
                extra = f"，连续{int(streak)}天" if streak and streak > 0 else ""
                return True, f"签到成功 +{credit:g}积分{extra}"
            if data.get("message"):
                return True, f"签到成功（{data['message']}）"
            return True, "签到成功"
        if code == CHECKIN_CODE_DONE:
            return True, "今日已签到"
        if code == CHECKIN_CODE_INELIGIBLE:
            return False, f"今日签到无资格: {msg}" if msg else "今日签到无资格（1002）"
        if code == CHECKIN_CODE_INACTIVE:
            return False, f"签到活动未开启: {msg}" if msg else "签到活动未开启（1003）"
        if env["status"] == 401:
            if self._summary_probe_ok():
                # 登录态是好的：签到入口只认官方 App（magpie L2186 的 ineligible）
                return False, "签到需在官方 WorkBuddy App 内领取（网页端无此入口）"
            return False, "会话已失效，请重新登录"
        raw_text = json.dumps(env["raw"], ensure_ascii=False)
        if any(m in raw_text for m in DEAD_MARKERS):
            return False, "会话已失效，请重新登录"
        head = f"HTTP {env['status']} " if env["status"] >= 400 else ""
        return False, f"签到失败: {head}code={code} {msg}".strip()

    def run_checkin(self) -> dict:
        result = {"platform": "workbuddy", "uid": self.cred.get("uid", "")}

        if self.needs_refresh():
            if not self.refresh_now():
                if self.token_dead():
                    result["ok"] = False
                    result["status"] = "token 失效，请重新登录"
                    return result

        # --- 活动状态（checkinOf L2143-2159） --------------------------------
        try:
            st = self.check_status()
        except PlatformError as e:
            # 没有回信：网络失败，沿用既有文案交由上层退避重试
            result["ok"] = False
            result["status"] = f"查询状态失败: {e}"
            return result

        env = self._meter_env(st)
        if env["code"] == CHECKIN_CODE_DONE:
            # 1001 = 今日已领取：状态接口被拒也算 done（L2147）
            result["ok"] = True
            result["status"] = "今日已签到"
            result["credits"] = self.query_credits_only()
            return result
        raw_text = json.dumps(st, ensure_ascii=False)
        if env["status"] == 401 or any(m in raw_text for m in DEAD_MARKERS):
            result["ok"] = False
            result["status"] = "会话已失效，请重新登录"
            return result
        if env["status"] >= 400 or env["code"] not in (0, 200):
            # 上游有回信：一律 failed 不抛（L2148-2151）
            head = f"HTTP {env['status']} " if env["status"] >= 400 else ""
            result["ok"] = False
            result["status"] = (f"签到状态查询失败: {head}code={env['code']} "
                                f"{env['msg']}").strip()
            return result

        status_data = env["data"]
        if not status_data.get("active"):
            # active/today_checked_in 判定（两种命名都认，L2153-2154）
            result["ok"] = False
            result["status"] = "签到活动未开启或账号不在活动范围"
            return result
        # 上游 ``today_checked_in ?? todayCheckedIn`` 的 nullish 语义：键存在但为
        # None 时也要落到备用命名（get 的默认值参数做不到这点）
        checked = status_data.get("today_checked_in")
        if checked is None:
            checked = status_data.get("todayCheckedIn")
        if checked:
            # today_credit 是今天实际到账（built-in 口径），daily_credit 是当日
            # 应发（L2155-2158），同为 nullish 回退
            credit_raw = status_data.get("today_credit")
            if credit_raw is None:
                credit_raw = status_data.get("daily_credit")
            credit = num_or_none(credit_raw)
            result["ok"] = True
            result["status"] = (f"今日已签到（+{credit:g}积分）"
                                if credit is not None and credit > 0 else "今日已签到")
            result["credits"] = self.query_credits_only()
            return result

        # --- 领取（checkinOf L2160-2200：瞬时重试 2 次，2s/4s） ---------------
        attempt = 0
        while True:
            try:
                r = self.do_checkin()
            except PlatformError as e:
                result["ok"] = False
                result["status"] = f"签到请求失败: {e}"
                return result
            claim_env = self._meter_env(r)
            transient = (claim_env["status"] >= 500
                         or claim_env["code"] == CHECKIN_TRANSIENT_CODE)
            if transient and attempt < len(CHECKIN_RETRY_WAITS):
                time.sleep(CHECKIN_RETRY_WAITS[attempt])
                attempt += 1
                continue
            ok, text = self._claim_verdict(claim_env)
            result["ok"] = ok
            result["status"] = text
            break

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
