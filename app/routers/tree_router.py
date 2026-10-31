"""树状管理 API：平台根节点 → 分组树 → 账号节点（按用户隔离）。

树结构：
  WorkBuddy (平台根)
    ├── 分组 A
    │   ├── 子分组 B
    │   └── 账号 1
    └── 账号 2
  Trae (平台根)
    └── ...
  <自定义提供商> (动态平台根 custom:<id>)
    └── ...

每个用户看到的是自己的分组与账号；所有 {gid}/{aid} 操作都按 user_id 校验归属，
非本人资源一律 404（不暴露存在性）。自定义提供商平台根按用户的 provider
记录动态生成（``_user_platforms``）。
"""
from fastapi import APIRouter, Depends, HTTPException

from .. import db
from ..clients.trae_device import device_id_of, mask_device_id
from ..core.auth import require_user
from ..services import providers, quota_service
from ..services.proxy import catalog, pool as proxy_pool

router = APIRouter(prefix="/api/tree", dependencies=[Depends(require_user)])

PLATFORMS = ("workbuddy", "workbuddy-intl", "trae", "qoder", "zcode",
             "raccoon", "autoclaw", "autoclaw-intl")

# 凭证形态相近的平台：展示 accessToken 掩码即可
_TOKEN_MASK_PLATFORMS = ("raccoon", "autoclaw", "autoclaw-intl")


def _user_platforms(user_id: str) -> tuple[str, ...]:
    """固定平台 + 该用户的自定义提供商平台（树根与平台校验的唯一来源）。"""
    return PLATFORMS + tuple(providers.user_platform_ids(user_id))


def _assert_platform(user_id: str, platform: str) -> None:
    if platform not in _user_platforms(user_id):
        raise HTTPException(400, f"不支持的平台: {platform}")


def _platform_root_name(user_id: str, platform: str) -> str:
    if providers.is_custom(platform):
        return providers.label_of(user_id, platform)
    return catalog.PLATFORM_LABELS.get(platform, platform)


def _cred_of(account: dict) -> dict:
    """解析账号 credentials JSON；异常返回空 dict。"""
    import json
    try:
        cred = json.loads(account.get("credentials") or "{}")
        return cred if isinstance(cred, dict) else {}
    except (ValueError, TypeError):
        return {}


def _group_children_map(user_id: str) -> dict:
    children = {}
    for g in db.list_groups(user_id):
        children.setdefault(g["parent_id"], []).append(g)
    return children


def _accounts_by_group(user_id: str) -> dict:
    by_group = {}
    for a in db.list_accounts(user_id):
        by_group.setdefault(a["group_id"], []).append(a)
    return by_group


def _account_view(a: dict) -> dict:
    view = {
        "type": "account",
        "id": a["id"],
        "platform": a["platform"],
        "name": a["name"],
        "uid": a["uid"],
        "enabled": bool(a["enabled"]),
        "proxy_enabled": bool(a.get("proxy_enabled", 1)),
        # 账号级「优先使用该账号」：该平台有勾选账号时，反代只在勾选账号里挑，
        # 全不可用才回落（见 proxy_pool._prefer_first）。0/1 转真布尔给前端。
        "use_first": bool(a.get("use_first")),
        "created_at": a["created_at"],
        "last_checkin_at": a["last_checkin_at"],
        "last_status": a["last_status"],
        "last_credits": a["last_credits"],
        # 真实成败布尔：前端据此上色，不按文案关键字猜（各平台文案不含统一关键字，
        # 如国际版「每日活跃完成（网页通道 N 段输出）」）。旧数据为 NULL；
        # 与 enabled 同约定转真布尔，别把 SQLite 的 0/1 原样丢给前端。
        "last_ok": None if a.get("last_ok") is None else bool(a["last_ok"]),
    }
    if a["platform"] == "trae":
        full_id = device_id_of(a)
        view["device_id"] = full_id
        view["device_id_masked"] = mask_device_id(full_id)
    elif a["platform"] == "qoder":
        # Qoder 无设备号概念：展示 device token 掩码，便于识别凭证状态
        from ..clients.qoder_client import device_token_of, mask_token
        view["token_masked"] = mask_token(device_token_of(_cred_of(a)))
    elif a["platform"] == "zcode":
        # ZCode 业务 JWT 寿命短：展示到期时间供用户判断是否需续期
        from ..clients.zcode import oauth as zcode_oauth
        cred = _cred_of(a)
        exp = zcode_oauth.jwt_expiry(cred.get("zcodejwttoken") or "")
        view["zcode_jwt_expires_at"] = exp or cred.get("expiresAt") or None
    elif a["platform"] in _TOKEN_MASK_PLATFORMS:
        # 小浣熊 / AutoClaw：accessToken 掩码 + 到期时间（JWT exp）
        from ..clients.qoder_client import mask_token
        cred = _cred_of(a)
        view["token_masked"] = mask_token(cred.get("accessToken") or "")
        view["token_expires_at"] = cred.get("expiresAt") or None
    elif providers.is_custom(a["platform"]):
        # 自定义提供商：API Key 掩码（不过期，无到期时间）
        from ..clients.qoder_client import mask_token
        view["token_masked"] = mask_token(_cred_of(a).get("apiKey") or "")
    # 反代运行态（与反代页 /api/proxy/status 同源）：healthy/cooling/disabled/in_flight
    # 带 platform：Trae 有 solo + work 两池，状态展示需按双通道判定「部分冷却」
    view["proxy"] = proxy_pool.account_state(a["id"], platform=a["platform"])
    view.update(quota_service.account_quota_view(a))
    return view


def _build_platform_tree(user_id: str, platform: str) -> dict:
    children_map = _group_children_map(user_id)
    accounts_map = _accounts_by_group(user_id)

    def build_group(g) -> dict:
        node = {
            "type": "group",
            "id": g["id"],
            "platform": platform,
            "name": g["name"],
            "children": [],
        }
        for child in children_map.get(g["id"], []):
            node["children"].append(build_group(child))
        for a in accounts_map.get(g["id"], []):
            node["children"].append(_account_view(a))
        return node

    # 顶层分组挂在虚拟平台根下：parent_id 为 "root:<platform>"
    root_children = []
    for g in children_map.get(f"root:{platform}", []):
        root_children.append(build_group(g))
    for a in accounts_map.get(f"root:{platform}", []):
        root_children.append(_account_view(a))

    return {
        "type": "platform",
        "platform": platform,
        "name": _platform_root_name(user_id, platform),
        "id": f"root:{platform}",
        "children": root_children,
    }


@router.get("")
async def get_tree(user=Depends(require_user)):
    # 额度自动刷新：无需手动触发（防抖限流在服务端，按用户独立计时）
    try:
        quota_service.ensure_auto_refresh(user["id"])
    except Exception:
        pass
    return {"platforms": [_build_platform_tree(user["id"], p)
                          for p in _user_platforms(user["id"])]}


# ---------------------------------------------------------------------------
# 分组
# ---------------------------------------------------------------------------
@router.post("/group")
async def create_group(body: dict, user=Depends(require_user)):
    uid = user["id"]
    name = str(body.get("name", "")).strip()
    parent = body.get("parent_id")
    if not name:
        raise HTTPException(400, "分组名称不能为空")
    if len(name) > 64:
        raise HTTPException(400, "分组名称过长")

    root = str(parent or "")
    if parent in (None, "") or root.startswith("root:"):
        # 顶层分组：parent 为 root:<platform>（留空回退历史默认 workbuddy）
        platform = root.split(":", 1)[1] if root.startswith("root:") else "workbuddy"
        _assert_platform(uid, platform)
        parent_id = f"root:{platform}"
        group = db.create_group(uid, name, parent_id, platform=platform)
    else:
        pg = db.get_group(parent, uid)
        if not pg:
            raise HTTPException(404, "父分组不存在")
        parent_id = pg["id"]
        group = db.create_group(uid, name, parent_id, platform=pg["platform"])
    return {"group": group}


@router.patch("/group/{gid}")
async def update_group(gid: str, body: dict, user=Depends(require_user)):
    uid = user["id"]
    g = db.get_group(gid, uid)
    if not g:
        raise HTTPException(404, "分组不存在")
    if "name" in body:
        name = str(body["name"]).strip()
        if not name:
            raise HTTPException(400, "分组名称不能为空")
        db.rename_group(gid, uid, name)
    if "parent_id" in body:
        parent = body["parent_id"]
        if parent in (None, ""):
            parent = f"root:{g['platform']}"
        if parent == f"root:{g['platform']}" or parent.startswith("root:"):
            if parent != f"root:{g['platform']}":
                raise HTTPException(400, "不能移动到其他平台根")
            parent = f"root:{g['platform']}"
        else:
            pg = db.get_group(parent, uid)
            if not pg:
                raise HTTPException(404, "目标分组不存在")
            # 防环：parent 不能是自己或自己的后代
            if pg["id"] == gid:
                raise HTTPException(400, "不能移动到自己下面")
            seen = set()
            cur = pg
            while cur and cur["parent_id"]:
                if cur["id"] in seen:
                    break
                seen.add(cur["id"])
                if cur["id"] == gid:
                    raise HTTPException(400, "不能移动到自己的子分组下")
                cur = db.get_group(cur["parent_id"], uid)
            if pg["platform"] != g["platform"]:
                raise HTTPException(400, "跨平台移动分组暂不支持")
        db.move_group(gid, uid, parent)
    return {"group": db.get_group(gid, uid)}


@router.delete("/group/{gid}")
async def remove_group(gid: str, user=Depends(require_user)):
    uid = user["id"]
    g = db.get_group(gid, uid)
    if not g:
        raise HTTPException(404, "分组不存在")
    db.delete_group(gid, uid)
    return {"ok": True}


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------
@router.patch("/account/{aid}")
async def update_account(aid: str, body: dict, user=Depends(require_user)):
    uid = user["id"]
    a = db.get_account(aid, uid)
    if not a:
        raise HTTPException(404, "账号不存在")
    fields = {}
    if "name" in body:
        name = str(body["name"]).strip()
        if not name:
            raise HTTPException(400, "账号名称不能为空")
        fields["name"] = name
    if "enabled" in body:
        fields["enabled"] = 1 if body["enabled"] else 0
    if "proxy_enabled" in body:
        fields["proxy_enabled"] = 1 if body["proxy_enabled"] else 0
    if "use_first" in body:
        fields["use_first"] = 1 if body["use_first"] else 0
    if "group_id" in body:
        gid = body["group_id"]
        if gid in (None, "") or str(gid).startswith("root:"):
            if str(gid).startswith("root:") and gid != f"root:{a['platform']}":
                raise HTTPException(400, "不能移动到其他平台根")
            fields["group_id"] = f"root:{a['platform']}"
        else:
            g = db.get_group(gid, uid)
            if not g:
                raise HTTPException(404, "目标分组不存在")
            if g["platform"] != a["platform"]:
                raise HTTPException(400, "账号不能跨平台移动")
            fields["group_id"] = gid
    if fields:
        db.update_account(aid, uid, **fields)
    return {"account": _account_view(db.get_account(aid, uid))}


@router.delete("/account/{aid}")
async def remove_account(aid: str, user=Depends(require_user)):
    uid = user["id"]
    a = db.get_account(aid, uid)
    if not a:
        raise HTTPException(404, "账号不存在")
    db.delete_account(aid, uid)
    return {"ok": True}
