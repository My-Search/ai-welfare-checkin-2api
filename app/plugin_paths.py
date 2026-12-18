"""插件子系统落盘路径（市场目录 / Magpie 运行时）。

所有路径都从 ``config.PLUGIN_MARKET_DIR`` 派生，市场、运行时与测试共用同一份
定义，不再各自拼 ``root / "magpie" / ...``。
"""
from pathlib import Path

from . import config


def root_dir() -> Path:
    path = Path(config.PLUGIN_MARKET_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir() -> Path:
    path = root_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Magpie
# ---------------------------------------------------------------------------
def magpie_dir() -> Path:
    path = root_dir() / "magpie"
    path.mkdir(parents=True, exist_ok=True)
    return path


def magpie_plugins_dir() -> Path:
    path = magpie_dir() / "plugins"
    path.mkdir(parents=True, exist_ok=True)
    return path


def magpie_registry_path() -> Path:
    return root_dir() / "registry.json"


def magpie_auth_path() -> Path:
    return magpie_dir() / "auth.json"


def magpie_gateway_path() -> Path:
    return root_dir() / "gateway.json"


def magpie_provider_options_path() -> Path:
    return root_dir() / "provider_options.json"


def magpie_log_path() -> Path:
    return root_dir() / "magpie-runtime.log"