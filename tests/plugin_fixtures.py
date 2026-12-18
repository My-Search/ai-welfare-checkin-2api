"""真实插件包夹具：固定版本 + 内容哈希，任何机器上取到的都是同一份包。

官方 Magpie 插件是宿主契约的事实来源，合成包测不出真实插件对宿主的用法；
这里按固定版本取包，依次尝试：

1. 用户缓存目录（上次取到的；环境变量 ``PLUGIN_TEST_CACHE`` 可改位置）；
2. 按固定地址从 npm 下载，核对后写入缓存。

**每一处取到的内容都核对哈希**：对不上就当没有，绝不拿未知内容当基准。
都拿不到时返回 None，调用方 ``pytest.skip``——离线机器上跳过，而不是误报失败。

要换钉住的版本：改下面的 ``version`` / ``url``，再把 ``integrity`` 换成新包的
值——哈希就是「这份包没变」的证明。
"""
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path

from app.core import archive, download
from app.plugin_market import security

_NPM = "https://registry.npmjs.org"
_MAX_BYTES = 8 * 1024 * 1024

#: 官方 Magpie provider 插件。``integrity`` 是 npm / 分发索引给的 sha512，
#: 与市场安装时校验的是同一个值。
MAGPIE_PINS = {
    "@magpie-community/opencode-zcode-auth": {
        "version": "0.1.80",
        "url": f"{_NPM}/@magpie-community/opencode-zcode-auth"
               "/-/opencode-zcode-auth-0.1.80.tgz",
        "integrity": (
            "sha512-g9mSQSmz0sF7QQM3CsSGFMweGEip2/sGj3igU/Eb0dV81lMzV5OMB+8F"
            "/vpgbodPhKNRQvcYTWSqcrC+BcN+iA=="),
    },
}


def cache_dir() -> Path:
    """包缓存目录；默认在用户目录下，不进仓库、不进数据卷。"""
    override = os.environ.get("PLUGIN_TEST_CACHE", "").strip()
    return (Path(override) if override
            else Path.home() / ".cache" / "ai-welfare-checkin" / "test-plugins")


def _fetch(url: str) -> bytes:
    return download.download(url, label="测试插件包", user_agent=security.UA,
                             max_bytes=_MAX_BYTES,
                             trusted_hosts=security.trusted_hosts())


def magpie_tarball(name: str) -> bytes | None:
    """固定版本的官方 Magpie 插件包（.tgz 字节，走真实安装器用）。"""
    pin = MAGPIE_PINS.get(name)
    if pin is None:
        raise KeyError(f"没有钉住这个包：{name}")
    slug = name.replace("@", "").replace("/", "__")
    cached = cache_dir() / "magpie" / f"{slug}-{pin['version']}.tgz"
    data = _read_verified(cached, pin["integrity"])
    if data is not None:
        return data
    try:
        data = _fetch(pin["url"])
        archive.verify_sha512(data, pin["integrity"])
    except Exception:  # noqa: BLE001 - 下不到 / 校验不过都等于「没有」
        return None
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def _read_verified(path: Path, integrity: str) -> bytes | None:
    """读缓存里的包并核对完整性；读不到或对不上都返回 None。"""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    try:
        archive.verify_sha512(data, integrity)
    except ValueError:
        return None
    return data


def magpie_manifest(tgz: bytes) -> dict:
    """从 .tgz 里读 package.json（不发网络请求）。"""
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as tar:
        member = next(m for m in tar.getmembers()
                      if m.name in ("package/package.json", "package.json"))
        return json.loads(tar.extractfile(member).read().decode("utf-8"))