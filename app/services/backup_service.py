"""数据导入/导出服务。

导出格式与 [9router](https://github.com/) 的备份文件兼容：
顶层的 ``providerConnections`` 数组可被 9router 直接识别，
每个连接使用 ``provider`` / ``authType`` / ``accessToken`` / ``refreshToken`` /
``expiresAt`` 等 9router 字段。

同时为了本系统无损往返，额外写入 ``wcCheckin`` 扩展段（分组树、启停状态、
签到结果、cron 设置）。9router 等其它工具会忽略未知字段。

导入时按以下优先级解析：
1. ``wcCheckin`` 原生段（本系统完整还原，含分组树）
2. ``providerConnections`` 数组（9router 备份）
3. 裸凭证对象 / 数组（兼容 auto-checkin-master 的 ``auths/*.json``）
"""
import base64
import json
import time
from datetime import datetime, timezone

from .. import config, db
from ..platforms.base import user_id_from_jwt
from ..platforms.trae.device import new_device_fingerprint
from ..platforms.workbuddy_intl.client import CN_MARKERS as WB_CN_MARKERS
from ..platforms.workbuddy_intl.client import INTL_MARKERS as WB_INTL_MARKERS
from ..core import backup_crypto
from . import providers

# 平台 ↔ 9router provider 名 / 展示名：唯一来源是平台注册表（spec 的
# backup_provider + backup_aliases）。以下保留同名函数供旧调用点使用。
def PLATFORM_TO_PROVIDER(platform: str) -> str:
    from .. import platforms
    return platforms.provider_name(platform)


def PROVIDER_TO_PLATFORM(provider: str) -> str | None:
    from .. import platforms
    return platforms.platform_from_provider(provider)


def PLATFORM_LABEL(platform: str) -> str:
    from .. import platforms
    p = platforms.available(platform)
    return p.label if p else platform


def _supported_platforms() -> tuple[str, ...]:
    """导入/孤儿判定支持的**可用**平台（不论是否安装——卸载不应导致数据被判孤儿）。"""
    from .. import platforms
    return tuple(p.key for p in platforms.available_platforms())


def _backup_hooks(platform: str) -> dict:
    """平台声明的备份钩子（export/import/bare/guess）；未声明返回空 dict。

    挂钩子的平台（Magpie / WASM）凭证是运行时私有结构，
    往返规则由钩子自己决定；未挂钩子的平台继续走本模块的固定分支。
    """
    from .. import platforms
    p = platforms.available(platform)
    if p is None:
        return {}
    return {k: v for k, v in (p.backup_hooks or {}).items() if callable(v)}


def _platform_token_field(platform: str) -> str:
    """平台声明的主凭证字段（spec 优先，自定义提供商固定 apiKey）。"""
    if providers.is_custom(platform):
        return "apiKey"
    from .. import platforms
    p = platforms.available(platform)
    return p.token_field if p is not None else "accessToken"


def _credentials_usable(platform: str, cred: dict) -> bool:
    """导入前的凭证可用性兜底。

    插件运行时（Magpie / WASM）的凭证由平台自身的备份钩子
    校验与归一，没有统一的 token 字段；其余平台必须含 spec 声明的主字段。
    """
    if not isinstance(cred, dict) or not cred:
        return False
    if _backup_hooks(platform):
        return True
    return bool(cred.get(_platform_token_field(platform)))


def _guess_by_hooks(cred: dict, hint: str = "") -> str | None:
    """让平台声明的 ``backup_guess`` 钩子识别裸凭证（去重后逐个尝试）。"""
    from .. import platforms
    seen: set[int] = set()
    for p in platforms.available_platforms():
        hook = _backup_hooks(p.key).get("guess")
        if not hook or id(hook) in seen:
            continue
        seen.add(id(hook))
        try:
            platform = hook(cred, hint)
        except Exception:  # noqa: BLE001 - 单个钩子异常不影响其它平台
            platform = None
        if platform:
            return platform
    return None


EXPORT_VERSION = 1


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _jwt_payload(token: str) -> dict:
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _to_epoch(value) -> float:
    """把 ISO-8601 字符串 / 毫秒或秒级时间戳统一为秒级 float。"""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e12 else v
    s = str(value).strip()
    if not s:
        return 0.0
    try:
        return _to_epoch(float(s))
    except ValueError:
        pass
    text = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(ts) -> str | None:
    ts = _to_epoch(ts)
    if not ts:
        return None
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _platform_of(provider: str) -> str | None:
    if not provider:
        return None
    return PROVIDER_TO_PLATFORM(str(provider).strip().lower())


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def _group_path(group_id: str, groups_by_id: dict) -> list[str]:
    path, seen = [], set()
    cur = group_id
    while cur and not str(cur).startswith("root:") and cur in groups_by_id:
        if cur in seen:  # 防御环
            break
        seen.add(cur)
        path.append(groups_by_id[cur]["name"])
        cur = groups_by_id[cur]["parent_id"]
    return list(reversed(path))


def _connection_from_account(acct: dict, group_path: list[str], index: int) -> dict:
    cred = {}
    try:
        cred = json.loads(acct.get("credentials") or "{}")
    except (TypeError, ValueError):
        cred = {}
    platform = acct["platform"]
    exp = _to_epoch(cred.get("expiresAt"))
    now = time.time()
    uid = str(acct.get("uid") or cred.get("uid") or cred.get("userId") or "")

    conn = {
        "id": acct["id"],
        "provider": PLATFORM_TO_PROVIDER(platform),
        "authType": "oauth",
        "name": acct.get("name") or "",
        "email": None,
        "priority": index,
        "isActive": bool(acct.get("enabled")),
        "createdAt": _iso(acct.get("created_at")) or _iso(now),
        "updatedAt": _iso(now),
        "accessToken": (cred.get("accessToken")
                        or (cred.get("deviceToken", "") if platform == "qoder" else "")),
        "refreshToken": cred.get("refreshToken", ""),        "expiresAt": _iso(exp),
        "expiresIn": max(0, int(exp - now)) if exp else 0,
        "testStatus": "unknown" if not acct.get("last_status") else "active",
        # 本系统扩展字段（9router 会忽略）
        "wcPlatform": platform,
        "wcUid": uid,
        "wcGroupId": acct.get("group_id"),
        "wcGroupPath": group_path,
        "wcLastStatus": acct.get("last_status"),
        "wcLastCredits": acct.get("last_credits"),
        "wcLastCheckinAt": acct.get("last_checkin_at"),
        # 账号级「优先使用该账号」（9router 会忽略）：往返时保留，别在导出/导入间丢标记
        "wcUseFirst": bool(acct.get("use_first")),
    }
    if export_hook := _backup_hooks(platform).get("export"):
        # 插件运行时（Magpie / WASM）：凭证是运行时私有结构，
        # 由平台声明的钩子整份写进 wcCredentials（见 plugin_runtime/backup.py）。
        try:
            export_hook(cred, conn)
        except Exception as e:  # noqa: BLE001 - 导出失败降级为基础字段
            print(f"[backup] 平台 {platform} 导出钩子失败: {e}", flush=True)
    elif platform == "trae":
        conn["userId"] = cred.get("userId") or uid
        conn["deviceId"] = cred.get("deviceId", "")
        conn["screenName"] = cred.get("screenName", "")
        conn["providerSpecificData"] = {"deviceId": cred.get("deviceId", "")}
        # 完整指纹一并导出，保证本系统内往返时设备号不丢（导入时仍会重新随机分配）
        if isinstance(cred.get("deviceFingerprint"), dict):
            conn["wcDeviceFingerprint"] = cred["deviceFingerprint"]
    elif platform == "qoder":
        conn["uid"] = uid
        # device token 走通用 accessToken 槽位（上方已填充）；region 等存 providerSpecificData
        conn["providerSpecificData"] = {
            "region": "cn",
            "name": cred.get("name", ""),
            "email": cred.get("email", ""),
            "userType": cred.get("userType", ""),
        }
    elif platform == "zcode":
        conn["uid"] = uid
        # ZCode 的主凭证是业务 JWT（zcodejwttoken），accessToken 槽位存 OAuth
        # token（续期用）；两者都在 wcCredentials 里完整保留，保证本系统往返无损。
        conn["providerSpecificData"] = {
            "provider": cred.get("provider", "zai"),
            "name": cred.get("name", ""),
            "email": cred.get("email", ""),
            "apiKey": cred.get("apiKey", ""),
        }
        conn["wcCredentials"] = dict(cred)
    elif providers.is_custom(platform):
        # 自定义提供商：无 9router 对应概念，provider 用平台串原样导出；
        # apiKey 走 accessToken 槽位，baseUrl 与完整凭证都进扩展字段往返。
        conn["uid"] = uid
        conn["accessToken"] = cred.get("apiKey") or ""
        conn["providerSpecificData"] = {"baseUrl": cred.get("baseUrl", "")}
        conn["wcCredentials"] = dict(cred)
    elif platform in ("raccoon", "autoclaw", "autoclaw-intl"):
        # 新平台没有 9router 对应字段，凭证完整放进 wcCredentials 往返；
        # accessToken 槽位只填能代表「登录态」的那一个。
        conn["uid"] = uid
        conn["accessToken"] = cred.get("accessToken") or ""
        conn["providerSpecificData"] = {
            "deviceId": cred.get("deviceId", ""),
            "region": cred.get("region", ""),
        }
        conn["wcCredentials"] = dict(cred)
    else:  # workbuddy（国内版 / 国际版）
        conn["uid"] = uid
        conn["providerSpecificData"] = {
            "domain": cred.get("domain") or (
                "www.workbuddy.ai" if platform == "workbuddy-intl"
                else "codebuddy.cn"),
        }
        if platform == "workbuddy-intl":
            # 国际版凭证带「当天是否已完成每日活跃」等本地状态，
            # 走 wcCredentials 完整往返（9router 会忽略该扩展字段）
            conn["wcCredentials"] = dict(cred)
    return conn


def export_backup(user_id: str) -> dict:
    """构造兼容 9router 的备份字典（仅含该用户的账号与分组）。"""
    groups = db.list_groups(user_id)
    groups_by_id = {g["id"]: g for g in groups}
    accounts = db.list_accounts(user_id)

    connections = []
    for i, a in enumerate(accounts, start=1):
        path = _group_path(a.get("group_id"), groups_by_id)
        connections.append(_connection_from_account(a, path, i))

    accounts_plain = []
    for a in accounts:
        accounts_plain.append({
            "id": a["id"],
            "platform": a["platform"],
            "group_id": a["group_id"],
            "name": a["name"],
            "uid": a["uid"],
            "enabled": int(a["enabled"]),
            "proxy_enabled": int(a.get("proxy_enabled", 1)),
            "use_first": int(a.get("use_first") or 0),
            "created_at": a["created_at"],
            "last_checkin_at": a["last_checkin_at"],
            "last_status": a["last_status"],
            "last_credits": a["last_credits"],
            "credentials": json.loads(a.get("credentials") or "{}"),
        })

    row = db.get_user(user_id)
    schedule = (row["checkin_schedule"] if row and row["checkin_schedule"]
                else config.CHECKIN_SCHEDULE)
    raw_off = row["checkin_schedule_offset"] if row else None
    schedule_offset = (raw_off if raw_off not in (None, "")
                       else str(config.CHECKIN_SCHEDULE_OFFSET))

    now_iso = _iso(time.time())
    return {
        "settings": {
            "providerThinking": {},
            "providerStrategies": {},
            "codexAutoPing": {"enabled": False, "connections": {}},
        },
        "providerConnections": connections,
        "providerNodes": [],
        "proxyPools": [],
        "apiKeys": [],
        "combos": [],
        "modelAliases": {},
        "customModels": [],
        "mitmAlias": {},
        "pricing": {},
        # 本系统完整还原所需（其它工具忽略）
        "wcCheckin": {
            "version": EXPORT_VERSION,
            "exportedAt": now_iso,
            "settings": {
                "schedule": schedule,
                "scheduleOffset": schedule_offset,
            },
            "groups": [
                {
                    "id": g["id"],
                    "parent_id": g["parent_id"],
                    "name": g["name"],
                    "platform": g["platform"],
                    "sort_order": g["sort_order"],
                }
                for g in groups
            ],
            "accounts": accounts_plain,
            # 自定义提供商（其它工具忽略）：导入时按原 id 还原，
            # 账号的 platform=custom:<id> 才能重新挂上树
            "customProviders": providers.list_providers(user_id),
        },
    }


def export_backup_encrypted(user_id: str, password: str) -> dict:
    """构造备份并加密为信封字典（``password`` 为空则抛 ``ValueError``）。

    导出必须加密：备份含全部账号 accessToken/refreshToken，明文落盘（下载目录、
    网盘、邮件附件）等同于凭证外泄。
    """
    return backup_crypto.encrypt_backup(export_backup(user_id), password)


def export_filename(encrypted: bool = False) -> str:
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S")
    ext = "wcenc.json" if encrypted else "json"
    return f"checkin-backup-{stamp}.{ext}"


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------
class _Report:
    def __init__(self):
        self.imported = 0
        self.groups_created = 0
        self.skipped: list[dict] = []
        self.settings_applied = False

    def skip(self, name: str, provider: str, reason: str) -> None:
        self.skipped.append({
            "name": name or "(未命名)",
            "provider": provider or "(未知)",
            "reason": reason,
        })

    def as_dict(self) -> dict:
        return {
            "imported": self.imported,
            "groups_created": self.groups_created,
            "skipped": self.skipped,
            "settings_applied": self.settings_applied,
        }


def _existing_uids(user_id: str) -> set[tuple[str, str]]:
    out = set()
    for a in db.list_accounts(user_id):
        if a.get("uid"):
            out.add((a["platform"], str(a["uid"])))
    return out


class _Importer:
    """单次导入会话：维护分组索引、去重集合与统计（只操作该用户的数据）。"""

    def __init__(self, user_id: str, mode: str):
        self.user_id = user_id
        self.mode = mode
        self.report = _Report()
        self.groups = db.list_groups(user_id)
        self.group_index: dict[tuple, str] = {
            (g["parent_id"], g["name"]): g["id"] for g in self.groups
        }
        self.existing = _existing_uids(user_id)
        self._wiped = False

    # --- 分组 ---------------------------------------------------------------
    def ensure_path(self, platform: str, path) -> str:
        parent = f"root:{platform}"
        for raw in path or []:
            name = str(raw).strip()
            if not name:
                continue
            key = (parent, name)
            gid = self.group_index.get(key)
            if not gid:
                gid = db.create_group(self.user_id, name, parent,
                                      platform=platform)["id"]
                self.group_index[key] = gid
                self.report.groups_created += 1
            parent = gid
        return parent

    def prepare(self) -> None:
        if self.mode == "replace" and not self._wiped:
            db.wipe_accounts_and_groups(self.user_id)
            self.groups = []
            self.group_index = {}
            self.existing = set()
            self._wiped = True

    # --- 账号 ---------------------------------------------------------------
    def add_account(self, platform: str, name: str, uid: str, credentials: dict,
                    group_id: str | None, enabled: bool = True,
                    created_at: float | None = None,
                    source_name: str = "", provider: str = "",
                    proxy_enabled: bool = True,
                    use_first: bool = False) -> bool:
        if uid and (platform, str(uid)) in self.existing:
            self.report.skip(source_name or name, provider, "账号已存在（UID 重复）")
            return False
        if not _credentials_usable(platform, credentials):
            token_field = _platform_token_field(platform)
            self.report.skip(source_name or name, provider,
                             f"缺少 {token_field}，无法签到")
            return False
        # Trae 设备号必须每账号独立：导入的凭证可能没有 deviceId，
        # 或带着导出方的设备号（多账号共用同一号 → 签到被判「当前设备今日已签到」）。
        # 这里统一重新随机分配，保证导入后每个账号一台「设备」。
        if platform == "trae":
            _assign_fresh_device(credentials)
        label = (name or "").strip() or (
            f"{providers.label_of(self.user_id, platform)}-{uid or '未命名'}")
        aid = db.create_account(
            self.user_id, platform, label, uid or "", credentials, group_id,
            created_at=created_at, enabled=1 if enabled else 0,
        )
        # 两个开关都只在非默认时落库，减少一次无谓 UPDATE
        switches = {}
        if not proxy_enabled:
            switches["proxy_enabled"] = 0
        if use_first:
            switches["use_first"] = 1
        if switches:
            db.update_account(aid, self.user_id, **switches)
        if uid:
            self.existing.add((platform, str(uid)))
        self.report.imported += 1
        return True


def _normalize_transfer(value) -> float:
    return _to_epoch(value)


def _assign_fresh_device(cred: dict) -> str:
    """给 Trae 凭证分配一个全新的独立随机设备号（导入时调用）。

    会就地写入 ``deviceId`` 与 ``deviceFingerprint``，返回新设备号。
    """
    dev = new_device_fingerprint()
    cred["deviceId"] = dev["device_id"]
    cred["deviceFingerprint"] = dev
    return dev["device_id"]


def _cred_from_connection(platform: str, conn: dict) -> tuple[dict, str]:
    """从 9router 连接条目构造本系统凭证，返回 (credentials, uid)。"""
    access = conn.get("accessToken") or conn.get("access_token") or ""
    refresh = conn.get("refreshToken") or conn.get("refresh_token") or ""
    exp = _normalize_transfer(conn.get("expiresAt") or conn.get("expires_at"))

    if import_hook := _backup_hooks(platform).get("import"):
        # 插件运行时的凭证无法从 9router 裸字段重建：钩子只认 wcCredentials，
        # 缺它时返回空凭证，让 add_account 如实报缺失，绝不伪造可用凭证。
        try:
            return import_hook(conn, access, refresh, exp)
        except Exception as e:  # noqa: BLE001 - 单条失败不影响其余
            print(f"[backup] 平台 {platform} 导入钩子失败: {e}", flush=True)
            return {}, ""

    if platform == "workbuddy-intl":
        # 本系统导出的包带完整凭证（wcCredentials）；裸包只有 accessToken，
        # 按国际版默认 domain 补齐即可（刷新/额度都用得上）。
        wc_cred = conn.get("wcCredentials")
        if isinstance(wc_cred, dict) and wc_cred.get("accessToken"):
            cred = dict(wc_cred)
            uid = str(conn.get("wcUid") or cred.get("uid") or "")
            cred["uid"] = uid
            cred["domain"] = cred.get("domain") or "www.workbuddy.ai"
            cred["realm"] = "intl"
            return cred, uid
        uid = str(conn.get("wcUid") or conn.get("uid") or "")
        if not uid:
            pl = _jwt_payload(access)
            uid = str(pl.get("sub") or pl.get("userId") or "")
        domain = conn.get("domain")
        if not domain and isinstance(conn.get("providerSpecificData"), dict):
            domain = conn["providerSpecificData"].get("domain")
        cred = {
            "uid": uid,
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": exp,
            "domain": domain or "www.workbuddy.ai",
            "realm": "intl",
        }
        return cred, uid

    if platform == "workbuddy":
        uid = str(conn.get("wcUid") or conn.get("uid") or "")
        if not uid:
            pl = _jwt_payload(access)
            uid = str(pl.get("preferred_username") or pl.get("sub") or "")
        cred = {
            "uid": uid,
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": exp,
        }
        domain = conn.get("domain")
        if not domain and isinstance(conn.get("providerSpecificData"), dict):
            domain = conn["providerSpecificData"].get("domain")
        cred["domain"] = domain or "codebuddy.cn"
        return cred, uid

    if providers.is_custom(platform):
        wc_cred = conn.get("wcCredentials")
        if isinstance(wc_cred, dict) and wc_cred.get("apiKey"):
            return dict(wc_cred), str(conn.get("wcUid") or wc_cred.get("uid") or "")
        psd = conn.get("providerSpecificData") or {}
        if not isinstance(psd, dict):
            psd = {}
        # 裸连接条目：apiKey 在 accessToken 槽位，baseUrl 在扩展数据里
        return {"apiKey": access, "baseUrl": psd.get("baseUrl") or ""}, ""

    if platform in ("raccoon", "autoclaw", "autoclaw-intl"):
        wc_cred = conn.get("wcCredentials")
        if isinstance(wc_cred, dict) and wc_cred:
            cred = dict(wc_cred)
            uid = str(conn.get("wcUid") or cred.get("uid") or "")
            cred["uid"] = uid
            return cred, uid
        psd = conn.get("providerSpecificData") or {}
        if not isinstance(psd, dict):
            psd = {}
        uid = str(conn.get("wcUid") or conn.get("uid") or "")
        cred = {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": exp,
            "uid": uid,
        }
        cred["deviceId"] = psd.get("deviceId") or ""
        return cred, uid

    if platform == "qoder":
        uid = str(conn.get("wcUid") or conn.get("uid") or "")
        psd = conn.get("providerSpecificData") or {}
        cred = {
            "uid": uid,
            "name": str(conn.get("name") or conn.get("wcName")
                        or (psd.get("name") if isinstance(psd, dict) else "") or ""),
            "email": str(psd.get("email") or "") if isinstance(psd, dict) else "",
            "userType": str(psd.get("userType") or "personal_standard")
                        if isinstance(psd, dict) else "personal_standard",
            "deviceToken": access,
            "refreshToken": refresh,
            "region": "cn",
        }
        if exp:
            cred["expiresAt"] = exp
        return cred, uid

    if platform == "zcode":
        # 本系统导出的包带完整凭证（wcCredentials）；9router 裸包只有 accessToken，
        # 那种情况下 accessToken 即 OAuth token，缺业务 JWT（导后需重新授权一次）。
        wc_cred = conn.get("wcCredentials")
        if isinstance(wc_cred, dict) and (wc_cred.get("zcodejwttoken") or wc_cred.get("accessToken")):
            cred = dict(wc_cred)
            uid = str(conn.get("wcUid") or cred.get("uid") or "")
            cred["uid"] = uid
            return cred, uid
        psd = conn.get("providerSpecificData") or {}
        uid = str(conn.get("wcUid") or conn.get("uid") or "")
        cred = {
            "provider": str(psd.get("provider") or "zai") if isinstance(psd, dict) else "zai",
            "zcodejwttoken": "",
            "accessToken": access,
            "uid": uid,
            "name": str(conn.get("name") or "") or (
                str(psd.get("name") or "") if isinstance(psd, dict) else ""),
            "email": str(psd.get("email") or "") if isinstance(psd, dict) else "",
            "expiresAt": exp,
        }
        if isinstance(psd, dict) and psd.get("apiKey"):
            cred["apiKey"] = psd["apiKey"]
        return cred, uid

    # trae
    uid = str(conn.get("wcUid") or conn.get("userId") or conn.get("uid") or "")
    if not uid:
        uid = user_id_from_jwt(access)
    device = conn.get("deviceId") or ""
    if not device and isinstance(conn.get("providerSpecificData"), dict):
        device = conn["providerSpecificData"].get("deviceId") or ""
    cred = {
        "userId": uid,
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": exp,
        "deviceId": device,
        "screenName": conn.get("screenName") or "",
    }
    return cred, uid


def _looks_intl(cred: dict, token: str = "") -> bool:
    """凭证是否属于 WorkBuddy 国际版（realm 字段 / domain / JWT iss）。"""
    if str(cred.get("realm") or "").lower() == "intl":
        return True
    domain = str(cred.get("domain") or "")
    if any(m in domain for m in WB_INTL_MARKERS):
        return True
    if any(m in domain for m in WB_CN_MARKERS):
        return False
    iss = str(_jwt_payload(token or cred.get("accessToken") or "").get("iss") or "")
    if any(m in iss for m in WB_INTL_MARKERS):
        return True
    return False


def _guess_platform(cred: dict, hint: str = "") -> str | None:
    """识别裸凭证属于哪个平台（含文件名提示）。"""
    # 插件运行时凭证（Magpie / WASM）带运行时标记，
    # 由平台声明的识别钩子先判，避免被下方固定字段规则误判成原生平台。
    if (hooked := _guess_by_hooks(cred, hint)):
        return hooked
    token = cred.get("accessToken") or ""
    # 文件名提示优先识别小浣熊 / AutoClaw（两家都没有可区分的固定字段）
    low = (hint or "").lower()
    if "raccoon" in low or "xiaohuanxiong" in low or "xhx" in low:
        return "raccoon"
    if "autoclaw" in low or "autoglm" in low:
        return "autoclaw-intl" if ("intl" in low or "海外" in low) else "autoclaw"
    # zcode 凭证固定含 zcodejwttoken（业务 JWT）或 provider=zai/bigmodel
    if "zcodejwttoken" in cred or cred.get("provider") in ("zai", "bigmodel"):
        return "zcode"
    # qoder 凭证固定含 deviceToken / region=cn 字段
    if "deviceToken" in cred or "device_token" in cred:
        return "qoder"
    # trae 凭证固定含 userId/screenName/deviceId 字段（即使值为空）
    if "userId" in cred or "screenName" in cred or "deviceId" in cred:
        return "trae"
    # WorkBuddy 双区域：domain / realm / JWT iss 指向国际版才算国际版，
    # 否则按国内版（历史上所有裸包都是国内版）。
    if _looks_intl(cred, token):
        return "workbuddy-intl"
    # workbuddy 凭证固定含 uid/domain 字段
    if "uid" in cred or "domain" in cred:
        return "workbuddy"
    payload = _jwt_payload(token)
    if isinstance(payload.get("data"), dict):
        return "trae"
    iss = str(payload.get("iss") or "")
    if any(m in iss for m in WB_INTL_MARKERS):
        return "workbuddy-intl"
    if "codebuddy" in iss or "copilot" in iss or payload.get("preferred_username"):
        return "workbuddy"
    if payload:
        return "workbuddy"
    # 最后回退到文件名提示
    low = (hint or "").lower()
    if "qoder" in low:
        return "qoder"
    if "trae" in low:
        return "trae"
    # 国际版文件名提示（workbuddy-ai / codebuddy-ai / intl）要先于国内版判断
    if "intl" in low or "workbuddy-ai" in low or "codebuddy-ai" in low \
            or "workbuddy.ai" in low or "codebuddy.ai" in low:
        return "workbuddy-intl"
    if "workbuddy" in low or "codebuddy" in low:
        return "workbuddy"
    if "zcode" in low or "zai" in low or "bigmodel" in low:
        return "zcode"
    # loomy 的裸凭证只有 session 串（无结构可辨），靠文件名提示兜底
    if "loomy" in low or "xfyun" in low:
        return "loomy"
    # codearts 裸凭证的华为 STS 字段（access_key_id+security_token 同在）
    if "security_token" in cred and "access_key_id" in cred:
        return "codearts"
    if "codearts" in low or "huawei" in low:
        return "codearts"
    return None


def _import_native(wc: dict, imp: _Importer) -> None:
    imp.prepare()
    groups = wc.get("groups") or []
    accounts = wc.get("accounts") or []

    # 自定义提供商先于分组/账号还原（账号 platform=custom:<id> 引用它）。
    # 覆盖模式：先清掉本用户现有提供商（wipe 只清账号与分组，不清 provider）。
    if imp.mode == "replace":
        for row in db.list_custom_providers(imp.user_id):
            db.delete_custom_provider(row["id"], imp.user_id)
    for p in wc.get("customProviders") or []:
        if isinstance(p, dict):
            providers.restore_provider(imp.user_id, p)

    # 覆盖模式下保留原 id；合并模式下重新生成 id 并重映射引用
    if imp.mode == "replace":
        id_map = {g["id"]: g["id"] for g in groups if g.get("id")}
    else:
        id_map = {g["id"]: db.new_id() for g in groups if g.get("id")}

    pending = list(groups)
    inserted: set[str] = set()
    guard = 0
    while pending and guard <= len(groups) + 1:
        guard += 1
        remaining = []
        for g in pending:
            parent = g.get("parent_id")
            if not (parent in (None, "") or str(parent).startswith("root:")
                    or parent in inserted):
                remaining.append(g)
                continue
            new_parent = id_map.get(parent, parent)
            name = (g.get("name") or "未命名").strip() or "未命名"
            # 合并模式下若目标层级已有同名分组则复用，避免 UNIQUE 冲突
            existing = imp.group_index.get((new_parent, name))
            if existing:
                id_map[g["id"]] = existing
                inserted.add(g["id"])
                continue
            new_id = id_map.get(g["id"], db.new_id())
            platform = g.get("platform")
            if (platform not in _supported_platforms()
                    and not providers.is_custom(platform)):
                parent = str(new_parent)
                platform = "trae" if parent.endswith("trae") else "workbuddy"
            db.create_group(
                imp.user_id, name, new_parent, platform=platform,
                gid=new_id, sort_order=int(g.get("sort_order") or 0),
            )
            imp.group_index[(new_parent, name)] = new_id
            inserted.add(g["id"])
            imp.report.groups_created += 1
        pending = remaining

    for a in accounts:
        platform = a.get("platform")
        if platform not in _supported_platforms() and not providers.is_custom(platform):
            imp.report.skip(a.get("name"), platform, "不支持的平台")
            continue
        gid = a.get("group_id")
        if gid in id_map:
            gid = id_map[gid]
        elif gid and not str(gid).startswith("root:"):
            gid = f"root:{platform}"
        cred = a.get("credentials") if isinstance(a.get("credentials"), dict) else {}
        imp.add_account(
            platform, a.get("name") or "", str(a.get("uid") or ""), cred, gid,
            enabled=bool(a.get("enabled", 1)),
            created_at=a.get("created_at"),
            source_name=a.get("name") or "",
            provider=PLATFORM_TO_PROVIDER(platform),
            proxy_enabled=bool(a.get("proxy_enabled", 1)),
            use_first=bool(a.get("use_first") or 0),
        )

    sch = (wc.get("settings") or {}).get("schedule")
    if sch:
        db.set_user_schedule(imp.user_id, schedule=str(sch).strip())
        imp.report.settings_applied = True
    off = (wc.get("settings") or {}).get("scheduleOffset", None)
    if off is not None and str(off).strip() != "":
        try:
            db.set_user_schedule(imp.user_id, offset=str(int(str(off).strip())))
            imp.report.settings_applied = True
        except ValueError:
            pass


def _import_connections(conns: list, imp: _Importer) -> None:
    imp.prepare()
    for conn in conns:
        if not isinstance(conn, dict):
            continue
        provider = conn.get("provider")
        auth = str(conn.get("authType") or "").lower()
        platform = _platform_of(provider)
        if platform is None and providers.is_custom(str(provider or "").strip().lower()):
            # 本系统导出的自定义提供商连接（provider = custom:<id>）
            platform = str(provider).strip().lower()
            if not providers.owns_platform(imp.user_id, platform):
                imp.report.skip(conn.get("name") or "", provider,
                                "自定义提供商不存在（请用 wcCheckin 原生段导入）")
                continue
        name = conn.get("name") or ""
        if platform is None:
            imp.report.skip(
                name, provider,
                "本系统不支持的平台（仅支持 "
                + " / ".join(PLATFORM_LABEL(p) for p in _supported_platforms())
                + "）")
            continue
        if auth and auth != "oauth":
            imp.report.skip(name, provider, f"authType={auth}，非 OAuth 凭证无法签发到签到平台")
            continue
        cred, uid = _cred_from_connection(platform, conn)
        path = conn.get("wcGroupPath") or []
        if not isinstance(path, list):
            path = [path] if path else []
        gid = imp.ensure_path(platform, path)
        imp.add_account(
            platform, name, uid, cred, gid,
            enabled=bool(conn.get("isActive", True)),
            created_at=_to_epoch(conn.get("createdAt")) or None,
            source_name=name, provider=provider,
            use_first=bool(conn.get("wcUseFirst") or 0),
        )


def _import_bare(items: list, imp: _Importer, hint: str = "") -> None:
    imp.prepare()
    for cred in items:
        if not isinstance(cred, dict):
            continue
        if "providerConnections" in cred:
            _import_connections(cred.get("providerConnections") or [], imp)
            continue
        # 形似 9router 连接条目（含 provider/authType）
        if cred.get("provider") and (cred.get("authType") or cred.get("accessToken")):
            _import_connections([cred], imp)
            continue
        platform = cred.get("_platform") or cred.get("platform") \
            or _platform_of(cred.get("provider"))
        if platform not in _supported_platforms():
            platform = _guess_platform(cred, hint)
        if platform not in _supported_platforms():
            imp.report.skip(cred.get("name") or cred.get("uid") or cred.get("userId"),
                            cred.get("provider"),
                            "无法识别平台（请在文件名或内容中注明 workbuddy / "
                            "workbuddy-intl / trae / qoder / zcode）")
            continue
        bare_hook = _backup_hooks(platform).get("bare")
        if bare_hook:
            # 插件运行时（Magpie / WASM）：凭证本身就是完整
            # 结构，原样归一（见 plugin_runtime/backup.py）。
            normalized, uid = bare_hook(cred, hint)
            if not normalized:
                imp.report.skip(cred.get("name") or cred.get("uid") or "",
                                cred.get("provider"), "凭证结构无法识别")
                continue
        elif platform in ("workbuddy", "workbuddy-intl"):
            uid = str(cred.get("uid") or "")
            normalized = {
                "uid": uid,
                "accessToken": cred.get("accessToken", ""),
                "refreshToken": cred.get("refreshToken", ""),
                "expiresAt": _normalize_transfer(cred.get("expiresAt")),
                "domain": cred.get("domain") or (
                    "www.workbuddy.ai" if platform == "workbuddy-intl"
                    else "codebuddy.cn"),
            }
            if platform == "workbuddy-intl":
                normalized["realm"] = "intl"
        elif platform == "loomy":
            # 讯飞 session（无 refreshToken，14 天绝对有效期）
            uid = str(cred.get("uid") or "")
            normalized = {
                "uid": uid,
                "accessToken": cred.get("accessToken") or cred.get("session") or "",
                "expiresAt": _normalize_transfer(cred.get("expiresAt")),
            }
            if cred.get("phoneTail"):
                normalized["phoneTail"] = cred["phoneTail"]
        elif platform == "codearts":
            # 华为云 STS 三元组 + 一次性刷新链材料（缺一不可续期）
            uid = str(cred.get("uid") or cred.get("user_id") or "")
            normalized = {
                "uid": uid,
                "access_key_id": cred.get("access_key_id") or "",
                "secret_access_key": cred.get("secret_access_key") or "",
                "security_token": cred.get("security_token") or "",
                "refreshToken": cred.get("refreshToken") or "",
                "expiresAt": _normalize_transfer(cred.get("expiresAt")),
            }
            for key in ("code_verifier", "dpop_private_jwk", "session_id",
                        "domain_id", "user_id", "user_name", "user_phone"):
                if cred.get(key):
                    normalized[key] = cred[key]
        elif platform in ("raccoon", "autoclaw", "autoclaw-intl"):
            uid = str(cred.get("uid") or "")
            normalized = {
                "accessToken": cred.get("accessToken") or cred.get("token") or "",
                "refreshToken": cred.get("refreshToken") or "",
                "expiresAt": _normalize_transfer(cred.get("expiresAt")),
                "deviceId": cred.get("deviceId") or "",
                "region": cred.get("region") or (
                    "intl" if platform == "autoclaw-intl" else "cn"),
            }
            for key in ("name", "email"):
                if cred.get(key):
                    normalized[key] = cred[key]
        else:
            uid = str(cred.get("userId") or "")
            normalized = {
                "userId": uid,
                "accessToken": cred.get("accessToken", ""),
                "refreshToken": cred.get("refreshToken", ""),
                "expiresAt": _normalize_transfer(cred.get("expiresAt")),
                "deviceId": cred.get("deviceId", ""),
                "screenName": cred.get("screenName", ""),
            }
        imp.add_account(
            platform, cred.get("name") or "", uid, normalized,
            f"root:{platform}",
            enabled=bool(cred.get("enabled", 1)),
            source_name=cred.get("name") or uid,
            provider=PLATFORM_TO_PROVIDER(platform),
            use_first=bool(cred.get("use_first") or 0),
        )


class ImportPasswordRequired(Exception):
    """导入的文件是加密备份，但请求未提供口令。"""


def _parse_files(files: list) -> list:
    """把请求体归一为 ``[(name, payload_or_error), ...]``（不做解密）。"""
    out = []
    for f in files:
        if not isinstance(f, dict):
            continue
        content = f.get("content")
        name = f.get("name") or ""
        if isinstance(content, str):
            try:
                out.append((name, json.loads(content)))
            except ValueError as e:
                out.append((name, {"__error__": f"JSON 解析失败: {e}"}))
        elif isinstance(content, (dict, list)):
            out.append((name, content))
        else:
            out.append((name, {"__error__": "文件内容为空或格式不支持"}))
    return out


def _iter_payloads(files: list, password: str = "") -> list:
    """把请求体归一为待解析的 JSON 对象列表，并解密其中的加密备份。

    - 加密备份：必须提供正确 ``password``；缺失 → ``ImportPasswordRequired``，
      错误 → ``backup_crypto.BackupCryptoError``。二者都是整批失败（同一次导出
      的文件用同一口令，不存在「部分能解」的正常场景），由路由转成提示用户
      补口令/重输的 400，避免先清空（replace）再报错导致数据被删。
    - 明文备份（9router / 裸凭证）：原样返回，不受影响。
    """
    parsed = _parse_files(files)

    encrypted = [(n, p) for n, p in parsed
                 if isinstance(p, dict) and backup_crypto.is_encrypted_backup(p)]
    if not encrypted:
        return parsed
    if not password:
        raise ImportPasswordRequired(
            f"「{encrypted[0][0] or '备份文件'}」是加密备份，请输入导出时设置的口令")

    out = []
    for name, payload in parsed:
        if isinstance(payload, dict) and backup_crypto.is_encrypted_backup(payload):
            decrypted = backup_crypto.decrypt_backup(payload, password)
            out.append((name, decrypted))
        else:
            out.append((name, payload))
    return out


def import_payloads(files: list, mode: str = "merge",
                    user_id: str = "", password: str = "") -> dict:
    """导入一批文件内容（写入该用户名下）。

    ``files``: ``[{"name": str, "content": dict|list|str}, ...]``
    ``mode``: ``merge``（追加）或 ``replace``（先清空**该用户**全部账号与分组）
    ``password``: 加密备份的解密口令（明文备份忽略此参数）

    加密备份的解密在 ``_Importer`` 创建**之前**完成，因此口令错误 / 缺失时
    不会执行 replace 清空，用户数据保持原样。
    """
    if not user_id:
        raise ValueError("缺少用户上下文")
    if mode not in ("merge", "replace"):
        mode = "merge"
    # 先解密（可能抛 ImportPasswordRequired / BackupCryptoError），再动数据
    payloads = _iter_payloads(files, password)
    # replace 的清空是用户显式选择的整体替换 → 删除意图标记为 restore，
    # 同步据此把替换结果传播到远端（智能同步按意图自动放行，无需人工确认）
    with db.deletion_origin("restore"):
        imp = _Importer(user_id, mode)
        errors = []
        low_name = ""

        for name, payload in payloads:
            if isinstance(payload, dict) and "__error__" in payload:
                errors.append({"name": name, "error": payload["__error__"]})
                continue
            low_name = (name or "").lower()
            try:
                if isinstance(payload, dict) and isinstance(payload.get("wcCheckin"), dict):
                    _import_native(payload["wcCheckin"], imp)
                elif isinstance(payload, dict) and "providerConnections" in payload:
                    _import_connections(payload.get("providerConnections") or [], imp)
                    wc = payload.get("wcCheckin")
                    if isinstance(wc, dict) and wc.get("settings", {}).get("schedule"):
                        db.set_user_schedule(
                            user_id, schedule=str(wc["settings"]["schedule"]).strip())
                        imp.report.settings_applied = True
                    off = (wc or {}).get("settings", {}).get("scheduleOffset") \
                        if isinstance(wc, dict) else None
                    if off is not None and str(off).strip() != "":
                        try:
                            db.set_user_schedule(user_id, offset=str(int(str(off).strip())))
                            imp.report.settings_applied = True
                        except ValueError:
                            pass
                elif isinstance(payload, list):
                    _import_bare(payload, imp, hint=low_name)
                elif isinstance(payload, dict):
                    # 单条裸凭证；若字段形似 9router 连接也按连接处理
                    if payload.get("provider") or (payload.get("authType") and
                                                   payload.get("accessToken")):
                        _import_connections([payload], imp)
                    else:
                        _import_bare([payload], imp, hint=low_name)
                else:
                    errors.append({"name": name, "error": "无法识别的文件格式"})
            except Exception as e:  # 单文件失败不影响其余文件
                errors.append({"name": name, "error": f"导入失败: {e}"})

    result = imp.report.as_dict()
    result["errors"] = errors

    # 导入后立刻在后台补齐新账号的额度快照：
    # 导入账号一律没有 quota_json，若不主动触发，前端要等自动刷新的防抖窗口过去
    # 才可能看到额度，表现为"要刷新好几次才显示完整"。
    if result.get("imported"):
        try:
            from . import quota_service
            quota_service.refresh_all_async(_missing_account_ids(user_id), user_id)
        except Exception as e:  # 刷新失败不影响导入结果本身
            print(f"[backup] 导入后额度刷新触发失败: {e}", flush=True)

    return result


def _missing_account_ids(user_id: str) -> list[str]:
    """该用户「无额度快照」的账号 id（导入后针对性刷新用，含停用账号）。"""
    from . import quota_service
    return [a["id"] for a in db.list_accounts(user_id)
            if not quota_service.has_quota(a)]


# ---------------------------------------------------------------------------
# 孤儿账号（平台已不受支持 → 不在账号管理树里，用户看不见也删不掉）
# ---------------------------------------------------------------------------
def _supported_for(user_id: str) -> tuple:
    """固定平台 + 该用户自定义提供商平台（孤儿判定的动态口径）。"""
    return _supported_platforms() + tuple(providers.user_platform_ids(user_id))


def _orphan_summary(orphans: list, supported=None,
                    user_id: str = "") -> dict:
    if supported is None:
        supported = _supported_platforms()
    """把孤儿账号聚合成「按平台分组」的预览结构（供前端确认弹窗展示）。"""
    by_platform: dict[str, list] = {}
    for a in orphans:
        by_platform.setdefault(a.get("platform") or "(空)", []).append(a)
    return {
        "count": len(orphans),
        "platforms": [
            {
                "platform": pf,
                "label": pf,  # 不受支持的平台没有正式展示名，直接用原始标识
                "count": len(items),
                "names": [it.get("name") or it.get("uid") or "(未命名)" for it in items],
            }
            for pf, items in sorted(by_platform.items())
        ],
        "supported": list(supported),
        "supported_labels": [providers.label_of(user_id, p) if providers.is_custom(p)
                             else PLATFORM_LABEL(p) for p in supported],
    }


def list_orphans(user_id: str) -> dict:
    """预览该用户名下的孤儿账号（不修改数据）。"""
    if not user_id:
        raise ValueError("缺少用户上下文")
    return _orphan_summary(db.list_orphan_accounts(user_id, _supported_for(user_id)),
                           _supported_for(user_id), user_id)


def cleanup_orphans(user_id: str) -> dict:
    """删除该用户名下全部孤儿账号（凭证与签到记录一并清除），返回清理结果。"""
    if not user_id:
        raise ValueError("缺少用户上下文")
    removed = db.delete_orphan_accounts(user_id, _supported_for(user_id))
    result = _orphan_summary(removed, _supported_for(user_id), user_id)
    result["removed"] = len(removed)
    return result
