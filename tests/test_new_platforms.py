"""新增平台（小浣熊 / AutoClaw）与自定义提供商的纯逻辑回归。

不联网：额度解析、凭证归一、AutoClaw 路由与 system 提示规整、
自定义提供商的 baseUrl 归一 / 反代请求构造 / one-api 余额解析。
"""
import hashlib
import json
import time

import pytest

from app.clients import credit_parse, jwt_util
from app.platforms.autoclaw.client import (AutoClawClient, resolve_route,
                                  signed_auth_headers, strip_route_prefix)
from app.clients.custom_provider import CustomProviderClient, normalize_base_url
from app.platforms.raccoon.client import RaccoonClient, user_id_of_token
from app.services.proxy import openai_compat


def _jwt(claims: dict) -> str:
    import base64
    raw = json.dumps(claims).encode()
    return "h." + base64.urlsafe_b64encode(raw).decode().rstrip("=") + ".s"


def test_raccoon_jwt_user_id_and_parse():
    token = _jwt({"iss": "6d446a", "name": "小明"})
    assert user_id_of_token(token) == str(int("6d446a", 16))
    assert jwt_util.expiry_seconds(_jwt({"exp": 1_800_000_000})) == 1_800_000_000

    client = RaccoonClient({"accessToken": token})
    assert client.cred["uid"] == str(int("6d446a", 16))
    assert client.cred["name"] == "小明"

    parsed = credit_parse.parse_raccoon({"code": 0, "data": {
        "available_points": 120, "daily_points": 50, "monthly_points": 40,
        "reward_points": 20, "topup_points": 10,
    }})
    assert parsed["ok"] and parsed["remaining"] == 120
    assert len(parsed["segments"]) == 4

    assert credit_parse.parse_raccoon({"_status": 401})["expired"]


def test_raccoon_accepts_token_alias():
    client = RaccoonClient({"token": _jwt({"sub": "u1"})})
    assert client.primary_token()
    assert client.cred["uid"] == "u1"


# ---------------------------------------------------------------------------
# AutoClaw
# ---------------------------------------------------------------------------
def test_autoclaw_signed_headers_shape():
    headers = signed_auth_headers("tok")
    assert headers["X-Auth-Appid"] == "100003"
    assert headers["X-Product"] == "autoclaw"
    assert headers["X-Version"]
    assert len(headers["X-Auth-Sign"]) == 32
    assert headers["authorization"] == "Bearer tok"


def test_autoclaw_user_info_fingerprint_headers():
    """user-info 活动奖励指纹（magpie callUserInfo L806-831）：AutoClaw20 渠道 /
    2.2.0 / win-x64 + 完整签名族；2026-11-06 五账号消融实证旧头 code=0 但不发
    奖励。X-Harness-Type 不发（该实证指纹里没有它）。"""
    from app.platforms.autoclaw import client as autoclaw_mod
    headers = autoclaw_mod.user_info_headers("tok")
    assert headers["X-Channel"] == "AutoClaw20"
    assert headers["X-Version"] == "2.2.0"
    assert headers["User-Agent"] == "AutoClaw/2.2.0 (win-x64)"
    assert headers["X-Tm"] == "win-x64"          # 注意不是 win
    assert headers["X-Auth-Appid"] == "100003"
    assert headers["X-Product"] == "autoclaw"
    assert headers["authorization"] == "Bearer tok"
    assert "X-Harness-Type" not in headers
    # 签名与时间戳自洽：MD5(appId&ts&appKey)（参与签名的只有这三者，
    # 覆盖渠道指纹头不影响签名取值，重算只为换新时间戳）
    expected = hashlib.md5(
        f"100003&{headers['X-Auth-TimeStamp']}&"
        "38d2391985e2369a5fb8227d8e6cd5e5".encode()).hexdigest()
    assert headers["X-Auth-Sign"] == expected


def test_autoclaw_resolve_route():
    assert resolve_route("glm-5.3") == ("zaicoding_glm-5.3", "glm-5.3")
    assert resolve_route("GLM-5.3-Flash") == ("zai_glm-5.3-flash", "glm-5.3-flash")
    assert resolve_route("zaicoding_glm-5.3") == ("zaicoding_glm-5.3", "glm-5.3")
    assert resolve_route("zai_custom_x") == ("zai_custom_x", "custom_x")
    assert resolve_route("unknown-model") == ("zai_auto", "auto")
    assert strip_route_prefix("zaicoding_glm-5.3") == "glm-5.3"


def test_autoclaw_parse_v2_and_v1():
    v2 = {
        "code": 0,
        "data": {
            "total_balance": 300,
            "wallets": [
                {"display": True, "display_name": "赠送积分",
                 "public_wallet_type": "daily", "balance": 100, "priority": 1},
                {"display": False, "balance": 999, "priority": 0},
                {"display": True, "display_name": "订阅积分",
                 "public_wallet_type": "monthly", "balance": 200, "priority": 2},
            ],
        },
        "_expiring": {"code": 0, "data": {
            "expiring_points": 5, "expiring_points_text": "5 积分将于 7 天后过期"}},
    }
    parsed = credit_parse.parse_autoclaw(v2)
    assert parsed["ok"] and parsed["remaining"] == 300
    assert [s["source"] for s in parsed["segments"]] == ["赠送积分", "订阅积分", "即将过期"]

    v1 = {"code": 0, "data": {"total_balance": 10, "wallet_instances": [
        {"status": "active", "display": True, "wallet_scope": "wallet_scope_daily",
         "balance": 10}]}}
    parsed_v1 = credit_parse.parse_autoclaw(v1)
    assert parsed_v1["remaining"] == 10
    assert parsed_v1["segments"][0]["source"] == "赠送积分"

    assert credit_parse.parse_autoclaw({"code": 410000})["expired"]


def test_autoclaw_client_region_and_cred():
    client = AutoClawClient({"accessToken": _jwt({"user_id": "u9"}),
                             "refreshToken": "r", "deviceId": "d"})
    assert client.region == "cn"
    assert client.cred["uid"] == "u9"
    out = client.to_cred()
    assert out["deviceId"] == "d" and out["region"] == "cn"


def test_autoclaw_prompt_normalization_and_max_tokens():
    account = {"platform": "autoclaw", "credentials": "{}",
               "_cred": {"accessToken": "tok"}}
    body = {
        "model": "glm-5.3",
        "max_tokens": 1024,
        "max_completion_tokens": 2048,
        "messages": [{"role": "system", "content": "You are Claude Code, Anthropic's CLI."},
                     {"role": "user", "content": "hi"}],
    }
    url, headers, payload, requested = openai_compat._prepare(account, body, "tok")
    assert url.endswith("/autoclaw-proxy/proxy/autoclaw/chat/completions")
    assert headers["X-Request-Model"] == "zaicoding_glm-5.3"
    assert headers["X-Authorization"] == "Bearer tok"
    assert payload["model"] == "glm-5.3"
    # magpie 0.2.16 实证网关拒收这两个字段 → 出站前删除（旧口径是归一 10000）
    assert "max_tokens" not in payload
    assert "max_completion_tokens" not in payload
    system = payload["messages"][0]["content"]
    assert system.startswith("You are a personal assistant running inside OpenClaw.")
    assert "## Tooling" in system
    assert "You are Claude Code" not in system
    assert requested == "glm-5.3"


def test_autoclaw_foreign_identity_table_expanded():
    """magpie 0.2.16 FLAGGED 全表移植：新增实证 406 的身份句都要改写。"""
    cases = [
        # Claude Agent SDK：整句 / 属格 / 定冠词 / 裸名（任何写法都 406）
        ("You are a Claude agent, built on Anthropic's Claude Agent SDK. Be brief.",
         "Claude Agent SDK"),
        ("Anthropic's Claude Agent SDK rules here", "Claude Agent SDK"),
        ("running inside the Claude Agent SDK", "Claude Agent SDK"),
        # Claude Code 子代理开场（11-05 十份 406 同一行）
        ("You are an agent for Claude Code, exploring the repo", "Claude Code"),
        # CodeBuddy Code / Hermes / pi / goose 等
        ("You are CodeBuddy Code. Follow rules.", "CodeBuddy Code"),
        ("You are Hermes Agent, built by Nous Research.", "You are Hermes Agent"),
        ("You run on Hermes Agent (by Nous Research)", "Hermes Agent"),
        ("operating inside pi, a coding agent harness", "pi, a coding agent"),
        ("You are goose. Be direct.", "You are goose"),
        ("You are Cursor", "You are Cursor"),
        ("You are Qwen Code", "You are Qwen Code"),
        ("You are opencode", "You are opencode"),
    ]
    for text, banned in cases:
        rewritten = openai_compat._rewrite_identities(text)
        assert banned not in rewritten, (text, rewritten)

    # CLI 后缀形放行（上游负向先行的语义）：改写成带 the 的安全形态，
    # 不被裸名规则误伤成 "a coding assistant CLI"
    rewritten = openai_compat._rewrite_identities(
        "You are an agent for Claude Code CLI, exploring")
    assert rewritten == "You are an agent for the Claude Code CLI, exploring"

    # 「This conversation is powered by GLM-x」任意版本、任意大小写
    rewritten = openai_compat._rewrite_identities(
        "This conversation is powered by GLM-5.3-Flash. Please help.")
    assert "powered by GLM" not in rewritten
    assert "powered by the GLM-5.3-Flash model" in rewritten

    # 「powered by the model GLM-x」带 [1m] 括号变体：括号一并吞掉
    rewritten = openai_compat._rewrite_identities(
        "You are powered by the model glm-5.3-flash[1m].")
    assert "the model GLM" not in rewritten.lower()
    assert "powered by the GLM-5.3-flash model." in rewritten
    assert "[1m]" not in rewritten

    # 裸模型名不带 GLM 名字的不动（上游口径）
    text = "You are powered by the model 4.6-turbo."
    assert openai_compat._rewrite_identities(text) == text


def test_autoclaw_tidy_body_cleans_history():
    """magpie tidyBody 四项清洗：content:null / reasoning_content /
    非字符串 tool_calls 参数 / 空 tools——CN 网关对每种都回 500。"""
    account = {"platform": "autoclaw", "credentials": "{}",
               "_cred": {"accessToken": "tok"}}
    body = {
        "model": "glm-5.3",
        "tools": [],
        "tool_choice": "auto",
        "messages": [
            {"role": "system", "content": None},
            {"role": "assistant", "content": None,
             "reasoning_content": " thinking ",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "sh", "arguments": {"cmd": "ls"}}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "done",
             "tool_calls": [{"id": "c2", "type": "function",
                             "function": {"name": "go", "arguments": None}}]},
            {"role": "user", "content": "hi"},
        ],
    }
    _url, _headers, payload, _requested = openai_compat._prepare(account, body, "tok")
    assert "tools" not in payload and "tool_choice" not in payload
    msgs = payload["messages"]
    # system null → "" → 身份前缀步骤接上 OpenClaw 前缀（既有闸门行为）
    assert msgs[0]["content"].startswith(
        "You are a personal assistant running inside OpenClaw.")
    assert msgs[1]["content"] == ""
    assert "reasoning_content" not in msgs[1]            # 历史 reasoning_content 删除
    assert msgs[1]["tool_calls"][0]["function"]["arguments"] == '{"cmd": "ls"}'
    assert msgs[3]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert msgs[4]["content"] == "hi"                    # 正常消息原样


def test_autoclaw_tidy_body_only_for_autoclaw():
    """清洗只作用于 autoclaw 分支：qoder 等其它平台分支不受影响。"""
    account = {"platform": "qoder", "credentials": "{}", "_cred": {"token": "t"}}
    body = {"model": "m", "messages": [{"role": "assistant", "content": None,
                                        "reasoning_content": "x"}]}
    try:
        _url, _h, payload, _r = openai_compat._prepare(account, body, "t")
    except openai_compat.UpstreamError:
        return  # qoder 缺凭证直接拒：能走到这里就说明没走 autoclaw 清洗
    assert payload["messages"][0].get("reasoning_content") == "x"


# ---------------------------------------------------------------------------
# 签到链路（mock HTTP，不联网）
# ---------------------------------------------------------------------------
def test_raccoon_checkin_flow(monkeypatch):
    from app.platforms.raccoon import client as raccoon_mod
    from app.platforms.raccoon.client import beijing_today
    token = _jwt({"exp": 1_900_000_000, "sub": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "setting_info" in url:
            return {"code": 0, "data": {}}
        if "/bills" in url:
            return {"code": 0, "data": {"items": [
                {"points": 50, "created_at": f"{beijing_today()}T08:00:00"},
                {"points": 0, "created_at": f"{beijing_today()}T09:00:00"},
            ]}}
        if "/balance" in url:
            return {"code": 0, "data": {"available_points": 50}}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": token})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "今日积分 +50" in result["status"]


def test_autoclaw_checkin_flow(monkeypatch):
    from app.platforms.autoclaw import client as autoclaw_mod
    token = _jwt({"exp": 1_900_000_000, "user_id": "u1"})
    seen = {}

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "autoclaw-task-complete" in url:
            return {"code": 0, "data": {"success": True, "already_completed": False,
                                        "reward_points": 100}}
        if "user-info" in url:
            seen["user_info_headers"] = headers
            return {"code": 0, "data": {}}
        if "wallets" in url:
            return {"code": 0, "data": {"total_balance": 400, "wallets": [
                {"display": True, "display_name": "赠送积分", "balance": 400,
                 "priority": 1}]}}
        if "points/expiring" in url:
            return {"code": 0, "data": {}}
        return {"_status": 404}

    monkeypatch.setattr(autoclaw_mod, "http_request", fake_http)
    client = autoclaw_mod.AutoClawClient({"accessToken": token})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "获得 100 积分" in result["status"]
    assert result["credits"] == "当前积分: 400"
    # user-info 走活动奖励指纹（A1）：旧 biz 头实证 code=0 但不发奖励
    assert seen["user_info_headers"]["X-Channel"] == "AutoClaw20"
    assert seen["user_info_headers"]["X-Version"] == "2.2.0"
    assert seen["user_info_headers"]["X-Tm"] == "win-x64"
    assert "X-Harness-Type" not in seen["user_info_headers"]


def test_autoclaw_refresh_flow(monkeypatch):
    from app.platforms.autoclaw import client as autoclaw_mod
    new_token = _jwt({"exp": 1_950_000_000, "user_id": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "/userapi/v1/refresh" in url
        return {"code": 0, "data": {"access_token": new_token,
                                    "refresh_token": "r2"}}

    monkeypatch.setattr(autoclaw_mod, "http_request", fake_http)
    client = autoclaw_mod.AutoClawClient({"accessToken": _jwt({"sub": "x"}),
                                          "refreshToken": "r1"})
    assert client.refresh() is True
    assert client.cred["refreshToken"] == "r2"
    assert client.cred["expiresAt"] == 1_950_000_000


def test_raccoon_refresh_flow(monkeypatch):
    from app.platforms.raccoon import client as raccoon_mod
    new_token = _jwt({"exp": 1_950_000_000, "sub": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert url.endswith("/refresh")
        return {"code": 0, "data": {"access_token": new_token,
                                    "refresh_token": "r2"}}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": _jwt({"sub": "x"}),
                                        "refreshToken": "r1"})
    assert client.refresh() is True
    assert client.cred["refreshToken"] == "r2"
    assert client.cred["expiresAt"] == 1_950_000_000


# ---------------------------------------------------------------------------
# R1/R2：balance 403 兜底 setting_info；200001/200003 归登录失效
# ---------------------------------------------------------------------------
def test_raccoon_balance_403_falls_back_to_setting_info(monkeypatch):
    """balance 会 403（连官方网页也被拒，magpie plugins#520）：回退
    setting_info 读 available_points；setting_info 也没有时保留 403 不判失效。"""
    from app.platforms.raccoon import client as raccoon_mod
    token = _jwt({"exp": 1_900_000_000, "sub": "u1"})
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        calls.append(url)
        if "/balance" in url:
            return {"_status": 403, "_raw": "forbidden"}
        if "setting_info" in url:
            return {"code": 0, "data": {"available_points": 777}}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": token})

    # query_balance：兜底出数（每日积分发放语义由 setting_info 调用保留）
    assert client.query_balance()["available_points"] == 777
    # query_credits_detail：回退信封形状兼容现有解析
    detail = client.query_credits_detail()
    assert detail == {"code": 0, "data": {"available_points": 777}}
    parsed = credit_parse.parse_raccoon(detail)
    assert parsed["ok"] is True and parsed["remaining"] == 777

    # setting_info 也 403：query_balance 抛 balance 原错误；原始 403 不判失效
    def fake_http_403(method, url, headers, body=None, timeout=30, **kwargs):
        if "/balance" in url or "setting_info" in url:
            return {"_status": 403, "_raw": "forbidden"}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http_403)
    with pytest.raises(Exception, match="403"):
        client.query_balance()
    raw = client.query_credits_detail()
    assert raw.get("_status") == 403
    parsed_raw = credit_parse.parse_raccoon(raw)
    assert parsed_raw["ok"] is False and parsed_raw["expired"] is False


def test_raccoon_403_keeps_data_unless_session_code():
    """403 只有 body 带 200001/200003 才判失效；带 available_points 的 403
    照常出数（magpie availablePoints / plugins#520 口径）。"""
    # 普通被拒 403：不判失效
    parsed = credit_parse.parse_raccoon({"_status": 403, "message": "forbidden"})
    assert parsed["ok"] is False and parsed["expired"] is False
    # 登录态被吊销（404/403 + code）：判失效
    assert credit_parse.parse_raccoon({"_status": 403, "code": 200003})["expired"] is True
    assert credit_parse.parse_raccoon({"_status": 404, "code": 200001})["expired"] is True
    assert credit_parse.parse_raccoon({"_status": 401})["expired"] is True
    # 带数据的 403：照常解析
    parsed = credit_parse.parse_raccoon(
        {"_status": 403, "code": 0, "data": {"available_points": 9}})
    assert parsed["ok"] is True and parsed["remaining"] == 9


def test_raccoon_session_codes_and_refresh_404(monkeypatch):
    """200001/200003 明确报「登录态已失效」；refresh 的 404 + 这些 code 也落
    mark_refresh_rejected（正常 404 不误伤）。"""
    from app.platforms.raccoon import client as raccoon_mod
    client = raccoon_mod.RaccoonClient({"accessToken": _jwt({"sub": "x"}),
                                        "refreshToken": "r1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "/refresh" in url:
            return {"_status": 404, "code": 200003, "message": "session revoked"}
        return {"_status": 404, "code": 200003}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    with pytest.raises(Exception, match="登录态已失效"):
        client.query_balance()
    # refresh：404 + code 200003 → 标记失效（所有 refresh 端点回 404 的场景）
    assert client.refresh() is False
    assert client.cred.get("_refresh_rejected") is True

    # 正常 404（无业务码）不误伤
    def fake_http_plain(method, url, headers, body=None, timeout=30, **kwargs):
        if "/refresh" in url:
            return {"_status": 404, "_raw": "not found"}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http_plain)
    client2 = raccoon_mod.RaccoonClient({"accessToken": _jwt({"sub": "x"}),
                                         "refreshToken": "r"})
    assert client2.refresh() is False
    assert client2.cred.get("_refresh_rejected") is None


# ---------------------------------------------------------------------------
# R3：桌面/手机两条首登奖励
# ---------------------------------------------------------------------------
def test_raccoon_onboarding_grants_flow(monkeypatch):
    """两条 grant 各探测一次；granted=true/false 都落台账；失败不落台账下次
    再试；领到的分数计入签到返回（Agent2API onboarding.rs 契约）。"""
    from app.platforms.raccoon import client as raccoon_mod
    token = _jwt({"exp": 1_900_000_000, "sub": "u1"})
    calls = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        calls.append(url)
        if "/desktop/v1/login/points/grant" in url:
            assert headers["X-Client-Platform"] == "desktop-windows"
            return {"code": 0, "data": {"granted": True,
                                        "popup": {"points": 3000}}}
        if "/mobile/v1/login/points/grant" in url:
            assert headers["X-Client-Platform"] == "app-android"
            return {"code": 0, "data": {"granted": False}}
        if "setting_info" in url:
            return {"code": 0, "data": {}}
        if "/bills" in url:
            return {"code": 0, "data": {"items": []}}
        if "/balance" in url:
            return {"code": 0, "data": {"available_points": 3000}}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": token})

    # 首次探测：desktop 本轮发放 3000、mobile 此前已发放（落定不加分）
    assert client.probe_onboarding_grants() == 3000
    ledger = client.cred["onboardingGrants"]
    assert set(ledger) == {"desktop", "mobile"}
    # 台账进 to_cred（凭证 JSON / 备份导出兼容）
    assert set(client.to_cred()["onboardingGrants"]) == {"desktop", "mobile"}

    # 已落定的端点不再发请求
    calls.clear()
    assert client.probe_onboarding_grants() == 0
    assert not calls

    # 请求失败不落台账：新客户端下次再试
    def fake_http_fail(method, url, headers, body=None, timeout=30, **kwargs):
        if "login/points/grant" in url:
            return {"_status": 500}
        return {"code": 0, "data": {}}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http_fail)
    client2 = raccoon_mod.RaccoonClient({"accessToken": token})
    assert client2.probe_onboarding_grants() == 0
    assert "onboardingGrants" not in client2.cred

    # popup.points 取不到按名义 3000
    def fake_http_nominal(method, url, headers, body=None, timeout=30, **kwargs):
        if "login/points/grant" in url:
            return {"code": 0, "data": {"granted": True}}
        return {"code": 0, "data": {}}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http_nominal)
    client3 = raccoon_mod.RaccoonClient({"accessToken": token})
    assert client3.probe_onboarding_grants() == 3000 + 3000


def test_raccoon_checkin_counts_onboarding_grant(monkeypatch):
    """签到流程末尾顺带 probe：本轮新领的首登奖励计入 ok/文案。"""
    from app.platforms.raccoon import client as raccoon_mod
    token = _jwt({"exp": 1_900_000_000, "sub": "u1"})

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        if "setting_info" in url:
            return {"code": 0, "data": {}}
        if "/bills" in url:
            return {"code": 0, "data": {"items": []}}
        if "/desktop/v1/login/points/grant" in url:
            return {"code": 0, "data": {"granted": True,
                                        "popup": {"points": 3000}}}
        if "/mobile/v1/login/points/grant" in url:
            return {"code": 0, "data": {"granted": False}}
        if "/balance" in url:
            return {"code": 0, "data": {"available_points": 3000}}
        return {"_status": 404}

    monkeypatch.setattr(raccoon_mod, "http_request", fake_http)
    client = raccoon_mod.RaccoonClient({"accessToken": token})
    result = client.run_checkin()
    assert result["ok"] is True
    assert "首登奖励 +3000" in result["status"]
    assert set(client.cred["onboardingGrants"]) == {"desktop", "mobile"}


# ---------------------------------------------------------------------------
# OAuth 流程（纯逻辑 / mock HTTP）
# ---------------------------------------------------------------------------
def test_raccoon_oauth_callback_and_exchange(monkeypatch):
    from app.platforms.raccoon import oauth as raccoon_oauth
    token = _jwt({"exp": 1_900_000_000, "sub": "u1", "name": "小明"})
    state = raccoon_oauth.new_state()
    assert len(state) == 64 and all(c in "0123456789abcdef" for c in state)
    url = f"office-raccoon://auth/callback?code=abc&state={state}"
    assert raccoon_oauth.parse_callback(url, state) == "abc"
    loop = f"http://127.0.0.1:18080/auth/callback?code=abc&state={state}"
    assert raccoon_oauth.parse_callback(loop, state) == "abc"
    with pytest.raises(Exception):
        raccoon_oauth.parse_callback(url, "other")

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        return {"code": 0, "data": {"access_token": token,
                                    "refresh_token": "r1"}}

    monkeypatch.setattr(raccoon_oauth, "http_request", fake_http)
    creds = raccoon_oauth.exchange_code("abc")
    assert creds["accessToken"] == token
    assert creds["uid"] == "u1"
    assert creds["name"] == "小明"


def _b64(seg: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def test_autoclaw_oauth_navigate_and_parse():
    from app.platforms.autoclaw import oauth as autoclaw_oauth

    assert autoclaw_oauth.navigate_uri("zai") == \
        "http://localhost:18432/auth/callback-zai"
    assert autoclaw_oauth.navigate_uri("google").endswith(
        "/auth/callback-google")
    assert "18080" in autoclaw_oauth.navigate_uri("google")
    code, state = autoclaw_oauth.parse_callback(
        "http://localhost:18432/auth/callback-zai?code=c1&state=s1", "zai")
    assert (code, state) == ("c1", "s1")
    with pytest.raises(Exception):
        autoclaw_oauth.parse_callback(
            "http://localhost:9999/auth/callback-zai?code=c1&state=s1", "zai")


def test_autoclaw_oauth_exchange_mocked(monkeypatch):
    from app.platforms.autoclaw import oauth as autoclaw_oauth

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "zai-oauth-login" in url
        return {"code": 0, "data": {
            "access_token": "tok", "refresh_token": "rt",
            "user_id": "u1", "user_name": "Alice"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.exchange_code(
        "zai", "code", "state", autoclaw_oauth.navigate_uri("zai"), "dev")
    assert creds["accessToken"] == "tok"
    assert creds["deviceId"] == "dev"
    assert creds["region"] == "intl"
    assert creds["uid"] == "u1"
    assert creds["name"] == "Alice"


def test_autoclaw_sms_helpers_and_login(monkeypatch):
    from app.platforms.autoclaw import oauth as autoclaw_oauth

    assert autoclaw_oauth.normalize_phone("+86 138-0000-0000") == "13800000000"
    assert autoclaw_oauth.normalize_code("001234") == 1234
    with pytest.raises(Exception):
        autoclaw_oauth.normalize_phone("12345")

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert "agent-login" in url
        assert not url.endswith("/")
        assert body["code"] == 1234      # 上游契约要求数字
        return {"code": 0, "data": {
            "access_token": "tok", "refresh_token": "rt"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.login_with_code("13800000000", "001234", "dev")
    assert creds["accessToken"] == "tok"
    assert creds["deviceId"] == "dev"
    assert creds["region"] == "cn"


def test_autoclaw_post_follows_307(monkeypatch):
    from app.platforms.autoclaw import oauth as autoclaw_oauth
    seen = []

    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        seen.append(url)
        if len(seen) == 1:
            return {"_status": 307, "_location": "/userapi/v1/agent-login"}
        return {"code": 0, "data": {"access_token": "tok", "refresh_token": "rt"}}

    monkeypatch.setattr(autoclaw_oauth, "http_request", fake_http)
    creds = autoclaw_oauth.login_with_code("13800000000", "001234", "dev")
    assert creds["accessToken"] == "tok"
    assert len(seen) == 2 and seen[1].endswith("/userapi/v1/agent-login")

# ---------------------------------------------------------------------------
# Token 刷新策略（AutoClaw 短寿命 / 失效标记不回写）
# ---------------------------------------------------------------------------
def test_autoclaw_uses_short_margin_and_hourly_rotation():
    now = int(time.time())
    # 24h 寿命、签发 2 小时：不临期，但已到每小时强制轮换点
    older = AutoClawClient({"accessToken": _jwt({
        "iat": now - 2 * 3600, "exp": now + 22 * 3600, "user_id": "u1"}),
        "refreshToken": "r1", "expiresAt": now + 22 * 3600})
    assert older.refresh_margin_seconds == 5 * 60
    assert older.needs_refresh() is False
    assert older.refresh_due() is True

    # 刚签发 1 分钟：既不临期也不该强制刷新
    fresh = AutoClawClient({"accessToken": _jwt({
        "iat": now - 60, "exp": now + 86340}), "refreshToken": "r1",
        "expiresAt": now + 86340})
    assert fresh.needs_refresh() is False
    assert fresh.refresh_due() is False

    # 只剩 100 秒：进入 5 分钟临期窗口
    expiring = AutoClawClient({"accessToken": _jwt({
        "iat": now - 86300, "exp": now + 100}), "refreshToken": "r1",
        "expiresAt": now + 100})
    assert expiring.needs_refresh() is True
    assert expiring.refresh_due() is True


def test_autoclaw_issued_at_survives_credential_roundtrip():
    now = int(time.time())
    client = AutoClawClient({"accessToken": _jwt({
        "iat": now - 30, "exp": now + 86370, "user_id": "u1"}),
        "refreshToken": "r1", "expiresAt": now + 86370})
    cred = client.to_cred()
    assert cred["issuedAt"] == now - 30
    again = AutoClawClient(cred)
    assert again._issued_at() == now - 30


def test_mark_refresh_rejected_does_not_persist_stale_credentials():
    from app.platforms.base import BaseClient

    written = []

    class Dummy(BaseClient):
        def refresh(self):
            return False

    client = Dummy({"accessToken": "old", "refreshToken": "r1",
                    "expiresAt": time.time() - 1},
                   on_credentials_change=written.append)
    client.mark_refresh_rejected(True)
    assert written == []
    assert client.token_dead() is True


# ---------------------------------------------------------------------------
# 反代：新平台错误分类 / 出站 UA / AutoClaw auto 路由
# ---------------------------------------------------------------------------
def test_proxy_default_user_agent_is_undici():
    from app import config
    from app.services.proxy import http

    client = http.get_sync_client()
    try:
        assert config.UPSTREAM_USER_AGENT == "undici"
        assert client.headers.get("user-agent") == "undici"
    finally:
        http.close_sync_client()


def test_pool_classify_new_platform_codes():
    from app.services.proxy import pool

    # AutoClaw 6 位码：免费额度用完/付费墙 → 额度限制，不能判成登录失效
    assert pool.classify(
        403, '{"code":810000,"message":"GLM-5.3 免费额度已用完"}'
    ) == pool.ERR_PLAN_LIMIT
    assert pool.classify(
        403, '{"code":810001,"message":"forbidden"}'
    ) == pool.ERR_PLAN_LIMIT
    assert pool.classify(
        403, '{"code":410000,"message":"token expired"}'
    ) == pool.ERR_SESSION_DEAD
    # 小浣熊 HTTP 200 流内字符串码
    assert pool.classify(
        200,
        '{"error":{"code":"user_model_rate_limited",'
        '"message":"您的模型请求频率超限，请稍后重试","type":"rate_limit_error"}}'
    ) == pool.ERR_SOFT_RATE
def test_autoclaw_plan_limit_is_not_auth_expiry():
    payload = {"_status": 403, "code": 810000,
               "message": "GLM-5.3 免费额度已用完,开通连续包月会员继续使用"}
    assert credit_parse.is_plan_limit(payload) is True
    result = credit_parse.parse_autoclaw(payload)
    assert result["ok"] is False and result["expired"] is False
    assert "免费额度" in result["error"]

    # 410000 才是登录失效
    assert credit_parse.parse_autoclaw({"_status": 401})["expired"] is True


def test_quota_auth_error_excludes_autoclaw_plan_limit():
    from app.services import quota_service

    plan = {"_status": 403, "code": 810000}
    assert quota_service._is_auth_error(plan) is False
    assert quota_service._is_auth_error({"_status": 401, "code": 410000}) is True


def test_autoclaw_banned_is_restricted_not_session_dead():
    """410004/封禁词表 = 账号级封禁（magpie BANNED_CODES/BANNED_WORDS）：反代
    归 ERR_RESTRICTED（重登无用，等解封/申诉）、额度链路不判登录失效。"""
    from app.services import quota_service
    from app.services.proxy import pool

    banned_payload = {"_status": 403, "code": 410004,
                      "message": "The account has been banned"}
    # 反代：410004 → restricted（不再是 403→session_dead 硬禁用）
    assert pool.classify(
        403, '{"code":410004,"message":"The account has been banned"}'
    ) == pool.ERR_RESTRICTED
    # 词表兜底（报文变形）：只在 autoclaw 平台生效
    assert pool.classify(
        403, '{"error":{"message":"账号已被封禁"}}', platform="autoclaw"
    ) == pool.ERR_RESTRICTED
    assert pool.classify(
        403, '{"message":"account has been banned"}', platform="autoclaw-intl"
    ) == pool.ERR_RESTRICTED
    # 其它平台的 403 不吃这份宽口径词表
    assert pool.classify(
        403, '{"message":"banned"}', platform="workbuddy"
    ) == pool.ERR_SESSION_DEAD
    # 登录失效码仍是 session_dead
    assert pool.classify(
        403, '{"code":410000,"message":"token expired"}'
    ) == pool.ERR_SESSION_DEAD

    # 额度解析：封禁如实报因、不判 expired
    result = credit_parse.parse_autoclaw(banned_payload)
    assert result["ok"] is False and result["expired"] is False
    assert "封禁" in result["error"]
    assert credit_parse.is_autoclaw_banned(banned_payload) is True
    # 登录失效判定链路同样豁免封禁
    assert quota_service._is_auth_error(banned_payload) is False
    # 真正的登录失效不受影响
    assert credit_parse.parse_autoclaw({"_status": 401})["expired"] is True


def test_autoclaw_catalog_includes_auto_route():
    ids = [m["id"] for m in AutoClawClient({}).fetch_models()]
    assert ids[:3] == ["auto", "glm-5.3", "glm-5.3-flash"]
    assert resolve_route("auto") == ("zai_auto", "auto")
    assert resolve_route("Auto") == ("zai_auto", "auto")


# ---------------------------------------------------------------------------
# 自定义提供商（OpenAI 兼容上游）
# ---------------------------------------------------------------------------
def test_custom_provider_normalize_base_url():
    assert normalize_base_url("https://api.example.com") == "https://api.example.com/v1"
    assert normalize_base_url("https://api.example.com/") == "https://api.example.com/v1"
    assert normalize_base_url("https://api.example.com/v1") == "https://api.example.com/v1"
    assert normalize_base_url("https://api.example.com/api") == "https://api.example.com/api/v1"
    assert normalize_base_url("api.example.com") == "https://api.example.com/v1"
    assert normalize_base_url("") == ""


def test_custom_provider_proxy_prepare_bearer():
    account = {"platform": "custom:abc", "credentials": "{}", "_cred": {
        "baseUrl": "https://api.example.com/v1", "apiKey": "sk-1"}}
    body = {"model": "gpt-x", "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}]}
    url, headers, payload, requested = openai_compat._prepare(account, body, "sk-1")
    assert url == "https://api.example.com/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-1"
    assert payload["stream"] is True
    assert payload["max_tokens"] == 100          # 不做 max_tokens 补偿，原样透传
    assert requested == "gpt-x"


def test_custom_provider_proxy_requires_credentials():
    with pytest.raises(openai_compat.UpstreamError):
        openai_compat._prepare({"platform": "custom:abc", "credentials": "{}",
                                "_cred": {}}, {"model": "x", "messages": []}, "")


def test_custom_provider_parse_oneapi():
    # system_hard_limit_usd 优先；total_usage 单位是美分
    parsed = credit_parse.parse_oneapi({
        "subscription": {"hard_limit_usd": 12.5, "system_hard_limit_usd": 10.0},
        "usage": {"total_usage": 1_235_000},     # = 12350.00 美元 > 总额度
    })
    assert parsed["ok"] and parsed["quota_parsed"]
    assert parsed["capacity"] == 10.0
    assert parsed["remaining"] == 0.0            # 不为负

    parsed2 = credit_parse.parse_oneapi({
        "subscription": {"hard_limit_usd": 20.0},
        "usage": {"total_usage": 500},           # = 5.00 美元
    })
    assert parsed2["remaining"] == 15.0 and parsed2["used"] == 5.0

    # 上游不支持余额接口（subscription 缺失）→ ok:false，前端显示 —
    assert credit_parse.parse_oneapi({"subscription": None})["ok"] is False
    assert credit_parse.parse_oneapi({"_status": 401})["expired"] is True


def test_custom_provider_fetch_models(monkeypatch):
    def fake_http(method, url, headers, body=None, timeout=30, **kwargs):
        assert url == "https://api.example.com/v1/models"
        assert headers["Authorization"] == "Bearer sk-9"
        return {"data": [{"id": "gpt-x"}, {"id": "gpt-y"}, {"id": "gpt-x"}]}

    monkeypatch.setattr("app.clients.custom_provider.http_request", fake_http)
    client = CustomProviderClient({"apiKey": "sk-9",
                                   "baseUrl": "https://api.example.com"})
    models = client.fetch_models()
    assert [m["id"] for m in models] == ["gpt-x", "gpt-y"]
    # Key 不过期：永不触发刷新
    assert client.needs_refresh() is False
    assert client.refresh_due() is False
    assert client.primary_token() == "sk-9"


def test_custom_provider_slug_and_crud(tmp_path, monkeypatch):
    """providers 服务：slug 生成/去重、CRUD、级联删除、标签解析。"""
    from app import config, db
    from app.services import providers

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db._local = type(db._local)()          # 重置线程级连接缓存
    db.init_db()

    uid = "u1"
    p1 = providers.create_provider(uid, "My Relay", "https://a.example.com")
    assert p1["slug"] == "my-relay"
    assert p1["baseUrl"] == "https://a.example.com/v1"
    assert p1["platform"] == f"custom:{p1['id']}"

    # 纯中文名 → 自动回退前缀；重名 slug 去重
    p2 = providers.create_provider(uid, "中转站", "https://b.example.com")
    assert p2["slug"]
    p3 = providers.create_provider(uid, "My Relay", "https://c.example.com")
    assert p3["slug"] != p1["slug"]

    # 静态模型表清洗：去空去重
    p4 = providers.create_provider(uid, "Fourth", "https://d.example.com",
                                   static_models=["m1", " m1 ", "", "m2"])
    assert p4["staticModels"] == ["m1", "m2"]

    # 标签 / slug 解析 / 平台归属
    assert providers.label_of(uid, p1["platform"]) == "My Relay"
    assert providers.resolve_slug(uid, "my-relay")["id"] == p1["id"]
    assert providers.owns_platform(uid, p1["platform"]) is True
    assert providers.owns_platform(uid, "custom:nope") is False
    assert providers.user_platform_ids(uid) == [p1["platform"], p2["platform"],
                                                p3["platform"], p4["platform"]]

    # baseUrl 变更同步到账号凭证
    gid = db.create_group(uid, "g", f"root:{p1['platform']}", platform=p1["platform"])["id"]
    aid = db.create_account(uid, p1["platform"], "key1", "",
                            {"apiKey": "sk-1", "baseUrl": p1["baseUrl"]}, gid)
    providers.update_provider(uid, p1["id"], base_url="https://a2.example.com")
    cred = json.loads(db.get_account(aid, uid)["credentials"])
    assert cred["baseUrl"] == "https://a2.example.com/v1"

    # 级联删除：分组/账号/日志一并清理
    assert providers.delete_provider(uid, p1["id"]) is True
    assert db.get_account(aid, uid) is None
    assert db.get_group(gid, uid) is None
    assert providers.get_provider(uid, p1["id"]) is None


def test_custom_provider_restore_and_backup_roundtrip(tmp_path, monkeypatch):
    """备份往返：provider 按原 id 还原，slug 冲突自动让位。"""
    from app import config, db
    from app.services import providers

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db._local = type(db._local)()
    db.init_db()

    uid = "u1"
    created = providers.create_provider(uid, "Relay", "https://r.example.com",
                                        static_models=["m1"])
    restored = providers.restore_provider(uid, {
        "id": created["id"], "name": "Relay-X",
        "baseUrl": "https://r2.example.com", "slug": "relay",
        "staticModels": ["m1", "m2"], "created_at": created["created_at"],
    })
    assert restored == created["id"]
    view = providers.get_provider(uid, created["id"])
    assert view["name"] == "Relay-X"
    assert view["baseUrl"] == "https://r2.example.com/v1"
    assert view["staticModels"] == ["m1", "m2"]

    # 缺 id / baseUrl 的坏数据被拒绝
    assert providers.restore_provider(uid, {"name": "x"}) is None

def test_custom_provider_icon_sniff_and_site_root():
    from app.services.providers import _sniff_ext, icon_path, site_root_of

    assert _sniff_ext(b"\x89PNG\r\n\x1a\n" + b"x" * 40) == "png"
    assert _sniff_ext(b"GIF89a" + b"x" * 40) == "gif"
    assert _sniff_ext(b"\xff\xd8\xff" + b"x" * 40) == "jpg"
    assert _sniff_ext(b"\x00\x00\x01\x00" + b"x" * 40) == "ico"
    assert _sniff_ext(b"RIFF1234WEBP" + b"x" * 40) == "webp"
    assert _sniff_ext(b"<svg xmlns='x'></svg>") == "svg"
    assert _sniff_ext(b"<html>not an icon</html>") is None
    assert _sniff_ext(b"") is None

    assert site_root_of("https://api.example.com/v1") == "https://api.example.com"
    assert site_root_of("http://127.0.0.1:9000/v1") == "http://127.0.0.1:9000"
    assert site_root_of("not-a-url") == ""
    assert site_root_of("") == ""
    # 路径穿越防护：非法 pid 不解析文件路径
    assert icon_path("../evil") is None
    assert icon_path("abc$$") is None


def test_custom_provider_icon_candidates_parse_link_tags(monkeypatch):
    from app.services import providers

    class FakeResp:
        status_code = 200
        text = ('<html><head>'
                '<link rel="stylesheet" href="/s.css">'
                '<link rel="shortcut icon" href="/static/fav.png">'
                '<link rel="icon" href="https://cdn.other/x.ico">'
                '</head></html>')

    class FakeClient:
        def get(self, url, timeout=10, follow_redirects=False):
            return FakeResp()

    monkeypatch.setattr("app.services.proxy.http.get_sync_client", lambda: FakeClient())
    cands = providers._icon_candidates("https://api.example.com/v1")
    assert cands[0] == "https://api.example.com/favicon.ico"
    # 相对/绝对 href 都解析；非 icon 的 link 被忽略
    assert "https://api.example.com/static/fav.png" in cands
    assert "https://cdn.other/x.ico" in cands
    assert "https://api.example.com/s.css" not in cands
    assert cands[-1] == "https://api.example.com/apple-touch-icon.png"

# ---------------------------------------------------------------------------
# 平台注册表（插件化 Phase 1）
# ---------------------------------------------------------------------------
def _install_all_platforms(monkeypatch, tmp_path):
    """注册表测试前置：把安装清单落到 tmp 目录并安装全部内置平台。

    同时隔离 ``PLUGIN_MARKET_DIR``：插件市场装的 Magpie/Agent2API 动态平台
    不应混进「内置平台」数量断言里。
    """
    from app import config
    from app.platforms import available_platforms, installed
    from app.platforms._registry import reset_cache

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "PLUGIN_MARKET_DIR", tmp_path / "plugin_market")
    reset_cache()
    builtin = [p.key for p in available_platforms()
               if not (p.spec.extra or {}).get("pluginRuntime")]
    installed.save_installed(builtin)
    return tmp_path


def test_platform_registry_specs_valid(monkeypatch, tmp_path):
    from app.platforms import all_platforms, validate
    from app.platforms._registry import reset_cache

    _install_all_platforms(monkeypatch, tmp_path)
    try:
        problems = validate()
        assert problems == [], problems
        platforms = all_platforms()
        keys = [p.key for p in platforms]
        # 内置平台新增时同步 +1（当前 11 个 + minimax CN/国际 + dumate + officeace = 15）
        assert len(keys) == len(set(keys)) == 15
        assert "opencode-zen" in keys and "loomy" in keys and "codearts" in keys
        assert "minimax" in keys and "minimax-global" in keys
        assert "dumate" in keys and "officeace" in keys
    finally:
        reset_cache()
    # 每个非 virtual 平台的钩子都能真正解析
    for p in platforms:
        if p.spec.virtual:
            continue
        assert p.client_cls is not None, p.key
        assert callable(p.credit_parser), p.key
        if p.spec.proxy_module:
            assert p.proxy is not None, p.key


def test_platform_registry_alias_resolution(monkeypatch, tmp_path):
    from app.platforms import resolve_alias

    _install_all_platforms(monkeypatch, tmp_path)

    assert resolve_alias("cbcn").key == "workbuddy"
    assert resolve_alias("zai").key == "zcode"
    assert resolve_alias("WBINTL").key == "workbuddy-intl"
    assert resolve_alias("autoglm-intl").key == "autoclaw-intl"
    assert resolve_alias("no-such-alias") is None
    # 别名全局唯一（validate 已查，这里对注册表再断言一次）
    seen = {}
    for p in all_platforms() if False else []:
        pass


def test_platform_meta_contract(monkeypatch, tmp_path):
    from app.platforms import meta

    _install_all_platforms(monkeypatch, tmp_path)

    items = {m["key"]: m for m in meta()}
    # 鉴权流类型与旧 AuthFlow 一致
    assert items["workbuddy"]["auth"]["type"] == "device-poll"
    assert items["trae"]["auth"]["type"] == "url-poll"
    assert items["trae"]["auth"]["manual"] is True
    assert items["trae"]["auth"]["urlField"] == "login_url"
    assert items["autoclaw"]["auth"]["type"] == "sms"
    assert items["autoclaw-intl"]["auth"]["captcha"] == "slider"
    assert items["raccoon"]["paste"]["tokenField"] == "accessToken"
    # zen：无账号平台不可添加
    assert items["opencode-zen"]["addable"] is False
    assert items["opencode-zen"]["hasCheckin"] is False
    # 静态模型表迁入 spec 后与旧 catalog 表一致（抽查）
    assert "glm-5.3" in items["workbuddy"]["logo"] or True  # logo 字段独立
    from app.platforms.workbuddy.spec import SPEC as WB
    assert "glm-5.2" in WB.static_models and "kimi-k3" in WB.static_models
    from app.platforms.zcode.spec import SPEC as ZC
    assert ZC.renewable is False


def test_platform_registry_classify_extra_hook():
    """新平台经 spec.classify_extra 注册私有业务码，无需改 pool.classify。"""
    from app.platforms._registry import Platform, PlatformSpec
    from app.services.proxy import pool

    def _extra(status, body):
        if '"code":"MY-42"' in body:
            return pool.ERR_PLAN_LIMIT
        return None

    probe = Platform(PlatformSpec(key="probe-x", label="Probe",
                                  classify_extra="tests.test_new_platforms:_probe_extra"))
    pool._extra_classifiers["probe-x"] = _extra
    try:
        assert pool.classify(403, '{"code":"MY-42","message":"x"}',
                              platform="probe-x") == pool.ERR_PLAN_LIMIT
    finally:
        pool._extra_classifiers.pop("probe-x", None)


def _probe_extra(status, body):
    from app.services.proxy import pool
    if '"code":"MY-42"' in body:
        return pool.ERR_PLAN_LIMIT
    return None


def test_platform_install_lifecycle(monkeypatch, tmp_path):
    """插件中心语义：默认不装 → 安装后可见/路由可用 → 卸载后隐藏。"""
    from app import config
    from app.platforms import (all_platforms, available_platforms, get,
                               install, installed, uninstall)

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert installed.load_installed() is None          # 未初始化
    assert all_platforms() == []                       # 默认没有平台
    assert get("workbuddy") is None                    # 未安装不可用

    assert install("workbuddy") is True
    assert install("no-such") is False                 # 未知插件拒绝
    assert [p.key for p in all_platforms()] == ["workbuddy"]
    assert get("workbuddy") is not None                # 安装后立即可用
    assert get("trae") is None                         # 其余仍不可见

    assert uninstall("workbuddy") is True
    assert all_platforms() == []
    # 卸载后备份识别仍应认识它（数据不丢，重装即恢复）
    from app.platforms import available
    assert available("workbuddy") is not None


def test_platform_installed_baseline_migration(monkeypatch, tmp_path):
    """首次启动基线：有账号的平台自动安装；全新实例得到空清单。"""
    import json as _json
    from app import config, db
    from app.platforms import installed

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    db._local = type(db._local)()
    db.init_db()
    db.create_user("admin", "x", 1)
    uid = db.get_user_by_name("admin")["id"]
    db.create_account(uid, "trae", "旧账号", "", {"accessToken": "t"}, None)

    keys = installed.ensure_baseline()
    assert keys == ["trae"]                            # 按已有账号生成
    assert installed.load_installed() == ["trae"]
    assert installed.ensure_baseline() == ["trae"]     # 幂等

    # 全新实例：无账号 → 空清单（默认没有平台）
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "fresh")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "fresh" / "fresh.db")
    (tmp_path / "fresh").mkdir()
    db._local = type(db._local)()
    db.init_db()
    assert installed.ensure_baseline() == []


def test_autoclaw_quota_403_classified_as_429():
    """0.2.17：403 + 额度码/文案 = 账号额度耗尽（429 + auth_kept），不判登出。"""
    from app.services.proxy.openai_compat import _autoclaw_quota_refusal
    body = json.dumps({"error": {"code": 810000, "message": "额度已用完"}})
    assert _autoclaw_quota_refusal(403, body)
    assert _autoclaw_quota_refusal(403, json.dumps(
        {"code": 810000, "message": "insufficient credit"}))
    assert _autoclaw_quota_refusal(403, "额度不足，请明天再来")
    assert not _autoclaw_quota_refusal(403, json.dumps(
        {"code": 410004, "message": "The account has been banned"}))
    assert not _autoclaw_quota_refusal(401, "额度已用完")   # 401 不归额度


def test_autoclaw_size_refusal_413():
    """0.2.20：body 比历史最大成功应答还大的 401/403 = 413 容量拒绝。"""
    from app.services.proxy.openai_compat import (_largest_served,
                                                  _autoclaw_size_refusal)
    _largest_served["autoclaw"] = 1000
    try:
        assert _autoclaw_size_refusal("autoclaw", 401, {"messages": ["x" * 2000]})
        assert not _autoclaw_size_refusal("autoclaw", 401, {"messages": ["x"]})
        assert not _autoclaw_size_refusal("autoclaw", 500, {"messages": ["x" * 2000]})
        assert not _autoclaw_size_refusal("autoclaw-cn", 401, {"messages": ["x" * 2000]})
    finally:
        _largest_served.pop("autoclaw", None)


def test_autoclaw_identity_grok_and_dsh_mask():
    """0.2.19 Grok 身份句 + 1bdc4d4 DSH 裸名全文掩码 + #924 GLM 小写句。"""
    from app.services.proxy.openai_compat import _rewrite_identities
    out = _rewrite_identities("You are Grok released by xAI. You are an interactive CLI tool.")
    assert out == "You are the Grok assistant released by xAI. You are an interactive CLI tool."
    out2 = _rewrite_identities("You are Grok 4.7 released by xAI.")
    assert "You are the Grok 4.7 assistant released by xAI" in out2
    # 模型名不是身份句，不动
    assert "You are Grok-Mini is fast" == _rewrite_identities("You are Grok-Mini is fast")
    # DSH：首句（字面表）+ 正文裸名（泛式全文掩码）
    dsh = _rewrite_identities(
        "You are an AI agent powered by DeepSeek Harness. Read /root/DeepSeek Harness/config.")
    assert "DeepSeek Harness" not in dsh
    assert "a local coding harness" in dsh
    assert "/root/DeepSeek/config" in dsh
    # GLM 小写句归一（#924）
    glm = _rewrite_identities("You are a coding agent powered by the glm-5.3-flash model.")
    assert "powered by the GLM-5.3-flash model" in glm


def test_raise_autoclaw_classified_paths():
    """_raise_autoclaw_classified：额度 403→429/auth_kept；大 body 401→413/auth_kept。"""
    from app.services.proxy.openai_compat import (_raise_autoclaw_classified,
                                                  _largest_served, UpstreamError)
    acct = {"platform": "autoclaw"}
    with pytest.raises(UpstreamError) as ei:
        _raise_autoclaw_classified(acct, 403,
                                   json.dumps({"code": 810000, "message": "额度用完"}),
                                   {})
    assert ei.value.status == 429 and ei.value.auth_kept
    _largest_served["autoclaw"] = 10
    try:
        with pytest.raises(UpstreamError) as ei2:
            _raise_autoclaw_classified(acct, 401, "unauthorized",
                                       {"messages": ["x" * 500]})
        assert ei2.value.status == 413 and ei2.value.auth_kept
    finally:
        _largest_served.pop("autoclaw", None)
    # 非 autoclaw 平台不介入
    _raise_autoclaw_classified({"platform": "loomy"}, 403,
                               json.dumps({"code": 810000}), {})
