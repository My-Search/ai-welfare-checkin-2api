"""反代编排：令牌准备、账号轮转、错误分类、日志记录。

**Trae 双通道**：``trae_solo``（通用积分）与 ``trae_work``（Work 积分）由
``pool.pick`` 返回的 ``account["_channel"]`` 决定——solo 失败/冷却时同一请求
可继续尝试该账号的 work 通道，对外表现为 work 积分与通用积分一样被透明消耗。
显式请求 Work 模型（``*-Official`` / 含 ``work``）时优先调度到 work 通道。

**聚合路由（入口模型）**：客户端填入口模型名时，请求先落到入口模型，再按成员
队列依次尝试（``routing.order_members``）；开启粘性的入口模型用会话哈希固定
首个成员，该成员失败后仍会回退到其余成员。直连 ``平台/模型`` 不经过入口模型。
两条路径都会向 ``flow`` 事件总线发布流向，供「聚合路由」页实时观测。
"""
import json
import time

from fastapi.concurrency import run_in_threadpool

from ... import config, db
from ..checkin_service import make_client
from ...clients.base import PlatformError
from . import (catalog, codebuddy, flow as flow_bus, openai_compat, pool,
               qoder_chat, routing, trae_solo, trae_work, zcode_chat, zen_chat)

# 单个成员的最大尝试次数（同一成员的多个账号轮转）
MAX_ATTEMPTS = 6
# 整条请求的总尝试上限：入口模型可能有多个成员，逐个成员 × 6 次会放大上游压力
TOTAL_MAX_ATTEMPTS = 12


class ProxyError(Exception):
    def __init__(self, message: str, status: int = 502, code: str = "api_error"):
        self.message = message
        self.status = status
        self.code = code
        super().__init__(message)


MODULES = {"workbuddy": codebuddy, "workbuddy-intl": codebuddy,
           "trae": trae_solo,
           "qoder": qoder_chat, "zcode": zcode_chat, "opencode-zen": zen_chat,
           "officeace": openai_compat, "raccoon": openai_compat,
           "autoclaw": openai_compat, "autoclaw-intl": openai_compat}


def _module_for(account: dict):
    """按平台 + 通道选上游模块；trae 的 work 通道走 trae_work。"""
    if account.get("platform") == "trae" and account.get("_channel") == pool.CH_WORK:
        return trae_work
    return MODULES[account["platform"]]


def _channel_of(account: dict) -> str:
    return account.get("_channel") or pool.CH_SOLO


def _is_work_model(model: str) -> bool:
    """是否 Work 专属模型（对齐 trae2api isWorkModel）：含 ``work`` 或 ``Flash-Official``。"""
    m = (model or "").lower()
    return "work" in m or "flash-official" in m


def _session_key(headers) -> str:
    for h in ("x-session-id", "x-conversation-id", "session-id"):
        v = headers.get(h)
        if v:
            return v
    return ""


def _prepare_account(account: dict):
    """构造客户端并确保 token 可用，返回 (client, access_token)。

    失败抛 ProxyError（session_dead）。

    ``access_token`` 取 ``client.primary_token()``：多数平台为 accessToken，
    Qoder 则为 deviceToken（由各自客户端实现返回）。
    """
    client = make_client(account)
    if not client.ensure_token():
        raise ProxyError("账号登录已失效", status=401, code="account_expired")
    token = client.primary_token()
    if not token:
        raise ProxyError("账号缺少鉴权 token", status=401, code="account_expired")
    return client, token


async def _run_once(platform: str, account: dict, body: dict, stream: bool,
                    model_meta: dict | None = None, user_id: str = ""):
    """对单个账号执行一次请求。返回 (成功?, 结果或上游异常信息)。

    流式时返回异步生成器；非流式返回 dict。失败时按账号所在通道写入冷却。
    ``model_meta`` 为该模型在目录缓存里的元信息（Trae MAX 模式判定用）。
    ``user_id`` 透传给 ``pool.note_error``：平台冷却消除模式非关闭时，
    需要在冷却发生的那一刻知道是哪个用户的账号池。
    """
    module = _module_for(account)
    channel = _channel_of(account)
    if account.get("_virtual"):
        # 无账号平台（OpenCode Zen）：无凭证可备，zen_chat 自行注入指纹，
        # 跳过 _prepare_account（make_client 会因 CLIENTS 无该平台而炸）。
        client, token = None, ""
    else:
        try:
            # _prepare_account 里 ensure_token 可能触发同步 token 刷新（urllib，
            # 上游超时长）：放线程池，避免阻塞事件循环影响其它所有请求。
            client, token = await run_in_threadpool(_prepare_account, account)
        except ProxyError as e:
            pool.note_error(account["id"], pool.ERR_SESSION_DEAD, channel=channel,
                            platform=platform, user_id=user_id)
            return {"ok": False, "kind": pool.ERR_SESSION_DEAD, "error": e.message,
                    "status": 401}

    # 供 trae_solo / trae_work 读取稳定设备指纹
    if client is not None:
        account["_cred"] = client.cred

    try:
        # 仅 trae_solo 接受 model_meta（MAX 模式参数依赖它）；其余模块签名不变
        extra = {"model_meta": model_meta} if module is trae_solo else {}
        if stream:
            gen = module.stream_chat(account, body, token, **extra)
            # 触发首个 chunk，以尽早捕获上游 HTTP 错误（如 401/内容过滤）
            first = await gen.__anext__()
            return {"ok": True, "stream": _chain(first, gen)}
        result = await module.collect_chat(account, body, token, **extra)
        return {"ok": True, "result": result}
    except StopAsyncIteration:
        return {"ok": True, "stream": _empty_stream()}
    except module.UpstreamError as e:
        kind = pool.classify(e.status, e.body)
        if account.get("_captcha_challenge") and kind == pool.ERR_SESSION_DEAD:
            # ZCode Plan 通道的 403 多为验证码挑战（无痕验证过期），不是凭证
            # 失效：硬禁用会让账号永久退出调度。按限流短冷却，等前端重新过码。
            account["_captcha_challenge"] = False
            kind = pool.ERR_SOFT_RATE
        if account.get("_virtual") and kind == pool.ERR_SESSION_DEAD:
            # 无账号平台无登录态：403 是指纹校验失败（上游策略变化），
            # 按限流短冷却重试；对客户端报 429 而非 account_expired。
            kind = pool.ERR_SOFT_RATE
        pool.note_error(account["id"], kind, channel=channel,
                        platform=platform, user_id=user_id)
        return {"ok": False, "kind": kind, "error": _short(e.body),
                "status": e.status if e.status >= 400 else 502}
    except PlatformError as e:
        pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                        platform=platform, user_id=user_id)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e), "status": 502}
    except Exception as e:  # 防御
        pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                        platform=platform, user_id=user_id)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e), "status": 502}


async def _chain(first, gen):
    yield first
    async for item in gen:
        yield item


async def _logged_stream(gen, user_id, key_id, key_name, account, model,
                         member_model="", route_source="", flow_rec=None):
    """包装流式生成器：流结束后按实际结果补写日志。

    流中途失败的场景（HTTP 200 已发出、无法换号）：模块把错误写入
    ``account["_stream_error"]``，这里记为 error 而不是 ok。
    客户端在首个内容前断开（没收到任何东西）也记为 error，避免"客户端拿到
    错误但日志是成功"。正常输出完的流则不因客户端提前停止读取而误报。
    """
    error = ""
    completed = False
    yield_count = 0
    try:
        async for item in gen:
            yield_count += 1
            yield item
        completed = True
    except Exception as e:  # 上游异常：先记日志，再让异常继续抛给下游
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        err = error or str(account.get("_stream_error") or "")
        if not err and not completed and yield_count == 0:
            err = "客户端在返回内容前断开"
        if err:
            _log(user_id, key_id, key_name, account, model, "error", True,
                 {"error": _short(err, 200)}, route_source, member_model)
            if flow_rec is not None:
                flow_bus.finish(user_id, flow_rec, False, _short(err, 120))
        else:
            usage = account.get("_stream_usage") or {}
            _log(user_id, key_id, key_name, account, model, "ok", True,
                 {"result": {"usage": usage}}, route_source, member_model)
            if flow_rec is not None:
                flow_bus.finish(user_id, flow_rec, True)


async def _empty_stream():
    yield "data: [DONE]\n\n"


def _short(text: str, n: int = 300) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text[:n]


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

    platform, model = catalog.resolve_model(requested)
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

    outcome = await _run_member(platform, model, prefer, body, stream, user_id,
                                session_key, MAX_ATTEMPTS, flow_rec)
    if outcome["ok"]:
        flow_rec["members"][0]["state"] = "ok"
        # 直连没有「入口模型 → 成员」这一层，member_model 留空（日志只记模型名）
        return _deliver(user_id, key_id, key_name, outcome, stream,
                        requested, "", "", flow_rec)

    flow_rec["members"][0]["state"] = "failed"
    return _raise_all_failed(user_id, key_id, key_name, outcome, stream,
                             requested, "", "", flow_rec)


async def _chat_via_entry(entry: dict, requested: str, body: dict, stream: bool,
                          user_id: str, session_key: str, key_id, key_name):
    """入口模型路由：按成员队列依次尝试，任一成员成功即返回。

    粘性开启时首个成员由会话哈希决定（``sticky`` 标注），其后成员为回退
    （``sticky_fallback`` 标注）；粘性只改变顺序，不改变「失败继续试」。
    """
    sticky = bool(entry.get("sticky"))
    sticky_key = routing.session_sticky_key(session_key, body) if sticky else ""
    ordered = routing.order_members(entry, sticky_key)
    if not ordered:
        raise ProxyError(
            f"入口模型 {entry['name']} 没有可路由成员（请在聚合路由页添加并启用成员）",
            status=503, code="no_member")

    # 思考强度覆盖：入口模型配置了就统一整个入口模型下的所有请求，
    # 请求侧传的强度按 effort_mode 决定是忽略还是保留。
    effort = routing.apply_effort_override(entry, body)

    flow_rec = {
        "id": flow_bus.new_flow_id(),
        "model": requested,
        "entry": entry["name"],
        "entry_id": entry["id"],
        "mode": "entry",
        "sticky": sticky,
        "sticky_hit": bool(sticky and sticky_key),
        "effort": effort,
        "platform": "",
        "member_model": "",
        "members": [{"platform": m["platform"], "model": m["model"],
                     "weight": m.get("weight") or 1, "state": "waiting",
                     "tries": 0, "account": "", "note": "", "source": src}
                    for m, src in ordered],
        "current": 0,
        "key_name": key_name,
        "state": "running",
        "started": time.time(),
    }
    flow_rec["members"][0]["state"] = "running"
    flow_bus.publish(user_id, flow_rec)

    budget = TOTAL_MAX_ATTEMPTS
    last: dict | None = None
    last_source = ""

    for idx, (member, source) in enumerate(ordered):
        platform = member["platform"]
        model = member["model"]
        model, prefer = _apply_work_model_policy(body, platform, model)
        member_body = dict(body)
        member_body["model"] = model

        flow_rec["current"] = idx
        flow_rec["platform"] = platform
        flow_rec["member_model"] = model
        flow_rec["members"][idx]["state"] = "running"
        flow_bus.publish(user_id, flow_rec)

        outcome = await _run_member(platform, model, prefer, member_body, stream,
                                    user_id, session_key, min(MAX_ATTEMPTS, budget),
                                    flow_rec, member_index=idx)
        budget -= max(1, outcome.get("attempts") or 1)
        last, last_source = outcome, source
        if outcome["ok"]:
            flow_rec["members"][idx]["state"] = "ok"
            return _deliver(user_id, key_id, key_name, outcome, stream,
                            requested, model, source, flow_rec)
        flow_rec["members"][idx]["state"] = "failed"
        if outcome.get("stop"):
            # 请求级错误（参数/模型名/路径）：换成员也不会好，直接收尾
            break
        if budget <= 0:
            break
        # 账号级风控（403 + 11140）：**立即停手**，不把同一条请求换到下一个号
        # 继续打。上游按设备指纹关联，一条请求遍历整个池子是「一封全封」的放大器
        # （参考实现 wb-proxy #422：7 个号在一次任务里全被限制）。该号已在
        # _run_once 里被 note_error 打进 2h 冷却，下一次请求自然落到别的账号。
        if outcome.get("kind") == pool.ERR_RESTRICTED:
            break
        # 其余（含权益不足）：换号/换通道继续
        continue

    return _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                             flow_rec.get("member_model") or requested,
                             last_source, flow_rec)


def _deliver(user_id, key_id, key_name, outcome, stream, requested, member_model,
             route_source, flow_rec=None):
    """把成功结果交给调用方：流式延后写日志，非流式立即写。"""
    account = outcome.get("account")
    if outcome.get("stream") is not None:
        return {"stream": _logged_stream(outcome["stream"], user_id, key_id,
                                         key_name, account, requested,
                                         member_model, route_source, flow_rec)}
    _log(user_id, key_id, key_name, account, requested, "ok", stream, outcome,
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, True)
    return {"result": outcome["result"]}


def _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                      member_model, route_source, flow_rec=None):
    """全部尝试失败：写错误日志并抛出带分类的 ProxyError。"""
    last = last or {}
    platform = last.get("platform") or ""
    reason = last.get("error") or "没有可用账号"
    last_kind = last.get("kind")
    last_account = last.get("account")
    if last_kind == pool.ERR_RESTRICTED:
        # 风控说明必须盖掉上游原始 JSON（里面只有 requestId，用户看不懂，还会
        # 误以为要重新授权）。措辞对齐参考实现：别换号、别高频重试、去申诉。
        # ⚠️ 不要写死某家的业务码：WorkBuddy 是 403/11140「账号存在异常行为」，
        # ZCode 是 405/3012「unusual activity」（2026-10-24 实证与领取活动套餐
        # 相关），写死会误导排障。
        reason = ("上游对该账号做了账号级风控限制（账号存在异常行为 / unusual activity）。"
                  "请勿换号或高频重试，按官方渠道申诉或等待解除；其它账号不受影响。")
    if not last_kind and not last_account and platform:
        # 一个账号都没选到（都在冷却/未启用）：用池状态解释原因
        last_kind = pool.blocking_reason(platform, user_id)
        if last_kind == pool.ERR_RESTRICTED:
            reason = ("所有账号都被上游风控限制（unusual activity / 账号存在异常行为）。"
                      "请停止高频重试，等待解除或按官方渠道申诉。")
        elif last_kind == pool.ERR_PLAN_LIMIT:
            reason = "所有账号额度/权益不足，请稍后再试"
        elif last_kind == pool.ERR_SOFT_RATE:
            reason = "所有账号触发限流，请稍后再试"
        elif last_kind == pool.ERR_SESSION_DEAD:
            reason = "所有账号登录已失效，请重新授权"
    _log(user_id, key_id, key_name, last_account, requested, "error", stream,
         {"error": reason if not last_account else last.get("error", "")},
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, False, reason)

    code = "no_healthy_account"
    status = 502
    if last_kind == pool.ERR_RESTRICTED:
        # 上游明确拒绝且不是本网关故障：429 比 502 诚实（客户端/上层会退避而不是
        # 以为网关挂了），code 让调用方能区分「风控」与「额度用尽」。
        code = "account_restricted"
        status = 429
    elif last_kind == pool.ERR_SESSION_DEAD:
        code = "account_expired"
    elif last_kind == pool.ERR_PLAN_LIMIT:
        # 全部账号额度耗尽：对客户端是「配额用尽」而非网关错误
        code = "insufficient_quota"
        status = 429
    elif last_kind == pool.ERR_SOFT_RATE:
        status = 429
    elif last_kind in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
        # 请求本身的问题（参数/模型名/路径）：透传上游状态码，别伪装成 502
        code = "invalid_request"
        upstream_status = int(last.get("status") or 400)
        status = upstream_status if 400 <= upstream_status < 500 else 400
    raise ProxyError(reason, status=status, code=code)


async def _run_member(platform: str, model: str, prefer: str, body: dict,
                      stream: bool, user_id: str, session_key: str,
                      attempts: int, flow_rec: dict, member_index: int = 0) -> dict:
    """在一个成员（平台/模型）内轮转账号，最多 ``attempts`` 次。

    返回 ``{"ok": bool, "attempts": n, "account": dict|None, ...}``；
    成功时携带 ``stream`` 或 ``result``，失败时携带 ``kind`` / ``error`` /
    ``stop``（是否属于「换成员也不会好」的请求级错误）。
    """
    model_meta = (catalog.cached_model_meta(user_id, platform, model)
                  if platform == "trae" else {})
    tried: set = set()
    last: dict = {"ok": False, "platform": platform, "kind": "",
                  "error": "", "account": None, "status": 502}

    for n in range(max(1, attempts)):
        account = pool.pick(platform, session_key, user_id=user_id,
                            exclude=tried, prefer_channel=prefer)
        if not account:
            break
        channel = _channel_of(account)
        tried.add(_attempt_key(platform, account))
        last["account"] = account
        # 会话粘性：国际版把客户端会话标识派生成上游 X-Conversation-ID，
        # 同一会话多轮复用同一个 id（贴近官方客户端画像，见 workbuddy_intl）。
        account["_session_key"] = session_key
        if flow_rec is not None and flow_rec.get("members"):
            slot = flow_rec["members"][member_index]
            slot["tries"] = n + 1
            slot["account"] = account.get("name") or ""
            flow_bus.publish(user_id, flow_rec)
        pool.acquire(account["id"], channel)
        try:
            outcome = await _run_once(platform, account, body, stream, model_meta,
                                      user_id)
        finally:
            pool.release(account["id"], channel)

        if outcome.get("ok"):
            pool.note_success(account["id"], channel)
            return {"ok": True, "attempts": n + 1, "account": account,
                    "platform": platform, "model": model,
                    "stream": outcome.get("stream"),
                    "result": outcome.get("result")}

        last.update({"ok": False, "platform": platform,
                     "kind": outcome.get("kind") or "",
                     "error": outcome.get("error") or "",
                     "status": outcome.get("status") or 502})
        if flow_rec is not None and flow_rec.get("members"):
            flow_rec["members"][member_index]["note"] = _short(
                outcome.get("error") or "", 80)
        # 请求本身被上游拒绝（如 4001 参数/模型名错误）：换号也不会好
        if outcome.get("kind") in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
            last["stop"] = True
            return {**last, "attempts": n + 1}
        # 其余（含权益不足）：换号/换通道继续
        continue

    last["attempts"] = max(1, len(tried))
    return last


def _log(user_id, key_id, key_name, account, model, status, stream, outcome,
         route_source="", member_model=""):
    try:
        usage = {}
        if isinstance(outcome.get("result"), dict):
            usage = outcome["result"].get("usage") or {}
        db.add_proxy_log(
            user_id, key_id, key_name,
            account["id"] if account else "",
            account["name"] if account else "",
            account["platform"] if account else "",
            model, status, stream,
            usage.get("prompt_tokens"), usage.get("completion_tokens"),
            _short(outcome.get("error", ""), 200),
            route_source, member_model,
        )
    except Exception:
        pass
