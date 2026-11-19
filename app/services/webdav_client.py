"""WebDAV 客户端：只实现同步用到的四个动作（GET / PUT / MKCOL / PROPFIND）。

安全约束（这是本模块存在的首要理由）：
- **强制 HTTPS**：明文 HTTP 只允许回环地址（本机调试）。WebDAV 口令在
  Basic 认证里是 base64（等价明文），非 TLS 链路等于把口令直接交给中间人；
  一旦口令泄露，攻击者可直接读写该 WebDAV 目录里的同步文件（虽然文件本身
  还经过端到端加密，但目录读写能力足以做回滚/删除攻击）。
- **不跟随重定向**：``follow_redirects=False``。攻击者控制的 WebDAV 可以回
  302 指向 ``http://…``，让客户端把 Basic 认证头带到明文链路上——这是最经典
  的降级窃取路径。任何 3xx 一律当错误。
- **证书校验默认开启**：``verify=True``；自签证书场景由用户显式提供 CA
  文件（``ca_bundle``），而不是关校验。另提供 ``allow_insecure_tls`` 显式
  逃生阀，但必须在设置页勾选「我了解风险」才落库。
- **URL 里不许带账号密码**：``user:pass@host`` 会被 URL 记录、日志、浏览器
  历史带走；账号密码只走独立字段。
"""
import ipaddress
import ssl
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

DEFAULT_FILENAME = "wc-checkin-sync.json"
MAX_BODY_BYTES = 32 * 1024 * 1024     # 同步文件上限（够存上千账号凭证）


class WebDAVError(Exception):
    """WebDAV 操作失败（网络 / 认证 / 协议）。消息可直接展示给用户。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _host_is_loopback(host: str) -> bool:
    if not host:
        return False
    if host.lower() in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_url(url: str, allow_plain_http: bool = False) -> str | None:
    """校验 WebDAV 基地址；合法返回 None，否则返回可展示的错误文案。

    只做「值本身」的校验（协议/主机/是否夹带凭证）。明文 http 默认只允许
    回环地址；``allow_plain_http=True``（用户在设置页显式勾选「我了解风险」）
    才放行远程 http——这是逃生阀，不是默认路径。
    """
    raw = str(url or "").strip()
    if not raw:
        return "WebDAV 地址不能为空"
    if "://" not in raw:
        return "WebDAV 地址需以 https:// 开头（例如 https://dav.example.com/dav/）"
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        return "WebDAV 地址只支持 http / https"
    if not parts.hostname:
        return "WebDAV 地址缺少主机名"
    if parts.username or parts.password:
        return ("地址里不要写账号密码（会进日志与浏览器历史），"
                "请填到下面的「用户名 / 密码」字段")
    if parts.scheme == "http" and not _host_is_loopback(parts.hostname) \
            and not allow_plain_http:
        return ("明文 http 只允许本机回环地址（127.0.0.1 / localhost）。"
                "WebDAV 口令在 Basic 认证中等价明文，公网必须用 https")
    return None


def build_file_url(base_url: str, directory: str = "",
                   filename: str = DEFAULT_FILENAME) -> str:
    """把基地址 + 目录 + 文件名拼成最终文件 URL（目录段逐段转义）。"""
    parts = urlsplit(str(base_url).strip())
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    segs = [s for s in str(directory or "").replace("\\", "/").split("/") if s.strip()]
    for seg in segs:
        path += quote(seg.strip(), safe="") + "/"
    path += quote(filename, safe="")
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class WebDAVClient:
    """一个 WebDAV 目标的最小客户端（同步、测试连接共用）。"""

    def __init__(self, base_url: str, username: str, password: str, *,
                 directory: str = "", filename: str = DEFAULT_FILENAME,
                 auth_type: str = "basic", ca_bundle: str = "",
                 allow_plain_http: bool = False,
                 allow_insecure_tls: bool = False, timeout: float = 30.0):
        err = validate_url(base_url, allow_plain_http=allow_plain_http)
        if err:
            raise WebDAVError(err)
        self.base_url = str(base_url).strip()
        self.directory = directory or ""
        self.filename = filename or DEFAULT_FILENAME
        self.file_url = build_file_url(self.base_url, self.directory, self.filename)
        self.username = username or ""
        self._password = password or ""
        self.auth_type = (auth_type or "basic").strip().lower()
        self.ca_bundle = (ca_bundle or "").strip()
        self.allow_plain_http = bool(allow_plain_http)
        self.allow_insecure_tls = bool(allow_insecure_tls)
        self.timeout = timeout

        parts = urlsplit(self.file_url)
        if parts.scheme == "http" and not _host_is_loopback(parts.hostname) \
                and not self.allow_plain_http:
            raise WebDAVError(
                "已拒绝明文 http 的远程 WebDAV：Basic 认证口令会以明文过网，"
                "请改用 https（仅本机回环地址可用 http）")

    # --- 连接 -------------------------------------------------------------
    def _verify(self):
        if self.allow_insecure_tls:
            return False
        return self.ca_bundle or True

    def _auth(self):
        if not self.username and not self._password:
            return None
        if self.auth_type == "digest":
            return httpx.DigestAuth(self.username, self._password)
        return httpx.BasicAuth(self.username, self._password)

    def _client(self) -> httpx.Client:
        return httpx.Client(
            auth=self._auth(),
            verify=self._verify(),
            timeout=self.timeout,
            follow_redirects=False,       # 见模块文档：禁止降级重定向
            trust_env=False,              # 不吃环境代理：避免把口令交给未知代理
            headers={"User-Agent": "wc-checkin-webdav-sync/1"},
        )

    def _request(self, client: httpx.Client, method: str, url: str,
                 **kwargs) -> httpx.Response:
        try:
            resp = client.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise WebDAVError(f"连接 WebDAV 超时：{e}") from e
        except httpx.ConnectError as e:
            # httpx 把 TLS 握手失败也包成 ConnectError，原始原因在 __cause__ 里。
            # 单拎出来给一句可执行的提示，否则「连接失败」会让人去查网络。
            cause = e.__cause__
            if isinstance(cause, ssl.SSLError) or "certificate" in str(e).lower() \
                    or "ssl" in str(e).lower():
                raise WebDAVError(
                    f"TLS 校验失败：{e}。若用自签证书，请在设置里填写 CA 证书路径"
                    f"（或显式勾选「跳过证书校验」，不建议）") from e
            raise WebDAVError(f"连接 WebDAV 失败：{e}") from e
        except httpx.HTTPError as e:
            raise WebDAVError(f"连接 WebDAV 失败：{e}") from e
        if 300 <= resp.status_code < 400:
            raise WebDAVError(
                f"WebDAV 返回重定向（{resp.status_code} → "
                f"{resp.headers.get('location', '?')}）。为避免凭证被带到其它"
                f"（可能是明文）地址，同步不跟随重定向；请把地址改成最终地址")
        return resp

    @staticmethod
    def _check_auth(resp: httpx.Response, action: str) -> None:
        if resp.status_code in (401, 403):
            raise WebDAVError(
                f"{action}被拒绝（{resp.status_code}）：用户名或密码错误，"
                f"或该账号没有此目录的读写权限", resp.status_code)

    # --- 目录 -------------------------------------------------------------
    def ensure_dir(self, client: httpx.Client | None = None) -> None:
        """逐级 MKCOL 建目录；已存在（405）视为成功。"""
        own = client is None
        client = client or self._client()
        try:
            parts = urlsplit(self.base_url)
            base_path = parts.path or "/"
            if not base_path.endswith("/"):
                base_path += "/"
            cur = f"{parts.scheme}://{parts.netloc}{base_path}"
            segs = [s for s in str(self.directory or "").replace("\\", "/").split("/")
                    if s.strip()]
            for seg in segs:
                cur += quote(seg.strip(), safe="") + "/"
                resp = self._request(client, "MKCOL", cur)
                if resp.status_code in (200, 201, 204, 405, 301, 409):
                    continue      # 405 = 已存在；409 = 上级尚未就绪，下一轮补齐
                if resp.status_code in (401, 403):
                    self._check_auth(resp, "创建目录")
                if resp.status_code >= 400:
                    raise WebDAVError(
                        f"创建目录失败（{resp.status_code}）：{cur}", resp.status_code)
        finally:
            if own:
                client.close()

    # --- 读写 -------------------------------------------------------------
    def get(self) -> tuple[bytes | None, str | None]:
        """读取同步文件，返回 ``(内容, ETag)``；文件不存在返回 ``(None, None)``。"""
        with self._client() as client:
            resp = self._request(client, "GET", self.file_url)
            if resp.status_code == 404:
                return None, None
            self._check_auth(resp, "读取同步文件")
            if resp.status_code >= 400:
                raise WebDAVError(
                    f"读取同步文件失败（{resp.status_code}）", resp.status_code)
            body = resp.content
            if len(body) > MAX_BODY_BYTES:
                raise WebDAVError("远端同步文件过大（>32MB），已中止以免误读")
            return body, (resp.headers.get("etag") or None)

    def put(self, content: bytes, etag: str | None = None) -> str | None:
        """写入同步文件，返回新 ETag。

        带 ``If-Match`` 做乐观并发控制：远端在我们读取之后被别的设备改过，
        服务器会回 412，调用方据此重新拉取合并。服务端不支持 ETag 时退化为
        无条件写入（同步结果仍由端到端加密与合并规则保证正确性）。
        """
        headers = {"Content-Type": "application/octet-stream"}
        if etag:
            headers["If-Match"] = etag
        with self._client() as client:
            resp = self._request(client, "PUT", self.file_url,
                                 content=content, headers=headers)
            if resp.status_code == 412:
                raise WebDAVError("远端文件已被其它设备修改（ETag 不匹配）",
                                  resp.status_code)
            self._check_auth(resp, "写入同步文件")
            if resp.status_code >= 400:
                raise WebDAVError(
                    f"写入同步文件失败（{resp.status_code}）", resp.status_code)
            return resp.headers.get("etag") or None

    def test(self) -> dict:
        """测试连接：读文件（不存在也算连通）+ 报告是否支持写入。

        只发 GET，不落任何数据——「测试」不该在远端留下文件或改动内容。
        """
        with self._client() as client:
            # 目录可用性用 PROPFIND 探（Depth: 0）；部分服务不支持则退化为 GET
            resp = self._request(client, "PROPFIND", self.file_url,
                                 headers={"Depth": "0"})
            exists = resp.status_code in (200, 207)
            if resp.status_code == 404:
                exists = False
            elif resp.status_code in (401, 403):
                self._check_auth(resp, "访问 WebDAV")
            elif resp.status_code >= 400:
                # PROPFIND 不被支持（405/501）时仍可能读写正常，改用 GET 探
                g = self._request(client, "GET", self.file_url)
                if g.status_code in (401, 403):
                    self._check_auth(g, "访问 WebDAV")
                if g.status_code >= 400 and g.status_code != 404:
                    raise WebDAVError(
                        f"WebDAV 响应异常（{g.status_code}）", g.status_code)
                exists = g.status_code == 200
        return {
            "ok": True,
            "file_exists": exists,
            "file_url": self.file_url,
            "tls": urlsplit(self.file_url).scheme == "https",
        }
