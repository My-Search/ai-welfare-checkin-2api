"""JWT 工具：只解 payload、不验签。

小浣熊与 AutoClaw 的 login token 都是标准 JWT，网关只需要 ``exp``（临期判定）
与用户标识；验签没有意义——token 好不好用由上游说了算。
"""
import base64
import json
import time


def decode_claims(token: str) -> dict | None:
    """解码 JWT payload 段（第二段）。失败返回 None，绝不抛异常。"""
    raw = strip_bearer(token)
    parts = raw.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    payload = parts[1].replace("-", "+").replace("_", "/")
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.b64decode(payload))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def expiry_seconds(token: str, default: float = 0.0) -> float:
    """token 的过期时刻（Unix 秒）；解不出 ``exp`` 时返回 default。"""
    claims = decode_claims(token)
    if not claims:
        return default
    exp = _number(claims.get("exp"))
    if exp and exp > 0:
        # 上游偶尔下发毫秒时间戳，统一归一到秒
        return exp / 1000.0 if exp > 1e11 else exp
    return default


def issued_at(token: str, default: float = 0.0) -> float:
    """token 的签发时刻（Unix 秒）；解不出 ``iat`` 时返回 default。"""
    claims = decode_claims(token)
    if not claims:
        return default
    iat = _number(claims.get("iat"))
    if iat and iat > 0:
        return iat / 1000.0 if iat > 1e11 else iat
    return default


def strip_bearer(value: str) -> str:
    text = str(value or "").strip()
    if text[:7].lower() == "bearer ":
        return text[7:].strip()
    return text


def js_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num and abs(num) != float("inf") else None


def hex_id_to_decimal(value) -> str:
    """十六进制字符串 → 十进制字符串（小浣熊 ``iss`` / ``sid`` 的用户 id 约定）。"""
    raw = str(value or "").strip()
    if raw[:2].lower() == "0x":
        raw = raw[2:]
    if not raw:
        return ""
    try:
        return str(int(raw, 16))
    except ValueError:
        return ""


def jwt_now() -> float:
    return time.time()