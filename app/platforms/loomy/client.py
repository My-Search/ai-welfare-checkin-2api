"""Loomy（讯飞）客户端：短信登录 / 每日积分 / 双钱包 / 模型清单。

三个平面（constants.py 详注）：

- **账号域** ``account.xfinfr.com``：``/login/phone/sendMsgCode`` →
  ``/login/phone/checkCode``，每个请求带 HMAC-SHA1 签名头
  （:func:`.constants.sign_headers`）；
- **积分网关** ``loomyad.xunfei.cn``：``/api/v1/points/first-login``（每日赠送
  刷新 = 签到）、``/api/v2/points/records``（双钱包余额）、``/api/v1/models``。

会话形态：**双头**（``token`` + ``Authorization: Bearer``），14 天，无续期——
业务码 ``020002`` / ``100002`` 即登录态失效（:attr:`SESSION_DEAD_CODES`），
只能重新短信登录或重贴 session。

参考：magpie ``packages/loomy``（index.mjs，移植自 agent2api providers/loomy）。
"""
import time

from ..base import BaseClient, PlatformError, http_request
from . import constants as C

#: 积分网关判失效的两种途径：HTTP 401/403，或业务码 020002/100002
SESSION_DEAD_CODES = C.AUTH_CODES


def _to_num(value):
    """数值归一（上游余额字段可能带引号）；失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or abs(num) == float("inf"):
        return None
    return num


def beijing_midnight_ts() -> float:
    """下一个北京时间零点的 Unix 秒（每日赠送积分的重置点）。"""
    return (time.time() + 8 * 3600) // 86400 * 86400 + 86400 - 8 * 3600


def beijing_day() -> str:
    """北京时间今日（YYYY-MM-DD），与机器时区无关。"""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


class LoomyClient(BaseClient):
    platform = "loomy"
    display_name = "Loomy"

    #: session 是 14 天绝对有效期（登录时刻 + SESSION_TTL），不是「签发后
    #: N 小时内可用」——全局 REFRESH_MARGIN 窗口不适用，登录时写入 expiresAt。
    refresh_margin = 0

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        session = str(self.cred.get("accessToken") or "").strip()
        if session:
            self.cred["accessToken"] = session

    @property
    def token(self) -> str:
        return str(self.cred.get("accessToken") or "").strip()

    def primary_token(self) -> str:
        return self.token

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        """Loomy 无续期接口：session 到期只能重登，永不成功。

        与 ZCode 同语义：置 ``_refresh_rejected``，让保活巡检在 session 过期后
        直接报「登录已失效，请重新授权」，而不是每轮当网络故障空打一次、
        永远停在「刷新未成功（下轮重试）」。
        """
        self.cred["_refresh_rejected"] = True
        return False

    # --- 账号域（HMAC-SHA1 签名）--------------------------------------------
    def _signed_post(self, path: str, param: dict) -> dict:
        """账号域签名 POST：签名必须覆盖发出的确切字节，只序列化一次。"""
        body_string = C.dumps(C.login_body(param))
        resp = http_request("POST", f"{C.XFYUN_BASE}{path}",
                            C.sign_headers("POST", path, body_string),
                            body=body_string.encode("utf-8"), timeout=C.TIMEOUT)
        status = resp.get("_status")
        if status and status != 200:
            raise PlatformError(f"Loomy 账号接口返回 HTTP {status}")
        return resp

    # --- 积分网关（双头会话）-------------------------------------------------
    def _token_request(self, method: str, path: str,
                       body: dict | None = None) -> dict:
        if not self.token:
            raise PlatformError("Loomy 登录态缺失，请重新登录")
        headers = C.token_headers(self.token, body)
        resp = http_request(method, f"{C.POINTS_BASE}{path}", headers,
                            body=body, timeout=C.TIMEOUT)
        status = resp.get("_status")
        if status in (401, 403):
            raise PlatformError("Loomy 登录态已失效，请重新登录")
        if status and status != 200:
            raise PlatformError(f"Loomy 接口返回 HTTP {status}")
        return resp

    # --- 短信登录链（供 router 调用）----------------------------------------
    def send_sms(self, phone: str) -> str:
        """发送验证码，返回上游 ``msgid``（登录步必须回传）。"""
        sent = self._signed_post("/login/phone/sendMsgCode",
                                 {"ccode": "86", "phone": phone, "expire": 300})
        if C.code_of(sent) != C.OK:
            raise PlatformError(
                f"验证码发送失败：{C.message_of(sent) or f'code={C.code_of(sent)}'}")
        msgid = str((sent.get("data") or {}).get("msgid") or "").strip()
        if not msgid:
            raise PlatformError("验证码发送成功但上游没有返回 msgid")
        return msgid

    def login_with_code(self, phone: str, code: str, msgid: str) -> dict:
        """验证码换 14 天 session，返回可直接入库的凭证 dict。"""
        answer = self._signed_post("/login/phone/checkCode",
                                   {"ccode": "86", "phone": phone,
                                    "mcode": code, "msgid": msgid,
                                    "expire": C.SESSION_TTL})
        if C.code_of(answer) in SESSION_DEAD_CODES:
            raise PlatformError("登录失败：登录态已失效，请重新获取验证码")
        if C.code_of(answer) != C.OK:
            raise PlatformError(
                f"登录失败：{C.message_of(answer) or f'code={C.code_of(answer)}'}")
        data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
        session = str(data.get("session") or "").strip()
        if not session:
            raise PlatformError("登录成功但上游没有返回 session")
        now = time.time()
        return {
            "accessToken": session,
            "expiresAt": now + C.SESSION_TTL,
            "issuedAt": now,
            "uid": str(data.get("userid") or "").strip(),
            "phoneTail": C.mask_phone(phone),
        }

    # --- 额度（双钱包）-------------------------------------------------------
    def query_points(self) -> dict:
        """``/api/v2/points/records``：records 列表里捎带双钱包余额字段。"""
        return self._token_request(
            "GET",
            "/api/v2/points/records?pageNo=1&pageSize=1"
            "&direction=debit&granularity=chat")

    def query_credits_detail(self) -> dict:
        """credit_parse.parse_loomy 的输入（records 载荷，含双钱包字段）。"""
        return self.query_points()

    def query_credits_only(self) -> str:
        """签到日志里的一行余额摘要。"""
        try:
            data = self._wallets()
        except PlatformError:
            return ""
        daily, permanent = data.get("daily"), data.get("permanent")
        parts = []
        if daily is not None:
            parts.append(f"每日 {int(daily)}")
        if permanent is not None:
            parts.append(f"永久 {int(permanent)}")
        return f"当前积分: {' / '.join(parts)}" if parts else ""

    def _wallets(self) -> dict:
        """解析双钱包：``(daily, permanent)``，缺失的字段不编造。"""
        payload = self.query_points()
        if C.code_of(payload) in SESSION_DEAD_CODES:
            raise PlatformError("Loomy 登录态已失效，请重新登录")
        if C.code_of(payload) not in ("", C.OK):
            raise PlatformError(
                f"积分查询失败：{C.message_of(payload) or f'code={C.code_of(payload)}'}")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        return {"daily": _to_num(inner.get("dailyBalance")),
                "permanent": _to_num(inner.get("balance")),
                "daily_limit": _to_num(inner.get("dailyLimitPoints")),
                "daily_remaining": _to_num(inner.get("dailyRemainingPoints")),
                "raw": inner}

    # --- 每日签到（first-login 刷新每日赠送）---------------------------------
    def run_checkin(self) -> dict:
        """首登刷新：before/after 差值判 claimed/done（端点恒回成功）。"""
        result = {"platform": "loomy", "uid": self.cred.get("uid", "")}
        if not self.token:
            result.update(ok=False, status="凭证缺少 accessToken（session）")
            return result

        try:
            before = self._daily_balance()
        except PlatformError as e:
            result.update(ok=False, status=f"无法读取签到前余额，未执行每日刷新：{e}")
            return result

        try:
            payload = self._token_request("POST", "/api/v1/points/first-login", {})
        except PlatformError as e:
            result.update(ok=False, status=f"每日积分刷新失败：{e}")
            return result
        if C.code_of(payload) in SESSION_DEAD_CODES:
            result.update(ok=False, status="Loomy 登录态已失效，请重新登录")
            return result
        if C.code_of(payload) != C.OK:
            result.update(ok=False, status=(
                f"每日积分刷新失败：{C.message_of(payload) or f'code={C.code_of(payload)}'}"))
            return result

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        after = _to_num(inner.get("dailyBalance"))
        if after is None:
            after = self._daily_balance_quiet()
        if before is not None and after is not None and after > before:
            gained = int(after - before)
            result.update(ok=True, status=f"每日赠送积分已刷新（当前 {int(after)}）；今日首登奖励 +{gained}")
        else:
            result.update(ok=True, status=(
                f"每日赠送积分已刷新（当前 {int(after)}）" if after is not None
                else "每日赠送积分已刷新"))
        result["credits"] = self.query_credits_only()
        return result

    def _daily_balance(self) -> float | None:
        return self._wallets().get("daily")

    def _daily_balance_quiet(self) -> float | None:
        try:
            return self._daily_balance()
        except PlatformError:
            return None

    # --- 模型清单 ------------------------------------------------------------
    def fetch_models(self) -> list[dict]:
        """实时 ``/api/v1/models``：OpenAI 形态条目，显示名带积分倍率。"""
        payload = self._token_request("GET", "/api/v1/models")
        code = C.code_of(payload)
        if code and code != C.OK:
            raise PlatformError(f"模型接口返回 code={code}")
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise PlatformError("模型接口响应格式异常")
        # 先回填图片能力表（vision 位判据的数据源，见 constants.prefers_tag_format）
        C.remember_catalog_supports_images(entries)
        found: list[dict] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            name, rate = C.split_rate_suffix(
                str(entry.get("name") or entry.get("display_name") or mid))
            found.append({"id": mid, "name": name or mid, "rate": rate or ""})
        if not found:
            raise PlatformError("模型接口返回空列表")
        return found

    def to_cred(self) -> dict:
        out = {
            "accessToken": self.token,
            "expiresAt": self.cred.get("expiresAt", 0),
            "issuedAt": self.cred.get("issuedAt", 0),
            "uid": str(self.cred.get("uid") or ""),
        }
        if self.cred.get("phoneTail"):
            out["phoneTail"] = self.cred["phoneTail"]
        return out
