"""外部平台插件安装器：压缩包 / GitHub 仓库 → ``DATA_DIR/plugins/<key>/``。

安全模型：安装插件等于向服务端引入**任意 Python 代码**，本模块的校验
（路径穿越 / 体积上限 / key 白名单 / 暂存区试导入）只是降低误装风险的
护栏，真正的权限门在 API 层 ``require_admin``。

安装管线（zip 与 GitHub 共用后半段）::

    zip bytes → 安全解压到暂存区 → 试导入 spec 校验 → 原子落位
    → 清理旧模块 → reset_cache() → 注册表立即可见

外部插件的导入形态：``DATA_DIR`` 追加进 ``sys.path`` 后以
``plugins.<key>.spec`` 命名空间包导入（PEP 420，目录无需 __init__.py），
spec 内代码钩子写 ``plugins.<key>.client:XxxClient``；共享基类等仓库内
模块用绝对导入（``from app.platforms.base import PlatformError``）。
"""
import io
import os
import re
import shutil
import sys
import uuid
import zipfile
from importlib import import_module, invalidate_caches

import httpx

from .. import config
from ._registry import PlatformSpec, reset_cache

ZIP_MAX_BYTES = 20 * 1024 * 1024      # 压缩包本体上限
UNPACK_MAX_BYTES = 100 * 1024 * 1024  # 解压后总量上限（zip 炸弹防护）
MAX_ENTRIES = 2000                    # 条目数上限
DOWNLOAD_MAX_BYTES = 50 * 1024 * 1024  # GitHub / 直链下载上限
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class PluginInstallError(ValueError):
    """安装失败（信息直接展示给管理员）。"""


# ---------------------------------------------------------------------------
# zip 解析与安全检查
# ---------------------------------------------------------------------------
def _check_entries(zf: zipfile.ZipFile) -> None:
    """逐条校验路径安全与体积/条目上限（zip 炸弹 / zip-slip 防护）。"""
    total = 0
    count = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename
        count += 1
        if count > MAX_ENTRIES:
            raise PluginInstallError(f"压缩包条目超过 {MAX_ENTRIES} 个，拒绝安装")
        if (name.startswith("/") or "\\" in name or ":" in name
                or ".." in name.split("/")):
            raise PluginInstallError(f"压缩包含不安全路径，拒绝安装: {name}")
        total += info.file_size
        if total > UNPACK_MAX_BYTES:
            raise PluginInstallError(f"解压后总量超过 {UNPACK_MAX_BYTES // 1024 // 1024}MB，拒绝安装")


def _choose_root(zf: zipfile.ZipFile, subdir_hint: list[str] | None) -> str:
    """定位插件根目录前缀（含尾斜杠），兼容三种打包形态。

    - spec.py 在 zip 根（返回 ""，暂存目录用占位名，落位前按 key 改名）；
    - 单层外层目录（GitHub zipball 的 ``<repo>-<branch>/``）→ 自动剥掉；
    - 指定 subdir（GitHub /tree/<ref>/<subdir>）→ 取该子目录。
    多个并列 spec.py 且无法消歧时直接报错，让作者重打包。
    """
    roots: list[list[str]] = []
    for name in zf.namelist():
        parts = name.split("/")
        if any(p in ("__MACOSX",) or p == ".DS_Store" for p in parts):
            continue
        if parts[-1] and parts[-1] == "spec.py":
            roots.append(parts[:-1])
    if subdir_hint:
        # zip 外层目录名随分支/commit 变化，只按尾部路径段匹配
        matched = [r for r in roots if len(r) == len(subdir_hint) + 1
                   and r[1:] == subdir_hint]
        if not matched:
            raise PluginInstallError(
                f"仓库里没找到 {'/'.join(subdir_hint)}/spec.py，请确认子目录路径")
        if len(matched) > 1:
            raise PluginInstallError("该子目录匹配到多个 spec.py，请检查仓库结构")
        return "/".join(matched[0]) + "/" if matched[0] else ""
    if not roots:
        raise PluginInstallError("压缩包里没找到 spec.py（插件根目录必须包含 spec.py）")
    shallow = min(len(r) for r in roots)
    shallowest = sorted(r for r in roots if len(r) == shallow)
    if len(shallowest) > 1:
        raise PluginInstallError(
            "压缩包里有多个并列插件目录（" + "、".join("/".join(r) for r in shallowest)
            + "），请每次只打包一个插件，或安装时使用 GitHub 子目录链接")
    return "/".join(shallowest[0]) + "/" if shallowest[0] else ""


def _extract(zf: zipfile.ZipFile, prefix: str, staging: "os.PathLike",
             pkg_name: str):
    """解压到 ``staging/plugins/<pkg_name>/``，返回该包目录。

    staging 本身作为 sys.path 条目：``plugins`` 命名空间包按
    ``<sys.path 条目>/plugins/`` 收集 portion，故包必须放在 plugins/ 下
    才能在暂存区被导入。
    """
    pkg_dir = os.path.join(staging, "plugins", pkg_name)
    os.makedirs(pkg_dir, exist_ok=True)
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename
        if name.endswith(".DS_Store") or "/.DS_Store" in name \
                or name.startswith("__MACOSX/") or "/__MACOSX/" in name:
            continue
        if prefix and not name.startswith(prefix):
            continue
        rel = name[len(prefix):] if prefix else name
        if not rel:
            continue
        dest = os.path.join(pkg_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with zf.open(info) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
    return pkg_dir


# ---------------------------------------------------------------------------
# spec 校验（暂存区试导入）
# ---------------------------------------------------------------------------
def _validate_spec(spec, pkg_name: str) -> None:
    """与启动期 validate() 同口径的安装前校验，尽早暴露坏包。"""
    if not isinstance(spec, PlatformSpec):
        raise PluginInstallError("spec.py 必须提供 SPEC = PlatformSpec(...)")
    if not KEY_RE.match(spec.key or ""):
        raise PluginInstallError(
            f"spec.key 非法：{spec.key!r}（需匹配 ^[a-z][a-z0-9_-]*$）")
    from . import _registry
    if spec.key in _registry._builtin_keys:   # 运行期取值：_load() 会整体重建该集合
        raise PluginInstallError(f"spec.key {spec.key!r} 与内置平台冲突，外部插件不可覆盖")
    if not spec.virtual:
        if not spec.client_class:
            raise PluginInstallError("非 virtual 平台缺少 client_class")
        if not spec.credit_parser:
            raise PluginInstallError("缺少 credit_parser")
    for dotted in (spec.client_class, spec.credit_parser, spec.account_view_hook,
                   spec.uid_extractor, spec.post_process_models, spec.context_hook,
                   spec.backup_export, spec.backup_import, spec.backup_bare,
                   spec.backup_guess):
        if dotted and ":" not in dotted:
            raise PluginInstallError(f"钩子 {dotted} 必须是 'pkg.mod:attr' 点路径")
    # proxy / routers 是模块路径，直接试导入（暂存区已在 sys.path）
    for mod_dotted in (spec.proxy_module, *spec.routers):
        if not mod_dotted:
            continue
        try:
            import_module(mod_dotted)
        except Exception as e:
            raise PluginInstallError(f"模块 {mod_dotted} 不可导入: {e}") from e


def _purge_modules(*prefixes: str) -> None:
    """清掉 sys.modules 里的旧插件模块，重装/升级后才能加载到新代码。"""
    for prefix in prefixes:
        for name in [m for m in sys.modules
                     if m == prefix or m.startswith(prefix + ".")]:
            sys.modules.pop(name, None)


def _load_spec_from(pkg_root: str, pkg_name: str):
    """从暂存目录导入 spec（暂存目录作为 plugins 命名空间的一个 portion）。"""
    sys.path.append(pkg_root)
    try:
        invalidate_caches()   # 新建目录：刷新 FileFinder 缓存，否则找不到
        mod = import_module(f"plugins.{pkg_name}.spec")
        return getattr(mod, "SPEC", None)
    finally:
        sys.path.remove(pkg_root)


# ---------------------------------------------------------------------------
# 安装入口
# ---------------------------------------------------------------------------
def install_from_zip(data: bytes, subdir_hint: list[str] | None = None):
    """zip 字节 → 校验 → 落位 → 注册表可见。返回新 Platform。"""
    if len(data) > ZIP_MAX_BYTES:
        raise PluginInstallError(
            f"压缩包超过 {ZIP_MAX_BYTES // 1024 // 1024}MB 上限")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise PluginInstallError("不是有效的 zip 压缩包") from e
    _check_entries(zf)
    # 先加载一次注册表：_builtin_keys / 已有外部插件要在校验前就绪
    from ._registry import _all
    _all()
    prefix = _choose_root(zf, subdir_hint)
    pkg_name = prefix.rstrip("/").rpartition("/")[2] or "_tmp"

    ext = config.EXT_PLUGINS_DIR
    staging = os.path.join(str(ext), "_staging", uuid.uuid4().hex)
    os.makedirs(staging, exist_ok=True)
    try:
        pkg_dir = _extract(zf, prefix, staging, pkg_name)
        from ._registry import _ensure_plugin_path
        _ensure_plugin_path()
        spec = _load_spec_from(staging, pkg_name)
        if not isinstance(spec, PlatformSpec):
            raise PluginInstallError("spec.py 必须提供 SPEC = PlatformSpec(...)")
        if not KEY_RE.match(spec.key or ""):
            raise PluginInstallError(
                f"spec.key 非法：{spec.key!r}（需匹配 ^[a-z][a-z0-9_-]*$）")
        # zip 根直放时目录名是占位的 _tmp：先按 spec.key 对齐目录名再校验
        if spec.key != pkg_name:
            renamed = os.path.join(staging, "plugins", spec.key)
            os.replace(pkg_dir, renamed)
            _purge_modules(f"plugins.{pkg_name}")
            pkg_dir, pkg_name = renamed, spec.key
        _validate_spec(spec, pkg_name)
        target = os.path.join(str(ext), spec.key)
        if os.path.exists(target):
            shutil.rmtree(target)   # 同 key 重装 = 升级覆盖
        _purge_modules(f"plugins.{spec.key}")
        os.replace(pkg_dir, target)
        invalidate_caches()
        reset_cache()
        from . import available
        platform = available(spec.key)
        if platform is None:   # 理论不可达：validate 已通过
            raise PluginInstallError("插件安装后未能在注册表中加载，请查看服务端日志")
        return platform
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# GitHub / 直链下载
# ---------------------------------------------------------------------------
_GH_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
    r"(?:/tree/([^/]+)((?:/[^/]+)*))?/?$")
_GH_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _download(url: str) -> bytes:
    headers = {"User-Agent": "ai-welfare-checkin-plugin-installer"}
    host = httpx.URL(url).host or ""
    if "github" in host and config.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    with httpx.Client(follow_redirects=True, timeout=60.0) as client:
        try:
            with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code == 404:
                    raise PluginInstallError(f"下载失败 404：{url}")
                if resp.status_code >= 400:
                    raise PluginInstallError(
                        f"下载失败 HTTP {resp.status_code}：{url}")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf += chunk
                    if len(buf) > DOWNLOAD_MAX_BYTES:
                        raise PluginInstallError("下载文件超过 50MB 上限")
                return bytes(buf)
        except httpx.HTTPError as e:
            raise PluginInstallError(f"下载失败：{e}") from e


def install_from_github(url: str):
    """支持三种形态：仓库主页 / /tree/<ref>[/<子目录>] / 任意 zip 直链。"""
    url = str(url or "").strip()
    if not url:
        raise PluginInstallError("请填写 GitHub 仓库地址或 zip 直链")
    if "github.com/" not in url:
        if not url.lower().endswith(".zip"):
            raise PluginInstallError("非 GitHub 地址只支持 .zip 直链")
        return install_from_zip(_download(url))
    m = _GH_URL_RE.match(url)
    if not m:
        raise PluginInstallError(
            "无法识别的 GitHub 地址，支持：仓库主页、…/tree/<分支>[/<子目录>]、.zip 直链")
    owner, repo, ref, sub = m.groups()
    if not _GH_NAME_RE.match(owner) or not _GH_NAME_RE.match(repo):
        raise PluginInstallError("GitHub owner/repo 含非法字符")
    subdir = [p for p in (sub or "").split("/") if p]
    if ref:
        base = f"https://codeload.github.com/{owner}/{repo}/zip/refs/"
        candidates = [base + "heads/" + ref, base + "tags/" + ref]
    else:
        candidates = [f"https://codeload.github.com/{owner}/{repo}/zip/HEAD"]
    data = None
    last_err: Exception | None = None
    for candidate in candidates:
        try:
            data = _download(candidate)
            break
        except PluginInstallError as e:
            last_err = e
    if data is None:
        raise PluginInstallError(f"GitHub 下载失败：{last_err}")
    return install_from_zip(data, subdir_hint=subdir or None)


# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
def remove_external(key: str) -> None:
    """删除外部插件目录并清出注册表（卸载外部插件时调用）。"""
    target = os.path.join(str(config.EXT_PLUGINS_DIR), key)
    if os.path.isdir(target):
        shutil.rmtree(target)
    _purge_modules(f"plugins.{key}")
    reset_cache()
