"""插件图标解析：把图标名映射到站内静态资源。

平台包在 ``spec.logo`` 里通常写 ``static/logos`` 下的文件名（如
``trae.svg``）或图标名；本模块统一解析成前端可直接加载的站内地址，
未知图标回退空串（前端画通用字形），避免出现破图。
"""
from functools import lru_cache
from pathlib import Path

from .. import config

_EXTENSIONS = (".svg", ".png", ".webp", ".jpg", ".jpeg", ".gif")
_PASSTHROUGH = ("http://", "https://", "data:image/", "/api/", "/static/")
_PLATFORM_LOGO_DIR = config.BASE_DIR / "static" / "logos"


@lru_cache(maxsize=1)
def _logo_index() -> dict[str, str]:
    """static/logos 下的图片：文件名去扩展名 → URL。"""
    index: dict[str, str] = {}
    try:
        files = sorted(_PLATFORM_LOGO_DIR.iterdir())
    except OSError:
        return index
    for path in files:
        if path.is_file() and path.suffix.lower() in _EXTENSIONS:
            index.setdefault(path.stem, f"/static/logos/{path.name}")
    return index


def _bare_url(raw: str) -> str:
    """图标名 → URL（``-color`` 后缀回退到同名 logo）。"""
    aliases = [raw]
    if raw.endswith("-color"):
        aliases.append(raw.removesuffix("-color"))
    for alias in aliases:
        url = _logo_index().get(alias)
        if url:
            return url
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
        return (f"/static/logos/{raw}"
                if (_PLATFORM_LOGO_DIR / raw).is_file() else "")
    return _bare_url(raw)