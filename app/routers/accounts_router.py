"""账号落库：OAuth 流程完成后由前端调用保存；重新授权复用同一流程绑定已有账号。

所有操作按 user_id 归属：账号属于添加它的用户，跨用户访问一律 404。
"""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from .. import db
from .. import platforms as platform_registry
from ..platforms.base import PlatformError
from ..platforms.trae.device import device_id_of, mask_device_id, reset_trae_device
from ..core.auth import require_user
from ..services import checkin_service, providers, quota_service
from ..services.proxy import entry_sync, pool

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])

# 历史脏数据里 uid 列被写成平台名本身（当年没有真实用户 ID），这类值不参与去重判定
PLACEHOLDER_UIDS = frozenset({
    "workbuddy", "workbuddy-intl", "trae", "qoder", "zcode",
    "raccoon", "autoclaw", "autoclaw-intl",
})

# 凭证中一定属于「本次授权结果」的字段：重新授权时整体替换这些键，
# 其余历史字段（如企业 ID、设备指纹等）保留，避免授权后丢信息。
AUTH_CREDENTIAL_KEYS = ("accessToken", "refreshToken", "expiresAt", "domain",
                        "uid", "name", "email")


def _token_field(platform: str) -> str:
    """平台主鉴权字段（唯一来源：平台注册表；custom:<id> 用 apiKey）。"""
    if providers.is_custom(platform):
        return "apiKey"
    p = platform_registry.get(platform)
    return p.token_field if p else "accessToken"


def _has_primary_token(platform: str, credentials: dict) -> bool:
    """凭证是否具备该平台可用的主凭据（插件平台走 PlatformSpec 钩子）。"""
    p = platform_registry.get(platform)
    validator = getattr(p, "credential_validator", None) if p is not None else None
    if validator is not None:
        return bool(validator(p.spec, credentials or {}))
    return bool((credentials or {}).get(_token_field(platform)))


def _decorate_platform_credentials(platform: str, credentials: dict) -> dict:
    """把平台声明的连接信息补进凭证（插件平台走 PlatformSpec 钩子）。

    这是连接信息注入的唯一后端入口；内置平台没有钩子时原样返回。
    """
    p = platform_registry.get(platform)
    normalizer = getattr(p, "credential_normalizer", None) if p is not None else None
    return normalizer(p.spec, credentials or {}) if normalizer else credentials


def _uid_from_credentials(platform: str, credentials: dict) -> str:
    """凭证里没有显式 uid 时，按平台注册的提取器从小浣熊 / AutoClaw 的 JWT 中取。"""
    p = platform_registry.get(platform)
    extractor = p.uid_extractor if p else None
    if extractor is None:
        return ""
    return str(extractor(credentials) or "")


def _pick_uid(credentials: dict, uid: str = "", platform: str = "") -> str:
    """从显式 uid 或凭证中提取用户 ID。"""
    explicit = str(uid or credentials.get("uid") or credentials.get("userId")
                   or credentials.get("screenName") or "")
    return explicit or _uid_from_credentials(platform, credentials)


def _conflict_with_other_account(platform: str, uid: str, self_id: str,
                                 user_id: str) -> dict | None:
    """同一用户下 uid 已被**其它**账号占用时返回该账号，否则 None。"""
    if not uid:
        return None
    existed = db.find_account_by_uid(platform, uid, user_id)
    if existed and existed["id"] != self_id:
        return existed
    return None


def _concurrency_value(raw):
    """账号级并发上限入参校验：None/空=跟随平台默认，0=不限，1..64=硬上限。"""
    try:
        return pool.parse_account_concurrency(raw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/accounts")
async def create_account(body: dict, user=Depends(require_user)):
    uid = user["id"]
    platform = body.get("platform")
    if platform_registry.get(platform) is None:
        # 自定义提供商平台（custom:<id>）：须归属当前用户
        if not providers.owns_platform(uid, platform):
            raise HTTPException(400, f"不支持的平台: {platform}")
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "账号名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "账号名称过长")
    credentials = body.get("credentials") or {}
    if providers.is_custom(platform):
        # baseUrl 从提供商记录注入（冗余进凭证，反代热路径免查库）；
        # 客户端传什么都不采纳，以提供商当前配置为准。
        provider = providers.get_provider(uid, providers.provider_id_of(platform))
        credentials = dict(credentials)
        credentials["baseUrl"] = provider["baseUrl"]
    credentials = _decorate_platform_credentials(platform, credentials)
    if not _has_primary_token(platform, credentials):
        raise HTTPException(400, f"凭证缺少{_token_field(platform)}")

    acc_uid = _pick_uid(credentials, str(body.get("uid") or ""), platform)

    # 同一用户同平台下已存在相同用户 ID 则拒绝，避免 OAuth 重复添加（手动回调/重复提交场景）
    if acc_uid and acc_uid.strip().lower() not in PLACEHOLDER_UIDS \
            and len(acc_uid.strip()) >= 4:
        existed = _conflict_with_other_account(platform, acc_uid.strip(), "", uid)
        if existed:
            raise HTTPException(
                409, f"该平台下已存在相同账号「{existed['name'] or acc_uid}」，未重复添加")

    group_id = body.get("group_id")
    if group_id in (None, "", f"root:{platform}"):
        group_id = f"root:{platform}"
    elif str(group_id).startswith("root:"):
        raise HTTPException(400, "账号不能跨平台存放")
    else:
        g = db.get_group(group_id, uid)
        if not g:
            raise HTTPException(404, "目标分组不存在")
        if g["platform"] != platform:
            raise HTTPException(400, "账号不能跨平台存放")

    aid = db.create_account(
        uid, platform, name, acc_uid, credentials, group_id,
        max_concurrency=_concurrency_value(body.get("max_concurrency")))

    # 添加成功后立即触发一次首次签到（后台执行，失败不影响账号保存）；
    # 无签到能力的平台（自定义提供商 / 没有 checkin 钩子的插件平台）不跑签到，
    # 但必须后台刷新一次额度，否则新账号要等页面自动刷新才显示「未查询」。
    p = platform_registry.get(platform)
    if providers.is_custom(platform) or p is None or not p.spec.has_checkin:
        quota_service.refresh_account_async(aid, uid)
    else:
        checkin_service.run_account_async(aid, uid)

    # 新账号 = 该平台开始可用：后台同步命中该平台的规则方式入口（不阻塞添加）。
    entry_sync.platform_joined(uid, platform)

    return {"id": aid, "ok": True}


@router.post("/accounts/probe")
async def probe_pasted_credentials(body: dict, user=Depends(require_user)):
    """粘贴凭证的保存前测活（平台 ``paste.check`` 的统一入口）。

    入参 ``{platform, credentials?, <token_field>?}``。前端在解析出完整
    ``credentials`` 后连同平台一起提交；只给单 token 的旧调用也兼容（按
    平台主凭证字段兜底）。成功返回 ``{ok, credentials}``——若测活过程中
    refreshToken 轮换，返回的是新凭证，前端应优先用它入库。
    """
    platform = str((body or {}).get("platform") or "").strip()
    if not platform or providers.is_custom(platform):
        raise HTTPException(400, "该平台不支持凭证测活")
    p = platform_registry.get(platform)
    if p is None or not p.spec.addable or not p.client_cls:
        raise HTTPException(400, "该平台不支持凭证测活")

    raw_creds = (body or {}).get("credentials")
    if isinstance(raw_creds, dict) and raw_creds:
        credentials = dict(raw_creds)
    else:
        field = p.token_field or "accessToken"
        raw = str((body or {}).get(field) or "").strip()
        if not raw:
            raise HTTPException(400, "缺少凭证")
        credentials = {field: raw}
    credentials = _decorate_platform_credentials(platform, credentials)

    client = p.client_cls(credentials, None)
    # 与真实账号同一把刷新锁：测活若触发 refresh，按「平台 + 用户」串行，
    # 不会与页面并发的其它测活互相花掉一次性 refreshToken。
    client.account_id = f"probe:{user['id']}:{platform}"
    try:
        # 同步网络调用：放线程池，避免阻塞事件循环
        await run_in_threadpool(client.probe)
    except PlatformError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001 - 上游千奇百怪，统一转成可读失败
        raise HTTPException(400, f"凭证校验失败：{type(e).__name__}: {e}")

    creds = client.to_cred()
    uid = ""
    if p.uid_extractor:
        try:
            uid = str(p.uid_extractor(creds) or "")
        except Exception:
            uid = ""
    return {"ok": True, "credentials": creds, "uid": uid}


@router.post("/accounts/{aid}/reauth")
async def reauth_account(aid: str, body: dict, user=Depends(require_user)):
    """登录失效账号的重新授权：用新凭证覆盖已有账号，不新建账号。

    保留原账号的分组、备注名、启用状态与反代开关；清空「登录已失效」的额度
    快照后立即后台刷新额度并触发一次签到，使账号状态尽快回到正常。
    """
    uid = user["id"]
    a = db.get_account(aid, uid)
    if not a:
        raise HTTPException(404, "账号不存在")

    try:
        old_cred = json.loads(a.get("credentials") or "{}")
        if not isinstance(old_cred, dict):
            old_cred = {}
    except (ValueError, TypeError):
        old_cred = {}

    # 重新授权只带「本次鉴权结果」的新凭证；插件平台声明的身份键
    # 必须从旧凭证续上，否则会生成新槽位、丢掉原账号在插件侧的状态。
    supplied = dict(body.get("credentials") or {})
    p = platform_registry.get(a["platform"])
    identity_keys = getattr(p.spec, "credential_identity_keys", ()) if p is not None else ()
    for key in identity_keys:
        if key not in supplied and key in old_cred:
            supplied[key] = old_cred[key]
    credentials = _decorate_platform_credentials(a["platform"], supplied)
    if not _has_primary_token(a["platform"], credentials):
        raise HTTPException(400, f"凭证缺少{_token_field(a['platform'])}")

    acc_uid = _pick_uid(credentials, str(body.get("uid") or ""),
                        a["platform"]).strip()

    # 同一用户下 uid 已被别的账号占用：说明这次授权登的是另一个号，
    # 直接覆盖会造成两个账号指向同一用户，故拒绝并提示。
    if acc_uid and acc_uid.lower() not in PLACEHOLDER_UIDS and len(acc_uid) >= 4:
        conflict = _conflict_with_other_account(a["platform"], acc_uid, aid, uid)
        if conflict:
            raise HTTPException(
                409, f"该授权登录的是另一个账号，已被「{conflict['name'] or acc_uid}」使用；"
                     f"如确需添加请到「添加账号」新建")

    # 用新凭证覆盖共享字段，保留企业 ID / 设备指纹等历史字段
    merged = dict(old_cred)
    for k, v in credentials.items():
        if v is None:
            continue
        merged[k] = v
    for k in ("_refresh_rejected",):
        merged.pop(k, None)

    fields = {"credentials": merged}
    if acc_uid:
        fields["uid"] = acc_uid
    db.update_account(aid, uid, **fields)

    # 清空旧的失效额度快照（否则页面仍显示「登录已失效」直到刷新完成）
    try:
        db.set_account_quota(aid, "", db.now_ts())
    except Exception:
        pass

    # 新凭证已落库：清除反代池里的「登录失效/冷却」标记（池状态在内存中，
    # 不重置的话该账号要等服务重启才会重新参与反代调度）
    pool.reset(aid)

    # 后台立即刷新额度并触发一次签到（失败不影响授权结果）；
    # 自定义提供商无签到概念，只刷额度。
    quota_service.refresh_account_async(aid, uid)
    if not providers.is_custom(a["platform"]):
        checkin_service.run_account_async(aid, uid)

    return {"id": aid, "uid": acc_uid, "ok": True}


@router.get("/accounts/{aid}/reauth-check")
async def reauth_check(aid: str, user=Depends(require_user)):
    """重新授权后的校验：用新凭证实际请求一次额度接口，确认授权真的生效。"""
    a = db.get_account(aid, user["id"])
    if not a:
        raise HTTPException(404, "账号不存在")
    # 同步网络调用（额度接口）：放线程池，避免阻塞事件循环
    try:
        result = await run_in_threadpool(quota_service.refresh_account_quota, a)
    except PlatformError as e:
        raise HTTPException(502, f"校验失败: {e}")

    expired = bool(result.get("expired"))
    return {
        "ok": not expired,
        "expired": expired,
        "remaining": result.get("remaining"),
        "unlimited": bool(result.get("unlimited")),
        "error": result.get("error", ""),
    }


@router.post("/accounts/{aid}/claim")
async def claim_account(aid: str, user=Depends(require_user)):
    """手动领取该账号的活动福利（插件平台的 ``claim`` 钩子）。

    与每日签到是两条通道：某些 provider（zcode）每日签到已下架，但活动套餐
    仍可领。平台能力位 ``claims`` 控制前端是否显示入口；这里对所有账号开放，
    但只有声明了对应钩子的客户端才真的会向外发请求。
    """
    a = db.get_account(aid, user["id"])
    if not a:
        raise HTTPException(404, "账号不存在")
    if providers.is_custom(a["platform"]):
        raise HTTPException(400, "该平台没有可领取的福利")
    try:
        client = await run_in_threadpool(checkin_service.make_client, a)
        result = await run_in_threadpool(client.run_claim)
    except PlatformError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001 - 上游千奇百怪，统一转成可读失败
        raise HTTPException(502, f"领取失败：{type(e).__name__}: {e}")
    return result or {"ok": False, "status": "没有可领取的福利", "credits": ""}


@router.post("/accounts/{aid}/reset-device")
async def reset_device(aid: str, body: dict | None = None, user=Depends(require_user)):
    """重置账号设备号：重新随机分配 x-device-id（等效换一台设备）。

    Trae 签到按设备号去重，同一设备号当天只能领一次。当账号显示
    「今日已领取 (当前设备今日已经签到，请明日再来哦～)」但实际未领到时，
    重置设备号可绕开该去重限制。

    可选 ``body.retry_checkin``（默认 true）：重置后立即后台重试一次签到。
    """
    uid = user["id"]
    a = db.get_account(aid, uid)
    if not a:
        raise HTTPException(404, "账号不存在")
    if a["platform"] != "trae":
        raise HTTPException(400, "仅 Trae 账号支持重置设备号")

    try:
        cred = json.loads(a.get("credentials") or "{}")
        if not isinstance(cred, dict):
            cred = {}
    except (ValueError, TypeError):
        cred = {}

    old_device = device_id_of(cred)
    dev = reset_trae_device(cred)
    db.update_account(aid, uid, credentials=cred)

    retry = True
    if isinstance(body, dict) and "retry_checkin" in body:
        retry = bool(body["retry_checkin"])
    if retry:
        # 后台重试：重置只改设备号，是否真能领到仍需向上游确认
        checkin_service.run_account_async(aid, uid)

    db.add_log(uid, aid, a["name"], a["platform"],
               f"设备号已重置 {mask_device_id(old_device)} → "
               f"{mask_device_id(dev['device_id'])}", "", True, detail="")

    return {
        "ok": True,
        "device_id": dev["device_id"],
        "device_id_masked": mask_device_id(dev["device_id"]),
        "retry_checkin": retry,
    }
