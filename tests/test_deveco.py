"""DevEco Code（华为）平台纯逻辑回归（离线，不联网）。

覆盖：协议工具（原生 id/会话亲和/停用识别/模型映射）、停用 hold 存储、
网页授权回调解析与换票、JWT 校验/续期/测活、额度（积分 + 用量窗口回退）、
流式/非流式反代（首帧拒绝探测、停用记录、exitSessionQueue、推理参数注入、
会话/任务 id 亲和）、凭证规范化与错误分类。
"""
import asyncio
import base64
import json
import time

import pytest

import atexit
import shutil
import sys
import tempfile
from pathlib import Path

from app import config
from app.platforms.base import PlatformError

# 本包以外部插件形态分发（ext_plugins/deveco）；测试按宿主的 plugins.<key> 命名空间导入，
# 与安装到 DATA_DIR/plugins/deveco 后的真实导入路径一致（用真实 namespace 目录，
# 避免伪造静态 __path__ 遮蔽后续外部插件安装测试的 sys.path 发现）。
_EXT_PLUGIN_ROOT = Path(__file__).resolve().parent.parent / "ext_plugins"
_NS_PARENT = Path(tempfile.mkdtemp(prefix="deveco-plugin-src-"))
(_NS_PARENT / "plugins").mkdir()
shutil.copytree(_EXT_PLUGIN_ROOT / "deveco", _NS_PARENT / "plugins" / "deveco",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
sys.path.insert(0, str(_NS_PARENT))
atexit.register(shutil.rmtree, _NS_PARENT, True)

from plugins.deveco import client as deveco_client  # noqa: E402
from plugins.deveco import credits as deveco_credits  # noqa: E402
from plugins.deveco import oauth as deveco_oauth  # noqa: E402
from plugins.deveco import protocol as P  # noqa: E402
from plugins.deveco import proxy as deveco_proxy  # noqa: E402
from plugins.deveco import router as deveco_router  # noqa: E402
from plugins.deveco import spec as deveco_spec  # noqa: E402
from plugins.deveco import store as deveco_store  # noqa: E402
from plugins.deveco.client import DevEcoClient  # noqa: E402


# ---------------------------------------------------------------------------
# 夹具与假响应
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(deveco_proxy, "_timezone_name", lambda: "Asia/Shanghai")
    deveco_store.clear_holds_cache()
    deveco_store.reset_chat_ids()
    P.reset_models_cache()
    yield
    deveco_store.clear_holds_cache()
    deveco_store.reset_chat_ids()
    P.reset_models_cache()


def _b64(obj) -> str:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _jwt(claims=None, sig="sig") -> str:
    claims = {"userId": "hw-1001", "userName": "hua", "exp": int(time.time()) + 86400 * 30,
              **(claims or {})}
    return f"{_b64({'alg': 'HS256'})}.{_b64(claims)}.{sig}"


class _Resp:
    def __init__(self, status=200, *, text="", chunks=None, content_type="text/event-stream"):
        self.status_code = status
        self._text = text
        self._chunks = chunks if chunks is not None else ([text] if text else [])
        self.headers = {"content-type": content_type} if content_type else {}

    async def aread(self):
        return self._text.encode("utf-8")

    async def aiter_text(self):
        for chunk in self._chunks:
            yield chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Client:
    """按序返回 stream 响应；记录请求与 post（exitSessionQueue）调用。"""

    def __init__(self, responses, posts=None):
        self.responses = list(responses)
        self.requests = []
        self.posts = []
        self._posts = list(posts or [])

    def stream(self, method, url, timeout=None, **kwargs):
        self.requests.append({"method": method, "url": url, "timeout": timeout,
                              "headers": kwargs.get("headers"),
                              "content": kwargs.get("content")})
        return self.responses.pop(0)

    async def post(self, url, headers=None, timeout=None, **kwargs):
        self.posts.append({"url": url, "headers": headers, "timeout": timeout})
        return self._posts.pop(0) if self._posts else _Resp(200, text="ok", content_type="application/json")


_JWT = _jwt()
_REFRESH = {"refreshToken": _JWT, "accessToken": "access-old", "expiresAt": 0}
_ACCOUNT = {"id": "dv-1", "platform": "deveco", "_cred": dict(_REFRESH)}
_MODEL_BODY = {
    "model": "m1",
    "messages": [{"role": "system", "content": "sys"},
                 {"role": "user", "content": "hello"}],
}
_OK_CHAT = {"id": "chatcmpl-1", "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1}}


# ---------------------------------------------------------------------------
# 协议工具
# ---------------------------------------------------------------------------
def test_european_timezone():
    assert P.european_timezone("Europe/Berlin")
    assert P.european_timezone("CET")
    assert not P.european_timezone("Asia/Shanghai")
    assert not P.european_timezone("")
    assert not P.european_timezone(None)


def test_jwt_helpers():
    token = _jwt({"exp": 1767225600})
    assert P.is_jwt_shape(token)
    assert not P.is_jwt_shape("a.b")
    assert not P.is_jwt_shape("")
    assert P.decode_jwt(token)["userId"] == "hw-1001"
    assert P.jwt_expiry(token) == 1767225600.0
    assert P.jwt_expiry("bad") is None
    assert P.jwt_expiry(_jwt({"exp": 0})) is None
    assert P.jwt_from_input("  " + token + "  ") == token
    assert P.jwt_from_input(json.dumps({"jwtToken": token})) == token
    assert P.jwt_from_input(json.dumps({"refresh": token})) == token
    assert P.jwt_from_input('{"foo": 1}') == ""
    assert P.jwt_from_input("{bad json") == ""


def test_native_ids_shape_and_stability():
    assert P.ID_SHAPE_SES.match(P.id_from("ses", "seed-1"))
    assert P.ID_SHAPE_MSG.match(P.id_from("msg", "seed-1"))
    assert len(P.id_from("ses", "seed-1")) == 30
    assert P.id_from("ses", "seed-1") == P.id_from("ses", "seed-1")
    assert P.id_from("ses", "seed-1") != P.id_from("ses", "seed-2")
    fresh = P.fresh_id("ses", 1700000000000)
    assert P.ID_SHAPE_SES.match(fresh) and fresh.startswith("ses_bcfe56800001")
    other = P.fresh_id("ses", 1700000000000)
    assert other != fresh
    assert P.session_of("ses_" + "0" * 12 + "A" * 14) == "ses_" + "0" * 12 + "A" * 14
    assert P.ID_SHAPE_SES.match(P.session_of("caller-session"))
    assert P.session_of("caller-session") == P.session_of("caller-session")
    assert P.ID_SHAPE_SES.match(P.session_of(""))


def test_opening_session_task_affinity():
    msgs = [{"role": "system", "content": "s"},
            {"role": "user", "content": "u1"}]
    opener = P.opening_of(msgs, "seed")
    assert "u1" in opener
    # 同一轮的工具步骤不改开头
    step2 = msgs + [{"role": "assistant", "content": "call"},
                    {"role": "tool", "content": "result"}]
    assert P.opening_of(step2, "seed") == opener
    # 同一会话追加后续轮次仍复用开头（首条 user 消息之前的内容决定会话）
    next_turn = step2 + [{"role": "user", "content": "u2"}]
    assert P.opening_of(next_turn, "seed") == opener
    # 新会话（首条 user 消息不同）换开头
    fresh_turn = [{"role": "system", "content": "s"}, {"role": "user", "content": "other"}]
    assert P.opening_of(fresh_turn, "seed") != opener
    assert P.opening_of([{"role": "system", "content": "only"}], "seed") == ""
    assert P.opening_of(None, "seed") == ""
    session = P.session_of(opener)
    task1 = P.task_of(session, msgs)
    assert P.ID_SHAPE_MSG.match(task1)
    assert P.task_of(session, step2) == task1         # 同一轮的工具步骤同 task
    assert P.task_of(session, next_turn) != task1     # 新用户消息换 task
    assert P.task_of(session, []) != P.task_of(session, [])


def test_suspension_detection():
    from datetime import datetime
    at = datetime(2027, 1, 4, 12, 24, tzinfo=P.BEIJING_TZ).timestamp()
    now = at - 86400.0
    text = ("Your account has been temporarily suspended due to multiple anomalous "
            "usage records. Access will be restored at 2027-01-04 12:24.")
    hold = P.suspension_of(text, now)
    assert hold is not None
    assert abs(hold["until"] - at) < 1
    assert "suspended" in hold["said"]
    # 中文文案 + 已过期时间 → 10 分钟后重试
    cn = "您的账号已被封禁，恢复时间：2020-01-01 00:00"
    hold2 = P.suspension_of(cn, now)
    assert hold2 and abs(hold2["until"] - (now + 10 * 60)) < 1
    # 无时间 → 24 小时；超 60 天截断
    hold3 = P.suspension_of("account has been suspended", now)
    assert abs(hold3["until"] - (now + 24 * 3600)) < 1
    far = "account has been suspended at 2099-01-01 00:00"
    hold4 = P.suspension_of(far, now)
    assert abs(hold4["until"] - (now + 60 * 24 * 3600)) < 1
    # JSON 包装内 error.message
    wrapped = json.dumps({"error": {"message": text}}, ensure_ascii=False)
    assert P.suspension_of(wrapped, now) is not None
    assert P.suspension_of('{"error":{"message":"quota"}}', now) is None
    words = P.suspended_words(hold)
    assert "北京时间" in words and "重新登录" in words and "suspended" in words
    reply = P.suspended_reply(hold)
    assert reply["error"]["code"] == "account_suspended"
    assert reply["error"]["type"] == "permission_error"
    assert len(P.suspended_key(_JWT)) == 16


def test_models_of_mapping():
    body = {
        "code": 200,
        "body": {"inner_models": [
            {"group_name": "G1", "task_default_model_map": {"blacklist": "bad1, bad2"}},
            {"group_name_cn": "盘古", "task_default_model_map": {"blacklist": "excluded"},
             "model_configs": [
                 {"model_id": "excluded"},
                 {"model_id": "m1", "thinking_mode": "on", "tool_call_mode": "tool_calls",
                  "input_modalities": ["text", "image", "weird"],
                  "context_window": "200000", "output": "16384",
                  "reasoning_effort": json.dumps({"level": ["low", "high"], "default": "high"})},
                 {"model_id": "m1", "context_window": 1},   # 重复跳过
                 {"model_id": "m2", "thinking_mode": "off",
                  "reasoning_effort": json.dumps(["low", "medium"])},
                 {"model_id": "m3", "context_window": "x", "output": "abc"},
                 {"model_id": ""},
             ]},
        ]},
    }
    rows = P.models_of(body)
    assert list(rows) == ["m1", "m2", "m3"]
    assert rows["m1"]["reasoning"] is True and rows["m1"]["tool_call"] is True
    assert rows["m1"]["attachment"] is True
    assert rows["m1"]["context_window"] == 200000
    assert rows["m1"]["limit"] == {"context": 200000, "output": 16384}
    assert rows["m1"]["variants"] == {"low": {"reasoningEffort": "low"},
                                      "high": {"reasoningEffort": "high"}}
    assert rows["m1"]["options"] == {"reasoningEffort": "high"}
    assert rows["m1"]["family"] == "盘古"
    assert rows["m2"]["reasoning"] is False and "variants" not in rows["m2"]
    assert rows["m2"]["modalities"]["input"] == ["text"]
    assert rows["m3"]["context_window"] == 32768
    assert rows["m3"]["limit"]["output"] == 8192
    with pytest.raises(ValueError):
        P.models_of({"code": 500})
    with pytest.raises(ValueError):
        P.models_of({"code": 200, "body": {}})


# ---------------------------------------------------------------------------
# 停用 hold 存储与 Chat-Id
# ---------------------------------------------------------------------------
def test_store_hold_persists_and_expires():
    now = 1_000_000.0
    deveco_store.add_hold(_JWT, {"said": "banned", "until": now + 60})
    got = deveco_store.get_hold(_JWT, now)
    assert got == {"said": "banned", "until": now + 60}
    # 换路径缓存（模拟重启）后仍从文件读到
    deveco_store.clear_holds_cache()
    assert deveco_store.get_hold(_JWT, now)["said"] == "banned"
    assert deveco_store.get_hold(_JWT, now + 61) is None
    assert deveco_store.get_hold("", now) is None
    deveco_store.clear_holds_cache()
    assert deveco_store.get_hold(_JWT, now + 61) is None   # 到期删除已落盘


def test_store_chat_id_stable_and_fifo(monkeypatch):
    monkeypatch.setattr(deveco_store, "_CHAT_IDS_MAX", 2)
    a = deveco_store.chat_id_for("s1")
    b = deveco_store.chat_id_for("s2")
    assert len(a) == 32 and len(b) == 32 and a != b
    assert deveco_store.chat_id_for("s1") == a
    c = deveco_store.chat_id_for("s3")       # 淘汰最久未用的 s2
    assert deveco_store.chat_id_for("s1") == a
    assert deveco_store.chat_id_for("s3") == c
    assert deveco_store.chat_id_for("s2") != b


# ---------------------------------------------------------------------------
# 网页授权 / JWT 校验
# ---------------------------------------------------------------------------
def test_build_authorize_url_and_parse_callback():
    state = "st-123"
    url = deveco_oauth.build_authorize_url(state, 10101)
    assert url.startswith(f"{P.STUDIO}{P.LOGIN_APPLY_PATH}?")
    assert "port=10101" in url and "appid=1008" in url and f"code={state}" in url
    full = f"http://127.0.0.1:10101/callback?code={state}&tempToken=abc%26x&siteId=1"
    params = deveco_oauth.parse_callback(full)
    assert params["code"] == state and params["tempToken"] == "abc&x" and params["siteId"] == "1"
    assert deveco_oauth.parse_callback("http://localhost:10101/callback?code=x")["code"] == "x"
    assert deveco_oauth.parse_callback("http://[::1]:10101/callback?code=y")["code"] == "y"
    assert deveco_oauth.parse_callback("/callback?code=z")["code"] == "z"
    assert deveco_oauth.parse_callback("code=z&tempToken=t")["code"] == "z"
    for bad in ("", "https://evil.example.com/callback?code=x",
                "http://127.0.0.1:10101/other?code=x", "ftp://127.0.0.1/callback?code=x",
                "just-text"):
        with pytest.raises(PlatformError):
            deveco_oauth.parse_callback(bad)


def test_validate_callback_rules():
    with pytest.raises(deveco_oauth.CallbackMismatch):
        deveco_oauth.validate_callback({"code": "other", "tempToken": "t", "siteId": "1"}, "state")
    with pytest.raises(PlatformError, match="取消"):
        deveco_oauth.validate_callback({"code": "state", "quit": "true"}, "state")
    with pytest.raises(PlatformError, match="tempToken"):
        deveco_oauth.validate_callback({"code": "state", "siteId": "1"}, "state")
    with pytest.raises(PlatformError, match="中国大陆"):
        deveco_oauth.validate_callback({"code": "state", "tempToken": "t", "siteId": "2"}, "state")
    assert deveco_oauth.validate_callback(
        {"code": "state", "tempToken": " t ", "siteId": "1"}, "state") == "t"
    with pytest.raises(PlatformError, match="取消"):
        deveco_oauth.validate_callback({"code": "state", "quit": "access_denied"}, "state")


def test_jwt_for_exchanges_temp_token(monkeypatch):
    seen = {}

    def fake_http(method, url, headers, body=None, **kw):
        seen.update({"method": method, "url": url, "headers": headers, **kw})
        return {"_raw": "  " + _JWT + "\n", "_status": 200}

    monkeypatch.setattr(deveco_oauth, "http_request", fake_http)
    assert deveco_oauth.jwt_for("tmp&extra") == _JWT
    assert "tempToken=tmp&" in seen["url"]
    assert "site=CN" in seen["url"] and "appid=1008" in seen["url"]
    assert seen["headers"]["accept-language"] == "zh-CN"
    assert seen["include_status"] is True
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"_raw": "not-a-jwt", "_status": 200})
    with pytest.raises(PlatformError, match="JWT"):
        deveco_oauth.jwt_for("t")
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"_raw": "err", "_status": 500})
    with pytest.raises(PlatformError, match="HTTP 500"):
        deveco_oauth.jwt_for("t")


def test_check_jwt_variants(monkeypatch):
    calls = []

    def fake_http(method, url, headers, body=None, **kw):
        calls.append(headers)
        return {"status": True, "userInfo": {
            "accessToken": "acc-1", "nationalCode": "cn", "realName": "true"}, "_status": 200}

    monkeypatch.setattr(deveco_oauth, "http_request", fake_http)
    got = deveco_oauth.check_jwt(_JWT, True)
    assert got == {"access": "acc-1", "real_name": True}
    assert calls[0]["refresh"] == "true" and calls[0]["jwtToken"] == _JWT
    # realName 布尔 true
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"status": True, "userInfo": {
                            "accessToken": "a", "nationalCode": "CN", "realName": True}})
    assert deveco_oauth.check_jwt(_JWT, False)["real_name"] is True
    # 非大陆账号 → JwtExpired
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"status": True, "userInfo": {
                            "accessToken": "a", "nationalCode": "US", "realName": "true"}})
    with pytest.raises(deveco_oauth.JwtExpired, match="中国大陆"):
        deveco_oauth.check_jwt(_JWT)
    # status 非真 / 缺 accessToken → JwtExpired
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"status": False, "userInfo": {"accessToken": "a"}})
    with pytest.raises(deveco_oauth.JwtExpired):
        deveco_oauth.check_jwt(_JWT)
    # 401/403 → JwtExpired
    for code in (401, 403):
        monkeypatch.setattr(deveco_oauth, "http_request",
                            lambda *a, _c=code, **k: {"_raw": "no", "_status": _c})
        with pytest.raises(deveco_oauth.JwtExpired):
            deveco_oauth.check_jwt(_JWT)
    # 非 200 普通错误 → PlatformError（非 JwtExpired）
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"_raw": "bad", "_status": 502})
    with pytest.raises(PlatformError) as ei:
        deveco_oauth.check_jwt(_JWT)
    assert not isinstance(ei.value, deveco_oauth.JwtExpired)
    # 非 JSON
    monkeypatch.setattr(deveco_oauth, "http_request",
                        lambda *a, **k: {"_raw": "<html>", "_status": 200})
    with pytest.raises(PlatformError, match="未返回 JSON"):
        deveco_oauth.check_jwt(_JWT)


def test_signed_in_refresh_recheck_and_credentials(monkeypatch):
    calls = []

    def fake_check(jwt, refresh=False):
        calls.append(refresh)
        if refresh:
            return {"access": "acc-new", "real_name": True}
        return {"access": "acc-old", "real_name": False}

    monkeypatch.setattr(deveco_oauth, "check_jwt", fake_check)
    cred = deveco_oauth.signed_in(_JWT, 1000.0)
    assert calls == [False, True]
    assert cred["accessToken"] == "acc-new" and cred["refreshToken"] == _JWT
    assert cred["expiresAt"] == 1000.0 + 1800 and cred["issuedAt"] == 1000.0
    assert cred["uid"] == "hw-1001" and cred["username"] == "hua"

    monkeypatch.setattr(deveco_oauth, "check_jwt",
                        lambda jwt, refresh=False: {"access": "a", "real_name": False})
    with pytest.raises(PlatformError, match="实名"):
        deveco_oauth.signed_in(_JWT, 1000.0)


def test_complete_login_chains_exchange_and_signin(monkeypatch):
    monkeypatch.setattr(deveco_oauth, "jwt_for", lambda tmp: _JWT)
    monkeypatch.setattr(deveco_oauth, "check_jwt",
                        lambda jwt, refresh=False: {"access": "acc", "real_name": True})
    cred = deveco_oauth.complete_login("temp")
    assert cred["refreshToken"] == _JWT and cred["accessToken"] == "acc"


# ---------------------------------------------------------------------------
# DevEcoClient：续期 / 测活 / 模型 / 额度
# ---------------------------------------------------------------------------
def _client(cred=None) -> DevEcoClient:
    return DevEcoClient(dict(cred or _REFRESH), None)


def test_client_refresh_outcomes(monkeypatch):
    c = _client({"refreshToken": _JWT, "expiresAt": 0})
    monkeypatch.setattr(deveco_oauth, "check_jwt",
                        lambda jwt, refresh=False: {"access": "acc2", "real_name": True})
    assert c.refresh() is True
    assert c.cred["accessToken"] == "acc2" and c.cred["expiresAt"] > time.time()
    assert c.cred["refreshToken"] == _JWT and c.cred.get("_refresh_rejected") is False

    def expired(jwt, refresh=False):
        raise deveco_oauth.JwtExpired("http 401")

    monkeypatch.setattr(deveco_oauth, "check_jwt", expired)
    assert c.refresh() is False
    assert c.cred["_refresh_rejected"] is True

    c2 = _client({"refreshToken": _JWT, "expiresAt": 0})
    monkeypatch.setattr(deveco_oauth, "check_jwt",
                        lambda jwt, refresh=False: (_ for _ in ()).throw(PlatformError("网络请求失败")))
    assert c2.refresh() is False
    assert not c2.cred.get("_refresh_rejected")       # 网络错误不算登录失效
    assert c2.cred["expiresAt"] == 0

    c3 = _client({"refreshToken": _JWT, "expiresAt": 0})
    monkeypatch.setattr(deveco_oauth, "check_jwt",
                        lambda jwt, refresh=False: {"access": "acc", "real_name": False})
    assert c3.refresh() is False
    assert c3.cred["_refresh_rejected"] is True


def test_client_probe_validates_shape_and_signs_in(monkeypatch):
    c = _client({"refreshToken": "bad"})
    with pytest.raises(PlatformError, match="JWT"):
        c.probe()
    monkeypatch.setattr(deveco_oauth, "signed_in", lambda jwt, now: {
        "accessToken": "acc", "refreshToken": jwt, "expiresAt": now + 1800,
        "issuedAt": now, "uid": "u1"})
    c2 = _client({"refreshToken": _JWT, "stale": "x"})
    cred = c2.probe()
    assert cred == {"accessToken": "acc", "refreshToken": _JWT,
                    "expiresAt": cred["expiresAt"], "issuedAt": cred["issuedAt"], "uid": "u1"}
    assert "stale" not in c2.cred


def test_client_fetch_models_uses_auth_and_suspension(monkeypatch):
    calls = []

    def fake_http(method, url, headers, body=None, **kw):
        calls.append({"method": method, "url": url, "headers": headers, **kw})
        return {"code": 200, "body": {"inner_models": [
            {"group_name": "g", "task_default_model_map": {},
             "model_configs": [{"model_id": "m1", "thinking_mode": "on",
                                "context_window": 1000, "output": 100},
                               {"model_id": "m2"}]}]}, "_status": 200}

    monkeypatch.setattr(deveco_client, "http_request", fake_http)
    c = _client({"refreshToken": _JWT, "accessToken": "acc"})
    rows = c.fetch_models()
    assert [r["id"] for r in rows] == ["m1", "m2"]
    assert rows[0] == {"id": "m1", "name": "m1", "context_window": 1000}
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == f"{P.STUDIO}{P.MODEL_CONFIG_PATH}"
    assert calls[0]["headers"]["Authorization"] == "Bearer acc"
    assert P.known_model("m1")["reasoning"] is True

    # 403 带停用文案 → 记 hold 并报停用
    monkeypatch.setattr(deveco_client, "http_request", lambda *a, **k: {
        "_status": 403,
        "error": {"message": "Your account has been suspended. Restored at 2027-01-04 12:24."}})
    c2 = _client({"refreshToken": _JWT, "accessToken": "acc"})
    with pytest.raises(PlatformError, match="暂停"):
        c2.fetch_models()
    assert deveco_store.get_hold(_JWT) is not None
    # 已有 hold 时不再请求网络
    calls2 = []
    monkeypatch.setattr(deveco_client, "http_request", lambda *a, **k: calls2.append(1))
    with pytest.raises(PlatformError, match="暂停"):
        c2.fetch_models()
    assert calls2 == []
    # 403 非停用 → 拒绝登录提示
    monkeypatch.setattr(deveco_client, "http_request", lambda *a, **k: {"_status": 403, "error": "no"})
    c3 = _client({"refreshToken": _jwt({"userId": "other"}), "accessToken": "acc"})
    with pytest.raises(PlatformError, match="HTTP 403"):
        c3.fetch_models()


def test_client_query_credits_raw_and_fallback(monkeypatch):
    calls = []

    class _FakeHTTP:
        def __init__(self):
            self.credit = {"code": 200, "data": {"availableCredit": "10",
                                                "totalUsedCredit": 5,
                                                "totalGrantedCredit": 15}, "_status": 200}
            self.quota = {"data": {"userHourly": {"enabled": True, "usage": {"u": {"total": 10, "used": 3}}}},
                                  "_status": 200}

        def __call__(self, method, url, headers, body=None, **kw):
            calls.append({"method": method, "url": url, "headers": headers})
            if "credit/query" in url:
                return self.credit
            return self.quota

    fake = _FakeHTTP()
    monkeypatch.setattr(deveco_client, "http_request", fake)
    c = _client({"refreshToken": _JWT, "accessToken": "acc"})
    raw = c.query_credits_detail()
    assert raw["_deveco_usage"] is True
    assert raw["credits"]["status"] == 200
    assert raw["credits"]["body"]["data"]["availableCredit"] == "10"
    assert "quota" not in raw
    assert calls[0]["headers"]["lang"] == "cn"
    assert calls[0]["headers"]["Content-Type"] == "application/json;charset=UTF-8"
    parsed = deveco_credits.parse_deveco(raw)
    assert parsed["ok"] and parsed["remaining"] == 10 and parsed["capacity"] == 15 and parsed["used"] == 5

    # Credits 未开通（code 409）→ 拉用量窗口
    fake.credit = {"code": 409, "message": "not enabled", "_status": 200}
    raw2 = c.query_credits_detail()
    assert "quota" in raw2
    assert len(calls) == 3 and "queryUsageQuota" in calls[2]["url"]
    assert calls[2]["headers"]["Chat-Id"] and len(calls[2]["headers"]["Chat-Id"]) == 32
    assert calls[2]["headers"]["lang"] == "cn"

    # status 401 + code 124002 也回退
    fake.credit = {"code": 124002, "_status": 401}
    assert "quota" in c.query_credits_detail()

    # 无 token
    c_none = _client({"refreshToken": _JWT})
    raw3 = c_none.query_credits_detail()
    assert raw3["credits"]["status"] == 401 and raw3["credits"]["body"] is None

    # hold 时直接返回 _suspended
    deveco_store.add_hold(_JWT, {"said": "banned", "until": time.time() + 60})
    raw4 = c.query_credits_detail()
    assert "credits" not in raw4 and raw4["_suspended"]["said"] == "banned"


# ---------------------------------------------------------------------------
# 额度解析（plugins.deveco.credits.parse_deveco）
# ---------------------------------------------------------------------------
def _credits(status=200, body=None, text="", quota=None):
    payload = {"_deveco_usage": True,
               "credits": {"status": status, "body": body, "text": text}}
    if quota is not None:
        payload["quota"] = quota
    return payload


def test_parse_deveco_credits_success_and_errors():
    ok = _credits(body={"code": 200, "data": {
        "availableCredit": "7.5", "totalUsedCredit": "2.5", "totalGrantedCredit": 10}})
    out = deveco_credits.parse_deveco(ok)
    assert out["ok"] and out["quota_parsed"] is True
    assert out["remaining"] == 7.5 and out["capacity"] == 10 and out["used"] == 2.5
    assert out["segments"] == [{"remaining": 7.5, "total": 10, "expires_at": None,
                                "source": "Credits 积分", "kind": "", "package_code": "credits"}]
    # 没有 total → capacity = balance，used 记为 0
    out2 = deveco_credits.parse_deveco(_credits(body={"code": 200, "data": {"availableCredit": 3}}))
    assert out2["ok"] and out2["remaining"] == 3 and out2["capacity"] == 3 and out2["used"] == 0
    # 缺可用余额
    out3 = deveco_credits.parse_deveco(_credits(body={"code": 200, "data": {}}))
    assert not out3["ok"] and "可用积分余额" in out3["error"]
    # 登录失效
    for payload in (
        _credits(body={"code": 401}),
        _credits(body={"code": 500, "errorCode": 4016}),
        _credits(body={"errorCode": "5002"}),
        _credits(status=401, body={"code": 999}),
    ):
        got = deveco_credits.parse_deveco(payload)
        assert not got["ok"] and got["expired"] is True
    # 其它业务错误
    got = deveco_credits.parse_deveco(_credits(status=500, body={"code": 500, "message": "服务繁忙"}))
    assert not got["ok"] and got["error"] == "服务繁忙"
    got = deveco_credits.parse_deveco(_credits(status=500, body={"code": 500}))
    assert not got["ok"] and "HTTP 500" in got["error"]
    # 非 dict / 缺 credits / 停用
    assert not deveco_credits.parse_deveco("oops")["ok"]
    assert not deveco_credits.parse_deveco({})["ok"]
    held = deveco_credits.parse_deveco({"_deveco_usage": True,
                                      "_suspended": {"said": "banned", "until": time.time() + 60}})
    assert not held["ok"] and "暂停" in held["error"]
    assert deveco_credits.parse_deveco(ok)["ok"]


def test_parse_deveco_quota_fallback_windows():
    quota_body = {"data": {
        "userHourly": {"enabled": True, "nextResetTime": "2026-12-29T12:00:00Z",
                       "usage": {"first": {"total": "100", "used": "40"}}},
        "userWeekly": {"enabled": False, "usage": {"u": {"total": 1000, "used": 0}}},
        "userMonthly": {"enabled": True, "nextResetTime": "2027-01-01T00:00:00Z",
                        "usage": {"u": {"total": 500, "used": "600"}}},
        "userDaily": {"enabled": True, "usage": {"u": {"total": 999, "used": 0}}},
    }}
    payload = _credits(status=200, body={"code": 409},
                       quota={"status": 200, "body": quota_body, "text": ""})
    out = deveco_credits.parse_deveco(payload)
    assert out["ok"] and out["quota_parsed"] is True
    # remaining = max(0,100-40)+max(0,500-600)=60；capacity=600；used=40+600=640
    assert out["remaining"] == 60 and out["capacity"] == 600 and out["used"] == 640
    # 周窗口 disabled；月窗口归零后不出 segment（remaining=0 被 _sort_segments 过滤）
    assert [s["package_code"] for s in out["segments"]] == ["deveco_userHourly"]
    seg = out["segments"][0]
    assert seg["source"] == "小时额度" and seg["remaining"] == 60 and seg["total"] == 100
    assert seg["expires_at"] == 1798545600.0
    # 未开通回退：404 与 501
    for st in (404, 501):
        out2 = deveco_credits.parse_deveco(_credits(status=st, quota={
            "status": 200, "body": {"data": {"userHourly": {
                "enabled": True, "usage": {"u": {"total": 10, "used": 1}}}}}, "text": ""}))
        assert out2["ok"] and out2["remaining"] == 9
    # quota 非 2xx / 空窗口
    bad = deveco_credits.parse_deveco(_credits(body={"code": 409},
                                             quota={"status": 500, "body": {}}))
    assert not bad["ok"] and "HTTP 500" in bad["error"]
    empty = deveco_credits.parse_deveco(_credits(body={"code": 409},
                                               quota={"status": 200, "body": {"data": {}}}))
    assert not empty["ok"] and "用量窗口" in empty["error"]


# ---------------------------------------------------------------------------
# 凭证规范化 / 账号视图 / 错误分类
# ---------------------------------------------------------------------------
def test_spec_normalize_validate_uid_view():
    spec = deveco_spec.SPEC
    assert deveco_spec.normalize_credentials(spec, {"refreshToken": " " + _JWT, "accessToken": "a",
                                                    "expiresAt": 123}) == {
        "refreshToken": _JWT, "accessToken": "a", "expiresAt": 123}
    assert deveco_spec.normalize_credentials(spec, {"jwtToken": "Bearer " + _JWT, "x": 1}) == {
        "refreshToken": _JWT, "x": 1}
    assert deveco_spec.normalize_credentials(spec, {"accessToken": _JWT, "expiresAt": 1,
                                                    "issuedAt": 2}) == {"refreshToken": _JWT}
    assert deveco_spec.normalize_credentials(spec, {"accessToken": "opaque"}) == {"accessToken": "opaque"}
    assert deveco_spec.normalize_credentials(spec, None) == {}
    assert deveco_spec.validate_credentials(spec, {"refreshToken": _JWT}) is True
    assert deveco_spec.validate_credentials(spec, {"refreshToken": "a.b"}) is False
    assert deveco_spec.validate_credentials(spec, {}) is False
    assert deveco_spec.uid_of_credentials({"refreshToken": _JWT}) == "hw-1001"
    assert deveco_spec.uid_of_credentials({"refreshToken": _JWT, "uid": "u-x"}) == "u-x"
    view = deveco_spec.account_view({"credentials": json.dumps({"refreshToken": _JWT})})
    assert view["token_masked"] and view["token_expires_at"] > time.time()
    assert deveco_spec.account_view({"credentials": "{}"})["token_expires_at"] is None
    # 无 exp 的 JWT 不展示到期
    no_exp = f"{_b64({'alg': 'x'})}.{_b64({'userId': '1'})}.s"
    assert deveco_spec.account_view({"credentials": json.dumps({"refreshToken": no_exp})})["token_expires_at"] is None


def test_spec_classify_extra_and_manifest():
    from app.services.proxy import pool
    assert deveco_spec.classify_extra(403, '{"error":{"code":"account_suspended"}}') == pool.ERR_RESTRICTED
    assert deveco_spec.classify_extra(403, '{"error":{"type":"UserSessionLimitExceeded"}}') == pool.ERR_SOFT_RATE
    assert deveco_spec.classify_extra(
        403, "Your account has been temporarily suspended. Access will be restored at 2027-01-04 12:24."
    ) == pool.ERR_RESTRICTED
    assert deveco_spec.classify_extra(403, '{"error":{"message":"plain"}}') is None
    spec = deveco_spec.SPEC
    assert spec.auth.manual is True and spec.auth.type == "url-poll"
    assert spec.auth.callback_paste["endpoint"] == "/api/oauth/deveco/callback"
    assert spec.auth.callback_paste["validate"]["hosts"] == ["127.0.0.1", "localhost"]
    assert spec.paste.token_field == "refreshToken" and spec.has_checkin is False
    assert spec.max_concurrency == 4 and spec.renewable is True


# ---------------------------------------------------------------------------
# 反代：非流式 / 流式 / 拒绝 / 停用 / 头与亲和
# ---------------------------------------------------------------------------
def _sse(*frames):
    return [f + "\n\n" for f in frames]


def _answer_frame(model="m1", text="hi"):
    return "data: " + json.dumps({"id": "chatcmpl-1", "choices": [
        {"index": 0, "delta": {"content": text}}]}, ensure_ascii=False)


def test_collect_chat_headers_body_and_exit_queue(monkeypatch):
    fake = _Client([_Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    P.remember_models({"m1": {"reasoning": True, "options": {"reasoningEffort": "high"}}})
    caller_body = dict(_MODEL_BODY)
    out = asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, caller_body, "acc-1"))
    assert out == _OK_CHAT
    assert caller_body == _MODEL_BODY                    # 不污染调用方 body
    req = fake.requests[0]
    assert req["url"] == f"{P.STUDIO}{P.NO_STREAM_CHAT_PATH}"
    assert req["method"] == "POST"
    headers = req["headers"]
    assert headers["Authorization"] == "Bearer acc-1"
    assert headers["accept"] == "application/json"
    assert headers["lang"] == "en"
    assert headers["x-deveco-client"] == f"deveco-code@{P.CLIENT_VERSION}"
    assert headers["User-Agent"] == f"deveco/{P.CLIENT_VERSION}"
    assert headers["X-DevEco-Improvement-Enabled"] == "false"
    assert P.ID_SHAPE_SES.match(headers["Session-Id"])
    assert headers["Session-Id"] == headers["x-deveco-session"]
    assert P.ID_SHAPE_MSG.match(headers["x-deveco-task"])
    assert len(headers["Chat-Id"]) == 32
    sent = json.loads(req["content"].decode("utf-8"))
    assert sent["stream"] is False
    assert sent["thinking"] == {"type": "enabled"} and sent["reasoning_effort"] == "high"
    # exitSessionQueue 调用一次，带 modelId 与鉴权
    assert len(fake.posts) == 1
    post = fake.posts[0]
    assert post["url"] == f"{P.STUDIO}{P.EXIT_QUEUE_PATH}?modelId=m1"
    assert post["timeout"] == 5
    assert post["headers"]["Authorization"] == "Bearer acc-1"
    assert post["headers"]["Session-Id"] == headers["Session-Id"]
    assert post["headers"]["Chat-Id"] == headers["Chat-Id"]


def test_collect_chat_respects_explicit_thinking_and_unknown_model(monkeypatch):
    fake = _Client([_Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json"),
                    _Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    P.remember_models({"m1": {"reasoning": True, "options": {"reasoningEffort": "high"}}})
    body = dict(_MODEL_BODY, thinking={"type": "disabled"}, reasoning_effort="low")
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, body, "acc"))
    sent = json.loads(fake.requests[0]["content"])
    assert sent["thinking"] == {"type": "disabled"} and sent["reasoning_effort"] == "low"
    # 未知模型不注入
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, {"model": "unknown",
                                                     "messages": _MODEL_BODY["messages"]}, "acc"))
    sent2 = json.loads(fake.requests[1]["content"])
    assert "thinking" not in sent2 and "reasoning_effort" not in sent2


def test_chat_session_and_task_affinity(monkeypatch):
    fake = _Client([_Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json")
                    for _ in range(3)])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    # 同一轮的工具步骤
    step2 = {"model": "m1", "messages": _MODEL_BODY["messages"] + [
        {"role": "assistant", "content": "call"}, {"role": "tool", "content": "ok"}]}
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, step2, "acc"))
    next_turn = {"model": "m1", "messages": _MODEL_BODY["messages"] + [
        {"role": "assistant", "content": "call"}, {"role": "tool", "content": "ok"},
        {"role": "user", "content": "next"}]}
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, next_turn, "acc"))
    h1, h2, h3 = (r["headers"] for r in fake.requests)
    assert h1["Session-Id"] == h2["Session-Id"] == h3["Session-Id"]
    assert h1["Chat-Id"] == h2["Chat-Id"] == h3["Chat-Id"]
    assert h1["x-deveco-task"] == h2["x-deveco-task"]
    assert h3["x-deveco-task"] != h1["x-deveco-task"]
    # 没有 user 消息 → 每次新会话
    no_user = {"model": "m1", "messages": [{"role": "system", "content": "sys"}]}
    fake2 = _Client([_Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json")
                     for _ in range(2)])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake2)
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, no_user, "acc"))
    asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, no_user, "acc"))
    assert fake2.requests[0]["headers"]["Session-Id"] != fake2.requests[1]["headers"]["Session-Id"]


def test_chat_european_timezone_451_before_network(monkeypatch):
    monkeypatch.setattr(deveco_proxy, "_timezone_name", lambda: "Europe/Berlin")
    fake = _Client([])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei.value.status == 451 and "中国大陆" in ei.value.display
    assert fake.requests == [] and fake.posts == []


def test_collect_chat_refusal_rate_limit_and_non_stream_errors(monkeypatch):
    rate_body = json.dumps({"error": {"code": "403", "type": "UserSessionLimitExceeded"}})
    fake = _Client([_Resp(403, text=rate_body, content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei.value.status == 429 and ei.value.auth_kept is True
    assert len(fake.posts) == 1                      # 非 2xx 照常退出排队
    # 200 JSON 业务拒绝（error.code 503）
    fake2 = _Client([_Resp(200, text=json.dumps({"error": {"code": 503, "message": "busy"}}),
                           content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake2)
    with pytest.raises(deveco_proxy.UpstreamError) as ei2:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei2.value.status == 503 and ei2.value.display == "busy"
    assert len(fake2.posts) == 1
    # 普通 500 保留状态码
    fake3 = _Client([_Resp(500, text="boom", content_type="text/plain")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake3)
    with pytest.raises(deveco_proxy.UpstreamError) as ei3:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei3.value.status == 500 and ei3.value.auth_kept is True
    # 200 非 JSON → 502
    fake4 = _Client([_Resp(200, text="<html>", content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake4)
    with pytest.raises(deveco_proxy.UpstreamError) as ei4:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei4.value.status == 502


def test_suspension_hold_from_non_stream_then_local_block(monkeypatch):
    said = ("Your account has been temporarily suspended due to multiple anomalous "
            "usage records. Access will be restored at 2027-01-04 12:24.")
    body = json.dumps({"error": {"code": "403", "message": said}})
    fake = _Client([_Resp(403, text=body, content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei.value.status == 403
    reply = json.loads(ei.value.body)
    assert reply["error"]["code"] == "account_suspended"
    assert "北京时间" in ei.value.display
    assert len(fake.posts) == 1
    # 第二次请求本地直接拦截：不发网络、不调 exitQueue
    fake2 = _Client([])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake2)
    with pytest.raises(deveco_proxy.UpstreamError) as ei2:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei2.value.status == 403 and json.loads(ei2.value.body)["error"]["code"] == "account_suspended"
    assert fake2.requests == [] and fake2.posts == []


def test_suspended_in_200_json_body(monkeypatch):
    said = "账号已被封禁，恢复时间 2027-01-04 12:24"
    body = json.dumps({"error": {"code": "500", "message": said}}, ensure_ascii=False)
    fake = _Client([_Resp(200, text=body, content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei.value.status == 403
    assert json.loads(ei.value.body)["error"]["code"] == "account_suspended"
    assert deveco_store.get_hold(_JWT) is not None
    # 正常回答即便含“封禁”字样也不误判（带 choices；换新 JWT 避开上面的 hold）
    other_jwt = _jwt({"userId": "hw-2"})
    other_account = {"id": "dv-2", "platform": "deveco", "_cred": {"refreshToken": other_jwt}}
    normal = json.dumps({"id": "x", "choices": [{"message": {"content": "账号已被封禁"}}]})
    fake2 = _Client([_Resp(200, text=normal, content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake2)
    got = asyncio.run(deveco_proxy.collect_chat(other_account, dict(_MODEL_BODY), "acc"))
    assert got["id"] == "x"
    assert deveco_store.get_hold(other_jwt) is None


def test_suspended_in_stream_frame(monkeypatch):
    said = "账号已被封禁，恢复时间 2027-01-04 12:24"
    frame = "data: " + json.dumps({"error": {"message": said}}, ensure_ascii=False)
    fake = _Client([_Resp(200, chunks=_sse(frame))])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        async for _ in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"):
            pass

    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(consume())
    assert ei.value.status == 403
    assert json.loads(ei.value.body)["error"]["code"] == "account_suspended"
    assert deveco_store.get_hold(_JWT) is not None
    assert len(fake.posts) == 1


def test_stream_chat_answers_passthrough_and_split_frames(monkeypatch):
    answer = _answer_frame()
    # 把回答帧从中间拆成两个 chunk，验证跨块组帧；随后 [DONE]
    mid = len(answer) // 2
    chunks = [answer[:mid], answer[mid:] + "\r\n\r\n", "data: [DONE]\r\n\r\n"]
    fake = _Client([_Resp(200, chunks=chunks)])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        out = []
        async for c in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"):
            out.append(c)
        return out

    out = asyncio.run(consume())
    joined = "".join(out)
    assert out[0] == answer + "\n\n"
    assert joined.count("data: [DONE]") == 1
    assert _ACCOUNT.get("_stream_usage") is None
    req = fake.requests[0]
    assert req["url"] == f"{P.STUDIO}{P.CHAT_PATH}"
    assert req["headers"]["accept"] == "text/event-stream"
    assert json.loads(req["content"])["stream"] is True
    assert len(fake.posts) == 1
    assert fake.posts[0]["url"].endswith("modelId=m1")


def test_stream_chat_probe_keeps_leading_frames_and_appends_done(monkeypatch):
    # 先来一个非回答帧（无 choices/id），再来回答帧；两帧都必须保留
    note = 'data: {"note":"queued"}'
    answer = _answer_frame()
    chunks = [f"{note}\n\n{answer}\n\n"]
    fake = _Client([_Resp(200, chunks=chunks)])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        return [c async for c in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc")]

    out = asyncio.run(consume())
    assert out[0] == note + "\n\n"
    assert out[1] == answer + "\n\n"
    assert out[-1] == "data: [DONE]\n\n"          # 上游没发 [DONE] 时补一帧
    assert "data: [DONE]" not in "".join(out[:-1])


def test_stream_chat_200_json_wrapped_as_sse(monkeypatch):
    fake = _Client([_Resp(200, text=json.dumps(_OK_CHAT), content_type="application/json")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        return [c async for c in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc")]

    out = asyncio.run(consume())
    assert len(out) == 2 and out[0].startswith("data: {") and out[0].endswith("\n\n")
    assert json.loads(out[0][6:].strip()) == _OK_CHAT
    assert out[1] == "data: [DONE]\n\n"
    assert _ACCOUNT.get("_stream_usage") == _OK_CHAT["usage"]
    assert len(fake.posts) == 1


def test_stream_chat_refusal_frame_maps_status_and_skips_output(monkeypatch):
    refusal = "data: " + json.dumps({"error": {"code": "429", "message": "too many"}})
    fake = _Client([_Resp(200, chunks=_sse(refusal))])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        async for _ in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"):
            pass

    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(consume())
    assert ei.value.status == 429 and ei.value.display == "too many"
    assert len(fake.posts) == 1


def test_stream_chat_rate_limit_frame_429(monkeypatch):
    refusal = "data: " + json.dumps({"error": {"code": "403", "type": "UserSessionLimitExceeded"}})
    fake = _Client([_Resp(200, chunks=_sse(refusal))])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        async for _ in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"):
            pass

    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(consume())
    assert ei.value.status == 429


def test_stream_chat_non_2xx_json_refusal_and_empty_usage(monkeypatch):
    # 403 非 JSON（纯文本）→ 403 + auth_kept；exitQueue 仍调用
    fake = _Client([_Resp(403, text="forbidden", content_type="text/plain")])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)

    async def consume():
        async for _ in deveco_proxy.stream_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"):
            pass

    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(consume())
    assert ei.value.status == 403 and ei.value.auth_kept is True
    assert len(fake.posts) == 1


def test_stream_chat_no_token_401_and_hold_precheck(monkeypatch):
    fake = _Client([])
    monkeypatch.setattr(deveco_proxy.proxy_http, "get_client", lambda: fake)
    with pytest.raises(deveco_proxy.UpstreamError) as ei:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), ""))
    assert ei.value.status == 401 and fake.requests == []
    monkeypatch.setattr(deveco_proxy, "_refresh_of", lambda a: _JWT)
    deveco_store.add_hold(_JWT, {"said": "banned", "until": time.time() + 60})
    with pytest.raises(deveco_proxy.UpstreamError) as ei2:
        asyncio.run(deveco_proxy.collect_chat(_ACCOUNT, dict(_MODEL_BODY), "acc"))
    assert ei2.value.status == 403 and fake.requests == []


def test_proxy_helpers_and_frame_parsing():
    assert deveco_proxy.is_rate_limit({"error": {"type": "UserSessionLimitExceeded"}}) is True
    assert deveco_proxy.is_rate_limit({"type": "UserSessionLimitExceeded"}) is True
    assert deveco_proxy.is_rate_limit({"error": {"code": "429"}}) is False
    assert deveco_proxy.refusal_status({"error": {"code": "403"}}) == 403
    assert deveco_proxy.refusal_status({"error": {"code": 500}}) == 500
    assert deveco_proxy.refusal_status({"error": {"code": 200}}) == 0
    assert deveco_proxy.refusal_status({"error": {"code": "abc"}}) == 0
    assert deveco_proxy.refusal_status({"error": {"type": "UserSessionLimitExceeded"}}) == 429
    assert deveco_proxy.suspended_in({"error": {"message": "account has been suspended"}}) is True
    assert deveco_proxy.suspended_in({"choices": [], "error": {"message": "account has been suspended"}}) is False
    frame = 'data: {"choices":[{"delta":{"content":"hi"}}]}'
    assert deveco_proxy._frame_answers(frame) is True
    assert deveco_proxy._frame_answers('data: {"id":"x"}') is True
    assert deveco_proxy._frame_answers('data: {"note":1}') is False
    assert deveco_proxy._frame_answers(": keep-alive") is False
    assert deveco_proxy._frame_refusal(frame) is None
    ref = deveco_proxy._frame_refusal('data: {"error":{"code":"402","message":"pay"}}')
    assert ref and ref[0] == 402
    assert deveco_proxy._format_frame("\r\n data: x \r\n\r\n") == " data: x \n\n"
    assert deveco_proxy._format_frame("\r\n\r\n") is None
    assert deveco_proxy._display_text('{"error":{"message":"m"}}') == "m"
    assert deveco_proxy._display_text('{"msg":"m2"}') == "m2"
    assert deveco_proxy._display_text("plain") == "plain"


# ---------------------------------------------------------------------------
# 路由辅助（不依赖 DB 的换票收尾）
# ---------------------------------------------------------------------------
def test_router_finish_success_and_failure(monkeypatch):
    finished = []
    monkeypatch.setattr(deveco_router.db, "finish_oauth_flow",
                        lambda state, status, result: finished.append((state, status, json.loads(result or "{}"))))
    monkeypatch.setattr(deveco_router.deveco_oauth, "complete_login",
                        lambda tmp: {"uid": "u1", "refreshToken": _JWT, "accessToken": "a"})
    out = deveco_router._finish({"state": "st"}, "tmp")
    assert out["status"] == "done" and out["uid"] == "u1" and out["credentials"]["accessToken"] == "a"
    assert finished[-1][0] == "st" and finished[-1][1] == "done"

    monkeypatch.setattr(deveco_router.deveco_oauth, "complete_login",
                        lambda tmp: (_ for _ in ()).throw(PlatformError("实名未完成")))
    out2 = deveco_router._finish({"state": "st2"}, "tmp")
    assert out2["status"] == "failed" and "实名" in out2["error"]
    assert finished[-1][0] == "st2" and finished[-1][1] == "failed"

def _callback_request(query: str = ""):
    from starlette.requests import Request
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "https", "path": "/api/oauth/deveco/callback",
        "raw_path": b"/api/oauth/deveco/callback",
        "query_string": query.encode("utf-8"), "headers": [],
        "server": ("test", 443), "client": ("127.0.0.1", 12345),
    })


def test_spec_logo_and_local_callback_metadata():
    spec = deveco_spec.SPEC
    assert spec.version == "1.0.3" and spec.logo == "logo.svg"
    cb = spec.auth.callback_paste
    assert cb["postOnly"] is True
    assert cb["localPort"] == 10101 and cb["localPath"] == "/callback"
    assert cb["endpoint"] == "/api/oauth/deveco/callback"
    assert "POST" in cb["tip"] and "10101" in cb["tip"]


def test_browser_callback_completes_flow(monkeypatch):
    flow = {"state": "st", "platform": "deveco", "user_id": "u1",
            "status": "pending", "result": "", "expires_at": time.time() + 300}
    finished = []
    monkeypatch.setattr(deveco_router.db, "get_oauth_flow",
                        lambda state: flow if state == "st" else None)
    monkeypatch.setattr(deveco_router.db, "now_ts", lambda: time.time())
    monkeypatch.setattr(deveco_router.db, "claim_oauth_flow", lambda state: state == "st")
    monkeypatch.setattr(deveco_router.db, "finish_oauth_flow",
                        lambda state, status, result: finished.append((state, status, json.loads(result or "{}"))))
    monkeypatch.setattr(deveco_router.deveco_oauth, "complete_login",
                        lambda tmp: {"uid": "u1", "refreshToken": _JWT, "accessToken": "a"})
    resp = asyncio.run(deveco_router.deveco_browser_callback(
        _callback_request("code=st&tempToken=tmp&siteId=1"), user={"id": "u1"}))
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "登录成功" in body and "window.close" in body
    assert finished[-1][0] == "st" and finished[-1][1] == "done"
    assert finished[-1][2]["uid"] == "u1"


def test_browser_callback_rejects_foreign_flow_and_records_bad_callback(monkeypatch):
    flow = {"state": "st", "platform": "deveco", "user_id": "u1",
            "status": "pending", "result": "", "expires_at": time.time() + 300}
    finished = []
    monkeypatch.setattr(deveco_router.db, "get_oauth_flow",
                        lambda state: flow if state == "st" else None)
    monkeypatch.setattr(deveco_router.db, "now_ts", lambda: time.time())
    monkeypatch.setattr(deveco_router.db, "finish_oauth_flow",
                        lambda state, status, result: finished.append((state, status, json.loads(result or "{}"))))
    bad_user = asyncio.run(deveco_router.deveco_browser_callback(
        _callback_request("code=st&tempToken=tmp&siteId=1"), user={"id": "u2"}))
    assert bad_user.status_code == 400 and "授权失败" in bad_user.body.decode("utf-8")
    bad_params = asyncio.run(deveco_router.deveco_browser_callback(
        _callback_request("code=st&tempToken=&siteId=1"), user={"id": "u1"}))
    assert bad_params.status_code == 400 and "tempToken" in bad_params.body.decode("utf-8")
    assert finished and finished[-1][1] == "failed"
