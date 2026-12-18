"""把已启用的 Magpie provider 映射成一等平台插件。

每个 provider → 一个 ``magpie-<provider>`` 平台：账号树 / 添加账号 / 额度卡 /
反代前缀全部复用既有设施。执行层是 ``magpie/runtime.py`` 的 sidecar；本模块只
生成声明式 ``PlatformSpec``，不 import 运行时。
"""
from ..dynamic import (
    ProviderPlatform, brand_logo, platform_key as _platform_key,
    spec_fields, unique_platform_key,
)
from ..kinds import RUNTIME_MAGPIE
from . import credentials, registry

_ADD_ORDER_BASE = 700


def _descriptor() -> ProviderPlatform:
    return ProviderPlatform(
        runtime=RUNTIME_MAGPIE,
        prefix="magpie-",
        key_initial="p",
        add_order=_ADD_ORDER_BASE,
        client_class="app.plugin_runtime.magpie.bridge:MagpieClient",
        proxy_module="app.plugin_runtime.magpie.bridge",
        credit_parser="app.plugin_runtime.magpie.bridge:parse_usage",
        account_view="app.plugin_runtime.magpie.bridge:account_view",
        uid_extractor="app.plugin_runtime.magpie.bridge:uid_of",
        classify_extra="app.plugin_runtime.magpie.bridge:classify_extra",
        credential_normalizer="app.plugin_runtime.magpie.credentials:decorate",
        credential_validator="app.plugin_runtime.magpie.credentials:has_primary",
        credential_identity_keys=credentials.IDENTITY_KEYS,
        auth_type="magpie",
        glyph="sparkle",
    )


def platform_key(provider: str) -> str:
    """provider id → 平台 key（备份识别等离线场景用）。"""
    return _platform_key(_descriptor(), provider)


def _label_of(title: str, provider: str, multi: bool) -> str:
    title = str(title or provider).strip()
    return f"{title} · {provider}（Magpie）" if multi else f"{title}（Magpie）"


def build_specs(existing_keys) -> list:
    """读取已启用的 Magpie 记录 → ``PlatformSpec`` 列表。"""
    from ...platforms._registry import PlatformSpec

    descriptor = _descriptor()
    used = set(existing_keys or ())
    specs = []
    index = 0
    for record in registry.list_installed():
        if not record.get("enabled", True):
            continue
        if record.get("runtime") != RUNTIME_MAGPIE:
            continue
        providers = [str(p).strip() for p in (record.get("providers") or [])
                     if isinstance(p, str) and p.strip()]
        multi = len(providers) > 1
        for provider in providers:
            key = unique_platform_key(descriptor, provider, used)
            if not key:
                continue
            label = _label_of(record.get("title") or record.get("name"),
                              provider, multi)
            has_checkin = "checkin" in (record.get("capabilities") or [])
            fields = spec_fields(
                descriptor,
                provider=provider,
                plugin_id=str(record.get("id") or ""),
                plugin_title=str(record.get("title") or ""),
                label=label,
                has_checkin=has_checkin,
                has_claims="claims" in (record.get("capabilities") or []),
                logo=brand_logo(record, provider),
                auth_hint=("该平台由 Magpie 社区插件提供。选择插件声明的鉴权方式"
                           "（API Key 或 OAuth）后即可添加账号；同一 provider 可以"
                           "添加多个账号。"),
                reauth_hint=("重新鉴权会覆盖该账号在本地运行时的凭据，"
                             "保留名称、分组与启用状态。"),
                paste_tip=("也可以直接粘贴插件鉴权 JSON（如 "
                           "<code>{\"type\":\"api\",\"key\":\"...\",\"metadata\":{...}}"
                           "</code>）或裸 API Key；保存前会在运行时登记到该账号。"),
                paste_placeholder='{"type":"api","key":"..."} 或裸 API Key',
                paste_check="",
                extra={},
                # 备注名默认前缀用短 provider id（如 workbuddy-），不用完整
                # 展示名：自动补全「前缀 + 36 位 UUID」会超过后端 64 字符上限，
                # 保存账号直接被拒（账号名称过长）。
                name_prefix=provider,
            )
            fields["key"] = key
            fields["add_order"] = _ADD_ORDER_BASE + index
            specs.append(PlatformSpec(**fields))
            index += 1
    return specs