"""平台清单（无账号虚拟平台）。

免费层按客户端指纹校验，不走账号池（pool 的 VIRTUAL_ACCOUNTS 由本 spec 的
``virtual`` 标志生成）。刻意不进冷却消除选项与添加账号入口。
"""
from .. import PlatformSpec

SPEC = PlatformSpec(
    key="opencode-zen",
    version="1.0.0",
    label="OpenCode Zen",
    name_prefix="OpenCode Zen",
    aliases=("zen", "opencode"),
    backup_provider="opencode-zen",
    logo="opencode.svg",
    add_order=900,
    addable=False,
    has_checkin=False,
    virtual=True,
    supports_cooldown_clear=False,
    proxy_module="app.platforms.zen.proxy",
    models_fetch="keyless:app.platforms.zen.proxy:fetch_models",
    context_fallback_env="PROXY_ZEN_CONTEXT_LENGTH",
    static_models=(
        "mimo-v2.6-flash-free", "mimo-v2.5-free", "deepseek-v4-flash-free",
        "jev-1.13-free", "ling-3.0-flash-fin-free", "nemotron-3-ultra-free",
        "nemotron-3.5-lightning-free", "muse-spark-1.2-contributor-free",
        "muse-spark-1.3-contributor-free",
    ),
)
