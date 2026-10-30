"""入口模型成员的性能统计（路由决策 + 管理页展示）。

反代里「聚合路由」的四种方式中有两种需要真实性能数据：

- **最小首字节（latency）**：优先选首字节耗时（TTFB）最短的成员；
- **最大输出速度（speed）**：优先选输出速度（tokens/s）最高的成员。

统计口径（只统计入口模型成员，直连请求不写入）：

- ``attempts`` / ``success`` / ``failure``：成员被尝试的次数与成败，用于
  成功率（排序时给不稳定成员加惩罚，避免只看一次快样本就永久偏置）；
- ``ttfb_ms``：首字节耗时 EWMA。流式请求从发起到收到第一个上游 chunk；
  非流式请求没有首字节概念，退化为完整响应耗时（同样是「快慢」的可比量）；
- ``speed_tps``：输出速度 EWMA（completion_tokens / 生成时长）。上游没报
  usage 时按输出字节数估算（bytes/4），只用于成员之间相对比较；
- ``last_*`` / ``last_error``：最近一次样本与最近一次错误，供管理页排障。

设计取舍：

- **内存优先**：路由每个请求都要读，直接读内存；按入口模型懒加载 DB 行。
- **写穿 + 节流**：内存立即更新，DB 同一成员最多 3 秒落一次，避免高并发把
  SQLite 写放大；进程重启最多丢失最后几秒样本，统计可以容忍。
- **EWMA（alpha=0.3）**：近期表现占主导，又不被单次抖动带偏；不需要按时间
  窗口清理历史。（重置入口/成员的统计即清空这一行。）
"""
import math
import threading
import time

from ... import db

# EWMA 平滑系数：新样本权重。0.3 大约 5 次采样后基本追上最新水平。
EWMA_ALPHA = 0.3
# 同一成员的 DB 落盘最小间隔（秒）
_DB_THROTTLE = 3.0

_LOCK = threading.Lock()
# entry_id -> {member_id: row}
_CACHE: dict[str, dict[str, dict]] = {}
# 已从 DB 加载过的入口模型 id（空模型也要记住，避免每次请求都查库）
_LOADED: set[str] = set()
# (entry_id, member_id) -> 上次落盘时间
_WRITTEN: dict[tuple[str, str], float] = {}

_COLUMNS = ("attempts", "success", "failure", "ttfb_ms", "ttfb_samples",
            "speed_tps", "speed_samples", "last_ttfb_ms", "last_speed_tps",
            "last_error", "last_at", "updated_at")


def _blank() -> dict:
    return {"attempts": 0, "success": 0, "failure": 0,
            "ttfb_ms": None, "ttfb_samples": 0,
            "speed_tps": None, "speed_samples": 0,
            "last_ttfb_ms": None, "last_speed_tps": None,
            "last_error": "", "last_at": None, "updated_at": None}


def _num(value) -> float | None:
    """正有限数才有效；其余（None/0/负数/NaN）返回 None。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    return v


def _load_locked(user_id: str, entry_id: str) -> dict[str, dict]:
    bucket = _CACHE.get(entry_id)
    if entry_id in _LOADED:
        return bucket if bucket is not None else {}
    _LOADED.add(entry_id)
    bucket = _CACHE.setdefault(entry_id, {})
    try:
        rows = db.list_entry_member_stats(user_id, entry_id=entry_id)
    except Exception:
        return bucket                      # 统计读失败不应影响路由
    for row in rows:
        mid = row.get("member_id") or ""
        if not mid:
            continue
        clean = _blank()
        for key in _COLUMNS:
            if key in row:
                clean[key] = row[key]
        bucket[mid] = clean
    return bucket


def _success_rate(row: dict) -> float | None:
    attempts = int(row.get("attempts") or 0)
    if attempts <= 0:
        return None
    return max(0.0, min(1.0, int(row.get("success") or 0) / attempts))


def _public(row: dict) -> dict:
    attempts = int(row.get("attempts") or 0)
    success = int(row.get("success") or 0)
    ttfb = _num(row.get("ttfb_ms"))
    speed = _num(row.get("speed_tps"))
    last_ttfb = _num(row.get("last_ttfb_ms"))
    last_speed = _num(row.get("last_speed_tps"))
    return {
        "attempts": attempts,
        "success": success,
        "failure": int(row.get("failure") or 0),
        "success_rate": round(success / attempts, 4) if attempts else None,
        "ttfb_ms": round(ttfb, 1) if ttfb else None,
        "speed_tps": round(speed, 2) if speed else None,
        "last_ttfb_ms": round(last_ttfb, 1) if last_ttfb else None,
        "last_speed_tps": round(last_speed, 2) if last_speed else None,
        "last_error": row.get("last_error") or "",
        "last_at": row.get("last_at"),
        "updated_at": row.get("updated_at"),
    }


def _persist(user_id: str, entry_id: str, member_id: str, row: dict) -> None:
    try:
        db.upsert_entry_member_stats(user_id, entry_id, member_id, row)
    except Exception:
        pass                              # 统计落盘失败不影响请求主链路


def note_result(user_id: str, entry_id: str, member_id: str, *, ok: bool,
                ttfb_ms=None, speed_tps=None, error: str = "") -> None:
    """记录一次成员尝试的结果；成功时才会计入首字节/速度样本。

    ``attempts`` 与 ``success``/``failure`` 在每次尝试都累计。请求级错误
    （参数/模型名 4xx）由调用方过滤，不计入成员健康度。
    """
    if not (user_id and entry_id and member_id):
        return
    now = time.time()
    ttfb = _num(ttfb_ms)
    speed = _num(speed_tps)
    snapshot = None
    write = False
    key = (entry_id, member_id)
    with _LOCK:
        bucket = _load_locked(user_id, entry_id)
        row = bucket.setdefault(member_id, _blank())
        row["attempts"] = int(row.get("attempts") or 0) + 1
        if ok:
            row["success"] = int(row.get("success") or 0) + 1
        else:
            row["failure"] = int(row.get("failure") or 0) + 1
            if error:
                row["last_error"] = str(error)[:200]
        if ttfb:
            old = _num(row.get("ttfb_ms"))
            count = int(row.get("ttfb_samples") or 0)
            row["ttfb_ms"] = ttfb if old is None else (EWMA_ALPHA * ttfb
                                                       + (1 - EWMA_ALPHA) * old)
            row["ttfb_samples"] = count + 1
            row["last_ttfb_ms"] = ttfb
        if speed:
            old = _num(row.get("speed_tps"))
            count = int(row.get("speed_samples") or 0)
            row["speed_tps"] = speed if old is None else (EWMA_ALPHA * speed
                                                          + (1 - EWMA_ALPHA) * old)
            row["speed_samples"] = count + 1
            row["last_speed_tps"] = speed
        row["last_at"] = now
        row["updated_at"] = now

        last = _WRITTEN.get(key, 0.0)
        if now - last >= _DB_THROTTLE:
            _WRITTEN[key] = now
            write = True
            snapshot = {k: row.get(k) for k in _COLUMNS}
    if write and snapshot is not None:
        _persist(user_id, entry_id, member_id, snapshot)


def snapshot(user_id: str, entry_id: str, flush: bool = False) -> dict[str, dict]:
    """该入口模型下所有成员的统计快照（member_id -> 公开字段）。

    ``flush=True`` 时顺带把到期的脏行落盘（管理页读取时用），路由决策传
    False，避免读操作把写节流绕开。
    """
    dirty: list[tuple[str, str, dict]] = []
    with _LOCK:
        bucket = _load_locked(user_id, entry_id)
        out = {mid: _public(row) for mid, row in bucket.items()}
        if flush:
            now = time.time()
            for mid, row in bucket.items():
                key = (entry_id, mid)
                if now - _WRITTEN.get(key, 0.0) >= _DB_THROTTLE:
                    _WRITTEN[key] = now
                    dirty.append((mid, user_id, {k: row.get(k) for k in _COLUMNS}))
    for mid, uid, data in dirty:
        _persist(uid, entry_id, mid, data)
    return out


def snapshot_all(user_id: str) -> dict[str, dict[str, dict]]:
    """该用户全部入口模型的统计（管理页一次性拉取用）。"""
    try:
        owned = {e["id"] for e in db.list_entry_models(user_id)}
    except Exception:
        owned = set()
    out: dict[str, dict[str, dict]] = {}
    for eid in owned:
        snap = snapshot(user_id, eid, flush=True)
        if snap:
            out[eid] = snap
    return out


def forget(entry_id: str, member_id: str = "") -> None:
    """入口模型/成员被删除时清内存缓存（DB 行由 db 删除逻辑一并清掉）。"""
    with _LOCK:
        if not entry_id:
            return
        if member_id:
            bucket = _CACHE.get(entry_id)
            if bucket:
                bucket.pop(member_id, None)
            _WRITTEN.pop((entry_id, member_id), None)
            return
        _CACHE.pop(entry_id, None)
        _LOADED.discard(entry_id)
        for key in [k for k in _WRITTEN if k[0] == entry_id]:
            _WRITTEN.pop(key, None)


def reset(entry_id: str, user_id: str, member_id: str = "") -> None:
    """清空统计（内存 + DB）。member_id 为空时清该入口模型下全部成员。"""
    forget(entry_id, member_id)
    try:
        db.delete_entry_member_stats(entry_id, user_id, member_id=member_id)
    except Exception:
        pass
