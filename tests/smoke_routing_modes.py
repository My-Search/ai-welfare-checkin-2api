"""聚合路由「路由方式 + 成员统计」冒烟：顺序 / 粘性 / 最小首字节 / 最大输出速度。

运行：python -m tests.smoke_routing_modes

覆盖点：
- 默认顺序：即使别的成员统计更快也不改变配置顺序；
- 最小首字节：优先用 ttfb 最短的成员；无样本成员先探索一次；
- 最大输出速度：优先用 speed 最高的成员；
- 只在「失败但从未成功」的成员排最后；
- 统计采集：非流式与流式各记一次样本，成功/失败/首字节/速度都能落库；
- 请求级错误（参数/模型名 4xx）不计入成员健康度；
- 重置统计后路由回到「先探索」状态。
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="routing-modes-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
db.init_db()

from app.services.proxy import (flow as flow_bus, member_stats, pool, routing,  # noqa: E402
                                service)

UID = "u-routing"


def seed() -> str:
    db.create_user("routing", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute("SELECT id FROM users WHERE username='routing'").fetchone()["id"]
    for pf in ("workbuddy", "trae"):
        db.create_account(uid, pf, f"{pf}-1", "1", {"accessToken": "t"}, None)
    return uid


def fake_run_once(ok_platforms, *, delay=0.0, fail_kind=None):
    """替换 _run_once：只有 ok_platforms 里的平台成功。

    ``delay`` 用于制造首字节差异（模拟上游耗时）；``fail_kind`` 让失败
    带上指定的错误类别（默认 PLAN_LIMIT）。
    """
    async def _fake(platform, account, body, stream, model_meta=None, user_id=""):
        if delay:
            await asyncio.sleep(delay)
        if platform in ok_platforms:
            return {"ok": True,
                    "result": {"id": "x", "usage": {"prompt_tokens": 10,
                                                    "completion_tokens": 100}},
                    "ttfb_ms": delay * 1000}
        return {"ok": False, "kind": fail_kind or pool.ERR_PLAN_LIMIT,
                "error": f"{platform} 额度不足", "status": 429}
    return _fake


def fake_stream_run_once(ok_platforms, *, delay=0.0, body_text="x" * 400):
    """流式版本：返回一个异步生成器与 usage，模拟真实的首字节与输出。"""
    async def _gen():
        yield "data: {\"choices\":[{\"delta\":{\"content\":\"hello\"}}]}\n\n"
        yield "data: {\"choices\":[{\"delta\":{\"finish_reason\":\"stop\"}}],\"usage\":{\"completion_tokens\":100}}\n\n"
        yield "data: [DONE]\n\n"

    async def _fake(platform, account, body, stream, model_meta=None, user_id=""):
        if delay:
            await asyncio.sleep(delay)
        if platform in ok_platforms:
            if stream:
                account["_stream_usage"] = {"prompt_tokens": 5,
                                            "completion_tokens": 100}
                return {"ok": True, "stream": _gen(),
                        "ttfb_ms": max(1.0, delay * 1000)}
            return {"ok": True, "result": {"usage": {"completion_tokens": 100}},
                    "ttfb_ms": max(1.0, delay * 1000)}
        return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                "error": "额度不足", "status": 429}
    return _fake


async def drain_stream(out):
    n = 0
    async for _ in out["stream"]:
        n += 1
    return n


async def main():
    uid = seed()
    api_key = {"id": "k1", "name": "routing-key", "user_id": uid}
    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)
            print(f"  ✗ {msg}")
        else:
            print(f"  ✓ {msg}")

    eid = db.create_entry_model(uid, "router", routing_mode="ordered")
    m1 = db.add_entry_member(eid, uid, "workbuddy", "glm-5.2")
    m2 = db.add_entry_member(eid, uid, "trae", "DeepSeek-V4-Pro")
    routing.invalidate(uid)
    body = {"model": "router", "messages": [{"role": "user", "content": "hi"}]}

    async def call(stream=False):
        b = dict(body, stream=stream)
        out = await service.chat_completions(b, {}, api_key)
        if out.get("stream") is not None:
            await drain_stream(out)
        return out

    # ---- 1. 默认顺序：统计再快也不影响顺序 ----
    member_stats.note_result(uid, eid, m2, ok=True, ttfb_ms=5, speed_tps=999)
    member_stats.note_result(uid, eid, m1, ok=True, ttfb_ms=900, speed_tps=1)
    entry = routing.find_entry(uid, "router")
    stats = member_stats.snapshot(uid, eid, True)
    check(routing.routing_mode_of(entry) == routing.ROUTING_ORDERED,
          "新入口模型默认 ordered")
    order = [m["platform"] for m, _ in routing.order_members(entry, "", stats)]
    check(order == ["workbuddy", "trae"], f"顺序模式保持配置顺序（实际 {order}）")

    # ---- 2. 最小首字节：把最快成员排第一 ----
    check(routing.rank_by_stats(entry["members"], stats, routing.ROUTING_LATENCY)[0]["id"] == m2,
          "latency 排序：首字节更短的成员排第一")
    check(routing.rank_by_stats(entry["members"], stats, routing.ROUTING_SPEED)[0]["id"] == m2,
          "speed 排序：输出速度更高的成员排第一")
    # 反过来造一组统计，确认不是偶然
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, m1, ok=True, ttfb_ms=20, speed_tps=500)
    member_stats.note_result(uid, eid, m2, ok=True, ttfb_ms=800, speed_tps=10)
    stats = member_stats.snapshot(uid, eid, True)
    check(routing.rank_by_stats(entry["members"], stats, routing.ROUTING_LATENCY)[0]["id"] == m1,
          "latency 排序随统计变化")
    check(routing.rank_by_stats(entry["members"], stats, routing.ROUTING_SPEED)[0]["id"] == m1,
          "speed 排序随统计变化")

    # ---- 3. 端到端：latency 模式先打最快的 workbuddy ----
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_LATENCY)
    routing.invalidate(uid)
    seen = []

    async def recording(platform, account, b, stream, model_meta=None, user_id=""):
        seen.append(platform)
        return await fake_run_once({"workbuddy", "trae"})(platform, account, b, stream)

    service._run_once = recording
    await call()
    check(seen and seen[0] == "workbuddy", f"latency 模式先试最快成员（实际 {seen[:1]}）")
    flows_src = []
    # 日志的 route_source 标注首选来源
    logs = [l for l in db.list_proxy_logs(uid, 20) if l["model"] == "router"]
    flows_src = [l["route_source"] for l in logs if l["status"] == "ok"]
    check(routing.ROUTE_LATENCY in flows_src,
          f"日志标注 latency 来源（实际 {flows_src[:3]}）")

    # ---- 4. 端到端：speed 模式 ----
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, m1, ok=True, ttfb_ms=500, speed_tps=2)
    member_stats.note_result(uid, eid, m2, ok=True, ttfb_ms=600, speed_tps=900)
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_SPEED)
    routing.invalidate(uid)
    seen.clear()
    await call()
    check(seen and seen[0] == "trae", f"speed 模式先试输出最快的成员（实际 {seen[:1]}）")

    # ---- 5. 「失败但从未成功」的成员排最后 ----
    member_stats.reset(eid, uid)
    member_stats.note_result(uid, eid, m1, ok=False, error="boom")
    member_stats.note_result(uid, eid, m2, ok=True, ttfb_ms=900, speed_tps=1)
    stats = member_stats.snapshot(uid, eid, True)
    rank = routing.rank_by_stats(entry["members"], stats, routing.ROUTING_LATENCY)
    check(rank[0]["id"] == m2 and rank[-1]["id"] == m1,
          "失败且从未成功的成员排最后，即使它没有有效样本")

    # ---- 6. 统计采集：非流式成功 ----
    member_stats.reset(eid, uid)
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_ORDERED)
    routing.invalidate(uid)
    service._run_once = fake_run_once({"workbuddy"}, delay=0.02)
    await call()
    s1 = member_stats.snapshot(uid, eid, True).get(m1) or {}
    check(s1.get("attempts") == 1 and s1.get("success") == 1,
          f"非流式成功计入 attempts/success（实际 {s1.get('attempts')}/{s1.get('success')}）")
    check((s1.get("ttfb_ms") or 0) >= 10, f"非流式记录首字节/耗时（实际 {s1.get('ttfb_ms')}ms）")
    check((s1.get("speed_tps") or 0) > 0, f"非流式按 usage 计算输出速度（实际 {s1.get('speed_tps')}）")

    # ---- 7. 统计采集：流式成功 ----
    member_stats.reset(eid, uid)
    service._run_once = fake_stream_run_once({"workbuddy"})
    await call(stream=True)
    s1 = member_stats.snapshot(uid, eid, True).get(m1) or {}
    check(s1.get("attempts") == 1 and s1.get("success") == 1,
          "流式成功计入 attempts/success")
    check((s1.get("speed_tps") or 0) > 0, f"流式按 usage 计算输出速度（实际 {s1.get('speed_tps')}）")

    # ---- 8. 统计采集：账号级失败 ----
    member_stats.reset(eid, uid)
    service._run_once = fake_run_once(set())
    try:
        await call()
    except service.ProxyError:
        pass
    s1 = member_stats.snapshot(uid, eid, True).get(m1) or {}
    check(s1.get("failure", 0) >= 1, f"账号级失败计入 failure（实际 {s1.get('failure')}）")
    check(bool(s1.get("last_error")), "失败时记录最近错误")

    # ---- 9. 请求级错误不污染成员健康度 ----
    member_stats.reset(eid, uid)
    service._run_once = fake_run_once(set(), fail_kind=pool.ERR_CLIENT)
    try:
        await call()
    except service.ProxyError:
        pass
    s1 = member_stats.snapshot(uid, eid, True).get(m1) or {}
    check(s1.get("failure", 0) == 0, "请求级错误（4xx 参数/模型名）不计入成员失败")

    # ---- 10. 冷启动：无样本成员轮流被探测（关键：否则永远学不出数据）----
    member_stats.reset(eid, uid)
    routing.forget_entry(eid)
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_LATENCY)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    stats0 = member_stats.snapshot(uid, eid, True)
    first = routing.order_members(entry, "", stats0)
    check(first[0][1] == routing.ROUTE_LATENCY_PROBE,
          f"冷启动首个成员标 latency_probe（实际 {first[0][1]}）")
    check({m["id"] for m, _ in first} == {m1, m2}, "冷启动仍包含全部成员")
    # 轮询：两条互不相同的请求应探测不同成员（不是每条都打同一个）
    second = routing.order_members(entry, "", stats0)
    check(first[0][0]["id"] != second[0][0]["id"],
          f"冷启动轮询到不同成员（{first[0][0]['id']} / {second[0][0]['id']}）")

    # 采到样本的成员不再被探测，剩下的成员继续被探测
    member_stats.note_result(uid, eid, first[0][0]["id"], ok=True, ttfb_ms=100)
    stats1 = member_stats.snapshot(uid, eid, True)
    third = routing.order_members(entry, "", stats1)
    check(third[0][1] == routing.ROUTE_LATENCY_PROBE,
          "还有一个成员没样本 → 继续探测它")
    check(third[0][0]["id"] != first[0][0]["id"], "已采样成员不再被优先探测")
    member_stats.note_result(uid, eid, third[0][0]["id"], ok=True, ttfb_ms=500)
    stats2 = member_stats.snapshot(uid, eid, True)
    final = routing.order_members(entry, "", stats2)
    check(final[0][1] == routing.ROUTE_LATENCY,
          f"全部成员都有样本 → 转为实测排序（实际 {final[0][1]}）")
    check(final[0][0]["id"] == first[0][0]["id"],
          "实测排序把首字节更短的成员排第一")

    # 请求级错误（stop）会把该成员从探测队列临时移除
    member_stats.reset(eid, uid)
    routing.forget_entry(eid)
    routing.mark_probe_failed(eid, m1)
    order_after_fail = routing.order_members(
        entry, "", member_stats.snapshot(uid, eid, True))
    check(order_after_fail[0][0]["id"] == m2,
          "探测遇到请求级错误的成员被临时跳过")
    routing.forget_entry(eid)

    # ---- 10b. 无样本成员先探索：探索后样本生效 ----
    member_stats.reset(eid, uid)
    routing.forget_entry(eid)
    entry = routing.find_entry(uid, "router")
    ordered = routing.order_members(entry, "", member_stats.snapshot(uid, eid, True))
    check([m["id"] for m, _ in ordered] == [m1, m2],
          "冷启动按配置顺序稳定探测")
    member_stats.note_result(uid, eid, m2, ok=True, ttfb_ms=1)
    member_stats.note_result(uid, eid, m1, ok=True, ttfb_ms=100)
    ordered2 = routing.order_members(entry, "", member_stats.snapshot(uid, eid, True))
    check(ordered2[0][0]["id"] == m2, "出现样本后按样本排序")
    routing.forget_entry(eid)

    # ---- 11. 重置统计 ----
    member_stats.reset(eid, uid)
    empty = member_stats.snapshot(uid, eid, True)
    check(not empty or all(not v["attempts"] for v in empty.values()),
          "重置后统计清空")

    # ---- 12. 粘性模式仍然固定命中 ----
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_STICKY)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    key = routing.session_sticky_key("", body)
    o1 = [m["id"] for m, _ in routing.order_members(entry, key)]
    o2 = [m["id"] for m, _ in routing.order_members(entry, key)]
    check(o1 == o2 and o1[0] in (m1, m2) and o1[1] in (m1, m2),
          "粘性模式同一会话顺序稳定且包含全部成员")

    # ---- 13. 旧数据兼容：只设 sticky=1、routing_mode 为默认值时按粘性处理 ----
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_ORDERED, sticky=1)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    check(routing.routing_mode_of(entry) == routing.ROUTING_STICKY,
          "旧 sticky=1 数据在 ordered 缺省下仍按粘性处理")

    # ---- 14. 统计落库：重启（清内存）后仍能读到 ----
    member_stats.reset(eid, uid)
    service._run_once = fake_run_once({"workbuddy"}, delay=0.01)
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_ORDERED, sticky=0)
    routing.invalidate(uid)
    await call()
    member_stats._CACHE.clear()
    member_stats._LOADED.clear()
    persisted = member_stats.snapshot(uid, eid, True).get(m1) or {}
    check(persisted.get("success") == 1, "统计已落库，清内存后可读回")

    print()
    if failures:
        print(f"FAILED: {len(failures)} 项")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
