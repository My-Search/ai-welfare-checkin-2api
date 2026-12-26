"""反代实时流向事件总线（供「聚合路由」页实时观测）。

一次请求在反代里可能有两条完全不同的路径：

- **入口模型**（聚合路由）：客户端请求的是入口模型名，请求先落到入口模型节点，
  再由入口模型按策略把请求交给某个成员（平台/模型）；成员失败则继续沿成员队列
  回退。前端要把「入口模型 → 成员」这条流向画出来。
- **直连模型**：客户端直接请求 ``平台/模型``，只有「客户端 → 该模型 → 账号」，
  没有入口模型这一层。

两种路径共用同一套事件：``start``（节点集合）→ 若干 ``hop``（当前尝试的节点）
→ ``end``（成功/失败，随后前端淡出并移除）。所有事件都按用户隔离——订阅者只会
收到自己账号池里发生的请求。

设计取舍：

- **进程内总线**：本服务是单进程 uvicorn，反代与页面在同一个事件循环里。用
  ``threading.Lock`` 保护状态、用 ``loop.call_soon_threadsafe`` 投递到订阅者的
  ``asyncio.Queue``，这样同步代码（线程池里的拉取、pool 回调）也能安全发布事件。
- **发全量快照**：每次状态变化都广播整条 flow（结构很小），前端按 id upsert。
  增量事件需要前端自己维护状态机，出错就会画出与事实不符的流向，不值得。
- **活动快照**：新打开的页面订阅时先拿到当前仍在飞的请求，避免「打开页面时
  正好有请求在跑却看不到」。
"""
import asyncio
import copy
import itertools
import threading
import time

# 活动 flow 保留上限 / 结束后的保留时长：只用于「订阅时补发快照」，
# 前端收到 end 后自己淡出，这里不做长历史。
_ACTIVE_LIMIT = 200
_ENDED_KEEP = 30.0
# 未结束却被遗弃的 flow（请求中途进程异常、逻辑漏了 finish）最长保留时间。
# 反代单请求上限 600s，这里留足余量后强制回收，避免舞台快照无限增长。
_ACTIVE_MAX_AGE = 900.0

_lock = threading.Lock()
_flows: dict[str, dict] = {}
_subs: dict[str, dict] = {}          # sid -> {"queue", "loop", "user_id"}
_seq = itertools.count(1)


def new_flow_id() -> str:
    """生成请求级 flow id（前缀便于排障时一眼看出是流向事件）。"""
    return f"flow-{next(_seq)}-{int(time.time() * 1000) % 100000}"


def _prune_locked(now: float) -> list[tuple[str, str]]:
    """回收过期/被遗弃的 flow，返回被移除的 ``(flow_id, user_id)`` 供广播 remove。"""
    removed: list[tuple[str, str]] = []

    def drop(k: str) -> None:
        f = _flows.pop(k, None)
        if f is not None:
            removed.append((k, f.get("user_id") or ""))

    # 先回收被遗弃的活动 flow（超过 _ACTIVE_MAX_AGE 仍未有结束标记）
    for k, f in list(_flows.items()):
        if not f.get("ended") and now - (f.get("started") or now) > _ACTIVE_MAX_AGE:
            drop(k)
    if len(_flows) <= _ACTIVE_LIMIT:
        # 数量没超限时只清理早已结束的
        stale = [k for k, f in _flows.items()
                 if f.get("ended") and now - f["ended"] > _ENDED_KEEP]
        for k in stale:
            drop(k)
        return removed
    # 超限：优先丢已结束的，按结束时间从旧到新
    ended = sorted((f.get("ended") or 0, k) for k, f in _flows.items() if f.get("ended"))
    for _, k in ended:
        drop(k)
        if len(_flows) <= _ACTIVE_LIMIT:
            break
    # 仍有存活请求在飞（并发极高）：不丢活动 flow，宁可变大也不画错
    return removed


def _broadcast_removed_locked(removed: list[tuple[str, str]]) -> None:
    for fid, uid in removed:
        _broadcast_locked({"id": fid, "user_id": uid}, "remove")


def _broadcast_locked(flow: dict, event: str) -> None:
    for sub in list(_subs.values()):
        if sub["user_id"] != flow.get("user_id"):
            continue
        try:
            sub["loop"].call_soon_threadsafe(
                sub["queue"].put_nowait, {"event": event, "flow": _public(flow)})
        except RuntimeError:
            # 事件循环已关闭（服务退出中）：丢弃订阅者，避免后续一直失败
            _subs.pop(sub.get("sid"), None)


def _public(flow: dict) -> dict:
    """去掉内部字段（user_id 只用于隔离，不发给前端）。

    **必须深拷贝**：发布方会在同一份 dict 上继续更新后续尝试的状态，而订阅者
    队列里存的是已经发出的那一帧。浅拷贝会让「尝试 1 的事件」在稍后变成
    「尝试 3 的内容」，前端就画出错误的流向。
    """
    out = {k: v for k, v in flow.items() if k != "user_id"}
    if "members" in out:
        out["members"] = copy.deepcopy(out["members"])
    return out


def publish(user_id: str, flow: dict) -> None:
    """写入/更新一条 flow 并广播给该用户的订阅者。"""
    flow["user_id"] = user_id
    with _lock:
        removed = _prune_locked(time.time())
        _flows[flow["id"]] = flow
        _broadcast_removed_locked(removed)
        _broadcast_locked(flow, "flow")


def finish(user_id: str, flow: dict, ok: bool, error: str = "") -> None:
    """标记 flow 结束（保留一小段时间供晚到的订阅者看到结果）。幂等。"""
    if flow.get("ended"):
        return
    flow["state"] = "done" if ok else "failed"
    flow["ok"] = bool(ok)
    flow["ended"] = time.time()
    if error:
        flow["error"] = error
    publish(user_id, flow)


def drop(user_id: str, flow_id: str) -> None:
    """立即移除一条 flow（前端断流等异常场景的兜底）。"""
    with _lock:
        flow = _flows.pop(flow_id, None)
        if flow is not None:
            _broadcast_locked({"id": flow_id, "user_id": user_id}, "remove")


def snapshot(user_id: str) -> list[dict]:
    """该用户当前仍在飞（或刚结束）的 flow 列表。顺便回收过期项并通知前端。"""
    now = time.time()
    with _lock:
        _broadcast_removed_locked(_prune_locked(now))
        return [_public(f) for f in _flows.values()
                if f.get("user_id") == user_id
                and (not f.get("ended") or now - f["ended"] <= _ENDED_KEEP)]


def subscribe(user_id: str, loop) -> tuple[str, asyncio.Queue]:
    """注册订阅者，返回 (sid, queue)。调用方负责在结束时 unsubscribe。"""
    sid = new_flow_id()
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    with _lock:
        _subs[sid] = {"sid": sid, "queue": queue, "loop": loop, "user_id": user_id}
    return sid, queue


def unsubscribe(sid: str) -> None:
    with _lock:
        _subs.pop(sid, None)


def subscriber_count() -> int:
    with _lock:
        return len(_subs)
