"""Qoder 稳定设备指纹派生。

移植自 qoder2api（https://github.com/Zhengyuuuui/qoder2api，
本地副本 ``三方项目参考/qoder2api/``）的 ``internal/cosy/fingerprint.go``（与 hub
``qoder_fingerprint.py`` 「无盐种子」下逐字节同构）：

- machineId   : md5("machine:{seed}")        → 32 位十六进制
- machineType : md5("machinetype:{seed}")    → 32 位十六进制截 18 位
- machineToken: sha512("machinetoken:{seed}") → base64url 截 43 位

以账号 UID（缺失时退回凭证）作为种子单向派生固定伪物理设备特征，保证：
- 同一账号长期稳定：出站请求永远来自同一虚拟设备，规避机器码漂移风控；
- 多账号天然隔离：不同账号机器码彼此独立，阻断跨账号关联检测。

可选本机盐（install salt）：混入所有派生种子，使每个部署指纹空间独立。
盐为空时保持 hub 兼容（测试向量成立）；盐一旦生成必须保持不变。
"""
import base64
import hashlib

_install_salt = ""


def set_install_salt(salt: str) -> None:
    """设置本机指纹盐（建议由配置提供；变更即全部账号指纹漂移）。"""
    global _install_salt
    _install_salt = salt or ""


def get_install_salt() -> str:
    return _install_salt


def _salted_seed(seed: str) -> str:
    if not _install_salt:
        return seed
    return f"{seed}|salt:{_install_salt}"


def fingerprint_seed(uid: str, credential: str) -> str:
    """选择指纹种子：优先账号 UID；UID 未知时退回凭证令牌。

    保证同一凭证跨次调用派生结果一致、不随进程重启漂移。
    """
    if uid:
        return uid
    return f"cred:{credential}"


def _derive_id(seed: str, salt: str) -> str:
    return hashlib.md5(f"{salt}:{_salted_seed(seed)}".encode("utf-8")).hexdigest()


def _to_uuid_shape(hex32: str) -> str:
    """把 32 位 hex 伪造为带连字符的 UUIDv4 形状（与官方客户端 machineId 同形）。

    版本位固定为 ``4``、变体位固定为 ``a``，形如
    ``a1b2c3d4-e5f6-4a78-a9b0-c1d2e3f4a5b6``。
    """
    h = hex32[:12] + "4" + hex32[13:16] + "a" + hex32[17:]
    return "%s-%s-%s-%s-%s" % (h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])


def derive_machine_id(seed: str) -> str:
    """带连字符的 UUID 形状 machineid（对齐官方客户端硬件 UUID 形态）。"""
    return _to_uuid_shape(_derive_id(seed, "machine"))


def derive_session_id(seed: str) -> str:
    """带连字符的 UUID 形状 session 标识（与 machine_id 同形）。"""
    return _to_uuid_shape(_derive_id(seed, "session"))


def derive_machine_type(seed: str) -> str:
    """18 位去横线的 machinetype（cosy-machinetype 同形）。"""
    return _derive_id(seed, "machinetype").replace("-", "")[:18]


def derive_machine_token(seed: str) -> str:
    """43 位 base64url machinetoken。"""
    digest = hashlib.sha512(
        f"machinetoken:{_salted_seed(seed)}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:43]


def derive_device(uid: str, credential: str = "") -> dict:
    """一次性派生账号的全部设备指纹（uid 缺失时用凭证做种子）。"""
    seed = fingerprint_seed(uid, credential)
    return {
        "machine_id": derive_machine_id(seed),
        "machine_type": derive_machine_type(seed),
        "machine_token": derive_machine_token(seed),
        "session_id": derive_session_id(seed),
    }
