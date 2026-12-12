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


APP_JS_ORDER = ("app-core.js", "app-plugins.js", "app-tree.js", "app-auth.js",
                "app-accounts.js", "app-settings.js", "app-data.js", "app-proxy.js")


def _app_js() -> str:
    """前端逻辑按职责拆成多个经典脚本；静态断言按加载顺序拼接后统一检查。"""
    return chr(10).join(_text(f"static/{name}") for name in APP_JS_ORDER)


def test_reauth_modal_has_sms_block():
    html = _text("templates/dashboard.html")
    for el in ('id="reauth-sms"', 'id="reauth-sms-phone"', 'id="reauth-sms-code"',
               'id="reauth-sms-send"', 'id="reauth-sms-login"'):
        assert el in html, f"重新授权弹窗缺少 {el}"


def test_add_modal_sms_tip_is_platform_driven():
    """添加弹窗的验证码提示不能再写死 AutoClaw（Loomy 也走这个区块）。"""
    html = _text("templates/dashboard.html")
    js = _app_js()
    assert 'id="add-sms-tip"' in html
    assert "AutoClaw 国内版上游没有 OAuth" not in html
    assert 'document.getElementById("add-sms-tip")' in js


def test_reauth_js_reuses_manifest_sms_flow():
    js = _app_js()
    assert "async sendSmsCode()" in js
    assert "async loginSms()" in js
    # 端点必须来自 manifest（auth.sms），不能把 Loomy/AutoClaw 的路径写死在前端
    assert "smsFlowOf(a.platform)" in js
    assert "/api/oauth/loomy/sms/login" not in js
    # 验证码登录拿到凭证后覆盖已有账号，而不是新建
    assert "await this.apply(a.platform, newUid, res.credentials)" in js


def test_sms_login_is_default_and_cookie_is_switchable():
    """两种方式都要在：默认手机验证码，可切换为 Cookie/凭证（添加与重新登录一致）。"""
    html = _text("templates/dashboard.html")
    js = _app_js()
    # 两个弹窗都有「手机验证码 / Cookie·凭证」切换，默认高亮手机验证码
    for prefix, cls in (("add", "AddModal"), ("reauth", "ReauthModal")):
        assert f'id="{prefix}-method-switch"' in html
        assert f"{cls}.setMethod('sms')" in html
        assert f"{cls}.setMethod('cred')" in html
    assert 'class="login-method is-active" data-method="sms"' in html
    # 打开时默认走验证码；粘贴框只有切换后才显示
    assert 'this.method = both ? "sms" : "";' in js
    assert 'if (both) this.setMethod("sms");' in js
    assert js.count("setMethod(method) {") >= 2
    # 「两种方式都有」由 manifest 判定（sms + paste；meta 只序列化开启粘贴的平台，
    # 没有 enabled 字段，别再用 paste.enabled 判定否则切换条永远不出现）
    assert "function hasBothLoginFlows(platform)" in js
    assert "!!platformMeta(platform)?.paste;" in js
    assert "?.paste?.enabled" not in js
    assert "hasBothLoginFlows(a.platform)" in js
    # 登录按钮直接写「恢复该账号」，不再叫「覆盖凭证」
    assert "登录并恢复该账号" in html
    # 账号名里没有完整手机号时，提示上次登录的尾号
    assert 'id="reauth-sms-hint"' in html
    assert "a.phone_tail" in js
    # 旧的单一「或粘贴」按钮已被方式切换取代
    assert 'id="reauth-paste-toggle"' not in html


def test_expired_account_row_has_quick_reauth_entry():
    """失效账号行内直接给重新登录入口，而不是只能进账号设置再找。"""
    js = _app_js()
    assert "const quotaExpired = !!a.quota?.expired;" in js
    assert 'data-reauth="${a.id}"' in js
    assert "ReauthModal.open(el.dataset.reauth)" in js


def test_duplicate_add_recovers_existing_account():
    """「添加」撞上已有账号时，用这次登录恢复它（保持名称/分组/启用状态）。"""
    js = _app_js()
    assert "async recoverExisting(platform, uid, credentials, fallbackMsg)" in js
    assert "findTreeAccount(platform, uid)" in js
    assert "await ReauthModal.apply(platform, uid, credentials)" in js


def test_sms_platforms_declare_manifest_endpoints():
    from app.platforms import _registry

    for key in ("loomy", "autoclaw"):
        spec = _registry._all()[key].spec
        assert spec.auth.type == "sms"
        assert spec.auth.sms.get("send", "").endswith("/sms/send")
        assert spec.auth.sms.get("login", "").endswith("/sms/login")
