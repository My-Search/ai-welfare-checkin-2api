"""ZCode OAuth 添加账号 / 重新授权 + 活动套餐领取（含浏览器过码）。

与其它平台的授权流程并列，单独成模块：

**OAuth（CLI server-mediated，服务端轮询）**：
  1. ``POST /api/oauth/zcode/start`` 调上游 ``oauth/cli/init`` 拿授权 URL；
  2. 用户在新窗口完成登录，本服务轮询 ``/api/oauth/zcode/poll``；
  3. 拿到业务 JWT 后兑换 API Key（回退通道）并返回 credentials。

**领取（需阿里云无痕验证码）**：
  - ``GET  /api/zcode/claim/preview``  拉可领套餐（免验证码）+ 验证码配置；
  - ``GET  /api/zcode/captcha/config`` 前端 SDK 初始化参数（scene/region/prefix）；
  - ``POST /api/zcode/claim``          携带浏览器产出的验证参数提交领取；
  - ``POST /api/zcode/captcha``        反代过码：把验证参数存入服务端缓存，
                                       供 Plan 通道反代请求取用。

**凭证状态**：``GET /api/zcode/accounts/{aid}/credential`` 汇报 Plan JWT 状态。

⚠️ ZCode 的 Plan 凭证（``zcodejwttoken``）**没有免交互续期途径**——只能由
OAuth 登录下发，失效只能重新授权（与其它平台的 refreshToken 模型不同）。
故本模块不提供任何「续期」动作，只汇报状态并引导重新授权。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from ... import config, db
from .protocol import billing as zcode_billing
from .protocol import captcha as zcode_captcha
from .protocol import constants as zcode_constants
from .protocol import fingerprint as zcode_fingerprint
from .protocol import oauth as zcode_oauth
from ...core.auth import require_user
from ...services.proxy import pool as proxy_pool
from . import proxy as zcode_chat

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])

FLOW_TTL = 600  # 流程有效期 10 分钟
PLATFORM = "zcode"


def _new_flow_id() -> str:
    import secrets
    return secrets.token_urlsafe(16)


def _reauth_account(account_id, user_id: str) -> dict:
    """重新授权场景：解析待更新的已有账号（无 account_id 时返回空 dict）。"""
    aid = str(account_id or "").strip()
    if not aid:
        return {}
    a = db.get_account(aid, user_id)
    if not a:
        raise HTTPException(404, "待重新授权的账号不存在（可能已被删除）")
    if a["platform"] != PLATFORM:
        raise HTTPException(400, f"该账号属于 {a['platform']}，不能在此平台重新授权")
    return a


def _cred_of(account: dict) -> dict:
    try:
        cred = json.loads(account.get("credentials") or "{}")
        return cred if isinstance(cred, dict) else {}
    except (ValueError, TypeError):
        return {}


def _jwt(account: dict) -> str:
    return str(_cred_of(account).get("zcodejwttoken") or "").strip()


def _profile(account: dict):
    cred = _cred_of(account)
    seed = str(cred.get("uid") or account.get("uid") or account["id"])
    return zcode_fingerprint.profile_for(seed)


def _activation_user_id(account: dict) -> str:
    cred = _cred_of(account)
    return zcode_oauth.jwt_user_id(cred.get("zcodejwttoken") or "")


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------
@router.post("/oauth/zcode/start")
async def zcode_start(body: dict | None = None, user=Depends(require_user)):
    """发起 ZCode 授权：返回授权 URL + flow_id。"""
    _reauth_account((body or {}).get("account_id"), user["id"])
    try:
        # init_flow 是同步网络调用：放线程池，避免阻塞事件循环
        init = await run_in_threadpool(zcode_oauth.init_flow, "zai")
    except zcode_oauth.ZCodeAuthError as e:
        raise HTTPException(502, f"发起授权失败: {e}") from e

    flow_id = _new_flow_id()
    # 复用 oauth_flows：state 存 poll_token（poll 回填），device_id 存上游 flow_id
    db.create_oauth_flow(user["id"], PLATFORM, init["poll_token"], flow_id,
                         device_id=init["flow_id"], ttl_seconds=FLOW_TTL)
    return {"flow_id": flow_id, "auth_url": init["authorize_url"]}


@router.get("/oauth/zcode/poll")
async def zcode_poll(flow_id: str, user=Depends(require_user)):
    flow = db.get_oauth_flow_by_flow_id(flow_id, user["id"])
    if not flow or flow["platform"] != PLATFORM:
        raise HTTPException(404, "流程不存在")
    if flow["status"] == "done":
        result = json.loads(flow["result"] or "{}")
        return {"status": "done", **result}
    if flow["status"] == "failed":
        result = json.loads(flow["result"] or "{}")
        return {"status": "failed", "error": result.get("error", "未知错误")}
    if flow["expires_at"] < db.now_ts():
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}

    upstream_flow_id = str(flow["device_id"] or "").strip()
    poll_token = str(flow["state"] or "")
    if not upstream_flow_id:
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": "流程数据缺失，请重新发起"},
                                        ensure_ascii=False))
        return {"status": "failed", "error": "流程数据缺失，请重新发起"}

    try:
        outcome = await run_in_threadpool(
            zcode_oauth.poll_flow, upstream_flow_id, poll_token)
    except zcode_oauth.ZCodeAuthError as e:
        return {"status": "pending"} if "网络" in str(e) else {
            "status": "failed", "error": str(e)}

    status = outcome.get("status")
    if status == "pending":
        return {"status": "pending"}
    if status == "expired":
        db.finish_oauth_flow(flow["state"], "expired", "")
        return {"status": "expired"}
    if status != "ready":
        error = outcome.get("error") or "授权失败"
        db.finish_oauth_flow(flow["state"], "failed",
                             json.dumps({"error": error}, ensure_ascii=False))
        return {"status": "failed", "error": error}

    credentials = outcome["credentials"]
    # 顺带兑换 API Key（回退通道）：失败不阻断登录，账号仍可用 JWT 通道
    try:
        api_key = await run_in_threadpool(
            zcode_oauth.resolve_api_key, credentials.get("accessToken") or "",
            credentials.get("provider") or "zai")
        if api_key:
            credentials["apiKey"] = api_key
    except Exception:
        pass

    result = {"uid": outcome.get("uid") or credentials.get("uid") or "",
              "name": outcome.get("name") or credentials.get("name") or "",
              "credentials": credentials}
    db.finish_oauth_flow(flow["state"], "done",
                         json.dumps(result, ensure_ascii=False))
    return {"status": "done", **result}


# ---------------------------------------------------------------------------
# 额度 / 领取
# ---------------------------------------------------------------------------
@router.get("/zcode/claim/preview")
async def claim_preview(account_id: str, user=Depends(require_user)):
    """拉取账号当前可领套餐（免验证码）+ 验证码配置。

    会 best-effort 上报一次激活事件（活动套餐投放疑似以当日激活为资格）。
    """
    account = db.get_account(account_id, user["id"])
    if not account:
        raise HTTPException(404, "账号不存在")
    if account["platform"] != PLATFORM:
        raise HTTPException(400, "仅 ZCode 账号支持套餐领取")
    jwt = _jwt(account)
    if not jwt:
        raise HTTPException(400, "账号缺少业务 JWT，请重新授权")

    profile = _profile(account)
    if config.ZCODE_ACTIVATION_REPORT:
        uid = _activation_user_id(account)
        if uid:
            for element in zcode_constants.ACTIVATION_ELEMENTS:
                try:
                    await run_in_threadpool(
                        zcode_billing.report_activation, uid, profile, element)
                except Exception:
                    break   # 上报失败不阻断套餐发现

    try:
        plans = await run_in_threadpool(zcode_billing.discover_plans, jwt, profile)
    except zcode_billing.ZCodeBillingError as e:
        if e.expired:
            _mark_expired(account)
        raise HTTPException(502, e.message) from e

    try:
        captcha = await run_in_threadpool(zcode_billing.captcha_config)
    except Exception:
        captcha = dict(zcode_constants.CAPTCHA_DEFAULTS)
    # claim 门禁三态（上游 0.1.61）：None=配置读不到（本轮别试）、False=无校验
    # （前端跳过过码直接领）、True=有校验（过码后领取，外部求解过不了仅 App 可领）
    guard = await run_in_threadpool(zcode_billing.claim_guard_state)
    return {"plans": plans, "captcha": captcha,
            "claim_guard": guard,
            "auto_captcha": zcode_captcha.available()}


@router.get("/zcode/captcha/config")
async def captcha_config(user=Depends(require_user)):
    """前端阿里云验证码 SDK 的初始化参数。"""
    try:
        cfg = await run_in_threadpool(zcode_billing.captcha_config)
    except Exception:
        cfg = dict(zcode_constants.CAPTCHA_DEFAULTS)
    return cfg


@router.get("/zcode/captcha/solver")
async def solver_status(user=Depends(require_user)):
    """自动过码求解器状态（是否就绪 / 缺少什么），供设置页与排障。"""
    return zcode_captcha.status()


@router.post("/zcode/claim")
async def claim(body: dict, user=Depends(require_user)):
    """提交领取（``verify_param`` 由前端浏览器过码产生）。"""
    account_id = str(body.get("account_id") or "").strip()
    plan_id = str(body.get("plan_id") or "").strip()
    verify_param = str(body.get("verify_param") or "").strip()
    verify_region = str(body.get("region") or "").strip()
    if not account_id or not plan_id:
        raise HTTPException(400, "缺少 account_id 或 plan_id")
    # 无校验期（claim 门禁 False，上游 0.1.61 configs.captcha 缺失口径）允许
    # 不带验签头直领——前端据此跳过过码弹窗
    skip_captcha = False
    if not verify_param:
        skip_captcha = (await run_in_threadpool(
            zcode_billing.claim_guard_state)) is False
        if not skip_captcha:
            raise HTTPException(400, "缺少验证码参数，请先完成人机验证")

    account = db.get_account(account_id, user["id"])
    if not account:
        raise HTTPException(404, "账号不存在")
    if account["platform"] != PLATFORM:
        raise HTTPException(400, "仅 ZCode 账号支持套餐领取")
    jwt = _jwt(account)
    if not jwt:
        raise HTTPException(400, "账号缺少业务 JWT，请重新授权")

    try:
        result = await run_in_threadpool(
            zcode_billing.claim_plan, jwt, plan_id, verify_param, verify_region,
            _profile(account), skip_captcha)
    except zcode_billing.ZCodeBillingError as e:
        if e.expired:
            _mark_expired(account)
        if e.code == 3007:
            zcode_captcha.invalidate()   # 验证码被拒：清池，避免复用可疑 token
        failure = zcode_billing.claim_error_from(e, plan_id)
        db.add_log(user["id"], account["id"], account["name"], PLATFORM,
                   f"领取失败: {failure['message']}", "", False, detail="")
        raise HTTPException(502, failure["message"]) from e

    # 领取成功后刷新额度快照，让前端立即看到新入账
    from ...services import quota_service
    try:
        await run_in_threadpool(quota_service.refresh_account_quota, account)
    except Exception:
        pass
    proxy_pool.reset(account["id"])   # 领取到额度即视为恢复，解除反代冷却

    db.add_log(user["id"], account["id"], account["name"], PLATFORM,
               f"领取成功: {plan_id}", "", True, detail="")
    return {"ok": True, "plan_id": plan_id, **result}


@router.post("/zcode/claim/auto")
async def claim_auto(body: dict, user=Depends(require_user)):
    """服务端自动过码并领取该账号全部可领套餐（需求解器就绪）。

    与「签到」共用同一套逻辑（``ZCodeClient.run_checkin``）；此接口供页面
    「立即领取全部」按钮调用，返回逐条结果。
    """
    account_id = str(body.get("account_id") or "").strip()
    if not account_id:
        raise HTTPException(400, "缺少 account_id")
    account = db.get_account(account_id, user["id"])
    if not account:
        raise HTTPException(404, "账号不存在")
    if account["platform"] != PLATFORM:
        raise HTTPException(400, "仅 ZCode 账号支持套餐领取")

    from ...services import quota_service
    from ...services.checkin_service import checkin_account
    # 与签到同一条路径（含自动过码、落库、额度刷新、冷却解冻）
    outcome = await run_in_threadpool(checkin_account, account)
    return {"ok": bool(outcome.get("ok")), "status": outcome.get("status", ""),
            "credits": outcome.get("credits", ""),
            "claimed": _claimed_names(outcome.get("status", "")),
            "failed": [] if outcome.get("ok") else [outcome.get("status", "")]}


def _claimed_names(status: str) -> list[str]:
    """从签到状态文案里粗提已领取的套餐名（仅用于前端友好展示）。"""
    marker = "领取 "
    if marker not in status:
        return []
    tail = status.split(marker, 1)[1]
    tail = tail.split("：", 1)[1] if "：" in tail else ""
    tail = tail.split("；", 1)[0]
    return [n.strip() for n in tail.split("、") if n.strip()]


@router.post("/zcode/captcha")
async def submit_captcha(body: dict, user=Depends(require_user)):
    """反代过码：把前端产出的验证参数存入服务端缓存，供 Plan 通道取用。"""
    param = str(body.get("verify_param") or "").strip()
    if not param:
        raise HTTPException(400, "缺少验证码参数")
    zcode_chat.set_captcha(param, str(body.get("region") or ""))
    return {"ok": True, **zcode_chat.captcha_state()}


@router.get("/zcode/captcha")
async def captcha_status(user=Depends(require_user)):
    """验证码缓存状态（前端展示「已就绪 / 需过码」）。"""
    return zcode_chat.captcha_state()


# ---------------------------------------------------------------------------
# 凭证状态
# ---------------------------------------------------------------------------
@router.get("/zcode/accounts/{aid}/credential")
async def credential_status(aid: str, user=Depends(require_user)):
    """ZCode 凭证状态：Plan JWT 是否可解析到期、是否已失效、是否有 API Key 回退。

    ⚠️ ZCode 的 Plan 凭证（``zcodejwttoken``）**没有免交互续期途径**（见
    ``ZCodeClient.needs_refresh`` 注释），故这里不提供「续期」动作，只如实
    汇报状态；失效时引导用户走「重新授权」（与其它平台一致）。
    """
    account = db.get_account(aid, user["id"])
    if not account:
        raise HTTPException(404, "账号不存在")
    if account["platform"] != PLATFORM:
        raise HTTPException(400, "仅 ZCode 账号支持此操作")
    cred = _cred_of(account)
    jwt = str(cred.get("zcodejwttoken") or "")
    exp = zcode_oauth.jwt_expiry(jwt)
    return {
        "ok": True,
        "has_jwt": bool(jwt),
        "jwt_expires_at": exp,
        "has_api_key_fallback": bool(str(cred.get("apiKey") or "").strip()),
        "provider": str(cred.get("provider") or "zai"),
        "renewable": False,
    }


def _mark_expired(account: dict) -> None:
    """把「登录已失效」写进额度快照（与 quota_service 的失效标记同格式）。"""
    from ...clients import credit_parse
    try:
        result = credit_parse.error_result("登录已失效，请重新授权", expired=True)
        result["updated_at"] = db.now_ts()
        db.set_account_quota(account["id"], json.dumps(result, ensure_ascii=False),
                             result["updated_at"])
    except Exception:
        pass
