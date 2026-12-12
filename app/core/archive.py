"""插件包归档：安全解压、完整性校验与目录原子替换。

三处安装入口（本仓库 Python 插件 / Magpie 分发包 / WASM provider 包）共用本模块。
安全边界由这里统一兜底：

- 拒绝绝对路径、``..``、符号链接/硬链接与设备文件（zip-slip / 链接逃逸）；
- 包体大小、解压总量与条目数都有上限（zip 炸弹）；
- 同一份实现，不会出现「某一路径漏了某条规则」的漂移。
"""
import base64
import hashlib
import io
import os
import re
import shutil
import tarfile
import uuid
import zipfile
from pathlib import Path

from .. import config


class ArchiveError(ValueError):
    """插件包解压/校验失败（信息可直接展示）。"""


def _limits(max_package: int | None, max_unpack: int | None,
            max_entries: int | None) -> tuple[int, int, int]:
    return (
        config.PLUGIN_PACKAGE_MAX if max_package is None else int(max_package),
        config.PLUGIN_UNPACK_MAX if max_unpack is None else int(max_unpack),
        config.PLUGIN_MAX_ENTRIES if max_entries is None else int(max_entries),
    )


def safe_rel(name: str) -> str:
    """归档内文件名 → 安全的相对路径；任何逃逸形态直接拒绝。"""
    name = (name or "").replace("\\", "/")
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ArchiveError(f"插件包包含路径穿越/不安全路径：{name!r}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ArchiveError(f"插件包包含路径穿越/不安全路径：{name!r}")
    return "/".join(parts)


def _check_member(count: int, total: int, max_entries: int,
                  max_unpack: int) -> tuple[int, int]:
    count += 1
    if count > max_entries:
        raise ArchiveError(f"插件包条目数超过上限（{max_entries}）")
    if total > max_unpack:
        raise ArchiveError("插件解压后总量超过上限")
    return count, total


def extract_tar_gz(data: bytes, dest: Path, *,
                   max_package: int | None = None,
                   max_unpack: int | None = None,
                   max_entries: int | None = None) -> None:
    """把 npm pack / Magpie ``.tgz`` 安全解压到 ``dest``。"""
    max_package, max_unpack, max_entries = _limits(
        max_package, max_unpack, max_entries)
    if len(data) > max_package:
        raise ArchiveError("插件包超过大小上限")
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if member.issym() or member.islnk():
                    raise ArchiveError("插件包包含符号链接/硬链接，拒绝安装")
                if not member.isfile():
                    raise ArchiveError("插件包包含非普通文件，拒绝安装")
                rel = safe_rel(member.name)
                if not rel:
                    continue
                total += int(member.size or 0)
                count, total = _check_member(
                    count, total, max_entries, max_unpack)
                target = dest.joinpath(*rel.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    except tarfile.TarError as exc:
        raise ArchiveError(f"插件包不是有效的 tar.gz：{exc}") from exc


def _zip_is_link(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == 0o120000  # S_IFLNK


def extract_zip(data: bytes, dest: Path, *, prefix: str = "",
                max_package: int | None = None,
                max_unpack: int | None = None,
                max_entries: int | None = None) -> None:
    """把 zip（GitHub zipball / 插件发行包）安全解压到 ``dest``。

    ``prefix`` 非空时只解压该前缀下的条目，并剥掉前缀（用于把包里的一层
    包装目录落到暂存目录根）。这是解压能力，不是包根判定。
    """
    max_package, max_unpack, max_entries = _limits(
        max_package, max_unpack, max_entries)
    if len(data) > max_package:
        raise ArchiveError("插件包超过大小上限")
    dest.mkdir(parents=True, exist_ok=True)
    prefix = (prefix or "").replace("\\", "/")
    total = 0
    count = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = safe_rel(info.filename)
                if not rel or rel.startswith("__MACOSX/"):
                    continue
                if prefix:
                    if not rel.startswith(prefix):
                        continue
                    rel = rel[len(prefix):]
                    if not rel:
                        continue
                if _zip_is_link(info):
                    raise ArchiveError("插件包包含符号链接/硬链接，拒绝安装")
                total += int(info.file_size or 0)
                count, total = _check_member(
                    count, total, max_entries, max_unpack)
                target = dest.joinpath(*rel.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    except zipfile.BadZipFile as exc:
        raise ArchiveError("插件包不是有效的 zip") from exc


def package_root(dest: Path, marker: str) -> Path:
    """找最浅的含 ``marker`` 的目录（兼容 ``package/`` 与 GitHub 外层目录）。"""
    candidates = [p.parent for p in dest.rglob(marker) if p.is_file()]
    if not candidates:
        raise ArchiveError(f"插件包里没找到 {marker}")
    depth = min(len(p.relative_to(dest).parts) for p in candidates)
    shallow = [p for p in candidates if len(p.relative_to(dest).parts) == depth]
    if len(shallow) > 1:
        raise ArchiveError(f"插件包里有多个并列 {marker}，无法确定插件根目录")
    return shallow[0]


def atomic_replace_dir(src: Path, target: Path) -> None:
    """同盘原子替换目录；失败时恢复旧目录，坏包不污染已装版本。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        backup = target.with_name(target.name + f".old-{uuid.uuid4().hex[:8]}")
        os.replace(target, backup)
    try:
        os.replace(src, target)
    except Exception:
        if backup and not target.exists():
            os.replace(backup, target)
        raise
    if backup:
        shutil.rmtree(backup, ignore_errors=True)


# ---------------------------------------------------------------------------
# 完整性
# ---------------------------------------------------------------------------
def sha512_integrity(data: bytes) -> str:
    digest = hashlib.sha512(data).digest()
    return "sha512-" + base64.b64encode(digest).decode("ascii")


def verify_sha512(data: bytes, expected: str) -> None:
    expected = (expected or "").strip()
    if not expected:
        raise ArchiveError("插件包缺少完整性校验值，拒绝安装")
    if sha512_integrity(data) != expected:
        raise ArchiveError("插件包完整性校验失败（sha512 不匹配），拒绝安装")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_sha256(data: bytes, expected: str, *, label: str = "插件包") -> None:
    expected = (expected or "").strip().lower()
    if not expected:
        raise ArchiveError(f"{label}缺少 sha256 校验值，拒绝安装")
    if sha256_hex(data) != expected:
        raise ArchiveError(f"{label}完整性校验失败（sha256 不匹配），拒绝安装")