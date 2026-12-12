"""OfficeAce 零元体验套餐：只读预览 + 显式开通（对齐 Agent2Providers）。

开通是管理动作，登录/导入/签到都不代办同意与下单。提交前五道检查全部保留：
用户确认、官方零价、身份与模型凭据绑定、提交前台账、不续费确认。
"""
import hashlib
import json
import time

from urllib.parse import urlsplit

from ... import db
from ..base import PlatformError
from . import endpoints
from .client import ControlError, apply_model, pick_text

SKU = "officeace.personal.package.trial"
TYPE = "hws.resource.type.agentarts.platform"
DECLARATION = "/declaration/agentarts.html"
DECLARATION_PATHS = ("/declaration/agentarts.html",
                     "/declaration/officeace.html")
ORDER_DECLARATION = "/declaration/agentarts.html"
RESOURCES = ("/v1/subscription/resources?type=OfficeAce"
             "&is_count_down_info=true&is_subscribed=true")
PRICING = ("/v1/skus/officeace.personal.package.trial"
           "?is_query_resource_rating=true&is_query_sales_cycle=true"
           "&period_type=2&period_num=1&product_num=1")
ORDER_PATH = "/v1/subscription/period"
LEDGER_SCOPE = "officeace.trial"
PENDING_WINDOW_MS = 5 * 60 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ledger_key(account_id: str) -> str:
    return f"{LEDGER_SCOPE}.{account_id}"


def read_ledger(account_id: str) -> dict:
    raw = db.meta_get(_ledger_key(account_id), "")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_ledger(account_id: str, value: dict) -> None:
    db.meta_set(_ledger_key(account_id),
                json.dumps(value, ensure_ascii=False))


def binding(cred: dict) -> str:
    base = endpoints.normalize_base(pick_text(cred, ("baseUrl", "base_url")))
    key = pick_text(cred, ("modelAppKey", "appKey", "model_app_key"))
    return hashlib.sha256(f"{base}|{key}".encode("utf-8")).hexdigest()[:32]


def view(status: str, message: str, can_activate: bool = False,
         auto_renew=None) -> dict:
    result = {"status": status, "message": message,
              "canActivate": bool(can_activate), "checkedAt": _now_ms()}
    if auto_renew is not None:
        result["autoRenew"] = bool(auto_renew)
    return result


def report(status: str, message: str, auto_renew=None) -> dict:
    result = {"status": status, "message": message, "checkedAt": _now_ms()}
    if auto_renew is not None:
        result["autoRenew"] = bool(auto_renew)
    return result


def _rows(value, error: str) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        # http_request(include_status=True) 会把顶层 JSON 数组包成 _data；
        # 官方订单接口正是顶层数组，不兼容会误报「清单无效」。
        for key in ("data", "_data", "resources"):
            nested = value.get(key)
            if isinstance(nested, list):
                return nested
            if isinstance(nested, dict):
                return _rows(nested, error)
    raise PlatformError(error)


def resources(client) -> list:
    return _rows(client.cloud("GET", RESOURCES),
                 "官方套餐订单清单无效，无法确认是否可开通")


def pricing(client) -> dict:
    value = client.cloud("GET", PRICING)
    if not isinstance(value, dict):
        raise PlatformError("官方套餐报价无效，已停止开通")
    return value


def _num(value):
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out


def _zero(value) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) == 0.0
    text = str(value or "").strip()
    return (bool(text) and "0" in text
            and all(ch in "0." for ch in text)
            and text.count(".") <= 1 and _num(text) == 0.0)


def _one(value) -> bool:
    if isinstance(value, int) and not isinstance(value, bool):
        return value == 1
    return str(value or "").strip() == "1"


def has_order(rows) -> bool:
    dead = {"FAILED", "CANCELLED", "CANCELED", "UNSUBSCRIBED",
            "EXPIRED", "DELETED"}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get("status") or "") not in dead:
            return True
    return False


def _trial_rows(rows):
    return [row for row in rows if isinstance(row, dict)
            and row.get("sku_code") == SKU
            and row.get("status") == "SUBSCRIBED"]


def no_renew(rows):
    trials = _trial_rows(rows)
    if not trials:
        return None
    for trial in trials:
        renew = trial.get("is_auto_renew")
        if _one(renew):
            return False
        if not _zero(renew):
            return None
    return True


def zero_order(client) -> dict:
    offer = pricing(client)
    rating = offer.get("resource_rating") if isinstance(offer.get("resource_rating"), dict) else {}
    if (offer.get("sku_code") != SKU
            or offer.get("status") != "active"
            or offer.get("purchase_model") != "PERIOD"
            or offer.get("sub_product_code") != TYPE
            or rating.get("currency") != "CNY"
            or not _zero(rating.get("amount"))):
        raise PlatformError("官方未确认个人体验套餐为零元，已停止开通；"
                            "不会购买付费套餐")
    cycles = []
    for cycle in offer.get("product_sales_cycles") or []:
        if not isinstance(cycle, dict):
            continue
        regions = cycle.get("regionList") if isinstance(cycle.get("regionList"), list) else []
        periods = cycle.get("periodList") if isinstance(cycle.get("periodList"), list) else []
        in_region = any(isinstance(item, dict)
                        and item.get("regionCode") == endpoints.REGION
                        for item in regions)
        one_month = any(
            isinstance(period, dict)
            and period.get("periodType") == "MONTH"
            and any(_one(value.get("value")) if isinstance(value, dict) else False
                    for value in (period.get("periodValueList") or []))
            for period in periods)
        if (cycle.get("status") == "ONSALE"
                and cycle.get("resourceSpecCode") == SKU
                and cycle.get("resourceType") == TYPE
                and in_region and one_month):
            cycles.append(cycle)
    if len(cycles) != 1:
        raise PlatformError("未找到唯一的零元一个月体验套餐，已停止开通")
    atomic_id = str(cycles[0].get("id") or "").strip()
    if not atomic_id:
        raise PlatformError("官方没有返回体验套餐产品标识，未提交订单")
    return {
        "service_type": "hws.service.type.agentarts",
        "subscribe_period_type": 2,
        "subscribe_period_value": 1,
        "auto_renewal": 0,
        "auto_pay": 1,
        "subscribe_sku_info": {
            "subscribe_quantity": 1,
            "subscribe_sku_code": SKU,
            "subscribe_sub_product_code": TYPE,
            "subscribe_atomic_product_id": atomic_id,
        },
        "agreement_list": [{
            "agree_declaration": 1,
            "version": "1.0",
            "privacy_statement": ORDER_DECLARATION,
        }],
    }


def _accepted(row: dict) -> bool:
    for key in ("agree_flag", "agree_declaration", "agree_status",
                "agreed", "is_agreed"):
        if row.get(key) in (1, "1", True, "true", "True"):
            return True
    return False


def _statement_rows(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("data", "_data", "agreements", "agreement_list",
                    "statements"):
            nested = value.get(key)
            if isinstance(nested, list):
                return nested
            if isinstance(nested, dict):
                found = _statement_rows(nested)
                if found is not None:
                    return found
    return None


def _statement_path(row: dict) -> str:
    text = str(row.get("privacy_statement")
               or row.get("privacyStatement")
               or row.get("statement_path") or "").strip()
    if "://" in text:
        text = urlsplit(text).path
    return text.rstrip("/")


def _statement_type(row: dict) -> str:
    return str(row.get("type") or row.get("biz_type")
               or row.get("agreementType") or "").strip().lower()


def _statement_version(row: dict) -> str:
    value = (row.get("version") or row.get("agreement_version")
             or row.get("agreementVersion"))
    return str(value).strip() if value is not None else ""


def agreement_confirm(client) -> None:
    value = client.cloud("GET", "/v1/agreement?biz_type=officeclaw")
    rows = _statement_rows(value)
    if rows is None:
        raise PlatformError("官方服务声明清单格式未知，未自动确认协议")
    if not rows:
        return
    for row in rows:
        if (not isinstance(row, dict)
                or _statement_type(row) not in ("officeclaw", "officeace")
                or _statement_path(row) not in DECLARATION_PATHS
                or not _statement_version(row)):
            detail = row if isinstance(row, dict) else {}
            raise PlatformError(
                "官方服务声明已变化（type=%s / path=%s / version=%s），"
                "请在官方客户端查看并确认后再开通"
                % (_statement_type(detail), _statement_path(detail),
                   _statement_version(detail)))
    pending = [{"privacy_statement": _statement_path(row) or DECLARATION,
                "version": _statement_version(row),
                "agree_declaration": 1}
               for row in rows if not _accepted(row)]
    if not pending:
        return
    client.cloud("POST", "/v1/agreement", {"agreement_list": pending})
    checked = client.cloud("GET", "/v1/agreement?biz_type=officeclaw")
    rows = _statement_rows(checked)
    if rows is None:
        raise PlatformError("官方服务声明清单格式未知，未自动确认协议")
    if rows and not all(_accepted(row) for row in rows if isinstance(row, dict)):
        raise PlatformError("服务声明尚未确认生效，未提交套餐订单；"
                            "请稍后查询或在官方客户端确认")


def verify_identity(client) -> None:
    info = client.permission_info()
    cred = client.cred
    for target, actual in (("accountId", info.get("account")),
                           ("principalId", info.get("principal"))):
        expected = pick_text(cred, (target,))
        if not actual or (expected and expected != actual):
            raise PlatformError("果办登录身份与账号记录不一致，未开通套餐")
    temp = {}
    apply_model(temp, info.get("model") or {})
    actual_base = endpoints.normalize_base(temp.get("baseUrl"))
    expected_base = endpoints.normalize_base(pick_text(cred, ("baseUrl",)))
    if (actual_base != expected_base
            or temp.get("modelAppKey") != pick_text(cred, ("modelAppKey",))
            or temp.get("modelAppSecret") != pick_text(cred, ("modelAppSecret",))):
        raise PlatformError("果办模型凭据与登录身份不一致，未开通套餐")


def _pending(ledger: dict, rows) -> dict | None:
    if ledger.get("status") == "active":
        return view("expired", "这条账号曾开通过体验套餐，当前已无有效套餐；"
                               "这里不会自动续费或重新购买")
    if ledger.get("status") == "rejected":
        return None
    try:
        submitted = int(ledger.get("submittedAt") or 0)
    except (TypeError, ValueError):
        submitted = 0
    if not submitted:
        return None
    old = _now_ms() - submitted >= PENDING_WINDOW_MS
    if has_order(rows) and not old:
        return view("pending", "官方存在未完成或正在生效的套餐订单，"
                               "请稍后查询；不会重复下单")
    if old:
        return view("unknown", "开通超过确认时间但尚未查到生效套餐；"
                               "为避免重复下单，请到官方客户端核对")
    return view("pending", "零元套餐订单已提交，正在等待官方生效，请勿重复提交")


def _renewal(result: dict, rows) -> None:
    renew = no_renew(rows)
    if renew is True:
        result["autoRenew"] = False
        result["message"] = "体验套餐已生效，自动续费已关闭"
    elif renew is False:
        result["autoRenew"] = True
        result["message"] = "套餐已生效，但官方返回自动续费已开启，请到官方客户端检查"
    else:
        result["message"] = "套餐已生效，不续费状态尚待官方同步，请稍后查询确认"


def _refresh_if_needed(client) -> bool:
    try:
        expires = float(client.cred.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires = 0.0
    # expiresAt 与 BaseClient.parse_ms 同口径（毫秒）；这里直接读 cred 时
    # 不能拿秒级 time.time() 去比，否则已过期会被误判成「未到期」。
    if expires > 1e11:
        expires /= 1000.0
    if expires > 0 and expires <= time.time():
        return bool(client.can_refresh() and client.refresh_now())
    return True


def preview(client, account_id: str) -> dict:
    try:
        client.control()
    except PlatformError:
        return view("credentials_missing",
                    "缺少套餐开通凭据，请通过果办网页登录补齐授权")
    try:
        endpoints.official_base(pick_text(client.cred, ("baseUrl",)))
    except ValueError:
        return view("unsupported", "未使用官方果办网关，无法在此开通免费套餐")
    if not _refresh_if_needed(client):
        return view("credentials_expired",
                    "套餐查询凭据已过期，请刷新凭据；此预览不会自动续期")
    try:
        snapshot = client.gateway("GET", "/v1/subscription", version=True)
    except ControlError as error:
        if error.expired:
            return view("credentials_expired", error.message)
        if error.status in (401, 403):
            return view("permission_denied", error.message)
        raise PlatformError(error.message) from error
    ledger = read_ledger(account_id)
    own = ledger.get("identity") == binding(client.cred)
    status = str(snapshot.get("subscribe_status") or "")
    if status == "SUBSCRIBED":
        result = view("active", "套餐已开通，无需重复操作")
        if own or any(isinstance(row, dict)
                      and row.get("sku_code") == SKU
                      for row in (snapshot.get("skus") or [])):
            try:
                _renewal(result, resources(client))
            except (PlatformError, ControlError):
                pass
        return result
    if status == "UNSUBSCRIBED":
        try:
            rows = resources(client)
        except (PlatformError, ControlError) as error:
            return view("unknown", str(error))
        if own:
            pending = _pending(ledger, rows)
            if pending is not None:
                return pending
        if has_order(rows):
            return view("unknown", "官方存在未完成套餐订单，"
                                   "请在官方客户端核对；这里不会重复下单")
        if rows:
            return view("expired", "官方已有历史套餐记录，"
                                   "这里不会重复购买或续费")
        return view("inactive", "尚未开通套餐，可确认服务协议后开通零元体验套餐，"
                                "不自动续费", can_activate=True)
    if status == "EXPIRED":
        return view("expired", "原套餐已到期，请在官方客户端处理；"
                               "这里不会自动续费")
    if status == "FROZEN":
        return view("frozen", "原套餐已冻结，请在官方客户端处理；"
                              "这里不会自动变更套餐")
    return view("unknown", "官方未返回明确套餐状态，暂不能开通")


def ensure(client, account_id: str, consent: bool) -> dict:
    try:
        client.control()
    except PlatformError:
        return report("skipped", "缺少套餐开通凭据，请网页登录补齐授权")
    try:
        endpoints.official_base(pick_text(client.cred, ("baseUrl",)))
    except ValueError as error:
        raise PlatformError(str(error)) from error
    try:
        before = client.gateway("GET", "/v1/subscription", version=True)
    except ControlError as error:
        return report("skipped", error.message)
    status = str(before.get("subscribe_status") or "")
    if status == "SUBSCRIBED":
        result = report("already_active", "套餐已开通，无需重复操作")
        try:
            _renewal(result, resources(client))
        except (PlatformError, ControlError):
            pass
        return result
    if status in ("EXPIRED", "FROZEN"):
        return report("skipped", "原套餐已到期或冻结，未自动变更或续费；"
                                 "请在官方客户端处理")
    if status != "UNSUBSCRIBED":
        return report("skipped", "官方未返回明确套餐状态，未自动开通")
    if not consent:
        return report("skipped", "请先在签到中心明确确认服务协议；"
                                 "导入账号不会自动同意协议或下单")
    client._ensure_project()
    ledger = read_ledger(account_id)
    rows = resources(client)
    if ledger.get("identity") == binding(client.cred):
        pending = _pending(ledger, rows)
        if pending is not None:
            return report("pending" if pending["status"] == "pending" else "skipped",
                          pending["message"])
    if rows:
        return report("skipped", "官方已有套餐或历史订单，请先核对；"
                                 "这里不会续费或重复购买")
    verify_identity(client)
    zero_order(client)
    agreement_confirm(client)
    body = zero_order(client)
    latest = client.gateway("GET", "/v1/subscription", version=True)
    if latest.get("subscribe_status") == "SUBSCRIBED":
        return report("already_active", "套餐已开通，无需重复操作")
    if latest.get("subscribe_status") != "UNSUBSCRIBED" or resources(client):
        return report("skipped", "套餐或订单状态已变化，未提交新订单，请重新查询")

    attempt = {"identity": binding(client.cred), "status": "submitting",
               "submittedAt": _now_ms(), "sku": SKU, "autoRenew": False}
    write_ledger(account_id, attempt)
    try:
        value = client.cloud("POST", ORDER_PATH, body)
    except ControlError as error:
        if error.status < 500 and error.status not in (408, 429):
            attempt["status"] = "rejected"
            write_ledger(account_id, attempt)
            raise PlatformError(error.message) from error
        attempt["status"] = "pending"
        write_ledger(account_id, attempt)
        return report("pending", "零元套餐请求结果未确认，请稍后查询；"
                                 "不会自动重复下单")
    except Exception:  # noqa: BLE001 - 结果不明不重试
        attempt["status"] = "pending"
        write_ledger(account_id, attempt)
        return report("pending", "零元套餐请求结果未确认，请稍后查询；"
                                 "不会自动重复下单")
    attempt["status"] = "submitted"
    for key in ("order_id", "cbc_order_id"):
        if isinstance(value, dict) and value.get(key):
            attempt[key] = str(value[key])
    write_ledger(account_id, attempt)

    for index in range(4):
        if index:
            time.sleep(2)
        try:
            snapshot = client.gateway("GET", "/v1/subscription", version=True)
        except (PlatformError, ControlError):
            break
        if snapshot.get("subscribe_status") != "SUBSCRIBED":
            continue
        try:
            rows = resources(client)
        except (PlatformError, ControlError):
            break
        renew = no_renew(rows)
        if renew is not None:
            attempt["status"] = "active"
            write_ledger(account_id, attempt)
            result = report("activated", "零元体验套餐已开通并确认生效，"
                                         "自动续费已关闭", auto_renew=not renew)
            if not renew:
                result["message"] = ("套餐已生效，但官方返回自动续费已开启，"
                                     "与提交参数不符；请立即到官方客户端检查")
            return result
    attempt["status"] = "pending"
    write_ledger(account_id, attempt)
    return report("pending", "零元套餐订单已提交，正在等待套餐和不续费状态确认，"
                             "请稍后查询")