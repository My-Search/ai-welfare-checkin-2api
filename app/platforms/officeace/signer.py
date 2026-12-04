"""OfficeAce 控制面请求签名（华为云 SDK / V11）。

上游事实来源：``Agent2Providers`` 的 ``wasm/officeace/src/signer.rs``。
两条算法只在下述差异上不同，规范化（RFC3986 路径/查询、头名小写、空白折叠、
正文 SHA-256）完全共用：

- ``SDK-HMAC-SHA256``：IAM / agentarts 云接口；
- ``V11-HMAC-SHA256``：账号模型网关的 ``/v1/...`` 控制面（APIC 签名）。
"""
import hashlib
import hmac
import json
from datetime import datetime, timezone
from urllib.parse import quote, quote_from_bytes, unquote_to_bytes, urlsplit

from . import endpoints

_SAFE = "-_.~"


def _encode(text: str) -> str:
    return quote(str(text), safe=_SAFE)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def canonical_path(path: str) -> str:
    """路径规范化：逐段解码后按 RFC3986 重编码，并补尾部斜杠。"""
    normalized = "/".join(
        quote_from_bytes(unquote_to_bytes(part), safe=_SAFE)
        for part in str(path or "/").split("/"))
    return normalized if normalized.endswith("/") else normalized + "/"


def canonical_query(raw_query: str) -> str:
    pairs = []
    for item in str(raw_query or "").split("&"):
        if not item:
            continue
        key, _, value = item.partition("=")
        pairs.append((key, value))
    pairs.sort()
    return "&".join(f"{_encode(key)}={_encode(value)}" for key, value in pairs)


def _canonical_headers(headers: dict) -> tuple[str, str]:
    cleaned = {}
    for name, value in headers.items():
        cleaned[str(name).lower()] = " ".join(str(value).split())
    signed = ";".join(sorted(cleaned))
    block = "".join(f"{name}:{cleaned[name]}\n" for name in sorted(cleaned))
    return block, signed


def _v11_key(access_key: str, secret_key: str, scope: str) -> bytes:
    first = _hmac(access_key.encode("utf-8"), secret_key.encode("utf-8"))
    derived = _hmac(first, scope.encode("utf-8") + b"\x01").hex()
    return derived.encode("ascii")


def sign(credential: dict, algorithm: str, method: str, url: str,
         body: bytes = b"", extra: dict | None = None,
         date: str | None = None) -> dict:
    """返回**实际要发送**的请求头（含 authorization）。

    ``credential`` 至少含 ``accessKeyId`` / ``secretAccessKey``；可选
    ``securityToken`` / ``projectId``。``date`` 仅供测试固定时钟。
    """
    access_key = str(credential.get("accessKeyId") or "")
    secret_key = str(credential.get("secretAccessKey") or "")
    if not access_key or not secret_key:
        raise ValueError("OfficeAce 控制面 AK/SK 不完整")

    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    stamp = date or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    headers = {str(k).lower(): str(v) for k, v in (extra or {}).items()
               if isinstance(v, str)}
    headers.pop("user-agent", None)
    headers.pop("authorization", None)
    headers["host"] = host
    headers["x-sdk-date"] = stamp
    security = str(credential.get("securityToken") or "")
    if security:
        headers["x-security-token"] = security
    project = str(credential.get("projectId") or "")
    if project:
        headers["x-project-id"] = project

    header_block, signed = _canonical_headers(headers)
    canonical = "\n".join((
        method.upper(),
        canonical_path(parts.path),
        canonical_query(parts.query),
        header_block,
        signed,
        _sha256_hex(body),
    ))
    digest = _sha256_hex(canonical.encode("utf-8"))

    if algorithm == "V11":
        scope = f"{stamp[:8]}/{endpoints.REGION}/apic"
        text = f"V11-HMAC-SHA256\n{stamp}\n{scope}\n{digest}"
        signature = _hmac(_v11_key(access_key, secret_key, scope),
                          text.encode("utf-8")).hex()
        headers["authorization"] = (
            f"V11-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}")
    else:
        text = f"SDK-HMAC-SHA256\n{stamp}\n{digest}"
        signature = _hmac(secret_key.encode("utf-8"),
                          text.encode("utf-8")).hex()
        headers["authorization"] = (
            f"SDK-HMAC-SHA256 Access={access_key}, "
            f"SignedHeaders={signed}, Signature={signature}")
    return headers


def compact_json_body(value) -> bytes:
    """签名正文必须与发送字节一致：serde_json 同口径的紧凑 UTF-8 JSON。"""
    return json.dumps(value, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")