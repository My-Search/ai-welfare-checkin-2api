"""聚合路由失败重试冒烟：任何成员失败都无视并继续下一个可用成员，调用端无失败感知。

运行：python -m tests.smoke_entry_failover

覆盖点（对齐参考实现 my-ai-api 的候选循环 + BuildRequestWithContext）：
- 请求级错误（400/404）：不再整单失败，跳过该成员继续下一个成员；
- 流式中途失败（业务错误帧 / 网络异常）：已输出正文拼进上下文，
  下一个成员「接着写」，客户端收到一条连续 SSE 流（无错误帧、有 [DONE]）；
- 空响应（零 chunk）：视为失败换下一个成员，不再把空回复发给客户端；
- 账号级风控（restricted）：不放大到**同平台**其它成员（跳过），其它平台
  照常继续；只剩同平台成员时整单仍报 429；
- 请求中熔断翻转：前面成员失败把平台打进熔断，同平台后续成员开跑前
  即时跳过（不空跑一次 pick）；
- 无总尝试预算：多个成员耗尽各自账号后，仍继续到后面的可用成员；
- 全部成员失败：客户端收到 OpenAI 风格错误事件 + [DONE]（而非悄悄断流）。
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="entry-failover-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["DB_PATH"] = str(TMP / "t.db")
os.environ["AUTHS_DIR"] = str(TMP / "auths")
os.environ["LOG_DIR"] = str(TMP / "logs")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, platforms  # noqa: E402
db.init_db()

from app.services.proxy import (  # noqa: E402
    flow as flow_bus, member_stats, pool, routing, service)

REAL_RUN_ONCE = service._run_once
UID = "u-failover"
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"  ✗ {msg}")
    else:
        print(f"  ✓ {msg}")


def seed() -> str:
    db.create_user("failover", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute("SELECT id FROM users WHERE username='failover'").fetchone()["id"]
    for pf in ("workbuddy", "trae"):
        db.create_account(uid, pf, f"{pf}-1", "1", {"accessToken": "t"}, None)
    return uid


def thaw(uid: str) -> None:
    """清掉该用户所有账号的冷却/禁用（用例间隔离：流中异常会打 ERR_SERVER
    短冷却，污染后续用例的账号选择）。"""
    with pool._lock:
        for a in db.list_accounts(uid):
            for channel in (pool.CH_SOLO, pool.CH_WORK):
                e = pool._entry(a["id"], channel)
                e["until"] = 0.0
                e["disabled"] = False
                e["fail_streak"] = 0
                e["err_count"] = 0
                e["err"] = 0
                e["kind"] = ""
                e["reason"] = ""
            # 模型级冷却也要清：用例间隔离必须与新状态机同粒度
            for store in pool._model_entries.values():
                for key in [k for k in store if k[0] == a["id"]]:
                    store.pop(key, None)


def chunk(content: str) -> str:
    return "data: " + json.dumps(
        {"choices": [{"delta": {"content": content}}]}, ensure_ascii=False) + "\n\n"


def make_stream(script: list, account: dict):
    """假成员流，契约与真实模块一致：正常结束补 [DONE]；业务错误先设
    ``_stream_error`` 再发错误帧 + [DONE]；("raise",) 模拟网络异常。"""
    async def gen():
        saw_done = False
        for kind, *rest in script:
            if kind == "c":
                yield chunk(rest[0])
            elif kind == "err":
                account["_stream_error"] = rest[0]
                yield "data: " + json.dumps({"error": {"message": rest[0]}}) + "\n\n"
                yield "data: [DONE]\n\n"
                saw_done = True
            else:
                raise RuntimeError("connection reset")
        if not saw_done:
            yield "data: [DONE]\n\n"
    return gen()


async def main():
    uid = seed()
    api_key = {"id": "k1", "name": "failover-key", "user_id": uid}
    eid = db.create_entry_model(uid, "agg", routing_mode="ordered")
    m1 = db.add_entry_member(eid, uid, "workbuddy", "glm-5.2")
    m2 = db.add_entry_member(eid, uid, "trae", "DeepSeek-V4-Pro")
    routing.invalidate(uid)

    calls: list[dict] = []

    def install(stream_scripts=None, non_stream=None):
        """替换 _run_once：按成员顺序回放假结果，记录每次收到的 body。

        流式脚本元素："fail_build"（建立失败）/ "empty"（空响应，对齐
        _run_once 的新契约：零 chunk 直接失败）/ 帧脚本列表。
        非流式列表元素：None（成功）/ 失败 outcome dict。
        """
        state = {"i": 0}

        async def fake(platform, account, body, stream, model_meta=None, user_id="",
                       model=""):
            i = state["i"]
            state["i"] += 1
            calls.append({"platform": platform, "model": body.get("model"),
                          "stream": stream, "messages": list(body.get("messages") or [])})
            if stream:
                script = stream_scripts[i]
                if script == "fail_build":
                    return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                            "error": "额度不足", "status": 429}
                if script == "empty":
                    return {"ok": False, "kind": pool.ERR_SERVER,
                            "error": "上游返回空响应", "status": 502}
                gen = make_stream(script, account)
                first = await gen.__anext__()  # 对齐 _run_once 的首 chunk 预取

                async def chained():
                    yield first
                    async for item in gen:
                        yield item

                return {"ok": True, "stream": chained(), "ttfb_ms": 5.0}
            outcome = non_stream[i]
            if outcome is None:
                return {"ok": True, "result": {"usage": {"completion_tokens": 3}},
                        "ttfb_ms": 5.0}
            return outcome

        service._run_once = fake

    async def call(stream=False, model="agg"):
        return await service.chat_completions(
            {"model": model, "messages": [{"role": "user", "content": "hi"}],
             "stream": stream}, {}, api_key)

    async def collect(gen):
        out = []
        async for item in gen:
            out.append(item)
        return out

    # ---- 1. 非流式：请求级错误（400）跳过成员，继续下一个 ----
    install(non_stream=[
        {"ok": False, "kind": pool.ERR_CLIENT, "error": "bad request",
         "status": 400, "stop": True, "attempts": 1},
        None,  # trae 成功
    ])
    calls.clear()
    out = await call()
    check(out.get("result") is not None,
          "非流式：成员 400 后跳过并成功（旧逻辑整单失败）")
    check([c["platform"] for c in calls] == ["workbuddy", "trae"],
          f"非流式：400 后继续尝试下一个成员（实际 {[c['platform'] for c in calls]}）")

    # ---- 2. 流式：流中业务错误（_stream_error）→ 拼上下文换成员续写 ----
    thaw(uid)
    install(stream_scripts=[
        [("c", "第一段"), ("err", "上游中途报错")],
        [("c", "第二段")],
    ])
    calls.clear()
    out = await call(stream=True)
    frames = await collect(out["stream"])
    text = "".join(frames)
    check("第一段" in text and "第二段" in text,
          "流式：失败成员已输出内容保留，续接成员内容继续")
    check(not any('"error"' in f for f in frames),
          "流式：错误帧不再转发给客户端")
    check(frames[-1] == "data: [DONE]\n\n", "流式：正常以 [DONE] 收尾")
    check(len(calls) == 2 and calls[1]["messages"][-1] == {
        "role": "assistant", "content": "第一段"},
          f"流式：已输出正文拼进下一个成员上下文（实际 {calls[1]['messages'][-1] if len(calls) > 1 else None}）")
    st = member_stats.snapshot(uid, eid, True)
    check((st.get(m1) or {}).get("failure") == 1,
          f"流式：流中失败计入成员统计（实际 {st.get(m1)}）")
    check((st.get(m2) or {}).get("success", 0) >= 1,
          f"流式：续接成员记成功样本（实际 {st.get(m2)}）")

    # ---- 3. 流式：网络异常中断 → 同样换成员续写 ----
    thaw(uid)
    install(stream_scripts=[
        [("c", "异常前"), ("raise",)],
        [("c", "异常后续")],
    ])
    calls.clear()
    out = await call(stream=True)
    frames = await collect(out["stream"])
    text = "".join(frames)
    check("异常前" in text and "异常后续" in text and frames[-1] == "data: [DONE]\n\n",
          "流式：异常中断不断流，换成员续写至完成")

    # ---- 4. 空响应（零 chunk）按失败处理 ----
    thaw(uid)
    install(stream_scripts=["empty", [("c", "空响应之后")]])
    calls.clear()
    out = await call(stream=True)
    frames = await collect(out["stream"])
    text = "".join(frames)
    check("空响应之后" in text and frames[-1] == "data: [DONE]\n\n",
          "流式：空响应成员被跳过，客户端拿到第二个成员的回复")

    # ---- 5. 风控（restricted）：不放大到同平台，其它平台继续（调用端无感知）----
    thaw(uid)
    install(non_stream=[
        {"ok": False, "kind": pool.ERR_RESTRICTED, "error": "unusual activity",
         "status": 403, "attempts": 1},
        None,
    ])
    calls.clear()
    out = await call()
    check(out.get("result") is not None,
          "风控：其它平台成员接手成功（不再整单 429）")
    check([c["platform"] for c in calls] == ["workbuddy", "trae"],
          f"风控：继续尝试其它平台成员（实际 {[c['platform'] for c in calls]}）")

    # ---- 5b. 风控只冷却该账号：同平台其它可用账号照常继续 ----
    thaw(uid)
    wb2 = db.create_account(uid, "workbuddy", "workbuddy-2", "2",
                            {"accessToken": "t"}, None)
    eid_same = db.create_entry_model(uid, "agg-same", routing_mode="ordered")
    db.add_entry_member(eid_same, uid, "workbuddy", "glm-a")
    routing.invalidate(uid)

    restricted_ids: set[str] = set()

    async def restricted_then_ok(platform, account, body, stream,
                                 model_meta=None, user_id="", model=""):
        calls.append({"platform": platform, "model": body.get("model")})
        if not restricted_ids:
            restricted_ids.add(account["id"])
            # 对齐真实 _run_once：风控只冷却这一个账号，平台其它账号不受影响
            pool.note_error(account["id"], pool.ERR_RESTRICTED,
                            channel=pool.CH_SOLO, platform=platform,
                            user_id=user_id, model=model)
            return {"ok": False, "kind": pool.ERR_RESTRICTED,
                    "error": "unusual activity", "status": 403, "attempts": 1}
        return {"ok": True, "result": {"usage": {"completion_tokens": 3}},
                "ttfb_ms": 5.0}

    service._run_once = restricted_then_ok
    calls.clear()
    out = await call(model="agg-same")
    check(out.get("result") is not None,
          "风控只冷却该账号：同平台其它账号接手成功")
    check(len(calls) == 2 and all(c["platform"] == "workbuddy" for c in calls),
          f"风控不放大到平台：同平台第二个账号被尝试（实际 {[c['platform'] for c in calls]}）")
    db.delete_account(wb2, uid)  # 后续用例回到「单账号平台」，避免多号放大尝试次数

    # ---- 6. 全部成员失败：客户端收到错误事件 + [DONE]，不断流 ----
    thaw(uid)
    install(stream_scripts=[
        [("c", "A"), ("err", "x1")],
        [("c", "B"), ("err", "x2")],
    ])
    calls.clear()
    before_ids = {f["id"] for f in flow_bus.snapshot(uid)}
    out = await call(stream=True)
    frames = await collect(out["stream"])
    check(frames[-1] == "data: [DONE]\n\n" and any('"error"' in f for f in frames),
          "流式：全失败时客户端收到错误事件 + [DONE]")
    new_flows = [f for f in flow_bus.snapshot(uid)
                 if f["id"] not in before_ids]
    check(len(new_flows) == 1 and new_flows[0].get("state") == "failed"
          and new_flows[0].get("ended"),
          f"流式：全失败后 flow 收尾为 failed（实际 "
          f"{[(f.get('state'), f.get('ended')) for f in new_flows]}）")

    # ---- 7. 请求中熔断翻转：成员失败把平台打进熔断，同平台后续成员即时跳过 ----
    thaw(uid)
    eid3 = db.create_entry_model(uid, "agg3", routing_mode="ordered")
    db.add_entry_member(eid3, uid, "workbuddy", "glm-x")
    db.add_entry_member(eid3, uid, "workbuddy", "glm-y")
    db.add_entry_member(eid3, uid, "trae", "deepseek-z")
    routing.invalidate(uid)

    async def cooling_fail_once(platform, account, body, stream,
                                model_meta=None, user_id="", model=""):
        calls.append({"platform": platform, "model": body.get("model")})
        if platform == "trae":
            return {"ok": True, "result": {"usage": {"completion_tokens": 3}},
                    "ttfb_ms": 5.0}
        # 对齐真实 _run_once：账号级风控把唯一账号打进 2h 冷却，平台熔断
        # （模型级 5xx 只冷却单个模型，不应误伤同平台其它模型）。
        pool.note_error(account["id"], pool.ERR_RESTRICTED,
                        channel=pool.CH_SOLO, platform=platform,
                        user_id=user_id, model=model)
        return {"ok": False, "kind": pool.ERR_RESTRICTED,
                "error": "unusual activity", "status": 403}

    service._run_once = cooling_fail_once
    calls.clear()
    out = await call(model="agg3")
    check(out.get("result") is not None,
          "熔断翻转：熔断平台的后续成员被跳过，其它平台接手成功")
    check([c["platform"] for c in calls] == ["workbuddy", "trae"],
          f"熔断翻转：同平台第二成员不再空跑（实际 {[c['platform'] for c in calls]}）")
    flow3 = next((f for f in flow_bus.snapshot(uid) if f.get("entry") == "agg3"),
                 {})
    states = [m.get("state") for m in (flow3.get("members") or [])]
    check(states == ["failed", "circuit_open", "ok"],
          f"熔断翻转：flow 槽位标注 failed/circuit_open/ok（实际 {states}）")

    # ---- 8. 无账号尝试上限：单成员试完该平台全部可用账号，仍继续后面成员 ----
    thaw(uid)
    for i in range(2, 9):  # workbuddy-1..8：8 个账号，旧上限 6 会漏试后两个
        db.create_account(uid, "workbuddy", f"workbuddy-{i}", "1",
                          {"accessToken": "t"}, None)
    eid4 = db.create_entry_model(uid, "agg4", routing_mode="ordered")
    db.add_entry_member(eid4, uid, "workbuddy", "glm-1")
    db.add_entry_member(eid4, uid, "workbuddy", "glm-2")
    db.add_entry_member(eid4, uid, "trae", "deepseek-9")
    routing.invalidate(uid)

    async def plan_limit_once(platform, account, body, stream,
                              model_meta=None, user_id="", model=""):
        calls.append({"platform": platform, "model": body.get("model")})
        if platform == "workbuddy":
            # 对齐真实 _run_once：额度不足让该账号进冷却，下一次选号自然换号
            pool.note_error(account["id"], pool.ERR_PLAN_LIMIT,
                            channel=pool.CH_SOLO, platform=platform,
                            user_id=user_id, model=model)
            return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                    "error": "额度不足", "status": 429}
        return {"ok": True, "result": {"usage": {"completion_tokens": 3}},
                "ttfb_ms": 5.0}

    service._run_once = plan_limit_once
    calls.clear()
    out = await call(model="agg4")
    check(out.get("result") is not None,
          "无账号上限：第一个成员全败后仍继续后面的成员")
    # 模型级冷却：两个 workbuddy 成员模型不同（glm-1 / glm-2），各自试完 8 个
    # 账号（一个成员的失败不影响另一个成员的模型），再继续到 trae。
    check([c["platform"] for c in calls] == ["workbuddy"] * 16 + ["trae"],
          f"无账号上限：每个成员各试完 8 个账号 + trae 成功"
          f"（实际 {[c['platform'] for c in calls]}）")

    # ---- 9. _run_once 真实路径：零 chunk 流映射为失败（空响应契约）----
    # （原用例打补丁的 service.MODULES 已被平台包迁移移除：直接替换 zen 平台的
    #   proxy.stream_chat 为零 chunk 生成器。）
    service._run_once = REAL_RUN_ONCE
    zen_proxy = platforms.get("opencode-zen").proxy

    async def _empty_stream(account, body, token):
        return
        yield  # pragma: no cover

    original_stream = zen_proxy.stream_chat
    zen_proxy.stream_chat = _empty_stream
    try:
        outcome = await service._run_once(
            "opencode-zen",
            {"_virtual": True, "id": "virtual:zen", "platform": "opencode-zen"},
            {"model": "x", "messages": []}, True)
    finally:
        zen_proxy.stream_chat = original_stream
    check(outcome.get("ok") is False and outcome.get("kind") == pool.ERR_SERVER
          and "空响应" in (outcome.get("error") or ""),
          f"_run_once：零 chunk 流按失败处理（实际 {outcome.get('ok')}/{outcome.get('kind')}）")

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
