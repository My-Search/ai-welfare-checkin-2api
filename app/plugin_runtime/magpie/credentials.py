"""Magpie 平台凭证的装饰/校验钩子（由 ``PlatformSpec`` 声明）。"""
import uuid

from ...platforms.base import creds_of

PROVIDER_KEY = "magpieProvider"
ACCOUNT_KEY = "magpieAccount"
UID_KEY = "magpieUid"
AUTH_KEY = "magpieAuth"
LABEL_KEY = "magpieLabel"

#: 重新授权时属于账号身份的键，必须从旧凭证续上。
IDENTITY_KEYS = (PROVIDER_KEY, ACCOUNT_KEY, UID_KEY, LABEL_KEY)


def decorate(spec, credentials: dict) -> dict:
    """补齐 provider / 账号槽位；裸 Token 归一成插件 API 鉴权。"""
    cred = dict(credentials or {})
    provider = str((spec.extra or {}).get("pluginProvider") or "").strip()
    if provider:
        cred.setdefault(PROVIDER_KEY, provider)
    auth = cred.get(AUTH_KEY)
    if not isinstance(auth, dict) or not auth:
        token = str(cred.get("accessToken") or cred.get("apiKey")
                    or cred.get("key") or "").strip()
        if token:
            cred[AUTH_KEY] = {"type": "api", "key": token, "metadata": {}}
            cred.setdefault("accessToken", token)
    if not str(cred.get(ACCOUNT_KEY) or "").strip():
        cred[ACCOUNT_KEY] = uuid.uuid4().hex
    return cred


def has_primary(spec, credentials: dict) -> bool:
    cred = credentials or {}
    return bool(cred.get(AUTH_KEY)) or bool(
        str(cred.get("accessToken") or "").strip())


def auth_of(cred: dict):
    auth = cred.get(AUTH_KEY)
    if isinstance(auth, dict) and auth:
        return auth
    token = str(cred.get("accessToken") or "").strip()
    if token:
        return {"type": "api", "key": token, "metadata": {}}
    return None


def uid_of(credentials) -> str:
    cred = creds_of(credentials)
    return str(cred.get(UID_KEY) or cred.get(ACCOUNT_KEY) or cred.get("uid") or "")