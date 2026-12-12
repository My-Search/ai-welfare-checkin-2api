"""聚合路由冒烟：粘性 / 回退 / 直连 / 流向事件（用假上游，不打网络）。

运行：python -m tests.smoke_entries
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="entries-smoke-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
db.init_db()

from app.services.proxy import flow as flow_bus, pool, routing, service  # noqa: E402

UID = "u-smoke"


def seed():
    db.create_user("smoke", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute("SELECT id FROM users WHERE username='smoke'").fetchone()["id"]
    for pf in ("workbuddy", "trae"):
        db.create_account(uid, pf, f"{pf}-1", "1", {"accessToken": "t"}, None)
    return uid


def fake_run_once(ok_platforms, seen=None):
    """替换 _run_once：只有 ok_platforms 里的平台成功。

    ``seen`` 若给出列表，会追加每次真正发往上游的请求体，供断言改写结果。
    """
    async def _fake(platform, account, body, stream, model_meta=None, user_id="",
                    model=""):
        if seen is not None:
            seen.append(dict(body))
        if platform in ok_platforms:
            return {"ok": True, "result": {"id": "x", "usage": {"prompt_tokens": 1,
                                                               "completion_tokens": 2}}}
        return {"ok": False, "kind": pool.ERR_PLAN_LIMIT, "error": f"{platform} 额度不足",
                "status": 429}
    return _fake


def subscribe(uid):
    loop = asyncio.get_running_loop()
    sid, q = flow_bus.subscribe(uid, loop)
    return sid, q


def drain(q):
    """把已投递到队列的事件全部取出。

    事件经 ``loop.call_soon_threadsafe`` 投递，只有事件循环转一圈才会真正入队；
    调用方需先 ``await asyncio.sleep(0)``（见下方 ``collect``）。
    """
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def collect(q):
    await asyncio.sleep(0.02)
    return drain(q)


async def main():
    uid = seed()
    api_key = {"id": "k1", "name": "smoke-key", "user_id": uid}
    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)
            print(f"  ✗ {msg}")
        else:
            print(f"  ✓ {msg}")

    # ---- 1. 直连：成功 ----
    service._run_once = fake_run_once({"workbuddy"})
    sid, q = subscribe(uid)
    out = await service.chat_completions(
        {"model": "workbuddy/glm-5.2", "messages": [{"role": "user", "content": "hi"}]},
        {}, api_key)
    events = await collect(q)
    flow_bus.unsubscribe(sid)
    check(out.get("result") is not None, "直连成功返回 result")
    flows = [e["flow"] for e in events if e["event"] == "flow"]
    check(bool(flows) and flows[0]["mode"] == "direct", "直连发布 direct 流向")
    check(flows[-1]["state"] == "done", "直连结束后 state=done")

    # ---- 2. 入口模型：首个成员失败 → 回退到第二个成员 ----
    eid = db.create_entry_model(uid, "my-router", sticky=0)
    db.add_entry_member(eid, uid, "workbuddy", "glm-5.2")
    db.add_entry_member(eid, uid, "trae", "DeepSeek-V4-Pro")
    routing.invalidate(uid)
    service._run_once = fake_run_once({"trae"})
    sid, q = subscribe(uid)
    out = await service.chat_completions(
        {"model": "my-router", "messages": [{"role": "user", "content": "hi"}]},
        {}, api_key)
    events = await collect(q)
    flow_bus.unsubscribe(sid)
    check(out.get("result") is not None, "入口模型回退后成功")
    flows = [e["flow"] for e in events if e["event"] == "flow"]
    check(flows[0]["mode"] == "entry" and flows[0]["entry"] == "my-router",
          "入口模型发布 entry 流向")
    last = flows[-1]
    check([m["state"] for m in last["members"]] == ["failed", "ok"],
          f"成员状态为 failed→ok（实际 {[m['state'] for m in last['members']]}）")
    check(last["state"] == "done", "入口模型结束后 state=done")

    # ---- 3. 粘性：同一会话固定命中同一成员 ----
    db.update_entry_model(eid, uid, sticky=1)
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    check(bool(entry and entry["sticky"]), "粘性开关已落库")
    msgs = [{"role": "system", "content": "你是助手"},
            {"role": "user", "content": "同一个会话的第一句话"}]
    key1 = routing.session_sticky_key("", {"messages": msgs})
    key2 = routing.session_sticky_key("", {"messages": msgs + [
        {"role": "assistant", "content": "答"}, {"role": "user", "content": "追问"}]})
    check(key1 == key2, "同一会话后续轮次粘性 key 不变")
    order1 = [m["platform"] for m, _ in routing.order_members(entry, key1)]
    order2 = [m["platform"] for m, _ in routing.order_members(entry, key2)]
    check(order1 == order2, "同一会话成员顺序稳定")
    srcs = [s for _, s in routing.order_members(entry, key1)]
    check(srcs[0] == routing.ROUTE_STICKY and all(
        s == routing.ROUTE_STICKY_FALLBACK for s in srcs[1:]),
        "粘性顺序标注 sticky / sticky_fallback")
    other = routing.session_sticky_key("", {"messages": [{"role": "user", "content": "完全不同的会话"}]})
    check(other != key1, "不同会话粘性 key 不同")

    # ---- 4. 粘性回退：命中成员失败仍回退 ----
    service._run_once = fake_run_once({"trae"})
    sid, q = subscribe(uid)
    out = await service.chat_completions(
        {"model": "my-router", "messages": msgs}, {}, api_key)
    events = await collect(q)
    flow_bus.unsubscribe(sid)
    check(out.get("result") is not None, "粘性命中成员失败后回退成功")
    flows = [e["flow"] for e in events if e["event"] == "flow"]
    last = flows[-1]
    check(any(m["source"] == routing.ROUTE_STICKY_FALLBACK
              and m["state"] == "ok" for m in last["members"]),
          "回退成员被标注 sticky_fallback 且承接成功")

    # ---- 4b. 思考强度覆盖 ----
    # 纯函数层：三种模式 + 三种客户端写法
    seen: list[dict] = []
    db.update_entry_model(eid, uid, reasoning_effort="high", effort_mode="force")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    body = {"model": "my-router", "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "hi"}]}
    applied = routing.apply_effort_override(entry, body)
    check(applied == "high" and body.get("reasoning_effort") == "high",
          f"force 模式忽略请求强度并统一为 high（实际 {applied} / {body.get('reasoning_effort')}）")

    db.update_entry_model(eid, uid, effort_mode="fill")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    body = {"model": "my-router", "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "hi"}]}
    check(routing.apply_effort_override(entry, body) == ""
          and body["reasoning_effort"] == "low",
          "fill 模式保留客户端显式强度")
    body = {"model": "my-router", "messages": [{"role": "user", "content": "hi"}]}
    check(routing.apply_effort_override(entry, body) == "high"
          and body["reasoning_effort"] == "high",
          "fill 模式在客户端未指定时补上 high")

    db.update_entry_model(eid, uid, effort_mode="off")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    body = {"model": "my-router", "reasoning_effort": "low",
            "messages": [{"role": "user", "content": "hi"}]}
    check(routing.apply_effort_override(entry, body) == ""
          and body["reasoning_effort"] == "low",
          "off 模式完全不干预请求")

    # 其它写法也要被清掉，否则客户端会从 reasoning.effort / thinking 传回来
    db.update_entry_model(eid, uid, reasoning_effort="low", effort_mode="force")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    body = {"model": "my-router", "reasoning": {"effort": "max"},
            "thinking": {"type": "enabled", "budget_tokens": 32000},
            "messages": [{"role": "user", "content": "hi"}]}
    routing.apply_effort_override(entry, body)
    check(body.get("reasoning_effort") == "low"
          and "reasoning" not in body and "thinking" not in body,
          "force 模式清掉 reasoning / thinking 等其它强度写法")

    # none：关掉思考 → 不留下任何强度字段
    db.update_entry_model(eid, uid, reasoning_effort="none", effort_mode="force")
    routing.invalidate(uid)
    entry = routing.find_entry(uid, "my-router")
    body = {"model": "my-router", "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}]}
    routing.apply_effort_override(entry, body)
    check("reasoning_effort" not in body, "none 档位删除强度字段（等价关闭思考）")

    # 端到端：改写结果要真的落到发往上游的请求体里
    db.update_entry_model(eid, uid, reasoning_effort="high", effort_mode="force")
    routing.invalidate(uid)
    seen.clear()
    service._run_once = fake_run_once({"workbuddy"}, seen=seen)
    await service.chat_completions(
        {"model": "my-router", "reasoning_effort": "low",
         "messages": [{"role": "user", "content": "hi"}]}, {}, api_key)
    check(bool(seen) and seen[0].get("reasoning_effort") == "high",
          f"入口模型请求体里的强度被改写为 high（实际 {seen[0].get('reasoning_effort') if seen else None}）")

    # 直连不受入口模型配置影响
    seen.clear()
    await service.chat_completions(
        {"model": "workbuddy/glm-5.2", "reasoning_effort": "low",
         "messages": [{"role": "user", "content": "hi"}]}, {}, api_key)
    check(bool(seen) and seen[0].get("reasoning_effort") == "low",
          "直连请求的思考强度不被入口模型配置改写")
    db.update_entry_model(eid, uid, reasoning_effort=None, effort_mode="off")
    routing.invalidate(uid)

    # ---- 5. 全部失败 ----
    service._run_once = fake_run_once(set())
    try:
        await service.chat_completions({"model": "my-router",
                                        "messages": [{"role": "user", "content": "hi"}]},
                                       {}, api_key)
        check(False, "全部失败应抛 ProxyError")
    except service.ProxyError as e:
        check(e.status == 429 and e.code == "insufficient_quota",
              f"全部额度不足 → 429 insufficient_quota（实际 {e.status} {e.code}）")

    # ---- 6. 日志写入 route_source / member_model ----
    logs = db.list_proxy_logs(uid, 50)
    entry_logs = [l for l in logs if l["model"] == "my-router"]
    check(bool(entry_logs), "入口模型调用写入日志")
    ok_log = next((l for l in entry_logs if l["status"] == "ok"), None)
    check(bool(ok_log and ok_log["route_source"] in
               (routing.ROUTE_STICKY, routing.ROUTE_STICKY_FALLBACK)),
          f"日志带 route_source（实际 {ok_log and ok_log['route_source']}）")
    check(bool(ok_log and ok_log["member_model"]), "日志带实际成员模型名")

    # ---- 7. 模型清单包含入口模型 ----
    from app.routers import proxy_router
    models = proxy_router._model_list(uid)
    check(any(m["id"] == "my-router" for m in models), "/v1/models 含入口模型")

    # ---- 8. 停用入口模型 → 明确报「已停用」，且不再出现在模型清单里 ----
    db.update_entry_model(eid, uid, enabled=0)
    routing.invalidate(uid)
    try:
        await service.chat_completions({"model": "my-router",
                                        "messages": [{"role": "user", "content": "hi"}]},
                                       {}, api_key)
        check(False, "停用入口模型应抛 ProxyError")
    except service.ProxyError as e:
        check(e.code == "entry_disabled", "停用入口模型 → 明确报 entry_disabled")
    models = proxy_router._model_list(uid)
    check(not any(m["id"] == "my-router" for m in models),
          "停用后 /v1/models 不再列出该入口模型")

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
