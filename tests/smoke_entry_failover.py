"""聚合路由失败重试冒烟：任何成员失败都跳过继续下一个，客户端连接不断开。

运行：python -m tests.smoke_entry_failover

覆盖点（对齐参考实现 my-ai-api 的候选循环 + BuildRequestWithContext）：
- 请求级错误（400/404）：不再整单失败，跳过该成员继续下一个成员；
- 流式中途失败（业务错误帧 / 网络异常）：已输出正文拼进上下文，
  下一个成员「接着写」，客户端收到一条连续 SSE 流（无错误帧、有 [DONE]）；
- 空响应（零 chunk）：视为失败换下一个成员，不再把空回复发给客户端；
- 账号级风控（restricted）：仍然立即停手，不把请求打向下一个成员；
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

from app import db  # noqa: E402
db.init_db()

from app.services.proxy import member_stats, pool, routing, service  # noqa: E402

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

        async def fake(platform, account, body, stream, model_meta=None, user_id=""):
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

    async def call(stream=False):
        return await service.chat_completions(
            {"model": "agg", "messages": [{"role": "user", "content": "hi"}],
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

    # ---- 5. 风控（restricted）仍立即停手 ----
    thaw(uid)
    install(non_stream=[
        {"ok": False, "kind": pool.ERR_RESTRICTED, "error": "unusual activity",
         "status": 403, "attempts": 1},
        None,
    ])
    calls.clear()
    try:
        await call()
        check(False, "风控：应抛 ProxyError")
    except service.ProxyError as e:
        check(e.status == 429 and e.code == "account_restricted",
              f"风控：立即停手并报 429（实际 {e.status} {e.code}）")
    check([c["platform"] for c in calls] == ["workbuddy"],
          f"风控：不继续打下一个成员（实际 {[c['platform'] for c in calls]}）")

    # ---- 6. 全部成员失败：客户端收到错误事件 + [DONE]，不断流 ----
    thaw(uid)
    install(stream_scripts=[
        [("c", "A"), ("err", "x1")],
        [("c", "B"), ("err", "x2")],
    ])
    calls.clear()
    out = await call(stream=True)
    frames = await collect(out["stream"])
    check(frames[-1] == "data: [DONE]\n\n" and any('"error"' in f for f in frames),
          "流式：全失败时客户端收到错误事件 + [DONE]")

    # ---- 7. _run_once 真实路径：零 chunk 流映射为失败（空响应契约）----
    service._run_once = REAL_RUN_ONCE

    class _Stub:
        class UpstreamError(Exception):
            pass

        @staticmethod
        async def stream_chat(account, body, token):
            return
            yield  # pragma: no cover

    original = service.MODULES.get("opencode-zen")
    service.MODULES["opencode-zen"] = _Stub
    try:
        outcome = await service._run_once(
            "opencode-zen",
            {"_virtual": True, "id": "virtual:zen", "platform": "opencode-zen"},
            {"model": "x", "messages": []}, True)
    finally:
        if original is not None:
            service.MODULES["opencode-zen"] = original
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
