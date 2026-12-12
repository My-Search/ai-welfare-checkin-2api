"""插件运行时（Magpie / WASM）的备份往返钩子。

这两类平台的凭证不是「accessToken + refreshToken」的固定形状，而是各自的私有
结构。往返规则统一为：**完整凭证原样放进 ``wcCredentials``**，9router 的标准
字段只做兼容占位；缺失 ``wcCredentials`` 时如实报不支持，绝不伪造可用凭证。

规则挂在 ``PlatformSpec.backup_*``，``backup_service`` 按钩子分派，不再按平台名
硬编码。
"""
from __future__ import annotations

#: 凭证里的运行时标记键 → 运行时名。
_RUNTIME_MARKERS = (
    ("magpieProvider", "magpie"),
    ("wasmProvider", "wasm"),
)


def runtime_of(cred) -> str:
    if not isinstance(cred, dict):
        return ""
    for marker, runtime in _RUNTIME_MARKERS:
        if str(cred.get(marker) or "").strip():
            return runtime
    return ""


def is_plugin_credentials(cred) -> bool:
    return bool(runtime_of(cred))


def _uid_of(cred: dict) -> str:
    runtime = runtime_of(cred)
    if runtime == "magpie":
        return str(cred.get("magpieUid") or cred.get("magpieAccount") or "")
    if runtime == "wasm":
        return str(cred.get("wasmUid") or cred.get("wasmAccount") or "")
    return ""


def _primary_token(cred: dict) -> str:
    """该运行时的主令牌，填进 9router 的 ``accessToken`` 槽位（仅作占位）。"""
    runtime = runtime_of(cred)
    if runtime == "magpie":
        auth = cred.get("magpieAuth")
        if isinstance(auth, dict):
            token = auth.get("access") or auth.get("key")
            if token:
                return str(token)
        return str(cred.get("accessToken") or "")
    if runtime == "wasm":
        secret = cred.get("wasmSecret")
        if isinstance(secret, dict):
            token = secret.get("access") or secret.get("accessToken")
            if token:
                return str(token)
        return str(cred.get("accessToken") or "")
    return ""


def export(cred, conn: dict) -> None:
    if not isinstance(cred, dict) or not cred:
        return
    conn["wcCredentials"] = dict(cred)
    uid = _uid_of(cred)
    if uid:
        conn["uid"] = uid
    token = _primary_token(cred)
    if token:
        conn["accessToken"] = token


def import_(conn: dict, access: str, refresh: str, exp: float):
    wc = conn.get("wcCredentials")
    if not isinstance(wc, dict) or not wc:
        return {}, ""
    cred = dict(wc)
    uid = str(conn.get("wcUid") or _uid_of(cred) or "")
    return cred, uid


def bare(cred, hint: str = ""):
    if not isinstance(cred, dict) or not is_plugin_credentials(cred):
        return None, ""
    return dict(cred), _uid_of(cred)


def guess(cred, hint: str = ""):
    runtime = runtime_of(cred)
    if not runtime:
        return None
    try:
        if runtime == "magpie":
            from .magpie.dynamic import platform_key
            provider = str(cred.get("magpieProvider") or "").strip()
            return platform_key(provider) if provider else None
        from .wasm.dynamic import platform_key
        provider = str(cred.get("wasmProvider") or "").strip()
        return platform_key(provider) if provider else None
    except Exception:  # noqa: BLE001 - 识别主流程不应被动态模块异常打断
        return None


def fingerprint(cred) -> str:
    """插件凭证指纹：整份私有结构规范化后哈希。

    不能用 ``accessToken|refreshToken``：Magpie 的 accessToken 只是槽位占位，
    WASM 的真凭证在 ``wasmSecret`` 里——按标准字段哈希会退化成常量。
    """
    import hashlib
    import json as _json
    body = cred if isinstance(cred, dict) else {}
    raw = _json.dumps(body, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]