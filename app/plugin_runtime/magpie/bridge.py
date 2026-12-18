"""Magpie 动态平台的 Python 侧桥：BaseClient / 反代 / 额度解析。

平台注册表把每个启用的 provider 暴露成 ``magpie-<provider>`` 平台。本模块只做
「本系统契约 ↔ 本地 sidecar」的协议适配；JS 执行始终在 sidecar 里。
"""
from ...platforms.base import BaseClient, PlatformError
from ..bridge import (
    RuntimeKeys, UpstreamError, account_view_masked, collect_gateway,
    normalize_claim, normalize_usage, plugin_cred, plugin_ids, plugin_uid,
    provider_payload, stream_gateway,
)
from ..errors import PluginRuntimeError
from ..kinds import RUNTIME_MAGPIE
from . import credentials
from .runtime import runtime


def _keys() -> RuntimeKeys:
    return RuntimeKeys(provider=credentials.PROVIDER_KEY,
                       account=credentials.ACCOUNT_KEY,
                       uid=credentials.UID_KEY)


KEYS = _keys()
NO_CHECKIN_HINT = "没有 checkin 钩子"


def uid_of(credentials_or_account) -> str:
    return plugin_uid(credentials_or_account, KEYS)


def account_view(account: dict) -> dict:
    view = account_view_masked(account, KEYS)
    cred = plugin_cred(account)
    auth = credentials.auth_of(cred) or {}
    expires = auth.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        view["token_expires_at"] = (
            expires / 1000.0 if expires > 1e11 else float(expires))
    return view


def classify_extra(status: int, body: str) -> str | None:
    """Magpie 网关的 401 是插件鉴权失效，交给池按 session_dead 处理。"""
    return "session_dead" if status == 401 else None


def parse_usage(payload) -> dict:
    raw = payload.get("magpie") if isinstance(payload, dict) and "magpie" in payload \
        else payload
    return normalize_usage(raw, used_is_percent=True)


def _model_rows(models) -> list[dict]:
    """sidecar 模型行 → 统一形状 ``[{id, name, rate?}, ...]``。

    sidecar ``/api/providers/:id/models`` 现在回 ``[{id, name, rate}]``；
    兼容旧形状（纯字符串）以不破坏老缓存/手工 mock。``rate`` 缺失时不写键，
    由 ``catalog._rate_of`` 返回 None、前端不显示倍率。
    """
    if not isinstance(models, list):
        return []
    out = []
    for item in models:
        if isinstance(item, str):
            out.append({"id": item, "name": ""})
        elif isinstance(item, dict) and item.get("id"):
            row = {"id": str(item["id"]),
                   "name": str(item.get("name") or "")}
            rate = item.get("rate")
            if isinstance(rate, (int, float)) and rate >= 0:
                row["rate"] = float(rate)
            out.append(row)
    return out


def _ensure_registered(cred: dict, replace: bool = False) -> None:
    """把账号凭证里的鉴权副本登记到 sidecar；默认不覆盖运行中刷新出的新凭据。"""
    provider, account = plugin_ids(cred, KEYS)
    auth = credentials.auth_of(cred)
    if not provider or not account or not auth:
        return
    runtime.set_auth(provider, auth, account=account, replace=replace)


class MagpieClient(BaseClient):
    """Magpie provider 的账号客户端：额度/签到/模型都经 sidecar。"""

    platform = RUNTIME_MAGPIE

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.provider, self.magpie_account = plugin_ids(credentials, KEYS)

    def primary_token(self) -> str:
        return str(self.cred.get("accessToken") or self.magpie_account or "")

    def needs_refresh(self) -> bool:
        # 鉴权（含 OAuth 刷新）由插件的 loader 在运行时处理。
        return False

    def refresh(self) -> bool:
        return False

    def _sync_auth_from_runtime(self) -> None:
        """把 sidecar 续期后的鉴权写回账号凭证，避免 DB 长期停留在旧 token。"""
        try:
            from . import accounts
            latest = accounts.auth_slots(self.provider).get(self.magpie_account)
        except Exception:  # noqa: BLE001 - 同步失败不影响本次请求
            return
        if not isinstance(latest, dict) or not latest:
            return
        if credentials.auth_of(self.cred) == latest:
            return
        self.cred[credentials.AUTH_KEY] = dict(latest)
        access = str(latest.get("access") or latest.get("key") or "").strip()
        if access:
            self.cred["accessToken"] = access
        uid = str(latest.get("uid") or latest.get("accountId") or "").strip()
        if uid:
            self.cred[credentials.UID_KEY] = uid
        self._persist()

    def _preflight(self) -> None:
        if not self.provider or not self.magpie_account:
            raise PlatformError("账号缺少 Magpie provider / 账号槽位")
        status = runtime.ensure_started()
        if not status.get("running"):
            raise PlatformError(status.get("error") or "Magpie 运行时未启动")
        view = runtime.provider(self.provider, self.magpie_account)
        if view is None:
            raise PlatformError(f"插件未启用或没有 provider {self.provider}")
        _ensure_registered(self.cred, replace=False)
        self._sync_auth_from_runtime()

    def probe(self) -> dict:
        self._preflight()
        data = runtime.models(self.provider, account=self.magpie_account)
        if not data.get("models"):
            raise PlatformError("插件未返回模型：请确认鉴权方式是否有效")
        return self.to_cred()

    def fetch_models(self, timeout: int = 20) -> list[dict]:
        self._preflight()
        data = runtime.models(self.provider, account=self.magpie_account)
        self._sync_auth_from_runtime()
        return _model_rows(data.get("models"))

    def query_credits_detail(self) -> dict:
        try:
            self._preflight()
            result = runtime.usage(
                self.provider, account=self.magpie_account)
            self._sync_auth_from_runtime()
            return {"magpie": result.get("result", result)}
        except Exception as e:  # noqa: BLE001 - 页面显示原因，不炸刷新线程
            self._sync_auth_from_runtime()
            return {"magpie": {"error": str(e)}}

    def run_checkin(self) -> dict:
        if not self.provider or not self.magpie_account:
            return {"ok": False, "status": "账号缺少 Magpie 标识", "credits": ""}
        try:
            self._preflight()
            data = runtime.checkin(
                self.provider, account=self.magpie_account)
            self._sync_auth_from_runtime()
        except PluginRuntimeError as e:
            self._sync_auth_from_runtime()
            if NO_CHECKIN_HINT in str(e):
                return {"ok": True, "status": "该插件没有签到钩子", "credits": ""}
            return {"ok": False, "status": f"签到失败：{e}", "credits": ""}
        except Exception as e:  # noqa: BLE001
            self._sync_auth_from_runtime()
            return {"ok": False, "status": f"签到失败：{e}", "credits": ""}
        return normalize_claim(data.get("result", data))


# ---------------------------------------------------------------------------
# 反代
# ---------------------------------------------------------------------------
def _gateway(account: dict) -> tuple[str, str, dict]:
    cred = plugin_cred(account)
    provider, account_id = plugin_ids(cred, KEYS)
    if not provider or not account_id:
        raise UpstreamError(401, "账号缺少 Magpie 标识，请重新添加账号")
    status = runtime.ensure_started()
    if not status.get("running"):
        raise UpstreamError(503, status.get("error") or "Magpie 运行时未启动")
    if runtime.provider(provider, account_id) is None:
        raise UpstreamError(503, f"插件未启用或没有 provider {provider}")
    _ensure_registered(cred, replace=False)
    return provider, account_id, {
        "Authorization": f"Bearer {runtime.gateway_key()}",
        "x-magpie-account": account_id,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }


async def stream_chat(account: dict, body: dict, access_token: str):
    provider, _account, headers = _gateway(account)
    payload, echo_model = provider_payload(body, provider)
    async for chunk in stream_gateway(
            base_url=runtime.proxy_base_url(), headers=headers,
            payload=payload, echo_model=echo_model, account=account):
        yield chunk


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    provider, _account, headers = _gateway(account)
    payload, echo_model = provider_payload(body, provider)
    return await collect_gateway(
        base_url=runtime.proxy_base_url(), headers=headers,
        payload=payload, echo_model=echo_model)