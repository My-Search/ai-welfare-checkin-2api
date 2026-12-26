"""平台插件包归档：zip 安全解压与目录原子替换。

用于外部 Python 平台插件安装（本地 zip / GitHub zipball），安全边界统一
在这里兜底：

- 拒绝绝对路径、``..``、符号链接/硬链接（zip-slip / 链接逃逸）；
- 包体大小、解压总量与条目数都有上限（zip 炸弹）；
- 同盘原子替换目录，坏包不污染已装版本。
"""
import io
import os
import re
import shutil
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