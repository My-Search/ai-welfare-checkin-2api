"""平台注册表门面：固定平台的唯一清单来源。

用法（全部经本模块，不再各自维护平台元组/字典）：
    from app.platforms import all_platforms, get, resolve_alias

- ``all_platforms()``        → [Platform]（按 spec.add_order 排序）
- ``get(key)``               → Platform | None
- ``resolve_alias(prefix)``  → Platform | None（含 key 本身）
- ``addable()``              → 可添加账号的平台
- ``meta()``                 → /api/platforms/meta 的载荷

``custom:<id>`` 动态平台不在此表（见 services/providers.py）。
"""
from importlib import import_module
from threading import RLock
from weakref import WeakKeyDictionary

from ._registry import (  # noqa: F401
    AuthFlow, CallbackRoute, PasteSpec, Platform, PlatformSpec, QuotaSpec,
    reset_cache,
)


def available_platforms() -> list[Platform]:
    """全部**可安装**的平台包（插件中心清单的来源）。"""
    from ._registry import _all
    return sorted(_all().values(), key=lambda p: p.spec.add_order)


def all_platforms() -> list[Platform]:
    """已**安装**的平台（插件中心启用集；树/反代/路由均只含这些）。"""
    from . import installed
    chosen = set(installed.load_installed() or [])
    return sorted((p for p in available_platforms() if p.key in chosen),
                  key=lambda p: p.spec.add_order)


def get(key: str) -> Platform | None:
    """已安装平台查找；未安装（含 custom:<id> 之外的任意串）返回 None。"""
    key = str(key or "")
    for p in all_platforms():
        if p.key == key:
            return p
    return None


def available(key: str) -> Platform | None:
    """可用平台查找（不论是否安装）——备份识别等离线场景用。"""
    from ._registry import _all
    return _all().get(str(key or ""))


def install(key: str) -> bool:
    from . import installed
    if available(key) is None:
        return False
    installed.add(key)
    return True


def uninstall(key: str) -> bool:
    from . import installed
    return installed.remove(key)


def require(key: str) -> Platform:
    p = get(key)
    if p is None:
        raise KeyError(f"未注册的平台: {key}")
    return p


def keys() -> list[str]:
    return [p.key for p in all_platforms()]


#: app → {平台 key: 上一次挂载到 app 的路由对象列表}
_mounted_routers: WeakKeyDictionary = WeakKeyDictionary()
_mounted_lock = RLock()


def _installed_guard(key: str):
    """平台自有路由的统一依赖：平台已卸载/未安装时请求直接 404。"""
    from fastapi import HTTPException

    def guard() -> None:
        if get(key) is None:
            raise HTTPException(404, f"平台 {key} 未安装")

    return guard


def mount_routers(app, p, *, force: bool = False) -> None:
    """把平台自有 APIRouter 挂载到运行中的 app（启动期、安装期与更新期共用）。

    安装插件后无需重启即可生效。同一平台重复挂载默认幂等跳过；插件被独立
    更新（覆盖包 / 外部覆盖）传 ``force=True``：先摘掉上一次挂的路由对象
    再按新代码重挂，避免 handler 仍指向旧模块。卸载后路由保留到重启，但统一
    依赖会在平台不在启用清单时返回 404，handler 不会继续对外提供服务。
    """
    with _mounted_lock:
        mounted = _mounted_routers.setdefault(app, {})
        if p.key in mounted and not force:
            return
        if p.key in mounted:
            old_ids = {id(r) for r in mounted.pop(p.key)}
            app.router.routes[:] = [r for r in app.router.routes
                                    if id(r) not in old_ids]
        guard = _installed_guard(p.key)
        from fastapi import Depends
        start = len(app.router.routes)
        for mod in p.spec.routers:
            app.include_router(p.resolve(f"{mod}:router"),
                               dependencies=[Depends(guard)])
        mounted[p.key] = list(app.router.routes[start:])


def resolve_alias(prefix: str) -> Platform | None:
    """路由前缀 → **已安装**平台（key 命中或 aliases 命中，大小写不敏感）。"""
    low = str(prefix or "").strip().lower()
    if not low:
        return None
    for p in all_platforms():
        if p.key.lower() == low or low in (a.lower() for a in p.spec.aliases):
            return p
    return None


def addable() -> list[Platform]:
    return [p for p in all_platforms() if p.spec.addable]


def provider_name(key: str) -> str:
    """平台 → 9router 备份 provider 名（spec.backup_provider，缺省 key 本身）。"""
    p = available(key)
    return (p.spec.backup_provider or key) if p else key


def platform_from_provider(name: str) -> str | None:
    """9router provider 名（含别名）→ 平台 key；未识别返回 None。"""
    low = str(name or "").strip().lower()
    if not low:
        return None
    for p in available_platforms():
        if p.key.lower() == low or low in (a.lower() for a in p.spec.backup_aliases):
            return p.key
    return None


def credential_fingerprint(platform: str, credentials) -> str:
    """凭证指纹：平台声明了 ``credential_fingerprint`` 钩子就用它。

    外部平台插件的凭证可能是私有结构，标准 ``accessToken`` / ``refreshToken``
    槽位装不下真正的登录态；只按这两个字段哈希会让「换了凭证」看起来没变
    （额度失效重试、WebDAV 同步的凭证合并都会误判）。
    """
    from .base import credential_fingerprint as default
    p = available(platform)
    hook = getattr(p, "credential_fingerprint", None) if p is not None else None
    if hook is not None:
        try:
            return str(hook(credentials))
        except Exception:  # noqa: BLE001 - 钩子异常回退默认指纹
            pass
    return default(credentials)


def addable_keys() -> list[str]:
    return [p.key for p in addable()]


def virtual_platforms() -> list[Platform]:
    return [p for p in all_platforms() if p.spec.virtual]


def callback_routes() -> list[tuple[Platform, CallbackRoute]]:
    out = []
    for p in all_platforms():
        if p.spec.callback_route:
            out.append((p, p.spec.callback_route))
    return out


def meta() -> list[dict]:
    """/api/platforms/meta 载荷：前端通用渲染的唯一数据源。"""
    out = []
    for p in all_platforms():
        s = p.spec
        item = {
            "key": s.key,
            "label": s.label,
            "installed": True,
            "logo": p.logo_url,
            "glyph": s.glyph,
            "namePrefix": s.name_prefix or s.label,
            "aliases": list(s.aliases),
            "order": s.add_order,
            "addable": s.addable,
            "hasCheckin": s.has_checkin,
            "renewable": s.renewable,
            "tokenField": s.token_field,
            "credentialDisplay": s.credential_display,
            "channels": list(s.channels),
            "maxConcurrency": max(0, int(s.max_concurrency or 0)),
            "quota": {
                "tokensPerCredit": s.quota.tokens_per_credit or None,
                "unitHint": s.quota.unit_hint,
                "evidence": s.quota.evidence,
            },
            "auth": None,
            "paste": None,
            "extra": dict(s.extra or {}),
        }
        if s.auth:
            item["auth"] = {
                "type": s.auth.type,
                "start": s.auth.start,
                "poll": s.auth.poll,
                "interval": s.auth.interval,
                "urlField": s.auth.url_field,
                "hint": s.auth.hint,
                "reauthHint": s.auth.reauth_hint,
                "manual": s.auth.manual,
                "callbackPaste": s.auth.callback_paste or None,
                "slowPrepare": s.auth.slow_prepare,
                "captcha": s.auth.captcha,
                "vendor": s.auth.vendor or None,
                "sms": s.auth.sms or None,
                "prestart": s.auth.prestart or None,
            }
        if s.paste and s.paste.enabled:
            item["paste"] = {
                "tip": s.paste.tip,
                "placeholder": s.paste.placeholder,
                "tokenField": s.paste.token_field,
                "check": s.paste.check,
            }
        out.append(item)
    return out


def validate() -> list[str]:
    """启动期自检：别名冲突 / 必填钩子缺失。返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    seen_alias: dict[str, str] = {}
    for p in all_platforms():
        s = p.spec
        for a in (s.key, *s.aliases):
            low = a.lower()
            if low in seen_alias and seen_alias[low] != s.key:
                problems.append(f"别名冲突: {a} 同时属于 {seen_alias[low]} 与 {s.key}")
            seen_alias.setdefault(low, s.key)
        if not s.virtual:
            if not s.client_class:
                problems.append(f"{s.key}: 非 virtual 平台缺少 client_class")
            if not s.credit_parser:
                problems.append(f"{s.key}: 缺少 credit_parser")
            if s.has_checkin and not s.token_field:
                problems.append(f"{s.key}: 缺少 token_field")
        if s.addable and s.auth is None and not (s.paste and s.paste.enabled):
            problems.append(f"{s.key}: addable 平台需要 auth 或 paste 之一")
        for dotted in (s.client_class, s.credit_parser,
                       s.account_view_hook, s.uid_extractor,
                       s.post_process_models, s.context_hook,
                       s.backup_export, s.backup_import, s.backup_bare,
                       s.backup_guess, s.credential_normalizer,
                       s.credential_validator, s.credential_fingerprint):
            if dotted and ":" not in dotted:
                problems.append(f"{s.key}: 钩子 {dotted} 必须是 'pkg.mod:attr' 点路径")
        # proxy_module / routers 是模块路径（无 attr），单独校验可导入
        for mod_dotted in (s.proxy_module, *s.routers):
            if not mod_dotted:
                continue
            try:
                import_module(mod_dotted)
            except Exception as e:
                problems.append(f"{s.key}: 模块 {mod_dotted} 不可导入: {e}")
    return problems
