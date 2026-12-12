"""平台优先级：账号管理页拖拽平台根重排后的顺序，作为各处默认排序。

语义：
- **越靠上优先级越高**；未显式排序的平台保持原有目录顺序，排在已排序平台之后。
- 只影响「默认排序」，不改变任何路由可用性。
- 消费方：平台树、模型目录快照（右侧可拖拽清单）、规则方式成员同步。
"""
from .. import db


def ordered(user_id: str, platforms) -> list[str]:
    """把 ``platforms`` 按该用户保存的优先级排序（稳定排序）。"""
    platforms = list(platforms)
    if not user_id:
        return platforms
    saved = db.list_user_platform_order(user_id)
    if not saved:
        return platforms
    rank = {platform: idx for idx, platform in enumerate(saved)}
    tail = len(rank)
    return sorted(platforms, key=lambda p: rank.get(p, tail))


def save(user_id: str, platforms: list[str]) -> None:
    """整份保存平台优先级（调用方负责校验平台归属）。"""
    db.reorder_user_platforms(user_id, list(platforms))