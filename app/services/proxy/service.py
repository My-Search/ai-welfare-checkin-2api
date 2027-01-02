"""反代编排：入口模型（聚合路由）与公开入口。

单账号执行见 ``dispatch``，记账/投递见 ``delivery``，输出量估算见
``accounting``。本模块保留：入口模型成员的选择/门禁/续写、公开的
``chat_completions`` 与 ``embeddings``，以及两者共用的模型/通道策略。
"""
import asyncio
import json
import time

from ... import config
from . import catalog, flow as flow_bus, member_stats, pool, routing
from .accounting import (_chunk_content_text, _out_tokens, _short, _speed_tps,
                         _stream_text_chars)
from .delivery import _deliver, _failure_verdict, _log, _raise_all_failed
from .dispatch import (ProxyError, _channel_of, _is_work_model, _run_once,
                       _session_key)

def _attempt_key(platform: str, account: dict) -> str | tuple:
    """本次尝试的排除键：Trae 按 (账号, 通道) 粒度（另一通道仍可尝试）。"""
    if platform == "trae":
        return (account["id"], _channel_of(account))
    return account["id"]


def _apply_work_model_policy(body: dict, platform: str, model: str) -> tuple[str, str]:
    """显式 Work 模型的调度策略（对齐 trae2api handler）。

    - 无 tools：优先 Work 通道（返回 prefer_channel=work）；
    - 带 tools：Work 通道无法消费外部工具，把 ``-Official`` 对齐回裸模型，
      交由支持 function calling 的 SOLO 通道处理。
    返回 (model, prefer_channel)。
    """
    if platform != "trae" or not _is_work_model(model):
        return model, ""
    if body.get("tools"):
        if model.endswith("-Official"):
            model = model[: -len("-Official")]
        return model, ""
    return model, pool.CH_WORK


async def chat_completions(raw_body: dict, headers, api_key: dict | None = None):
    """反代主入口。

    返回 ``{"stream": async_gen}`` 或 ``{"result": dict}``；
    全部账号失败时抛 ProxyError。
    账号轮转只在 **API Key 所属用户** 的账号池内进行（多用户隔离）。

    模型名解析顺序：

    1. 不含 ``/`` 且命中**入口模型**（聚合路由）→ 按成员队列依次尝试；
    2. 含平台前缀（``workbuddy/x`` 等）→ 直连该平台模型；
    3. 其余（不含前缀且不是入口模型）→ 走默认平台，与改动前一致。
    """
    if not config.PROXY_ENABLED:
        raise ProxyError("反代功能未启用", status=403, code="proxy_disabled")

    if not api_key or not api_key.get("user_id"):
        # 无 Key（或旧库无归属）时无法确定账号归属，拒绝请求
        raise ProxyError("需要有效的 API Key", status=401, code="invalid_api_key")
    user_id = api_key["user_id"]

    body = dict(raw_body or {})
    stream = bool(body.get("stream"))
    requested = str(body.get("model") or "").strip()
    if not requested:
        raise ProxyError(
            "请求未指定模型：请在 model 字段填写模型名"
            "（可带平台前缀，例如 workbuddy-intl/deepseek-v4.1-flash）",
            status=400, code="invalid_request")

    session_key = _session_key(headers)
    key_id = api_key["id"] if api_key else None
    key_name = api_key["name"] if api_key else ""

    entry = routing.find_entry(user_id, requested) if "/" not in requested else None
    if entry:
        return await _chat_via_entry(entry, requested, body, stream, user_id,
                                     session_key, key_id, key_name)
    if "/" not in requested:
        # 名字对得上但被停用了：给出可执行的报错，别让用户以为模型名写错
        disabled = routing.find_entry_any(user_id, requested)
        if disabled:
            raise ProxyError(
                f"入口模型 {requested} 已停用（如需使用请在「聚合路由」页启用）",
                status=503, code="entry_disabled")

    platform, model = catalog.resolve_model(requested, user_id)
    if not model:
        raise ProxyError(
            "请求未指定模型：请在 model 字段填写模型名"
            "（可带平台前缀，例如 workbuddy-intl/deepseek-v4.1-flash）",
            status=400, code="invalid_request")
    model, prefer = _apply_work_model_policy(body, platform, model)
    body["model"] = model

    flow_rec = {
        "id": flow_bus.new_flow_id(),
        "model": requested,
        "entry": "",
        "mode": "direct",
        "platform": platform,
        "member_model": model,
        # 直连模式只有一个「成员」（就是被直连的模型），它的 model 留空，
        # 由前端展示账号名；route_source 空表示非粘性。
        "members": [{"platform": platform, "model": "", "weight": 1,
                     "state": "running", "tries": 0, "account": "", "note": "",
                     "source": ""}],
        "current": 0,
        "key_name": key_name,
        "state": "running",
        "started": time.time(),
    }
    flow_bus.publish(user_id, flow_rec)

    try:
        outcome = await _run_member(platform, model, prefer, body, stream,
                                    user_id, session_key, flow_rec)
        if outcome["ok"]:
            flow_rec["members"][0]["state"] = "ok"
            # 直连没有「入口模型 → 成员」这一层，member_model 留空（日志只记模型名）
            return _deliver(user_id, key_id, key_name, outcome, stream,
                            requested, "", "", flow_rec)

        flow_rec["members"][0]["state"] = "failed"
        return _raise_all_failed(user_id, key_id, key_name, outcome, stream,
                                 requested, "", "", flow_rec)
    except BaseException as e:
        # 兜底：任何未预料异常（含取消）都不能让已发布的 flow 滞留在 running；
        # 已经收尾的路径重复调用 finish 会被幂等忽略。
        flow_bus.finish(user_id, flow_rec, False,
                        _short(str(e) or type(e).__name__, 120))
        raise


def _member_ctx(flow_rec: dict, member: dict, body: dict) -> tuple[int, str, str]:
    """成员在 flow 槽位里的下标 + 按平台套用 Work 模型策略后的 (idx, model, prefer)。"""
    idx = next(
        i for i, m in enumerate(flow_rec["members"])
        if m["member_id"] == (member.get("id") or ""))
    model, prefer = _apply_work_model_policy(body, member["platform"],
                                             member["model"])
    return idx, model, prefer


def _member_running(flow_rec: dict, user_id: str, idx: int, platform: str,
                    model: str) -> None:
    """把 flow 的当前成员切到该成员并广播（两种路由路径共用）。"""
    flow_rec["current"] = idx
    flow_rec["platform"] = platform
    flow_rec["member_model"] = model
    flow_rec["members"][idx]["state"] = "running"
    flow_bus.publish(user_id, flow_rec)


def _gate_member(flow_rec: dict, user_id: str, idx: int, member: dict,
                 dirty_platforms: set[str], model: str = "") -> bool:
    """成员开跑前的即时门禁，返回 True 表示**跳过该成员**（槽位已标注并广播）。

    只有一种跳过：**熔断即时跳过**——请求内前面成员的失败可能已把该平台打进
    熔断（最后一个健康账号进冷却），同平台后续成员不必再空跑一次 ``pick``。
    只对本请求里**有成员失败过**的平台（``dirty_platforms``）重查，避免每个
    成员都打一次库；外因（并发请求）造成的翻转交给 ``pick`` 返回空自然跳过。

    - **风控不放大，但也不跳过同平台**：被风控的只是那个账号（已进 2h 冷却），
      同平台其它健康账号照常参与轮转（账号级信号不该变成平台级禁令）。
    - **并发满载不算不可用**：满载是暂态（账号健康、槽位被其它请求占着），
      满载成员照常尝试，``pick`` 会回落选一个满载账号硬打；这里不跳过。
    """
    platform = member["platform"]
    slot = flow_rec["members"][idx]
    if platform in dirty_platforms:
        fresh = (pool.platform_availability_map(user_id, {platform}, model=model)
                 .get(platform) or {})
        if fresh.get("state") == pool.PLATFORM_CIRCUIT_OPEN:
            slot["state"] = "circuit_open"
            slot["note"] = fresh.get("reason") or "平台熔断中"
            flow_bus.publish(user_id, flow_rec)
            return True
    return False


async def _chat_via_entry(entry: dict, requested: str, body: dict, stream: bool,
                          user_id: str, session_key: str, key_id, key_name):
    """入口模型路由：按路由方式给出成员顺序，依次尝试，任一成员成功即返回。

    - 顺序：严格按配置顺序从上到下，某个成员失败才换下一个；
    - 粘性：首个成员由会话哈希（加权）决定（``sticky`` 标注），其后成员为回退。

    **任何失败都无视并继续下一个可用成员**（调用端无失败感知），包括：
    账号轮转耗尽、请求级错误（4xx：换号不好但换平台/换模型可能好）、以及
    流式中途失败（流式由 ``_entry_stream`` 处理，已输出正文拼进上下文续写）。
    不设总尝试预算，也不设单成员账号上限：失败账号立刻进冷却，``pick`` 试完
    该平台当前所有可用账号后自然选不出号，真实上游尝试天然有界。被风控的
    账号只让自己进 2h 冷却，同平台其它账号照常继续（账号级信号不放大成平台级）。
    """
    mode = routing.routing_mode_of(entry)
    sticky = mode == routing.ROUTING_STICKY
    sticky_key = routing.session_sticky_key(session_key, body) if sticky else ""
    all_members = routing.enabled_members(entry)
    if not all_members:
        raise ProxyError(
            f"入口模型 {entry['name']} 没有可路由成员（请在聚合路由页添加并启用成员）",
            status=503, code="no_member")
    # 成员级可用性：按「平台 + 该成员模型」判定，某模型在所有账号上都
    # 冷却/不可用时只跳过这个成员，同平台其它模型仍可路由。
    availability = pool.member_availability_map(user_id, all_members)
    # 并发满载平台快照：非粘性模式把满载成员排到队尾（满载不是不可用，轮到
    # 它们时照常硬尝试；粘性模式不重排，严格按会话算出的顺序走）。
    overloaded = pool.platforms_overloaded(
        {m["platform"] for m in all_members}, user_id)
    ordered = routing.order_members(
        entry, sticky_key, availability=availability, overloaded=overloaded,
        user_id=user_id)
    if not ordered:
        reasons: list[str] = []
        for m in all_members:
            av = availability.get(m.get("id") or "") or {}
            if av.get("state") == pool.PLATFORM_CIRCUIT_OPEN:
                item = f"{m['platform']}/{m['model']}（{av.get('reason') or '无可用账号'}）"
                if item not in reasons:
                    reasons.append(item)
        message = "；".join(reasons[:4]) if reasons else "平台账号均不可用"
        message = f"入口模型 {entry['name']}：{message}"
        _log(user_id, key_id, key_name, None, requested, "error", stream,
             {"error": message}, routing.ROUTE_CIRCUIT_OPEN)
        raise ProxyError(message, status=503, code="no_healthy_account")

    # 思考强度覆盖：入口模型配置了就统一整个入口模型下的所有请求，
    # 请求侧传的强度按 effort_mode 决定是忽略还是保留。
    effort = routing.apply_effort_override(entry, body)
    source_by_member = {(m.get("id") or ""): src for m, src in ordered}
    first_member_id = ordered[0][0].get("id") or ""

    flow_rec = {
        "id": flow_bus.new_flow_id(),
        "model": requested,
        "entry": entry["name"],
        "entry_id": entry["id"],
        "mode": "entry",
        "routing_mode": mode,
        "routing_label": routing.ROUTING_LABELS.get(mode, mode),
        "sticky": sticky,
        "sticky_hit": bool(sticky and sticky_key),
        "effort": effort,
        "platform": "",
        "member_model": "",
        "members": [{
            "platform": m["platform"],
            "model": m["model"],
            "member_id": m.get("id") or "",
            "weight": m.get("weight") or 1,
            "state": ("circuit_open"
                      if (availability.get(m.get("id") or "") or {}).get("state")
                      == pool.PLATFORM_CIRCUIT_OPEN
                      else routing.STATE_OVERLOADED
                      if (m["platform"] in overloaded
                          and (m.get("id") or "") != first_member_id)
                      else "running"
                      if (m.get("id") or "") == first_member_id
                      else "waiting"),
            "tries": 0,
            "account": "",
            "note": ("平台并发已满，轮到后仍会尝试"
                     if m["platform"] in overloaded
                     and (m.get("id") or "") != first_member_id
                     else (availability.get(m.get("id") or "") or {}).get("reason") or ""),
            "source": (routing.ROUTE_CIRCUIT_OPEN
                       if (availability.get(m.get("id") or "") or {}).get("state")
                       == pool.PLATFORM_CIRCUIT_OPEN
                       else source_by_member.get(m.get("id") or "", "")),
        } for m in all_members],
        "current": 0,
        "key_name": key_name,
        "state": "running",
        "started": time.time(),
    }
    flow_bus.publish(user_id, flow_rec)

    if stream:
        return {"stream": _entry_stream(
            user_id, key_id, key_name, requested, entry, body, session_key,
            ordered, flow_rec)}

    last: dict | None = None
    last_source = ""
    # 请求内的即时门禁状态（见 _gate_member）：失败过的平台可能已翻转成熔断。
    # 并发满载不参与门禁——满载成员照常尝试（pick 会回落选一个满载账号）。
    dirty_platforms: set[str] = set()

    try:
        for member, source in ordered:
            idx, model, prefer = _member_ctx(flow_rec, member, body)
            member_id = member.get("id") or ""
            if _gate_member(flow_rec, user_id, idx, member, dirty_platforms, model):
                continue
            member_body = dict(body)
            member_body["model"] = model

            _member_running(flow_rec, user_id, idx, member["platform"], model)

            outcome = await _run_member(member["platform"], model, prefer,
                                        member_body, stream, user_id, session_key,
                                        flow_rec,
                                        member_index=idx, entry_id=entry["id"],
                                        member_id=member_id)
            last, last_source = outcome, source
            if outcome["ok"]:
                flow_rec["members"][idx]["state"] = "ok"
                return _deliver(user_id, key_id, key_name, outcome, stream,
                                requested, model, source, flow_rec,
                                entry_id=entry["id"], member_id=member_id,
                                ttfb_ms=outcome.get("ttfb_ms"))
            if outcome.get("no_account"):
                # 该成员模型当下没有可用账号：直接跳过，槽位标熔断且不计失败统计
                flow_rec["members"][idx]["state"] = "circuit_open"
                flow_rec["members"][idx]["note"] = _short(
                    outcome.get("error") or "无可用账号", 80)
                flow_bus.publish(user_id, flow_rec)
            else:
                flow_rec["members"][idx]["state"] = "failed"
            dirty_platforms.add(member["platform"])
            # 其余（含请求级错误 / 权益不足 / 风控）：跳过该成员继续下一个可用成员
            continue

        return _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                                 flow_rec.get("member_model") or requested,
                                 last_source, flow_rec)
    except BaseException as e:
        # 兜底：未预料异常（含取消）也必须收尾 flow；已收尾的路径幂等忽略。
        flow_bus.finish(user_id, flow_rec, False,
                        _short(str(e) or type(e).__name__, 120))
        raise


async def _entry_stream(user_id, key_id, key_name, requested, entry, body,
                        session_key, ordered, flow_rec):
    """聚合路由流式主循环：成员失败（含**流中失败**）不断开客户端。

    每个成员先按普通逻辑建立流（账号轮转、首 chunk 预取都在 ``_run_member`` /
    ``_run_once`` 里完成，建立失败自然换下一个成员）；拿到流后逐帧转发给客户端
    并累积正文。流中失败（模块异常或 ``_stream_error`` 业务错误帧）时：

    - 已转发的内容不撤回，错误帧 / [DONE] 不再转发给客户端；
    - 已输出正文追加为一条 assistant 消息拼进请求上下文，下一个成员「接着写」
      而不是重头写（对齐参考实现 BuildRequestWithContext）；
    - 客户端看到的是一条连续的 SSE 流。

    成员开跑前的即时跳过（同请求内熔断翻转）与非流式共用 ``_gate_member``；
    同样不设总尝试预算，只要下面还有可用成员就一直续写。

    全部成员失败：HTTP 头已发出、改不了状态码，发一帧 OpenAI 风格错误事件 +
    [DONE] 收尾。客户端主动断开则立即终止，不重试、不记成员统计。
    """
    entry_id = entry["id"]
    last: dict = {}
    last_source = ""
    acc_text: list[str] = []
    flow_ok = False
    interrupted = False
    reason = ""
    dirty_platforms: set[str] = set()

    try:
        for member, source in ordered:
            idx, model, prefer = _member_ctx(flow_rec, member, body)
            platform = member["platform"]
            member_id = member.get("id") or ""
            if _gate_member(flow_rec, user_id, idx, member, dirty_platforms, model):
                continue
            member_body = dict(body)
            member_body["model"] = model
            if acc_text:
                # 前一个成员流中失败已输出的正文拼进上下文：续写而非重写
                member_body["messages"] = [
                    *(body.get("messages") or []),
                    {"role": "assistant", "content": "".join(acc_text)},
                ]

            _member_running(flow_rec, user_id, idx, platform, model)

            outcome = await _run_member(platform, model, prefer, member_body,
                                        True, user_id, session_key,
                                        flow_rec,
                                        member_index=idx, entry_id=entry_id,
                                        member_id=member_id)

            if not outcome["ok"]:
                if outcome.get("no_account"):
                    flow_rec["members"][idx]["state"] = "circuit_open"
                    flow_rec["members"][idx]["note"] = _short(
                        outcome.get("error") or "无可用账号", 80)
                    flow_bus.publish(user_id, flow_rec)
                else:
                    flow_rec["members"][idx]["state"] = "failed"
                last, last_source = outcome, source
                dirty_platforms.add(platform)
                continue

            account = outcome["account"]
            started = time.monotonic()
            ok, error, chars = True, "", 0
            try:
                async for chunk in outcome["stream"]:
                    if account.get("_stream_error"):
                        # 模块在已输出内容后遇到业务错误：本帧起是错误帧 +
                        # [DONE]，不再转发；按成员失败处理。账号冷却模块已做，
                        # 这里不重复记账。
                        ok, error = False, str(account["_stream_error"])
                        break
                    chars += _stream_text_chars(chunk)
                    acc_text.append(_chunk_content_text(chunk))
                    yield chunk
            except (GeneratorExit, asyncio.CancelledError):
                interrupted = True
                await outcome["stream"].aclose()
                raise
            except Exception as e:  # 流中网络错误等：换下一个成员
                ok, error = False, f"{type(e).__name__}: {e}"

            if ok:
                flow_rec["members"][idx]["state"] = "ok"
                usage = account.get("_stream_usage") or {}
                _log(user_id, key_id, key_name, account, requested, "ok", True,
                     {"result": {"usage": usage}}, source, model)
                if member_id:
                    # 与 _logged_stream 同口径：usage 缺失按文本量估算，
                    # 速度只计生成阶段（计时起点在首 chunk 到手之后）。
                    tokens = _out_tokens(usage) or (chars // 4 if chars else 0)
                    member_stats.note_result(
                        user_id, entry_id, member_id, ok=True,
                        ttfb_ms=outcome.get("ttfb_ms"),
                        speed_tps=_speed_tps(
                            tokens, (time.monotonic() - started) * 1000))
                flow_ok = True
                return

            # 流中失败：成员统计 + 错误日志 + flow 槽位标注，续接下一个成员
            if not account.get("_stream_error"):
                # 异常类失败模块没有记账：按上游故障给账号短冷却（与 _run_once
                # 的异常处理同口径）；业务错误模块已自行冷却。
                pool.note_error(account["id"], pool.ERR_SERVER,
                                channel=_channel_of(account),
                                platform=platform, user_id=user_id,
                                model=model)
            if member_id:
                member_stats.note_result(user_id, entry_id, member_id, ok=False,
                                         error=_short(error, 200))
            flow_rec["members"][idx]["state"] = "failed"
            flow_rec["members"][idx]["note"] = _short(error, 80)
            flow_bus.publish(user_id, flow_rec)
            _log(user_id, key_id, key_name, account, requested, "error", True,
                 {"error": _short(error, 200)}, source, model)
            try:
                await outcome["stream"].aclose()
            except Exception:
                pass
            last, last_source = {
                "ok": False, "kind": "stream_interrupted", "error": error,
                "account": account, "platform": platform, "status": 502,
            }, source
            # 流中失败的账号已被模块/上面记入冷却，平台可能随之熔断：
            # 标记 dirty 让同平台后续成员走 _gate_member 即时跳过
            dirty_platforms.add(platform)

        # 全部成员失败：对客户端发一帧错误事件 + [DONE]（而非悄悄断流）
        reason, code, _status = _failure_verdict(last, user_id)
        last_account = last.get("account")
        _log(user_id, key_id, key_name, last_account, requested, "error", True,
             {"error": reason if not last_account else last.get("error", "")},
             last_source, flow_rec.get("member_model") or requested)
        payload = json.dumps({"error": {"message": reason, "type": "api_error",
                                        "code": code}}, ensure_ascii=False)
        yield f"data: {payload}\n\n"
        yield "data: [DONE]\n\n"
    finally:
        # 唯一收尾出口：成功 / 全部成员失败 / 客户端断开 / 意外异常都走这里，
        # 不能再靠分支自己置 finished 跳过 finally —— 漏一次就会让 flow 永远
        # 停在 running，被前端「聚合路由」算进并发数（失败越多并发越虚高）。
        if flow_ok or interrupted:
            # interrupted：客户端断开前已有内容流出，与 _logged_stream 口径一致
            # （不算成员失败），只把 flow 收尾，避免永远显示「进行中」。
            flow_bus.finish(user_id, flow_rec, True)
        else:
            flow_bus.finish(user_id, flow_rec, False,
                            reason or "服务内部错误")




async def _run_member(platform: str, model: str, prefer: str, body: dict,
                      stream: bool, user_id: str, session_key: str,
                      flow_rec: dict, member_index: int = 0,
                      entry_id: str = "", member_id: str = "") -> dict:
    """在一个成员（平台/模型）内轮转**当前所有可用账号**（不设次数上限）。

    返回 ``{"ok": bool, "attempts": n, "account": dict|None, ...}``；
    成功时携带 ``stream`` 或 ``result``，失败时携带 ``kind`` / ``error`` /
    ``stop``（请求级错误标记：成员内换号也不会好，故不再轮转账号，由上层
    跳过该成员继续重路由——换平台/换模型可能就好了）。

    循环终止条件只有两个：``pool.pick`` 再也选不出**当前可用**账号（该模型
    全部冷却 / 登录失效 / 停用），或命中了请求级错误。``tried`` 保证同一
    ``(账号, 通道)`` 只试一次，不会因并发满载回落而重复打同一个账号。

    ``entry_id``/``member_id`` 非空时，把账号级失败计入该成员的统计（请求级
    错误除外——那是请求本身的问题，不该拉低成员健康度）。成功样本由
    ``_deliver`` / ``_logged_stream`` 在拿到首字节与 usage 后再记。
    """
    model_meta = (catalog.cached_model_meta(user_id, platform, model)
                  if platform == "trae" else {})
    tried: set = set()
    last: dict = {"ok": False, "platform": platform, "kind": "",
                  "error": "", "account": None, "status": 502,
                  "elapsed_ms": 0.0, "model": model}

    n = 0
    while True:
        account = pool.pick(platform, session_key, user_id=user_id,
                            exclude=tried, prefer_channel=prefer, model=model)
        if not account:
            break
        attempt_key = _attempt_key(platform, account)
        if attempt_key in tried:
            # 防御：pick 的排除口径若与本函数的去重口径不一致，宁可提前收手，
            # 也不能无限重试同一个账号（会放大上游风控）。
            break
        tried.add(attempt_key)
        n += 1
        channel = _channel_of(account)
        last["account"] = account
        # 会话粘性：国际版把客户端会话标识派生成上游 X-Conversation-ID，
        # 同一会话多轮复用同一个 id（贴近官方客户端画像，见 workbuddy_intl）。
        account["_session_key"] = session_key
        if flow_rec is not None and flow_rec.get("members"):
            slot = flow_rec["members"][member_index]
            slot["tries"] = n
            slot["account"] = account.get("name") or ""
            flow_bus.publish(user_id, flow_rec)
        pool.acquire(account["id"], channel, platform)
        try:
            outcome = await _run_once(platform, account, body, stream, model_meta,
                                      user_id, model=model)
        finally:
            pool.release(account["id"], channel, platform)

        if outcome.get("ok"):
            pool.note_success(account["id"], channel, model=model)
            return {"ok": True, "attempts": n, "account": account,
                    "platform": platform, "model": model,
                    "stream": outcome.get("stream"),
                    "result": outcome.get("result"),
                    "ttfb_ms": outcome.get("ttfb_ms")}

        last.update({"ok": False, "platform": platform,
                     "kind": outcome.get("kind") or "",
                     "error": outcome.get("error") or "",
                     "status": outcome.get("status") or 502,
                     "elapsed_ms": outcome.get("elapsed_ms") or 0.0,
                     "model": model})
        if flow_rec is not None and flow_rec.get("members"):
            flow_rec["members"][member_index]["note"] = _short(
                outcome.get("error") or "", 80)
        # 请求本身被上游拒绝（如 4001 参数/模型名错误）：换号也不会好，
        # 也不计入成员健康度（不是成员的问题）
        if outcome.get("kind") in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
            last["stop"] = True
            _record_member_failure(user_id, entry_id, member_id, last,
                                   skip=True)
            return {**last, "attempts": n}
        # 其余（含权益不足 / 风控）：换号/换通道继续，直到没有可用账号
        continue

    if n == 0:
        # 「该平台下这个模型没有任何可用账号」：直接跳过该成员——不调用上游、
        # 不记成员失败样本（这不是成员健康问题，账号冷却到期后自然恢复）。
        last.update({"ok": False, "no_account": True,
                     "error": last.get("error") or "无可用账号（冷却中或未启用）"})
        last["attempts"] = 0
        return last
    _record_member_failure(user_id, entry_id, member_id, last)
    last["attempts"] = max(1, len(tried))
    return last


# 入口模型「并发测活」：手动触发，对每个成员（含已停用）发一条最小非流式请求，
# 快速判断哪些成员当前真的可用。会消耗少量上游额度，所以并发数、单成员超时
# 和每成员账号尝试数都保持克制。
TEST_MAX_TOKENS = 64
TEST_TIMEOUT_SECONDS = 30.0
TEST_MAX_ACCOUNTS = 2
TEST_CONCURRENCY = 6


async def test_entry_members(entry: dict, user_id: str) -> dict:
    """并发测试入口模型下全部成员（含已停用）的可用性。

    返回 ``{results, total, available}``；每个结果包含 ``member_id`` /
    ``platform`` / ``model`` / ``ok`` / ``status`` / ``latency_ms`` /
    ``account`` / ``error``。``status`` 为 ``available`` / ``unavailable`` /
    ``timeout`` / ``no_account``。
    """
    members = list(entry.get("members") or [])
    sem = asyncio.Semaphore(TEST_CONCURRENCY)

    async def one(member):
        async with sem:
            return await test_entry_member(member, user_id)

    results = await asyncio.gather(*(one(m) for m in members))
    return {"results": results, "total": len(results),
            "available": sum(1 for r in results if r.get("ok"))}


async def test_entry_member(member: dict, user_id: str) -> dict:
    """单独测试一个成员：最多换 ``TEST_MAX_ACCOUNTS`` 个账号，成功即返回。

    批量测活与成员行单独测活共用这一条路径，保证「全测」和「单测」的
    ``status`` / ``latency_ms`` / ``account`` 口径一致。
    """
    platform = member["platform"]
    mid = member.get("id") or ""
    body = {"model": member["model"],
            "messages": [{"role": "user", "content": "Reply with OK"}],
            "max_tokens": TEST_MAX_TOKENS, "stream": False}
    model, prefer = _apply_work_model_policy(body, platform, member["model"])
    body["model"] = model
    # 平台熔断按**成员自己的模型**判定：同平台可能有多个模型，只有本模型在
    # 所有账号上都被真实失败冷却时才算不可测。
    availability = pool.platform_availability_map(user_id, {platform},
                                                  model=model)
    if (availability.get(platform) or {}).get("state") == pool.PLATFORM_CIRCUIT_OPEN:
        reason = (availability.get(platform) or {}).get("reason") or "平台账号均不可用"
        return {"member_id": mid, "platform": platform, "model": model,
                "ok": False, "status": "circuit_open", "latency_ms": None,
                "account": "", "error": reason}
    model_meta = (catalog.cached_model_meta(user_id, platform, model)
                  if platform == "trae" else {})
    started = time.monotonic()
    tried: set = set()
    last: dict = {}
    last_account = ""
    for _ in range(TEST_MAX_ACCOUNTS):
        account = pool.pick(platform, "", user_id=user_id,
                            exclude=tried, prefer_channel=prefer, model=model)
        if not account:
            break
        channel = _channel_of(account)
        tried.add(_attempt_key(platform, account))
        last_account = account.get("name") or ""
        pool.acquire(account["id"], channel, platform)
        try:
            outcome = await asyncio.wait_for(
                _run_once(platform, account, body, False, model_meta, user_id,
                          model=model),
                timeout=TEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                            platform=platform, user_id=user_id, model=model)
            outcome = {"ok": False, "kind": "timeout",
                       "error": f"测试超时（{TEST_TIMEOUT_SECONDS:.0f}s）",
                       "status": 504}
        finally:
            pool.release(account["id"], channel, platform)
        if outcome.get("ok"):
            pool.note_success(account["id"], channel, model=model)
            latency = outcome.get("ttfb_ms")
            if latency is None:
                latency = (time.monotonic() - started) * 1000
            return {"member_id": mid, "platform": platform, "model": model,
                    "ok": True, "status": "available",
                    "latency_ms": round(latency, 1),
                    "account": last_account, "error": ""}
        last = outcome
        # 请求级错误换账号也没用，直接结束该成员的测试
        if outcome.get("kind") in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
            break
    elapsed = round((time.monotonic() - started) * 1000, 1)
    if not tried:
        return {"member_id": mid, "platform": platform, "model": model,
                "ok": False, "status": "no_account", "latency_ms": None,
                "account": "", "error": "没有可用账号（冷却中或未启用）"}
    status = "timeout" if last.get("kind") == "timeout" else "unavailable"
    return {"member_id": mid, "platform": platform, "model": model,
            "ok": False, "status": status, "latency_ms": elapsed,
            "account": last_account,
            "error": last.get("error") or last.get("kind") or "测试失败"}


# 上游超时的常见文案（httpx/httpcore/asyncio 与各平台自定义错误）。
_TIMEOUT_MARKERS = ("timeout", "timed out", "time out", "etimedout",
                    "readtimeout", "connecttimeout", "超时")


def _is_timeout_text(text: str) -> bool:
    lower = (text or "").lower()
    return any(marker in lower for marker in _TIMEOUT_MARKERS)


def _record_member_failure(user_id: str, entry_id: str, member_id: str,
                           last: dict, skip: bool = False) -> None:
    """一次**成员级**失败只记一次统计（不是每个账号一次）。

    路由方式关心的是「这个成员能否承接请求、有多快」，同一请求在成员内轮转
    多个账号属于内部细节；按账号记会把多账号平台的失败率放大数倍。请求级
    错误（参数/模型名）不算成员的问题（``skip=True``）。

    一个账号都没选到（该模型在该平台全部冷却/停用）时由 ``_run_member`` 直接
    标记 ``no_account`` 跳过，不经过这里，不污染成员健康样本。

    超时/挂起（错误文案带 timeout 等标记）额外记一次**负速度样本**：等待了
    ``elapsed_ms`` 却输出 0 token。否则一个偶尔成功、经常挂起的成员会一直
    保留漂亮的旧速度，性能路由无法把它降级。
    """
    if not (entry_id and member_id):
        return
    if skip:
        return
    if not last.get("account"):
        error = "无可用账号（冷却中或未启用）"
    else:
        error = last.get("error") or last.get("kind") or "成员内全部账号失败"
    timeout_ms = 0.0
    if last.get("account") and _is_timeout_text(error):
        try:
            timeout_ms = float(last.get("elapsed_ms") or 0)
        except (TypeError, ValueError):
            timeout_ms = 0.0
    member_stats.note_result(user_id, entry_id, member_id, ok=False,
                             timeout_ms=timeout_ms or None, error=error)


async def embeddings(raw_body: dict, api_key: dict | None = None):
    """反代 ``/v1/embeddings``（向量模型；仅自定义提供商支持）。

    对齐参考实现（my-ai-api relay.Embeddings）的**透传**语义：复用账号轮转 /
    冷却 / 熔断记号，但请求体原样转发——只把 ``model`` 改写成上游真实模型名，
    POST ``{base}/embeddings``；响应原样返回、``model`` 改回客户端请求的名字。
    Embeddings API 没有流式形态，恒为普通 JSON。固定平台（WorkBuddy 等）的
    上游没有向量端点，明确报错而不是当成 404 混在轮转里。
    """
    if not config.PROXY_ENABLED:
        raise ProxyError("反代功能未启用", status=403, code="proxy_disabled")
    if not api_key or not api_key.get("user_id"):
        raise ProxyError("需要有效的 API Key", status=401, code="invalid_api_key")
    user_id = api_key["user_id"]
    key_id = api_key["id"]
    key_name = api_key["name"]

    requested = str(raw_body.get("model") or "").strip()
    if not requested:
        raise ProxyError("请求未指定模型：请在 model 字段填写向量模型名"
                         "（可带前缀，例如 myrelay/text-embedding-x）",
                         status=400, code="invalid_request")
    platform, model = catalog.resolve_model(requested, user_id)
    if not model:
        raise ProxyError("请求未指定模型：请在 model 字段填写向量模型名",
                         status=400, code="invalid_request")
    if not platform.startswith("custom:"):
        raise ProxyError(
            f"向量模型（/v1/embeddings）仅自定义提供商支持（{platform} 的上游没有"
            "向量端点）；请在「自定义提供商」下使用", status=400, code="invalid_request")

    from ...clients.custom_provider import account_api_key, chat_base_url
    from .http import SHORT_TIMEOUT, get_client

    body = dict(raw_body or {})
    body["model"] = model
    tried: set = set()
    last: dict = {"ok": False, "platform": platform, "kind": "", "error": "",
                  "account": None, "status": 502, "model": model}
    while True:
        account = pool.pick(platform, "", user_id=user_id, exclude=tried,
                            model=model)
        if not account:
            break
        if account["id"] in tried:
            break
        tried.add(account["id"])
        last["account"] = account
        token = account_api_key(account.get("credentials"))
        if not token:
            pool.note_error(account["id"], pool.ERR_SESSION_DEAD,
                            platform=platform, user_id=user_id, model=model)
            last.update(kind=pool.ERR_SESSION_DEAD, error="账号缺少 API Key",
                        status=401)
            continue
        base = chat_base_url(str((account.get("_cred")
                                  or _safe_cred(account)).get("baseUrl") or ""))
        if not base:
            pool.note_error(account["id"], pool.ERR_SESSION_DEAD,
                            platform=platform, user_id=user_id, model=model)
            last.update(kind=pool.ERR_SESSION_DEAD, error="账号缺少 baseUrl",
                        status=401)
            continue
        pool.acquire(account["id"], pool.CH_SOLO, platform)
        started = time.monotonic()
        try:
            resp = await get_client().post(
                f"{base}/embeddings", json=body,
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {token}"},
                timeout=SHORT_TIMEOUT)
        except Exception as e:
            pool.note_error(account["id"], pool.ERR_SERVER,
                            platform=platform, user_id=user_id, model=model)
            last.update(kind=pool.ERR_SERVER, error=f"{type(e).__name__}: {e}",
                        status=502)
            continue
        finally:
            pool.release(account["id"], pool.CH_SOLO, platform)
        if resp.status_code == 200:
            pool.note_success(account["id"], model=model)
            try:
                data = resp.json()
            except ValueError as e:
                pool.note_error(account["id"], pool.ERR_SERVER,
                                platform=platform, user_id=user_id,
                                model=model)
                last.update(kind=pool.ERR_SERVER,
                            error=f"上游响应无法解析：{e}", status=502)
                continue
            if isinstance(data, dict):
                data["model"] = requested
            _log(user_id, key_id, key_name, account, requested, "ok", False,
                 {"result": data if isinstance(data, dict) else {"usage": {}}})
            return {"result": data}
        raw = resp.text
        kind = pool.classify(resp.status_code, raw, platform=platform)
        pool.note_error(account["id"], kind, platform=platform, user_id=user_id,
                        model=model)
        last.update(kind=kind, error=_short(raw), status=resp.status_code)

    return _raise_all_failed(user_id, key_id, key_name, last, False, requested,
                             "", "", flow_rec=None)


def _safe_cred(account: dict) -> dict:
    try:
        cred = json.loads(account.get("credentials") or "{}")
        return cred if isinstance(cred, dict) else {}
    except (ValueError, TypeError):
        return {}
