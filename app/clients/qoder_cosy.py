"""Qoder 老一代 COSY 签名的实现（api3.qoder.sh 协议专用）。

本模块用于 /algo/* 端点（模型列表等）的签名请求，不用于推理（推理走新一代纯 Bearer 通道）。
核心：RSA+AES-CBC 混合加密生成 cosy-key / info 字段，md5 构造签名。

参考：QoderGateway/src/qoder2api/auth.py、src/qoder2api/encoding.py。
"""
import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# Qoder 服务端公钥（硬编码，来自 QoderGateway）
SERVER_PUBKEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----"""


def new_machine() -> tuple[str, str, str]:
    """生成新的机器标识 (machine_id/machine_token/machine_type)。"""
    machine_id = str(uuid.uuid4())
    seed = (str(uuid.uuid4()) + str(uuid.uuid4()))[:50].encode()
    machine_token = base64.urlsafe_b64encode(seed).decode().rstrip("=")
    machine_type = uuid.uuid4().hex[:18]
    return machine_id, machine_token, machine_type


@dataclass(frozen=True)
class SessionContext:
    temp_key: bytes = field(repr=False)
    cosy_key: str
    info: str
    identity: dict
    machine_id: str
    machine_token: str
    machine_type: str


def auth_payload(identity: dict) -> bytes:
    """构建认证 Payload JSON。"""
    payload = {
        "name": identity.get("name", ""),
        "aid": identity.get("uid", ""),
        "uid": identity.get("uid", ""),
        "yx_uid": "",
        "organization_id": "",
        "organization_name": "",
        "user_type": identity.get("user_type", "personal_standard"),
        "security_oauth_token": identity.get("accessToken", ""),
        "refresh_token": identity.get("refreshToken", ""),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def rsa_encrypt(plain: bytes) -> bytes:
    public_key = serialization.load_pem_public_key(SERVER_PUBKEY_PEM)
    return public_key.encrypt(plain, asymmetric_padding.PKCS1v15())


def aes_cbc_pkcs7_encrypt(plain: bytes, key: bytes) -> bytes:
    iv = key[:16]
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def new_session(identity: dict, machine_id: str, machine_token: str, machine_type: str) -> SessionContext:
    """创建一个会话上下文。"""
    temp_key = uuid.uuid4().hex[:16].encode("ascii")  # match QoderGateway's hex[:16] format
    cosy_key = base64.b64encode(rsa_encrypt(temp_key)).decode()
    info = base64.b64encode(aes_cbc_pkcs7_encrypt(auth_payload(identity), temp_key)).decode()
    return SessionContext(temp_key, cosy_key, info, identity, machine_id, machine_token, machine_type)


def build_payload_b64(info: str) -> str:
    """将 info 包装并 base64 encode。"""
    payload = {
        "cosyVersion": "0.1.43",
        "ideVersion": "",
        "info": info,
        "requestId": str(uuid.uuid4()),
        "version": "v1",
    }
    raw = json.dumps(dict(sorted(payload.items())), separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


def sign_request(payload_b64: str, cosy_key: str, date_str: str, body: str, path_without_algo: str) -> str:
    """计算 MD5 签名：auth: Bearer COSY.{payload}.{sig}。"""
    raw = f"{payload_b64}\n{cosy_key}\n{date_str}\n{body}\n{path_without_algo}"
    return hashlib.md5(raw.encode()).hexdigest()


def signed_headers(session: SessionContext, url: str, body: str, accept: str, extra_headers: dict | None = None) -> dict[str, str]:
    """为给定 URL 生成完整的 COSY 签名头。"""
    from urllib.parse import urlparse
    path = urlparse(url).path
    # /algo/* → strip the leading "/algo"
    path_sig = path[len("/algo"):] if path.startswith("/algo") else path
    payload_b64 = build_payload_b64(session.info)
    date_str = str(int(time.time()))
    sig = sign_request(payload_b64, session.cosy_key, date_str, body, path_sig)
    headers: dict[str, str] = {
        "cosy-data-policy": "AGREE",
        "content-type": "application/json",
        "cosy-machinetype": session.machine_type,
        "cosy-clienttype": "5",
        "cosy-date": date_str,
        "cosy-user": session.identity.get("uid", ""),
        "cosy-key": session.cosy_key,
        "accept": accept,
        "cosy-clientip": "169.254.198.161",
        "authorization": f"Bearer COSY.{payload_b64}.{sig}",
        "accept-encoding": "identity",
        "cosy-version": "0.1.43",
        "cosy-machineid": session.machine_id,
        "cosy-machinetoken": session.machine_token,
        "login-version": "v2",
        "user-agent": "qoder/1.1.16",
    }
    if extra_headers:
        headers.update(extra_headers)
    return headers
