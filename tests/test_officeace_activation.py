"""OfficeAce 零元体验套餐开通的离线回归。

覆盖：预览状态机、零价/SKU/周期校验、协议确认、身份绑定、提交前台账、
成功后的不续费确认，以及结果不确定时不重复下单。
"""
import json
import time

import pytest

from app.platforms.officeace import activation, endpoints
from app.platforms.officeace.client import ControlError

BASE = "https://abc123.officeace.cn-southwest-2.huaweicloud-agentarts.com/v2"
UNSUB = {"subscribe_status": "UNSUBSCRIBED", "skus": [], "bonus_skus": []}
SUB = {"subscribe_status": "SUBSCRIBED", "skus": [], "bonus_skus": []}
TRIAL_ROW = {
    "sku_code": activation.SKU, "status": "SUBSCRIBED", "is_auto_renew": "0",
}
ORDER_ROW = {"status": "PAYING", "sku_code": activation.SKU}
OFFER = {
    "sku_code": activation.SKU,
    "status": "active",
    "purchase_model": "PERIOD",
    "sub_product_code": activation.TYPE,
    "resource_rating": {"currency": "CNY", "amount": "0.00"},
    "product_sales_cycles": [{
        "id": "atomic-1",
        "status": "ONSALE",
        "resourceSpecCode": activation.SKU,
        "resourceType": activation.TYPE,
        "regionList": [{"regionCode": endpoints.REGION}],
        "periodList": [{"periodType": "MONTH",
                        "periodValueList": [{"value": "1"}]}],
    }],
}


class FakeClient:
    def __init__(self, snapshots, offer=OFFER, order_error=None,
                 after_rows=None):
        self.cred = {
            "baseUrl": BASE, "modelAppKey": "k", "modelAppSecret": "s",
            "accessKeyId": "ak", "secretAccessKey": "sk",
            "securityToken": "st",
        }
        self.account_id = "aid"
        self.snapshots = list(snapshots)
        self.offer = offer
        self.order_error = order_error
        self.after_rows = [TRIAL_ROW] if after_rows is None else after_rows
        self.resources_calls = 0
        self.calls = []
        self.agreement_accepted = False

    def control(self):
        return self.cred

    def can_refresh(self):
        return False

    def _ensure_project(self):
        return None

    def gateway(self, method, path, body=None, version=False):
        self.calls.append(("gateway", method, path))
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0]

    def cloud(self, method, path, body=None, version=False):
        self.calls.append((method, path, body))
        if path.startswith(activation.RESOURCES):
            self.resources_calls += 1
            if self.resources_calls < 3:
                return []
            return self.after_rows
        if path.startswith(activation.PRICING):
            return self.offer
        if path.startswith("/v1/agreement"):
            if method == "POST":
                self.agreement_accepted = True
                return {}
            return {"data": [{
                "type": "officeclaw",
                "privacy_statement": activation.DECLARATION,
                "version": "1.0",
                "agree_declaration": 1 if self.agreement_accepted else 0,
            }]}
        if path == activation.ORDER_PATH:
            if self.order_error:
                raise self.order_error
            return {"order_id": "o1"}
        raise AssertionError(path)

    def permission_info(self):
        return {
            "account": "acct", "principal": "prin",
            "model": {"model_auth_info": {
                "model_app_key": "k", "model_app_secret": "s"},
                "model_api_url_base": BASE},
        }


@pytest.fixture(autouse=True)
def _ledger(monkeypatch):
    store = {}
    monkeypatch.setattr(activation.db, "meta_get",
                        lambda key, default="": store.get(key, default))
    monkeypatch.setattr(activation.db, "meta_set",
                        lambda key, value: store.__setitem__(key, value))
    monkeypatch.setattr(activation.time, "sleep", lambda _seconds: None)
    return store


def test_agreement_accepts_real_agentarts_path():
    class Client:
        def __init__(self):
            self.posts = []
            self.accepted = False
        def cloud(self, method, path, body=None, version=False):
            if method == "POST":
                self.posts.append(body)
                self.accepted = True
                return {}
            return {"data": [{
                "statement_title": "果办OfficeAce服务声明",
                "privacy_statement": "/declaration/agentarts.html",
                "version": "1.0", "type": "officeclaw",
                "agree_flag": "1" if self.accepted else "0",
            }]}

    client = Client()
    activation.agreement_confirm(client)
    assert client.posts[0]["agreement_list"][0]["privacy_statement"] \
        == "/declaration/agentarts.html"


def test_agreement_accepts_full_url_and_wrapped_rows():
    class Client:
        def __init__(self):
            self.calls = []
        def cloud(self, method, path, body=None, version=False):
            self.calls.append((method, path))
            return {"_data": [{
                "type": "officeclaw",
                "privacy_statement":
                    "https://www.huaweicloud.com/declaration/officeace.html",
                "version": "1.0", "agree_declaration": 1,
            }]}

    client = Client()
    activation.agreement_confirm(client)
    assert not any(call[0] == "POST" for call in client.calls)


def test_agreement_empty_list_has_nothing_to_confirm():
    class Client:
        def __init__(self):
            self.posts = 0
        def cloud(self, method, path, body=None, version=False):
            if method == "POST":
                self.posts += 1
            return {"data": []}

    client = Client()
    activation.agreement_confirm(client)
    assert client.posts == 0


def test_agreement_rejects_changed_statement():
    class Client:
        def cloud(self, method, path, body=None, version=False):
            return {"data": [{
                "type": "officeclaw",
                "privacy_statement":"/declaration/changed.html",
                "version": "1.0",
            }]}

    with pytest.raises(Exception, match="服务声明已变化"):
        activation.agreement_confirm(Client())


def test_agreement_confirms_pending_and_rechecks():
    class Client:
        def __init__(self):
            self.accepted = False
            self.posts = []
        def cloud(self, method, path, body=None, version=False):
            if method == "POST":
                self.posts.append(body)
                self.accepted = True
                return {}
            return {"data": [{
                "type": "officeclaw",
                "privacy_statement": activation.DECLARATION,
                "version": "1.0",
                "agree_declaration": 1 if self.accepted else 0,
            }]}

    client = Client()
    activation.agreement_confirm(client)
    assert client.posts[0]["agreement_list"][0]["agree_declaration"] == 1
    assert client.accepted is True


def test_zero_and_order_helpers():
    assert activation._zero("0.00") and activation._zero(0)
    assert not activation._zero("1.00") and not activation._zero("")
    assert activation._one("1") and activation._one(1)
    assert activation.has_order([ORDER_ROW])
    assert not activation.has_order([{"status": "CANCELLED"}])
    assert activation.no_renew([TRIAL_ROW]) is True
    assert activation.no_renew([dict(TRIAL_ROW, is_auto_renew="1")]) is False


def test_resources_accepts_http_wrapped_array():
    class Client:
        def cloud(self, method, path):
            return {"_data": [ORDER_ROW], "_status": 200}

    assert activation.resources(Client()) == [ORDER_ROW]


def test_refresh_if_needed_reads_millisecond_expiry(monkeypatch):
    class Client:
        def __init__(self, expires):
            self.cred = {"expiresAt": expires}
            self.refreshed = 0

        def can_refresh(self):
            return True

        def refresh_now(self):
            # BaseClient 的刷新入口（单飞锁 + 继任者缓存 + 落库）；
            # 这里只验证「毫秒时间戳被判成已过期」后确实触发了刷新。
            self.refreshed += 1
            return True

    expired = Client(int(time.time() * 1000) - 1_000)
    assert activation._refresh_if_needed(expired) is True
    assert expired.refreshed == 1

    fresh = Client(int(time.time() * 1000) + 3_600_000)
    assert activation._refresh_if_needed(fresh) is True
    assert fresh.refreshed == 0


def test_preview_inactive_and_active():
    client = FakeClient([UNSUB])
    result = activation.preview(client, "aid")
    assert result["status"] == "inactive" and result["canActivate"] is True

    client = FakeClient([dict(SUB, skus=[{"sku_code": activation.SKU}])])
    client.resources_calls = 2
    result = activation.preview(client, "aid")
    assert result["status"] == "active" and result["autoRenew"] is False


def test_preview_unsubscribed_with_history_is_expired():
    client = FakeClient([UNSUB], after_rows=[
        {"status": "EXPIRED", "sku_code": activation.SKU}])
    client.resources_calls = 2
    result = activation.preview(client, "aid")
    assert result["status"] == "expired"


def test_preview_pending_ledger():
    client = FakeClient([UNSUB], after_rows=[ORDER_ROW])
    client.resources_calls = 2
    activation.write_ledger("aid", {
        "identity": activation.binding(client.cred),
        "status": "submitted", "submittedAt": int(time.time() * 1000),
    })
    result = activation.preview(client, "aid")
    assert result["status"] == "pending"


def test_ensure_requires_consent():
    client = FakeClient([UNSUB])
    result = activation.ensure(client, "aid", consent=False)
    assert result["status"] == "skipped"
    assert not any(call[1] == activation.ORDER_PATH for call in client.calls)


def test_ensure_rejects_non_zero_price():
    client = FakeClient([UNSUB], offer=dict(
        OFFER, resource_rating={"currency": "CNY", "amount": "1.00"}))
    with pytest.raises(Exception, match="零元"):
        activation.ensure(client, "aid", consent=True)
    assert not any(call[1] == activation.ORDER_PATH for call in client.calls)


def test_ensure_success_submits_zero_order_and_confirms_no_renew(monkeypatch):
    client = FakeClient([UNSUB, UNSUB, SUB])
    monkeypatch.setattr(activation, "verify_identity", lambda _client: None)
    result = activation.ensure(client, "aid", consent=True)
    assert result["status"] == "activated"
    assert result["autoRenew"] is False
    submitted = [call for call in client.calls
                 if call[1] == activation.ORDER_PATH]
    assert len(submitted) == 1
    body = submitted[0][2]
    assert body["auto_renewal"] == 0
    assert body["subscribe_sku_info"]["subscribe_atomic_product_id"] == "atomic-1"
    ledger = activation.read_ledger("aid")
    assert ledger["status"] == "active"
    assert ledger["order_id"] == "o1"


def test_ensure_uncertain_result_pends_without_retry():
    client = FakeClient([UNSUB], order_error=ControlError(500, "network"))
    result = activation.ensure(client, "aid", consent=True)
    assert result["status"] == "pending"
    submitted = [call for call in client.calls
                 if call[1] == activation.ORDER_PATH]
    assert len(submitted) == 1
    assert activation.read_ledger("aid")["status"] == "pending"


def test_order_body_has_no_auto_renew():
    client = FakeClient([UNSUB])
    body = activation.zero_order(client)
    assert body["auto_renewal"] == 0
    assert body["agreement_list"][0]["privacy_statement"] == activation.ORDER_DECLARATION