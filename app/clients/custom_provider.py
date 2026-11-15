"""自定义提供商客户端（OpenAI 兼容上游：one-api / new-api / 自建网关等）。

* **凭证**：``apiKey`` + ``baseUrl``（从提供商记录冗余进账号凭证，改 baseUrl
  时由 providers 服务同步刷新）。API Key **不过期**，无刷新逻辑。
* **模型清单**：``GET {base}/models``（Bearer），动态拉取失败的兜底是提供商
  记录上手工填写的 ``staticModels``。
* **额度**：尝试 one-api 风格余额接口——
  ``GET {base}/dashboard/billing/subscription``（``hard_limit_usd`` 总额度）
  + ``GET {base}/dashboard/billing/usage?start_date&end_date``（``total_usage``
  已用，**美分**）。任一端点不支持时返回 ok:false，前端显示「—」。
* **签到**：无此概念，调度与保活按「无需签到/无续期」跳过。

baseUrl 约定：填到域名或 ``/v1`` 一级均可，``normalize_base_url`` 统一归一到
``/v1`` 结尾（chat → ``{base}/chat/completions``，models → ``{base}/models``）。
"""
import json
from datetime import datetime, timedelta, timezone

from ..platforms.base import BaseClient, PlatformError, http_request

DEFAULT_TIMEOUT = 20


def normalize_base_url(url: str) -> str:
    """归一 baseUrl：去尾斜杠；不以 ``/v<数字>`` 结尾则补 ``/v1``。

    - ``https://api.example.com``      → ``https://api.example.com/v1``
    - ``https://api.example.com/``     → ``https://api.example.com/v1``
    - ``https://api.example.com/v1``   → 原样
    - ``https://api.example.com/api``  → ``https://api.example.com/api/v1``
      （非标路径也保持可预测：永远补在最后一段后面）
    """
    base = (url or "").strip().rstrip("/")
    if not base:
        return ""
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}"
    tail = base.rsplit("/", 1)[-1].lower()
    if tail and tail[0] == "v" and tail[1:].isdigit():
        return base
    return f"{base}/v1"


def chat_base_url(url: str) -> str:
    """转发用的 base（已归一），``{base}/chat/completions`` 即对话端点。"""
    return normalize_base_url(url)


def _model_list_of(payload) -> list[str]:
    """从 ``GET /v1/models`` 响应提取模型 ID 列表（``data[].id``）。"""
    if isinstance(payload, dict):
        data = payload.get("data")
    elif isinstance(payload, list):
        data = payload
    else:
        data = None
    out = []
    for m in data or []:
        if isinstance(m, str):
            mid = m.strip()
        elif isinstance(m, dict):
            mid = str(m.get("id") or m.get("model") or "").strip()
        else:
            continue
        if mid and mid not in out:
            out.append(mid)
    return out


class CustomProviderClient(BaseClient):
    """自定义提供商账号客户端：Key 不过期，仅提供模型/额度查询。"""

    platform = "custom"
    display_name = "自定义提供商"

    def primary_token(self) -> str:
        return str(self.cred.get("apiKey") or "")

    def needs_refresh(self) -> bool:
        # API Key 无过期时间：永不需要刷新（expiresAt 恒空）。
        return False

    def refresh(self) -> bool:
        # 不可达：needs_refresh 恒 False，ensure_token 不会走到这里。
        return True

    def run_checkin(self) -> dict:
        return {"ok": False, "status": "自定义提供商无需签到", "credits": ""}

    # 模型清单 ---------------------------------------------------------------
    def base_url(self) -> str:
        return chat_base_url(str(self.cred.get("baseUrl") or ""))

    def fetch_models(self, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
        base = self.base_url()
        token = self.primary_token()
        if not base or not token:
            raise PlatformError("账号缺少 baseUrl 或 API Key")
        payload = http_request(
            "GET", f"{base}/models",
            {"Authorization": f"Bearer {token}"}, timeout=timeout)
        if payload.get("_status") in (401, 403):
            raise PlatformError("API Key 已失效或无权限（HTTP 401/403）")
        models = _model_list_of(payload)
        return [{"id": m, "name": ""} for m in models]

    # 额度（one-api 风格）----------------------------------------------------
    def query_credits_detail(self) -> dict:
        """组合 subscription + usage 两个端点，交给 credit_parse.parse_oneapi。

        任一端点 404/不支持时返回 {"subscription": None}，由解析层给出
        「不支持余额查询」的友好错误，而不是网络异常。
        """
        base = self.base_url()
        token = self.primary_token()
        if not base or not token:
            return {"subscription": None}
        headers = {"Authorization": f"Bearer {token}"}
        subscription = http_request(
            "GET", f"{base}/dashboard/billing/subscription", headers,
            timeout=DEFAULT_TIMEOUT)
        if subscription.get("_status") in (401, 403):
            return subscription
        if subscription.get("_status") and subscription["_status"] != 200:
            # 上游不支持余额接口（404/405 等）：返回无 subscription 的组合体
            return {"subscription": None}
        # usage 统计窗口：one-api 惯例传最近一年（未用完的额度不会因此漏计——
        # total_usage 是窗口内累计消费，hard_limit 是总额度）
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=365)
        fmt = "%Y-%m-%d"
        usage = http_request(
            "GET",
            f"{base}/dashboard/billing/usage"
            f"?start_date={start.strftime(fmt)}&end_date={now.strftime(fmt)}",
            headers, timeout=DEFAULT_TIMEOUT)
        if not isinstance(usage, dict) or usage.get("_status") not in (None, 200):
            usage = {}
        return {"subscription": subscription, "usage": usage}


def account_api_key(credentials) -> str:
    """从账号凭证（dict 或 JSON 串）中取 API Key。"""
    if isinstance(credentials, str):
        try:
            credentials = json.loads(credentials or "{}")
        except (ValueError, TypeError):
            credentials = {}
    if not isinstance(credentials, dict):
        return ""
    return str(credentials.get("apiKey") or "")
