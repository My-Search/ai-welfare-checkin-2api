"""插件下载的可信域名与受控下载入口。"""
from ..core.download import DownloadError, check_url, download

UA = "ai-welfare-checkin-plugin-market/1.0"
TRUSTED_HOSTS = {
    "raw.githubusercontent.com",
    "github.com",
    "codeload.github.com",
    "api.github.com",
    "registry.npmjs.org",
    "cdn.agent2api.dev",
    "agent2api.dev",
}


def trusted_url(url: str) -> str:
    return check_url(url, trusted_hosts=TRUSTED_HOSTS)


def download_package(url: str, *, label: str = "插件包",
                     max_bytes: int | None = None) -> bytes:
    return download(url, label=label, user_agent=UA, max_bytes=max_bytes,
                    trusted_hosts=TRUSTED_HOSTS)


__all__ = [
    "DownloadError", "TRUSTED_HOSTS", "UA", "download_package", "trusted_url",
]