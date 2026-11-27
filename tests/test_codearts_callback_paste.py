"""CodeArts「粘贴回调链接」口径回归。

背景：前端曾按平台硬编码回调提交端点，非 raccoon/autoclaw-intl 一律落到
Trae 的 `/api/oauth/trae/manual-callback`，于是 CodeArts 的 `?code=…` 链接被
Trae 的解析器判成「没有 token 参数」。这里锁住三件事：
1. CodeArts 的 manifest 必须声明 callbackPaste（前端据此取端点，不再硬编码）；
2. 端点就是 CodeArts 自己的 `/api/oauth/codearts/callback`；
3. 两种链接形态（code / secret）都能被解析。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms import _registry  # noqa: E402
from app.platforms.codearts import oauth as codearts_oauth  # noqa: E402


def test_codearts_declares_callback_paste():
    spec = _registry._all()["codearts"].spec
    assert spec.auth.manual is True
    paste = spec.auth.callback_paste
    assert paste["endpoint"] == "/api/oauth/codearts/callback"
    assert "/oauth/callback" in paste["validate"]["paths"]
    assert set(paste["validate"]["hosts"]) >= {"127.0.0.1", "localhost"}


def test_codearts_parses_code_and_secret_links():
    code_url = "http://127.0.0.1:18080/oauth/callback?code=abc123&ticket_id=t1"
    got = codearts_oauth.parse_callback(code_url)
    assert got["code"] == "abc123"
    assert got["ticket_id"] == "t1"

    secret_url = "http://127.0.0.1:18080/oauth/callback?secret=s3cr3t"
    got = codearts_oauth.parse_callback(secret_url)
    assert got["secret"] == "s3cr3t"
    assert got["code"] == ""


def test_codearts_rejects_foreign_callback_path():
    import pytest
    from app.platforms.base import PlatformError

    with pytest.raises(PlatformError):
        codearts_oauth.parse_callback("http://127.0.0.1:18080/authorize?refreshToken=x")
