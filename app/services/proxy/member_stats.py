"""入口模型成员的性能统计（管理页展示 + 「健康值」路由排序）。

聚合路由的顺序 / 粘性方式不读取统计；「健康值」方式按每个成员**最近 30 次
请求样本**排序（成功率 → 首字节 → tps）。统计同时供管理页排障观察：

- ``attempts`` / ``success`` / ``failure``：成员被尝试的次数与成败；
- ``ttfb_ms``：首字节耗时 EWMA。流式请求从发起到收到第一个上游 chunk；
  非流式请求没有首字节概念，退化为完整响应耗时（同样是「快慢」的可比量）；
- ``speed_tps``：输出速度 EWMA（completion_tokens / 生成时长）。上游没报
  usage 时按输出字节数估算（bytes/4），只用于成员之间相对比较；
- ``last_*`` / ``last_error``：最近一次样本与最近一次错误，供管理页排障；
- ``recent_json``：最近 30 个请求样本的滚动窗口（每项 ``[ok, ttfb_ms,
  speed_tps]``，失败样本后两项为 null），持久化到 DB，重启后可继续用于
  健康值排序；公开快照额外派生 ``recent_*`` 汇总字段。窗口内暂无样本时
  按中性默认值返回：成功率 100%、首字节 0ms、速度 0 tok/s，避免新成员
  因为「没有数据」被展示成未知或永远排在最后。

设计取舍：

- **内存优先**：每个请求都要更新，直接读内存；按入口模型懒加载 DB 行。
- **写穿 + 节流**：内存立即更新，DB 同一成员最多 3 秒落一次，避免高并发把
  SQLite 写放大；进程重启最多丢失最后几秒样本，统计可以容忍。
- **EWMA（alpha=0.3）**：近期表现占主导，又不被单次抖动带偏；不需要按时间
  窗口清理历史。（重置入口/成员的统计即清空这一行。）
"""
import json
import math
import threading
import time

from ... import db

# EWMA 平滑系数：新样本权重。0.3 大约 5 次采样后基本追上最新水平。
EWMA_ALPHA = 0.3
# 健康值路由使用的最近样本窗口大小。
RECENT_WINDOW = 30
# 同一成员的 DB 落盘最小间隔（秒）
_DB_THROTTLE = 3.0
# 超时样本的耗时上限（毫秒）：上游可能把连接挂很久，一次超时不应把 EWMA
# 拉到离谱的量级。参考项目同样用 120s 截断（TIMEOUT_LATENCY_CAP_MS）。
TIMEOUT_SAMPLE_CAP_MS = 120_000.0

_LOCK = threading.Lock()
# entry_id -> {member_id: row}
_CACHE: dict[str, dict[str, dict]] = {}
# 已从 DB 加载过的入口模型 id（空模型也要记住，避免每次请求都查库）
_LOADED: set[str] = set()
# (entry_id, member_id) -> 上次落盘时间
_WRITTEN: dict[tuple[str, str], float] = {}

_COLUMNS = ("attempts", "success", "failure", "ttfb_ms", "ttfb_samples",
            "speed_tps", "speed_samples", "last_ttfb_ms", "last_speed_tps",
            "last_error", "last_at", "recent_json")


def _blank() -> dict:
    return {"attempts": 0, "success": 0, "failure": 0,
            "ttfb_ms": None, "ttfb_samples": 0,
            "speed_tps": None, "speed_samples": 0,
            "last_ttfb_ms": None, "last_speed_tps": None,
            "last_error": "", "last_at": None, "recent_json": "[]",
            "updated_at": None}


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


def _recent_samples(row: dict) -> list:
    raw = row.get("recent_json")
    if isinstance(raw, list):
        data = raw
    else:
        try:
            data = json.loads(raw or "[]")
        except (TypeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    return [s for s in data
            if isinstance(s, (list, tuple)) and len(s) >= 3][-RECENT_WINDOW:]


def _recent_summary(row: dict) -> dict:
    """把最近 30 个样本汇总成健康值排序/展示所需的指标。

    成功率按窗口内全部样本计算；首字节与 tps 只统计成功样本（失败请求
    的耗时是错误返回时间，不能当成生成性能）。窗口内没有有效数值时
    对应指标为 None，由排序层放到并列末尾。
    """
    samples = _recent_samples(row)
    total = len(samples)
    if not total:
        # 未采样 = 中性偏乐观的默认值：成功率 100%、首字节 0ms、速度 0。
        # 路由层会把它排在已采样成员之前优先试一次；展示层也直接显示这组值，
        # 避免出现「未试过但看起来最差」的误导。
        return {"recent_samples": 0, "recent_success": 0,
                "recent_success_rate": 1.0, "recent_ttfb_ms": 0.0,
                "recent_speed_tps": 0.0, "recent_ttfb_samples": 0,
                "recent_speed_samples": 0}
    ok = 0
    ttfbs: list[float] = []
    speeds: list[float] = []
    for sample in samples:
        if not sample[0]:
            continue
        ok += 1
        t = _num(sample[1])
        if t is not None:
            ttfbs.append(t)
        v = _num(sample[2])
        if v is not None:
            speeds.append(v)
    return {
        "recent_samples": total,
        "recent_success": ok,
        "recent_success_rate": round(ok / total, 4),
        "recent_ttfb_ms": round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else None,
        "recent_speed_tps": round(sum(speeds) / len(speeds), 2) if speeds else None,
        "recent_ttfb_samples": len(ttfbs),
        "recent_speed_samples": len(speeds),
    }


def _success_rate(row: dict) -> float | None:
    attempts = int(row.get("attempts") or 0)
    if attempts <= 0:
        return None
    return max(0.0, min(1.0, int(row.get("success") or 0) / attempts))


def _public(row: dict) -> dict:
    attempts = int(row.get("attempts") or 0)
    success = int(row.get("success") or 0)
    ttfb_samples = int(row.get("ttfb_samples") or 0)
    speed_samples = int(row.get("speed_samples") or 0)
    ttfb = _num(row.get("ttfb_ms"))
    speed = _num(row.get("speed_tps"))
    last_ttfb = _num(row.get("last_ttfb_ms"))
    last_speed = _num(row.get("last_speed_tps"))
    return {
        "attempts": attempts,
        "success": success,
        "failure": int(row.get("failure") or 0),
        "success_rate": round(success / attempts, 4) if attempts else None,
        # 样本数用来区分「还没有样本」与「样本值就是 0」：超时会让速度
        # EWMA 变成 0，但那是实测结果，不是缺数据。
        "ttfb_samples": ttfb_samples,
        "speed_samples": speed_samples,
        "ttfb_ms": round(ttfb, 1) if ttfb is not None else (0.0 if ttfb_samples else None),
        "speed_tps": round(speed, 2) if speed is not None else (0.0 if speed_samples else None),
        "last_ttfb_ms": round(last_ttfb, 1) if last_ttfb is not None else (0.0 if ttfb_samples else None),
        "last_speed_tps": round(last_speed, 2) if last_speed is not None else (0.0 if speed_samples else None),
        "last_error": row.get("last_error") or "",
        "last_at": row.get("last_at"),
        "updated_at": row.get("updated_at"),
        **_recent_summary(row),
    }


def _persist(user_id: str, entry_id: str, member_id: str, row: dict) -> None:
    try:
        db.upsert_entry_member_stats(user_id, entry_id, member_id, row)
    except Exception:
        pass                              # 统计落盘失败不影响请求主链路


def note_result(user_id: str, entry_id: str, member_id: str, *, ok: bool,
                ttfb_ms=None, speed_tps=None, timeout_ms=None,
                error: str = "") -> None:
    """记录一次成员尝试的结果；成功时才会计入首字节/速度样本。

    ``attempts`` 与 ``success``/``failure`` 在每次尝试都累计。请求级错误
    （参数/模型名 4xx）由调用方过滤，不计入成员健康度。

    ``timeout_ms`` 用于**超时/挂起**的失败：它是一次真实的慢，按「耗时这么
    久、输出 0 token」记入速度样本（把 EWMA 往下拉），同一耗时记为首字节
    样本（首字节永远不会比这次等待更短）。这样常挂起的成员不会因为「一次
    成功样本很快」而永远保持漂亮的速度。
    """
    if not (user_id and entry_id and member_id):
        return
    now = time.time()
    ttfb = _num(ttfb_ms)
    speed = _num(speed_tps)
    timeout = _num(timeout_ms)
    if timeout is not None:
        timeout = min(timeout, TIMEOUT_SAMPLE_CAP_MS)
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
        if timeout is not None:
            # 0 token / capped 等待：新样本为 0 tok/s，EWMA 只会下降。
            old = _num(row.get("speed_tps")) or 0.0
            count = int(row.get("speed_samples") or 0)
            row["speed_tps"] = 0.0 if count == 0 else (1 - EWMA_ALPHA) * old
            row["speed_samples"] = count + 1
            row["last_speed_tps"] = 0.0
            old_t = _num(row.get("ttfb_ms"))
            tcount = int(row.get("ttfb_samples") or 0)
            row["ttfb_ms"] = timeout if old_t is None else (EWMA_ALPHA * timeout
                                                            + (1 - EWMA_ALPHA) * old_t)
            row["ttfb_samples"] = tcount + 1
            row["last_ttfb_ms"] = timeout
        row["last_at"] = now
        row["updated_at"] = now
        recent = _recent_samples(row)
        recent.append([
            1 if ok else 0,
            round(ttfb, 1) if (ok and ttfb is not None) else None,
            round(speed, 2) if (ok and speed is not None) else None,
        ])
        row["recent_json"] = json.dumps(
            recent[-RECENT_WINDOW:], ensure_ascii=False, separators=(",", ":"))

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
