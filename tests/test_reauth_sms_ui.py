"""重新授权弹窗必须与「添加账号」共用验证码登录通道（Loomy（讯飞）/ AutoClaw 国内版）。

回归背景：Loomy 添加账号支持「手机号 + 短信验证码」，而「重新授权」弹窗原先
只有粘贴 session 一条路，用户被要求重新登录时无从下手（观感就是「重新授权和
添加时不一致」）。这里锁住：弹窗有验证码区块、端点取 manifest、登录后走
``apply()`` 覆盖已有账号（不新建）。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_reauth_modal_has_sms_block():
    html = _text("templates/dashboard.html")
    for el in ('id="reauth-sms"', 'id="reauth-sms-phone"', 'id="reauth-sms-code"',
               'id="reauth-sms-send"', 'id="reauth-sms-login"'):
        assert el in html, f"重新授权弹窗缺少 {el}"


def test_add_modal_sms_tip_is_platform_driven():
    """添加弹窗的验证码提示不能再写死 AutoClaw（Loomy 也走这个区块）。"""
    html = _text("templates/dashboard.html")
    js = _text("static/app.js")
    assert 'id="add-sms-tip"' in html
    assert "AutoClaw 国内版上游没有 OAuth" not in html
    assert 'document.getElementById("add-sms-tip")' in js


def test_reauth_js_reuses_manifest_sms_flow():
    js = _text("static/app.js")
    assert "async sendSmsCode()" in js
    assert "async loginSms()" in js
    # 端点必须来自 manifest（auth.sms），不能把 Loomy/AutoClaw 的路径写死在前端
    assert "smsFlowOf(a.platform)" in js
    assert "/api/oauth/loomy/sms/login" not in js
    # 验证码登录拿到凭证后覆盖已有账号，而不是新建
    assert "await this.apply(a.platform, newUid, res.credentials)" in js


def test_sms_platforms_declare_manifest_endpoints():
    from app.platforms import _registry

    for key in ("loomy", "autoclaw"):
        spec = _registry._all()[key].spec
        assert spec.auth.type == "sms"
        assert spec.auth.sms.get("send", "").endswith("/sms/send")
        assert spec.auth.sms.get("login", "").endswith("/sms/login")
