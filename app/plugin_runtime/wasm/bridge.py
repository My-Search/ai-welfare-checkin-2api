"""WASM 动态平台的 Python 侧桥：BaseClient / 反代 / 额度解析。

每个启用的 wasm provider → ``wasm-<provider>`` 平台；账号 / 树 / 额度卡 / 反代
前缀全部复用既有设施。凭证形态由插件定义（如 zcode 的 oauth JSON），本系统只
额外存 provider / 账号槽位；执行层是 ``wasm/runtime.py`` 的 Node 宿主。
"""
from ...platforms.base import BaseClient, PlatformError
from ..bridge import (
    RuntimeKeys, UpstreamError, account_view_masked, collect_gateway,
    normalize_claim, normalize_usage, plugin_cred, plugin_ids, plugin_uid,
    provider_payload, stream_gateway,
)
from ..kinds import RUNTIME_WASM
from . import credentials
from .runtime import runtime


def _keys() -> RuntimeKeys:
    return RuntimeKeys(provider=credentials.PROVIDER_KEY,
                       account=credentials.ACCOUNT_KEY,
                       uid=credentials.UID_KEY)


KEYS = _keys()


def uid_of(credentials_or_account) -> str:
    return plugin_uid(credentials_or_account, KEYS)


def account_view(account: dict) -> dict:
    view = account_view_masked(account, KEYS)
    cred = plugin_cred(account)
    view["wasmLabel"] = str(cred.get(credentials.LABEL_KEY) or "")
    return view


def classify_extra(status: int, body: str) -> str | None:
    """插件的 401 是凭证失效，交给池按 session_dead 处理。"""
    return "session_dead" if status == 401 else None


def parse_usage(payload) -> dict:
    raw = payload.get("wasm") if isinstance(payload, dict) else None
    return normalize_usage(raw, used_is_percent=False)


def _is_no_method(err) -> bool:
    if isinstance(err, dict):
        code = str(err.get("code") or "").lower()
        message = str(err.get("message") or "").lower()
    else:
        code = ""
        message = str(err or "").lower()
    return code in ("no_method", "unknown_method", "not_supported",
                    "unsupported") \
        or "no_method" in message or "不支持" in message \
        or "未知" in message and "方法" in message


def _model_rows(models) -> list[dict]:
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


class WasmClient(BaseClient):
    """WASM provider 的账号客户端：额度/签到/模型都经宿主转给插件。"""

    platform = RUNTIME_WASM

    def __init__(self, credentials: dict, on_credentials_change=None):
        super().__init__(credentials, on_credentials_change)
        self.provider, self.wasm_account = plugin_ids(credentials, KEYS)

    def primary_token(self) -> str:
        return str(self.cred.get("accessToken") or self.wasm_account or "")

    def needs_refresh(self) -> bool:
        # 续期由插件的 token.refresh 处理；账号本身不持可续期令牌。
        return False

    def refresh(self) -> bool:
        return False

    def _preflight(self) -> None:
        if not self.provider or not self.wasm_account:
            raise PlatformError("账号缺少 WASM provider / 账号槽位")
        status = runtime.ensure_started()
        if not status.get("running"):
            raise PlatformError(status.get("error") or "WASM 运行时未启动")
        view = runtime.provider(self.provider)
        if view is None:
            raise PlatformError(f"插件未启用或没有 provider {self.provider}")
        if not view.get("ready"):
            raise PlatformError(view.get("error") or f"{self.provider} 未就绪")
        self._sync_account()

    def _sync_account(self) -> None:
        secret = credentials.secret_of(self.cred)
        if not secret:
            return
        try:
            runtime.set_account(
                self.provider, self.wasm_account, secret,
                {"name": str(self.cred.get(credentials.LABEL_KEY)
                             or self.wasm_account)})
        except Exception:  # noqa: BLE001 - 存储失败不阻断：调用会带 secret 直走插件
            pass

    def probe(self) -> dict:
        self._preflight()
        reply = runtime.invoke(self.provider, "account.view", {
            "secret": credentials.secret_of(self.cred),
            "account": self.wasm_account,
        })
        if isinstance(reply, dict) and reply.get("error"):
            err = reply["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise PlatformError(f"凭证校验失败：{message}")
        if not isinstance(reply.get("result"), dict):
            raise PlatformError("插件没有返回账号视图")
        return self.to_cred()

    def _officeace_catalog_fallback(self, message: str) -> list[dict]:
        """果办模型 Basic 密钥被停用（APIG.1009）时，改走控制面倍率接口取目录。

        目录（模型名 + 倍率）来自控制面签名接口，与模型密钥是否可用、剩余
        积分是否为 0 无关；这样「读取模型列表」不再被 0 积分/停用密钥拖垮。
        """
        if self.provider != "officeace":
            return []
        text = str(message or "")
        if "APIG.1009" not in text and "模型网关拒绝当前密钥" not in text:
            return []
        try:
            from ...platforms.officeace.client import models_from_rates
            return models_from_rates(credentials.secret_of(self.cred))
        except Exception:
            return []

    def fetch_models(self, timeout: int = 20) -> list[dict]:
        self._preflight()
        base = {
            "secret": credentials.secret_of(self.cred),
            "account": self.wasm_account,
        }
        # 插件的 models.list 只是账号缓存；真正拉远程目录的是 models.refresh。
        # 官方 Agent2API 也先 refresh 再展示；只调 list 会让果办这类没有静态
        # 默认模型的插件永远返回空清单（页面能选到的模型数为 0）。
        reply = runtime.invoke(self.provider, "models.refresh",
                               {**base, "force": False})
        error = reply.get("error") if isinstance(reply, dict) else None
        if error and _is_no_method(error):
            reply = runtime.invoke(self.provider, "models.list", base)
            error = reply.get("error") if isinstance(reply, dict) else None
        if error:
            message = error.get("message") if isinstance(error, dict) else str(error)
            rows = self._officeace_catalog_fallback(message)
            if rows:
                return rows
            raise PlatformError(f"模型读取失败：{message}")

        result = reply.get("result") if isinstance(reply, dict) else None
        models = result.get("models") if isinstance(result, dict) else None
        rows = _model_rows(models)
        if rows:
            return rows
        if isinstance(result, dict) and not result.get("refreshed", True) \
                and result.get("message"):
            message = str(result["message"])
            rows = self._officeace_catalog_fallback(message)
            if rows:
                return rows
            raise PlatformError(f"模型读取失败：{message}")
        if isinstance(models, list):
            return []

        # 老插件可能没有统一的 refresh 返回形状：再取一次账号缓存兜底。
        reply = runtime.invoke(self.provider, "models.list", base)
        if isinstance(reply, dict) and reply.get("error"):
            err = reply["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise PlatformError(f"模型读取失败：{message}")
        result = reply.get("result") if isinstance(reply, dict) else None
        return _model_rows((result or {}).get("models")
                           if isinstance(result, dict) else None)

    def admin_action(self, action: str, payload: dict | None = None) -> dict:
        """调用插件的显式管理动作（如 OfficeAce 套餐查询/开通）。

        这类动作只由用户点击触发，插件会自己做二次确认与只读校验；
        这里只负责把动作转给插件，并把错误转成页面能展示的 ``PlatformError``。
        """
        self._preflight()
        reply = runtime.invoke(self.provider, "admin.action", {
            "secret": credentials.secret_of(self.cred),
            "account": self.wasm_account,
            "action": action,
            "payload": payload or {},
        })
        if isinstance(reply, dict) and reply.get("error"):
            err = reply["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise PlatformError(str(message or "插件没有返回错误原因"))
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict):
            raise PlatformError("插件没有返回管理动作结果")
        return result

    def query_credits_detail(self) -> dict:
        try:
            self._preflight()
            reply = runtime.invoke(self.provider, "usage.query", {
                "secret": credentials.secret_of(self.cred),
                "account": self.wasm_account,
            })
            if isinstance(reply, dict) and reply.get("error"):
                return {"wasm": {"error": reply["error"]}}
            result = reply.get("result") if isinstance(reply, dict) else None
            return {"wasm": result if isinstance(result, dict) else {}}
        except Exception as e:  # noqa: BLE001 - 页面显示原因，不炸刷新线程
            return {"wasm": {"error": str(e)}}

    def run_checkin(self) -> dict:
        if not self.provider or not self.wasm_account:
            return {"ok": False, "status": "账号缺少 WASM 标识", "credits": ""}
        return self._claim("checkin.claim", "签到")

    def run_claim(self) -> dict:
        if not self.provider or not self.wasm_account:
            return {"ok": False, "status": "账号缺少 WASM 标识", "credits": ""}
        return self._claim("claim", "领取", fallback="checkin.claim")

    def _claim(self, method: str, word: str, fallback: str = "") -> dict:
        try:
            self._preflight()
            reply = runtime.invoke(self.provider, method, {
                "secret": credentials.secret_of(self.cred),
                "account": self.wasm_account,
                # 本系统的签到都由明确动作触发（手动按钮或用户配置的定时轮次），
                # 且全局串行；插件侧的短时冷却/in-flight 占位只用于拦插件进程内
                # 的并发与反复触发。不传 manual 会让一次瞬时失败后的 3 分钟冷却
                # 把「立即签到」也挡回去，用户看到的是「稍后自动重试」。
                "manual": True,
            })
        except Exception as e:  # noqa: BLE001
            if fallback:
                return self._claim(fallback, word)
            return {"ok": False, "status": f"{word}失败：{e}", "credits": ""}
        if isinstance(reply, dict) and reply.get("error"):
            err = reply["error"]
            if fallback and _is_no_method(err):
                return self._claim(fallback, word)
            message = err.get("message") if isinstance(err, dict) else str(err)
            return {"ok": False, "status": f"{word}失败：{message}", "credits": ""}
        return normalize_claim(reply.get("result") if isinstance(reply, dict) else None)


# ---------------------------------------------------------------------------
# 反代
# ---------------------------------------------------------------------------
def _gateway(account: dict) -> tuple[str, str, dict]:
    cred = plugin_cred(account)
    provider, account_id = plugin_ids(cred, KEYS)
    if not provider or not account_id:
        raise UpstreamError(401, "账号缺少 WASM 标识，请重新添加账号")
    status = runtime.ensure_started()
    if not status.get("running"):
        raise UpstreamError(503, status.get("error") or "WASM 运行时未启动")
    view = runtime.provider(provider)
    if view is None or not view.get("ready"):
        raise UpstreamError(
            503, (view or {}).get("error") or f"{provider} 未就绪")
    secret = credentials.secret_of(cred)
    if secret:
        try:
            runtime.set_account(provider, account_id, secret)
        except Exception:  # noqa: BLE001
            pass
    return provider, account_id, {
        "Authorization": f"Bearer {runtime.gateway_key()}",
        "x-wasm-account": account_id,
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