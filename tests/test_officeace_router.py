"""WASM 果办账号的套餐预览/开通路由。

插件里的 ``subscription.ensure`` 会先签云端新增的 OfficeAce 隐私声明，
当前网关对 ``POST /v1/agreement`` 返回 ``AgentArts.00000126``。路由对
WASM 账号改用内置 OfficeAce 控制面客户端：这条路径与官方 Agent2API
一致，跳过尚未生效的新声明并直接提交零元订单。
"""
import json

import pytest

from app.platforms.base import PlatformError
from app.platforms.officeace import router


def _wasm_account(secret: dict | None = None) -> dict:
    return {
        "id": "aid",
        "user_id": "uid",
        "platform": "wasm-officeace",
        "credentials": json.dumps({
            "wasmProvider": "officeace",
            "wasmAccount": "wa",
            "wasmSecret": secret if secret is not None else {
                "baseUrl": "https://modelgw.example/v2",
                "modelAppKey": "key",
                "modelAppSecret": "secret",
            },
        }, ensure_ascii=False),
    }


class _Client:
    def __init__(self, secret: dict):
        self.cred = dict(secret)
        self.persisted = 0

    def _persist_safely(self):
        self.persisted += 1


def test_wasm_client_reads_secret_and_persists_back(monkeypatch):
    writes = []

    def update(aid, uid, credentials, expected):
        writes.append((aid, uid, credentials, expected))
        return json.dumps(credentials, ensure_ascii=False)

    monkeypatch.setattr(router.db, "update_account_credentials_if_current",
                        update)
    account = _wasm_account()
    client = router._wasm_client(account)
    assert client.cred["modelAppKey"] == "key"

    client.cred["expiresAt"] = 123
    client._persist_safely()

    assert writes
    aid, uid, credentials, expected = writes[-1]
    assert (aid, uid) == ("aid", "uid")
    assert expected == account["credentials"]
    assert credentials["wasmProvider"] == "officeace"
    assert credentials["wasmSecret"]["expiresAt"] == 123


def test_wasm_client_rejects_missing_secret():
    account = _wasm_account(secret={})
    with pytest.raises(PlatformError, match="缺少控制面凭据"):
        router._wasm_client(account)


def test_prepare_uses_native_preview_for_wasm(monkeypatch):
    calls = []
    client = _Client({"baseUrl": "https://modelgw.example/v2",
                      "modelAppKey": "key", "modelAppSecret": "secret"})
    monkeypatch.setattr(router, "_wasm_client", lambda account: client)
    monkeypatch.setattr(router.activation, "preview",
                        lambda current, aid: calls.append((current, aid))
                        or {"status": "inactive"})

    result = router._prepare(_wasm_account(), "aid")

    assert result == {"status": "inactive"}
    assert calls == [(client, "aid")]
    assert client.persisted == 0


def test_activate_uses_native_ensure_for_wasm(monkeypatch):
    calls = []
    client = _Client({"baseUrl": "https://modelgw.example/v2",
                      "modelAppKey": "key", "modelAppSecret": "secret"})
    monkeypatch.setattr(router, "_wasm_client", lambda account: client)
    monkeypatch.setattr(router.activation, "ensure",
                        lambda current, aid, consent: calls.append(
                            (current, aid, consent)) or {"status": "activated"})

    result = router._activate(_wasm_account(), "aid", True)

    assert result == {"status": "activated"}
    assert calls == [(client, "aid", True)]
    assert client.persisted == 0


def test_wasm_native_call_persists_refreshed_secret(monkeypatch):
    client = _Client({"baseUrl": "https://modelgw.example/v2",
                      "modelAppKey": "key", "modelAppSecret": "secret"})
    monkeypatch.setattr(router, "_wasm_client", lambda account: client)

    def preview(current, aid):
        current.cred["expiresAt"] = 456
        return {"status": "active"}

    monkeypatch.setattr(router.activation, "preview", preview)

    router._prepare(_wasm_account(), "aid")

    assert client.persisted == 1