"""聚合路由（入口模型）管理接口 + 实时流向 SSE（需登录，按用户隔离）。

入口模型把多个「平台/模型」聚合成一个对外模型名：客户端填入口模型名时，
反代按路由方式（顺序 / 粘性）决定成员顺序并失败回退。这里做配置 CRUD、
成员拖拽排序、成员统计读取与流向订阅；路由决策在
``services/proxy/routing.py`` 与 ``service.py``，统计采集在
``services/proxy/member_stats.py``（仅供展示，不参与路由）。
"""
import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from .. import db
from ..core.auth import require_user
from .. import platforms as platform_registry
from ..services import providers
from ..services.proxy import (catalog, entry_sync, flow as flow_bus,
                              member_stats, pool, routing, service)

router = APIRouter(prefix="/api/entries", dependencies=[Depends(require_user)])

# 测活并发保护：整入口（批量）与单成员各用一把「逻辑锁」，避免重复点击
# 把上游额度打空。批量测活期间不允许再单独测某个成员；单独测成员时也
# 不允许再发起批量测活（单成员之间互不影响）。
_TESTING: set[str] = set()
_TESTING_MEMBERS: set[str] = set()

# 对外模型名：不含 "/"（含 "/" 会被反代当成平台前缀直连），也不允许空白
_NAME_MAX = 64
_STRATEGIES = {routing.STRATEGY_FAILOVER}


def _validate_routing_mode(body: dict) -> str:
    """校验路由方式；兼容旧的 ``sticky`` 布尔字段与已下线的性能方式。

    新字段优先；只传 ``sticky`` 时映射为 sticky/ordered。v1.0.9 的
    ``latency`` / ``speed`` 已下线，旧客户端再传时按 ``ordered`` 处理，
    避免升级瞬间报 400。
    """
    raw = body.get("routing_mode")
    if raw is None or raw == "":
        return routing.ROUTING_STICKY if body.get("sticky") else routing.ROUTING_ORDERED
    mode = str(raw).strip().lower()
    if mode in routing.LEGACY_PERF_MODES:
        return routing.ROUTING_ORDERED
    if mode not in routing.ROUTING_MODES:
        raise HTTPException(
            400, f"不支持的路由方式：{raw}"
                 f"（可选 {' / '.join(routing.ROUTING_MODES)}）")
    return mode


def _validate_name(name: str, user_id: str, exclude_id: str = "") -> str:
    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "入口模型名不能为空")
    if len(name) > _NAME_MAX:
        raise HTTPException(400, f"入口模型名不能超过 {_NAME_MAX} 个字符")
    if "/" in name or any(c.isspace() for c in name):
        raise HTTPException(400, "入口模型名不能包含 / 或空白字符"
                                 "（含 / 会被当作平台前缀直连）")
    if platform_registry.resolve_alias(name) is not None:
        # 平台别名本身不带 / 也能直连（走默认平台逻辑），与入口模型同名会让
        # 「这次到底走入口模型还是平台」变得不可预测，直接禁掉。
        raise HTTPException(400, f"入口模型名不能与平台前缀同名：{name}")
    dup = db.find_entry_model_by_name(user_id, name)
    if dup and dup["id"] != exclude_id:
        raise HTTPException(409, "该入口模型名已存在")
    return name


def _validate_effort(body: dict) -> tuple[str, str]:
    """校验入口模型的思考强度覆盖配置，返回 (effort, mode)。

    两个字段是一体的：配了强度才有模式可选，没配强度时模式一律归 ``off``，
    避免库出现「配置了 force 但没有目标强度」这种无意义组合。
    """
    raw_level = body.get("reasoning_effort")
    effort = routing.normalize_effort(raw_level)
    if raw_level not in (None, "") and not effort:
        raise HTTPException(
            400, f"不支持的思考强度：{raw_level}"
                 f"（可选 {' / '.join(routing.EFFORT_LEVELS)}）")
    mode = str(body.get("effort_mode") or routing.EFFORT_OFF).strip().lower()
    if mode not in routing.EFFORT_MODES:
        raise HTTPException(400, f"不支持的覆盖模式：{mode}")
    if not effort:
        mode = routing.EFFORT_OFF
    return effort, mode


def _parse_platform_model(raw: str, user_id: str = "") -> tuple[str, str]:
    """把 ``平台/模型`` 拆成 (platform, model)，平台必须可识别。

    固定平台查别名表；未命中时尝试解析为该用户的自定义提供商路由前缀。
    """
    text = (raw or "").strip()
    prefix, sep, rest = text.partition("/")
    if not sep or not rest.strip():
        raise HTTPException(400, "成员格式应为 平台/模型，例如 workbuddy/glm-5.2")
    mapped = platform_registry.resolve_alias(prefix)
    platform = mapped.key if mapped else None
    if not platform and user_id:
        provider = providers.resolve_slug(user_id, prefix)
        if provider:
            platform = provider["platform"]
    if not platform:
        raise HTTPException(400, f"未知平台前缀：{prefix}")
    return platform, rest.strip()


def _member_view(m: dict, stat: dict | None = None,
                 availability: dict | None = None) -> dict:
    stats = stat or _empty_stats()
    return {
        "id": m["id"],
        "platform": m["platform"],
        "model": m["model"],
        "weight": m.get("weight") or 1,
        "sort_order": m.get("sort_order") or 0,
        "enabled": bool(m.get("enabled")),
        "label": f"{m['platform']}/{m['model']}",
        "stats": stats,
        "availability": availability or _empty_availability(
            m["platform"], m["model"]),
    }


def _empty_stats() -> dict:
    return {"attempts": 0, "success": 0, "failure": 0, "success_rate": None,
            "ttfb_samples": 0, "speed_samples": 0,
            "ttfb_ms": None, "speed_tps": None, "last_ttfb_ms": None,
            "last_speed_tps": None, "last_error": "", "last_at": None,
            "updated_at": None, "recent_samples": 0, "recent_success": 0,
            # 未采样成员的展示/排序默认值：成功率 100%、首字节 0ms、速度 0。
            "recent_success_rate": 1.0, "recent_ttfb_ms": 0.0,
            "recent_speed_tps": 0.0, "recent_ttfb_samples": 0,
            "recent_speed_samples": 0}


def _empty_availability(platform: str, model: str = "") -> dict:
    return {"platform": platform, "model": model,
            "state": pool.PLATFORM_AVAILABLE,
            "reason": "", "accounts": 0, "ready_accounts": 0,
            "cooldown_until": None}


def _entry_view(e: dict, stats: dict | None = None,
                with_stats: bool = True) -> dict:
    members = db.list_entry_members(e["id"], e["user_id"])
    availability = pool.member_availability_map(e["user_id"], members)
    mode = routing.routing_mode_of(e)
    return {
        "id": e["id"],
        "name": e["name"],
        "description": e.get("description") or "",
        "strategy": e.get("strategy") or routing.STRATEGY_FAILOVER,
        "routing_mode": mode,
        "sticky": mode == routing.ROUTING_STICKY,
        "enabled": bool(e.get("enabled")),
        "sort_order": e.get("sort_order") or 0,
        "reasoning_effort": e.get("reasoning_effort") or "",
        "effort_mode": e.get("effort_mode") or routing.EFFORT_OFF,
        "member_mode": e.get("member_mode") or entry_sync.MEMBER_MANUAL,
        "member_rules": e.get("member_rules") or "",
        "last_synced_at": e.get("last_synced_at"),
        "last_sync_summary": e.get("last_sync_summary") or "",
        "created_at": e.get("created_at"),
        "members": [
            _member_view(m,
                         (stats or {}).get(m["id"]) if with_stats else None,
                         availability.get(m["id"]))
            for m in members
        ],
    }


# ---------------------------------------------------------------------------
# 入口模型 CRUD
# ---------------------------------------------------------------------------
@router.get("")
async def list_entries(refresh: bool = False, user=Depends(require_user)):
    uid = user["id"]
    raw_entries = db.list_entry_models(uid)
    stats = await run_in_threadpool(member_stats.snapshot_all, uid)
    entries = [_entry_view(e, stats.get(e["id"]))
               for e in raw_entries]
    # 可用成员来源：该用户各平台真实/兜底模型清单（前端拖拽的「源」）。
    # 清单可能触发上游动态拉取（同步网络 IO），必须放线程池。
    if refresh:
        await run_in_threadpool(catalog.refresh_all, uid)
    catalog_groups = await run_in_threadpool(catalog.catalog_snapshot, uid)
    # 与「API 反代」页的可用模型块保持同一套信息：来源徽章（实时拉取/内置/
    # 拉取失败/默认列表）、更新时间、失败原因。
    sources = [{
        "platform": g["platform"],
        "label": g["label"],
        "source": g.get("source") or "",
        "fetched_at": g.get("fetched_at"),
        "error": g.get("error") or "",
        "models": g["models"],
    } for g in catalog_groups]
    return {"entries": entries, "sources": sources,
            "routing_modes": [{"value": v, "label": routing.ROUTING_LABELS[v]}
                              for v in routing.ROUTING_MODES]}


@router.post("")
async def create_entry(body: dict, user=Depends(require_user)):
    uid = user["id"]
    name = _validate_name(str(body.get("name") or ""), uid)
    strategy = str(body.get("strategy") or routing.STRATEGY_FAILOVER)
    if strategy not in _STRATEGIES:
        raise HTTPException(400, f"不支持的路由策略：{strategy}")
    mode = _validate_routing_mode(body)
    effort, effort_mode = _validate_effort(body)
    eid = db.create_entry_model(
        uid, name, str(body.get("description") or "")[:500], strategy,
        1 if mode == routing.ROUTING_STICKY else 0,
        0 if body.get("enabled") is False else 1,
        reasoning_effort=effort, effort_mode=effort_mode, routing_mode=mode)
    routing.invalidate(uid)
    return {"entry": await _entry_with_stats(eid, uid)}


@router.patch("/{eid}")
async def update_entry(eid: str, body: dict, user=Depends(require_user)):
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    fields: dict = {}
    if "name" in body:
        fields["name"] = _validate_name(str(body["name"] or ""), uid, eid)
    if "description" in body:
        fields["description"] = str(body["description"] or "")[:500]
    if "strategy" in body:
        strategy = str(body["strategy"] or routing.STRATEGY_FAILOVER)
        if strategy not in _STRATEGIES:
            raise HTTPException(400, f"不支持的路由策略：{strategy}")
        fields["strategy"] = strategy
    if "routing_mode" in body or "sticky" in body:
        mode = _validate_routing_mode(body)
        fields["routing_mode"] = mode
        # 兼容旧字段：sticky 列始终与路由方式保持一致，老代码/老库读到
        # sticky=1 仍然是粘性（读路径也会用 routing_mode 兜底）。
        fields["sticky"] = 1 if mode == routing.ROUTING_STICKY else 0
    if "enabled" in body:
        fields["enabled"] = 1 if body["enabled"] else 0
    if "reasoning_effort" in body or "effort_mode" in body:
        effort, effort_mode = _validate_effort(body)
        fields["reasoning_effort"] = effort or None
        fields["effort_mode"] = effort_mode
    if "member_mode" in body:
        mode = str(body["member_mode"] or "").strip().lower()
        if mode not in entry_sync.MEMBER_MODES:
            raise HTTPException(
                400, f"不支持的成员方式：{mode}"
                     f"（可选 {' / '.join(entry_sync.MEMBER_MODES)}）")
        fields["member_mode"] = mode
    if "member_rules" in body:
        try:
            fields["member_rules"] = entry_sync.validate_rules(
                str(body["member_rules"] or ""))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
    db.update_entry_model(eid, uid, **fields)
    routing.invalidate(uid)
    return {"entry": await _entry_with_stats(eid, uid)}


@router.delete("/{eid}")
async def delete_entry(eid: str, user=Depends(require_user)):
    uid = user["id"]
    if not db.get_entry_model(eid, uid):
        raise HTTPException(404, "入口模型不存在")
    db.delete_entry_model(eid, uid)
    member_stats.forget(eid)
    routing.invalidate(uid)
    return {"ok": True}


@router.post("/reorder")
async def reorder_entries(body: dict, user=Depends(require_user)):
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        raise HTTPException(400, "ids 应为数组")
    db.reorder_entry_models(user["id"], [str(x) for x in ids])
    routing.invalidate(user["id"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# 成员管理
# ---------------------------------------------------------------------------
async def _entry_with_stats(eid: str, uid: str) -> dict:
    """返回带成员统计的入口模型视图（统计可能刚更新，读前先落盘）。"""
    stats = await run_in_threadpool(member_stats.snapshot, uid, eid, True)
    return _entry_view(db.get_entry_model(eid, uid), stats)


def _assert_manual_member_mode(entry: dict) -> None:
    """规则方式下成员由同步接管，手动增删/排序一律拒绝。"""
    if (entry.get("member_mode") or entry_sync.MEMBER_MANUAL) == entry_sync.MEMBER_RULE:
        raise HTTPException(
            409, "当前为规则方式，成员由同步自动维护；如需手动调整请先切换到手动方式")


@router.post("/{eid}/members")
async def add_members(eid: str, body: dict, user=Depends(require_user)):
    """批量添加成员（一次可拖入多个模型）。"""
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    _assert_manual_member_mode(entry)
    raw_items = body.get("members")
    if raw_items is None:
        raw_items = [body]           # 也接受单个 {"platform","model"}
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(400, "members 不能为空")

    added, skipped = [], []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("ref") or "")
        if raw:
            platform, model = _parse_platform_model(raw, uid)
        else:
            platform = str(item.get("platform") or "").strip()
            model = str(item.get("model") or "").strip()
            if platform not in catalog.ALL_PLATFORMS \
                    and not providers.owns_platform(uid, platform):
                raise HTTPException(400, "成员需要合法的 platform 与 model")
            if not model:
                raise HTTPException(400, "成员需要合法的 platform 与 model")
        try:
            weight = max(1, int(item.get("weight") or 1))
        except (TypeError, ValueError):
            weight = 1
        existing = {f"{m['platform']}/{m['model']}"
                    for m in db.list_entry_members(eid, uid)}
        if f"{platform}/{model}" in existing:
            skipped.append(f"{platform}/{model}")
            continue
        db.add_entry_member(eid, uid, platform, model, weight=weight)
        added.append(f"{platform}/{model}")
    routing.invalidate(uid)
    return {"added": added, "skipped": skipped,
            "entry": await _entry_with_stats(eid, uid)}


@router.patch("/{eid}/members/{mid}")
async def update_member(eid: str, mid: str, body: dict,
                        user=Depends(require_user)):
    uid = user["id"]
    if not db.get_entry_model(eid, uid):
        raise HTTPException(404, "入口模型不存在")
    fields: dict = {}
    if "weight" in body:
        try:
            fields["weight"] = max(1, int(body["weight"] or 1))
        except (TypeError, ValueError):
            raise HTTPException(400, "权重应为整数")
    if "enabled" in body:
        fields["enabled"] = 1 if body["enabled"] else 0
    db.update_entry_member(mid, uid, **fields)
    routing.invalidate(uid)
    return {"entry": await _entry_with_stats(eid, uid)}


@router.delete("/{eid}/members/{mid}")
async def delete_member(eid: str, mid: str, user=Depends(require_user)):
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    _assert_manual_member_mode(entry)
    db.delete_entry_member(mid, uid)
    member_stats.forget(eid, mid)
    routing.invalidate(uid)
    return {"entry": await _entry_with_stats(eid, uid)}


@router.post("/{eid}/members/reorder")
async def reorder_members(eid: str, body: dict, user=Depends(require_user)):
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    _assert_manual_member_mode(entry)
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        raise HTTPException(400, "ids 应为数组")
    db.reorder_entry_members(eid, uid, [str(x) for x in ids])
    routing.invalidate(uid)
    return {"entry": await _entry_with_stats(eid, uid)}


@router.post("/{eid}/sync")
async def sync_members(eid: str, body: dict | None = None,
                       user=Depends(require_user)):
    """按规则立即同步成员（手动触发；``refresh`` 默认先拉一次模型清单）。

    同步是同步阻塞的目录拉取 + 成员重排，放线程池执行；同一入口的并发同步
    在 ``entry_sync`` 内串行。
    """
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    if (entry.get("member_mode") or entry_sync.MEMBER_MANUAL) != entry_sync.MEMBER_RULE:
        raise HTTPException(409, "当前为手动方式，不需要规则同步")
    refresh = True if body is None else bool(body.get("refresh", True))
    try:
        result = await run_in_threadpool(
            entry_sync.sync_entry, uid, eid, refresh=refresh)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"sync": result, "entry": await _entry_with_stats(eid, uid)}


@router.get("/{eid}/stats")
async def get_stats(eid: str, user=Depends(require_user)):
    """成员性能与平台可用性快照（成员行自动刷新用）。"""
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    members = db.list_entry_members(eid, uid)
    stats, availability = await asyncio.gather(
        run_in_threadpool(member_stats.snapshot, uid, eid, True),
        run_in_threadpool(pool.member_availability_map, uid, members),
    )
    return {"stats": stats, "availability": availability}


def _entry_test_busy(eid: str) -> bool:
    """该入口是否已有测活在跑（整入口批量或任一成员的单独测活）。"""
    if eid in _TESTING:
        return True
    prefix = f"{eid}/"
    return any(key.startswith(prefix) for key in _TESTING_MEMBERS)


@router.post("/{eid}/members/{mid}/test")
async def test_member(eid: str, mid: str, user=Depends(require_user)):
    """单独测活：只对该成员（含已停用）发一条最小请求，不消耗其它成员额度。

    与批量测活共用上游测试参数；单成员测试之间可并行，但同一入口的批量
    测活与单独测活互斥，避免同一条请求被打两遍。
    """
    uid = user["id"]
    if not db.get_entry_model(eid, uid):
        raise HTTPException(404, "入口模型不存在")
    member = next((m for m in db.list_entry_members(eid, uid)
                   if m["id"] == mid), None)
    if not member:
        raise HTTPException(404, "成员不存在")
    key = f"{eid}/{mid}"
    if eid in _TESTING or key in _TESTING_MEMBERS:
        raise HTTPException(429, "该入口模型正在测活中，请稍候")
    _TESTING_MEMBERS.add(key)
    try:
        result = await service.test_entry_member(member, uid)
    finally:
        _TESTING_MEMBERS.discard(key)
    return {"result": result}


@router.post("/{eid}/test")
async def test_members(eid: str, user=Depends(require_user)):
    """并发测活：对入口下全部成员（含已停用）并发发一条最小请求，快速看哪些可用。

    手动触发，会消耗少量上游额度。同一入口（整批或任一成员单独测活）同时
    只允许一轮测试。
    """
    uid = user["id"]
    entry = db.get_entry_model(eid, uid)
    if not entry:
        raise HTTPException(404, "入口模型不存在")
    entry["members"] = db.list_entry_members(eid, uid)
    if not entry["members"]:
        raise HTTPException(400, "没有成员")
    if _entry_test_busy(eid):
        raise HTTPException(429, "该入口模型正在测试中，请稍候")
    _TESTING.add(eid)
    try:
        return await service.test_entry_members(entry, uid)
    finally:
        _TESTING.discard(eid)


@router.post("/{eid}/stats/reset")
async def reset_stats(eid: str, body: dict | None = None,
                      user=Depends(require_user)):
    """清空成员统计：不传 member_id 清全部，传了只清该成员。"""
    uid = user["id"]
    if not db.get_entry_model(eid, uid):
        raise HTTPException(404, "入口模型不存在")
    mid = str((body or {}).get("member_id") or "").strip()
    member_stats.reset(eid, uid, mid)
    return {"entry": await _entry_with_stats(eid, uid)}


# ---------------------------------------------------------------------------
# 实时流向（SSE）
# ---------------------------------------------------------------------------
def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/flow/stream")
async def flow_stream(request: Request, user=Depends(require_user)):
    """订阅该用户的反代实时流向。

    连接建立时先补发仍在飞的请求快照，之后按事件推送。前端收到 ``end`` 后
    自己淡出；心跳注释帧（``: ping``）防止中间层断开空闲连接。
    """
    uid = user["id"]
    loop = asyncio.get_running_loop()
    sid, queue = flow_bus.subscribe(uid, loop)

    async def gen():
        try:
            yield _sse("snapshot", {"flows": flow_bus.snapshot(uid)})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield _sse(item["event"], item["flow"])
        finally:
            flow_bus.unsubscribe(sid)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    })
