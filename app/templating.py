"""共享 Jinja2 模板环境：所有路由统一使用，保证全局函数（static_ver 等）一致。"""
import os
from pathlib import Path

from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent.parent

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _static_ver(name: str) -> str:
    """静态资源版本号（文件 mtime），模板引用时破浏览器缓存。"""
    try:
        return str(int(os.path.getmtime(BASE_DIR / "static" / name)))
    except OSError:
        return "1"


templates.env.globals["static_ver"] = _static_ver


def _zcode_tokens_per_credit() -> float:
    """ZCode token→积分 折算比（唯一真相源在 config，注入前端保证两侧永远一致）。"""
    from . import config
    return config.ZCODE_TOKENS_PER_CREDIT


templates.env.globals["zcode_tokens_per_credit"] = _zcode_tokens_per_credit
