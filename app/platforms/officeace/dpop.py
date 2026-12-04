"""OfficeAce 的 ES256 DPoP（P-256 + JWS）。

落盘形状沿用插件：``{"private_key_jwk": {...}, "public_key_jwk": {...}}``。
公钥是 JWS 头里要展示的 ``jwk``；签名输出 JWS 要求的 raw ``r||s``（64 字节），
不是 ``cryptography`` 默认的 DER。
"""
import base64
import json
import secrets
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    raw = str(text or "").strip()
    raw += "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw.encode("ascii"))


def _public_jwk(key) -> dict:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64url(numbers.x.to_bytes(32, "big")),
        "y": b64url(numbers.y.to_bytes(32, "big")),
    }


def generate_pair() -> dict:
    """生成一对 P-256 密钥并返回插件同形的 JWK 对。"""
    key = ec.generate_private_key(ec.SECP256R1())
    private = _public_jwk(key)
    private["d"] = b64url(
        key.private_numbers().private_value.to_bytes(32, "big"))
    return {"private_key_jwk": private, "public_key_jwk": _public_jwk(key)}


def load_pair(pair) -> tuple[ec.EllipticCurvePrivateKey, dict]:
    """校验并加载 JWK 对；私钥/公钥不一致直接报错（提示重新登录）。"""
    if not isinstance(pair, dict):
        raise ValueError("DPoP 密钥缺失，请重新网页登录")
    private = pair.get("private_key_jwk") or pair.get("privateKeyJwk")
    if not isinstance(private, dict) or private.get("kty") != "EC" \
            or private.get("crv") != "P-256":
        raise ValueError("DPoP 私钥必须使用 EC / P-256")
    scalar = b64url_decode(str(private.get("d") or ""))
    if len(scalar) != 32:
        raise ValueError("DPoP 私钥编码无效")
    key = ec.derive_private_key(int.from_bytes(scalar, "big"),
                                ec.SECP256R1())
    public = _public_jwk(key)
    stored = pair.get("public_key_jwk") or pair.get("publicKeyJwk") or {}
    for field in ("x", "y"):
        if stored.get(field) and stored[field] != public[field]:
            raise ValueError("DPoP 公私钥不一致，请重新网页登录")
    return key, public


def proof(pair, method: str, endpoint: str) -> str:
    """构造 ``DPoP`` 请求头的 ES256 proof。"""
    key, public = load_pair(pair)
    header = {"alg": "ES256", "typ": "dpop+jwt", "jwk": public}
    payload = {
        "htm": str(method or "").upper(),
        "htu": endpoint,
        "iat": int(time.time()),
        "jti": secrets.token_hex(16),
    }
    encoded = ".".join((
        b64url(json.dumps(header, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")),
        b64url(json.dumps(payload, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")),
    ))
    der = key.sign(encoded.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return encoded + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))