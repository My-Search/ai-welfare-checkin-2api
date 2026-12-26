"""ZCode 平台客户端：接入本服务的签到/续期/额度框架。

与其它平台的差异（都源于 ZCode 的协议形态）：

- **没有「签到」概念**：ZCode 的日常福利是上游投放在 ``billing/preview`` 里的
  活动套餐，领取需阿里云无痕验证码（人类交互）。因此本客户端把
  ``run_checkin`` 实现为「检查并报告可领套餐」——真正的领取走
  ``/api/zcode/claim``（前端弹验证码）。
- **Plan 凭证不可续期**：``zcodejwttoken`` 只能由 OAuth 登录下发，无 refresh
  grant，也没有能换出同型 token 的端点（``api/auth/z/login`` 换出的是另一种
  业务 token，仅供兑换 API Key）。故 ``needs_refresh`` 恒 False、``refresh``
  直接报告需重新授权；过期由调用侧 401 暴露（reactive）。**这是与其它平台
  最大的模型差异**，详见两个方法的注释。
- **额度有两条通道**：JWT 走 Plan 通道（``billing/*``），另有 API Key 回退
  通道（``api.z.ai/api/anthropic``，免验证码）。登录时会顺带兑换 API Key。
"""

import time

from ... import config
from ..base import BaseClient
from .protocol import billing, captcha, constants, fingerprint, oauth


class ZCodeClient(BaseClient):
    platform = "zcode"
    display_name = "ZCode"

    # 凭证字段 -------------------------------------------------------------
    @property
    def jwt(self) -> str:
        return str(self.cred.get("zcodejwttoken") or "").strip()

    @property
    def access_token(self) -> str:
        return str(self.cred.get("accessToken") or "").strip()

    @property
    def api_key(self) -> str:
        return str(self.cred.get("apiKey") or "").strip()

    def primary_token(self) -> str:
        """反代/鉴权主 token：优先 Plan 凭证（``zcodejwttoken``）。

        Plan 凭证缺失（未登录 / 已失效被清）时回退 API Key——反代据此走
        API Key 通道（免验证码、不吃 Plan 额度），账号仍可用，不会因 Plan
        凭证失效而整个不可调度。
        """
        return self.jwt or self.api_key

    def profile(self):
        """本账号的设备档案（由 uid 派生，无 uid 时退回账号凭证指纹）。"""
        seed = str(self.cred.get("uid") or "").strip()
        if not seed:
            seed = self.jwt[-32:] or self.access_token[-32:]
        return fingerprint.profile_for(seed)

    def jwt_expires_at(self) -> float:
        """业务 JWT 的过期时间（Unix 秒）；无法解析返回 0。"""
        exp = oauth.jwt_expiry(self.jwt)
        if exp:
            return exp
        return float(self.cred.get("expiresAt") or 0)

    # BaseClient 接口 ------------------------------------------------------
    @property
    def expires_at(self) -> float:
        """临期判定的基准：业务 JWT 的 exp（主凭证）。"""
        return self.jwt_expires_at()

    def needs_refresh(self) -> bool:
        """恒为 False：ZCode 的 Plan 凭证没有可用的主动续期途径。

        两个参考项目一致实证 ``zcodejwttoken`` 只能由 OAuth 登录下发，无 refresh
        grant，也没有能换出同型 token 的端点（``api/auth/z/login`` 换出的是另一种
        业务 token，仅供兑换 API Key）。因此本平台**不做主动续期**，与其它平台
        「临期用 refreshToken 换新」的模型不同：

        - 实测 z.ai 的业务 JWT 甚至不带 ``exp``（只有 ``iat``/``sub``/
          ``token_version``），本地无从判定临期；
        - 真实有效期由服务端掌握，过期会在下一次 billing/对话调用以 401 暴露，
          由 reactive 路径（``query_credits_detail`` / ``run_checkin`` 见 401 即
          ``_refresh_rejected``）标记「登录已失效，请重新授权」。

        返回 False 使保活巡检**跳过** ZCode 账号（无凭据可换，空转无意义）。
        """
        return False

    def refresh(self) -> bool:
        """ZCode 的 Plan 凭证（``zcodejwttoken``）**无法免交互续期**。

        两个参考项目一致实证：JWT 只能由 OAuth 登录流程下发，没有 refresh
        grant、也没有能换出同型 token 的端点（``api/auth/z/login`` 换出的是
        另一种业务 token，用于兑换 API Key，不能当 Plan 凭证）。故这里不做
        任何「换 token」动作，只如实报告需要重新授权。

        返回 False 且置 ``_refresh_rejected``：保活巡检据此把账号标记为
        「登录已失效，请重新授权」，与其它平台的 refreshToken 被拒同语义。
        """
        self.cred["_refresh_rejected"] = True
        return False

    def token_dead(self) -> bool:
        """JWT 已过期且续期被明确拒绝。"""
        return bool(self.cred.get("_refresh_rejected")) and self.expires_at <= time.time()

    def run_checkin(self) -> dict:
        """「签到」= **发现并领取**活动套餐（ZCode 没有签到接口，福利以活动形式投放）。

        流程：``marketing/touch`` banner feed（v3.17 官方发现源）拉可领计划
        → 逐个 ``billing/claim``（需验证码）→ 汇报入账。feed 故障时回退
        ``billing/preview``（旧链路，见 billing.discover_plans）。

        **自动过码**：领取必须带阿里云无痕验证参数。求解器就绪
        （``captcha.available()``）时本方法直接求解并完成领取；不可用时降级为
        **只发现不领取**，报告可领计划并提示到账号页过码领取——不因缺少可选依赖
        让平台功能不可用。

        与其它平台的语义差异：这里可能发起**写请求**（领取），而其它平台是
        「每日签到」。成功/失败的套餐逐条落进 ``status``，便于日志与前端展示。
        """
        if not self.jwt:
            return {"ok": False, "status": "缺少业务 JWT，请重新授权", "credits": ""}
        profile = self.profile()
        try:
            plans = billing.discover_plans(self.jwt, profile)
        except billing.ZCodeBillingError as e:
            if e.code == 429:
                # 上游限流：本轮跳过（惩罚窗口小时级，原地重试只会加深），
                # 下一轮签到自动再试；不判失效（429 与凭证无关）
                return {"ok": False, "status": "上游限流（429），本轮跳过，稍后自动重试",
                        "credits": ""}
            if e.expired:
                self.cred["_refresh_rejected"] = True
                self._persist()
                return {"ok": False, "status": "登录已失效，请重新授权", "credits": ""}
            return {"ok": False, "status": f"检查失败: {e.message}", "credits": ""}
        except Exception as e:  # 防御：任何异常都不应打断签到循环
            return {"ok": False, "status": f"检查异常: {e}", "credits": ""}

        if not plans:
            # 上游 inactive 带 until 半小时后重问（index.mjs:978 recheck()，
            # RECHECK_MS = 30 分钟）：ZCode 按自己节奏往 feed 投放（周末套餐
            # 19:00 才开场），当天三档 cron 过后投放的套餐等不到下一档。
            # ``recheck`` 标记由 scheduler 的当日复读机制消费。
            return {"ok": True, "status": "当前无可领活动套餐", "credits": "",
                    "recheck": True}

        names = "、".join(p["name"] or p["plan_id"] for p in plans)
        if not config.ZCODE_AUTO_CLAIM:
            return {"ok": True,
                    "status": f"发现 {len(plans)} 个可领套餐：{names}"
                              f"（自动领取已关闭，请到账号页领取）",
                    "credits": ""}
        # 上游 0.1.61（magpie claimNeedsCaptcha，三态）：ZCode 的领取安全校验
        # 由 client/configs 的 configs.captcha 决定——
        #   True：校验开着，只有官方 App 能隐式过验；外部求解器两区都过不了
        #         （11-03/11-07 多账号实证：每天问、天天 3007）。主动跳过领取，
        #         报文案指引到 App/账号页领取，不空耗验证码与 3007。
        #   None：配置读不到/看不懂 —— 与上游同款「本轮不领取」，下轮 cron
        #         自然重问（上游把整轮标为「校验读不到」failed）。
        #   False：configs.captcha 缺失 = 无校验，官方读到 null 就不带验签头
        #         直发（skip_captcha 路径，无需过码能力）。
        guarded = billing.claim_guard_state()
        if guarded is None:
            return {"ok": False,
                    "status": f"发现 {len(plans)} 个可领套餐：{names}"
                              f"（ZCode 领取校验配置读取失败，本轮不领取）",
                    "credits": "", "claimed": [], "failed": []}
        if guarded:
            # 上游安全校验开启：外部客户端拿不到可用的验签参数，不把「只发现
            # 未领取」报成签到成功（ok=False），同时置 settled 让 scheduler
            # 清掉当日复读计划（这是今日的确定答案，30 分钟后重问也一样）。
            return {"ok": False,
                    "status": f"发现 {len(plans)} 个可领套餐：{names}"
                              f"（ZCode 已开启领取安全校验，仅官方客户端可通过——"
                              f"请到 ZCode App 内领取）",
                    "credits": "", "claimed": [], "failed": [],
                    "settled": True}
        skip_captcha = True   # 无校验直领：不带验签头，不依赖验证码求解器

        claimed, failed, granted = [], [], 0.0
        claim_codes: list[int] = []     # 失败条目的上游业务码（复读判定用）
        for plan in plans:
            name = plan["name"] or plan["plan_id"]
            try:
                result = self._claim_with_region_fallback(
                    plan["plan_id"], profile, skip_captcha=skip_captcha)
            except captcha.CaptchaError as e:
                failed.append(f"{name}（验证码: {e}）")
                claim_codes.append(-1)
                break   # 求解环节失败：后续套餐同样过不了，本轮止步
            except billing.ZCodeBillingError as e:
                if e.code == 1003:      # 已领取过：幂等，跳过不算失败
                    continue
                if e.code == 1005:      # 场次名额抢空：记下窗口，其余套餐或仍可领
                    failed.append(billing.quota_exhausted_text(name, e))
                    claim_codes.append(e.code)
                    continue
                if e.code in (429, 3002):
                    # 上游限流：**立即终止本轮**，不再逐个套餐尝试。上游同款止损：
                    # claimOne 把 429/3002 记为带 Retry-After 的 failed、claimDaily
                    # 随即整轮止步（index.mjs:823/964-995）；README 326-336 的
                    # #503 实证：30 分钟盲目重试 4 天吃满 180 次 429。限流是
                    # 出口/账号级的，继续领下一个只会加深判定。已领到的照常汇报。
                    status = "上游限流，本轮跳过，稍后自动重试"
                    if claimed:
                        status = f"已领取 {'、'.join(claimed)}；{status}"
                    return {"ok": False, "status": status,
                            "credits": f"{granted:g}" if granted else "",
                            "claimed": list(claimed), "failed": list(failed)}
                if e.expired:
                    self.cred["_refresh_rejected"] = True
                    self._persist()
                    return {"ok": False, "status": "登录已失效，请重新授权",
                            "credits": "", "claimed": list(claimed),
                            "failed": list(failed)}
                # 1004 用友好文案（「不符合领取条件」），版本门槛提示才有可读的
                # 搭配语境；其余码维持原始 message 不动
                text = (billing.claim_error_from(e)["message"]
                        if e.code == 1004 else e.message)
                failed.append(f"{name}（{text}）")
                claim_codes.append(e.code)
                if e.code == 3007:      # 换区重试后仍被拒：清池，本轮止步
                    # 部分 banner 套餐的阿里云验证码由 ZCode 桌面端渲染器签发，
                    # 外部求解器两区都过不了（magpie 11-03 七账号实证）。
                    failed[-1] = f"{name}（{e.message}；该套餐需在 ZCode 桌面端领取）"
                    captcha.invalidate()
                    break
                continue                # 1002/1004 等终态：其余套餐或仍可领
            claimed.append(name)
            granted += sum(float(g.get("units") or 0) for g in plan.get("grants") or [])

        if claimed:
            credits = f"{granted:g}" if granted else ""
            extra = f"；{len(failed)} 个失败" if failed else ""
            return {"ok": True,
                    "status": f"领取 {len(claimed)} 个活动套餐：{'、'.join(claimed)}{extra}",
                    "credits": credits,
                    "claimed": list(claimed), "failed": list(failed)}
        if failed:
            status = f"发现 {len(plans)} 个套餐但领取失败：{'、'.join(failed)}"
            res = {"ok": False, "status": status, "credits": "",
                   "claimed": [], "failed": list(failed)}
            # 「不是现在」类终态（1004 不符合资格 / 1005 名额抢空）→ 当日 30 分钟
            # 复读（上游 RECHECK_MS，index.mjs:916-933；README 291-325：ZCode 按
            # 自己节奏投放，11-04 实证 banner 比登录晚 28 分钟才出现）。标记由
            # scheduler 的当日复读机制消费；混入其它失败码不算纯终态，不排复读
            # （下一档 cron 自然兜底）。scheduler.note_zcode_recheck 读 ``recheck``。
            if claim_codes and all(c in (1004, 1005) for c in claim_codes):
                res["recheck"] = True
                if all(c == 1004 for c in claim_codes):
                    # README 318-325：六个账号全员 1004 时先核对 APP_VERSION——
                    # 3.16.3 头全员被拒、换 3.17.2 即可领。
                    res["status"] += (f"（若全员 1004 多为版本门槛，"
                                      f"当前钉 {constants.CLIENT_APP_VERSION}）")
            return res
        # 全部 1003（已领取）：幂等成功
        return {"ok": True, "status": "可领套餐均已领取过", "credits": "",
                "claimed": [], "failed": []}

    def _claim_with_region_fallback(self, plan_id: str,
                                    profile, skip_captcha: bool = False) -> dict:
        """领一个套餐；验证码被拒（3007）时**换备用校验区现解重试一次**。

        ``skip_captcha=True``（claim 门禁判定无校验）不带验签头直发，也跳过
        求解与换区逻辑——上游 0.1.61 官方读到 configs.captcha null 就这么发。

        背景（TraeSign 2026-10-23 实证）：上游 ``client/configs`` 下发的 region
        可能与后端实际校验区漂移（配置 cn、校验 sgp），用错区签发的参数会被
        3007 拒绝。首击用池内现货（config 区）；3007 则清池、按备用区现解，
        成功后该区被记忆为当前区（``captcha.solve_for_region``），本轮后续
        套餐与反代取用自动跟进，不再重复撞 3007。

        求解失败抛 ``captcha.CaptchaError``；两区均 3007 抛最终
        ``billing.ZCodeBillingError``（由调用方清池止步）。
        """
        if skip_captcha:
            return billing.claim_plan(self.jwt, plan_id, "", "", profile,
                                      skip_captcha=True)
        param, region = captcha.get_param_with_region()
        try:
            return billing.claim_plan(self.jwt, plan_id, param, region, profile)
        except billing.ZCodeBillingError as e:
            if e.code != 3007:
                raise
            captcha.invalidate()   # 首击参数已可疑：清池防复用
            alt = captcha.alternate_region(region)
            alt_param = captcha.solve_for_region(alt)
            try:
                return billing.claim_plan(self.jwt, plan_id, alt_param, alt, profile)
            except billing.ZCodeBillingError as e2:
                if e2.code == 3007:
                    raise billing.ZCodeBillingError(
                        "验证码校验失败（cn/sgp 两区均已重试）", code=3007) from e2
                raise

    def query_credits_only(self) -> str:
        """额度概览文案（日志用）。"""
        try:
            result = self.query_credits_detail()
        except Exception as e:
            return f"查询失败: {e}"
        if result.get("_status") in (401, 403):
            return "登录已失效"
        data = self._balance_data(result)
        return f"剩余 {data['remaining']:g}"

    @staticmethod
    def _balance_data(result: dict) -> dict:
        """query_credits_detail 结果 → 归一化额度结构。

        Plan/API Key 通道的返回已是 ``fetch_balance`` 的归一化输出（带
        ``items``/``plan_slots``），直接用——再 normalize 一遍会把 ``items``
        当不成 ``balances``，总额清零；只有原始响应体才需要再解析（双形态
        判据与 ``credit_parse.parse_zcode`` 一致）。
        """
        if "items" in result and "plan_slots" in result:
            return result
        return billing.normalize_balance(billing.unwrap(result))

    # 额度查询 -------------------------------------------------------------
    def query_credits_detail(self) -> dict:
        """拉取额度明细，返回**原样降级**的 dict（含 ``_status`` 供上层判定）。

        优先 JWT（Plan 通道），失败且有 API Key 时自动改走 API Key 通道。
        """
        last_error = None
        if self.jwt:
            try:
                data = billing.fetch_balance(self.jwt, self.profile())
                data["_source"] = "plan"
                return data
            except billing.ZCodeBillingError as e:
                last_error = e
                if e.expired:
                    return {"_status": 401, "code": e.code, "msg": e.message}
                if e.code in constants.BIZ_AUTH_FAIL:
                    return {"_status": 401, "code": e.code, "msg": e.message}
        if self.api_key:
            try:
                data = billing.fetch_balance("", self.profile(), api_key=self.api_key)
                data["_source"] = "apikey"
                return data
            except billing.ZCodeBillingError as e:
                last_error = e
                if e.expired:
                    return {"_status": 401, "code": e.code, "msg": e.message}
        if last_error is not None:
            return {"_status": 502, "msg": last_error.message, "code": last_error.code}
        return {"_status": 400, "msg": "账号缺少可用凭证（JWT / API Key）"}

    def fetch_models(self) -> list[dict]:
        """可用模型清单。

        ZCode 无独立模型目录接口；模型由套餐余额窗口决定（``balances[]`` 的
        ``show_name``）。故从额度快照推导，失败回退静态表。
        """
        names: list[str] = []
        try:
            detail = self.query_credits_detail()
            data = self._balance_data(detail)
            for item in data.get("items") or []:
                name = str(item.get("source") or "").strip()
                if name and name not in names:
                    names.append(name)
        except Exception:
            pass
        if not names:
            names = list(constants.ZCODE_MODELS)
        return [{"id": n, "name": ""} for n in names]

    def to_cred(self) -> dict:
        return {k: v for k, v in self.cred.items() if not k.startswith("_")}
