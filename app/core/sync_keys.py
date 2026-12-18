"""同步自然键：把记录映射成两套部署上一致的标识（三方合并的按行对齐依据）。

从 ``services.webdav_sync`` 拆出的纯函数模块：``app.db`` 的删除/新增挂钩也要
计算同一套自然键（记录「删除意图」日志），而 db 不能反向 import services，
所以下沉到 core（只依赖标准库）。

键规则（与 ``services.webdav_sync`` 模块注释一致）：

- 账号：``账号:<platform>|<uid>``；无 uid 的自定义提供商账号按**密钥哈希**
  ``账号:<platform>|key:<sha256[:16]>`` 对齐（两端各自添加时 id 必然不同，
  按 API Key 才能认出「同一个账号」）；两者皆无才退化为 ``id:<id>``。
- 分组：``分组:<platform>|<从根到叶的名称路径>``（树形一致即同一分组）。
- 提供商：``提供商:<slug>``（slug 每用户唯一且是路由前缀，天然稳定）。

自定义提供商的平台串在本地是 ``custom:<本机提供商 id>``，而 id 是各端各自生成
的随机值，直接拿它当键/平台号会导致两台机器永远对不上。因此凡是参与同步的
平台串都先经 :func:`sync_platform` 归一化成 ``custom-slug:<slug>``（slug 跨端
一致）；本地落库/查询仍用 ``custom:<本机 id>``，由同步层负责双向换算。
"""
import hashlib
import json

#: 自定义提供商在本地库里的平台前缀（后接本机生成的提供商 id）。
CUSTOM_PREFIX = "custom:"
#: 自定义提供商在同步记录里的归一化平台前缀（后接跨端稳定的 slug）。
CUSTOM_SYNC_PREFIX = "custom-slug:"


def credentials_of(raw) -> dict:
    """账号凭证字段（dict 或 JSON 字符串）→ dict；坏数据一律当空。"""
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def sync_platform(platform: str, slug_by_pid: dict[str, str] | None = None) -> str:
    """本地平台串 → 同步用平台串。

    ``custom:<pid>`` 且 pid 有对应 slug 时归一化为 ``custom-slug:<slug>``；
    其余原样返回（内置平台跨端一致）。已经是归一化串的原样返回。
    """
    p = str(platform or "")
    if p.startswith(CUSTOM_PREFIX) and not p.startswith(CUSTOM_SYNC_PREFIX) and slug_by_pid:
        slug = slug_by_pid.get(p[len(CUSTOM_PREFIX):])
        if slug:
            return f"{CUSTOM_SYNC_PREFIX}{slug}"
    return p


def is_sync_custom(platform: str) -> bool:
    return str(platform or "").startswith(CUSTOM_SYNC_PREFIX)


def account_key(platform: str, uid: str, credentials: dict,
                fallback_id: str = "",
                slug_by_pid: dict[str, str] | None = None) -> str:
    """账号自然键。``fallback_id`` 是本地行 id，仅在前两者都缺失时兜底。"""
    platform = sync_platform(platform, slug_by_pid)
    uid = str(uid or "")
    if uid:
        return f"账号:{platform}|{uid}"
    cred = credentials or {}
    secret = str(cred.get("apiKey") or cred.get("access_key_id") or "")
    if secret:
        digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
        return f"账号:{platform}|key:{digest}"
    return f"账号:{platform}|id:{fallback_id}"


def group_key(group: dict, groups_by_id: dict,
              slug_by_pid: dict[str, str] | None = None) -> str:
    """分组自然键：平台 + 从根到本分组的名称路径。"""
    path, seen = [], set()
    cur = group.get("id")
    while cur and cur in groups_by_id and cur not in seen:
        seen.add(cur)
        path.append(str(groups_by_id[cur].get("name") or ""))
        cur = groups_by_id[cur].get("parent_id")
        if cur and str(cur).startswith("root:"):
            break
    platform = sync_platform(str(group.get("platform") or "group"), slug_by_pid)
    return f"分组:{platform}|{'/'.join(reversed(path))}"


def provider_key(p: dict) -> str:
    return f"提供商:{p.get('slug') or p.get('id')}"