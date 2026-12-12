"""WASM 平台凭证的装饰/校验钩子（由 ``PlatformSpec`` 声明）。"""
import uuid

from ...platforms.base import creds_of

PROVIDER_KEY = "wasmProvider"
ACCOUNT_KEY = "wasmAccount"
UID_KEY = "wasmUid"
SECRET_KEY = "wasmSecret"
LABEL_KEY = "wasmLabel"

IDENTITY_KEYS = (PROVIDER_KEY, ACCOUNT_KEY, UID_KEY, LABEL_KEY)

_MARKERS = (PROVIDER_KEY, ACCOUNT_KEY, UID_KEY, LABEL_KEY, SECRET_KEY,
            "accessToken")


def _secret_of(cred: dict):
    raw = cred.get(SECRET_KEY)
    if isinstance(raw, str) and raw.strip():
        return raw
    if isinstance(raw, dict) and raw:
        return raw
    out = {k: v for k, v in cred.items() if k not in _MARKERS}
    return out


def decorate(spec, credentials: dict) -> dict:
    cred = dict(credentials or {})
    provider = str((spec.extra or {}).get("pluginProvider") or "").strip()
    if provider:
        cred.setdefault(PROVIDER_KEY, provider)
    if not _secret_of(cred):
        # 前端只提交了插件原生凭证：整份收进 wasmSecret，标记留在外层。
        secret = {k: v for k, v in cred.items() if k not in _MARKERS}
        if secret:
            cred[SECRET_KEY] = secret
    if not str(cred.get(ACCOUNT_KEY) or "").strip():
        cred[ACCOUNT_KEY] = uuid.uuid4().hex
    return cred


def has_primary(spec, credentials: dict) -> bool:
    cred = credentials or {}
    return bool(_secret_of(cred))


def secret_of(cred: dict):
    return _secret_of(cred or {})


def uid_of(credentials) -> str:
    cred = creds_of(credentials)
    return str(cred.get(UID_KEY) or cred.get(ACCOUNT_KEY) or cred.get("uid") or "")