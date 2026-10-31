"""国际版动态模型清单清洗 + 静态表合并（原 catalog._curate_intl_models/_merge_intl_static）。

上游窄端点（CLI 面向）会**漏模型**：实测 18 条里没有 deepseek-v4.1-flash /
gpt-6-astra / grok-4.7 / kimi-k2.8-preview，而这些在桌面端目录里是有的——
所以「有 live 就完全不用静态表」是错的：必须以静态表为底，live 拿到的
倍率/窗口/名称逐字段覆盖，live 独有的新模型再追加在后面（上游上新不发版
也能进 /v1/models）。
"""
from .spec import SPEC

# 国际版动态清单的清洗规则。上游窄端点会把桌面端的**档位别名**当模型下发
# （Auto/Fast/Balanced/Primary/Deep），它们不是可长期依赖的模型身份，
# 与补全通道、专线变体一并剔除。
_ALIAS_MODELS = frozenset({
    "default-model", "fast-model", "balanced-model", "primary-model",
    "deep-model", "auto",
})
_NON_CHAT_PREFIXES = ("codewise-", "completion-")
_NON_CHAT_SUFFIXES = ("-image-alpha", "-image-alpha-edit", "-taco-completion")
_VARIANT_SUFFIXES = ("-sg", "-x")


def _curate(models: list[dict]) -> list[dict]:
    out = []
    for m in models:
        mid = str((m or {}).get("id") or "").strip()
        if not mid or mid.lower() in _ALIAS_MODELS:
            continue
        low = mid.lower()
        if low.startswith(_NON_CHAT_PREFIXES):
            continue
        if low.endswith(_NON_CHAT_SUFFIXES) or low.endswith(_VARIANT_SUFFIXES):
            continue
        out.append(m)
    return out


def curate_and_merge(live: list[dict]) -> list[dict]:
    """静态表打底 + live 元数据覆盖 + 追加 live 独有模型。"""
    live_by_id: dict[str, dict] = {}
    for m in live:
        mid = str((m or {}).get("id") or "").strip()
        if mid and mid not in live_by_id:
            live_by_id[mid] = m
    out = []
    for mid in SPEC.static_models:
        entry = dict(live_by_id.get(mid) or {})
        entry["id"] = mid          # live 缺该模型时只剩 id（名称留空由前端回落显示 ID）
        out.append(entry)
    seen = set(SPEC.static_models)
    for m in live:
        mid = str((m or {}).get("id") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(m)
    return out
