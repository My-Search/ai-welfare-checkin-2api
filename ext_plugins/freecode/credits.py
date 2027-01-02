"""Free Code 额度解析：免费模型不限量（仅依赖本机连接状态）。

``FreecodeClient.query_credits_detail`` 探测成功时返回 ``{"connected": True, ...}``；
未连接会直接抛 PlatformError 由宿主显示查询失败原因。本解析器对成功结果统一返回
``unlimited=True``（额度口径不限量，实际受上游频率限制，见 spec.quota.unit_hint）。
"""
from app.clients.credit_parse import error_result


def _ok_unlimited() -> dict:
    return {
        "ok": True,
        "expired": False,
        "unlimited": True,
        "remaining": 0.0,
        "capacity": 0.0,
        "used": 0.0,
        "general": None,
        "work": None,
        "general_parsed": None,
        "work_parsed": None,
        "segments": [],
        "membership_expire": None,
        "membership_next_billing": None,
        "reset_at": None,
        "error": "",
        "quota_parsed": False,
    }


def parse_freecode(payload) -> dict:
    if not isinstance(payload, dict) or not payload.get("connected"):
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("message") or payload.get("error") or "")
        return error_result(message or "FreeCode 未连接")
    return _ok_unlimited()
