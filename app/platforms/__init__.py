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

from ._registry import (  # noqa: F401
    AuthFlow, CallbackRoute, PasteSpec, Platform, PlatformSpec, QuotaSpec,
    reset_cache,
)


def all_platforms() -> list[Platform]:
    from ._registry import _all
    return sorted(_all().values(), key=lambda p: p.spec.add_order)


def get(key: str) -> Platform | None:
    from ._registry import _all
    return _all().get(str(key or ""))


def require(key: str) -> Platform:
    p = get(key)
    if p is None:
        raise KeyError(f"未注册的平台: {key}")
    return p


def keys() -> list[str]:
    return [p.key for p in all_platforms()]


def resolve_alias(prefix: str) -> Platform | None:
    """路由前缀 → 平台（key 命中或 aliases 命中，大小写不敏感）。"""
    low = str(prefix or "").strip().lower()
    if not low:
        return None
    for p in all_platforms():
        if p.key.lower() == low or low in (a.lower() for a in p.spec.aliases):
            return p
    return None


def addable() -> list[Platform]:
    return [p for p in all_platforms() if p.spec.addable]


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
            "logo": s.logo,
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
                       s.backup_guess):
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
