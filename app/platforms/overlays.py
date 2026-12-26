"""内置平台插件的独立更新覆盖包（``DATA_DIR/plugin_packages/``）。

软件主体发版与插件发版彼此独立：插件（``app/platforms/<pkg>/``）按自己的
semver 通过 ``plugin-<pkg>-v<version>`` 标签独立发布；在线升级得到的整包副本
落到数据卷 ``plugin_packages/<pkg>/``，不改镜像、不需要重新发软件。

生效规则（配合 ``_registry._load``）：
- 覆盖包版本**严格高于**软件主体随附版本时才生效（``resolve_active``）；
- 生效时以同名包 ``app.platforms.<pkg>`` 导入：包内原有的
  ``app.platforms.<pkg>.*`` 钩子路径与相对导入无需任何改写；
- 软件主体升级后随附版本 >= 覆盖包版本时，覆盖包自动退场（挪到
  ``plugin_packages/_superseded/``），旧覆盖不会挡住主体新版本；
- 状态（版本/来源/安装时间）记录在 ``plugin_packages/state.json``。
"""
import hashlib
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from io import BytesIO
from pathlib import Path

from .. import config
from ..core import archive
from ..core.jsonfile import read_json, write_json
from ..core.spec_meta import SpecMetaError, read_spec_meta
from ..core.version import is_newer, is_semver

#: 内置平台包目录（app/platforms/）—— 覆盖包只接受这一层的内置包
_PLATFORMS_DIR = Path(__file__).resolve().parent
_PKG_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_STATE_NAME = "state.json"
_STAGING = "_staging"
_SUPERSEDED = "_superseded"
_LOCK = threading.RLock()


class OverlayError(ValueError):
    """插件更新包校验/安装失败（信息可直接展示）。"""


def packages_root() -> Path:
    return Path(config.PLUGIN_PACKAGES_DIR)


def _state_path() -> Path:
    return packages_root() / _STATE_NAME


def _read_state() -> dict:
    data = read_json(_state_path(), {})
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def _write_state(state: dict) -> None:
    write_json(_state_path(), state)


def _builtin_spec_meta(pkg: str) -> list[dict]:
    spec_py = _PLATFORMS_DIR / pkg / "spec.py"
    if not spec_py.is_file():
        raise OverlayError(f"未知的内置平台包：{pkg}")
    try:
        return read_spec_meta(spec_py)
    except SpecMetaError as exc:
        raise OverlayError(f"内置平台包 {pkg} 的 spec.py 无法解析：{exc}") from exc


def _versions_of(specs: list[dict], *, what: str) -> tuple[set[str], str]:
    keys = {s["key"] for s in specs if s.get("key")}
    versions = {s["version"] for s in specs if s.get("version")}
    if not keys or any(not s.get("key") or not s.get("version") for s in specs):
        raise OverlayError(f"{what}的 spec.py 必须为所有 PlatformSpec 声明 key 与 version")
    if len(versions) != 1:
        raise OverlayError(f"{what}内各 PlatformSpec 的 version 必须一致（当前：{'、'.join(sorted(versions))}）")
    version = next(iter(versions))
    if not is_semver(version):
        raise OverlayError(f"{what}的 version 不是合法 semver：{version!r}")
    return keys, version


def _zip_root_pkg(data: bytes, pkg: str) -> None:
    """校验 zip 顶层形态：只允许 ``<pkg>/...``，且只有一个 ``<pkg>/spec.py``。"""
    if len(data) > config.PLUGIN_PACKAGE_MAX:
        raise OverlayError(
            f"更新包超过 {config.PLUGIN_PACKAGE_MAX // 1024 // 1024}MB 上限")
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            names = [archive.safe_rel(n) for n in zf.namelist()
                     if n and not n.endswith("/")]
    except zipfile.BadZipFile as exc:
        raise OverlayError("插件更新包不是有效的 zip") from exc
    except archive.ArchiveError as exc:
        raise OverlayError(str(exc)) from exc
    specs = [n for n in names if n.split("/")[-1] == "spec.py"]
    expected = f"{pkg}/spec.py"
    if expected not in specs:
        raise OverlayError(f"插件更新包必须包含 {expected}（顶层目录名 = 包名）")
    if len(specs) > 1:
        raise OverlayError("插件更新包里只能有一个 spec.py")


def _compile_all(root: Path) -> None:
    for path in sorted(root.rglob("*.py")):
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            raise OverlayError(
                f"插件更新包语法错误：{path.relative_to(root)}: {exc}") from exc


def install(pkg: str, data: bytes, *, expected_version: str = "",
            source: dict | None = None) -> dict:
    """安装/升级一个内置平台包的独立更新覆盖包，返回落盘后的元数据。"""
    pkg = str(pkg or "").strip()
    if not _PKG_RE.match(pkg):
        raise OverlayError(f"非法包名：{pkg!r}")
    bundled_keys, bundled_version = _versions_of(
        _builtin_spec_meta(pkg), what=f"内置平台包 {pkg}")
    _zip_root_pkg(data, pkg)

    with _LOCK:
        root = packages_root()
        staging_parent = root / _STAGING / uuid.uuid4().hex
        try:
            try:
                archive.extract_zip(data, staging_parent,
                                    prefix=f"{pkg}/")
            except archive.ArchiveError as exc:
                raise OverlayError(str(exc)) from exc
            _compile_all(staging_parent)
            spec_py = staging_parent / "spec.py"
            if not spec_py.is_file():
                raise OverlayError(f"插件更新包缺少 {pkg}/spec.py")
            try:
                specs = read_spec_meta(spec_py)
            except SpecMetaError as exc:
                raise OverlayError(str(exc)) from exc
            keys, version = _versions_of(specs, what="插件更新包")
            if keys != bundled_keys:
                raise OverlayError(
                    f"插件更新包的平台 key 与内置包不一致："
                    f"期望 {sorted(bundled_keys)}，实际 {sorted(keys)}")
            if expected_version and version != expected_version:
                raise OverlayError(
                    f"插件更新包版本 {version} 与发行版声明的 {expected_version} 不一致")
            if not is_newer(version, bundled_version):
                raise OverlayError(
                    f"更新包版本 {version} 不高于软件主体随附版本 {bundled_version}")
            state = _read_state()
            current = str((state.get(pkg) or {}).get("version") or "")
            if current and not is_newer(version, current):
                raise OverlayError(
                    f"更新包版本 {version} 不高于当前独立更新版本 {current}")

            target = root / pkg
            archive.atomic_replace_dir(staging_parent, target)
            meta = {
                "package": pkg,
                "version": version,
                "keys": sorted(keys),
                "bundledVersion": bundled_version,
                "sha256": hashlib.sha256(data).hexdigest(),
                "installedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": dict(source or {}),
            }
            state[pkg] = meta
            _write_state(state)
            return meta
        finally:
            shutil.rmtree(staging_parent, ignore_errors=True)


def _retire_dir(pkg: str, meta: dict | None) -> None:
    """把覆盖包目录挪进 ``_superseded/``（best effort，失败只留警告）。"""
    src = packages_root() / pkg
    if not src.exists():
        return
    version = str((meta or {}).get("version") or "unknown")
    dest_dir = packages_root() / _SUPERSEDED
    dest = dest_dir / f"{pkg}-{version}-{int(time.time())}"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)
    except OSError as exc:  # noqa: PERF203 - 单个失败不影响主流程
        print(f"[plugins] 移走旧插件更新包 {pkg} 失败（已忽略）：{exc}")


def remove(pkg: str) -> bool:
    """移除独立更新包（还原内置版本/退场）；没有记录或目录时返回 False。"""
    pkg = str(pkg or "").strip()
    with _LOCK:
        state = _read_state()
        meta = state.pop(pkg, None)
        had_dir = (packages_root() / pkg).is_dir()
        if meta is None and not had_dir:
            return False
        _retire_dir(pkg, meta or {})
        _write_state(state)
        return True


def resolve_active(bundled_versions: dict[str, str]) -> dict[str, dict]:
    """按「覆盖版本严格高于主体随附版本」筛出生效的覆盖包。

    过期的（主体升级后随附版本已追平/超过）或损坏缺失的覆盖包会被移走并
    从状态里剔除，返回 ``{pkg: meta}``。
    """
    with _LOCK:
        state = _read_state()
        active: dict[str, dict] = {}
        changed = False
        for pkg in list(state):
            meta = state.get(pkg) or {}
            overlay_dir = packages_root() / pkg
            bundled = bundled_versions.get(pkg)
            version = str(meta.get("version") or "")
            if not (overlay_dir / "spec.py").is_file():
                state.pop(pkg, None)
                changed = True
                continue
            if bundled is None or not version or not is_newer(version, bundled):
                _retire_dir(pkg, meta)
                state.pop(pkg, None)
                changed = True
                print(f"[plugins] 插件更新包 {pkg} v{version} 已被主体随附版本"
                      f" {bundled or '—'} 覆盖，已退场")
                continue
            active[pkg] = dict(meta)
        if changed:
            _write_state(state)
        return active


def meta_packages() -> set[str]:
    with _LOCK:
        return set(_read_state())


def get_meta(pkg: str) -> dict | None:
    with _LOCK:
        meta = _read_state().get(str(pkg or ""))
        return dict(meta) if meta else None