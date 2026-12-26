"""聚合路由流向收尾回归：任何已发布的 flow 最终都必须离开 ``running``。

背景：``service._entry_stream`` 的「全部成员失败」分支曾先发错误事件 + [DONE]，
随后把 ``finished = True`` 跳过 ``finally``；但该分支漏了 ``flow_bus.finish``，
留下的 flow 永远停在 ``state="running"``。流式请求反复失败时，前端「聚合路由」
页把这些幽灵 flow 计进并发数（`入口模型 · N 并发` / `处理中 ×N`），显示远高于
真实在途请求数。

这里锁住根因修复后的不变量：
- ``_entry_stream`` 所有出口（成功 / 全失败 / 客户端断开 / 意外异常）都收尾；
- 非流式聚合路由的意外异常也收尾；
- ``finish`` 幂等，``publish``/``snapshot`` 回收过期 flow 时广播 ``remove``。
"""
import asyncio
import json
import time

import pytest

from app import config, db
from app.services.proxy import flow as flow_bus, pool, routing, service


def _reset_pool() -> None:
    with pool._lock:
        pool._entries.clear()
        pool._work_entries.clear()
        for store in pool._model_entries.values():
            store.clear()
        pool._affinity.clear()
        pool._in_use.clear()
        pool._platform_in_use.clear()


@pytest.fixture()
def env(monkeypatch, tmp_path):
    db.reset_connections()
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "AUTHS_DIR", tmp_path / "auths")
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    db.init_db()
    with flow_bus._lock:
        flow_bus._flows.clear()
        flow_bus._subs.clear()
    _reset_pool()
    yield
    with flow_bus._lock:
        flow_bus._flows.clear()
        flow_bus._subs.clear()
    _reset_pool()
    db.reset_connections()


def _seed_entry() -> tuple[str, str]:
    db.create_user("flow-finish", "x", is_admin=1)
    with db.db() as c:
        uid = c.execute(
            "SELECT id FROM users WHERE username='flow-finish'").fetchone()["id"]
    for pf in ("workbuddy", "trae"):
        db.create_account(uid, pf, f"{pf}-1", "1", {"accessToken": "t"}, None)
    eid = db.create_entry_model(uid, "agg", routing_mode="ordered")
    db.add_entry_member(eid, uid, "workbuddy", "glm-5.2")
    db.add_entry_member(eid, uid, "trae", "DeepSeek-V4-Pro")
    routing.invalidate(uid)
    return uid, eid


def _api_key(uid: str) -> dict:
    return {"id": "k1", "name": "flow-test", "user_id": uid}


def _chunk(text: str) -> str:
    return "data: " + json.dumps(
        {"choices": [{"delta": {"content": text}}]}, ensure_ascii=False) + "\n\n"


def _only_flow(uid: str) -> dict:
    snap = flow_bus.snapshot(uid)
    assert len(snap) == 1, snap
    return snap[0]


def test_entry_stream_all_failed_finishes_flow(env, monkeypatch):
    uid, _ = _seed_entry()

    async def fail_build(platform, account, body, stream, model_meta=None,
                         user_id="", model=""):
        return {"ok": False, "kind": pool.ERR_PLAN_LIMIT,
                "error": "额度不足", "status": 429}

    monkeypatch.setattr(service, "_run_once", fail_build)

    async def run():
        out = await service.chat_completions(
            {"model": "agg", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            {}, _api_key(uid))
        frames = [f async for f in out["stream"]]
        assert frames[-1] == "data: [DONE]\n\n"
        assert any('"error"' in f for f in frames)

    asyncio.run(run())
    flow = _only_flow(uid)
    assert flow["state"] == "failed", flow
    assert flow.get("ended") and flow.get("ok") is False, flow


async def _fake_stream_outcome():
    async def gen():
        yield _chunk("OK")
        yield "data: [DONE]\n\n"

    g = gen()
    first = await g.__anext__()

    async def chained():
        yield first
        async for item in g:
            yield item

    return {"ok": True, "stream": chained(), "ttfb_ms": 1.0}


def test_entry_stream_success_finishes_flow(env, monkeypatch):
    uid, _ = _seed_entry()

    async def ok_build(platform, account, body, stream, model_meta=None,
                       user_id="", model=""):
        return await _fake_stream_outcome()

    monkeypatch.setattr(service, "_run_once", ok_build)

    async def run():
        out = await service.chat_completions(
            {"model": "agg", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            {}, _api_key(uid))
        return [f async for f in out["stream"]]

    frames = asyncio.run(run())
    assert any("OK" in f for f in frames)
    assert frames[-1] == "data: [DONE]\n\n"
    flow = _only_flow(uid)
    assert flow["state"] == "done" and flow.get("ok") is True, flow
    assert not [f for f in flow_bus.snapshot(uid)
                if f.get("state") == "running"]


def test_entry_stream_client_abort_finishes_flow(env, monkeypatch):
    uid, _ = _seed_entry()

    async def ok_build(platform, account, body, stream, model_meta=None,
                       user_id="", model=""):
        return await _fake_stream_outcome()

    monkeypatch.setattr(service, "_run_once", ok_build)

    async def run():
        out = await service.chat_completions(
            {"model": "agg", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            {}, _api_key(uid))
        gen = out["stream"]
        first = await gen.__anext__()
        assert "OK" in first
        await gen.aclose()  # 模拟客户端拿到首段后断开

    asyncio.run(run())
    flow = _only_flow(uid)
    assert flow["state"] == "done" and flow.get("ended"), flow


def test_entry_stream_unexpected_error_finishes_flow(env, monkeypatch):
    uid, _ = _seed_entry()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "_run_member", boom)

    async def run():
        out = await service.chat_completions(
            {"model": "agg", "stream": True,
             "messages": [{"role": "user", "content": "hi"}]},
            {}, _api_key(uid))
        with pytest.raises(RuntimeError):
            async for _ in out["stream"]:
                pass

    asyncio.run(run())
    flow = _only_flow(uid)
    assert flow["state"] == "failed" and flow.get("ended"), flow
    assert flow.get("error"), flow
    assert not [f for f in flow_bus.snapshot(uid)
                if f.get("state") == "running"]


def test_entry_non_stream_unexpected_error_finishes_flow(env, monkeypatch):
    uid, _ = _seed_entry()

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "_run_member", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(service.chat_completions(
            {"model": "agg", "messages": [{"role": "user", "content": "hi"}]},
            {}, _api_key(uid)))
    flow = _only_flow(uid)
    assert flow["state"] == "failed" and flow.get("ended"), flow
    assert not [f for f in flow_bus.snapshot(uid)
                if f.get("state") == "running"]


def test_finish_is_idempotent_and_prune_broadcasts_remove(env):
    uid, _ = _seed_entry()
    flow = {"id": flow_bus.new_flow_id(), "mode": "entry", "entry_id": "e1",
            "state": "running", "started": time.time(), "members": []}
    flow_bus.publish(uid, flow)
    flow_bus.finish(uid, flow, True)
    ended = flow["ended"]
    flow_bus.finish(uid, flow, False, "迟到失败")
    assert flow["state"] == "done" and flow["ended"] == ended
    assert "error" not in flow

    async def run():
        loop = asyncio.get_running_loop()
        sid, queue = flow_bus.subscribe(uid, loop)
        try:
            old = {"id": flow_bus.new_flow_id(), "user_id": uid,
                   "mode": "entry", "entry_id": "e1", "state": "running",
                   "started": time.time() - 901, "members": []}
            with flow_bus._lock:
                flow_bus._flows[old["id"]] = old
            fresh = {"id": flow_bus.new_flow_id(), "mode": "entry",
                     "entry_id": "e1", "state": "running",
                     "started": time.time(), "members": []}
            flow_bus.publish(uid, fresh)
            await asyncio.sleep(0)
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
            remove_ids = [e["flow"]["id"] for e in events
                          if e["event"] == "remove"]
            assert old["id"] in remove_ids, events
            assert not [f for f in flow_bus.snapshot(uid)
                        if f["id"] == old["id"]]
        finally:
            flow_bus.unsubscribe(sid)

    asyncio.run(run())