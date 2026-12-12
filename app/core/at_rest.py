"""服务端密钥的落盘加密：所有「拿到就能直接冒用」的值都以密文存盘。

用途包括 WebDAV 密码 / 同步口令（本模块最早的用处），以及账号凭证、反代
API Key、插件运行时的凭据缓存（经 ``core/secrets.py`` 以各自的用途标签调用）。
不同用途由 HKDF 派生隔离，一份密文解不出另一种用途的内容。

为什么需要：这些值一旦明文存进磁盘，任何能读 ``data/`` 目录的东西（误传的
备份、容器快照、只读挂载的运维账号）都直接拿到可用凭据。落盘加密把「读到
数据」与「拿到密钥」拆成两件事——默认密钥在 ``data/secret.key``（与数据库
分开的两个文件），也可以由 ``SECRET_KEY`` 环境变量提供、完全不进数据卷。

密钥从哪来：``SECRET_KEY``（``core.secrets_store``，环境变量优先，否则首启
生成 ``data/secret.key``）→ HKDF-SHA256 派生 32 字节数据密钥。派生带用途标签
（``purpose``），使不同用途的密文互不可解，也让以后换用途不必换主密钥。

⚠️ 边界要说清楚：这是**同一台机器上的静态加密**，不是「攻击者拿到整机也解不开」
——能读到整个 ``data/`` 目录的人通常也能读到同目录的 ``secret.key``。它挡的是
「数据库 / 某个文件被单独复制走」这一类最常见的泄露路径（备份脚本、SQL 导出、
日志上报、误提交）；要更强的隔离就把 ``SECRET_KEY`` 放进环境变量或密钥管理服务。
真正保护同步链路的是 WebDAV 上的 TLS + 同步文件的端到端 AES-GCM 加密。
"""
import base64
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_PREFIX = "atrest:v1:"
#: 密文前缀（调用方据此判断「这个值是否已加密」，不必自己解密）。
PREFIX = _PREFIX
_NONCE_BYTES = 12
_KEY_BYTES = 32


def _master_key() -> bytes:
    """主密钥字节（延迟导入：secrets_store 依赖 db，避免循环导入）。"""
    from .secrets_store import get_secret_key
    return get_secret_key().encode("utf-8")


def _derive(purpose: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_BYTES,
        salt=b"wc-checkin-at-rest",
        info=f"wc-checkin:{purpose}".encode("utf-8"),
    ).derive(_master_key())


def encrypt(plaintext: str, purpose: str) -> str:
    """加密为 ``atrest:v1:<b64(nonce|ciphertext)>``；空串原样返回（未配置即无密文）。"""
    if not plaintext:
        return ""
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(_derive(purpose)).encrypt(
        nonce, plaintext.encode("utf-8"), purpose.encode("utf-8"))
    return _PREFIX + base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt(blob: str, purpose: str) -> str:
    """解密 ``encrypt`` 的产物。

    不带前缀的值按**明文**原样返回：兼容升级前手工写进 meta 的旧值，也让
    「先写明文、后开加密」的迁移不必写一次性脚本。解密失败抛 ``ValueError``
    （SECRET_KEY 被换过 / 值被篡改），调用方应提示重新填写而不是静默当成空。
    """
    if not blob:
        return ""
    if not blob.startswith(_PREFIX):
        return blob
    try:
        raw = base64.b64decode(blob[len(_PREFIX):])
    except (ValueError, TypeError) as e:
        raise ValueError("加密值格式损坏") from e
    if len(raw) <= _NONCE_BYTES:
        raise ValueError("加密值格式损坏")
    nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    try:
        return AESGCM(_derive(purpose)).decrypt(
            nonce, ciphertext, purpose.encode("utf-8")).decode("utf-8")
    except Exception as e:  # InvalidTag：SECRET_KEY 变了或值被改
        raise ValueError("无法解密（SECRET_KEY 可能已更换），请重新填写") from e
