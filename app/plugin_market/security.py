"""插件下载的可信域名与受控下载入口。"""
from urllib.parse import urlsplit

from .. import config
from ..core.download import DownloadError, check_url, download

UA = "ai-welfare-checkin-plugin-market/1.0"
TRUSTED_HOSTS = {
    "raw.githubusercontent.com",
    "github.com",
    "codeload.github.com",
    "api.github.com",
    "cdn.agent2api.dev",
    "agent2api.dev",
}


def trusted_hosts() -> set[str]:
    """受信下载域名：固定清单 + 配置的 npm registry 主机（指向镜像时才不同）。"""
    registry = urlsplit(config.PLUGIN_MARKET_NPM_REGISTRY).hostname or ""
    return TRUSTED_HOSTS | {registry.lower()}


def trusted_url(url: str) -> str:
    return check_url(url, trusted_hosts=trusted_hosts())


def download_package(url: str, *, label: str = "插件包",
                     max_bytes: int | None = None) -> bytes:
    return download(url, label=label, user_agent=UA, max_bytes=max_bytes,
                    trusted_hosts=trusted_hosts())


__all__ = [
    "DownloadError", "TRUSTED_HOSTS", "UA", "download_package", "trusted_hosts",
    "trusted_url",
]