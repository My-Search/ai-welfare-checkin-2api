"""Qoder（qoder.com.cn 国内站）客户端：签到 / 额度 / 模型清单 / token 刷新。

移植自 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）的 ``checkin.go``（签到 campaigns 流程）、``account/oauth.go``
（额度）与 ``internal/bridge/bridge.go``（模型清单）。

凭证结构（落 accounts.credentials）::

    {
      "uid": "...", "name": "...", "email": "...", "userType": "personal_standard",
      "deviceToken": "dt-...",     # 鉴权主 token（签到 / userinfo / 额度 / 模型）
      "refreshToken": "drt-...",   # 续期凭据（/api/v1/deviceToken/refresh 轮换）
      "region": "cn",
      "expiresAt": <float>,        # 可选；设备授权/刷新下发，约 30 天
    }

两条鉴权链路（实测 2026-09，务必区分）：
- **普通 Bearer** device token：``openapi.qoder.com.cn`` 下的 userinfo / plan /
  quota，以及签到 ``/sash/api/v1/me/*``（附 ``cosy-clienttype: 10``）。
- **cosy 签名**：``gateway.qoder.com.cn/algo`` 下的模型清单 / 聊天 / jobToken。
  给 openapi 端点加 cosy 签名会 401 ``TOKEN_INVALID``（反之 model/list 用普通
  Bearer 会 403 ``Signature invalid``）。

签到链路（抓包还原，仅需 device token + cosy-clienttype: 10，无需签名）：
  GET  /sash/api/v1/me/campaigns          → 找 CLAIM_BENEFIT/CLAIMABLE 活动
  POST /sash/api/v1/me/campaigns/{id}/claim → 领取（空 body）
签到按「活动窗口」去重，`replayed=true` 表示今日已领取。

令牌模型（**已更新 2026-09-30**）：device token（``dt-``）**约 30 天过期**，
可用 ``POST /api/v1/deviceToken/refresh``（body ``{"refresh_token":"drt-..."}``，
普通 JSON 无需签名）续期，响应同时轮换 device/refresh token。早期文档所称
「无刷新端点、有效期至 9999 年」已不成立；这里做临期主动续期 + 401 时
刷新重试，失败（refresh 被拒）才提示重新授权。
"""
import base64
import json
import time

from ... import config
from ..base import BaseClient, PlatformError, http_request
from .protocol import cosy, fingerprint, oauth, region, transport

# 会话失效特征（cosy 401/403 或业务码）
DEAD_MARKERS = ("unauthorized", "invalid token", "token expired",
                "login required", "401")

# 旧凭证（无 expiresAt，多为 2026-09 之前导入）兜底为「长期有效」，避免
# needs_refresh() 空转；新凭证由设备授权/刷新接口下发真实 expiresAt（约 30 天）。
_LONG_LIVED_TS = 253402214400.0


class QoderClient(BaseClient):
    platform = "qoder"
    display_name = "Qoder"

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.uid = str(self.cred.get("uid") or "")

    # --- token 判定 ---------------------------------------------------------
    @property
    def expires_at(self) -> float:
        """Qoder device token 的过期时刻。

        凭证带 ``expiresAt``（设备授权 / 刷新接口都会下发，约 30 天后过期）时以它
        为准，使 ``needs_refresh()`` 能在临期窗口触发续期；旧凭证或上游未下发
        过期时间时视为长期有效（避免反复触发无意义的刷新）。
        """
        val = float(self.cred.get("expiresAt", 0) or 0)
        return val if val > 0 else _LONG_LIVED_TS

    def _device_token(self) -> str:
        return str(self.cred.get("deviceToken") or "")

    def _refresh_token(self) -> str:
        return str(self.cred.get("refreshToken") or "")

    def primary_token(self) -> str:
        """反代/query 用主 token 即 deviceToken（Qoder 无 accessToken 字段）。"""
        return self._device_token()

    # --- token 刷新 ---------------------------------------------------------
    def refresh(self) -> bool:
        """用 ``drt-`` refreshToken 换新的 device token / refreshToken（并落库）。

        端点 ``POST /api/v1/deviceToken/refresh``（普通 JSON，无需 cosy 签名，
        实测 2026-09-30 可用）。响应同时轮换 device_token 与 refresh_token，
        必须立刻写回，否则下次拿到的是已作废的旧 refreshToken。

        刷新凭据被平台明确拒绝（401/403）→ 置 ``_refresh_rejected`` 并返回 False，
        由上层提示重新授权；网络等瞬时故障不做该标记，留待下轮重试。
        """
        rt = self._refresh_token()
        if not rt:
            self.cred["_refresh_rejected"] = True
            return False
        try:
            data = oauth.refresh_device_token(rt)
        except Exception as e:  # RuntimeError（含 .rejected）/ 网络异常
            if getattr(e, "rejected", False):
                self.cred["_refresh_rejected"] = True
            self._persist()
            return False
        new_device = str(data.get("device_token") or "")
        if not new_device:
            self.cred["_refresh_rejected"] = True
            self._persist()
            return False
        self.cred["deviceToken"] = new_device
        new_rt = str(data.get("refresh_token") or "")
        if new_rt:
            self.cred["refreshToken"] = new_rt
        exp = oauth.parse_expires_at(data.get("expires_at"))
        if exp > 0:
            self.cred["expiresAt"] = exp
        self.cred.pop("_refresh_rejected", None)
        self._persist()
        return True

    def mark_expired(self) -> None:
        """上游明确 401/凭证失效时调用：标记需重新登录。"""
        self.cred["_refresh_rejected"] = True
        self.cred["expiresAt"] = 1  # 置为过去的时刻，触发「失效」判定
        self._persist()

    # --- 签到（campaigns 流程） ---------------------------------------------
    def _checkin_headers(self) -> dict:
        return {
            "authorization": f"Bearer {self._device_token()}",
            "accept": "application/json",
            "accept-language": "zh-CN",
            "user-agent": region.CHECKIN_USER_AGENT,
            "cosy-clienttype": region.CHECKIN_CLIENT_TYPE,
        }

    def _checkin_request(self, method: str, path: str, body: dict | None = None) -> dict:
        """签到类请求（无 cosy 签名，仅 device token）。"""
        url = f"{region.SASH_BASE}{path}"
        headers = self._checkin_headers()
        if method == "POST":
            headers["origin"] = f"https://{region.CHECKIN_HOST}"
        return http_request(method, url, headers, body, timeout=60)

    def check_status(self) -> dict:
        return self._checkin_request("GET", "/campaigns")

    def do_checkin(self) -> dict:
        """查询活动并领取第一个可领取的 CLAIM_BENEFIT 活动。"""
        return self._campaigns_checkin()

    @staticmethod
    def _is_auth_error(resp: dict) -> bool:
        """响应是否为鉴权失效。

        ``http_request`` 现在保证非 2xx 一定带 ``_status``；同时兜底上游把
        401 包成 200 或只回 JSON 业务码的情况。
        """
        if not isinstance(resp, dict):
            return False
        if resp.get("_status") in (401, 403):
            return True
        code = str(resp.get("code") or "").upper()
        return code in ("TOKEN_EXPIRE", "TOKEN_INVALID", "UNAUTHORIZED")

    def _campaigns_checkin(self) -> dict:
        listing = self.check_status()
        # 鉴权失效：先尝试用 refreshToken 换新 device token 后重试一次
        if self._is_auth_error(listing):
            if self._refresh_token() and self.refresh():
                listing = self.check_status()
            if self._is_auth_error(listing):
                return {"ok": False, "auth_failed": True,
                        "status": "登录已失效，请重新授权"}
        if listing.get("_status") not in (None, 200):
            return {"ok": False, "status": f"查询活动失败 HTTP {listing.get('_status')}"}

        campaigns = listing.get("campaigns")
        if not isinstance(campaigns, list):
            return {"ok": False, "status": "活动列表格式异常"}

        target = None
        already_claimed = False
        window_date = ""
        for c in campaigns:
            if not isinstance(c, dict):
                continue
            if c.get("actionType") != "CLAIM_BENEFIT":
                continue
            start_at = c.get("startAt") or 0
            if start_at:
                window_date = time.strftime("%Y-%m-%d", time.localtime(start_at))
            status = str(c.get("claimStatus") or "")
            if status == "CLAIMABLE":
                target = c
                break
            if status == "CLAIMED":
                already_claimed = True

        if target is None:
            if already_claimed:
                return {"ok": True, "status": "今日已领取", "claimed": True,
                        "window_date": window_date}
            return {"ok": False, "status": "无可用签到活动"}

        campaign_id = str(target.get("campaignId") or "")
        if not campaign_id:
            return {"ok": False, "status": "活动缺少 campaignId"}
        claim = self._checkin_request("POST", f"/campaigns/{campaign_id}/claim")
        if self._is_auth_error(claim):
            return {"ok": False, "auth_failed": True, "status": "登录已失效，请重新授权"}
        status_code = claim.get("_status")
        if status_code not in (None, 200):
            return {"ok": False, "status": f"领取失败 HTTP {status_code}"}

        cr_status = str(claim.get("status") or "")
        replayed = bool(claim.get("replayed"))
        if cr_status == "CLAIMED":
            if replayed:
                return {"ok": True, "status": "今日已领取", "claimed": True,
                        "window_date": window_date}
            amount = ((claim.get("benefit") or {}).get("amount")) or 100
            return {"ok": True, "status": f"领取成功 +{amount} Credits",
                    "claimed": True, "amount": amount, "window_date": window_date,
                    "expires_at": claim.get("expiresAt", "")}
        return {"ok": False, "status": f"未知状态: {cr_status}"}

    # --- cosy 会话（额度 / 模型） -------------------------------------------
    def _build_session(self) -> cosy.Session:
        device_token = self._device_token()
        try:
            info = oauth.fetch_userinfo(device_token)
        except Exception:
            info = {}
        uid = self.uid or oauth._resolve_user_id(info) or ""
        identity = cosy.AuthIdentity(
            name=str(info.get("name") or self.cred.get("name") or ""),
            aid=uid, uid=uid,
            yx_uid=str(info.get("yx_uid") or ""),
            organization_id=str(info.get("organization_id") or ""),
            organization_name=str(info.get("organization_name") or ""),
            user_type=str(info.get("userType") or self.cred.get("userType")
                          or "personal_standard"),
            security_oauth_token=device_token,
            refresh_token=str(self.cred.get("refreshToken") or ""),
        )
        return transport.build_session(identity, uid, device_token)

    def query_credits_detail(self) -> dict:
        """额度明细（**普通 Bearer** device token，不签名）。

        实测：``openapi.qoder.com.cn`` 的 quota/plan 端点加 cosy 签名会 401
        ``TOKEN_INVALID``，必须用普通 ``Authorization: Bearer <deviceToken>``
        （参考 qoder2api account/oauth.go FetchQuota）。

        鉴权类失败（401/403）返回带 ``_status`` 的 dict（与其它平台一致，
        交由 quota_service._is_auth_error 判定为「登录已失效」）；其余网络/
        解析错误抛 PlatformError。
        """
        device_token = self._device_token()
        try:
            quota = transport.bearer_get(region.QUOTA_URL, device_token, timeout=30)
        except transport.CosyError as e:
            if e.status in (401, 403):
                return {"_status": e.status, "code": "TOKEN_INVALID",
                        "message": e.body[:200] or "invalid token"}
            raise PlatformError(f"额度接口失败: {e}") from e
        plan = ""
        try:
            plan_resp = transport.bearer_get(region.PLAN_URL, device_token, timeout=15)
            plan = str(plan_resp.get("plan_tier_name") or "")
        except transport.CosyError:
            plan = ""
        if isinstance(quota, dict):
            quota["_plan"] = plan
        return quota

    def query_credits(self) -> dict:
        return self.query_credits_detail()

    # --- 模型清单（cosy 签名） ----------------------------------------------
    def fetch_models(self) -> list[dict]:
        """拉取账号真实可用模型（/algo/api/v2/model/list）。

        返回 ``[{"id","name","is_reasoning","context_window","max_input_tokens",
        "rate"}, ...]``；异常抛 PlatformError。
        """
        session = self._build_session()
        try:
            resp = transport.fetch_model_list_raw(session)
        except transport.CosyError as e:
            raise PlatformError(f"模型接口失败: {e}") from e
        models = _parse_models(resp)
        if not models:
            raise PlatformError("模型接口返回空列表")
        return models

    # --- 主流程 -------------------------------------------------------------
    def run_checkin(self) -> dict:
        result = {"platform": "qoder", "uid": self.uid}

        if not self._device_token():
            result["ok"] = False
            result["status"] = "缺少凭证，请重新登录"
            return result

        # 临期主动续期（有 refreshToken 且已进入 REFRESH_MARGIN 窗口时才发请求）。
        # 刷新失败且凭据被明确拒绝 → 直接提示重新授权，不再空打签到接口。
        if self._refresh_token() and self.needs_refresh():
            if not self.refresh() and self.token_dead():
                result["ok"] = False
                result["status"] = "登录已失效，请重新授权"
                return result

        try:
            r = self.do_checkin()
        except PlatformError as e:
            result["ok"] = False
            result["status"] = f"签到请求失败: {e}"
            return result

        result["status"] = str(r.get("status") or "未知")
        result["ok"] = bool(r.get("ok"))
        if r.get("auth_failed"):
            # 上游明确 401：标记失效，避免后续每轮空打
            self.mark_expired()

        # 额度（best-effort）
        try:
            parsed = self._parse_credits(self.query_credits_detail())
            if parsed:
                result["credits"] = parsed
        except (PlatformError, transport.CosyError):
            pass
        return result

    def query_credits_only(self) -> str:
        try:
            return self._parse_credits(self.query_credits_detail())
        except (PlatformError, transport.CosyError):
            return ""

    @staticmethod
    def _parse_credits(r: dict) -> str:
        """摘要字符串：优先汇总所有额度桶的剩余/总量。"""
        if not isinstance(r, dict):
            return ""
        from ...clients import credit_parse
        parsed = credit_parse.parse_qoder(r)
        if parsed.get("ok"):
            remaining = parsed.get("remaining") or 0
            capacity = parsed.get("capacity") or 0
            if capacity:
                return f"当前积分: {remaining:g}/{capacity:g}"
            return f"当前积分: {remaining:g}"
        for key in ("userQuota", "addOnQuota", "addonQuota"):
            bucket = r.get(key)
            if isinstance(bucket, dict) and bucket.get("remaining") is not None:
                return f"当前积分: {bucket['remaining']}"
        return ""

    def to_cred(self) -> dict:
        out = {
            "uid": self.cred.get("uid", ""),
            "name": self.cred.get("name", ""),
            "email": self.cred.get("email", ""),
            "userType": self.cred.get("userType", ""),
            "deviceToken": self.cred.get("deviceToken", ""),
            "refreshToken": self.cred.get("refreshToken", ""),
            "region": "cn",
        }
        if self.cred.get("expiresAt"):
            out["expiresAt"] = self.cred["expiresAt"]
        if self.cred.get("authMode"):
            out["authMode"] = self.cred["authMode"]
        return out

    # --- 兼容：额度解析为结构化时用的原始响应 -------------------------------
    def _fmt_ts(self, ts: float) -> str:  # pragma: no cover - 保留基类接口
        return super()._fmt_ts(ts)


def _parse_models(resp: dict) -> list[dict]:
    """解析 /model/list 响应 → 精简模型列表。

    按 assistant → developer → chat 类目顺序取第一个非空列表；仅保留
    ``enable != false`` 的模型。参考 qoder2api bridge.parseQoderModels。

    ``rate`` 来自上游 ``price_factor``（积分消耗倍率，实测 0.0～1.4；0 表示
    免费档如 Qwen3.8-Flash）。统一命名为 ``rate`` 以便 catalog 与另两个平台
    共用同一条透传路径；字段缺失时不写该键，避免把「无数据」显示成免费。
    """
    if not isinstance(resp, dict):
        return []
    for category in ("assistant", "developer", "chat"):
        raw_list = resp.get(category)
        if isinstance(raw_list, list) and raw_list:
            out = []
            for it in raw_list:
                if not isinstance(it, dict):
                    continue
                key = str(it.get("key") or "").strip()
                if not key:
                    continue
                if it.get("enable") is False:
                    continue
                ctx_win = 0
                cc = it.get("context_config")
                if isinstance(cc, dict):
                    for cfg in cc.values():
                        if isinstance(cfg, dict):
                            ctx_win = int(cfg.get("token_count") or 0)
                            if cfg.get("is_default"):
                                break
                max_in = int(it.get("max_input_tokens") or 0)
                entry = {
                    "id": key,
                    "name": str(it.get("display_name") or "").strip(),
                    "is_reasoning": bool(it.get("is_reasoning")),
                    "context_window": ctx_win or max_in,
                    "max_input_tokens": max_in,
                }
                pf = it.get("price_factor")
                if isinstance(pf, (int, float)) and pf >= 0:
                    entry["rate"] = float(pf)
                out.append(entry)
            if out:
                return out
    return []


def device_token_of(cred: dict) -> str:
    """从凭证 dict 取 device token（兼容旧字段名）。"""
    return str(cred.get("deviceToken") or cred.get("device_token") or "")


def mask_token(token: str) -> str:
    """日志/展示用：token 只显示前缀。"""
    token = token or ""
    if len(token) <= 12:
        return token
    return f"{token[:10]}…{token[-4:]}"
