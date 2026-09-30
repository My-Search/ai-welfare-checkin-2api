"""平台客户端公共工具：HTTP 封装 + 凭证基类。

移植自 auto-checkin-master/checkin.py，行为保持一致。
"""
import base64
import json
import time
import urllib.error
import urllib.request

from .. import config

# 直连 opener：忽略系统/IE 代理设置。
# 平台域名（codebuddy.cn / trae.cn / api.trae.com.cn）均为国内直连可达；
# 若系统代理（如 Clash 127.0.0.1:7890）已开启但代理进程掉线，urllib 默认
# 会走代理并报 10061「目标计算机积极拒绝」，这里强制直连避免该问题。
# 如确需经代理访问平台，可设环境变量 CHECKIN_FORCE_PROXY=http://127.0.0.1:7890
_direct_opener: urllib.request.OpenerDirector | None = None


def _get_opener() -> urllib.request.OpenerDirector:
    global _direct_opener
    if _direct_opener is None:
        import os
        forced = os.environ.get("CHECKIN_FORCE_PROXY", "").strip()
        if forced:
            handler = urllib.request.ProxyHandler({
                "http": forced, "https": forced,
            })
        else:
            handler = urllib.request.ProxyHandler({})  # 空 = 直连
        _direct_opener = urllib.request.build_opener(handler)
    return _direct_opener


class PlatformError(Exception):
    """平台接口调用失败。"""


def http_request(method: str, url: str, headers: dict, body: dict | None = None,
                 timeout: int = 30) -> dict:
    """极简 urllib 封装，统一返回 dict。网络失败抛 PlatformError。"""
    data = None
    hdrs = dict(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("Content-Length", str(len(data)))

    req = urllib.request.Request(url, data=data, method=method)
    for k, v in hdrs.items():
        req.add_header(k, v)

    try:
        with _get_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return {"_raw": raw, "_status": resp.status}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"_raw": raw}
        if not isinstance(body, dict):
            body = {"_data": body}
        # 关键：非 2xx 时**始终**带上 _status。上游错误体多为合法 JSON
        # （如 Qoder 401 {"code":"TOKEN_EXPIRE",...}），此前直接返回解析结果
        # 会丢掉 HTTP 状态，调用方（qoder/workbuddy/trae 的鉴权判定、
        # credit_parse/quota_service 的失效判定）会把它当成正常业务响应，
        # 表现为「活动列表格式异常」这类误报而不是「登录已失效」。
        body["_status"] = e.code
        return body
    except urllib.error.URLError as e:
        raise PlatformError(f"网络请求失败: {e.reason}") from e
    except Exception as e:
        raise PlatformError(f"网络请求失败: {e}") from e


def user_id_from_jwt(token: str) -> str:
    """从 Cloud-IDE-JWT payload.data.id 提取用户 ID。"""
    if not token or "." not in token:
        return ""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        data = obj.get("data") if isinstance(obj, dict) else None
        uid = ""
        if isinstance(data, dict):
            uid = data.get("id") or data.get("UserID") or ""
        if not uid and isinstance(obj, dict):
            uid = obj.get("UserID") or obj.get("userId") or ""
        return str(uid) if uid else ""
    except Exception:
        return ""


class BaseClient:
    """平台客户端基类：管理 token 刷新与凭证读写。"""

    platform = "base"
    display_name = "Base"

    def __init__(self, credentials: dict, on_credentials_change=None):
        self.cred = dict(credentials)
        self.on_credentials_change = on_credentials_change  # 回调：凭证被刷新时持久化

    # 子类实现 ---------------------------------------------------------------
    def refresh(self) -> bool:  # pragma: no cover - 抽象
        raise NotImplementedError

    def run_checkin(self) -> dict:  # pragma: no cover - 抽象
        raise NotImplementedError

    def query_credits_only(self) -> str:
        return ""

    def primary_token(self) -> str:
        """反代/需鉴权场景用的主 token。

        默认取 ``accessToken``；各平台可覆盖（如 Qoder 用 deviceToken）。
        """
        return str(self.cred.get("accessToken") or "")

    # 公共 -------------------------------------------------------------------
    @property
    def expires_at(self) -> float:
        return float(self.cred.get("expiresAt", 0) or 0)

    def needs_refresh(self) -> bool:
        return self.expires_at - time.time() < config.REFRESH_MARGIN

    def token_dead(self) -> bool:
        """token 已过期且刷新被明确拒绝。"""
        return self.cred.get("_refresh_rejected") and self.expires_at <= time.time()

    def ensure_token(self) -> bool:
        """确保 accessToken 可用：临期则刷新并持久化。

        返回 True 表示 token 可用（可能刚刷新）；False 表示刷新被明确拒绝
        且 token 已过期，需要重新登录。额度/反代等只读场景使用。
        """
        if not self.needs_refresh():
            return True
        if self.refresh():
            self._persist()
            return True
        # 刷新失败：未过期仍可继续用旧 token，已过期且被拒绝则不可用
        return not (self.token_dead() or
                    (self.cred.get("_refresh_rejected") and self.expires_at <= time.time()))

    def mark_refresh_rejected(self, val: bool = True) -> None:
        self.cred["_refresh_rejected"] = val
        self._persist()

    def _persist(self) -> None:
        if self.on_credentials_change:
            self.on_credentials_change(self.to_cred())

    def to_cred(self) -> dict:
        out = {k: v for k, v in self.cred.items() if not k.startswith("_")}
        return out

    @staticmethod
    def _fmt_ts(ts: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
