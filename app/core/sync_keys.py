"""同步自然键：把记录映射成两套部署上一致的标识（三方合并的按行对齐依据）。

从 ``services/webdav_sync`` 拆出的纯函数模块：``app.db`` 的删除/新增挂钩也要
计算同一套自然键（记录「删除意图」日志），而 db 不能反向 import services，
所以下沉到 core（只依赖标准库）。

键规则（与 ``services/webdav_sync`` 模块注释一致）：

- 账号：``账号:<platform>|<uid>``；无 uid 的自定义提供商账号按**密钥哈希**
  ``账号:<platform>|key:<sha256[:16]>`` 对齐（两端各自添加时 id 必然不同，
  按 API Key 才能认出「同一个账号」）；两者皆无才退化为 ``id:<id>``。
- 分组：``分组:<platform>|<从根到叶的名称路径>``（树形一致即同一分组）。
- 提供商：``提供商:<slug>``（slug 每用户唯一且是路由前缀，天然稳定）。
"""
import hashlib
import json


def credentials_of(raw) -> dict:
    """账号凭证字段（dict 或 JSON 字符串）→ dict；坏数据一律当空。"""
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def account_key(platform: str, uid: str, credentials: dict,
                fallback_id: str = "") -> str:
    """账号自然键。``fallback_id`` 是本地行 id，仅在前两者都缺失时兜底。"""
    platform = str(platform or "")
    uid = str(uid or "")
    if uid:
        return f"账号:{platform}|{uid}"
    cred = credentials or {}
    secret = str(cred.get("apiKey") or cred.get("access_key_id") or "")
    if secret:
        digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]
        return f"账号:{platform}|key:{digest}"
    return f"账号:{platform}|id:{fallback_id}"


def group_key(group: dict, groups_by_id: dict) -> str:
    """分组自然键：平台 + 从根到本分组的名称路径。"""
    path, seen = [], set()
    cur = group.get("id")
    while cur and cur in groups_by_id and cur not in seen:
        seen.add(cur)
        path.append(str(groups_by_id[cur].get("name") or ""))
        cur = groups_by_id[cur].get("parent_id")
        if cur and str(cur).startswith("root:"):
            break
    platform = str(group.get("platform") or "group")
    return f"分组:{platform}|{'/'.join(reversed(path))}"


def provider_key(p: dict) -> str:
    return f"提供商:{p.get('slug') or p.get('id')}"
