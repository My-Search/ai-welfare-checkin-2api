"""账号 / API Key 凭据的落盘加密：建立在 ``core/at_rest.py`` 之上。

不引入第二套密钥：主密钥由 ``core/secrets_store.py`` 统一管理（环境变量
``SECRET_KEY`` 优先，否则 ``data/secret.key``，再否则从旧位置搬迁），
``at_rest`` 按**用途标签**派生数据密钥，不同用途的密文互不可解。

用途划分：

- ``account-credentials``：数据库里所有平台的账号凭证；
- ``api-key``：反代 API Key。

存盘形态是 ``atrest:v1:base64(nonce|密文|tag)``。没有前缀的值一律当作历史
明文原样读出——升级后旧数据仍能读，下一次写入时自动变成密文。

**解不开时必须报错**：把「密钥不对」当成「没有凭据」，下一次保存就会把
真实凭据覆盖掉。
"""
from . import at_rest
from .secrets_store import get_secret_key


class SecretError(ValueError):
    """凭据加解密失败（信息可直接展示，且必须让人知道该修什么）。"""


#: 与 at_rest 相同的前缀；历史明文没有前缀。
PREFIX = at_rest.PREFIX
ACCOUNT_PURPOSE = "account-credentials"
API_KEY_PURPOSE = "api-key"
_MISSING = ("本机主密钥（SECRET_KEY / data/secret.key）丢失或被更换。"
            "请恢复原密钥；加密数据无法在不找回密钥的情况下解开。")


def master_key() -> str:
    """启动期落实主密钥（首次启动生成 ``DATA_DIR/secret.key``）。"""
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


__all__ = [
    "ACCOUNT_PURPOSE", "API_KEY_PURPOSE", "PREFIX", "SecretError",
    "decrypt_text", "encrypt_text", "is_encrypted", "master_key",
]