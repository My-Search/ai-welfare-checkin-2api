"""聚合路由冒烟：顺序（纯故障转移）/ 粘性（加权哈希）+ 成员统计展示。

运行：python -m tests.smoke_routing_modes

覆盖点：
- 路由方式：ordered / sticky / health（健康值）；
- 顺序模式：永远从第一个成员开始，失败按配置顺序换下一个，权重不影响顺序；
- 粘性模式：同一会话顺序稳定，权重越大越容易命中；
- 旧 latency / speed 数据回落为 ordered，旧 sticky=1 仍按粘性；
- 成员统计仍会记录（成功 / 失败 / 首字节 / 速度 / 超时负样本），仅供展示。
"""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="routing-modes-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
db.init_db()

from app.services.proxy import member_stats, pool, routing, service  # noqa: E402

UID = "u-routing"


def seed() -> str:
    db.create_user("routing", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute("SELECT id FROM users WHERE username='routing'").fetchone()["id"]
    for pf in ("workbuddy", "trae"):
        db.create_account(uid, pf, f"{pf}-1", "1", {"accessToken": "t"}, None)
    return uid


def fake_run_once(ok_platforms, *, delay=0.0, usage=True):
    """替换 _run_once：只有 ok_platforms 里的平台成功。"""
    async def _fake(platform, account, body, stream, model_meta=None, user_id="",
                    model=""):
        if delay:
            await asyncio.sleep(delay)
        if platform in ok_platforms:
            if usage:
                result = {"id": "x", "usage": {"prompt_tokens": 10,
                                               "completion_tokens": 100}}
            else:
                result = {"choices": [{"message": {"role": "assistant",
                                                   "content": "x" * 400}}]}
            return {"ok": True, "result": result,
                    "ttfb_ms": max(1.0, delay * 1000)}
        return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                "error": f"{platform} 额度不足", "status": 429}
    return _fake


async def call(api_key, model):
    return await service.chat_completions(
        {"model": model, "messages": [{"role": "user", "content": "hi"}]},
        {}, api_key)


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

    # ---- 1. 路由方式：顺序 / 粘性 / 健康值 ----
    check(routing.ROUTING_MODES
          == (routing.ROUTING_ORDERED, routing.ROUTING_STICKY, routing.ROUTING_HEALTH),
          f"路由方式为 ordered / sticky / health（实际 {routing.ROUTING_MODES}）")

    eid = db.create_entry_model(uid, "router", routing_mode="ordered")
    m1 = db.add_entry_member(eid, uid, "workbuddy", "glm-5.2")
    m2 = db.add_entry_member(eid, uid, "trae", "DeepSeek-V4-Pro")
    m3 = db.add_entry_member(eid, uid, "workbuddy", "hy3")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    check(routing.routing_mode_of(entry) == routing.ROUTING_ORDERED,
          "新入口模型默认 ordered")

    # ---- 2. 顺序模式：纯故障转移，永远从第一个成员开始 ----
    firsts = [routing.order_members(entry)[0][0]["id"] for _ in range(6)]
    check(firsts == [m1] * 6,
          f"顺序模式每次都先试第一个成员（实际 {firsts}）")
    order = [m["id"] for m, _ in routing.order_members(entry)]
    check(order == [m1, m2, m3],
          f"顺序模式成员顺序与配置一致（实际 {order}）")
    check(all(src == "" for _, src in routing.order_members(entry)),
          "顺序模式 route_source 为空")

    # ---- 3. 权重不影响顺序模式 ----
    db.update_entry_member(m1, uid, weight=3)
    db.update_entry_member(m3, uid, weight=99)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    order = [m["id"] for m, _ in routing.order_members(entry)]
    check(order == [m1, m2, m3],
          f"顺序模式不受权重影响，仍是纯故障转移（实际 {order}）")
    db.update_entry_member(m1, uid, weight=1)
    db.update_entry_member(m3, uid, weight=1)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")

    # ---- 5. 粘性：同一会话稳定 + 加权哈希 ----
    db.update_entry_model(eid, uid, routing_mode=routing.ROUTING_STICKY)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    body = {"messages": [{"role": "user", "content": "同一个会话的第一句话"}]}
    key = routing.session_sticky_key("", body)
    o1 = routing.order_members(entry, key)
    o2 = routing.order_members(entry, key)
    check([m["id"] for m, _ in o1] == [m["id"] for m, _ in o2],
          "同一会话粘性顺序稳定")
    check(o1[0][1] == routing.ROUTE_STICKY
          and all(s == routing.ROUTE_STICKY_FALLBACK for _, s in o1[1:]),
          "粘性顺序标注 sticky / sticky_fallback")

    db.update_entry_member(m1, uid, weight=9)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "router")
    wins = 0
    for i in range(300):
        k = routing.session_sticky_key(
            "", {"messages": [{"role": "user", "content": f"会话 {i}"}]})
        if routing.sticky_pick(entry["members"], k)["id"] == m1:
            wins += 1
    check(wins > 200, f"粘性权重 9:1:1 → 高权重成员命中明显更多（实际 {wins}/300）")
    db.update_entry_member(m1, uid, weight=1)
    routing.invalidate(uid)

    # ---- 6. 旧数据兼容 ----
    check(routing.routing_mode_of({"routing_mode": "latency"}) == routing.ROUTING_ORDERED,
          "旧 latency 数据回落为 ordered")
    check(routing.routing_mode_of({"routing_mode": "speed"}) == routing.ROUTING_ORDERED,
          "旧 speed 数据回落为 ordered")
    check(routing.routing_mode_of({"routing_mode": "ordered", "sticky": 1})
          == routing.ROUTING_STICKY,
          "旧 sticky=1 数据仍按粘性处理")

    # ---- 7. 成员统计仍可用（仅供展示）----
    eid2 = db.create_entry_model(uid, "stats", routing_mode=routing.ROUTING_ORDERED)
    s1 = db.add_entry_member(eid2, uid, "workbuddy", "glm-5.2")
    routing.invalidate(uid)

    member_stats.reset(eid2, uid)
    service._run_once = fake_run_once({"workbuddy"}, delay=0.02)
    await call(api_key, "stats")
    st = member_stats.snapshot(uid, eid2, True).get(s1) or {}
    check(st.get("attempts") == 1 and st.get("success") == 1,
          f"非流式成功计入 attempts/success（实际 {st.get('attempts')}/{st.get('success')}）")
    check(st.get("ttfb_samples") == 1 and st.get("speed_samples") == 1,
          "成功同时记录首字节与速度样本")

    # 无 usage：按文本量估算速度
    member_stats.reset(eid2, uid)
    service._run_once = fake_run_once({"workbuddy"}, usage=False)
    await call(api_key, "stats")
    st = member_stats.snapshot(uid, eid2, True).get(s1) or {}
    check(st.get("speed_samples") == 1 and (st.get("speed_tps") or 0) > 0,
          f"非流式无 usage 时按文本量估算速度（实际 {st.get('speed_tps')}）")

    # 超时：失败 + 0 速度负样本
    member_stats.reset(eid2, uid)

    async def timeout_once(platform, account, b, stream, model_meta=None,
                           user_id="", model=""):
        return {"ok": False, "kind": pool.ERR_SERVER,
                "error": "ReadTimeout('timed out')", "status": 502,
                "elapsed_ms": 5000}

    service._run_once = timeout_once
    try:
        await call(api_key, "stats")
    except service.ProxyError:
        pass
    st = member_stats.snapshot(uid, eid2, True).get(s1) or {}
    check(st.get("failure") == 1 and st.get("speed_samples") == 1
          and st.get("speed_tps") == 0.0,
          f"超时记 0 速度负样本（实际 {st.get('speed_tps')} / {st.get('speed_samples')}）")

    # 重置后统计清空
    member_stats.reset(eid2, uid)
    st = member_stats.snapshot(uid, eid2, True)
    check(not st or all(not v["attempts"] for v in st.values()),
          "重置后统计清空")

    # ---- 8. 并发测活：可用 / 不可用 / 无可用账号 ----
    eid3 = db.create_entry_model(uid, "probe", routing_mode=routing.ROUTING_ORDERED)
    p1 = db.add_entry_member(eid3, uid, "workbuddy", "glm-5.2")
    p2 = db.add_entry_member(eid3, uid, "trae", "DeepSeek-V4-Pro")
    p3 = db.add_entry_member(eid3, uid, "officeace", "glm-5.3")
    routing.invalidate(uid)
    entry3 = routing.find_entry(uid, "probe")
    state = {"active": 0, "peak": 0}

    async def probe_run(platform, account, b, stream, model_meta=None,
                        user_id="", model=""):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.05)
        state["active"] -= 1
        if platform == "workbuddy":
            return {"ok": True, "result": {"usage": {"completion_tokens": 1}},
                    "ttfb_ms": 50}
        return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                "error": "额度不足", "status": 429}

    service._run_once = probe_run
    started = time.monotonic()
    res = await service.test_entry_members(entry3, uid)
    elapsed = time.monotonic() - started
    by_id = {r["member_id"]: r for r in res["results"]}
    check(by_id[p1]["ok"] and by_id[p1]["status"] == "available",
          f"测活：workbuddy 可用（实际 {by_id[p1].get('status')}）")
    check(not by_id[p2]["ok"] and by_id[p2]["status"] == "unavailable",
          f"测活：trae 不可用（实际 {by_id[p2].get('status')}）")
    check(by_id[p3]["status"] == "no_account",
          f"测活：无账号平台标 no_account（实际 {by_id[p3].get('status')}）")
    check(res["available"] == 1 and res["total"] == 3,
          f"测活汇总 1/3 可用（实际 {res['available']}/{res['total']}）")
    check(state["peak"] >= 2, f"测活是并发的（峰值并发 {state['peak']}）")
    check(elapsed < 0.30, f"并发测活总耗时不应串行累加（实际 {elapsed:.2f}s）")

    # ---- 9. 平台熔断：成员直接跳过，不空跑同平台其它模型 ----
    eid4 = db.create_entry_model(uid, "circuit", routing_mode=routing.ROUTING_ORDERED)
    c1 = db.add_entry_member(eid4, uid, "workbuddy", "glm-5.2")
    c2 = db.add_entry_member(eid4, uid, "workbuddy", "hy3")
    c3 = db.add_entry_member(eid4, uid, "trae", "DeepSeek-V4-Pro")
    routing.invalidate(uid)
    with pool._lock:
        e = pool._entry(
            db.list_accounts(uid)[0]["id"], pool.CH_SOLO)
        e["until"] = time.time() + 3600
        e["kind"] = pool.ERR_PLAN_LIMIT
        e["reason"] = "额度已用尽"
    entry4 = routing.find_entry(uid, "circuit")
    availability = pool.member_availability_map(uid, entry4["members"])
    check(availability[c1]["state"] == pool.PLATFORM_CIRCUIT_OPEN
          and availability[c2]["state"] == pool.PLATFORM_CIRCUIT_OPEN,
          "平台下账号全不可用 → 该平台各成员模型状态熔断")
    order = [m["id"] for m, _ in routing.order_members(
        entry4, availability=availability)]
    check(order == [c3],
          f"熔断成员在排序前被跳过（实际 {order}）")

    # account 的 name 与平台一致，直接记录 name 即可断言真实发往上游的平台
    upstream_calls: list[str] = []
    fake_upstream = fake_run_once({"trae"})

    async def recording(platform, account, b, stream, model_meta=None,
                        user_id="", model=""):
        upstream_calls.append(platform)
        return await fake_upstream(platform, account, b, stream, model_meta, user_id)

    service._run_once = recording
    out = await call(api_key, "circuit")
    check(out.get("result") is not None and upstream_calls == ["trae"],
          f"请求直接落到未熔断平台（实际上游调用 {upstream_calls}）")

    # 所有启用成员所在平台都熔断：明确 503，而不是误报没有成员
    db.update_entry_member(c3, uid, enabled=0)
    routing.invalidate(uid)
    try:
        await call(api_key, "circuit")
        check(False, "全部平台熔断应抛 ProxyError")
    except service.ProxyError as e:
        check(e.status == 503 and e.code == "no_healthy_account",
              f"全部平台熔断 → 503 no_healthy_account（实际 {e.status} {e.code}）")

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
