"""单页应用（Vue 3 + TS + Vite）托管。

构建产物位于 ``frontend/dist``（可用 ``SPA_DIST_DIR`` 覆盖）。
FastAPI 只负责把 ``index.html`` 读出来、注入运行时配置（当前用户、静态资源
版本号、ZCode 换算比）后返回；所有业务交互都通过既有的 ``/api/*`` 完成。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.responses import HTMLResponse, RedirectResponse

from . import config

BASE_DIR = Path(__file__).resolve().parent.parent
SPA_DIR = Path(os.environ.get("SPA_DIST_DIR") or (BASE_DIR / "frontend" / "dist"))
INDEX_FILE = SPA_DIR / "index.html"
# 挂载点 /app-assets 对应整个 dist 根目录（Vite 以 base="/app-assets/" 生成 /app-assets/assets/* 链接）
ASSETS_DIR = SPA_DIR

# 平台 logo 的缓存版本号：与旧模板里 window.STATIC_VER 的口径一致（文件名 → 资源 key）
_LOGO_FILES: dict[str, str] = {
    "workbuddy": "workbuddy.svg",
    "workbuddy-intl": "workbuddy-intl.svg",
    "trae": "trae.svg",
    "qoder": "qoder.svg",
    "qoder-light": "qoder-light.svg",
    "zcode": "zcode.svg",
    "raccoon": "raccoon.png",
    "autoclaw": "autoclaw.png",
    "autoclaw-intl": "autoclaw.png",
    "loomy": "loomy.png",
    "codearts": "codearts.png",
    "minimax": "minimax.svg",
    "minimax-global": "minimax.svg",
    "dumate": "dumate.svg",
    "officeace": "officeace.png",
    "zen": "opencode.svg",
    "deveco": "deveco.svg",
}

_MISSING_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>前端尚未构建</title></head>
<body style="font-family:system-ui;padding:40px;line-height:1.8">
<h2>前端静态资源尚未构建</h2>
<p>请在 <code>frontend/</code> 目录执行：</p>
<pre>npm install
npm run build</pre>
<p>或使用 <code>docker compose up -d --build</code> 由镜像内的 Node 构建阶段自动完成。</p>
</body></html>"""


def _static_ver(rel: str) -> str:
    try:
        return str(int((BASE_DIR / "static" / rel).stat().st_mtime))
    except OSError:
        return "1"


def build_boot(user=None) -> dict:
    """注入 index.html 的运行时配置（不含任何秘密）。"""
    return {
        "user": (
            {"id": user["id"], "username": user["username"], "is_admin": bool(user["is_admin"])}
            if user is not None
            else None
        ),
        "zcodeTokensPerCredit": config.ZCODE_TOKENS_PER_CREDIT,
        "staticVer": {key: _static_ver(f"logos/{name}") for key, name in _LOGO_FILES.items()},
    }


def render_index(user=None) -> HTMLResponse:
    try:
        html = INDEX_FILE.read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse(_MISSING_HTML, status_code=503)

    boot = json.dumps(build_boot(user), ensure_ascii=False).replace("</", "<\\/")
    html = html.replace("<!--BOOT-->", f"<script>window.__BOOT__ = {boot};</script>")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def redirect(path: str, status_code: int = 302) -> RedirectResponse:
    return RedirectResponse(path, status_code=status_code)