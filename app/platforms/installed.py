"""平台插件安装状态（持久化在 ``DATA_DIR/installed_platforms.json``）。

设计：
- **可用**平台 = 仓库自带的全部分平台包（``app/platforms/*``，注册表扫描）；
- **已安装**平台 = 用户在「插件中心」勾选的子集，落盘为 key 数组；
- 文件不存在 = 尚未初始化（首次启动由 ``ensure_baseline`` 按「有账号的平台」
  生成——全新实例得到空列表，即「默认没有平台」；老实例保留在用的平台）。

安装是**启用**而非复制：平台包代码随仓库分发，安装/卸载只切换注册表过滤。
"""
import json
from pathlib import Path

from .. import config

_FILENAME = "installed_platforms.json"


def _path() -> Path:
    return config.DATA_DIR / _FILENAME


def load_installed() -> list[str] | None:
    """已安装平台 key 列表；文件不存在返回 None（未初始化）。"""
    try:
        raw = _path().read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, OSError):
        return None
    if not isinstance(data, list):
        return None
    return [str(k) for k in data if isinstance(k, str)]


def save_installed(keys: list[str]) -> None:
    _path().parent.mkdir(parents=True, exist_ok=True)
    _path().write_text(json.dumps(sorted(set(keys)), ensure_ascii=False, indent=1),
                       encoding="utf-8")


def ensure_baseline() -> list[str]:
    """首次启动初始化：按「已有账号的平台」生成安装清单并落盘。

    - 全新实例（无任何账号）→ 空清单（默认没有平台，去插件中心安装）；
    - 老实例升级 → 保留在用的平台，行为与升级前一致。
    已初始化过的直接返回现状。
    """
    current = load_installed()
    if current is not None:
        return current
    from .. import db
    keys: set[str] = set()
    from .. import platforms as registry
    known = {p.key for p in registry.available_platforms()}
    for user in db.list_users():
        for a in db.list_accounts(user["id"]):
            if a.get("platform") in known:
                keys.add(a["platform"])
    save_installed(sorted(keys))
    return sorted(keys)
