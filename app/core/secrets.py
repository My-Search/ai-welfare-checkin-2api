"""账号 / 插件凭据的落盘加密：建立在 ``core/at_rest.py`` 之上。

不引入第二套密钥：主密钥由 ``core/secrets_store.py`` 统一管理（环境变量
``SECRET_KEY`` 优先，否则 ``data/secret.key``，再否则从旧位置搬迁），
``at_rest`` 按**用途标签**派生数据密钥，不同用途的密文互不可解。

用途划分：

- ``account-credentials``：数据库里所有平台的账号凭证；
- ``plugin-credentials``：Magpie / WASM 两个运行时写下的凭据缓存文件
  （``magpie/auth.json``、``wasm/accounts.json``）。

存盘形态是 ``atrest:v1:base64(nonce|密文|tag)``。没有前缀的值一律当作历史
明文原样读出——升级后旧数据仍能读，下一次写入时自动变成密文。

Node 侧宿主用同一格式（``plugin_runtime/secret-store.mjs``）：主密钥经进程
环境 ``AWC_SECRET_KEY`` 传入，HKDF 的 salt / info / AAD 与这里逐字节一致，
所以一边写、另一边读得开。

**解不开时必须报错**：把「密钥不对」当成「没有凭据」，下一次保存就会把
真实凭据覆盖掉。
"""
import base64
import hashlib
import json
import os
from pathlib import Path

from . import at_rest
from .secrets_store import get_secret_key


class SecretError(ValueError):
    """凭据加解密失败（信息可直接展示，且必须让人知道该修什么）。"""


#: 与 at_rest 相同的前缀；历史明文没有前缀。
PREFIX = at_rest.PREFIX
#: 服务端主密钥注入 sidecar 的环境变量名（值就是主密钥字符串本身）。
ENV_KEY = "AWC_SECRET_KEY"
ACCOUNT_PURPOSE = "account-credentials"
PLUGIN_PURPOSE = "plugin-credentials"
API_KEY_PURPOSE = "api-key"
_MISSING = ("本机主密钥（SECRET_KEY / data/secret.key）丢失或被更换。"
            "请恢复原密钥；加密数据无法在不找回密钥的情况下解开。")


def master_key() -> str:
    """交给 sidecar 的主密钥字符串（进程环境用，不写进配置文件）。"""
    return get_secret_key()


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_text(plaintext: str, purpose: str = ACCOUNT_PURPOSE) -> str:
    """明文 → ``atrest:v1:...``。空串不加密；已是密文的原样返回。"""
    text = "" if plaintext is None else str(plaintext)
    if not text or is_encrypted(text):
        return text
    return at_rest.encrypt(text, purpose)


def decrypt_text(value: str, purpose: str = ACCOUNT_PURPOSE) -> str:
    """``atrest:v1:...`` → 明文；没有前缀的值是历史明文，原样返回。"""
    if not is_encrypted(value):
        return "" if value is None else str(value)
    try:
        return at_rest.decrypt(value, purpose)
    except ValueError as exc:
        raise SecretError(f"凭据无法解密：{exc}。{_MISSING}") from exc


def read_json(path: Path, default=None):
    """读可能是密文的 JSON 文档（插件凭据缓存用）；坏数据回退 default。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return default
    if not raw.strip():
        return default
    try:
        text = decrypt_text(raw, PLUGIN_PURPOSE) if is_encrypted(raw) else raw
        return json.loads(text)
    except (SecretError, ValueError):
        return default


def migrate_json_file(path: Path) -> bool:
    """把历史明文 JSON 文件原地改成密文；返回是否改动。

    只在内容确实是合法 JSON 时改（别把别的格式当成凭据缓存）；已加密或不存在
    时不动。写盘走临时文件 + 替换，中断不会留下半份文件。
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if not raw.strip() or is_encrypted(raw):
        return False
    try:
        json.loads(raw)
    except ValueError:
        return False
    sealed = encrypt_text(raw, PLUGIN_PURPOSE)
    tmp = path.with_name(path.name + f".tmp-{os.urandom(4).hex()}")
    tmp.write_text(sealed, encoding="utf-8")
    os.replace(tmp, path)
    return True


def fingerprint(value: str) -> str:
    """密文的存在性指纹（日志/排障用）：不解密也认得出「是同一份密文」。"""
    return hashlib.sha256(str(value or "").encode()).hexdigest()[:12]


__all__ = [
    "ACCOUNT_PURPOSE", "API_KEY_PURPOSE", "ENV_KEY", "PREFIX",
    "PLUGIN_PURPOSE", "SecretError",
    "decrypt_text", "encrypt_text", "fingerprint", "is_encrypted", "master_key",
    "migrate_json_file", "read_json",
]