"""Free Code 平台客户端：无签到任务、免费额度不限量、模型目录来自本机 relay 配置。"""
from app.platforms.base import BaseClient, PlatformError

from . import relay


class FreecodeClient(BaseClient):
    """本机 Free Code 桌面端连接没有可续期的云端 token（relayKey 随桌面端重启轮换，
    请求时实时读取），凭证里的 ``accessToken`` 只作占位与账号身份标记。"""

    platform = "freecode"
    display_name = "Free Code"

    def needs_refresh(self) -> bool:
        return False

    def refresh(self) -> bool:
        return True

    def primary_token(self) -> str:
        return str(self.cred.get("accessToken") or "").strip() or "local-freecode"

    def run_checkin(self) -> dict:
        return {
            "platform": self.platform,
            "uid": str(self.cred.get("uid") or ""),
            "ok": True,
            "status": "Free Code 为免费模型，无签到任务",
        }

    def fetch_models(self) -> list[dict]:
        cfg = relay.get_reader().read(force=True)
        if not cfg.get("ok"):
            raise PlatformError(
                str(cfg.get("error") or "FreeCode 未连接（请打开并登录 Free Code 桌面端）"))
        models = []
        for item in cfg.get("models") or []:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            try:
                context_window = int(item.get("context_window") or 0)
            except (TypeError, ValueError):
                context_window = 0
            try:
                max_tokens = int(item.get("max_tokens") or 0)
            except (TypeError, ValueError):
                max_tokens = 0
            models.append({
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "context_window": max(context_window, relay.CONTEXT_WINDOW_FLOOR),
                "max_tokens": max_tokens or relay.DEFAULT_MAX_TOKENS,
            })
        if not models:
            raise PlatformError("FreeCode 账号目录里没有可用模型（请确认已登录 Free Code 桌面端）")
        return models

    def query_credits_detail(self) -> dict:
        status = relay.probe_connection()
        if not status.get("ok"):
            raise PlatformError(str(status.get("message") or status.get("error")
                                    or "FreeCode 未连接"))
        return {
            "connected": True,
            "message": str(status.get("message") or ""),
            "latency_ms": status.get("latency_ms"),
            "relay_origin": str(status.get("relay_origin") or ""),
            "models_count": status.get("models_count") or 0,
        }
