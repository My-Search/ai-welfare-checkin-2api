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
from pathlib import Path

from .. import config
from ..core import archive, download
from ..core.version import is_semver
from ._registry import PlatformSpec, reset_cache

KEY_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class PluginInstallError(ValueError):
    """安装失败（信息直接展示给管理员）。"""


# ---------------------------------------------------------------------------
# zip 解析与安全检查
# ---------------------------------------------------------------------------
def _open_zip(data: bytes) -> zipfile.ZipFile:
    if len(data) > config.PLUGIN_PACKAGE_MAX:
        raise PluginInstallError(
            f"压缩包超过 {config.PLUGIN_PACKAGE_MAX // 1024 // 1024}MB 上限")
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PluginInstallError("不是有效的 zip 压缩包") from exc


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


def _extract(data: bytes, prefix: str, staging: "os.PathLike",
             pkg_name: str):
    """解压到 ``staging/plugins/<pkg_name>/``，返回该包目录。"""
    pkg_dir = os.path.join(staging, "plugins", pkg_name)
    try:
        archive.extract_zip(bytes(data), Path(pkg_dir), prefix=prefix)
    except archive.ArchiveError as exc:
        raise PluginInstallError(str(exc)) from exc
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
    if not is_semver(spec.version or ""):
        raise PluginInstallError(
            "PlatformSpec 必须声明 version（完整 semver，如 1.0.0），"
            "用于插件独立发版与更新检查")
    for dotted in (spec.client_class, spec.credit_parser, spec.account_view_hook,
                   spec.uid_extractor, spec.post_process_models, spec.context_hook,
                   spec.backup_export, spec.backup_import, spec.backup_bare,
                   spec.backup_guess, spec.credential_normalizer,
                   spec.credential_validator, spec.credential_fingerprint):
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
    """从暂存目录导入 spec（暂存目录作为 plugins 命名空间的一个 portion）。

    必须把暂存目录插到 sys.path 最前：已安装的同名插件目录可能也在 sys.path 的
    其它 portion 里（DATA_DIR 父目录），若追加在后会重新导入旧版本，升级校验
    就会读到旧 spec。校验结束即移除暂存目录，后续 reset_cache 从正式目录加载。
    """
    sys.path.insert(0, pkg_root)
    try:
        # 覆盖安装时同名插件模块可能还在 sys.modules 里，先清掉才能校验到新 spec
        _purge_modules(f"plugins.{pkg_name}")
        invalidate_caches()   # 新建目录：刷新 FileFinder 缓存，否则找不到
        mod = import_module(f"plugins.{pkg_name}.spec")
        return getattr(mod, "SPEC", None)
    finally:
        sys.path.remove(pkg_root)


# ---------------------------------------------------------------------------
# 安装入口
# ---------------------------------------------------------------------------
def _record_source(spec, source: dict | None) -> None:
    """记下安装来源（更新/详情展示用）；元数据写失败只告警，不影响安装结果。"""
    try:
        from . import plugin_sources
        src = dict(source or {})
        plugin_sources.record(
            spec.key, kind=str(src.get("kind") or "zip"),
            version=str(spec.version or ""),
            url=str(src.get("url") or ""),
            filename=str(src.get("filename") or ""))
    except Exception as exc:  # noqa: BLE001 - 来源记录是辅助信息
        print(f"[plugins] 记录插件 {spec.key} 安装来源失败（已忽略）：{exc}")


def install_from_zip(data: bytes, subdir_hint: list[str] | None = None, *,
                     source: dict | None = None, expected_version: str = ""):
    """zip 字节 → 校验 → 落位 → 注册表可见。返回新 Platform。"""
    zf = _open_zip(data)
    # 先加载一次注册表：_builtin_keys / 已有外部插件要在校验前就绪
    from ._registry import _all
    _all()
    prefix = _choose_root(zf, subdir_hint)
    pkg_name = prefix.rstrip("/").rpartition("/")[2] or "_tmp"

    ext = config.EXT_PLUGINS_DIR
    staging = os.path.join(str(ext), "_staging", uuid.uuid4().hex)
    os.makedirs(staging, exist_ok=True)
    try:
        pkg_dir = _extract(data, prefix, staging, pkg_name)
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
        if expected_version and spec.version != expected_version:
            raise PluginInstallError(
                f"插件版本 {spec.version} 与发行版声明的 {expected_version} 不一致")
        target = os.path.join(str(ext), spec.key)
        _purge_modules(f"plugins.{spec.key}")
        archive.atomic_replace_dir(Path(pkg_dir), Path(target))
        invalidate_caches()
        reset_cache()
        from . import available
        platform = available(spec.key)
        if platform is None:   # 理论不可达：validate 已通过
            raise PluginInstallError("插件安装后未能在注册表中加载，请查看服务端日志")
        _record_source(platform.spec, source)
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
    try:
        return download.download(
            url, label="插件包",
            user_agent="ai-welfare-checkin-plugin-installer",
            max_bytes=config.PLUGIN_DOWNLOAD_MAX, timeout=60.0)
    except download.DownloadError as exc:
        raise PluginInstallError(str(exc)) from exc


def install_from_github(url: str):
    """支持三种形态：仓库主页 / /tree/<ref>[/<子目录>] / 任意 zip 直链。"""
    url = str(url or "").strip()
    if not url:
        raise PluginInstallError("请填写 GitHub 仓库地址或 zip 直链")
    if "github.com/" not in url:
        if not url.lower().endswith(".zip"):
            raise PluginInstallError("非 GitHub 地址只支持 .zip 直链")
        return install_from_zip(_download(url),
                                source={"kind": "url", "url": url})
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
    return install_from_zip(data, subdir_hint=subdir or None,
                            source={"kind": "github", "url": url})


# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
def remove_external(key: str) -> None:
    """删除外部插件目录并清出注册表（卸载外部插件时调用）。"""
    target = os.path.join(str(config.EXT_PLUGINS_DIR), key)
    if os.path.isdir(target):
        shutil.rmtree(target)
    _purge_modules(f"plugins.{key}")
    try:
        from . import plugin_sources
        plugin_sources.remove(key)
    except Exception as exc:  # noqa: BLE001 - 来源记录清理失败不阻塞卸载
        print(f"[plugins] 清理插件 {key} 安装来源记录失败（已忽略）：{exc}")
    reset_cache()
