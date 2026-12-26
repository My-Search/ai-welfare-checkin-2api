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

from .. import db, platforms as platform_registry
from ..core.auth import require_user
from ..services import account_prepare, platform_order, providers, quota_service
from ..services.proxy import catalog, pool as proxy_pool

router = APIRouter(prefix="/api/tree", dependencies=[Depends(require_user)])

def _user_platforms(user_id: str) -> tuple[str, ...]:
    """固定平台 + 该用户的自定义提供商平台（树根与平台校验的唯一来源）。"""
    return tuple(platform_registry.keys()) + tuple(providers.user_platform_ids(user_id))


def _assert_platform(user_id: str, platform: str) -> None:
    if platform not in _user_platforms(user_id):
        raise HTTPException(400, f"不支持的平台: {platform}")


def _platform_root_name(user_id: str, platform: str) -> str:
    if providers.is_custom(platform):
        return providers.label_of(user_id, platform)
    return catalog.platform_label(user_id, platform)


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
        # 账号级并发上限：NULL=跟随平台插件默认，0=不限，>0=硬上限。
        # effective 为调度实际采用值，default 是插件声明的默认值（前端做占位提示）。
        "max_concurrency": a.get("max_concurrency"),
        "max_concurrency_effective": proxy_pool.max_concurrency_of_account(a),
        "max_concurrency_default": proxy_pool.max_concurrency_of(a["platform"]),
        "created_at": a["created_at"],
        "last_checkin_at": a["last_checkin_at"],
        "last_status": a["last_status"],
        "last_credits": a["last_credits"],
        # 真实成败布尔：前端据此上色，不按文案关键字猜（各平台文案不含统一关键字，
        # 如国际版「每日活跃完成（网页通道 N 段输出）」）。旧数据为 NULL；
        # 与 enabled 同约定转真布尔，别把 SQLite 的 0/1 原样丢给前端。
        "last_ok": None if a.get("last_ok") is None else bool(a["last_ok"]),
        # 新增账号的首次签到/额度刷新仍在进行：前端显示「正在进行签到和刷新…」，
        # 不展示「未查询额度 / 未签到」这类容易误导的中间态。
        "preparing": account_prepare.is_preparing(a["id"]),
    }
    p = platform_registry.get(a["platform"])
    hook = p.account_view_hook if p else None
    if hook is not None:
        # 平台特有凭证展示（trae 设备号 / qoder 掩码 / zcode 到期 / 通用 token 掩码）
        view.update(hook(a) or {})
    elif providers.is_custom(a["platform"]):
        # 自定义提供商：API Key 掩码（不过期，无到期时间）
        from ..platforms.base import mask_secret
        view["token_masked"] = mask_secret(_cred_of(a).get("apiKey") or "")
    # 反代运行态（与反代页 /api/proxy/status 同源）：healthy/cooling/disabled/in_flight
    # 带 platform：Trae 有 solo + work 两池，状态展示需按双通道判定「部分冷却」；
    # 并发上限取账号级配置优先、插件默认兜底（>0 时前端显示「并发满」徽章）
    view["proxy"] = proxy_pool.account_state(a["id"], platform=a["platform"])
    view["proxy"]["max_concurrency"] = proxy_pool.max_concurrency_of_account(a)
    view["proxy"]["max_concurrency_default"] = proxy_pool.max_concurrency_of(
        a["platform"])
    view.update(quota_service.account_quota_view(a))
    return view


def _build_platform_tree(user_id: str, platform: str, priority: int = 0) -> dict:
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
        # 优先级 1 = 最高（拖拽顺序即优先级）。
        "priority": priority,
        "children": root_children,
    }


@router.get("")
async def get_tree(user=Depends(require_user)):
    # 额度自动刷新：无需手动触发（防抖限流在服务端，按用户独立计时）
    try:
        quota_service.ensure_auto_refresh(user["id"])
    except Exception:
        pass
    ordered = platform_order.ordered(user["id"], _user_platforms(user["id"]))
    return {"platforms": [_build_platform_tree(user["id"], p, idx + 1)
                          for idx, p in enumerate(ordered)]}


@router.post("/platforms/reorder")
async def reorder_platforms(body: dict, user=Depends(require_user)):
    """拖拽平台根重排优先级：``ids`` 为全量平台串，顺序即优先级（首个最高）。"""
    raw = body.get("ids")
    if not isinstance(raw, list):
        raise HTTPException(400, "ids 应为数组")
    ids = [str(x) for x in raw]
    visible = set(_user_platforms(user["id"]))
    unknown = [p for p in ids if p not in visible]
    if unknown:
        raise HTTPException(400, f"未知平台：{'、'.join(unknown)}")
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "ids 不能重复")
    platform_order.save(user["id"], ids)
    return {"ok": True}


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
    if "max_concurrency" in body:
        try:
            fields["max_concurrency"] = proxy_pool.parse_account_concurrency(
                body["max_concurrency"])
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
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
