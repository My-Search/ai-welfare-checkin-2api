"""备份文件加解密：把含账号凭证的导出 JSON 用「口令派生密钥」加密。

导出侧：用户输入口令 → PBKDF2-HMAC-SHA256 派生密钥 → AES-256-GCM 加密整份 JSON。
导入侧：识别加密信封 → 用同一口令解密还原 JSON → 交给常规导入流程。

设计要点（为什么这么做）：
- **AEAD 而非裸 AES**：GCM 同时提供机密性与完整性，口令错误 / 文件被篡改都会
  在解密时直接报错，不会把半截乱码喂给 JSON 解析器产生误导性报错。
- **口令不进文件**：只存 salt / nonce / 迭代次数。salt 与 nonce 每次导出随机，
  同一口令两次导出密文不同。
- **信封自带格式标识**：``format`` 字段让导入侧能区分「本系统加密备份」与
  「明文 9router / 裸凭证」，从而只在必要时向用户索要口令。
- **迭代次数可随版本提升**：文件里记录 iterations，导入时按文件里的值派生，
  将来调高默认值不会导致旧备份无法解开。
"""
import base64
import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

# 信封格式标识：导入侧据此判定「这是本系统加密备份，需要口令」
ENVELOPE_FORMAT = "wc-checkin-encrypted-backup"
# WebDAV 同步文件的信封标识。与备份用不同的 format：同步文件是「可合并的
# 增量状态」，混进备份导入流程会得到无意义的合并结果，两边都不该误认对方。
SYNC_FORMAT = "wc-checkin-sync"
ENVELOPE_VERSION = 1

# PBKDF2 迭代次数（OWASP 2023 对 PBKDF2-HMAC-SHA256 的建议下限为 600k）。
PBKDF2_ITERATIONS = 600_000
SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32

# 口令最短长度：与登录密码一致，避免用户导出时用一个字符的口令
MIN_PASSWORD_LEN = 6


class BackupCryptoError(Exception):
    """加解密失败（口令错误、文件损坏或被篡改）。"""


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text)


def _derive_key(password: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(password.encode("utf-8"))


def encrypt_backup(payload: dict, password: str) -> dict:
    """把备份字典加密为信封字典（可直接 json.dumps 落盘）。

    口令过短抛 ``ValueError``（调用方应转成 400 提示用户）。
    """
    return _encrypt(payload, password, ENVELOPE_FORMAT)


def encrypt_sync_state(payload: dict, password: str) -> dict:
    """把 WebDAV 同步状态加密为信封（与备份同一套 AEAD 参数，不同 format）。

    同步文件同样含全部账号凭证，且要经公网 WebDAV 服务器中转，因此**上传前
    必须加密**：链路 TLS 只保护「客户端 ↔ WebDAV」，WebDAV 服务端本身、以及
    它的备份/日志里仍是明文；端到端加密后这些地方只能看到密文。
    """
    return _encrypt(payload, password, SYNC_FORMAT)


def _encrypt(payload: dict, password: str, fmt: str) -> dict:
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"加密口令至少 {MIN_PASSWORD_LEN} 位")

    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    key = _derive_key(password, salt, PBKDF2_ITERATIONS)

    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    return {
        "format": fmt,
        "version": ENVELOPE_VERSION,
        "cipher": "AES-256-GCM",
        "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": _b64e(salt),
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
    }


def is_encrypted_backup(obj) -> bool:
    """是否为本系统加密信封（只认 format 标识，不看其它字段）。"""
    return isinstance(obj, dict) and obj.get("format") == ENVELOPE_FORMAT


def is_encrypted_sync(obj) -> bool:
    """是否为 WebDAV 同步信封（只认 format 标识）。"""
    return isinstance(obj, dict) and obj.get("format") == SYNC_FORMAT


def decrypt_backup(envelope: dict, password: str) -> dict:
    """解密信封，返回原始备份字典。

    口令错误 / 文件被篡改 → ``BackupCryptoError``。
    """
    return _decrypt(envelope, password, "加密备份文件")


def decrypt_sync_state(envelope: dict, password: str) -> dict:
    """解密 WebDAV 同步信封（与 ``decrypt_backup`` 同一套校验）。

    口令错误 / 内容被篡改 → ``BackupCryptoError``。GCM 的认证标签同时覆盖
    salt/nonce/密文之外的一切，篡改远端文件无法得到「看似合法」的 JSON。
    """
    return _decrypt(envelope, password, "同步文件")


def _decrypt(envelope: dict, password: str, what: str) -> dict:
    try:
        iterations = int(envelope.get("iterations") or PBKDF2_ITERATIONS)
        salt = _b64d(str(envelope["salt"]))
        nonce = _b64d(str(envelope["nonce"]))
        ciphertext = _b64d(str(envelope["ciphertext"]))
    except (KeyError, TypeError, ValueError) as e:
        raise BackupCryptoError(f"{what}结构不完整: {e}") from e

    key = _derive_key(password, salt, iterations)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    except Exception as e:  # InvalidTag 等：一律视为口令错误或文件损坏
        raise BackupCryptoError("口令错误或文件已损坏") from e

    try:
        return json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise BackupCryptoError(f"解密成功但内容不是合法 JSON: {e}") from e