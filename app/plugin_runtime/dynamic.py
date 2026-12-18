"""插件 provider → ``PlatformSpec`` 构造器（Magpie 运行时）。

各运行时之间的差异只有：平台前缀、logo 判定文本、鉴权/粘贴文案、``extra`` 标记。
其余字段与构造顺序完全一致，集中在这里便于复用。
"""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderPlatform:
    """一个运行时映射成平台时的静态描述。"""

    runtime: str
    prefix: str               # "magpie-"
    key_initial: str          # provider 以数字开头时的合法前缀（"p"）
    add_order: int
    client_class: str
    proxy_module: str
    credit_parser: str
    account_view: str
    uid_extractor: str
    classify_extra: str
    credential_normalizer: str
    credential_validator: str
    credential_identity_keys: tuple[str, ...]
    auth_type: str
    glyph: str


#: provider / 标题关键字 → 已有品牌图标（static/logos/）。
BRAND_LOGOS = (
    ("minimax", "minimax.svg"),
    ("trae", "trae.svg"),
    ("zcode", "zcode.svg"),
    ("opencode", "opencode.svg"),
    ("autoclaw", "autoclaw.png"),
    ("deveco", "deveco.svg"),
    ("qoder", "qoder.svg"),
    ("raccoon", "raccoon.png"),
    ("workbuddy-intl", "workbuddy-intl.svg"),
    ("workbuddy", "workbuddy.svg"),
    ("dumate", "dumate.svg"),
    ("loomy", "loomy.png"),
    ("officeace", "officeace.png"),
    ("codearts", "codearts.png"),
)


def brand_logo(record: dict, provider: str) -> str:
    """按 provider / 标题关键字匹配已有品牌图标；未命中用 glyph 兜底。

    先只按 provider id 匹配，再用插件显示标题（title / label）兜底；
    不能把包名（record["name"]）纳入匹配——社区插件包名统一是
    ``@magpie-community/opencode-<品牌>-auth``，含 "opencode" 字样，
    会让排在后面的 autoclaw / workbuddy 等全被误判成 opencode.svg。
    """
    provider_text = str(provider or "").lower()
    for needle, logo in BRAND_LOGOS:
        if needle in provider_text:
            return logo
    title_text = " ".join((
        str(record.get("title") or ""),
        str(record.get("label") or ""),
    )).lower()
    for needle, logo in BRAND_LOGOS:
        if needle in title_text:
            return logo
    return ""


def platform_key(descriptor: ProviderPlatform, provider: str) -> str:
    """provider id → 合法平台 key（``^[a-z][a-z0-9_-]*$``）。"""
    text = re.sub(r"[^a-z0-9_-]+", "-", str(provider or "").lower()).strip("-")
    if not text:
        return ""
    if not text[0].isalpha():
        text = f"{descriptor.key_initial}-{text}"
    return (descriptor.prefix + text)[:48].rstrip("-_")


def unique_platform_key(descriptor: ProviderPlatform, provider: str,
                        used: set[str]) -> str:
    base = platform_key(descriptor, provider)
    if not base:
        return ""
    key = base
    suffix = 2
    while key in used:
        key = f"{base}-{suffix}"
        suffix += 1
    used.add(key)
    return key


def spec_fields(descriptor: ProviderPlatform, *, provider: str, plugin_id: str,
                plugin_title: str, label: str, has_checkin: bool,
                has_claims: bool, logo: str, auth_hint: str, reauth_hint: str,
                paste_tip: str, paste_placeholder: str, paste_check: str,
                extra: dict, name_prefix: str = "") -> dict:
    """构造 ``PlatformSpec`` 的关键字参数（与运行时无关的部分）。"""
    from ..platforms._registry import AuthFlow, PasteSpec, QuotaSpec

    merged_extra = {
        "pluginRuntime": descriptor.runtime,
        "pluginId": plugin_id,
        "pluginTitle": plugin_title,
        "pluginProvider": provider,
        "claims": has_claims,
        **extra,
    }
    return {
        "key": "",  # 调用方填
        "label": label,
        "name_prefix": name_prefix or label,
        "add_order": descriptor.add_order,
        "addable": True,
        "has_checkin": has_checkin,
        "renewable": False,
        "token_field": "accessToken",
        "credential_display": "mask_token",
        "client_class": descriptor.client_class,
        "proxy_module": descriptor.proxy_module,
        "credit_parser": descriptor.credit_parser,
        "account_view_hook": descriptor.account_view,
        "uid_extractor": descriptor.uid_extractor,
        "classify_extra": descriptor.classify_extra,
        "credential_normalizer": descriptor.credential_normalizer,
        "credential_validator": descriptor.credential_validator,
        "credential_identity_keys": descriptor.credential_identity_keys,
        "models_fetch": "client",
        "quota": QuotaSpec(evidence="parsed"),
        "auth": AuthFlow(type=descriptor.auth_type, hint=auth_hint,
                         reauth_hint=reauth_hint),
        "paste": PasteSpec(enabled=True, tip=paste_tip,
                           placeholder=paste_placeholder,
                           token_field="accessToken",
                           check=paste_check),
        "glyph": descriptor.glyph,
        "logo": logo,
        "backup_export": "app.plugin_runtime.backup:export",
        "backup_import": "app.plugin_runtime.backup:import_",
        "backup_bare": "app.plugin_runtime.backup:bare",
        "backup_guess": "app.plugin_runtime.backup:guess",
        "credential_fingerprint": "app.plugin_runtime.backup:fingerprint",
        "extra": merged_extra,
    }