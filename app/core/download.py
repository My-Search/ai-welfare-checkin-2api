"""受控下载：https、可选域名白名单、逐跳重定向校验、流式大小上限。

插件安装的三条路径（Python 插件 / Magpie 分发包 / WASM 发行包）共用这里，
避免「某一路径没校验重定向」这类安全漂移。
"""
from urllib.parse import urljoin, urlsplit

import httpx

from .. import config


class DownloadError(ValueError):
    """下载失败（信息可直接展示）。"""


def check_url(url: str, *, trusted_hosts: set[str] | None = None,
              allow_http: bool = False) -> str:
    parsed = urlsplit(url or "")
    scheme = (parsed.scheme or "").lower()
    if scheme != "https" and not (allow_http and scheme == "http"):
        raise DownloadError("插件下载地址必须是 https")
    if parsed.username or parsed.password:
        raise DownloadError("插件下载地址不允许携带账号密码")
    host = (parsed.hostname or "").lower()
    if not host:
        raise DownloadError("插件下载地址缺少主机名")
    if trusted_hosts is not None:
        trusted = host in trusted_hosts or host.endswith(
            (".githubusercontent.com", ".agent2api.dev"))
        if not trusted:
            raise DownloadError(f"插件下载地址不在受信域名内：{host}")
    return url


def download(url: str, *, label: str = "插件包", user_agent: str,
             max_bytes: int | None = None,
             trusted_hosts: set[str] | None = None,
             allow_http: bool = False,
             timeout: float = 60.0,
             max_redirects: int = 5,
             extra_headers: dict | None = None) -> bytes:
    """下载并返回包体；重定向每一跳都重新校验域名。"""
    limit = config.PLUGIN_DOWNLOAD_MAX if max_bytes is None else int(max_bytes)
    current = check_url(url, trusted_hosts=trusted_hosts, allow_http=allow_http)
    headers = {"User-Agent": user_agent, **(extra_headers or {})}
    if (config.GITHUB_TOKEN and "github.com" in (urlsplit(current).hostname or "")
            and not any(str(k).lower() == "authorization" for k in headers)):
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    try:
        with httpx.Client(follow_redirects=False, timeout=timeout) as client:
            for _ in range(max_redirects + 1):
                with client.stream("GET", current, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location") or ""
                        if not location:
                            raise DownloadError(f"{label}下载重定向缺少 Location")
                        current = check_url(
                            urljoin(current, location),
                            trusted_hosts=trusted_hosts,
                            allow_http=allow_http)
                        continue
                    if resp.status_code >= 400:
                        raise DownloadError(
                            f"{label}下载失败：HTTP {resp.status_code}")
                    chunks = bytearray()
                    for chunk in resp.iter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > limit:
                            raise DownloadError(f"{label}超过大小上限")
                    if not chunks:
                        raise DownloadError(f"{label}是空文件")
                    return bytes(chunks)
        raise DownloadError(f"{label}下载重定向次数过多")
    except DownloadError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络错误统一可读
        raise DownloadError(
            f"{label}下载失败：{type(exc).__name__}: {str(exc)[:200]}") from exc