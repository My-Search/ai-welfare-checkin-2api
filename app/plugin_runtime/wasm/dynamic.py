"""把已启用的 Agent2API WASM provider 映射成一等平台插件。

与 ``magpie/dynamic.py`` 同构：每个 provider → ``wasm-<provider>`` 平台，账号树 /
添加账号 / 额度卡 / 反代前缀全部复用既有设施。执行层是 ``wasm/runtime.py``
的 Node sidecar（本仓库自研），插件只拿到核心 ABI 子集。
"""
from ..dynamic import (
    ProviderPlatform, brand_logo, platform_key as _platform_key,
    spec_fields, unique_platform_key,
)
from ..kinds import RUNTIME_WASM
from . import credentials, registry
from .runtime import runtime

_ADD_ORDER_BASE = 900


def _descriptor() -> ProviderPlatform:
    return ProviderPlatform(
        runtime=RUNTIME_WASM,
        prefix="wasm-",
        key_initial="w",
        add_order=_ADD_ORDER_BASE,
        client_class="app.plugin_runtime.wasm.bridge:WasmClient",
        proxy_module="app.plugin_runtime.wasm.bridge",
        credit_parser="app.plugin_runtime.wasm.bridge:parse_usage",
        account_view="app.plugin_runtime.wasm.bridge:account_view",
        uid_extractor="app.plugin_runtime.wasm.bridge:uid_of",
        classify_extra="app.plugin_runtime.wasm.bridge:classify_extra",
        credential_normalizer="app.plugin_runtime.wasm.credentials:decorate",
        credential_validator="app.plugin_runtime.wasm.credentials:has_primary",
        credential_identity_keys=credentials.IDENTITY_KEYS,
        auth_type="wasm",
        glyph="cpu",
    )


def platform_key(provider: str) -> str:
    """provider id → 平台 key（备份识别等离线场景用）。"""
    return _platform_key(_descriptor(), provider)


def build_specs(existing_keys) -> list:
    """读取已启用的 wasm 插件记录 → ``PlatformSpec`` 列表。"""
    from ...platforms._registry import PlatformSpec

    descriptor = _descriptor()
    used = set(existing_keys or ())
    caps_by_provider = runtime.runtime_capabilities()
    specs = []
    index = 0
    for record in registry.list_installed():
        if not record.get("enabled", True):
            continue
        provider = str(record.get("provider") or "").strip()
        if not provider:
            continue
        key = unique_platform_key(descriptor, provider, used)
        if not key:
            continue
        caps = caps_by_provider.get(provider) or set()
        label = str(record.get("label") or record.get("name") or provider).strip()
        label = f"{label}（WASM）"
        fields = spec_fields(
            descriptor,
            provider=provider,
            plugin_id=str(record.get("id") or ""),
            plugin_title=str(record.get("label") or ""),
            label=label,
            has_checkin="checkin" in caps,
            has_claims="claims" in caps,
            logo=brand_logo(record, provider),
            auth_hint=(f"该平台由 Agent2Providers WASM 插件 "
                       f"<code>{record.get('id')}</code> 提供。登录方式由插件声明；"
                       "也可以直接粘贴插件原生凭据。"),
            reauth_hint=("重新鉴权会覆盖该账号的凭证，不会新建账号，"
                         "原分组、备注名与启用状态均保留。"),
            paste_tip=("也可以直接粘贴该 provider 的原生凭据（JSON，或裸 Token / "
                       "整段 Cookie），保存前交给插件做 <code>account.normalize</code> "
                       "校验。"),
            paste_placeholder='{"type":"oauth","access":"…"} 或裸 Token / Cookie',
            paste_check="/api/accounts/probe",
            extra={},
        )
        fields["key"] = key
        fields["add_order"] = _ADD_ORDER_BASE + index
        specs.append(PlatformSpec(**fields))
        index += 1
    return specs