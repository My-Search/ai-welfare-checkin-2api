"""真实插件包夹具：固定版本 + 内容哈希，任何机器上取到的都是同一份包。

官方 WASM 插件（Agent2Providers）与官方 Magpie 插件是宿主契约的事实来源，
合成包测不出真实插件对宿主的用法；但测试不该依赖开发机上装没装 Agent2API
桌面端。这里按固定版本取包，依次尝试：

1. 本机官方插件库 ``~/.agent2api/plugins/<id>/<version>``（仅 WASM）；
2. 用户缓存目录（上次取到的；环境变量 ``PLUGIN_TEST_CACHE`` 可改位置）；
3. 按固定地址下载（官方 CDN / npm），核对后写入缓存。

**每一处取到的内容都逐文件核对哈希**：对不上就当没有，绝不拿未知内容当
基准。三处都拿不到时返回 None，调用方 ``pytest.skip``——离线机器上跳过，
而不是误报失败。

要换钉住的版本：改下面的 ``version`` / ``url``，再把 ``sha256``（或
``integrity``）换成新包的值——哈希就是「这份包没变」的证明。
"""
import hashlib
import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

from app.core import archive, download
from app.plugin_market import security

LOCAL_LIBRARY = Path.home() / ".agent2api" / "plugins"
_CDN = "https://agent2api.dev/downloads/plugins"
_NPM = "https://registry.npmjs.org"
_MAX_BYTES = 8 * 1024 * 1024

#: 官方 WASM provider 插件（Agent2Providers）。``sha256`` 钉的是包里决定行为的
#: 三个文件：清单、权限声明、入口二进制（官方签名内嵌在 pack.json 里）。
WASM_PINS = {
    "agent2api-wasm-zcode": {
        "version": "0.1.8",
        "url": f"{_CDN}/agent2api-wasm-zcode/wasm-zcode-v0.1.8"
               "/agent2api-wasm-zcode-0.1.8-wasm32-unknown-unknown.zip",
        "sha256": {
            "pack.json":
                "6dd3b6bcae87be1cebf191c0f21eef67203d0306823f68187fff843b11a43ed4",
            "wasm.json":
                "964db476e79c421f4cd4367189dce63f618aa3ac3b1525168ba87b04c1b050e3",
            "zcode.wasm":
                "b68737190233b541101d56dba532a8d3aedb4a2b2df56e4f39906ed85775fee7",
        },
    },
    "agent2api-wasm-trae": {
        "version": "0.1.7",
        "url": f"{_CDN}/agent2api-wasm-trae/wasm-trae-v0.1.7"
               "/agent2api-wasm-trae-0.1.7-wasm32-unknown-unknown.zip",
        "sha256": {
            "pack.json":
                "4c65dca1ad680a151b7401923fd56985c86894d450ef586d66dff4d8ed558ee3",
            "wasm.json":
                "a55514ac0fcd986e45e8a76a988869496d8b08cfa992c2118987ab4e98229848",
            "trae.wasm":
                "f7ad3901d95dbfff234adb7f698206a19a7a207a5f314e69df5f84d6aad7ae77",
        },
    },
    "agent2api-wasm-officeace": {
        "version": "0.1.3",
        "url": f"{_CDN}/agent2api-wasm-officeace/wasm-officeace-v0.1.3"
               "/agent2api-wasm-officeace-0.1.3-wasm32-unknown-unknown.zip",
        "sha256": {
            "pack.json":
                "e7bc34db0d5e44d261c73d7eacacc9b01cbf5b48a148aed0e1e5b42343d8a792",
            "wasm.json":
                "e1527152157249a54148ad750a3387c8d9b2c85eab22373ffbeeb963b1cce662",
            "officeace.wasm":
                "c539c2ba6e6eb73d00b8dcfe949b3ed44de438461ed23abc06537bb2aabcc5f2",
        },
    },
}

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


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _matches(directory: Path, hashes: dict[str, str]) -> bool:
    return directory.is_dir() and all(
        _sha256(directory / name) == want for name, want in hashes.items())


def _store(target: Path, files: dict[str, bytes]) -> Path:
    """先写临时目录再整体改名：中断不会留下半个包被下次当成缓存命中。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    if staging.exists():
        _remove(staging)
    staging.mkdir()
    for name, content in files.items():
        (staging / name).write_bytes(content)
    _remove(target)
    staging.rename(target)
    return target


def _remove(path: Path) -> None:
    if path.is_dir():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    elif path.exists():
        path.unlink()


def _fetch(url: str) -> bytes:
    return download.download(url, label="测试插件包", user_agent=security.UA,
                             max_bytes=_MAX_BYTES,
                             trusted_hosts=security.trusted_hosts())


def _from_library(plugin_id: str, pin: dict) -> dict[str, bytes] | None:
    """从本机官方插件库读钉住的三个文件；版本不对 / 文件不全都当没有。"""
    source = LOCAL_LIBRARY / plugin_id / pin["version"]
    hashes = pin["sha256"]
    if not _matches(source, hashes):
        return None
    try:
        return {name: (source / name).read_bytes() for name in hashes}
    except OSError:
        return None


def _download_pack(pin: dict) -> dict[str, bytes] | None:
    hashes = pin["sha256"]
    try:
        with zipfile.ZipFile(io.BytesIO(_fetch(pin["url"]))) as bundle:
            files = {}
            for name in hashes:
                found = [n for n in bundle.namelist()
                         if n == name or n.endswith("/" + name)]
                if len(found) != 1:
                    return None
                files[name] = bundle.read(found[0])
    except Exception:  # noqa: BLE001 - 下不到 / 不是 zip 都等于「没有」
        return None
    if any(hashlib.sha256(content).hexdigest() != hashes[name]
           for name, content in files.items()):
        return None
    return files


def wasm_pack(plugin_id: str) -> Path | None:
    """固定版本的官方 wasm 插件包目录（pack.json / wasm.json / 入口）。

    一律返回**缓存里的副本**：本机官方插件库只读不写，测试也不会往里装东西。
    """
    pin = WASM_PINS.get(plugin_id)
    if pin is None:
        raise KeyError(f"没有钉住这个插件：{plugin_id}")
    cached = cache_dir() / "wasm" / f"{plugin_id}-{pin['version']}"
    if _matches(cached, pin["sha256"]):
        return cached
    files = _from_library(plugin_id, pin) or _download_pack(pin)
    if files is None:
        return None
    return _store(cached, files)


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
