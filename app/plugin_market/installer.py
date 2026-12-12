"""Magpie / GitHub / npm 插件安装器：分发包 → 本地插件目录 + 登记表。

安装期不执行代码：只校验包结构、包名/版本与完整性；代码在 sidecar 加载时才执行。
Magpie 分发包与 npm 包必须带 sha512（npm 包没有签名，完整性值是唯一的来源
保证）；GitHub 包没有完整性值时如实登记为未校验。
"""
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

from .. import config
from .. import plugin_paths
from ..core import archive
from ..core.download import DownloadError, check_url
from . import model, security, store
from .errors import MarketError

_PACKAGE_NAME_RE = re.compile(
    r"^(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+$")


def _check_url(url: str) -> str:
    return security.trusted_url(url)


def _download(url: str) -> bytes:
    return security.download_package(url)


def _npm_url(ref: dict) -> str:
    """npm 渠道：tarball 只认配置的 registry 主机（指向镜像时才不是官方源）。"""
    url = check_url(str(ref.get("file") or "").strip())
    registry = (urlsplit(config.PLUGIN_MARKET_NPM_REGISTRY).hostname or "").lower()
    if (urlsplit(url).hostname or "").lower() != registry:
        raise MarketError("npm 包地址不在配置的 registry 主机上，拒绝安装")
    return url


def _npm_release(ref: dict) -> dict:
    """分发索引里的包在 npm 上的同版本发布 → ``{file, integrity}``。

    完整性值必须与分发索引一致才认：换的只是下载源，校验的锚不变——npm 上
    同名包哪怕是另一次构建，也与索引描述的不是同一份东西。
    """
    name = str(ref.get("package") or "").strip()
    version = str(ref.get("version") or "").strip()
    integrity = str(ref.get("integrity") or "").strip()
    if not name or not version or not integrity:
        raise MarketError("缺少包名 / 版本 / 完整性值，无法改用 npm 源")
    from . import sources

    docs, _warnings = sources.npm_metadata([name])
    dist = (((docs.get(name) or {}).get("versions") or {}).get(version)
            or {}).get("dist") or {}
    if str(dist.get("integrity") or "") != integrity or not dist.get("tarball"):
        raise MarketError("npm 上没有与分发索引完整性一致的同一个包")
    return {"file": str(dist["tarball"]), "integrity": integrity}


def _fetch(entry: model.MarketEntry, url: str) -> bytes:
    """下载包体。分发索引的包下不来（如 GitHub 不可达）时改从 npm 取同一个包。"""
    try:
        return _download(url)
    except DownloadError as dist_error:
        if (entry.source_ref or {}).get("kind") != "magpie":
            raise
        try:
            return _download(_npm_url(_npm_release(entry.source_ref)))
        except (MarketError, DownloadError):
            # npm 上没有同一个包：如实报告原始的下载失败，不混淆视听。
            raise dist_error


def download_url(entry: model.MarketEntry) -> str:
    ref = entry.source_ref or {}
    kind = ref.get("kind")
    if kind == "magpie":
        file = str(ref.get("file") or "").strip()
        if file.startswith("https://"):
            return _check_url(file)
        if not file or file.startswith("/") or ".." in file.split("/"):
            raise MarketError("Magpie 索引里的下载文件名无效")
        return _check_url(f"{config.PLUGIN_MARKET_MAGPIE_DIST_BASE}/{file}")
    if kind == "npm":
        return _npm_url(ref)
    if kind == "github":
        repository = str(ref.get("repository") or "").strip()
        branch = str(ref.get("ref") or "main").strip()
        if repository.count("/") != 1 or not branch:
            raise MarketError("GitHub 插件来源信息不完整")
        return _check_url(
            f"https://codeload.github.com/{repository}/zip/refs/heads/"
            f"{quote(branch, safe='')}")
    raise MarketError(f"不支持的插件来源：{kind or '未知'}")


def _manifest_name_and_version(manifest: dict) -> tuple[str, str]:
    if not isinstance(manifest, dict):
        raise MarketError("package.json 不是 JSON 对象")
    name = str(manifest.get("name") or "").strip()
    version = str(manifest.get("version") or "").strip()
    if not name or not _PACKAGE_NAME_RE.match(name) or len(name) > 160:
        raise MarketError(f"package.json 的 name 非法：{name!r}")
    if not version or len(version) > 80:
        raise MarketError("package.json 缺少合法 version")
    return name, version


def _entry_points(manifest: dict) -> list[str]:
    """运行时入口：main / exports["."] / 常见 index 文件。"""
    out = []
    main = manifest.get("main")
    if isinstance(main, str) and main.strip():
        out.append(main.strip())
    exports = manifest.get("exports")
    if isinstance(exports, str):
        out.append(exports)
    elif isinstance(exports, dict):
        dot = exports.get(".")
        if isinstance(dot, str):
            out.append(dot)
        elif isinstance(dot, dict):
            for value in dot.values():
                if isinstance(value, str):
                    out.append(value)
                    break
    out.extend(["index.mjs", "index.js", "opencode.mjs", "opencode2.mjs"])
    seen = []
    for item in out:
        item = item.removeprefix("./")
        if item and item not in seen:
            seen.append(item)
    return seen


def _record_from(entry: model.MarketEntry, package_root: Path,
                 manifest: dict, name: str, version: str,
                 integrity_ok: bool, enabled: bool = True) -> dict:
    declared = manifest.get("magpie") if isinstance(manifest.get("magpie"), dict) else {}
    perms = declared.get("permissions")
    caps = declared.get("capabilities")
    permissions = ([str(p) for p in perms if isinstance(p, str)]
                   if isinstance(perms, list) else list(entry.permissions))
    capabilities = ([str(c) for c in caps if isinstance(c, str)]
                    if isinstance(caps, list) else list(entry.capabilities))
    repository = manifest.get("repository")
    if isinstance(repository, dict):
        repository = repository.get("url")
    if isinstance(repository, str) and repository.startswith("git+"):
        repository = repository[4:]
    target_rel = str(package_root.relative_to(plugin_paths.root_dir())).replace("\\", "/")
    return {
        "id": entry.id,
        "name": name,
        "title": entry.title or name,
        "version": version,
        "runtime": model.RUNTIME_MAGPIE,
        "source": entry.source,
        "publisher": entry.publisher,
        "providers": list(entry.providers),
        "capabilities": capabilities,
        "permissions": permissions,
        "compatibility": entry.compatibility,
        "compatibilityNote": entry.compatibility_note,
        "repository": entry.repository or (repository or ""),
        "homepage": entry.homepage,
        "path": target_rel,
        "enabled": bool(enabled),
        "integrityVerified": bool(integrity_ok),
        "icon": str(entry.icon or ""),
        "sourceRef": dict(entry.source_ref or {}),
        "manifest": {
            "name": name,
            "version": version,
            "type": manifest.get("type") or "",
            "main": manifest.get("main") or "",
            "exports": manifest.get("exports"),
            "entries": _entry_points(manifest),
            "description": manifest.get("description") or "",
            "keywords": manifest.get("keywords") if isinstance(manifest.get("keywords"), list) else [],
        },
        "installedAt": time.time(),
    }


def install(entry: model.MarketEntry, expected_version: str = "") -> dict:
    """下载 → 校验 → 解压 → 原子落位 → 登记。返回 registry 记录。"""
    from ..plugin_runtime.magpie import registry

    if entry.runtime != model.RUNTIME_MAGPIE:
        raise MarketError("该插件不是 Magpie 运行时插件")
    if not entry.installable:
        raise MarketError("该条目当前不可安装")
    # 更新已停用的插件时保持停用，别让自动更新把它悄悄重新启用。
    existing = registry.get_installed(entry.id)
    keep_enabled = bool(existing.get("enabled", True)) if existing else True
    url = download_url(entry)
    data = _fetch(entry, url)
    ref = entry.source_ref or {}
    kind = str(ref.get("kind") or "")
    integrity = str(ref.get("integrity") or "").strip()
    # 分发索引 / npm 的包没有签名，sha512 是唯一的来源保证：缺失或不符都拒绝。
    # GitHub 包没有完整性值可用，如实登记为未校验。
    if kind in ("magpie", "npm") and not integrity:
        raise MarketError("该插件包缺少完整性校验值，拒绝安装")
    if integrity:
        archive.verify_sha512(data, integrity)

    staging = plugin_paths.root_dir() / "_staging" / uuid.uuid4().hex
    staging.mkdir(parents=True, exist_ok=True)
    try:
        if kind in ("magpie", "npm") or url.endswith((".tgz", ".tar.gz")):
            archive.extract_tar_gz(data, staging)
        else:
            archive.extract_zip(data, staging)
        package_root = archive.package_root(staging, "package.json")
        manifest_path = package_root / "package.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MarketError(f"package.json 无法读取：{exc}") from exc
        name, version = _manifest_name_and_version(manifest)
        expected_name = str(ref.get("package") or "").strip()
        if expected_name and name != expected_name:
            raise MarketError(
                f"包身份不一致：索引为 {expected_name}，包内为 {name}")
        # 分发索引 / npm 的版本号是选包时的依据，包内版本必须与之一致；
        # GitHub 包没有这个基准，按包内版本登记。
        if not expected_version and kind in ("magpie", "npm"):
            expected_version = str(ref.get("version") or "").strip()
        if expected_version and version != expected_version:
            raise MarketError(
                f"包版本不一致：期望 {expected_version}，包内为 {version}")
        target = plugin_paths.magpie_plugins_dir() / store.safe_package_dir(name)
        archive.atomic_replace_dir(package_root, target)
        record = _record_from(entry, target, manifest, name, version,
                              integrity_ok=bool(integrity),
                              enabled=keep_enabled)
        registry.put_installed(entry.id, record)
        return record
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def uninstall(entry_id: str) -> bool:
    from ..plugin_runtime.magpie import registry

    record = registry.get_installed(entry_id)
    if record is None:
        return False
    rel = str(record.get("path") or "").strip()
    if rel:
        target = (plugin_paths.root_dir() / rel).resolve()
        plugins_root = plugin_paths.magpie_plugins_dir().resolve()
        if str(target).startswith(str(plugins_root) + os.sep):
            shutil.rmtree(target, ignore_errors=True)
        else:
            raise MarketError("登记路径不在插件目录下，拒绝删除")
    registry.remove_installed(entry_id)
    return True


def set_enabled(entry_id: str, enabled: bool) -> dict:
    from ..plugin_runtime.magpie import registry

    record = registry.get_installed(entry_id)
    if record is None:
        raise MarketError("插件未安装")
    record = dict(record)
    record["enabled"] = bool(enabled)
    registry.put_installed(entry_id, record)
    return record


def installed_manifest_entries() -> list[model.MarketEntry]:
    """已装记录 → MarketEntry（目录刷新失败时也能在页面看到本地包）。"""
    from ..plugin_runtime.magpie import registry

    out = []
    for record in registry.list_installed():
        entry = model.MarketEntry(
            id=str(record.get("id") or ""),
            name=str(record.get("name") or ""),
            title=str(record.get("title") or record.get("name") or ""),
            version=str(record.get("version") or ""),
            source=str(record.get("source") or "magpie"),
            runtime=str(record.get("runtime") or model.RUNTIME_MAGPIE),
            kind="provider" if record.get("providers") else "plugin",
            description="本地已装 Magpie 插件",
            publisher=str(record.get("publisher") or "third-party"),
            providers=list(record.get("providers") or []),
            capabilities=list(record.get("capabilities") or []),
            permissions=list(record.get("permissions") or []),
            compatibility=str(record.get("compatibility") or model.COMPAT_PARTIAL),
            compatibility_note=str(record.get("compatibilityNote") or ""),
            repository=str(record.get("repository") or ""),
            homepage=str(record.get("homepage") or ""),
            icon=str(record.get("icon") or ""),
            installable=False,
            source_ref=dict(record.get("sourceRef") or {}),
            meta={"installedOnly": True},
        )
        entry.installed = True
        entry.enabled = bool(record.get("enabled", True))
        entry.installed_version = entry.version
        entry.external = True
        out.append(entry)
    return out