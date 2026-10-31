"""每账号客户端指纹（设备档案）—— 一号一台桌面设备。

ZCode 官方客户端是 Electron 桌面端（darwin-arm64 / win32-x64 为主）。本服务
部署在容器/服务器上，若把 N 个账号都标成同一套云 Linux 内核 + 同一分辨率，
上游会把它们聚成「一台机房机器开了 N 个 ZCode」，是明确的账号集群关联信号。

故每个账号入池时从**成套 SKU 表**里抽样一份设备档案，同账号一经分配即稳定：

- (platform, arch, os_version, screen) 成套绑定，禁止字段笛卡尔积
  （不产出 ``darwin-arm64 + 1366x768`` 这类不存在的电脑）；
- 语言/时区取真实地区对（``zh-CN`` ↔ ``Asia/Shanghai``）；
- ``device_mid`` 每次全新 UUIDv4，跨账号不复用；永不逐请求随机
  （指纹抖动本身就是异常信号）；
- 不含 linux：官方桌面主形态是 Mac / Windows。

档案派生自账号 id（确定性），因此**不需要额外落库**：同一账号重启后仍是
同一台设备。这与 ``trae_device`` 的派生思路一致，也避免了「凭证 JSON 里塞
指纹字段」导致的备份格式污染。
"""
import hashlib
import uuid

# 成套桌面 SKU：(weight, platform, arch, os_version, screen)
# 分辨率只取官方桌面端常见值，并与平台绑定（Mac 逻辑分辨率不配 Windows）。
_SKUS = (
    # Apple silicon MacBook Air/Pro 13–14"（darwin 24 = Sequoia，25 = Tahoe）
    (10, "darwin", "arm64", "24.5.0", "1512x982"),
    (10, "darwin", "arm64", "24.6.0", "1512x982"),
    (8, "darwin", "arm64", "24.5.0", "1728x1117"),
    (8, "darwin", "arm64", "24.6.0", "1728x1117"),
    (8, "darwin", "arm64", "25.5.0", "1512x982"),
    (6, "darwin", "arm64", "25.5.0", "1728x1117"),
    (5, "darwin", "arm64", "23.6.0", "1512x982"),
    (4, "darwin", "arm64", "23.6.0", "1728x1117"),
    (4, "darwin", "arm64", "24.5.0", "2560x1440"),
    (3, "darwin", "arm64", "24.6.0", "2560x1600"),
    (2, "darwin", "arm64", "25.5.0", "2560x1440"),
    (2, "darwin", "arm64", "24.5.0", "3840x2160"),
    # Intel Mac 存量（Ventura/Sonoma；darwin 24+ 不再配 x64）
    (2, "darwin", "x64", "23.6.0", "1920x1080"),
    (2, "darwin", "x64", "22.6.0", "1440x900"),
    # Windows 11 主流 + 少量 Win10
    (8, "win32", "x64", "10.0.22631", "1920x1080"),
    (7, "win32", "x64", "10.0.26100", "1920x1080"),
    (5, "win32", "x64", "10.0.22631", "2560x1440"),
    (4, "win32", "x64", "10.0.26200", "1920x1080"),
    (3, "win32", "x64", "10.0.26100", "2560x1440"),
    (3, "win32", "x64", "10.0.22621", "1920x1080"),
    (2, "win32", "x64", "10.0.22631", "3840x2160"),
    (2, "win32", "x64", "10.0.19045", "1920x1080"),
    (1, "win32", "x64", "10.0.26100", "2560x1600"),
)

# 语言-时区真实地区组合（X-Client-Language ↔ X-Client-Timezone）
_LOCALES = (
    ("zh-CN", "Asia/Shanghai"),
    ("en-US", "America/New_York"),
    ("en-US", "America/Los_Angeles"),
    ("en-GB", "Europe/London"),
    ("de-DE", "Europe/Berlin"),
    ("ja-JP", "Asia/Tokyo"),
    ("ko-KR", "Asia/Seoul"),
    ("en-SG", "Asia/Singapore"),
)

_SKU_POOL = tuple(
    (platform, arch, os_version, screen)
    for weight, platform, arch, os_version, screen in _SKUS
    for _ in range(weight)
)
_SKU_COMBOS = frozenset(_SKU_POOL)


class DeviceProfile:
    """单套客户端设备档案（所有值直接映射上游身份头/事件字段）。"""

    __slots__ = ("platform", "arch", "os_version", "language", "timezone",
                 "screen", "device_mid")

    def __init__(self, platform: str, arch: str, os_version: str, language: str,
                 timezone: str, screen: str, device_mid: str):
        self.platform = platform
        self.arch = arch
        self.os_version = os_version
        self.language = language
        self.timezone = timezone
        self.screen = screen
        self.device_mid = device_mid

    @property
    def platform_full(self) -> str:
        return f"{self.platform}-{self.arch}"

    @property
    def os_category(self) -> str:
        if self.platform in ("darwin", "macos"):
            return "macos"
        if self.platform in ("win32", "windows"):
            return "windows"
        return "linux"

    def as_dict(self) -> dict:
        return {
            "platform": self.platform, "arch": self.arch,
            "os_version": self.os_version, "language": self.language,
            "timezone": self.timezone, "screen": self.screen,
            "device_mid": self.device_mid,
        }


def _digest(seed: str, salt: str) -> int:
    return int.from_bytes(
        hashlib.sha256(f"zcode-device:{salt}:{seed}".encode("utf-8")).digest()[:8],
        "big")


def device_mid_for(seed: str) -> str:
    """确定性派生 device_mid（UUIDv4 形态，同 seed 恒定）。

    用 sha256 前 16 字节构造 UUID，强制 version=4 / variant 位，使它与
    真实客户端生成的 v4 UUID 在形态上无法区分。
    """
    raw = hashlib.sha256(f"zcode-mid:{seed}".encode("utf-8")).digest()[:16]
    b = bytearray(raw)
    b[6] = (b[6] & 0x0F) | 0x40      # version 4
    b[8] = (b[8] & 0x3F) | 0x80      # RFC 4122 variant
    return str(uuid.UUID(bytes=bytes(b)))


def profile_for(seed: str) -> DeviceProfile:
    """按 seed（账号 id / uid）派生稳定的成套桌面设备档案。

    seed 变化（如重新授权换了账号）即换一台设备；同一 seed 恒定不变，
    因此不需要把指纹写进凭证，重启/重装备份后仍是同一台机器。
    """
    if not seed:
        seed = "zcode-default"
    sku = _SKU_POOL[_digest(seed, "sku") % len(_SKU_POOL)]
    language, timezone = _LOCALES[_digest(seed, "locale") % len(_LOCALES)]
    return DeviceProfile(
        platform=sku[0], arch=sku[1], os_version=sku[2],
        language=language, timezone=timezone, screen=sku[3],
        device_mid=device_mid_for(seed),
    )


def is_generated_sku(profile: DeviceProfile) -> bool:
    """档案是否为高可信成套桌面 SKU（不合成的档案为 False，供回归断言）。"""
    return (profile.platform, profile.arch, profile.os_version,
            profile.screen) in _SKU_COMBOS


def sku_combos() -> frozenset:
    return _SKU_COMBOS
