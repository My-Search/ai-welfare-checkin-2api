"""受控下载：https、可选域名白名单、逐跳重定向校验、流式大小上限。

插件安装的各条路径（Python 插件 / Magpie 分发包 / WASM 发行包）与市场目录
拉取共用这里，避免「某一路径没校验重定向」这类安全漂移。远程 zip 的分段读取
也走这里。

HTTP 客户端与 SSL context 全局复用：构造 ``httpx.Client`` 会重新加载 CA
证书，32 位 Python 上单次可达数秒；插件市场首屏有上百个请求，逐个新建会把
多核打满。客户端线程安全，连接池还能复用 TLS 连接。
"""
import atexit
import ssl
import threading
from urllib.parse import urljoin, urlsplit

import certifi
import httpx

from .. import config


class DownloadError(ValueError):
    """下载失败（信息可直接展示）。"""


class DownloadTooLarge(DownloadError):
    """正文超过大小上限。分段读取据此识别服务器没有遵守 Range。"""


#: 只有 GitHub 自家域名才带 ``GITHUB_TOKEN``。重定向可能落到别的受信域名
#: （发行包 CDN、npm），令牌不能跟着请求一起发过去。
_GITHUB_HOST = "github.com"

_CLIENT_LOCK = threading.Lock()
_CLIENT: httpx.Client | None = None


def _close_client() -> None:
    global _CLIENT
    client, _CLIENT = _CLIENT, None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def _client() -> httpx.Client:
    """全局 HTTP 客户端：连接池 + 单份 SSL context（线程安全）。"""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            # 显式传 verify context，避免 httpx 为每个 transport（含代理）
            # 重新加载一遍 CA 证书。
            _CLIENT = httpx.Client(
                follow_redirects=False,
                timeout=httpx.Timeout(60.0),
                verify=ssl.create_default_context(cafile=certifi.where()),
            )
            atexit.register(_close_client)
    return _CLIENT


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


def headers_for(url: str, user_agent: str, extra: dict | None = None) -> dict:
    """每一跳按当前目标主机构造请求头：令牌只发给 GitHub 自家域名。"""
    headers = {"User-Agent": user_agent, **(extra or {})}
    host = (urlsplit(url).hostname or "").lower()
    on_github = host == _GITHUB_HOST or host.endswith("." + _GITHUB_HOST)
    if (config.GITHUB_TOKEN and on_github
            and not any(str(k).lower() == "authorization" for k in headers)):
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    return headers


def request(url: str, *, label: str = "插件包", user_agent: str,
            extra_headers: dict | None = None,
            max_bytes: int | None = None,
            trusted_hosts: set[str] | None = None,
            allow_http: bool = False,
            timeout: float = 60.0,
            max_redirects: int = 5) -> tuple[int, httpx.Headers, bytes]:
    """发一次（跟随重定向的）GET，返回 ``(状态码, 响应头, 正文)``。

    正文超过 ``max_bytes`` 立刻中断；重定向每一跳都重新过 ``check_url``。
    """
    limit = config.PLUGIN_DOWNLOAD_MAX if max_bytes is None else int(max_bytes)
    current = check_url(url, trusted_hosts=trusted_hosts, allow_http=allow_http)
    try:
        client = _client()
        for _ in range(max_redirects + 1):
            headers = headers_for(current, user_agent, extra_headers)
            with client.stream("GET", current, headers=headers,
                               timeout=timeout) as resp:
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
                        raise DownloadTooLarge(f"{label}超过大小上限")
                return resp.status_code, resp.headers, bytes(chunks)
        raise DownloadError(f"{label}下载重定向次数过多")
    except DownloadError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络错误统一可读
        raise DownloadError(
            f"{label}下载失败：{type(exc).__name__}: {str(exc)[:200]}") from exc


def download(url: str, *, label: str = "插件包", user_agent: str,
             max_bytes: int | None = None,
             trusted_hosts: set[str] | None = None,
             allow_http: bool = False,
             timeout: float = 60.0,
             max_redirects: int = 5,
             extra_headers: dict | None = None) -> bytes:
    """下载并返回完整包体。"""
    _status, _headers, body = request(
        url, label=label, user_agent=user_agent, extra_headers=extra_headers,
        max_bytes=max_bytes, trusted_hosts=trusted_hosts,
        allow_http=allow_http, timeout=timeout, max_redirects=max_redirects)
    if not body:
        raise DownloadError(f"{label}是空文件")
    return body
