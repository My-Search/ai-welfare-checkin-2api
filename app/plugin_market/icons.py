"""插件图标解析：把图标名映射到站内静态资源。

Magpie 注册表里的 ``icon`` 多数是图标名（如 ``minimax-color``、``trae``），
既不是 URL 也不是完整文件名。本仓库随应用内置了 Magpie 品牌图标
（``static/plugin-icons``，单色图标在该目录的 ``mono`` 子目录）与本仓库平台
logo（``static/logos``），这里统一解析成前端可直接加载的站内地址；解析不到时
返回空串，交给前端回退通用字形，避免出现破图。
"""
from functools import lru_cache
from pathlib import Path

from .. import config

_EXTENSIONS = (".svg", ".png", ".webp", ".jpg", ".jpeg", ".gif")
_PASSTHROUGH = ("http://", "https://", "data:image/", "/api/", "/static/")
_PLUGIN_ICON_DIR = config.BASE_DIR / "static" / "plugin-icons"
_PLUGIN_MONO_DIR = _PLUGIN_ICON_DIR / "mono"
_PLATFORM_LOGO_DIR = config.BASE_DIR / "static" / "logos"


def _dir_index(directory: Path, prefix: str) -> dict[str, str]:
    """目录内图片：文件名去扩展名 → URL。"""
    index: dict[str, str] = {}
    try:
        files = sorted(directory.iterdir())
    except OSError:
        return index
    for path in files:
        if path.is_file() and path.suffix.lower() in _EXTENSIONS:
            index.setdefault(path.stem, f"{prefix}{path.name}")
    return index


@lru_cache(maxsize=1)
def _logo_index() -> dict[str, str]:
    return _dir_index(_PLATFORM_LOGO_DIR, "/static/logos/")


@lru_cache(maxsize=1)
def _icon_index() -> dict[str, str]:
    """品牌图标；同名时彩色图优先于单色图。"""
    index = _dir_index(_PLUGIN_ICON_DIR, "/static/plugin-icons/")
    for name, url in _dir_index(
            _PLUGIN_MONO_DIR, "/static/plugin-icons/mono/").items():
        index.setdefault(name, url)
    return index


def _bare_url(raw: str) -> str:
    """图标名 → URL：平台 logo 优先（``-color`` 后缀回退到同名 logo），其次品牌图。"""
    aliases = [raw]
    if raw.endswith("-color"):
        aliases.append(raw.removesuffix("-color"))
    for alias in aliases:
        url = _logo_index().get(alias)
        if url:
            return url
    return _icon_index().get(raw, "")


def _file_url(raw: str) -> str:
    """完整文件名 → URL；按 logo、彩色图标、单色图标的顺序找。"""
    for directory, prefix in (
            (_PLATFORM_LOGO_DIR, "/static/logos/"),
            (_PLUGIN_ICON_DIR, "/static/plugin-icons/"),
            (_PLUGIN_MONO_DIR, "/static/plugin-icons/mono/")):
        if (directory / raw).is_file():
            return f"{prefix}{raw}"
    return ""


def resolve_icon(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith(_PASSTHROUGH):
        return raw
    # 图标名/文件名只允许单段，杜绝 ../ 之类的目录穿越。
    if "/" in raw or "\\" in raw or raw in (".", ".."):
        return ""
    if Path(raw).suffix.lower() in _EXTENSIONS:
        return _file_url(raw)
    return _bare_url(raw)