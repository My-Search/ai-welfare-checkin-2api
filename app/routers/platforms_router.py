"""平台清单元数据：前端通用渲染的唯一数据源（manifest）。

``GET /api/platforms/meta`` 返回固定平台 + （无）自定义提供商的渲染契约：
标签/排序/logo/鉴权流描述/粘贴字段/凭证展示方式/特例标志。前端启动时拉取
一次，不再硬编码任何平台清单。
"""
from fastapi import APIRouter, Depends, HTTPException

from .. import db
from .. import platforms as platform_registry
from ..core.auth import require_user
from ..services import providers

router = APIRouter(prefix="/api/platforms", dependencies=[Depends(require_user)])


@router.get("/center")
async def plugin_center(user=Depends(require_user)):
    """插件中心：全部可用平台包 + 安装状态 + 账号占用（卸载守卫用）。"""
    from .. import platforms as registry
    from ..platforms import installed as installed_store

    chosen = set(installed_store.load_installed() or [])
    items = []
    for p in registry.available_platforms():
        count = sum(1 for a in db.list_accounts(user["id"])
                    if a.get("platform") == p.key)
        items.append({
            "key": p.key,
            "label": p.label,
            "logo": p.spec.logo,
            "glyph": p.spec.glyph,
            "installed": p.key in chosen,
            "hasCheckin": p.spec.has_checkin,
            "accounts": count,
            "authType": (p.spec.auth.type if p.spec.auth else "paste-only"),
        })
    return {"plugins": items}


@router.post("/center/{key}/install")
async def install_plugin(key: str, user=Depends(require_user)):
    from .. import platforms as registry

    if registry.available(key) is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    registry.install(key)
    return {"ok": True, "installed": registry.keys()}


@router.post("/center/{key}/uninstall")
async def uninstall_plugin(key: str, user=Depends(require_user)):
    from .. import platforms as registry

    if registry.available(key) is None:
        raise HTTPException(404, f"没有名为 {key} 的平台插件")
    if registry.get(key) is None:
        return {"ok": True, "installed": registry.keys()}
    count = sum(1 for a in db.list_accounts(user["id"])
                if a.get("platform") == key)
    if count:
        raise HTTPException(409, f"该平台下仍有 {count} 个账号，请先删除账号再卸载")
    registry.uninstall(key)
    return {"ok": True, "installed": registry.keys()}


@router.get("/meta")
async def platforms_meta(user=Depends(require_user)):
    """固定平台（注册表）+ 当前用户的自定义提供商（custom:<id>）渲染契约。

    custom 平台的 auth.type 为 ``paste-only``（粘贴 Key，check-key 测活），
    其余字段与固定平台同构，前端一套代码渲染两种来源。
    """
    items = platform_registry.meta()
    # opencode-zen 等无账号平台不进添加入口，但树/目录仍需其 label —— 保留全部
    for p in providers.list_providers(user["id"]):
        items.append({
            "key": p["platform"],
            "label": p["name"],
            "namePrefix": p["name"],
            "aliases": [],
            "order": 5,
            "addable": True,
            "hasCheckin": False,
            "renewable": False,
            "tokenField": "apiKey",
            "credentialDisplay": "api_key",
            "channels": ["solo"],
            "quota": None,
            "auth": {"type": "paste-only"},
            "paste": {
                "tip": "直接粘贴该提供商的 API Key（Bearer 鉴权），保存时会先请求 "
                       "<code>{baseUrl}/models</code> 校验连通性。"
                       "<br>支持裸 Key、逐行 <code>apiKey=值</code>，或整段 JSON。",
                "placeholder": "sk-...（API Key）或 apiKey=...",
                "tokenField": "apiKey",
            },
            "extra": {"customProvider": True, "providerId": p["id"]},
        })
    return {"platforms": items}
