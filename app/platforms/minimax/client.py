"""MiniMax Code 客户端：签名账号 API / 积分账本 / 每日签到 / 模型清单。

账号 API（额度、签到、身份、会员）全部走 :func:`constants.sign_account` 的
``yy`` + ``x-signature`` 双签名；只带 Bearer 的裸请求会被网关拒（magpie
README 明言「a Bearer-only Bun fetch is not what MiniMax Code sends」）。

CN 站账号 API 有 ``agent.minimaxi.com`` / ``agent.minimax.cn`` 两个等价主机：
前者**拿不到任何 HTTP 应答**（TLS 链/连接被拒）时才补发一次到后者；任何
HTTP 应答（含 401）与超时都算答复，绝不重发（magpie ``accountCall``）。
"""
import json
import re
import time

from ..base import (BaseClient, PlatformError, http_request,
                    forget_rotation, recall_rotation, remember_rotation)
from . import constants as C
from . import oauth

#: 账号 API 判「登录被拒」：HTTP 401/403，或业务码 1000048
REFUSED_STATUS = (401, 403)


def _num(value):
    """宽松数值归一（上游金额带千分位、百分位常是 ``"24%"`` 字符串）。

    解析策略：先按 JS ``parseFloat`` 语义取**前导数字**（``"24%"`` → 24、
    ``"1,200.5"`` → 1200.5），取不到前导数字才算失败返回 None——
    console 的 ``*_used_percent``/``*_total_percent`` 实测就是带 ``%`` 的
    字符串（magpie ``pct`` = ``Number.parseFloat`` 同款），按整串 float 解析
    会全部落 None，让套餐窗口整个消失。
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    match = _NUM_PREFIX.match(text)
    if not match:
        return None
    try:
        num = float(match.group(0))
    except ValueError:
        return None
    return num if num == num and abs(num) != float("inf") else None


#: parseFloat 前导数字（含小数/负号/科学计数）——``"24%"`` → "24"
_NUM_PREFIX = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


def _dig(obj, *keys):
    """按顺序取第一个非空值（兼容 data 包裹/命名漂移）。"""
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if value is not None and value != "":
            return value
    return None


def _env_error(env: dict) -> tuple[int, str] | None:
    """账号 API 信封里的业务错误 → ``(code, message)``；无错误返回 None。"""
    if not isinstance(env, dict):
        return None
    info = env.get("statusInfo") or env.get("status_info")
    if isinstance(info, dict):
        code = _num(info.get("code"))
        if code not in (None, 0):
            return int(code), str(_dig(info, "message", "msg") or f"status {int(code)}")
    base = env.get("base_resp")
    if isinstance(base, dict):
        code = _num(base.get("status_code"))
        if code not in (None, 0):
            return int(code), str(_dig(base, "status_msg", "message") or f"status {int(code)}")
    return None


class MiniMaxClient(BaseClient):
    """MiniMax Code 账号客户端（CN / 国际共用，站点由 ``platform`` 决定）。"""

    platform = C.DEFAULT_SITE
    display_name = "MiniMax Code"

    #: access token 寿命短（通常 1h 上下），按上游口径提前 2 分钟换
    refresh_margin = C.ACCESS_MARGIN

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.site = C.site_of(self.platform)

    @property
    def token(self) -> str:
        return str(self.cred.get("accessToken") or "").strip()

    @property
    def refresh_token(self) -> str:
        return str(self.cred.get("refreshToken") or "").strip()

    def primary_token(self) -> str:
        return self.token

    # --- 刷新（一次性 refresh token）-----------------------------------------
    def _rotation_key(self, spent: str) -> str:
        """「花掉的 refreshToken」的缓存键：站点 + token。"""
        return f"minimax:{self.site.get('id') or self.platform}\n{spent}"

    def _apply_token(self, got: dict) -> None:
        self.cred.update({
            "accessToken": got["accessToken"],
            "refreshToken": got["refreshToken"] or self.refresh_token,
            "expiresAt": got["expiresAt"],
            "issuedAt": got.get("issuedAt") or time.time(),
        })
        for key in ("subject", "accountId"):
            if got.get(key):
                self.cred[key] = got[key]
        self.mark_refresh_rejected(False)

    def refresh(self) -> bool:
        """refresh token 换新；被明确拒绝才标 ``_refresh_rejected``。

        上游是轮换语义：换成功必须整体覆盖（含新的 refreshToken），否则下一次
        会拿着已作废的旧 token 再换一次 → invalid_grant → 账号被登出。

        另一条同等重要的保护：**新凭证没落库**时（Windows 上库文件被占用、
        写盘失败），下一个请求从库里读到的还是被花掉的旧 refreshToken。这里
        先查进程内「继任者」缓存（``base.remember_rotation``，30 天），有就直接
        接班，绝不再花一次旧 token。
        """
        spent = self.refresh_token
        if not spent:
            self.mark_refresh_rejected(True)
            return False
        key = self._rotation_key(spent)
        cached = recall_rotation(key)
        if cached is not None:
            self._apply_token(cached)
            return True
        try:
            fresh = oauth.refresh_access(self.site, spent)
        except PlatformError as e:
            if oauth.is_dead_refresh_error(e):
                forget_rotation(key)
                self.mark_refresh_rejected(True)
            return False
        got = {
            "accessToken": fresh["accessToken"],
            "refreshToken": fresh["refreshToken"],
            "expiresAt": fresh["expiresAt"],
            "issuedAt": time.time(),
        }
        for extra in ("subject", "accountId"):
            if fresh.get(extra):
                got[extra] = fresh[extra]
        remember_rotation(key, got)
        self._apply_token(got)
        return True

    # --- 账号 API（签名）-----------------------------------------------------
    def _account_request(self, path: str, *, user_id: str = "",
                         body: dict | None = None, query: dict | None = None,
                         extra_query: dict | None = None,
                         timeout: int = 15) -> dict:
        """签名请求账号 API；返回信封 dict（HTTP 错误带 ``_status``）。

        ``body`` 为 None = GET；``query`` 是路径自带的查询串（会员/套餐接口用），
        ``extra_query`` 追加到固定查询串后（签到/账本口径）。
        """
        if not self.token:
            raise PlatformError("MiniMax 账号缺少 accessToken，请重新登录")
        base_query = C.account_query(self.site, user_id, extra=extra_query)
        if query:
            base_query = f"{base_query}&{query}" if base_query else str(query)
        body_json = None if body is None else json.dumps(body, separators=(",", ":"))
        url, headers = C.sign_account(self.site, path, base_query, self.token,
                                      body_json)
        return self._send(url, headers, body_json, timeout)

    def _send(self, url: str, headers: dict, body_json: str | None,
              timeout: int) -> dict:
        """发一次签名请求；CN 站「完全不可达」时补发到 agentFallback。"""
        # body 必须编码成 bytes：http_request 对 str 会再 json.dumps 一次，
        # POST 实际发出 '"{}"'（JSON 字符串）而非 {} 对象——matrix 接口
        # 绑定失败回 400 "bind body failed ... mismatched type"。
        body = None if body_json is None else body_json.encode("utf-8")
        try:
            return http_request("GET" if body_json is None else "POST", url,
                                headers, body=body, timeout=timeout,
                                include_status=True)
        except PlatformError as e:
            fallback = self.site.get("agent_fallback") or ""
            if not fallback:
                raise
            alt = C.with_origin(url, fallback)
            try:
                return http_request("GET" if body_json is None else "POST", alt,
                                    headers, body=body, timeout=timeout,
                                    include_status=True)
            except PlatformError as e2:
                raise PlatformError(
                    f"MiniMax 账号接口不可达：{self._host(url)}（{e}）"
                    f"与 {self._host(alt)}（{e2}）均失败") from e2

    @staticmethod
    def _host(url: str) -> str:
        from urllib.parse import urlsplit
        return urlsplit(url).hostname or url

    def _checked(self, env: dict, what: str) -> dict:
        """统一错误判定：登录被拒抛「请重新登录」，其它业务错误如实抛。"""
        if not isinstance(env, dict):
            raise PlatformError(f"MiniMax {what}响应格式异常")
        status = env.get("_status")
        if status in REFUSED_STATUS:
            raise PlatformError(f"MiniMax 登录已失效，请重新登录（HTTP {status}）")
        if status and int(status) >= 400:
            raise PlatformError(f"MiniMax {what}接口返回 HTTP {status}")
        error = _env_error(env)
        if error:
            code, message = error
            if code == C.ACCOUNT_REFUSED_CODE:
                raise PlatformError(f"MiniMax 登录已被拒，请重新登录（{message}）")
            raise PlatformError(f"MiniMax {what}失败：{message}")
        return env

    # --- 身份 ---------------------------------------------------------------
    def fetch_identity(self) -> dict:
        """``GET /v1/api/user/info`` → ``{realUserID, email, name}``。"""
        env = self._checked(
            self._account_request(C.IDENTITY_PATH), "身份查询")
        data = env.get("data") if isinstance(env.get("data"), dict) else {}
        user = (_dig(data, "userInfo", "user_info")
                or _dig(env, "userInfo", "user_info") or {})
        if not isinstance(user, dict):
            user = {}
        uid = str(_dig(user, "realUserID", "real_user_id") or "").strip()
        if not uid:
            raise PlatformError("MiniMax 身份接口没有返回用户 ID")
        return {
            "realUserID": uid,
            "email": str(_dig(user, "userEmail", "email", "userMail", "user_email") or ""),
            "name": str(_dig(user, "name", "userName", "user_name") or ""),
        }

    def ensure_user_id(self) -> str:
        """凭证里的 realUserID；缺失时现查并写回凭证（签到/额度都要它）。"""
        uid = str(self.cred.get("realUserID") or "").strip()
        if uid:
            return uid
        who = self.fetch_identity()
        self.cred["realUserID"] = who["realUserID"]
        if who.get("email"):
            self.cred.setdefault("email", who["email"])
        if who.get("name"):
            self.cred.setdefault("name", who["name"])
        self._persist()
        return who["realUserID"]

    # --- 会员 / M Plan ------------------------------------------------------
    def _membership_of(self, env: dict) -> dict:
        """会员应答归一（magpie ``membershipOf``）。"""
        data = env.get("data") if isinstance(env.get("data"), dict) else {}

        def pick(key):
            value = env.get(key)
            return value if value is not None else data.get(key)

        out: dict = {}
        has = pick("has_token_plan")
        if isinstance(has, bool):
            out["hasTokenPlan"] = has
        tier = str(pick("token_plan_tier") or "").strip()
        if tier:
            out["tier"] = tier
        group = str(pick("op_group_id") or "").strip()
        if group:
            out["opGroupId"] = group
        ends = _num(pick("token_plan_expires_at"))
        if ends and ends > 0:
            out["expiresAt"] = ends
        summary = (_dig(env, "op_credit_summary") or _dig(data, "op_credit_summary") or {})
        balance = _dig(summary, "total_remaining_amount") if isinstance(summary, dict) else None
        if balance is None:
            balance = pick("opcredit_balance")
        if balance is not None and balance != "":
            out["balance"] = str(balance)
        return out

    def fetch_membership(self, user_id: str) -> dict:
        """账号的工作区 + 会员信息（``unknown=True`` = 该站没有会员接口）。"""
        try:
            env = self._checked(self._account_request(
                C.WORKSPACE_PATH, user_id=user_id, body={}), "工作区查询")
        except PlatformError as e:
            if "登录已失效" in str(e) or "登录已被拒" in str(e):
                raise
            return self._membership_fallback(user_id)
        workspaces = env.get("workspaces")
        if not isinstance(workspaces, list):
            data = env.get("data") if isinstance(env.get("data"), dict) else {}
            workspaces = data.get("workspaces") if isinstance(data.get("workspaces"), list) else []
        workspace = {}
        for item in workspaces:
            if not isinstance(item, dict):
                continue
            if _num(item.get("workspace_type")) != 0:
                continue
            workspace = {"id": item.get("workspace_id"),
                         "member": self._membership_of(item)}
            break
        if not workspace:
            return {}
        try:
            env = self._checked(self._account_request(
                C.MEMBERSHIP_PATH, user_id=user_id,
                body={"workspace_id": workspace["id"]}), "会员查询")
        except PlatformError as e:
            if "登录已失效" in str(e) or "登录已被拒" in str(e):
                raise
            return workspace["member"]
        merged = {**workspace["member"], **self._membership_of(env)}
        if merged.get("opGroupId") is None and workspace["member"].get("opGroupId"):
            merged["opGroupId"] = workspace["member"]["opGroupId"]
        return merged

    def _membership_fallback(self, user_id: str) -> dict:
        """工作区接口不可用时的会员兜底；两站都 404 时判「未知」（不是 Free）。"""
        try:
            env = self._checked(self._account_request(
                C.MEMBERSHIP_PATH, user_id=user_id, body={}), "会员查询")
        except PlatformError as e:
            if "404" in str(e):
                return {"unknown": True}
            if "登录已失效" in str(e) or "登录已被拒" in str(e):
                raise
            return {}
        return self._membership_of(env)

    def fetch_plan_windows(self, group_id: str) -> tuple[list[dict], str]:
        """M Plan 窗口：console 口径优先，``coding_plan/remains`` 兜底。

        返回 ``(windows, title)``；windows 为空表示该账号没有套餐窗口。
        """
        headers = {"Accept": "application/json",
                   "Authorization": f"Bearer {self.token}"}
        if group_id:
            headers["X-Group-Id"] = group_id
        windows = self._plan_windows_from_console(headers)
        title = self._plan_title(headers)
        if windows is None:
            windows = self._plan_windows_from_fallback(headers)
        return windows or [], title

    def _plan_windows_from_console(self, headers: dict) -> list[dict] | None:
        try:
            resp = http_request("GET", f"{self.site['platform']}{C.PLAN_WINDOWS_PATH}",
                                headers, timeout=5, include_status=True)
        except PlatformError:
            return None
        if resp.get("_status") and int(resp["_status"]) >= 400:
            return None
        if isinstance(resp.get("model_remains"), list) and resp["model_remains"] \
                and not _env_error(resp):
            return _plan_windows(resp)
        return None

    def _plan_windows_from_fallback(self, headers: dict) -> list[dict]:
        try:
            resp = http_request("GET", f"{self.site['platform']}{C.PLAN_FALLBACK_PATH}",
                                headers, timeout=10, include_status=True)
        except PlatformError as e:
            raise PlatformError(f"M Plan 额度查询失败：{e}") from e
        if resp.get("_status") and int(resp["_status"]) >= 400:
            raise PlatformError(f"M Plan 额度查询返回 HTTP {resp['_status']}")
        return _plan_windows(resp)

    def _plan_title(self, headers: dict) -> str:
        try:
            resp = http_request("GET", f"{self.site['platform']}{C.PLAN_TITLE_PATH}",
                                headers, timeout=5)
        except PlatformError:
            return ""
        node = resp.get("current_subscribe") if isinstance(resp, dict) else None
        if isinstance(node, dict):
            return str(node.get("current_subscribe_title") or "").strip()
        return ""

    # --- 积分账本 -----------------------------------------------------------
    def fetch_credit_batches(self, user_id: str) -> list[dict] | None:
        """``credit/details`` 全量分页；读不完整返回 None（不报半份账）。"""
        batches: list[dict] = []
        for page in range(1, C.CREDIT_MAX_PAGES + 1):
            env = self._checked(self._account_request(
                C.CREDIT_DETAILS_PATH, user_id=user_id,
                extra_query={**C.CHECKIN_QUERY, "page_number": str(page),
                             "page_size": str(C.CREDIT_PAGE_SIZE),
                             "include_expired": "true"}), "积分明细")
            data = env if isinstance(env.get("details"), list) else (
                env.get("data") if isinstance(env.get("data"), dict) else {})
            details = data.get("details") if isinstance(data, dict) else None
            total = data.get("total_count") if isinstance(data, dict) else None
            if not isinstance(details, list) or not isinstance(total, int):
                return None
            batches.extend(details)
            if len(batches) >= total:
                return batches
            if not details:
                return None
        return None

    # --- 额度（quota_service 入口）-------------------------------------------
    def query_credits_detail(self, retry_empty: bool = True) -> dict:
        """组合额度载荷（credit_parse.parse_minimax 的输入）。

        ``{"_identity", "_membership", "_batches", "_windows", "_title"}``——
        各段独立 best-effort：某段失败只让该段缺失，不让整张额度卡变错误。

        ``retry_empty=True``（默认）：积分账本拉到「空列表」时等几秒再拉一次
        ——刚签完到积分入账有延迟（国际站实测 ~10-20 秒），立即快照会把
        空账本当「没有额度」。仅对账本空列表生效；真正的读取失败不重试。
        """
        user_id = self.ensure_user_id()
        payload: dict = {"_platform": self.platform}
        try:
            payload["_membership"] = self.fetch_membership(user_id)
        except PlatformError as e:
            payload["_membership_error"] = str(e)
        group = str((payload.get("_membership") or {}).get("opGroupId") or "")
        if (payload.get("_membership") or {}).get("hasTokenPlan") and group:
            try:
                windows, title = self.fetch_plan_windows(group)
                payload["_windows"] = windows
                payload["_title"] = title
            except PlatformError as e:
                payload["_windows_error"] = str(e)
        try:
            batches = self.fetch_credit_batches(user_id)
            if batches is not None and not batches and retry_empty:
                time.sleep(C.CREDIT_EMPTY_RETRY_DELAY)
                batches = self.fetch_credit_batches(user_id)
            if batches is not None:
                payload["_batches"] = batches
        except PlatformError as e:
            payload["_batches_error"] = str(e)
        if payload.get("_membership_error") and "登录已失效" in payload["_membership_error"]:
            payload["_status"] = 401
        return payload

    def query_credits_only(self) -> str:
        """签到日志里的一行余额摘要。"""
        try:
            payload = self.query_credits_detail()
        except PlatformError:
            return ""
        from ...clients import credit_parse
        parsed = credit_parse.parse_minimax(payload)
        if not parsed.get("ok"):
            return ""
        return f"当前额度: {parsed.get('remaining', 0):g} / {parsed.get('capacity', 0):g}"

    def probe(self) -> dict:
        """保存前测活：``/v1/api/user/info``（401/业务失效码会明确抛）。"""
        if not self.token:
            raise PlatformError("凭证缺少 accessToken")
        self.fetch_identity()
        return self.to_cred()

    # --- 每日签到 -----------------------------------------------------------
    def run_checkin(self) -> dict:
        """读面板 → 可领则领 → 按 claim_result 定案（magpie ``checkinOf``）。

        结果口径：``claimed`` 本次领到 / ``done`` 今天已领 / ``inactive`` 今日
        未开始或面板无今日 / ``ineligible`` 今日不可领。
        """
        result = {"platform": self.platform, "uid": self.cred.get("realUserID", "")}
        if not self.token:
            result.update(ok=False, status="凭证缺少 accessToken，请重新登录")
            return result
        try:
            user_id = self.ensure_user_id()
            panel = self._checked(self._account_request(
                C.SIGNIN_STATUS_PATH, user_id=user_id,
                extra_query=C.CHECKIN_QUERY), "签到面板")
        except PlatformError as e:
            result.update(ok=False, status=str(e))
            return result

        days = _signin_days(panel)
        if days is None:
            result.update(ok=False, status="签到面板响应异常（没有 7 天记录）")
            return result
        today = next((d for d in days if d.get("is_today")), None)
        if today is None:
            result.update(ok=True, status="今日签到未开始（面板无今日）")
            return result

        status = _num(today.get("status"))
        index = days.index(today)
        if status == C.SIGNIN_CLAIMED:
            points = _num(today.get("points")) or 0
            streak = _streak(days, index)
            result.update(ok=True, status=(
                f"今日已签到（连续 {streak} 天"
                + (f"，获得 {int(points)} 积分" if points else "") + "）"))
            result["credits"] = self.query_credits_only()
            return result
        if status == C.SIGNIN_UNAVAILABLE:
            result.update(ok=True, status="今日不可签到（面板标记不可用）")
            return result
        if status != C.SIGNIN_CLAIMABLE:
            result.update(ok=True, status="今日签到未开始")
            return result

        try:
            claim = self._checked(self._account_request(
                C.SIGNIN_CLAIM_PATH, user_id=user_id, body={},
                extra_query=C.CHECKIN_QUERY), "签到领取")
        except PlatformError as e:
            result.update(ok=False, status=f"签到失败：{e}")
            return result
        data = claim.get("data") if isinstance(claim.get("data"), dict) else {}
        outcome = _num(data.get("claim_result"))
        points = _num(data.get("points")) or 0
        streak = _streak(days, index - 1) + 1
        if outcome == C.CLAIM_OK:
            result.update(ok=True, status=(
                f"签到成功（连续 {streak} 天"
                + (f"，获得 {int(points)} 积分" if points else "") + "）"))
        elif outcome == C.CLAIM_ALREADY:
            result.update(ok=True, status=f"今日已签到（连续 {streak} 天）")
        else:
            result.update(ok=False, status=(
                f"签到返回未知结果：claim_result={data.get('claim_result')}"))
            return result
        result["credits"] = self.query_credits_only()
        return result

    # --- 模型清单 -----------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        """``/mavis/api/v1/models`` 的模型配置 → OpenAI 形态条目。"""
        headers = {"Accept": "application/json",
                   "Authorization": f"Bearer {self.token}"}
        try:
            payload = http_request("GET", C.models_url(self.site), headers,
                                   timeout=10, include_status=True)
        except PlatformError as e:
            raise PlatformError(f"MiniMax 模型接口不可达：{e}") from e
        status = payload.get("_status")
        if status in REFUSED_STATUS:
            raise PlatformError("MiniMax 登录已失效，请重新登录")
        if status and int(status) >= 400:
            raise PlatformError(f"MiniMax 模型接口返回 HTTP {status}")
        models = parse_models(payload)
        if not models:
            raise PlatformError("模型接口返回空列表")
        return models

    def to_cred(self) -> dict:
        out = {
            "accessToken": self.token,
            "refreshToken": self.refresh_token,
            "expiresAt": self.cred.get("expiresAt", 0),
            "issuedAt": self.cred.get("issuedAt", 0),
        }
        for key in ("realUserID", "email", "name", "subject", "accountId"):
            if self.cred.get(key):
                out[key] = self.cred[key]
        return out


class MiniMaxGlobalClient(MiniMaxClient):
    """国际站（minimax.io）客户端：同一套机器，站点不同。"""

    platform = "minimax-global"
    display_name = "MiniMax Code (Global)"


# ---------------------------------------------------------------------------
# 模型清单解析（magpie parseModels）
# ---------------------------------------------------------------------------
def parse_models(payload) -> list[dict]:
    """mcode 模型配置 → ``[{"id", "name", "max_input_tokens", ...}]``。

    形状：``{providers:[{providerId:"minimax", config:{models:{<id>:{...}},
    model_order:[...]}}]}``。``model_order`` 优先排序，其余按出现顺序补在后面。
    """
    if not isinstance(payload, dict):
        return []
    providers = payload.get("providers")
    if not isinstance(providers, list):
        return []
    provider = next((p for p in providers
                     if isinstance(p, dict) and p.get("providerId") == "minimax"), None)
    config = provider.get("config") if isinstance(provider, dict) else None
    models = config.get("models") if isinstance(config, dict) else None
    if not isinstance(models, dict):
        return []
    order = config.get("model_order") if isinstance(config.get("model_order"), list) else []
    ids = [i for i in order if i in models] + [i for i in models if i not in order]

    found: list[dict] = []
    for model_id in ids:
        entry = models.get(model_id)
        if not isinstance(entry, dict) or not str(model_id).strip():
            continue
        limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
        context, output = C.limits_of(model_id, _num(limit.get("context")),
                                      _num(limit.get("output")))
        modalities = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
        inputs = modalities.get("input") if isinstance(modalities.get("input"), list) else []
        images = "image" in [str(k).lower() for k in inputs] or entry.get("attachment") is True
        found.append({
            "id": str(model_id),
            "name": str(entry.get("name") or model_id),
            "max_input_tokens": context,
            "max_output_tokens": output,
            "supports_images": images,
        })
    return found


# ---------------------------------------------------------------------------
# 签到面板 / 计划窗口解析（纯函数，便于单测）
# ---------------------------------------------------------------------------
def _signin_days(panel: dict) -> list[dict] | None:
    """签到面板的 7 天记录（按 day_no 升序）；形状不对返回 None。"""
    data = panel.get("data") if isinstance(panel.get("data"), dict) else {}
    days = data.get("days") if isinstance(data.get("days"), list) else None
    if not days:
        return None
    days = [d for d in days if isinstance(d, dict)]
    days.sort(key=lambda d: _num(d.get("day_no")) or 0)
    if len(days) != 7 or any(_num(d.get("day_no")) != i + 1 for i, d in enumerate(days)):
        return None
    return days


def _streak(days: list[dict], index: int) -> int:
    """从 ``index`` 往前数连续已签天数（含 index）。"""
    count = 0
    for i in range(index, -1, -1):
        if _num(days[i].get("status")) != C.SIGNIN_CLAIMED:
            break
        count += 1
    return count


def _plan_windows(body: dict) -> list[dict]:
    """``model_remains[]`` → 额度窗口段（magpie ``planWindows``）。

    ``general`` 是套餐自身窗口（非 aside），其余模型组窗口一律 aside——一个
    模型组用尽不代表账号不可用。``status 3`` 是「不限量」，只在 general 出段。
    """
    if not isinstance(body, dict):
        return []
    base = body.get("base_resp")
    if isinstance(base, dict):
        code = _num(base.get("status_code"))
        if code not in (None, 0):
            raise PlatformError(str(_dig(base, "status_msg") or f"MiniMax said {int(code)}"))
    rows = body.get("model_remains")
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("model_name") or "").strip()
        if not name:
            continue
        interval_status = _num(row.get("current_interval_status"))
        weekly_status = _num(row.get("current_weekly_status"))
        if (interval_status == 3 and weekly_status == 3
                and not _num(row.get("current_interval_total_count"))
                and not _num(row.get("current_weekly_total_count"))):
            continue      # 该模型组没有这个桶
        general = name.lower() == "general"
        for spec in (
            {"prefix": "current_interval", "week": False},
            {"prefix": "current_weekly", "week": True},
        ):
            window = _plan_window(row, spec, general, name)
            if window:
                out.append(window)
    return out


def _plan_window(row: dict, spec: dict, general: bool, name: str) -> dict | None:
    """单个窗口段；该桶不存在返回 None。"""
    prefix = spec["prefix"]
    left = _num(row.get(f"{prefix}_remaining_percent"))
    status = _num(row.get(f"{prefix}_status")) or 0
    told = _num(row.get(f"{prefix}_used_percent"))
    total = _num(row.get(f"{prefix}_total_percent"))
    if spec["week"] and total is None:
        boost = _num(row.get("weekly_boost_permille"))
        if boost and boost > 1000:
            total = boost / 10
    if status not in (2, 3) and left is None and told is None:
        return None

    span = _plan_span(row, spec)
    if status == 3:
        if not general:
            return None
        return {"name": span, "display": "Unlimited", "aside": True}

    total = total if total and total > 0 else 100
    if status == 2:
        used = 100.0
    elif told is not None:
        used = max(0.0, min(100.0, (told / total) * 100))
    else:
        used = max(0.0, min(100.0, 100 - (left or 0)))

    window: dict = {"name": span, "used": used}
    end = _num(row.get("weekly_end_time" if spec["week"] else "end_time")) or 0
    if end > 0:
        window["expires_at"] = _ms_to_iso(end)
    items = _num(row.get(f"{prefix}_used_count"))
    of = _num(row.get(f"{prefix}_total_count"))
    if items is not None and of and 0 <= items <= of:
        window["amount"] = of if status == 2 else items
        window["limit"] = of
        window["unit"] = "videos" if name.lower() == "video" else "items"
    elif total != 100:
        window["limit"] = total
        window["amount"] = total if status == 2 else (told if told is not None
                                                     else used * total / 100)
        window["unit"] = "%"
    if not general:
        window["name"] = f"{name[0].upper()}{name[1:]} · {span}"
        window["aside"] = True
    return window


def _plan_span(row: dict, spec: dict) -> str:
    """窗口时长的展示名（5 hours / 7 days / Allowance）。"""
    if spec["week"]:
        return "7 days"
    start = _num(row.get("start_time")) or 0
    end = _num(row.get("end_time")) or 0
    if start > 0 and end > start:
        span_ms = _to_ms(end) - _to_ms(start)
        if span_ms > 86_400_000 and span_ms % 86_400_000 == 0:
            return f"{int(span_ms // 86_400_000)} days"
        if span_ms >= 3_600_000 and span_ms % 3_600_000 == 0:
            return f"{int(span_ms // 3_600_000)} hours"
        if span_ms > 0:
            return f"{int(span_ms // 60_000)} minutes"
    return "Allowance"


def _to_ms(value) -> int:
    num = _num(value) or 0
    return int(num if num >= 1e12 else num * 1000)


def _ms_to_iso(value) -> str:
    import datetime
    return datetime.datetime.utcfromtimestamp(_to_ms(value) / 1000).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
