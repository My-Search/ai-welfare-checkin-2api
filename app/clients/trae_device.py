"""Trae 设备指纹派生。

移植自 TraeWorkAssistant（src-python/auto_checkin.py）的确定性设备派生逻辑。
用于额度查询与反代请求：api.trae.cn 的 pay/ug 接口对 2026-09 后新签发的
Cloud-IDE-JWT 会校验设备指纹，仅带 Authorization 会返回 401，因此必须携带
一整套稳定的客户端指纹头（x-device-id / x-market-user-id / vscode-sessionid）。

要点：
- 用 SHA-256 级联派生，**不要**用 ``random.Random(seed)``：某些 seed 会产出
  连续相同字符的病态序列（device_proxy.py 有踩坑注释）。
- 同一 uid 必须稳定不变，否则指纹变化会被风控判定为异常设备。
- 仅用于额度/反代；签到仍使用绑定设备号（见 trae.py resolve_aha_device_id），
  避免破坏已工作的签到流程。

凭证存储格式（写入 accounts.credentials）::

    "deviceFingerprint": {
        "device_id": "123456789012345",       # 15 位数字
        "market_user_id": "<uuid4>",
        "session_id": "<64 hex>"
    }
"""
import hashlib
import uuid

DEVICE_FINGERPRINT_KEY = "deviceFingerprint"

# 与 TraeWorkAssistant 对齐的派生代次（gen>=2 时重新派生；此处始终按新算法）
DEVICE_GEN = 2


def seeded_stream(seed: str, salt: str, nbytes: int) -> bytes:
    """SHA-256 级联派生确定性字节流（seed/salt -> nbytes）。"""
    data = f"{salt}:{seed}".encode("utf-8")
    out = b""
    i = 0
    while len(out) < nbytes:
        out += hashlib.sha256(data + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:nbytes]


def _rand_digits(n: int, seed: str) -> str:
    bs = seeded_stream(seed, "devid", n + 1)
    return "".join(str(b % 10) for b in bs[:n])


def _rand_hex(n: int, seed: str) -> str:
    need = (n + 1) // 2
    bs = seeded_stream(seed, "sess", need)
    return "".join(f"{b:02x}" for b in bs)[:n]


def _rand_market_uuid(seed: str) -> str:
    """确定性派生标准 UUID v4（符合 market_user_id 格式要求）。"""
    bs = bytearray(seeded_stream(seed, "market", 16))
    bs[6] = (bs[6] & 0x0F) | 0x40
    bs[8] = (bs[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(bs)))


def derive_device(uid: str) -> dict:
    """按 uid 确定性派生设备三元组。"""
    uid = str(uid or "").strip() or "trae"
    return {
        "device_id": _rand_digits(15, uid),
        "market_user_id": _rand_market_uuid(uid),
        "session_id": _rand_hex(64, uid),
        # SOLO 对话头 X-Machine-Id 需要 32 hex
        "machine_id": _rand_hex(32, f"{uid}:mach"),
        "gen": DEVICE_GEN,
    }


def get_trae_device(cred: dict) -> dict:
    """取（或派生）账号的稳定设备指纹。

    凭证中已有则复用；否则按 uid 派生并写入 ``cred``（调用方负责持久化）。
    返回带 device_id / market_user_id / session_id 的 dict。
    """
    existing = cred.get(DEVICE_FINGERPRINT_KEY)
    if isinstance(existing, dict) and existing.get("device_id"):
        # 旧记录缺 gen 或为旧代次时补齐缺失字段（保持已有 device_id 不变）
        if existing.get("gen", 1) >= DEVICE_GEN and existing.get("session_id") \
                and existing.get("market_user_id") and existing.get("machine_id"):
            return existing
        filled = derive_device(_uid_of(cred))
        filled["device_id"] = existing.get("device_id") or filled["device_id"]
        filled["market_user_id"] = existing.get("market_user_id") or filled["market_user_id"]
        filled["session_id"] = existing.get("session_id") or filled["session_id"]
        filled["machine_id"] = existing.get("machine_id") or filled["machine_id"]
        cred[DEVICE_FINGERPRINT_KEY] = filled
        return filled

    dev = derive_device(_uid_of(cred))
    cred[DEVICE_FINGERPRINT_KEY] = dev
    return dev


def _uid_of(cred: dict) -> str:
    return str(cred.get("userId") or cred.get("uid") or cred.get("screenName") or "")
