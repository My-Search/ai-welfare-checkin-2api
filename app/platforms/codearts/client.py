"""CodeArts（华为云码道）客户端：刷新 / 每日领取 / 积分统计 / 模型清单。

所有 snap-access / opengw 请求都走 :func:`signed_request`——临时三元组的
SDK-HMAC-SHA256 签名，且 **只签 :data:`~.constants.SIGNED_HOSTS` 两个主机**
（发往别处的请求在凭证发出前就拒绝；签名请求不跟随重定向）。

- **刷新**：refresh_token 一次性（轮换语义）；``ensure_token`` 的互斥由
  BaseClient 按 account_id 提供。被 STS 永久拒绝才 ``mark_refresh_rejected``。
- **每日领取**（= 签到）：IDE「限时福利 → 每日领取」三步——
  ``GET /v1/ops/delivery`` 找 ``USER_LOGIN`` 活动 → ``POST /v1/ops/claim``
  → claim 返回 benefit.id 时 ``POST /v1/ops/confirm``（不确认积分一直挂起）。
- **额度**：``snap-manager/v1/statistics/plugin`` 的分桶（总/基础/按需/赠送），
  只有「总积分」决定账号可用性（分桶只是明细）；另有每日免费 token 池。
- **模型**：gateway/config（免费，需当日已领权益）+ builtin + 主智能体
  （agent detail，带消耗系数）合并。
"""
import json
import threading

from ..base import (BaseClient, PlatformError, http_request,
                    forget_rotation, recall_rotation, remember_rotation)
from . import constants as C
from . import oauth as oauth_mod

TIMEOUT = C.TIMEOUT


def _num(value) -> float:
    return C.to_num(value)


def first_of(*values):
    """第一个非空值（None/空串跳过）。"""
    for value in values:
        if value is not None and str(value).strip() and value != []:
            return value
    return None


class CodeArtsClient(BaseClient):
    platform = "codearts"
    display_name = "CodeArts（华为云码道）"

    #: STS 临时凭证默认 1 小时；刷新提前量由 expiresAt 决定，全局 24h 窗口
    #: 会把 1h 寿命判成「签发即临期」——按平台收窄（magpie 同款）。取 30 分钟：
    #: 保活巡检间隔也是 10 分钟，10 分钟窗口与巡检周期临界竞态（可能恰好在
    #: 两轮之间过期），30 分钟覆盖 3 轮巡检，续期对使用完全无感。
    refresh_margin = 30 * 60

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self._session_lock = threading.Lock()
        self._session_ids: dict | None = None
        # claim 已回 benefit.id 但 confirm 失败：当日补确认（内存级即可，
        # 签到调度器每账号每天最多跑一次）
        self._unconfirmed: dict | None = None

    # ── 会话头（账号恒定，跨刷新保留）───────────────────────────────────────
    def _session_pair(self) -> dict:
        with self._session_lock:
            if self._session_ids is None:
                seed = first_of(self.cred.get("session_id"),
                                self.cred.get("user_id"),
                                self.cred.get("access_key_id")) or "codearts"
                digest = C.sha256_hex(f"codearts-session:{seed}".encode())
                self._session_ids = {"session_id": digest[:32],
                                     "chat_id": digest[32:64]}
            return self._session_ids

    @property
    def token(self) -> str:
        return str(self.cred.get("access_key_id") or "")

    def primary_token(self) -> str:
        return self.token

    # ── token 刷新 ──────────────────────────────────────────────────────────
    def _rotation_key(self, cred: dict) -> str:
        """「花掉的刷新材料」的缓存键（refreshToken + code_verifier）。"""
        raw = f"{cred.get('refreshToken') or ''}|{cred.get('code_verifier') or ''}"
        return "codearts\n" + raw

    def _adopt(self, nxt: dict) -> None:
        keep = {k: v for k, v in self.cred.items() if k.startswith("_")}
        self.cred.clear()
        self.cred.update(nxt)
        self.cred.update(keep)
        self._session_ids = None
        self.cred["_refresh_rejected"] = False

    def refresh(self) -> bool:
        """刷新 STS 凭证。

        CodeArts 的 refresh_token 同样**一次性**：换成功但没落库（库文件被占用、
        写盘失败），下一次就会拿已经用过的 token 再换 → ``STS5.1806 the refresh
        token has been used`` → 账号被登出。因此先用进程内「继任者」缓存接班，
        再决定是否真的去花这个 token。
        """
        key = self._rotation_key(self.cred)
        cached = recall_rotation(key)
        if cached is not None:
            self._adopt(cached)
            return True
        try:
            nxt = oauth_mod.refresh_credential(self.cred)
        except PlatformError as e:
            if C.is_dead_refresh_token(str(e)) or "请重新登录" in str(e):
                forget_rotation(key)
                self.mark_refresh_rejected(True)
            return False
        remember_rotation(key, nxt)
        self._adopt(nxt)
        return True

    # ── 签名请求 ────────────────────────────────────────────────────────────
    def _sign(self, method: str, url: str, body: bytes,
              extra: dict | None = None) -> dict:
        if not C.is_signed_host_url(url):
            raise PlatformError(
                f"拒绝为 {url.split('/')[2] if '://' in url else url} 签名："
                "只有 CodeArts 自己的主机可以使用账号凭证")
        return C.sign_huawei(self.cred.get("access_key_id") or "",
                             self.cred.get("secret_access_key") or "",
                             self.cred.get("security_token") or "",
                             method, url, body, extra)

    def _headers(self, method: str, url: str, body: bytes,
                 extra_signed: dict | None = None) -> dict:
        headers = self._sign(method, url, body, extra_signed)
        pair = self._session_pair()
        headers.update({
            "Session-Id": pair["session_id"],
            "Chat-Id": pair["chat_id"],
            C.SESSION_HEADER: pair["session_id"],
            "user-session-id": pair["session_id"],
            "x-ot-parent-session-id": "",
            "x-ot-trace-id": C.random_hex(16),
            "x-ot-span-id": C.random_hex(8),
            "x-snap-traceid": C.random_hex(16),
            "lang": "en",
        })
        return headers

    def signed_request(self, method: str, url: str, payload=None,
                       extra_signed: dict | None = None,
                       extra_headers: dict | None = None) -> dict:
        """签名请求，返回解析后的 JSON（HTTP 错误带 _status）。"""
        body = b"" if payload is None else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers = self._headers(method, url, body, extra_signed)
        headers.update(extra_headers or {})
        return http_request(method, url, headers,
                            body=body if body else None, timeout=TIMEOUT)

    def snap_request(self, method: str, url: str, payload=None) -> dict:
        """IDE ActivityWelfarePane 同款：``{code, message, data}``，非 0 即拒。

        返回 ``{"ok": True, "data": …}`` / ``{"ok": False, "message": …}``，
        永不抛异常（签到链的降级判定依赖它）。
        """
        try:
            resp = self.signed_request(method, url, payload,
                                       extra_headers=dict(C.SNAP_EXTRA_HEADERS))
        except PlatformError as e:
            return {"ok": False, "message": str(e)}
        status = resp.get("_status")
        if status and status >= 400:
            return {"ok": False, "message": f"HTTP {status}: {str(resp)[:200]}"}
        code = resp.get("code")
        if code is not None and code != 0:
            return {"ok": False, "message": str(
                first_of(resp.get("message"), resp.get("msg"), f"code {code}"))}
        return {"ok": True, "data": resp.get("data", resp)}

    # ── 每日领取（签到）─────────────────────────────────────────────────────
    def _daily_campaign(self) -> dict:
        listed = self.snap_request("GET", C.OPS_DELIVERY_URL)
        if not listed["ok"]:
            return {"error": f"活动列表读取失败：{listed['message']}"}
        data = listed["data"] if isinstance(listed["data"], dict) else {}
        items = data.get("items")
        if not isinstance(items, list):
            return {"error": "活动列表缺少 items"}
        item = next((it for it in items if isinstance(it, dict)
                     and it.get("type") == C.DAILY_CHECKIN_TYPE), None)
        return {"item": item}

    @staticmethod
    def _claimed_today(item: dict | None) -> bool:
        return bool(item) and not item.get("claimable") \
            and item.get("status") in C.CLAIMED_STATUSES

    def _confirm(self, campaign_id) -> dict:
        return self.snap_request("POST", C.OPS_CONFIRM_URL,
                                 {"campaignId": campaign_id})

    def run_checkin(self) -> dict:
        result = {"platform": "codearts", "uid": str(self.cred.get("uid") or "")}
        if not self.ensure_token():
            result.update(ok=False, status="登录已失效，请重新授权")
            return result

        first = self._daily_campaign()
        if first.get("error"):
            result.update(ok=False, status=first["error"])
            return result
        item = first.get("item")
        if not item:
            result.update(ok=True, status="当前没有每日领取活动")
            return result
        credit = _num(item.get("benefitAmount"))
        campaign_id = item.get("campaignId")
        has_campaign = campaign_id is not None and campaign_id != ""

        # 上次 claim 成功但 confirm 失败：本次先补确认
        left = self._unconfirmed
        if left and str(left.get("campaignId")) == str(campaign_id) \
                and not item.get("claimable") and item.get("status") == "CLAIMED" \
                and has_campaign:
            confirmed = self._confirm(campaign_id)
            if confirmed["ok"]:
                return self._claimed_result(result, left.get("benefit"), credit)
            again = self._daily_campaign()
            again_item = again.get("item") or {}
            if self._claimed_today(again_item) and again_item.get("status") != "CLAIMED":
                result.update(ok=True, status="今天已领取")
                return result
            result.update(ok=False, status=f"领取确认失败：{confirmed['message']}")
            return result

        if self._claimed_today(item):
            result.update(ok=True, status="今天已领取")
            return result
        if not item.get("claimable"):
            result.update(ok=False,
                          status=f"当前不可领取（status={item.get('status')}）")
            return result
        if not has_campaign:
            result.update(ok=False, status="活动缺少 campaignId")
            return result

        claimed = self.snap_request("POST", C.OPS_CLAIM_URL,
                                    {"campaignId": campaign_id,
                                     "channel": "IDE"})
        if not claimed["ok"]:
            # 别处（IDE/另一进程）刚领过：再看一眼活动列表
            again = self._daily_campaign()
            if self._claimed_today(again.get("item")):
                result.update(ok=True, status="今天已领取")
            else:
                result.update(ok=False, status=f"领取失败：{claimed['message']}")
            return result
        benefit = claimed.get("data") if isinstance(claimed.get("data"), dict) else None
        if benefit is not None and benefit.get("id") is not None:
            confirmed = self._confirm(campaign_id)
            if not confirmed["ok"]:
                self._unconfirmed = {"campaignId": campaign_id, "benefit": benefit}
                result.update(ok=False, status=f"领取确认失败：{confirmed['message']}"
                                               "（下次签到自动补确认）")
                return result
        return self._claimed_result(result, benefit, credit)

    def _claimed_result(self, result: dict, benefit: dict | None,
                        fallback_credit: float) -> dict:
        got = _num((benefit or {}).get("benefitAmount")) or fallback_credit
        if got > 0:
            result.update(ok=True, status=f"+{C.format_credit(got)} 积分",
                          credits=f"当前积分: {C.format_credit(got)}（本次领取）")
        else:
            result.update(ok=True, status="已领取")
        return result

    # ── 额度（分桶统计 + 每日免费池）────────────────────────────────────────
    _METRIC_LABELS = {
        "usageTotalPackageCredit": "总积分",
        "usageBasicPackageCredit": "基础积分包",
        "usageOnDemandPackageCredit": "按需积分包",
        "usageBonusPackageCredit": "赠送积分包",
    }
    TOTAL_METRIC = "usageTotalPackageCredit"

    def query_credits_detail(self) -> dict:
        """credit_parse.parse_codearts 的输入：分桶统计 + 免费池（附 _benefit）。"""
        stats = self.signed_request("GET", C.SNAP_STATISTICS_URL,
                                    extra_headers=dict(C.SNAP_EXTRA_HEADERS))
        if stats.get("_status") in (401, 403) or stats.get("code") in (401, 403):
            raise PlatformError("登录已失效，请重新授权")
        # 每日免费池 best effort：领取过权益才查，失败不打断
        try:
            benefit = self.signed_request("GET", C.BENEFIT_BALANCE_URL)
            if benefit.get("_status") in (200, None):
                stats["_benefit"] = benefit
        except PlatformError:
            pass
        return stats

    def query_credits_only(self) -> str:
        try:
            detail = self.query_credits_detail()
        except PlatformError:
            return ""
        data = detail.get("data") if isinstance(detail.get("data"), dict) else {}
        metrics = data.get("metrics")
        if not isinstance(metrics, list):
            return ""
        for item in metrics:
            if isinstance(item, dict) \
                    and item.get("name") == self.TOTAL_METRIC:
                remain = _num(item.get("package_credit_remain"))
                return f"当前积分: {C.format_credit(remain)}"
        return ""

    def probe(self) -> dict:
        """保存前测活：STS/DPoP 签名请求打一次统计接口。"""
        missing = [k for k in ("access_key_id", "secret_access_key",
                               "security_token") if not self.cred.get(k)]
        if missing:
            raise PlatformError(f"凭证缺少 {', '.join(missing)}")
        self.query_credits_detail()
        return self.to_cred()

    # ── 福利（免费额度）权益 ────────────────────────────────────────────────
    def claim_benefit(self) -> dict:
        """领取当日免费权益：``POST /api/v1/benefit/claim``，空 JSON 体。

        magpie claimBenefit（index.mjs L2216-2228）同款：成功判据
        ``error_code == "0000"``（:data:`~.constants.BENEFIT_OK`）；永不抛，
        ``network: True`` 表示请求没到上游（调用方保留上次结论，不计入
        失败重试窗口）。
        """
        try:
            resp = self.signed_request("POST", C.BENEFIT_CLAIM_URL, payload={})
        except PlatformError as e:
            return {"ok": False, "network": True, "code": "", "message": str(e)}
        status = resp.get("_status")
        if status and status >= 400:
            return {"ok": False, "network": False, "code": f"HTTP {status}",
                    "message": str(first_of(resp.get("error_msg"),
                                            resp.get("message")) or f"HTTP {status}")}
        code = str(resp.get("error_code") or "").strip() or f"HTTP {status or 200}"
        return {"ok": code == C.BENEFIT_OK, "network": False, "code": code,
                "message": str(first_of(resp.get("error_msg"),
                                        resp.get("message")) or "")}

    def ensure_benefit_claimed(self) -> bool:
        """确保当日免费权益已领取（magpie ensureBenefitClaimed，index.mjs
        L2239-2252 同口径）：每天一次；被拒一小时后才重试；网络不通保留
        上一次结论。并发触发用模块级锁去重（上游 sharing promise 等价）。"""
        seed = C.benefit_seed(self.cred)
        if not C.claim_due(seed):
            rec = C.claim_record(seed)
            return bool(rec and rec.get("ok"))
        with C.claim_lock():
            # 拿到锁后复查：别的线程可能已把领取结论写进台账
            if not C.claim_due(seed):
                rec = C.claim_record(seed)
                return bool(rec and rec.get("ok"))
            result = self.claim_benefit()
            if result.get("network"):
                rec = C.claim_record(seed)
                return bool(rec and rec.get("ok"))
            C.note_claim(seed, bool(result.get("ok")))
            return bool(result.get("ok"))

    # ── 模型清单 ────────────────────────────────────────────────────────────
    def _agent_models(self) -> list[dict] | None:
        """主智能体的模型（带消耗系数）。详见 magpie fetchAgentModels。"""
        try:
            listed = self.signed_request("GET", C.AGENT_LIST_URL,
                                         extra_headers=dict(C.AGENT_CENTER_HEADERS))
            root = listed.get("data") if isinstance(listed.get("data"), dict) else listed
            agents = root.get("agents") if isinstance(root.get("agents"), list) \
                else (root.get("data") or {}).get("agents")
            ranked: list[str] = []
            if isinstance(agents, list):
                def rank(a: dict) -> int:
                    oid = str(first_of(a.get("original_id")) or a.get("agent_id") or "")
                    return C.MAIN_AGENT_ORIGINAL_IDS.index(oid) \
                        if oid in C.MAIN_AGENT_ORIGINAL_IDS else len(C.MAIN_AGENT_ORIGINAL_IDS)
                ranked = [a["agent_id"] for a in sorted(
                    (a for a in agents if isinstance(a, dict) and a.get("agent_id")),
                    key=rank)]
            candidates: list[str] = []
            for agent_id in ranked + [C.MAIN_AGENT_FALLBACK_ID]:
                if agent_id not in candidates:
                    candidates.append(agent_id)
            for agent_id in candidates[:C.AGENT_DETAIL_TRIES]:
                detail = self.signed_request(
                    "GET", C.AGENT_DETAIL_URL(agent_id),
                    extra_headers=dict(C.AGENT_CENTER_HEADERS))
                root = detail.get("data") if isinstance(detail.get("data"), dict) else detail
                gpts = root.get("gpts") if isinstance(root.get("gpts"), dict) \
                    else (root.get("data") or {}).get("gpts")
                models = gpts.get("models") if isinstance(gpts, dict) else None
                if isinstance(models, list) and models:
                    return [m for m in (self._parse_agent_model(m) for m in models) if m]
        except PlatformError:
            return None
        return None

    @staticmethod
    def _parse_agent_model(model: dict) -> dict | None:
        params = model.get("model_parameters") if isinstance(
            model.get("model_parameters"), dict) else {}
        mid = first_of(params.get("model_id"), model.get("model_id"))
        if not mid:
            return None
        output = _num(params.get("max_tokens"))
        return {
            "id": str(mid),
            "name": str(first_of(model.get("display_name"), model.get("model_name")) or ""),
            "rate": C.credit_rate_of(first_of(model.get("credit"), params.get("credit"))),
            "reasoning": "thinking_type" in params,
            "context": _num(params.get("context_window")),
            "output": min(output, C.MAX_OUTPUT_TOKENS) if output > 0 else 0,
            "own": model.get("model_type") in ("third", "custom")
                   or model.get("is_custom_model") is True,
            "hidden": model.get("display_enabled") is False
                      or params.get("display_enabled") is False,
        }

    def _gateway_model_rows(self) -> list[dict] | None:
        """opengw gateway/config 的免费模型行（``result.models``）。

        读取失败 / 形状不对返回 None（与 magpie signedGet→extractArray 的
        undefined 语义一致：**不动**账号已知的免费集合）；读到空列表返回
        空表（账号没有免费活动，同样是"读过"的结论）。
        """
        try:
            resp = self.signed_request("GET", C.OPENGW_GATEWAY_CONFIG_URL)
        except PlatformError:
            return None
        if resp.get("_status") and resp.get("_status") >= 400:
            return None
        result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        rows = result.get("models")
        return rows if isinstance(rows, list) else None

    def fetch_models(self) -> list[dict]:
        """实时模型清单：gateway/config 免费模型 + builtin + 主智能体。

        magpie fetchRemoteModels（index.mjs L2331-2392）同序同语义：

        - 免费模型（gateway/config）排最前，**当日权益领取后才列出**（领取
          失败整段跳过；否则这些 id 会按 builtin 同名条目转发，必吃
          ``benefit not found``）；清单读取成功即回填账号状态（含空表）；
        - builtin 居中；主智能体清单补倍率/补漏；
        - 任何一段失败只少列那一节，不致整链失败（上游同款）。
        """
        found: list[dict] = []
        seen: set[str] = set()
        seed = C.benefit_seed(self.cred)

        # ① opengw gateway/config：免费模型（领取后才列；上游 claimed 判定）
        benefit_ids: list[str] = []
        gateway_rows = self._gateway_model_rows()
        if gateway_rows is not None:
            if gateway_rows and self.ensure_benefit_claimed():
                for entry in gateway_rows:
                    parsed = self._parse_model_entry(entry, seen)
                    if parsed:
                        parsed["benefit"] = True    # 免费池标记（上游 mi.benefit）
                        benefit_ids.append(parsed["id"])
                        found.append(parsed)
            # 读到即回填（未领取 → 空表）：没有免费权益的账号之后一律不带
            # benefit 头（上游 state.benefit = new Set(benefitIds) 同款）
            C.remember_benefit_models(seed, benefit_ids)

        # ② builtin（顺带收集普通模型 id，供 benefit 头的判据使用）
        regular_ids: list[str] = []
        builtin_read = False
        try:
            builtin = self.signed_request(
                "GET", C.SNAP_MODEL_BUILTIN_URL,
                extra_headers={"Content-Type": "application/json",
                               **C.SNAP_EXTRA_HEADERS})
            items = builtin.get("builtinModels") if isinstance(
                builtin.get("builtinModels"), list) else []
            for entry in items:
                if isinstance(entry, dict) and isinstance(entry.get("model_id"), str):
                    regular_ids.append(entry["model_id"])
                parsed = self._parse_model_entry(entry, seen)
                if parsed:
                    found.append(parsed)
            builtin_read = True
        except PlatformError:
            pass

        # ③ 主智能体清单：倍率/参数补充，独有模型追加（agent 独有 id 也记入
        # regular；与 builtin/gateway 重复的不重复记，上游 fetchRemoteModels
        # 只在 else-if 追加分支里 push regularIds）
        agent = self._agent_models()
        for a in agent or []:
            hit = next((m for m in found if m["id"] == a["id"]), None)
            if hit:
                if a["rate"] > 0 and not hit.get("benefit"):
                    hit["rate"] = f"x{a['rate']:g}"
                if a["reasoning"]:
                    hit["reasoning"] = True
                if a["context"] > 0:
                    hit["max_input_tokens"] = int(a["context"])
                if a["output"] > 0:
                    hit["max_output_tokens"] = int(a["output"])
            elif not a["own"] and not a["hidden"] \
                    and "-vl" not in C.normalize_model_id(a["id"]).lower():
                item = {"id": a["id"], "name": a["name"] or C.prettify(a["id"]),
                        "rate": f"x{a['rate']:g}" if a["rate"] > 0 else ""}
                if a["context"] > 0:
                    item["max_input_tokens"] = int(a["context"])
                found.append(item)
                regular_ids.append(a["id"])
        if builtin_read:
            C.remember_regular_models(seed, regular_ids)
        if not found:
            raise PlatformError("模型接口返回空列表")
        return found

    @staticmethod
    def _parse_model_entry(entry: dict, seen: set) -> dict | None:
        """gateway/builtin 条目 → 模型行（id 照发；隐藏 -vl 视觉模型）。

        id 是官方发布的原样 id，**不剥日期**（带日期 id 与裸 id 是两个模型、
        计费相反，magpie parseModelInfo 同款）；按精确 id 去重。
        """
        if not isinstance(entry, dict):
            return None
        mid = entry.get("model_id")
        if not isinstance(mid, str) or not mid or mid in seen:
            return None
        if "-vl" in C.normalize_model_id(mid).lower():
            return None
        seen.add(mid)
        name = entry.get("model_name")
        item = {"id": mid,
                "name": name.strip() if isinstance(name, str) and name.strip()
                else C.prettify(mid)}
        ctx = C.to_num(first_of(entry.get("context_window"), 0))
        if ctx > 0:
            item["max_input_tokens"] = int(ctx)
        output = C.to_num(first_of(entry.get("max_tokens"), 0))
        if output > 0:
            item["max_output_tokens"] = int(min(output, C.MAX_OUTPUT_TOKENS))
        rate = C.credit_rate_of(entry.get("credit"))
        if rate > 0:
            item["rate"] = f"x{rate:g}"
        return item

    def to_cred(self) -> dict:
        """入库凭证：STS 三元组 + 刷新链材料 + 身份/会话（后两者原样保留）。"""
        out = {}
        for key in ("access_key_id", "secret_access_key", "security_token",
                    "refreshToken", "code_verifier", "dpop_private_jwk",
                    "expiresAt", "expires_at_iso", "session_id",
                    "domain_id", "user_id", "user_name", "user_phone", "uid"):
            if self.cred.get(key) is not None:
                out[key] = self.cred[key]
        return out
