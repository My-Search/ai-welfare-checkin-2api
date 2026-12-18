"""WebDAV 双向同步：把「账号 + 分组 + 自定义提供商」在两套部署间合并。

## 为什么不是「导出整个备份再覆盖导入」

备份导入是**单用户、整份替换**语义（``mode=replace`` 会清空再写），用在
「两台机器互相同步」上会互相删除对方新增的账号。同步需要的是**三方合并**：
以「上次成功同步时的快照」为共同祖先（base），分别算出本地改动与远端改动，
逐条合并后写回两边。

## 同步身份（自然键）

两端各自生成的数据库 id 必然不同，所以不能用 id 对齐：

- 账号：``账号:<platform>|<uid>``；无 uid 时退化为按密钥哈希
  ``账号:<platform>|key:<sha256[:16]>``（自定义提供商账号两端各自添加时 id
  必然不同，按 API Key 才能认出同一个账号），两者皆无才用 ``id:<id>``。
- 分组：``分组:<platform>|<父路径>/<名称>``（用路径而非 id，两端分组树
  结构相同即视为同一分组）。
- 自定义提供商：``提供商:<slug>``（slug 每用户唯一且是路由前缀，天然稳定）。
- 自定义提供商的账号/分组：平台串在本地是 ``custom:<本机提供商 id>``（各端
  随机生成、跨端不同），同步时统一归一化为 ``custom-slug:<slug>`` 再参与键
  计算、opaque 判定与远端记录；写回本地时按 slug 还原为各自的 ``custom:<id>``。

## 冲突与删除

- 内容冲突（两边都改）：按 ``changed_at`` 新者胜；账号凭证特殊处理——取
  ``expiresAt`` 更晚的那份 token，避免用「旧 refreshToken 换来的旧 accessToken」
  覆盖掉对方刚轮换成功的新凭证（refreshToken 轮换是单向的，覆盖即永久失效）。
- 删除用**墓碑**传播（``deleted_at`` 时间戳），因此「A 删除 → 同步 → B 删除」
  不会因为「B 那边还在」而复活。
- 只有「base 里存在 + 远端文件存在 + 远端缺这条」才判为远端删除。远端文件
  首次创建（404）时绝不删任何东西——否则两台机器先后首次同步会互相清空。
- **删除按意图判定（智能同步）**：本机 UI/导入删除时把自然键记入
  ``sync_delete_journal``（``db.deletion_origin`` 区分来源）。据此：
  - 有意图的删除直接传播，**无需人工确认**（旧版「条数阈值 + 设置页确认」
    已移除——它分不清真删与事故，误清库后点一次确认照样传播）；
  - 本地整库为空（重装/误清库）且无意图 → 视为事故，从远端拉回自愈；
  - 远端文件缺记录且**无墓碑**（墓碑本该随文件留存 90 天）→ 视为远端文件
    被回退/覆盖，把本地记录推回远端修复，绝不删本地数据；
  - 本地非空且无意图的缺失（升级过渡/罕见损坏）维持删除传播（与旧版一致），
    但含删除的轮次会先把删除前状态存进 ``sync_state.meta.prev``，可用
    ``restore_snapshot`` 一键撤销整轮删除。

## 安全

同步文件用同步口令 → PBKDF2 → AES-256-GCM 加密（``backup_crypto``），
WebDAV 只见到密文；链路强制 https + 不跟随重定向（见 ``webdav_client``）。
"""
import json
import threading
import time
from datetime import datetime

from .. import db
from .. import platforms as platform_registry
from ..core import at_rest, backup_crypto, sync_keys
from . import providers
from .webdav_client import WebDAVClient, WebDAVError

SYNC_VERSION = 1

# 墓碑保留期（天）：删除标记要留够「另一台机器离线多久回来也不会复活」的窗口。
# 超过这个时间的墓碑在写远端前剔除，避免同步文件无限增长。注意：剔除之后删除
# 信息在该键上就彻底消失了——若对端离线超过 TTL 且仍持有活记录，它会按「远端
# 缺少该无基线条目」把活记录推回，另一端再按「远端新增」复活它。这是为限制文件
# 体积接受的权衡；需要更长离线窗口时应调大 TTL，而不是假设墓碑永远有效。
TOMBSTONE_TTL_DAYS = 90

AT_REST_PURPOSE_PASSWORD = "webdav-password"
AT_REST_PURPOSE_PASSPHRASE = "webdav-passphrase"


class SyncError(Exception):
    """同步失败（可展示给用户的原因）。"""


# ---------------------------------------------------------------------------
# 记录抽象：把本地数据拍平成 {自然键: 记录}
# ---------------------------------------------------------------------------
def _iso(ts) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def _cred(acct: dict) -> dict:
    """账号行的凭证字段（dict 或 JSON 字符串）→ dict（坏数据一律当空）。"""
    return sync_keys.credentials_of(acct.get("credentials"))


def _account_key(acct: dict, slug_by_pid: dict[str, str] | None = None) -> str:
    """账号自然键（规则见 ``core/sync_keys``）。"""
    return sync_keys.account_key(
        acct.get("platform"), acct.get("uid"), _cred(acct),
        fallback_id=acct.get("id"), slug_by_pid=slug_by_pid)


def _group_key(group: dict, groups_by_id: dict,
               slug_by_pid: dict[str, str] | None = None) -> str:
    """分组自然键：平台 + 从根到本分组的名称路径。"""
    return sync_keys.group_key(group, groups_by_id, slug_by_pid=slug_by_pid)


def _provider_key(p: dict) -> str:
    return sync_keys.provider_key(p)


def _expires(cred: dict) -> float:
    try:
        return float(cred.get("expiresAt") or 0)
    except (TypeError, ValueError):
        return 0.0


def _account_record(acct: dict, group_key: str, platform: str | None = None) -> dict:
    cred = _cred(acct)
    return {
        "name": acct.get("name") or "",
        "platform": platform if platform is not None else (acct.get("platform") or ""),
        "uid": acct.get("uid") or "",
        "group": group_key,
        "enabled": int(acct.get("enabled") or 0),
        "proxy_enabled": int(acct.get("proxy_enabled", 1)),
        "use_first": int(acct.get("use_first") or 0),
        "credentials": cred,
        "created_at": acct.get("created_at"),
        # 仅用于「删除 vs 修改」冲突的时间参考。刻意**不用** quota_updated_at /
        # last_checkin_at：它们每次刷新都会变，会让记录永远处于「刚改过」状态。
        "changed_at": float(acct.get("created_at") or 0),
        "deleted_at": None,
    }


def _group_record(group: dict, parent_key: str, platform: str | None = None) -> dict:
    return {
        "name": group.get("name") or "",
        "platform": platform if platform is not None else (group.get("platform") or "group"),
        "parent": parent_key,
        "sort_order": int(group.get("sort_order") or 0),
        "created_at": group.get("created_at"),
        "changed_at": float(group.get("created_at") or 0),
        "deleted_at": None,
    }


def _provider_record(p: dict) -> dict:
    return {
        "name": p.get("name") or "",
        "slug": p.get("slug") or "",
        "baseUrl": p.get("baseUrl") or "",
        "staticModels": p.get("staticModels") or [],
        "created_at": p.get("created_at"),
        "changed_at": float(p.get("created_at") or 0),
        "deleted_at": None,
    }


def collect_local(user_id: str) -> dict:
    """把该用户的本地数据拍平成 ``{键: 记录}``。"""
    providers_ = providers.list_providers(user_id)
    slug_by_pid = {str(p.get("id") or ""): str(p.get("slug") or "")
                   for p in providers_ if p.get("slug")}
    groups = db.list_groups(user_id)
    groups_by_id = {g["id"]: g for g in groups}
    group_keys = {g["id"]: _group_key(g, groups_by_id, slug_by_pid) for g in groups}

    def parent_key(g: dict) -> str:
        parent = g.get("parent_id")
        if not parent or str(parent).startswith("root:"):
            return ""
        return group_keys.get(parent, "")

    out: dict[str, dict] = {}
    for g in groups:
        out[group_keys[g["id"]]] = _group_record(
            g, parent_key(g),
            platform=sync_keys.sync_platform(g.get("platform") or "group", slug_by_pid))
    for a in db.list_accounts(user_id):
        gid = a.get("group_id")
        gk = group_keys.get(gid, "") if gid and not str(gid).startswith("root:") else ""
        out[_account_key(a, slug_by_pid)] = _account_record(
            a, gk, platform=sync_keys.sync_platform(a.get("platform") or "", slug_by_pid))
    for p in providers_:
        out[_provider_key(p)] = _provider_record(p)
    return out


def _digest(record: dict) -> str:
    """记录内容摘要：用于判断「这条自上次同步后变过没有」。"""
    import hashlib
    body = {k: v for k, v in record.items()
            if k not in ("changed_at", "deleted_at")}
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


# ---------------------------------------------------------------------------
# 合并
# ---------------------------------------------------------------------------
def _pick_credentials(local: dict, remote: dict, base: dict | None,
                      platform: str = "") -> dict:
    """凭证冲突：取 expiresAt 更晚的；都没有过期信息时按「谁相对 base 变过」判。

    refreshToken 轮换是单向的：一旦对方用旧 token 换过新 token，旧的那份就
    永久失效。因此绝不能按「谁 changed_at 大」简单覆盖——两台机器几乎同时
    刷新时，时间戳接近而只有一份 token 是活的，这里必须按过期时间选。
    """
    if not local:
        return remote or {}
    if not remote:
        return local
    le, re_ = _expires(local), _expires(remote)
    if le != re_:
        return local if le > re_ else remote
    base_cred = (base or {}).get("credentials") or {}
    if base_cred:
        l_same = platform_registry.credential_fingerprint(
            platform, local) == platform_registry.credential_fingerprint(
                platform, base_cred)
        r_same = platform_registry.credential_fingerprint(
            platform, remote) == platform_registry.credential_fingerprint(
                platform, base_cred)
        if l_same and not r_same:
            return remote
        if r_same and not l_same:
            return local
    return local


# 参与「字段级三方合并」的账号字段（credentials 单独处理，见 _pick_credentials）
_ACCOUNT_SCALARS = ("name", "enabled", "proxy_enabled", "use_first", "group")


def _merge_fields(local: dict, remote: dict, base: dict | None,
                  fields) -> dict:
    """字段级三方合并：以 base 为祖先，逐字段判断谁改过。

    - 只有一方改过 → 取改过的一方（**两端不相干的改动都能保住**，
      比「整条记录新者胜」少丢数据）；
    - 两方都改且不同 → 本地优先（确定性，且下一轮 base 收敛后不再抖动）。
    """
    out = dict(local)
    for f in fields:
        lv, rv = local.get(f), remote.get(f)
        if lv == rv:
            continue
        if base is not None:
            bv = base.get(f)
            l_changed, r_changed = lv != bv, rv != bv
            if l_changed and not r_changed:
                continue                    # 本地改过：保留本地
            if r_changed and not l_changed:
                out[f] = rv                 # 只有远端改过：取远端
                continue
        # 双方都改（或没有 base 可比）：本地优先
    return out


def _merge_account(local: dict, remote: dict, base: dict | None) -> dict:
    """合并同一条账号记录（两端都非 None 且都不带墓碑）。"""
    merged = _merge_fields(local, remote, base, _ACCOUNT_SCALARS)
    merged["credentials"] = _pick_credentials(
        local.get("credentials") or {}, remote.get("credentials") or {}, base,
        platform=str(local.get("platform") or remote.get("platform") or ""))
    # 分组归属：本地为空时用远端（一端刚导入可能还没归位）
    merged["group"] = merged.get("group") or remote.get("group") or ""
    merged["changed_at"] = max(float(local.get("changed_at") or 0),
                               float(remote.get("changed_at") or 0))
    merged["deleted_at"] = None
    return merged


def _merge_generic(local: dict, remote: dict, base: dict | None) -> dict:
    fields = {k for k in set(local) | set(remote)
              if k not in ("changed_at", "deleted_at", "created_at")}
    merged = _merge_fields(local, remote, base, fields)
    merged["changed_at"] = max(float(local.get("changed_at") or 0),
                               float(remote.get("changed_at") or 0))
    merged["deleted_at"] = None
    return merged


def _tombstone(record: dict) -> dict:
    """把一条记录变成墓碑（保留自然键相关字段，只留删除时间）。"""
    out = {"deleted_at": time.time(),
           "changed_at": float(record.get("changed_at") or 0),
           "platform": record.get("platform") or "",
           "name": record.get("name") or ""}
    if "slug" in record:
        out["slug"] = record.get("slug")
    return out


def merge_states(local: dict, remote: dict, base: dict, *,
                 journal: set[str] | None = None,
                 opaque: set[str] | None = None) -> tuple[dict, dict]:
    """三方合并，返回 ``(合并结果, 统计)``。

    统计口径（``*_local`` = 改动落到本地库；``*_remote`` = 改动推给远端文件）：

    - 只本地有：base 里没有 → ``added_local``（本地新增，推远端）；base 里有 →
      **本地删除**（打墓碑推远端，记 ``deleted_remote``），除非远端同时改过
      （改 vs 删冲突 → 保留活记录，记 ``updated_local``）。
    - 只远端有：base 里没有 → ``added_remote``（拉回本地）；base 里有 →
      **远端删除**（本地也打墓碑，记 ``deleted_local``），除非本地同时改过。
    - 两边都有：一边是墓碑 → 删除胜出时墓碑推给活着的一侧；改过则活记录胜出。
    - 都是活记录 → 三方字段合并（两端不相干的改动都保住）。

    删除的意图判定（``journal`` = 本机删除意图日志的自然键集合；``None`` 表示
    无意图数据可用的兼容模式，维持旧判定——纯函数调用/旧用例不受影响）：

    - 「本地缺 + 远端活着未改」：键在 journal → 本机删除过，传播墓碑；
      journal 已知且键不在、且**本地整库为空** → 重装/误清库，从远端拉回
      自愈（``restored_local``），绝不把清库当成删除传播出去；
      其余（本地非空、无意图证据）→ 维持删除传播（旧语义，快照兜底）。
    - 「远端缺 + 本地活着未改」：合法的远端删除一定以墓碑形式留在远端文件里
      （那走墓碑分支）；这里连 key 都没有 → 远端文件被回退/覆盖，把本地记录
      推回远端修复（``healed_remote``），绝不删本地数据。

    ``opaque``（本机没装插件的平台的记录键）：不参与合并，远端/本地/快照里
    哪份存在就原样保留，绝不判删除——否则两台机器插件安装不同步会互相清号。

    对每条自然键：只本地有 / 只远端有 / 两边都有 / 都没有（剔除）。
    """
    stats = {"added_local": 0, "added_remote": 0, "updated_local": 0,
             "updated_remote": 0, "deleted_local": 0, "deleted_remote": 0,
             "restored_local": 0, "healed_remote": 0, "unchanged": 0,
             "opaque": 0}
    merged: dict[str, dict] = {}
    keys = set(local) | set(remote) | set(base)
    opaque = opaque or set()
    for key in keys:
        l = local.get(key)
        r = remote.get(key)
        b = base.get(key)
        l_del = bool(l and l.get("deleted_at"))
        r_del = bool(r and r.get("deleted_at"))

        if key in opaque:
            # 本机没有该平台（插件未安装/未启用）：不参与合并，原样保留远端记录；
            # 远端也没有则保留本地，绝不把本机不认识的记录判成删除。
            keep = r if r is not None else (l if l is not None else b)
            if keep is not None:
                merged[key] = keep
                stats["opaque"] += 1
            continue

        if l is None and r is None:
            continue
        if l is None:                       # 只有远端有
            if b is not None and not r_del:
                # base 有、本地没有、远端还活着 → 本地删除过（或本地意外丢失）
                if _digest(r) != _digest(b):
                    merged[key] = r         # 改 vs 删：保留活记录，拉回本地
                    stats["updated_local"] += 1
                    continue
                if journal is not None and key not in journal and not local:
                    # 本地整库为空（重装/误清库）且无删除意图 → 从远端自愈拉回
                    merged[key] = r
                    stats["restored_local"] += 1
                    continue
                merged[key] = _tombstone(r)
                stats["deleted_remote"] += 1
                continue
            merged[key] = r
            if not r_del:
                stats["added_remote"] += 1
            continue
        if r is None:                       # 只有本地有
            if b is not None and not l_del:
                if _digest(l) != _digest(b):
                    merged[key] = l         # 改 vs 删：保留活记录，推给远端
                    stats["updated_remote"] += 1
                    continue
                # 远端缺且无墓碑 → 文件回退/被覆盖（合法删除会留墓碑）：
                # 把本地记录推回远端修复，绝不删本地
                merged[key] = l
                stats["healed_remote"] += 1
                continue
            merged[key] = l
            if not l_del:
                stats["added_local"] += 1
            continue

        if l_del and r_del:
            merged[key] = dict(l if float(l.get("deleted_at") or 0)
                               >= float(r.get("deleted_at") or 0) else r)
            continue
        if l_del or r_del:
            alive, tomb = (r, l) if l_del else (l, r)
            # 「删除 vs 修改」冲突：以 base 为祖先判断活着的一方是否改过。
            # 改过 → 保留活记录（删数据不可逆，宁可复活也不要静默丢掉用户
            # 刚做的修改）；没改过 → 删除胜出，墓碑推给活着的一侧。
            if b is not None and _digest(alive) != _digest(b):
                merged[key] = dict(alive, deleted_at=None)
                stats["updated_local" if l_del else "updated_remote"] += 1
            else:
                merged[key] = dict(tomb)
                stats["deleted_remote" if l_del else "deleted_local"] += 1
            continue

        if b is not None:
            l_changed = _digest(l) != _digest(b)
            r_changed = _digest(r) != _digest(b)
            if not l_changed and not r_changed:
                merged[key] = l
                stats["unchanged"] += 1
                continue
            if l_changed and not r_changed:
                merged[key] = l
                stats["updated_remote"] += 1
                continue
            if r_changed and not l_changed:
                merged[key] = r
                stats["updated_local"] += 1
                continue
        if key.startswith("账号:"):
            merged[key] = _merge_account(l, r, b)
        else:
            merged[key] = _merge_generic(l, r, b)
        stats["updated_local"] += 1
        stats["updated_remote"] += 1
    return merged, stats


# ---------------------------------------------------------------------------
# 应用合并结果到本地
# ---------------------------------------------------------------------------
def _split_key(key: str) -> tuple[str, str]:
    """``账号:platform|uid`` → ("账号", "platform|uid")。"""
    kind, _, rest = key.partition(":")
    return kind, rest


def apply_to_local(user_id: str, merged: dict, local: dict) -> dict:
    """把合并结果写回本地（只动真正有差异的部分），返回改动计数。"""
    applied = {"accounts_created": 0, "accounts_updated": 0,
               "accounts_deleted": 0, "groups_created": 0, "groups_updated": 0,
               "groups_deleted": 0, "providers_created": 0,
               "providers_updated": 0, "providers_deleted": 0}

    # --- 提供商先落（账号 platform=custom:<id> 依赖它） -------------------
    pid_by_slug: dict[str, str] = {}
    for p in providers.list_providers(user_id):
        pid_by_slug[str(p.get("slug") or "")] = str(p.get("id") or "")
    for key, rec in merged.items():
        kind, rest = _split_key(key)
        if kind != "提供商":
            continue
        slug = rest
        existing_pid = pid_by_slug.get(slug)
        if rec.get("deleted_at"):
            if existing_pid:
                db.delete_custom_provider(existing_pid, user_id)
                applied["providers_deleted"] += 1
            continue
        data = {
            "id": existing_pid or "",
            "name": rec.get("name") or "",
            "slug": slug,
            "baseUrl": rec.get("baseUrl") or "",
            "staticModels": rec.get("staticModels") or [],
            "created_at": rec.get("created_at"),
        }
        if not data["baseUrl"]:
            continue
        before = local.get(key)
        if existing_pid:
            pid = providers.restore_provider(user_id, data)
        else:
            # restore_provider 要求带原 id（备份还原语义）；同步新增时两端 id
            # 本来就不一致，这里按自然键新建，slug 冲突由 create 内部让位。
            row = db.create_custom_provider(
                user_id, (data["name"] or slug)[:64], data["baseUrl"], slug,
                json.dumps(data["staticModels"], ensure_ascii=False),
                created_at=data.get("created_at") or None)
            pid = row["id"] if row else None
        if not pid:
            continue
        pid_by_slug[slug] = pid
        if existing_pid:
            if before is None or _digest(before) != _digest(rec):
                applied["providers_updated"] += 1
        else:
            applied["providers_created"] += 1

    # --- 分组（按路径深度升序，保证父级先建） -----------------------------
    # 提供商已落库：按 slug 建出「同步平台串 → 本机平台串」映射，供账号/分组还原
    # 各自的 custom:<本机 id>（两端 id 必然不同，slug 才是跨端稳定标识）。
    local_providers = providers.list_providers(user_id)
    slug_by_pid = {str(p.get("id") or ""): str(p.get("slug") or "")
                   for p in local_providers if p.get("slug")}
    platform_by_slug = {
        slug: f"custom:{pid}" for pid, slug in slug_by_pid.items()}

    def local_platform_of(platform: str) -> str:
        if sync_keys.is_sync_custom(platform):
            slug = platform[len(sync_keys.CUSTOM_SYNC_PREFIX):]
            return platform_by_slug.get(slug, "")
        return platform

    groups = db.list_groups(user_id)
    groups_by_id = {g["id"]: g for g in groups}
    key_by_gid = {g["id"]: _group_key(g, groups_by_id, slug_by_pid) for g in groups}
    gid_by_key = {k: gid for gid, k in key_by_gid.items()}

    def ensure_group_path(platform: str, path: str,
                          sort_order: int = 0) -> str | None:
        """按 ``a/b/c`` 建/复用分组，返回最深层分组 id；平台不可用返回 None。"""
        lp = local_platform_of(platform)
        if not lp:
            return None
        parent = f"root:{lp}"
        cur_path = ""
        for name in [s for s in path.split("/") if s]:
            cur_path = f"{cur_path}/{name}" if cur_path else name
            gk = f"分组:{platform}|{cur_path}"
            gid = gid_by_key.get(gk)
            if not gid:
                row = db.create_group(user_id, name, parent, platform=lp,
                                      sort_order=sort_order)
                if not row:
                    return None
                gid = row["id"]
                gid_by_key[gk] = gid
                applied["groups_created"] += 1
            parent = gid
        return parent

    group_items = []
    for key, rec in merged.items():
        kind, rest = _split_key(key)
        if kind == "分组" and not rec.get("deleted_at"):
            platform, _, path = rest.partition("|")
            depth = path.count("/")
            group_items.append((depth, platform, path, rec))
    for _depth, platform, path, rec in sorted(group_items, key=lambda x: x[0]):
        existed = f"分组:{platform}|{path}" in gid_by_key
        ensure_group_path(platform, path, int(rec.get("sort_order") or 0))
        if existed and _digest(local.get(f"分组:{platform}|{path}") or {}) != _digest(rec):
            applied["groups_updated"] += 1

    # --- 账号 -------------------------------------------------------------
    acct_by_key = {}
    for a in db.list_accounts(user_id):
        gid = a.get("group_id")
        gk = key_by_gid.get(gid, "") if gid else ""
        acct_by_key[_account_key(a, slug_by_pid)] = (a, gk)

    local_supported = set(_supported_platforms(user_id))
    for key, rec in merged.items():
        kind, rest = _split_key(key)
        if kind != "账号":
            continue
        rec_platform = rec.get("platform") or rest.split("|", 1)[0]
        platform = local_platform_of(rec_platform)
        current = acct_by_key.get(key)
        if rec.get("deleted_at"):
            if current:
                db.delete_account(current[0]["id"], user_id)
                applied["accounts_deleted"] += 1
            continue
        if not platform or platform not in local_supported:
            continue      # 本机不支持的平台（插件未装/提供商不存在）：跳过、不删
        group_id = None
        gkey = rec.get("group") or ""
        if gkey:
            head, sep, gpath = gkey.partition("|")
            gkey_platform = (head.partition(":")[2]
                             if head.startswith("分组:") else rec_platform)
            if sep and gpath:
                group_id = ensure_group_path(gkey_platform, gpath)
        if not group_id:
            group_id = f"root:{platform}"
        cred = rec.get("credentials") or {}
        if current:
            acct, cur_group_key = current
            if _digest(local.get(key) or {}) == _digest(rec):
                continue
            # 只写真正变化的字段，避免无谓 UPDATE 触发额度/保活侧的重读
            fields = {}
            if (rec.get("name") or "") != (acct.get("name") or ""):
                fields["name"] = rec.get("name") or ""
            if int(rec.get("enabled") or 0) != int(acct.get("enabled") or 0):
                fields["enabled"] = int(rec.get("enabled") or 0)
            if int(rec.get("proxy_enabled", 1)) != int(acct.get("proxy_enabled", 1)):
                fields["proxy_enabled"] = int(rec.get("proxy_enabled", 1))
            if int(rec.get("use_first") or 0) != int(acct.get("use_first") or 0):
                fields["use_first"] = int(rec.get("use_first") or 0)
            if cred and platform_registry.credential_fingerprint(
                    platform, cred) != platform_registry.credential_fingerprint(
                    platform, acct.get("credentials")):
                fields["credentials"] = cred
            if group_id != acct.get("group_id"):
                fields["group_id"] = group_id
            if fields:
                db.update_account(acct["id"], user_id, **fields)
                applied["accounts_updated"] += 1
            continue
        # 新增账号：uid 缺失时允许（自定义提供商账号没有 uid）
        if not cred:
            continue
        aid = db.create_account(
            user_id, platform, rec.get("name") or "", str(rec.get("uid") or ""),
            cred, group_id,
            created_at=rec.get("created_at") or None,
            enabled=int(rec.get("enabled") or 1))
        switches = {}
        if not int(rec.get("proxy_enabled", 1)):
            switches["proxy_enabled"] = 0
        if int(rec.get("use_first") or 0):
            switches["use_first"] = 1
        if switches:
            db.update_account(aid, user_id, **switches)
        applied["accounts_created"] += 1

    # --- 分组删除（最后做：账号已先迁出/删除） ----------------------------
    for key, rec in merged.items():
        kind, rest = _split_key(key)
        if kind != "分组" or not rec.get("deleted_at"):
            continue
        gid = gid_by_key.get(key)
        if gid:
            db.delete_group(gid, user_id)
            applied["groups_deleted"] += 1

    return applied


def _supported_platforms(user_id: str) -> tuple[str, ...]:
    """本机落库可用的平台串（``custom:<本机 pid>`` 形式）。"""
    from .. import platforms
    return tuple(p.key for p in platforms.available_platforms()) + \
        tuple(providers.user_platform_ids(user_id))


def _supported_sync_platforms(user_id: str) -> tuple[str, ...]:
    """同步视角下支持的平台串：内置平台 + 归一化后的 ``custom-slug:<slug>``。"""
    from .. import platforms
    slug_by_pid = {str(p.get("id") or ""): str(p.get("slug") or "")
                   for p in providers.list_providers(user_id) if p.get("slug")}
    return tuple(p.key for p in platforms.available_platforms()) + tuple(
        sync_keys.sync_platform(p, slug_by_pid)
        for p in providers.user_platform_ids(user_id))


# ---------------------------------------------------------------------------
# 远端载荷
# ---------------------------------------------------------------------------
def _payload(merged: dict, user_id: str) -> dict:
    return {
        "format": backup_crypto.SYNC_FORMAT + "-payload",
        "version": SYNC_VERSION,
        "synced_at": time.time(),
        "source": _source_id(),
        # 身份用**用户名**而不是 user_id：两套部署各自生成的 user_id 是随机
        # uuid，必然不同；用户名才是「两台机器上是同一个账号」的稳定标识。
        "user": _username_of(user_id),
        "records": merged,
    }


def _username_of(user_id: str) -> str:
    row = db.get_user(user_id)
    return str(row["username"]) if row else ""


def _source_id() -> str:
    """本机标识（仅用于展示「最后是谁写的」，不参与合并决策）。"""
    try:
        sid = db.meta_get("sync_source_id", "")
    except Exception:
        sid = ""
    if not sid:
        from ..core.security import new_token
        sid = new_token(4)
        try:
            db.meta_set("sync_source_id", sid)
        except Exception:
            pass
    return sid


# ---------------------------------------------------------------------------
# 一轮同步
# ---------------------------------------------------------------------------
def _client(settings: dict) -> WebDAVClient:
    try:
        password = at_rest.decrypt(settings.get("password_enc") or "",
                                  AT_REST_PURPOSE_PASSWORD)
        passphrase = at_rest.decrypt(settings.get("passphrase_enc") or "",
                                    AT_REST_PURPOSE_PASSPHRASE)
    except ValueError as e:
        raise SyncError(f"本地保存的 WebDAV 口令无法解密：{e}") from e
    if not passphrase:
        raise SyncError("未设置同步口令：请先在设置页填写（用于加密同步文件）")
    return WebDAVClient(
        settings.get("url") or "", settings.get("username") or "", password,
        directory=settings.get("directory") or "",
        filename=settings.get("filename") or "",
        auth_type=settings.get("auth_type") or "basic",
        ca_bundle=settings.get("ca_bundle") or "",
        allow_plain_http=bool(settings.get("allow_plain_http")),
        allow_insecure_tls=bool(settings.get("allow_insecure_tls")),
    )


def _passphrase(settings: dict) -> str:
    try:
        return at_rest.decrypt(settings.get("passphrase_enc") or "",
                               AT_REST_PURPOSE_PASSPHRASE)
    except ValueError as e:
        raise SyncError(f"同步口令无法解密：{e}") from e


def run_sync(user_id: str, *, manual: bool = False) -> dict:
    """执行一轮双向同步，返回结果摘要（供 API/设置页展示）。

    ``manual=True``（用户点「立即同步」）时：即使未开启自动同步也允许执行一次。

    删除**无需人工确认**（旧版的条数阈值确认已移除）：本机 UI/导入删除已把
    自然键记入删除意图日志，有意图的删除直接传播；无意图的整库清空从远端
    自愈拉回；远端文件回退则推回修复。含新删除的轮次会存下删除前状态
    （``sync_state.meta.prev``），可用 :func:`restore_snapshot` 一键撤销。
    """
    settings = db.get_sync_settings(user_id)
    if not settings:
        raise SyncError("尚未配置 WebDAV 同步")
    if not settings.get("enabled") and not manual:
        raise SyncError("自动同步未启用")
    if not (settings.get("url") or "").strip():
        raise SyncError("尚未填写 WebDAV 地址")

    passphrase = _passphrase(settings)
    client = _client(settings)
    state = db.get_sync_state(user_id)
    meta = state.get("meta") or {}
    base_records = meta.get("records") if isinstance(meta.get("records"), dict) else {}
    journal = db.get_sync_delete_keys(user_id)   # 本机尚未传播的删除意图

    remote_body, etag = client.get()
    remote_exists = remote_body is not None
    remote_records: dict = {}
    if remote_exists:
        try:
            envelope = json.loads(remote_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise SyncError(
                f"远端同步文件不是合法 JSON（可能被别的程序覆盖）：{e}") from e
        if not backup_crypto.is_encrypted_sync(envelope):
            raise SyncError(
                "远端文件不是本系统的加密同步文件（format 不匹配）。"
                "为避免误读/覆盖其它数据，同步已中止——请确认目录与文件名正确")
        try:
            payload = backup_crypto.decrypt_sync_state(envelope, passphrase)
        except backup_crypto.BackupCryptoError as e:
            raise SyncError(
                f"同步口令不匹配或远端文件已损坏：{e}。"
                f"两台机器必须使用**相同**的同步口令") from e
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), dict):
            raise SyncError("远端同步文件结构不完整（缺少 records）")
        remote_user = str(payload.get("user") or "")
        my_name = _username_of(user_id)
        if remote_user and my_name and remote_user != my_name:
            raise SyncError(
                f"远端同步文件属于用户「{remote_user}」，本机当前登录的是"
                f"「{my_name}」，已中止以免把两个账号的数据混在一起。"
                f"请用同一用户名在两台机器上登录，或为另一个用户配置独立的"
                f"WebDAV 目录/文件名")
        remote_records = payload["records"]

    local_records = collect_local(user_id)

    # 本机没有该平台的插件：不参与合并（远端记录原样保留，不被清空/覆盖）。
    # 注意只对「带平台归属」的记录生效：提供商记录没有 platform 字段
    # （平台归属为空），若一并按 opaque 处理会导致提供商删除无法同步、反被复活。
    supported = set(_supported_sync_platforms(user_id))

    def _is_opaque(rec) -> bool:
        platform = str((rec or {}).get("platform") or "") if isinstance(rec, dict) else ""
        return bool(platform) and platform not in supported

    opaque = {k for k, r in list(local_records.items()) + list(remote_records.items()) + list(base_records.items())
              if _is_opaque(r)}

    # 首次同步（远端文件不存在）：以本地为种子，不判任何删除
    if not remote_exists:
        merged = local_records
        base_records = {}
        stats = {"added_local": len(local_records), "added_remote": 0,
                 "updated_local": 0, "updated_remote": 0, "deleted_local": 0,
                 "deleted_remote": 0, "restored_local": 0, "healed_remote": 0,
                 "unchanged": 0, "opaque": 0}
    else:
        merged, stats = merge_states(local_records, remote_records,
                                     base_records, journal=journal,
                                     opaque=opaque)

    # 本轮新判定的删除 = base 里原本活着、合并后成墓碑的记录。
    # - base 已经是墓碑：几天前就删过，只是随文件保留，不算这一轮删的；
    # - base 里根本没有：远端首次带来的墓碑（对端删的），本机没有可回滚的
    #   原始内容，既不算「本地本轮删除」，也不该出现在撤销快照里。
    # 有新删除的轮次把「删除前的整份状态」存下，供撤销；直到下一轮新删除把它
    # 覆盖。没有新删除时保留旧快照：用户隔几小时才想起要撤销也还来得及。
    new_deletes = [k for k, v in merged.items() if v.get("deleted_at")
                   and base_records.get(k)
                   and not (base_records.get(k) or {}).get("deleted_at")]
    keep_prev = meta.get("prev") if isinstance(meta.get("prev"), dict) else None
    prev_meta = ({"records": dict(base_records), "at": time.time(),
                  "keys": new_deletes[:50]} if new_deletes else keep_prev)

    # 应用合并结果（sync 来源：期间删除本地行不再记录意图，避免自我放大）
    with db.deletion_origin("sync"):
        applied = apply_to_local(user_id, merged, local_records)

    # 剔除过老的墓碑：否则同步文件会随删除操作无限增长。注意剔除之后删除信息
    # 在该键上不再保留：对端若离线超过 TTL 且仍持有活记录，会被当作新增带回并
    # 复活（见 TOMBSTONE_TTL_DAYS 说明），这是为限制同步文件体积接受的权衡。
    cutoff = time.time() - TOMBSTONE_TTL_DAYS * 86400
    for key in [k for k, v in merged.items()
                if v.get("deleted_at") and float(v["deleted_at"]) < cutoff]:
        merged.pop(key, None)

    # 回写远端：把合并结果整体写上去（带 ETag 条件写，防止覆盖别人刚写的）
    envelope = backup_crypto.encrypt_sync_state(_payload(merged, user_id), passphrase)
    body = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    new_etag = etag
    pushed = False
    try:
        new_etag = client.put(body, etag if remote_exists else None)
        pushed = True
    except WebDAVError as e:
        if e.status == 412:
            raise SyncError(
                "远端文件在同步过程中被其它设备改写，本轮已中止。"
                "请稍后重试（下一次同步会重新拉取并合并）") from e
        raise

    # 水位：以「合并结果」为新的 base（下一轮的共同祖先），并保留/清除撤销快照
    new_meta: dict = {"records": {k: v for k, v in merged.items()},
                      "version": SYNC_VERSION}
    if prev_meta:
        new_meta["prev"] = prev_meta
    db.save_sync_state(user_id, new_etag, new_meta)
    now = time.time()
    db.save_sync_settings(user_id, last_run_at=now, last_ok_at=now, last_error="")

    # 删除意图已随墓碑传播（并已并入 base）→ 清日志；超期意图顺手清理
    db.clear_sync_deletes(user_id, new_deletes)
    db.prune_sync_deletes(user_id, now - TOMBSTONE_TTL_DAYS * 86400)

    return {
        "ok": True,
        "at": now,
        "remote_existed": remote_exists,
        "pushed": pushed,
        "stats": stats,
        "applied": applied,
        "records": len(merged),
        "tombstones": sum(1 for v in merged.values() if v.get("deleted_at")),
        "deleted": len(new_deletes),
        "restored": stats["restored_local"],
        "healed": stats["healed_remote"],
    }


def record_error(user_id: str, message: str) -> None:
    """把同步失败写进设置行（设置页展示；不影响已保存的配置）。"""
    try:
        db.save_sync_settings(user_id, last_run_at=time.time(),
                              last_error=str(message)[:500])
    except Exception:
        pass


# 每用户同步互斥：手动「立即同步」与后台线程同时跑会把同一份 base 用两遍，
# 后写入的一方会覆盖掉先写入的合并结果。用非阻塞锁——拿不到说明已有同步在跑。
_user_locks: dict[str, "threading.Lock"] = {}
_user_locks_guard = threading.Lock()


def user_lock(user_id: str) -> "threading.Lock":
    with _user_locks_guard:
        lock = _user_locks.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _user_locks[user_id] = lock
        return lock


def run_sync_locked(user_id: str, **kwargs) -> dict:
    """``run_sync`` 的加锁版本：已有同步在跑时直接报错，不排队。"""
    lock = user_lock(user_id)
    if not lock.acquire(blocking=False):
        raise SyncError("该用户已有同步任务在执行，请稍后再试")
    try:
        return run_sync(user_id, **kwargs)
    finally:
        lock.release()


def restore_snapshot(user_id: str) -> dict:
    """撤销上一轮含删除的同步：本地与远端整体回滚到删除前的快照。

    快照是那一轮**推送前的 base**（上一次成功同步的合并结果），回滚后两端
    都回到「删除尚未发生」的状态；之后用户新做的其它改动（如新增账号）会在
    下一轮作为 added_local 重新推上去，不会丢。远端用条件写防并发覆盖。
    """
    settings = db.get_sync_settings(user_id)
    if not settings:
        raise SyncError("尚未配置 WebDAV 同步")
    if not (settings.get("url") or "").strip():
        raise SyncError("尚未填写 WebDAV 地址")
    passphrase = _passphrase(settings)
    client = _client(settings)
    meta = db.get_sync_state(user_id).get("meta") or {}
    prev = meta.get("prev") if isinstance(meta.get("prev"), dict) else None
    prev_records = (prev or {}).get("records")
    if not isinstance(prev_records, dict) or not prev_records:
        raise SyncError("没有可撤销的删除快照（上一轮同步没有删除记录）")

    local_records = collect_local(user_id)
    with db.deletion_origin("sync"):
        applied = apply_to_local(user_id, prev_records, local_records)

    envelope = backup_crypto.encrypt_sync_state(
        _payload(prev_records, user_id), passphrase)
    body = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    remote_body, etag = client.get()
    try:
        new_etag = client.put(body, etag if remote_body is not None else None)
    except WebDAVError as e:
        if e.status == 412:
            raise SyncError(
                "远端文件在撤销过程中被其它设备改写，已中止。"
                "请先执行一次「立即同步」再撤销") from e
        raise

    now = time.time()
    # base 回到快照状态；prev 随之消费（整份覆盖写，不含 prev）
    db.save_sync_state(user_id, new_etag,
                       {"records": dict(prev_records), "version": SYNC_VERSION})
    db.save_sync_settings(user_id, last_run_at=now, last_ok_at=now, last_error="")
    return {"ok": True, "at": now, "applied": applied,
            "keys": (prev or {}).get("keys") or []}


def test_connection(user_id: str, overrides: dict | None = None) -> dict:
    """测试 WebDAV 连通性（不写远端、不改本地数据）。

    ``overrides`` 允许用**尚未保存**的表单值测试（设置页「测试连接」按钮），
    口令字段留空则沿用已保存的值。
    """
    settings = dict(db.get_sync_settings(user_id) or {})
    settings.update({k: v for k, v in (overrides or {}).items() if v not in (None, "")})
    if not (settings.get("url") or "").strip():
        raise SyncError("请先填写 WebDAV 地址")
    password = overrides.get("password") if overrides else ""
    passphrase = overrides.get("passphrase") if overrides else ""
    if password:
        settings["password_enc"] = at_rest.encrypt(password, AT_REST_PURPOSE_PASSWORD)
    if passphrase:
        settings["passphrase_enc"] = at_rest.encrypt(
            passphrase, AT_REST_PURPOSE_PASSPHRASE)
    client = _client(settings)
    result = client.test()
    # 顺手验证同步口令能否解开已有远端文件（口令不一致是最常见的「同步没反应」）
    if result.get("file_exists"):
        body, _etag = client.get()
        if body:
            try:
                envelope = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                envelope = None
            if isinstance(envelope, dict) and backup_crypto.is_encrypted_sync(envelope):
                try:
                    backup_crypto.decrypt_sync_state(envelope, _passphrase(settings))
                    result["passphrase_ok"] = True
                except backup_crypto.BackupCryptoError:
                    result["passphrase_ok"] = False
                    result["warning"] = (
                        "远端已有同步文件，但用当前同步口令解不开——"
                        "两台机器必须使用相同口令，否则同步会一直失败")
    return result
