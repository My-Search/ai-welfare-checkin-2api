"""百度搭子（DuMate）客户端：Cookie 登录 / gateway token / 每日积分 / 额度。

会话链路（参考 magpie-dumate 0.3.0）::

    浏览器/桌面端 Cookie ──► console.bce.baidu.com/api/dumate/app/token/get
                             └─► gateway token（约 14h，每小时刷新）

Cookie 失效 = 登录失效（百度会话没有客户端可续期的 refresh token），
只能重新登录粘贴；这与本项目其它平台的 ``refresh()`` 语义不同——
:func:`refresh` 在这里做的是「**用同一份 Cookie 换新的 gateway token**」，
Cookie 本身失效时才返回 False。

控制台接口的三个非显然约束（magpie 同款，踩过坑）：

1. **不跟随重定向**：会话过期时上游是 302 跳登录页（HTML），跟随会把
   「登录态失效」降级成普通 502——本模块用 ``redirect=manual`` 语义
   （urllib 默认不跟随跨主机 302，但会跟随同主机；这里显式按状态码判定）。
2. **非 JSON 响应 = 登录页**：控制台返回 HTML 登录页时按「登录失效」处理，
   而不是「接口 500」。
3. **签到积分按差额算**：``loginBonus`` POST 成功后读 ``loginBonusInfo``
   的 ``totalPoints`` 差额，数额由服务端决定（不写死 +500）。
"""
import json
import time

from ..base import BaseClient, PlatformError, http_request, refresh_lock
from . import constants as C


def _num(value):
    """数值归一（上游可能给字符串）；失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or abs(num) == float("inf"):
        return None
    return num


class DuMateClient(BaseClient):
    platform = "dumate"
    display_name = "百度搭子 DuMate"

    #: gateway token 服务端约 14 小时；提前 30 分钟换新。
    refresh_margin = C.TOKEN_REFRESH_MARGIN

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        # Cookie 统一存成「name=value; ...」的整串（落库与展示都更简单）
        raw = str(self.cred.get("cookie") or self.cred.get("accessToken") or "")
        if raw and not str(self.cred.get("cookie") or ""):
            self.cred["cookie"] = raw.strip()

    # --- 凭据 ---------------------------------------------------------------
    @property
    def cookie(self) -> str:
        """原始 Cookie 串（未解析）。"""
        return str(self.cred.get("cookie") or "").strip()

    @property
    def cookies(self) -> list[dict]:
        """解析后的 Cookie 项列表。"""
        return C.parse_cookie_string(self.cookie)

    @property
    def token(self) -> str:
        """gateway token（反代用）。"""
        return str(self.cred.get("gatewayToken") or "").strip()

    def primary_token(self) -> str:
        return self.token

    # --- 控制台请求 ---------------------------------------------------------
    def _console_headers(self, cookies: list[dict]) -> dict:
        return {
            "Cookie": C.build_cookie_header(cookies, C.console_host()),
            "User-Agent": C.UA,
            "Accept": "application/json",
            "Referer": f"{C.CONSOLE_BASE}/",
        }

    def _console_get(self, path: str, cookies: list[dict] | None = None) -> dict:
        """控制台 GET（返回 ``result`` 节点）。

        登录失效的两种形态都归一到 ``PlatformError``：302 跳登录页、HTML
        登录页、JSON 里的「登录凭证」文案。
        """
        cookies = self.cookies if cookies is None else cookies
        header = C.build_cookie_header(cookies, C.console_host())
        if not header:
            raise PlatformError("百度搭子登录态缺失，请重新登录")
        resp = http_request("GET", f"{C.CONSOLE_BASE}{path}",
                            self._console_headers(cookies),
                            timeout=20, include_status=True)
        status = resp.get("_status")
        if status and int(status) >= 300 and int(status) < 400:
            raise PlatformError("百度搭子登录态已失效（接口跳转到登录页），请重新登录")
        payload = self._unwrap(resp, "控制台查询")
        return payload

    def _console_post(self, path: str, body: dict | None = None,
                      cookies: list[dict] | None = None) -> dict:
        """控制台 POST（签到领取用）。"""
        cookies = self.cookies if cookies is None else cookies
        header = C.build_cookie_header(cookies, C.console_host())
        if not header:
            raise PlatformError("百度搭子登录态缺失，请重新登录")
        headers = {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": C.CONSOLE_BASE,
            "Referer": f"{C.CONSOLE_BASE}/",
            "Cookie": header,
            "csrftoken": C.csrf_token_of(cookies, C.console_host()),
            "User-Agent": C.UA,
            "Accept": "application/json",
        }
        resp = http_request("POST", f"{C.CONSOLE_BASE}{path}", headers,
                            body=body or {}, timeout=20, include_status=True)
        status = resp.get("_status")
        if status and int(status) >= 300 and int(status) < 400:
            raise PlatformError("百度搭子登录态已失效（接口跳转到登录页），请重新登录")
        return self._unwrap(resp, "控制台提交")

    @staticmethod
    def _unwrap(resp: dict, what: str) -> dict:
        """控制台信封 → ``result``；非 JSON / 错误码按登录失效或业务错抛。"""
        if not isinstance(resp, dict):
            raise PlatformError(f"百度搭子{what}响应格式异常")
        status = resp.get("_status")
        raw = resp.get("_raw")
        if isinstance(raw, str) and raw:
            head = raw[:500]
            if "登录" in head or "login" in head.lower() or "<!DOCTYPE" in head \
                    or "<html" in head.lower():
                raise PlatformError("百度搭子登录态已失效（返回登录页），请重新登录")
            raise PlatformError(f"百度搭子{what}返回非 JSON 响应：{head[:120]}")
        if status and int(status) >= 400:
            raise PlatformError(f"百度搭子{what}返回 HTTP {status}")
        code = resp.get("code")
        if code not in (0, None) or resp.get("success") is False:
            message = str(resp.get("message") or resp.get("msg") or f"code={code}")
            if "登录凭证" in message or "重新登录" in message or "login" in message.lower():
                raise PlatformError(f"百度搭子登录态已失效（{message}），请重新登录")
            raise PlatformError(f"百度搭子{what}失败：{message}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {}

    # --- token 换取与续期 ----------------------------------------------------
    def missing_cookies(self) -> list[str]:
        """缺哪些必需会话 Cookie（空列表 = 齐全）。"""
        return C.missing_required_cookies(self.cookies)

    def check_cookie(self) -> dict:
        """Cookie 前置校验：缺关键键时抛可操作报错，否则原样返回。

        在换 token / 查询额度前统一调用：缺 ``bce-sessionid`` 这类 httpOnly
        会话键时，上游对所有接口都回登录页，若不前置判定，用户只会看到
        「登录态已失效」而不知道是**复制方式**错了。
        """
        missing = self.missing_cookies()
        if missing:
            raise PlatformError(
                f"Cookie 缺少关键字段：{', '.join(missing)}。{C.MISSING_COOKIE_HINT}")
        return {"ok": True}

    def fetch_gateway_token(self) -> dict:
        """用 Cookie 换 gateway token（``{token, expired_at}``）。"""
        self.check_cookie()
        result = self._console_get(C.TOKEN_PATH)
        token = str(result.get("token") or "").strip()
        if not token:
            raise PlatformError("百度搭子未返回 gateway token")
        expired_at = result.get("expired_at")
        expires_at = 0.0
        if expired_at:
            import datetime
            try:
                text = str(expired_at).replace("Z", "+00:00")
                expires_at = datetime.datetime.fromisoformat(text).timestamp()
            except ValueError:
                expires_at = 0.0
        if not expires_at or expires_at <= time.time():
            expires_at = time.time() + C.TOKEN_TTL_SECONDS
        return {"gatewayToken": token, "expiresAt": expires_at}

    def refresh(self) -> bool:
        """换新的 gateway token（Cookie 本身失效时才失败）。

        只有 Cookie 真失效（返回登录页 / 缺关键键 / 明确「重新登录」）才置
        ``_refresh_rejected``；网络抖动、5xx、非 JSON 脏响应留给下一轮重试——
        把一次网络失败记成「登录失效」，用户会被迫白重新登录一次。
        """
        try:
            nxt = self.fetch_gateway_token()
        except PlatformError as e:
            text = str(e)
            if any(key in text for key in ("登录", "login", "Cookie 缺少")):
                self.cred["_refresh_rejected"] = True
            return False
        # 只保留 Cookie（下次刷新还要用它）与业务字段，token 相关整体替换
        keep = {k: v for k, v in self.cred.items()
                if k.startswith("_") or k in ("cookie", "uid", "name")}
        self.cred.clear()
        self.cred.update(nxt)
        self.cred.update(keep)
        self.cred["_refresh_rejected"] = False
        return True

    def ensure_token(self) -> bool:
        """确保 gateway token 可用（临期则用 Cookie 换新并落库）。

        与基类同口径：返回 False 只表示「刷新被拒 + token 已过期」。刷新暂时
        失败但旧 token 还在有效期内，仍然放行（请求还能用掉最后的窗口）。
        """
        if self.token and not self.needs_refresh():
            return True
        with refresh_lock(self.account_id or f"client:{id(self)}"):
            self.reload_credentials()
            if self.token and not self.needs_refresh():
                return True
            if self.refresh_with_cache():
                self._persist_safely()
                return True
            return not self.token_dead()

    def to_cred(self) -> dict:
        """落库形态：Cookie 保留 + gateway token + 到期时间。"""
        out = {k: v for k, v in self.cred.items() if not k.startswith("_")}
        out["cookie"] = self.cookie
        return out

    # --- 额度 ---------------------------------------------------------------
    def fetch_quota(self) -> dict:
        """额度：``quota_overview`` + ``loginBonusInfo``（缺一不影响另一项）。"""
        overview = self._console_get(C.QUOTA_OVERVIEW_PATH)
        bonus = {}
        try:
            bonus = self._console_get(C.LOGIN_BONUS_INFO_PATH)
        except PlatformError:
            bonus = {}
        return {"_overview": overview, "_bonus": bonus}

    def query_credits_detail(self) -> dict:
        """额度载荷（credit_parse.parse_dumate 的输入）。"""
        payload: dict = {"_platform": self.platform}
        try:
            payload.update(self.fetch_quota())
        except PlatformError as e:
            message = str(e)
            if "登录态已失效" in message:
                payload["_status"] = 401
            payload["_error"] = message
        return payload

    def query_credits_only(self) -> str:
        """签到日志里的一行余额摘要。"""
        try:
            payload = self.query_credits_detail()
        except PlatformError:
            return ""
        from ...clients import credit_parse
        parsed = credit_parse.parse_dumate(payload)
        if not parsed.get("ok"):
            return ""
        return f"当前额度: {parsed.get('remaining', 0):g} / {parsed.get('capacity', 0):g}"

    # --- 每日签到 -----------------------------------------------------------
    def run_checkin(self) -> dict:
        """每日登录积分领取（magpie ``checkin`` 语义）。

        四态：``claimed`` 本次领到 / ``done`` 今天已领 / ``inactive``
        请求已提交但积分未到账 / ``failed`` 失败。
        """
        result = {"platform": self.platform,
                  "uid": str(self.cred.get("uid") or "")}
        if not self.cookie:
            result.update(ok=False, status="凭证缺少 Cookie，请重新登录")
            return result
        missing = self.missing_cookies()
        if missing:
            result.update(ok=False,
                          status=f"Cookie 缺少关键字段：{', '.join(missing)}。"
                                 f"{C.MISSING_COOKIE_HINT}")
            return result
        try:
            before = self._console_get(C.LOGIN_BONUS_INFO_PATH)
        except PlatformError as e:
            result.update(ok=False, status=f"查询签到状态失败：{e}")
            return result

        if before.get("hasIssued") is True:
            days = before.get("totalTimes")
            streak = f"（累计 {days} 天）" if days else ""
            result.update(ok=True, status=f"今日已签到{streak}")
            result["credits"] = self.query_credits_only()
            return result

        before_points = _num(before.get("totalPoints")) or 0.0
        try:
            self._console_post(C.LOGIN_BONUS_PATH, {})
        except PlatformError as e:
            result.update(ok=False, status=f"签到失败：{e}")
            return result

        after = {}
        try:
            after = self._console_get(C.LOGIN_BONUS_INFO_PATH)
        except PlatformError:
            after = {}
        if after.get("hasIssued") is True:
            after_points = _num(after.get("totalPoints")) or 0.0
            delta = max(0, round(after_points - before_points))
            days = after.get("totalTimes")
            streak = f"（累计 {days} 天）" if days else ""
            gain = f" +{delta} 积分" if delta else ""
            result.update(ok=True, status=f"签到成功{gain}{streak}")
        else:
            result.update(ok=False,
                          status="签到请求已提交，但今日积分尚未到账（可能延迟，稍后自动重试）")
            return result
        result["credits"] = self.query_credits_only()
        return result

    # --- 模型清单 -----------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        """模型清单：优先上游 ``/models``，失败回退内置兜底清单。

        网关的 ``/models`` 需鉴权（未带 token 返回 401「API Key 无效」，
        而不存在路径返回 400「v2 API not support」——端点真实存在）。
        OpenAI 兼容的 ``{data: [{id, ...}]}`` 是已知的两种成功形态之一，
        上游若返回别的结构则放弃、走兜底（不因清单失败影响账号可用性）。
        """
        if self.token:
            try:
                resp = http_request("GET", f"{C.GATEWAY_BASE}/models",
                                    {"Authorization": f"Bearer {self.token}",
                                     "Accept": "application/json"},
                                    timeout=15, include_status=True)
                status = resp.get("_status")
                # include_status=True 时 JSON 响应直接解析到顶层（非 _raw）：
                # 成功响应体形如 {"data": [...]}，失败是 {"error_code": ...}。
                data = resp.get("data")
                if status and int(status) < 300 \
                        and isinstance(data, list) and data:
                    models = []
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        mid = str(item.get("id") or "").strip()
                        if not mid:
                            continue
                        models.append({"id": mid,
                                       "name": str(item.get("name") or mid),
                                       "context": item.get("context"),
                                       "output": item.get("output"),
                                       "reasoning": bool(item.get("reasoning"))})
                    if models:
                        return models
            except Exception:
                pass  # 清单失败不致命：回退兜底
        return [{"id": m[0], "name": m[1],
                 "context": m[2], "output": m[3], "reasoning": m[4]}
                for m in C.FALLBACK_MODELS]

    # --- 身份 ---------------------------------------------------------------
    def fetch_identity(self) -> dict:
        """账号标识（uid）：控制台不直给用户 id，用 Cookie 摘要占位。"""
        import hashlib
        digest = hashlib.sha256(self.cookie.encode("utf-8")).hexdigest()[:16]
        return {"uid": f"dumate-{digest}",
                "name": str(self.cred.get("name") or "百度搭子 DuMate")}
