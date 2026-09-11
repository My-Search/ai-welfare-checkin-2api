"""Trae 设备标识（x-device-id）与指纹分配。

**为什么不能共用/派生设备号**

Trae 的签到按 ``x-device-id`` 去重：同一设备号每天只能领一次。历史版本从
本机 Trae 桌面客户端 storage.json 取 Aha 数字号（``iCubeAuthInfo://icube-dc:``），
结果**所有账号共用同一个设备号** —— 第 2 个账号起全部返回
「今日已领取 (当前设备今日已经签到，请明日再来哦～)」。按 uid 确定性派生也有
两个问题：① 一个号签到后，重置设备号会派生回同一个值，等于没重置；
② 同一 uid 在不同部署间固定，容易被识别。

**当前策略（无状态、可重置）**

- 每个账号一个**独立随机**的 15 位数字设备号（Aha 数字号形态，风控友好）。
- 生成后写入凭证 ``deviceId``（签到用）与 ``deviceFingerprint``（额度/反代用），
  跨重启稳定；**不再依赖本机客户端、不再按 uid 派生**。
- 需要"换设备"时重置：重新随机生成一份设备号，等效于换了一台机器，
  次日去重与当日风控都以新设备号计算。

凭证存储格式（写入 accounts.credentials）::

    "deviceId": "512903746182934",          # 签到 x-device-id（15 位数字）
    "deviceFingerprint": {
        "device_id": "512903746182934",     # 与 deviceId 保持一致
        "market_user_id": "<uuid4>",
        "session_id": "<64 hex>",
        "machine_id": "<32 hex>"
    }
"""
import secrets
import uuid

DEVICE_FINGERPRINT_KEY = "deviceFingerprint"

# 设备号代次：gen>=2 表示「随机分配 + 可重置」新策略。
# 旧记录（gen<2 或缺失）在首次取用时会被判为需要迁移（见 needs_migration）。
DEVICE_GEN = 2

# Aha 数字号长度：15 位（Trae 桌面客户端实测为 15~16 位纯数字）
DEVICE_ID_DIGITS = 15


def new_device_id() -> str:
    """生成一个 Aha 形态的设备号：15 位数字，首位非 0。

    直接用 ``secrets`` 取真随机，避免 ``random.Random`` 在某些种子下产出
    连续相同字符的病态序列。首位非 0 让长度稳定为 15 位。
    """
    first = str(secrets.randbelow(9) + 1)
    return first + "".join(str(secrets.randbelow(10)) for _ in range(DEVICE_ID_DIGITS - 1))


def _rand_hex(n: int) -> str:
    """随机 n 位 hex 字符串（session_id / machine_id 用）。"""
    return secrets.token_hex((n + 1) // 2)[:n]


def new_device_fingerprint(device_id: str = "") -> dict:
    """生成一份全新的设备指纹（device_id 不传则随机生成）。"""
    did = str(device_id or "").strip() or new_device_id()
    return {
        "device_id": did,
        "market_user_id": str(uuid.uuid4()),
        "session_id": _rand_hex(64),
        # SOLO 对话头 X-Machine-Id 需要 32 hex
        "machine_id": _rand_hex(32),
        "gen": DEVICE_GEN,
    }


def derive_device(uid: str = "") -> dict:
    """生成一套**随机**设备三元组（兼容旧调用签名）。

    注意：``uid`` 只用于兜底缺省、**不参与派生** —— 同名方法与 uidx 无关，
    保证「重置设备号」不会算出与上次相同的值。
    """
    return new_device_fingerprint()


def _fingerprint_complete(fp: dict) -> bool:
    """指纹是否齐全（缺任一字段都要补，否则额度/反代 401）。"""
    return bool(
        isinstance(fp, dict) and fp.get("device_id") and fp.get("session_id")
        and fp.get("market_user_id") and fp.get("machine_id")
        and fp.get("gen", 1) >= DEVICE_GEN
    )


def get_trae_device(cred: dict) -> dict:
    """取（或分配）账号的设备指纹，返回带 device_id 的 dict。

    取值顺序：
      1. 凭证 ``deviceFingerprint`` 已齐全 → 直接复用（跨重启稳定）。
      2. 否则以凭证 ``deviceId`` 为种子补全缺失字段（保持 device_id 不变，
         避免额度/反代与签到用两个不同设备号）。
      3. 都没有 → 随机生成一整套。

    生成结果会写回 ``cred``（调用方负责持久化）。
    """
    existing = cred.get(DEVICE_FINGERPRINT_KEY)
    if isinstance(existing, dict) and _fingerprint_complete(existing):
        # 与 deviceId 对齐：签到与额度必须同号，否则额度接口会 401
        did = str(cred.get("deviceId") or "").strip()
        if did and existing.get("device_id") != did:
            existing = new_device_fingerprint(did)
            cred[DEVICE_FINGERPRINT_KEY] = existing
        return existing

    if isinstance(existing, dict) and existing.get("device_id"):
        # 旧记录：保留已有 device_id，补齐缺失字段
        filled = new_device_fingerprint(existing.get("device_id"))
        for k in ("market_user_id", "session_id", "machine_id"):
            if existing.get(k):
                filled[k] = existing[k]
        cred[DEVICE_FINGERPRINT_KEY] = filled
        cred["deviceId"] = filled["device_id"]
        return filled

    dev = new_device_fingerprint(cred.get("deviceId") or "")
    cred[DEVICE_FINGERPRINT_KEY] = dev
    cred["deviceId"] = dev["device_id"]
    return dev


def reset_trae_device(cred: dict) -> dict:
    """强制重新随机分配设备号（等效换一台设备），返回新指纹。

    会同时刷新 ``deviceId`` 与 ``deviceFingerprint`` 并写回 ``cred``，
    调用方负责持久化到数据库。
    """
    dev = new_device_fingerprint()
    cred[DEVICE_FINGERPRINT_KEY] = dev
    cred["deviceId"] = dev["device_id"]
    return dev


def device_id_of(account_or_cred: dict) -> str:
    """从账号行或凭证 dict 中取设备号（供前端展示用）。"""
    if not isinstance(account_or_cred, dict):
        return ""
    cred = account_or_cred
    # 若传入的是账号行（含 credentials 字符串），先解析
    raw_creds = account_or_cred.get("credentials")
    if isinstance(raw_creds, str):
        import json
        try:
            cred = json.loads(raw_creds)
        except (ValueError, TypeError):
            cred = {}
    if not isinstance(cred, dict):
        return ""
    did = str(cred.get("deviceId") or "").strip()
    if did:
        return did
    fp = cred.get(DEVICE_FINGERPRINT_KEY)
    if isinstance(fp, dict):
        return str(fp.get("device_id") or "").strip()
    return ""


def mask_device_id(device_id: str) -> str:
    """设备号脱敏展示：保留前 4 后 4（与 TraeWorkAssistant 一致）。"""
    s = str(device_id or "")
    if len(s) <= 8:
        return s
    return f"{s[:4]}…{s[-4:]}"
