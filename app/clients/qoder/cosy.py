"""Qoder cosy 协议：签名、会话加密、自定义 base64 编码。

移植自 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）的 ``internal/cosy/{signature,session,encoding}.go``，
行为逐字节对齐。协议要点：

1. **请求签名** ``sign_request``：MD5(payloadB64 + "\\n" + cosyKey + "\\n" +
   cosyDate + "\\n" + body + "\\n" + pathWithoutAlgo) 的十六进制。
2. **旧版签名** ``sign_legacy``：MD5("cosy" + "&" + SecretB64 + "&" + date)，
   用于 jobToken（PAT 交换）接口。
3. **会话** ``Session``：随机 16 字节 tempKey（取 hex 前 16 位）→ RSA(PKCS1v15,
   服务端公钥) 加密得到 cosyKey（base64）；身份 JSON 经 AES-CBC(tempKey, IV=key)
   加密得到 info（base64）。请求头 Authorization = ``Bearer COSY.<payloadB64>.<sig>``。
4. **自定义 base64** ``encode``/``decode``：标准 base64 后按 n/3 位置重排，再映射
   到自定义字母表（填充符 ``$``）。这是 cosy 协议特有的混淆，必须原样。

⚠️ 本模块只依赖标准库（hashlib/hmac/base64/json/struct + cryptography）。
"""

import base64
import hashlib
import json
import uuid as _uuid
from calendar import timegm
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
APP_CODE = "cosy"
# base64("war, war never changes")：cosy 旧版签名的固定密钥
SECRET_B64 = "d2FyLCB3YXIgbmV2ZXIgY2hhbmdlcw=="
SEP = "&"
# Cosy-Version：取自官方桌面 app（magpie 实证 app 0.4.8/build 79743374 为
# 1.1.69，2026-10-14 transport config）。Cosy-ClientType 声称桌面端，版本须与
# 桌面 app 一致；官方 app 升级后此处跟着升。
COSY_VERSION = "1.1.69"

# 服务端 RSA 公钥（cosy 会话密钥交换用），与参考项目一致
SERVER_PUB_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----"""


# ---------------------------------------------------------------------------
# 自定义 base64 编码（cosy Encode/Decode）
# ---------------------------------------------------------------------------
_CUSTOM_ALPHABET = "_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!"
_STD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_CUSTOM_PAD = "$"

# c2s: 自定义字符 -> 标准字符（Decode 用）；s2c: 标准字符 -> 自定义字符（Encode 用）
_C2S = [""] * 128
_S2C = [""] * 128
for _i in range(64):
    _C2S[ord(_CUSTOM_ALPHABET[_i])] = _STD_ALPHABET[_i]
    _S2C[ord(_STD_ALPHABET[_i])] = _CUSTOM_ALPHABET[_i]
_C2S[ord(_CUSTOM_PAD)] = "="
_S2C[ord("=")] = _CUSTOM_PAD


def encode(plaintext: bytes) -> str:
    """标准 base64 → 位置重排 → 自定义字母表映射。异常抛 ValueError。"""
    std = base64.b64encode(plaintext).decode("ascii")
    n = len(std)
    a = n // 3
    rearranged = std[n - a:] + std[a:n - a] + std[:a]
    out = []
    for ch in rearranged:
        code = ord(ch)
        if code >= 128 or not _S2C[code]:
            raise ValueError(f"char out of alphabet: {code}")
        out.append(_S2C[code])
    return "".join(out)


def decode(encoded: str) -> bytes:
    """自定义字母表映射 → 位置还原 → 标准 base64 解码。异常抛 ValueError。"""
    n = len(encoded)
    mapped = []
    for ch in encoded:
        code = ord(ch)
        if code >= 128 or not _C2S[code]:
            raise ValueError(f"char out of custom alphabet: {code}")
        mapped.append(_C2S[code])
    a = n // 3
    std = "".join(mapped[n - a:]) + "".join(mapped[a:n - a]) + "".join(mapped[:a])
    return base64.b64decode(std)


# ---------------------------------------------------------------------------
# 时间 / 签名
# ---------------------------------------------------------------------------
def current_date() -> str:
    """cosy date 头格式（RFC1123 GMT），如 ``Mon, 02 Jan 2006 15:04:05 GMT``。"""
    return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def md5_hex(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def sign_legacy(date: str) -> str:
    """旧版签名（jobToken / PAT 交换用）。"""
    return md5_hex(f"{APP_CODE}{SEP}{SECRET_B64}{SEP}{date}")


def sign_request(payload_b64: str, cosy_key: str, cosy_date: str,
                 body: str, path_without_algo: str) -> str:
    """新版签名（Bearer COSY 请求用）。

    ``path_without_algo`` 为去掉 ``/algo`` 前缀的 URL path。
    """
    s = "\n".join([payload_b64, cosy_key, cosy_date, body, path_without_algo])
    return md5_hex(s)


def path_sig_from(url: str) -> str:
    """从完整 URL 提取参与签名的 path（去掉 ``/algo`` 前缀）。"""
    from urllib.parse import urlsplit
    p = urlsplit(url).path or ""
    if p.startswith("/algo"):
        p = p[len("/algo"):]
    return p


# ---------------------------------------------------------------------------
# UUID / token 工具（对齐 cosy 生成规则）
# ---------------------------------------------------------------------------
def new_uuid() -> str:
    return str(_uuid.uuid4())


def new_request_id() -> str:
    """32 位十六进制请求 ID（每请求纯随机，与官方客户端同形）。"""
    return _uuid.uuid4().hex


def new_hex_token(n: int) -> str:
    import os
    raw = os.urandom((n + 1) // 2).hex()
    return raw[:n]


def unix_sec() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def unix_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def utc_ts_to_epoch(s: str) -> int:
    """RFC1123 GMT 字符串 → epoch 秒（供调试）。"""
    try:
        return timegm(datetime.strptime(s, "%a, %d %b %Y %H:%M:%S GMT")
                      .timetuple())
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# 会话（RSA + AES-CBC）
# ---------------------------------------------------------------------------
class AuthIdentity:
    """cosy 身份字段（加密进 info）。"""

    __slots__ = ("name", "aid", "uid", "yx_uid", "organization_id",
                 "organization_name", "user_type", "security_oauth_token",
                 "refresh_token")

    def __init__(self, name: str = "", aid: str = "", uid: str = "",
                 yx_uid: str = "", organization_id: str = "",
                 organization_name: str = "", user_type: str = "",
                 security_oauth_token: str = "", refresh_token: str = ""):
        self.name = name
        self.aid = aid
        self.uid = uid
        self.yx_uid = yx_uid
        self.organization_id = organization_id
        self.organization_name = organization_name
        self.user_type = user_type
        self.security_oauth_token = security_oauth_token
        self.refresh_token = refresh_token

    def to_payload(self) -> bytes:
        m = {
            "name": self.name,
            "aid": self.aid,
            "uid": self.uid,
            "yx_uid": self.yx_uid,
            "organization_id": self.organization_id,
            "organization_name": self.organization_name,
            "user_type": self.user_type,
            "security_oauth_token": self.security_oauth_token,
            "refresh_token": self.refresh_token,
        }
        return json.dumps(m, ensure_ascii=False).encode("utf-8")


def _rsa_encrypt(plaintext: bytes) -> bytes:
    """RSA PKCS#1 v1.5 加密（用服务端公钥）。"""
    import os

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    pub = serialization.load_pem_public_key(SERVER_PUB_KEY_PEM.encode("ascii"))
    return pub.encrypt(plaintext, padding.PKCS1v15())


def _aes_encrypt_cbc(plain: bytes, key: bytes) -> bytes:
    """AES-CBC 加密，IV = key 前 16 字节，PKCS#7 填充。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    bs = 16
    pad = bs - len(plain) % bs
    padded = plain + bytes([pad]) * pad
    iv = key[:bs]
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


class Session:
    """cosy 会话上下文：cosyKey（RSA 加密的 tempKey）+ info（AES 加密的身份）。

    一次构造即固定 cosyKey/info（同一 ``tempKey``），据此生成每次请求的
    Authorization 头（每次请求 payloadB64 中 requestId 不同，故 sig 不同）。
    """

    def __init__(self, identity: AuthIdentity, machine_id: str,
                 machine_token: str, machine_type: str):
        import os
        temp_key = os.urandom(16).hex()[:16].encode("ascii")  # 16 字符 ASCII
        cosy_key_bytes = _rsa_encrypt(temp_key)
        self.temp_key = temp_key
        self.cosy_key = base64.b64encode(cosy_key_bytes).decode("ascii")
        payload = identity.to_payload()
        enc = _aes_encrypt_cbc(payload, temp_key)
        self.info = base64.b64encode(enc).decode("ascii")
        self.identity = identity
        self.machine_id = machine_id
        self.machine_token = machine_token
        self.machine_type = machine_type

    def build_payload_b64(self) -> str:
        """构造请求 payload（含 info/requestId 等），base64 后返回。"""
        m = {
            "cosyVersion": COSY_VERSION,
            "ideVersion": "",
            "info": self.info,
            "requestId": new_uuid(),
            "version": "v1",
        }
        return base64.b64encode(
            json.dumps(m, ensure_ascii=False).encode("utf-8")).decode("ascii")

    def compose_bearer(self, payload_b64: str, sig: str) -> str:
        return f"Bearer COSY.{payload_b64}.{sig}"
