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
import time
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
#: 手机端身份头（官方安卓包逆向；Agent2API balance.rs mobile_client_headers：
#: 平台值 = App 壳 getPlatform() 加 ``app-`` 前缀）
MOBILE_CLIENT_HEADERS = {
    "X-Client-Platform": "app-android",
    "X-Client-Version": "v1.0.3",
}

#: 登录态失效业务码：桌面客户端登录第二个账号会吊销第一个的 session，所有
#: 端点回 401/404 + ``{"code":200003}``（200001 同族；magpie apiGetJson
#: L590-596 把这两个码归 signIn=expired）。
RACCOON_SESSION_CODES = ("200001", "200003")

#: 首次登录奖励端点（桌面 / 手机各一条）：**各领一次**、互不共享额度，两端认
#: 同一把 Bearer token（Agent2API providers/raccoon/onboarding.rs，2026-10
#: 实测通过；magpie claimDesktopOnboardingGrant 桌面端同款）。响应
#: ``{code:0, data:{granted: true|false, popup?:{points, ...}}}``：
#: granted=true 本轮发放（数额以 popup.points 为准）、granted=false 此前已
#: 发放——**两种都算奖励已落定**。
ONBOARDING_GRANTS = (
    ("desktop", "/api/web/desktop/v1/login/points/grant", DESKTOP_CLIENT_HEADERS),
    ("mobile", "/api/web/mobile/v1/login/points/grant", MOBILE_CLIENT_HEADERS),
)
#: 奖励名义分值（响应取不到 popup.points 时按名义值；Agent2API TASK_POINTS）
ONBOARDING_NOMINAL_POINTS = 3000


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
            # 登录失效标记：401/403，或业务码非零——200001/200003（多端登录
            # 互踢吊销 session）常以 **HTTP 404** 承载（所有 refresh 端点 404
            # + {"code":200003}，magpie 口径归 signIn=expired），body 里带着
            # 非零 code 时同样落这里；正常 404（无 code）不误伤。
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
        code = resp.get("code")
        # 200001/200003 = 登录态被吊销（桌面客户端登录第二个账号会吊销第一个
        # 的 session，refresh 端点还常以 **HTTP 404** 承载这两个码；上游
        # apiGetJson 归 signIn=expired）。必须在「非 200 → HTTP xxx」之前识别，
        # 否则 404+200003 会被报成普通 404。401 同理；文案明确「登录态已失效」。
        if resp.get("_status") == 401 or str(code) in RACCOON_SESSION_CODES:
            raise PlatformError("登录态已失效，请重新授权")
        if resp.get("_status") and resp["_status"] != 200:
            raise PlatformError(f"小浣熊接口返回 HTTP {resp['_status']}")
        if code not in (None, 0, "0"):
            raise PlatformError(str(resp.get("message") or resp.get("msg")
                                    or f"小浣熊接口返回 code={code}"))
        data = resp.get("data")
        return data if isinstance(data, dict) else resp

    # --- 额度 --------------------------------------------------------------
    def _setting_info_balance(self) -> dict | None:
        """setting_info 兜底读余额（``available_points``），拿不到返回 None。

        setting_info 是官方客户端打开就会调的口：兜底调用顺带保留**每日积分
        发放**语义（按天幂等）。登录失效如实抛出（上游 availablePoints 口径：
        "An expired sign-in is said as such, not read again"）。
        """
        try:
            info = self._get_data("/api/web/office/v3/setting_info")
        except PlatformError as e:
            if "登录态" in str(e):
                raise
            return None
        return info if info.get("available_points") is not None else None

    def query_credits_detail(self) -> dict:
        """余额原始信封（parse_raccoon 消费）。

        /points/v1/balance 会 403——连官方网页也被拒（magpie
        packages/raccoon availablePoints 注释，plugins#520）。403 时改读
        /office/v3/setting_info 的 available_points（返回形状兼容现有解析：
        data 带 available_points 即可被 parse_raccoon 正常解析）；setting_info
        也没有时保留 403 原样——parse_raccoon 对非 200001/200003 的 403
        不判失效（R1 ②）。
        """
        resp = self._request("GET", f"{main_site_url()}/api/web/points/v1/balance",
                             timeout=20)
        if resp.get("_status") == 401 or str(resp.get("code")) in RACCOON_SESSION_CODES:
            resp["_status"] = 401          # parse_raccoon 的失效判定口径
            return resp
        if resp.get("_status") == 403:
            try:
                info = self._setting_info_balance()
            except PlatformError:
                return {"_status": 401}    # setting_info 也登录失效 → 如实上报
            if info is not None:
                return {"code": 0, "data": info}
        return resp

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

    def probe(self) -> dict:
        """保存前测活：balance 是最便宜的鉴权读（设置页 403 会自动兜底）。"""
        if not self.ensure_token():
            raise PlatformError("小浣熊登录态已失效，请重新登录")
        self.query_balance()
        return self.to_cred()

    def query_balance(self) -> dict:
        """可用积分数据：balance 仍优先（该调用顺手发放每日积分）；失败时
        兜底 setting_info（上游 availablePoints，magpie L643-664）。两次都
        失败抛 balance 的原错误；登录失效不再兜底重读。"""
        try:
            return self._get_data("/api/web/points/v1/balance")
        except PlatformError as exc:
            if "登录态" in str(exc):
                raise
            # except 变量出块即被 Python 删除，先复制一份留作兜底失败时的
            # 「原错误」（上游 availablePoints 口径：两次都失败抛 first）
            first = PlatformError(str(exc))
        info = self._setting_info_balance()
        if info is None:
            raise first
        return info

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

        # ③ 首次登录奖励（桌面/手机两条一次性，Agent2API onboarding.rs）：
        # granted 真假都算落定并落台账 onboardingGrants（已落定的端点不再发
        # 请求）；本轮新领分数计入签到文案。请求失败不落台账，下次签到流程
        # 顺带再试（magpie 每次签到 probe 一次）。
        onboarding_pts, onboarding_error = 0, ""
        try:
            onboarding_pts = self.probe_onboarding_grants()
        except PlatformError as e:
            onboarding_error = str(e)
            if "登录态" in onboarding_error:
                result.update(ok=False, status=onboarding_error)
                return result
        granted += onboarding_pts

        if granted > 0:
            status = f"今日积分 +{granted}"
            if onboarding_pts > 0:
                status += f"（含首登奖励 +{onboarding_pts}）"
        elif bills_error:
            status = "未能核对今日入账"
        else:
            status = "今日未见积分入账（可能已领取）"
        extra = [x for x in (grant_error, bills_error, onboarding_error) if x]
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

    # --- 首次登录奖励（桌面/手机两条 grant）---------------------------------
    def probe_onboarding_grants(self) -> int:
        """两条首登奖励各探测一次（幂等），返回**本轮**新入账积分。

        上游契约（Agent2API providers/raccoon/onboarding.rs，2026-10 实测；
        magpie claimDesktopOnboardingGrant 桌面端同款）：两端认同一把 Bearer
        token，``granted=true`` 本轮发放（数额以 ``popup.points`` 为准，取不到
        按名义 3000）、``granted=false`` 此前已发放——**两种都算奖励已落定**，
        落台账 ``onboardingGrants`` 后不再对已结算端点发请求（官方客户端对已
        发放账号幂等返回，但探测本身也省掉）。请求失败不落台账，下次签到流程
        顺带再试。登录失效（401 / code 200001、200003）直接抛出。
        """
        ledger = self.cred.get("onboardingGrants")
        if not isinstance(ledger, dict):
            ledger = {}
        earned = 0
        settled: dict = {}
        for key, path, headers in ONBOARDING_GRANTS:
            if ledger.get(key):
                continue                   # 已落定：不发请求，也不重复加分
            try:
                resp = self._request("POST", f"{main_site_url()}{path}", headers,
                                     body={}, timeout=20)
            except PlatformError:
                continue                   # 网络/网关失败：不落台账，下次再试
            status = resp.get("_status")
            code = resp.get("code")
            if status == 401 or str(code) in RACCOON_SESSION_CODES:
                raise PlatformError("登录态已失效，请重新授权")
            if status and status != 200:
                continue
            if code not in (None, 0, "0"):
                continue
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            # granted=true/false 都表示奖励已落定（false = 此前已发放，本轮
            # 不加分）；落台账是「已领取」标记的写入点（Agent2API 同款）
            settled[key] = int(time.time())
            if data.get("granted") is True:
                popup = data.get("popup") if isinstance(data.get("popup"), dict) else {}
                pts = _to_int(popup.get("points"))
                earned += pts if pts and pts > 0 else ONBOARDING_NOMINAL_POINTS
        if settled:
            self.cred["onboardingGrants"] = {**ledger, **settled}
            self._persist()                # 经 to_cred 落库（备份导出同字段）
        return earned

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
        # 首登奖励台账（key → 落定时刻）：有才算——凭证 JSON 里多一个可选
        # 字段对导入/导出兼容（backup_service 全量透传 credentials JSON）
        if self.cred.get("onboardingGrants"):
            out["onboardingGrants"] = self.cred["onboardingGrants"]
        for key in ("office_identity", "office_org_name", "office_org_role", "email"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out