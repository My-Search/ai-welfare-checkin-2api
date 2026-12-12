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

_DAY_MS = 86_400_000  # 上游 DAY_MS（magpie qoder index.mjs L2730）


def qoder_when(v) -> float | None:
    """上游 when()（magpie qoder index.mjs L2749-2756）移植：活动时刻归一。

    RFC3339 文本或秒/毫秒数字（含数字文本）→ **秒**时刻；无效给 None。
    campaigns 的 startAt/endAt 实测为毫秒数字，秒与 ISO 文本一并兼容。
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = float(v)
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            n = float(s)
        except ValueError:
            try:
                from datetime import datetime
                return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    else:
        return None
    if n <= 0:
        return None
    return n / 1000.0 if n >= 1e12 else n


def _campaign_active(c: dict, now: float) -> bool:
    """上游 checkin 的 active（magpie qoder index.mjs L3393）：
    startAt <= now < endAt；两端缺失按 -inf/+inf（不给时间戳视为活跃）。"""
    start = qoder_when(c.get("startAt"))
    end = qoder_when(c.get("endAt"))
    lo = start if start is not None else float("-inf")
    hi = end if end is not None else float("inf")
    return lo <= now < hi


def _next_open_at(campaigns: list, now: float) -> float | None:
    """下一场每日积分的开启时刻（上游 L3404-3407 语义）。

    nextOpens(c) = max(endAt, startAt + 1 天)（活动跨超过一天时取 endAt）；
    在全部活动的 startAt 与 nextOpens 里取仍大于 now 的最小值。
    """
    cands = []
    for c in campaigns:
        if not isinstance(c, dict):
            continue
        start = qoder_when(c.get("startAt"))
        end = qoder_when(c.get("endAt"))
        if start is not None and start > now:
            cands.append(start)
        if start is not None and end is not None:
            nxt = max(end, start + _DAY_MS / 1000.0)
            if nxt > now:
                cands.append(nxt)
        elif end is not None and end > now:
            cands.append(end)
    return min(cands) if cands else None


def _fmt_beijing(ts: float) -> str:
    """活动时刻文案：北京时间（与上游 UTC+8 口径一致）。"""
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(ts, tz).strftime("%m-%d %H:%M")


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
            if self._refresh_token() and self.refresh_now():
                listing = self.check_status()
            if self._is_auth_error(listing):
                return {"ok": False, "auth_failed": True,
                        "status": "登录已失效，请重新授权"}
        if listing.get("_status") not in (None, 200):
            return {"ok": False, "status": f"查询活动失败 HTTP {listing.get('_status')}"}

        campaigns = listing.get("campaigns")
        if not isinstance(campaigns, list):
            return {"ok": False, "status": "活动列表格式异常"}

        now = time.time()
        target = None
        already_claimed = False
        window_date = ""
        for c in campaigns:
            if not isinstance(c, dict):
                continue
            if c.get("actionType") != "CLAIM_BENEFIT":
                continue
            start_at = qoder_when(c.get("startAt"))
            if start_at:
                window_date = time.strftime(
                    "%Y-%m-%d", time.gmtime(start_at + 8 * 3600))
            status = str(c.get("claimStatus") or "")
            if status == "CLAIMABLE":
                target = c
                break
            # 上游 checkin（magpie qoder index.mjs L3393-3402）：只有仍在
            # 活动窗口内（startAt <= now < endAt）的 CLAIMED 才算「今日已
            # 领取」——每日积分 10:00（UTC+8）开、次日 09:59 收，10 点前
            # 不看窗口会把昨天的 CLAIMED 读成今日已领而漏签。
            if status == "CLAIMED" and _campaign_active(c, now):
                already_claimed = True

        if target is None:
            if already_claimed:
                return {"ok": True, "status": "今日已领取", "claimed": True,
                        "window_date": window_date}
            # 无可领：给出下一场开启时刻（上游 nextOpens 语义，北京时间文案）
            next_ts = _next_open_at(campaigns, now)
            hint = f"，下一场 {_fmt_beijing(next_ts)} 开启" if next_ts else ""
            out = {"ok": False, "status": f"无可用签到活动{hint}"}
            if next_ts:
                out["next_open_at"] = next_ts
            return out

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

        **双读兼容**（对齐上游 fetchUsage，magpie qoder index.mjs L2479-2500）：
        先试新端点 ``GET /sash/api/v2/me/usage``（Bearer + Cosy-ClientType: 10 +
        UA "Qoder"，信封 {displayMode, qoderUsage}），404/形态不符回落旧端点
        ``/api/v2/quota/usage``（上游已迁移端点，旧部署/灰度期两形态并存）。

        鉴权类失败（401/403）返回带 ``_status`` 的 dict（与其它平台一致，
        交由 quota_service._is_auth_error 判定为「登录已失效」）；其余网络/
        解析错误抛 PlatformError。
        """
        device_token = self._device_token()
        usage_headers = {"Cosy-ClientType": region.QUOTA_USAGE_CLIENT_TYPE,
                         "User-Agent": region.QUOTA_USAGE_UA}
        quota = None
        try:
            quota = transport.bearer_get(region.QUOTA_URL_V2, device_token,
                                         timeout=30, extra=usage_headers)
            if not _is_usage_envelope(quota):
                quota = None  # 形态不符（网关兜底页/未迁移）：回落旧端点
        except transport.CosyError:
            quota = None  # 404/401/网络形态异常都回落旧端点再判
        if quota is None:
            try:
                quota = transport.bearer_get(region.QUOTA_URL, device_token,
                                             timeout=30)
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
        # 注册进反代条目缓存：prepare_body 现造 model_config 的数据源
        try:
            from . import proxy as _proxy
            _proxy.register_models(models)
        except Exception:
            pass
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
            if not self.refresh_now() and self.token_dead():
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

    另保留反代现造 model_config / parameters 所需的条目数据（对齐 magpie
    qoder 的 modelInfo，index.mjs L924-958）：

    - ``format`` / ``is_vl`` / ``outer_provider`` / ``source``：model_config
      原样要带的字段（缺省 format=openai、source=system）；
    - ``thinks`` / ``always_thinks`` / ``efforts`` / ``default_effort``：
      thinking_config（enabled.efforts）或 reasoning_efforts 数组，缺失时
      thinks=is_reasoning、always_thinks=False（上游 modelInfo 同口径）；
    - ``windows`` / ``default_window``：context_config 各 token_count（升序）
      与 is_default 的那个，供 windowFor 按请求体积挑窗口。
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
                windows, default_window = _parse_windows(it)
                max_in = int(it.get("max_input_tokens") or 0)
                entry = {
                    "id": key,
                    "name": str(it.get("display_name") or "").strip(),
                    "is_reasoning": bool(it.get("is_reasoning")),
                    "context_window": (default_window or (windows[-1] if windows else 0))
                                      or max_in,
                    "max_input_tokens": max_in,
                }
                if windows:
                    entry["windows"] = windows
                if default_window:
                    entry["default_window"] = default_window
                fmt = str(it.get("format") or "").strip()
                if fmt:
                    entry["format"] = fmt
                if it.get("is_vl") is not None:
                    entry["is_vl"] = bool(it.get("is_vl"))
                outer = str(it.get("outer_provider") or "").strip()
                if outer:
                    entry["outer_provider"] = outer
                source = str(it.get("source") or "").strip()
                if source:
                    entry["source"] = source
                _apply_thinking(entry, it)
                pf = it.get("price_factor")
                if isinstance(pf, (int, float)) and pf >= 0:
                    entry["rate"] = float(pf)
                out.append(entry)
            if out:
                return out
    return []


def _parse_windows(it: dict) -> tuple[list, int]:
    """上游 windowsOf（magpie qoder index.mjs L905-922）移植：
    context_config 的 token_count 列表（升序）与 is_default 的那个。"""
    windows, default_window = [], 0
    cc = it.get("context_config") or it.get("contextConfig")
    if isinstance(cc, dict):
        for cfg in cc.values():
            if not isinstance(cfg, dict):
                continue
            try:
                t = int(cfg.get("token_count") or 0)
            except (TypeError, ValueError):
                t = 0
            if t <= 0:
                continue
            if t not in windows:
                windows.append(t)
            if cfg.get("is_default") in (True, 1, "1"):
                default_window = t
    windows.sort()
    return windows, default_window


def _apply_thinking(entry: dict, it: dict) -> None:
    """上游 modelInfo（magpie qoder index.mjs L924-958）移植：条目的思考档位。

    thinking_config.enabled.efforts 是 {档位名: {is_default: …}}；旧清单可能
    只给 reasoning_efforts 数组。都没有时 thinks=is_reasoning、无档位清单。
    """
    entry["thinks"] = bool(it.get("is_reasoning"))
    entry["always_thinks"] = False
    tc = it.get("thinking_config")
    if not isinstance(tc, dict):
        if isinstance(it.get("reasoning_efforts"), list):
            entry["efforts"] = [str(e) for e in it["reasoning_efforts"] if e]
        return
    entry["thinks"] = tc.get("enabled") is not None
    entry["always_thinks"] = entry["thinks"] and tc.get("disabled") is None
    if not entry["thinks"]:
        return
    efforts, default_effort = [], ""
    enabled = tc.get("enabled")
    if isinstance(enabled, dict):
        for name, cfg in (enabled.get("efforts") or {}).items():
            efforts.append(str(name))
            if isinstance(cfg, dict) and cfg.get("is_default"):
                default_effort = str(name)
    rank = {n: i for i, n in enumerate(
        ("minimal", "low", "medium", "high", "xhigh", "max"))}
    efforts.sort(key=lambda s: (rank.get(s, len(rank)), s))
    entry["efforts"] = efforts
    if default_effort:
        entry["default_effort"] = default_effort


def _is_usage_envelope(payload) -> bool:
    """新额度端点（sash v2 usage）的信封形态判定。

    上游 fetchUsage（magpie qoder index.mjs L2496-2498）：``displayMode`` 须为
    "qoder"/"enterprise"，qoder 模式必须带 ``qoderUsage``。形态不符（如网关
    兜底页、未开通该端点的 404 页）返回 False，由调用方回落旧端点。
    """
    if not isinstance(payload, dict):
        return False
    mode = payload.get("displayMode")
    if mode in ("qoder", "enterprise"):
        return mode == "enterprise" or "qoderUsage" in payload
    return False


def device_token_of(cred: dict) -> str:
    """从凭证 dict 取 device token（兼容旧字段名）。"""
    return str(cred.get("deviceToken") or cred.get("device_token") or "")


def mask_token(token: str) -> str:
    """日志/展示用：token 只显示前缀。"""
    token = token or ""
    if len(token) <= 12:
        return token
    return f"{token[:10]}…{token[-4:]}"
