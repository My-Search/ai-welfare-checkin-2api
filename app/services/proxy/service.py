"""反代编排：令牌准备、账号轮转、错误分类、日志记录。

**Trae 双通道**：``trae_solo``（通用积分）与 ``trae_work``（Work 积分）由
``pool.pick`` 返回的 ``account["_channel"]`` 决定——solo 失败/冷却时同一请求
可继续尝试该账号的 work 通道，对外表现为 work 积分与通用积分一样被透明消耗。
显式请求 Work 模型（``*-Official`` / 含 ``work``）时优先调度到 work 通道。

**聚合路由（入口模型）**：客户端填入口模型名时，请求先落到入口模型，再按
``routing.order_members`` 给出的顺序（顺序 / 粘性）依次尝试成员。核心语义是
**调用端无失败感知**：只要下面还有可用成员，前面的失败一律无视、继续往下——

- **平台下所有账号都不可用才跳过**：请求前按平台可用性整平台剔除
  （``order_members``：登录失效 / 账号级风控或冷却 / 全部停用；额度快照与
  并发满载不算不可用）；请求中前面成员的失败把平台打进熔断的，同平台后续
  成员开跑前按**该成员的模型**重查可用性、即时跳过（``_gate_member``），不再
  空跑。平台只要还有一个可用账号，成员就照常参与，``pick`` 只在可用账号里轮转。
- 任何一类成员失败——包括请求级错误（4xx）与**流式中途失败**——都跳过该
  成员继续下一个：流中已输出的正文会拼进上下文（追加一条 assistant 消息）
  交给后续成员「接着写」，客户端拿到的是一条连续的 SSE 流，不会因为某个
  成员失败而断开（语义对齐参考实现 my-ai-api 的候选循环 +
  BuildRequestWithContext）。**不设整条请求的总尝试预算，也不设单成员账号上限**：
  失败账号立刻进冷却，``pick`` 试完当前所有可用账号后自然选不出号，真实上游
  尝试天然有界；
- 账号级风控（ERR_RESTRICTED）只让**该账号**进 2h 冷却，同平台其它健康账号
  照常继续（账号级信号不放大成平台级禁令）。

直连 ``平台/模型`` 不经过入口模型。两条路径都会向 ``flow`` 事件总线
发布流向，供「聚合路由」页实时观测；入口模型成员的首字节耗时 / 输出速度 / 成败
会写入 ``member_stats``，仅供管理页展示，不参与路由决策。
"""
import asyncio
import json
import time

from fastapi.concurrency import run_in_threadpool

from ... import config, db, platforms
from ..checkin_service import make_client
from ...platforms.base import PlatformError
from . import (catalog, flow as flow_bus, member_stats, openai_compat, pool,
               routing)

# 单成员不设账号尝试上限：``_run_member`` 会一直换号到 ``pool.pick`` 再也选不出
# **当前可用**账号为止（``tried`` 保证同一 (账号, 通道) 只试一次）。整条请求同样
# 不设总预算：成员失败一律无视并继续往下试可用成员（调用端无失败感知），失败
# 账号立刻进冷却、平台全不可用时由 ``_gate_member`` 即时跳过，真实上游尝试
# 天然有界（≈ 各成员当前可用账号数之和）。


class ProxyError(Exception):
    def __init__(self, message: str, status: int = 502, code: str = "api_error"):
        self.message = message
        self.status = status
        self.code = code
        super().__init__(message)


def _module_for(account: dict):
    """按平台 + 通道选上游模块（唯一来源：平台注册表）。

    - trae 的 work 通道走 trae_work（spec.channels 含 work 时启用该覆盖）；
    - 自定义提供商（``custom:<providerId>``）上游本身就是 OpenAI 兼容协议，
      与 raccoon/autoclaw 共用 openai_compat 透传编排。
    """
    platform = account.get("platform") or ""
    if platform.startswith("custom:"):
        return openai_compat
    p = platforms.get(platform)
    if p is None:
        raise ProxyError(f"不支持的平台：{platform}", status=400, code="invalid_request")
    if p.spec.channels and "work" in p.spec.channels \
            and account.get("_channel") == pool.CH_WORK:
        from ...platforms.trae import proxy_work
        return proxy_work
    return p.proxy


def _channel_of(account: dict) -> str:
    return account.get("_channel") or pool.CH_SOLO


def _zcode_edge_held() -> bool:
    """ZCode Edge WAF 封锁 hold 是否生效（状态在 zcode.spec，见 classify_extra）。"""
    from ...platforms.zcode import spec as _zcode_spec
    return _zcode_spec.edge_held()


def _zcode_edge_message() -> str:
    """封锁 hold 期的统一错误文案（剩余恢复分钟数动态计算）。"""
    from ...platforms.zcode import spec as _zcode_spec
    return _zcode_spec.edge_hold_message()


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
    if client.access_expired and not client.token_dead():
        # 刷新没成功但也没被平台拒绝（网络/5xx/写盘异常）：token 已过期，这一发
        # 必然 401。不能按登录失效硬禁用，否则一次网络抖动就把账号踢出调度；
        # 交给池按暂时性错误短冷却，下一轮 ensure_token 会再试。
        raise ProxyError("Token 续期暂未成功（网络或平台异常），稍后重试",
                         status=503, code="token_stale")
    token = client.primary_token()
    if not token:
        raise ProxyError("账号缺少鉴权 token", status=401, code="account_expired")
    return client, token


async def _run_once(platform: str, account: dict, body: dict, stream: bool,
                    model_meta: dict | None = None, user_id: str = "",
                    model: str = ""):
    """对单个账号执行一次请求。返回 (成功?, 结果或上游异常信息)。

    流式时返回异步生成器；非流式返回 dict。失败时按 **(账号, 通道, 模型)**
    写入冷却；某模型失败不影响该账号的其它模型。
    ``model_meta`` 为该模型在目录缓存里的元信息（Trae MAX 模式判定用）。
    ``user_id`` 透传给 ``pool.note_error``：平台冷却消除模式非关闭时，
    需要在冷却发生的那一刻知道是哪个用户的账号池。
    """
    module = _module_for(account)
    channel = _channel_of(account)
    model = str(model or body.get("model") or "").strip()
    if account.get("_virtual"):
        # 无账号平台（OpenCode Zen）：无凭证可备，zen_chat 自行注入指纹，
        # 跳过 _prepare_account（make_client 会因 CLIENTS 无该平台而炸）。
        client, token = None, ""
    elif platform.startswith("custom:"):
        # 自定义提供商：API Key 不过期，无需客户端对象与刷新逻辑（make_client
        # 虽有 custom 分支，但这里零开销直取 Key）；openai_compat 自行从凭证
        # 读冗余的 baseUrl。缺 Key 按登录失效处理（提示重新粘贴）。
        from ...clients.custom_provider import account_api_key
        client, token = None, account_api_key(account.get("credentials"))
        if not token:
            pool.note_error(account["id"], pool.ERR_SESSION_DEAD, channel=channel,
                            platform=platform, user_id=user_id, model=model)
            return {"ok": False, "kind": pool.ERR_SESSION_DEAD,
                    "error": "账号缺少 API Key", "status": 401}
    else:
        try:
            # _prepare_account 里 ensure_token 可能触发同步 token 刷新（urllib，
            # 上游超时长）：放线程池，避免阻塞事件循环影响其它所有请求。
            client, token = await run_in_threadpool(_prepare_account, account)
        except ProxyError as e:
            # token_stale = 过期但刷新只是暂时失败，凭证本身没被判死：按服务端
            # 错误短冷却换号重试，硬禁用要等平台明确拒绝（account_expired）。
            stale = e.code == "token_stale"
            kind = pool.ERR_SERVER if stale else pool.ERR_SESSION_DEAD
            pool.note_error(account["id"], kind, channel=channel,
                            platform=platform, user_id=user_id, model=model)
            return {"ok": False, "kind": kind, "error": e.message,
                    "status": e.status if stale else 401}
        # ZCode Edge WAF 封锁 hold（标记见 zcode.spec.classify_extra）：封锁期内
        # zcode.z.ai（Plan 通道）的请求**本地快速失败**，不发网络请求——每账号
        # 共享出口地址，继续敲只会让防火墙继续计数（上游 magpie edgeHeldAnswer
        # 同语义，index.mjs:2061/2072）。不冷却账号：封锁是出口维度的，凭证没坏；
        # API Key 通道（api.z.ai）不受影响（上游 README 48："on api.z.ai, is
        # never held"）——走 Plan 通道的判据与 proxy._resolve_channel 一致（有
        # JWT 即 Plan 通道）。
        if platform == "zcode" and client is not None and client.jwt \
                and _zcode_edge_held():
            return {"ok": False, "kind": pool.ERR_SOFT_RATE,
                    "error": _zcode_edge_message(), "status": 405}

    # 供 trae_solo / trae_work 读取稳定设备指纹
    if client is not None:
        account["_cred"] = client.cred

    try:
        # 仅 Trae SOLO 通道接受 model_meta（MAX 模式参数依赖它）；其余模块签名不变
        _trae = platforms.get("trae")
        extra = {"model_meta": model_meta} if _trae and module is _trae.proxy else {}
        started = time.monotonic()

        def elapsed_ms() -> float:
            return max(0.0, (time.monotonic() - started) * 1000)

        if stream:
            # 账号 dict 每次选号重建，但为防未来复用引入陈旧标记，进流前先清。
            # 该标记由模块在「已输出内容后遇到业务错误」时设置，供上层把流中
            # 失败切换到下一个成员（见 _entry_stream）。
            account.pop("_stream_error", None)
            gen = module.stream_chat(account, body, token, **extra)
            # 触发首个 chunk，以尽早捕获上游 HTTP 错误（如 401/内容过滤）
            first = await gen.__anext__()
            # 首字节耗时：从发起到第一个 SSE 帧返回，供管理页统计展示
            # （性能路由方式已下线，不再参与排序）。
            return {"ok": True, "stream": _chain(first, gen), "ttfb_ms": elapsed_ms()}
        result = await module.collect_chat(account, body, token, **extra)
        # 非流式没有首字节概念：用完整响应耗时作为同量纲的「快慢」样本
        return {"ok": True, "result": result, "ttfb_ms": elapsed_ms()}
    except StopAsyncIteration:
        # 上游 200 却一个 chunk 都没有：与参考实现（emptyResponseTimeout）一致
        # 按失败处理，换号/换成员重试，而不是把只含 [DONE] 的空回复发给客户端。
        pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                        platform=platform, user_id=user_id, model=model)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": "上游返回空响应",
                "status": 502, "elapsed_ms": elapsed_ms()}
    except module.UpstreamError as e:
        kind = pool.classify(e.status, e.body, platform=platform)
        if getattr(e, "auth_kept", False) and kind == pool.ERR_SESSION_DEAD:
            # WorkBuddy 裸 401（无 WWW-Authenticate invalid_token 挑战，且已刷新
            # 重发一次仍 401）：magpie invalidToken(L1987-1996) 的语义是「上游对
            # 已接受的登录态也会回裸 401，不算 token 被拒」，expired=false 账号
            # 保留。按限流短冷却等下一轮，不硬禁用（真失效走刷新被拒链路）。
            kind = pool.ERR_SOFT_RATE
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
                        platform=platform, user_id=user_id, model=model)
        error = _short(e.body)
        if platform == "zcode" and _zcode_edge_held():
            # Edge WAF 封锁页（本请求可能正是标记 hold 的那一发）：拦截页正文
            # 是防火墙 HTML，换成人话，避免客户端收到一屏无意义的标记语言。
            error = _zcode_edge_message()
        return {"ok": False, "kind": kind, "error": error,
                "status": e.status if e.status >= 400 else 502,
                "elapsed_ms": elapsed_ms()}
    except PlatformError as e:
        pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                        platform=platform, user_id=user_id, model=model)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e),
                "status": 502, "elapsed_ms": elapsed_ms()}
    except Exception as e:  # 防御
        pool.note_error(account["id"], pool.ERR_SERVER, channel=channel,
                        platform=platform, user_id=user_id, model=model)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e),
                "status": 502, "elapsed_ms": elapsed_ms()}


async def _chain(first, gen):
    """拼接 _run_once 预取的首 chunk 与后续流；被关闭时一并关闭底层生成器，
    确保中途放弃成员（流中失败换下一个成员）时上游连接被立即释放。"""
    try:
        yield first
        async for item in gen:
            yield item
    finally:
        await gen.aclose()


async def _logged_stream(gen, user_id, key_id, key_name, account, model,
                         member_model="", route_source="", flow_rec=None,
                         entry_id="", member_id="", ttfb_ms=None):
    """包装流式生成器：流结束后按实际结果补写日志与成员统计。

    流中途失败的场景（HTTP 200 已发出、无法换号）：模块把错误写入
    ``account["_stream_error"]``，这里记为 error 而不是 ok。
    客户端在首个内容前断开（没收到任何东西）也记为 error，避免"客户端拿到
    错误但日志是成功"。正常输出完的流则不因客户端提前停止读取而误报。

    成员统计（``entry_id``/``member_id`` 非空时）：这里才有完整的生成时长与
    usage，因此输出速度（token/s）在流结束时计算并记账；``ttfb_ms`` 由上层
    在首 chunk 到达时测得，原样透传。
    """
    error = ""
    completed = False
    canceled = False
    yield_count = 0
    chars = 0
    started = time.monotonic()
    try:
        async for item in gen:
            yield_count += 1
            chars += _stream_text_chars(item)
            yield item
        completed = True
    except (GeneratorExit, asyncio.CancelledError):
        # 客户端主动断开（浏览器关闭、上层取消）：不是成员的成败，不记统计。
        canceled = True
        raise
    except Exception as e:  # 上游异常：先记日志，再让异常继续抛给下游
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        elapsed_ms = (time.monotonic() - started) * 1000
        err = error or str(account.get("_stream_error") or "")
        if not err and not completed and yield_count == 0:
            err = "客户端在返回内容前断开"
        if entry_id and member_id and not canceled:
            if err:
                member_stats.note_result(user_id, entry_id, member_id, ok=False,
                                         error=_short(err, 200))
            else:
                usage = account.get("_stream_usage") or {}
                # usage 缺失时按文本量估算（bytes/4）；完全没有输出内容
                # （如只有 [DONE] 的空流）就不产出速度样本，避免 1 token 的
                # 假样本把 EWMA 拉偏。
                tokens = _out_tokens(usage) or (chars // 4 if chars else 0)
                # 输出速度只看生成阶段：本包装器从**第一个 chunk 已到手之后**
                # 才开始计时（首 chunk 由 _run_once 提前取出），elapsed_ms 本身
                # 就不含排队与首字等待，不能再扣 ttfb。首字慢、出字快的成员
                # 因此不会被误判成出字慢。
                speed = _speed_tps(tokens, elapsed_ms)
                member_stats.note_result(user_id, entry_id, member_id, ok=True,
                                         ttfb_ms=ttfb_ms, speed_tps=speed)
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


def _stream_text_chars(item) -> int:
    """流式片段里可用于估算输出量的文本长度（上游未报 usage 时的兜底）。

    SSE 帧形如 ``data: {...}``，只统计 ``choices[].delta`` 的 content /
    reasoning_content / tool_calls.arguments，HTTP 帧与 [DONE] 不计。
    """
    if not isinstance(item, str) or not item.startswith("data: "):
        return 0
    raw = item[6:].strip()
    if not raw or raw == "[DONE]":
        return 0
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return 0
    if not isinstance(data, dict):
        return 0
    total = 0
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        for key in ("content", "reasoning_content"):
            value = delta.get(key)
            if isinstance(value, str):
                total += len(value)
        for call in delta.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                total += len(fn["arguments"])
    return total


def _chunk_content_text(item) -> str:
    """流式片段里可拼给下一个成员的正文文本（仅 ``choices[].delta.content``）。

    与参考实现（ExtractTextContentFromRawData）同口径：只拼正文，不拼
    reasoning（思考文本进上下文会污染续写）与 tool_calls（由下一个成员
    重新生成）。HTTP 帧 / [DONE] / 解析失败的帧返回空串。
    """
    if not isinstance(item, str) or not item.startswith("data: "):
        return ""
    raw = item[6:].strip()
    if not raw or raw == "[DONE]":
        return ""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    parts = []
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str):
            parts.append(delta["content"])
    return "".join(parts)


def _content_text_chars(content) -> int:
    """content 可能是字符串、文本分片数组或 Anthropic 的 block 数组。"""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict):
                for key in ("text", "content"):
                    value = part.get(key)
                    if isinstance(value, str):
                        total += len(value)
        return total
    return 0


def _result_text_chars(result) -> int:
    """非流式响应里可用于估算输出量的文本长度（上游未报 usage 时的兜底）。

    与 ``_stream_text_chars`` 同一口径（bytes/4 估 token），兼容 OpenAI
    ``choices[].message`` 与 Anthropic ``content`` 两种常见形状。只用于成员
    之间的相对比较，不对外展示精确 token 数。
    """
    if not isinstance(result, dict):
        return 0
    total = 0
    choices = result.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message") or choice.get("delta") or {}
            if not isinstance(message, dict):
                continue
            total += _content_text_chars(message.get("content"))
            total += _content_text_chars(message.get("reasoning_content"))
            for call in message.get("tool_calls") or []:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    total += len(fn["arguments"])
    total += _content_text_chars(result.get("content"))
    output_text = result.get("output_text")
    if isinstance(output_text, str):
        total += len(output_text)
    return total


def _out_tokens(usage: dict | None) -> int:
    """从各平台五花八门的 usage 里取输出 token 数；取不到返回 0。

    兼容：OpenAI ``completion_tokens``、Anthropic ``output_tokens``、Trae
    ``token_usage`` 的扁平/嵌套 ``usage`` 信封，以及驼峰写法。
    """
    if not isinstance(usage, dict):
        return 0
    inner = usage.get("usage")
    if isinstance(inner, dict):
        usage = inner
    for key in ("completion_tokens", "output_tokens", "completionTokens",
                "outputTokens"):
        try:
            value = int(usage.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def _speed_tps(tokens: int, elapsed_ms: float) -> float:
    """输出速度（token/s）。

    极短样本（例如本地极快响应、只回一个短句）不能让分母趋近 0，否则
    一次抖动就能算出上万 token/s 把 EWMA 拉飞。这里把计时下限压到
    100ms——只低估不虚高，成员之间仍可横向比较。
    """
    if tokens <= 0:
        return 0.0
    try:
        elapsed = float(elapsed_ms or 0)
    except (TypeError, ValueError):
        elapsed = 0.0
    elapsed = max(elapsed, 100.0)
    return tokens / (elapsed / 1000.0)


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

    outcome = await _run_member(platform, model, prefer, body, stream, user_id,
                                session_key, flow_rec)
    if outcome["ok"]:
        flow_rec["members"][0]["state"] = "ok"
        # 直连没有「入口模型 → 成员」这一层，member_model 留空（日志只记模型名）
        return _deliver(user_id, key_id, key_name, outcome, stream,
                        requested, "", "", flow_rec)

    flow_rec["members"][0]["state"] = "failed"
    return _raise_all_failed(user_id, key_id, key_name, outcome, stream,
                             requested, "", "", flow_rec)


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
    availability = pool.platform_availability_map(
        user_id, {m["platform"] for m in all_members})
    # 并发满载平台快照：顺序模式把满载成员排到队尾（满载不是不可用，轮到
    # 它们时照常硬尝试；粘性模式不重排，严格按会话算出的顺序走）。
    overloaded = pool.platforms_overloaded(
        {m["platform"] for m in all_members}, user_id)
    ordered = routing.order_members(
        entry, sticky_key, availability=availability, overloaded=overloaded)
    if not ordered:
        message = pool.platform_circuit_reason(
            user_id, {m["platform"] for m in all_members})
        if message:
            message = f"入口模型 {entry['name']}：{message}"
            _log(user_id, key_id, key_name, None, requested, "error", stream,
                 {"error": message}, routing.ROUTE_CIRCUIT_OPEN)
            raise ProxyError(message, status=503, code="no_healthy_account")
        raise ProxyError(
            f"入口模型 {entry['name']} 没有可路由成员（请在聚合路由页添加并启用成员）",
            status=503, code="no_member")

    # 思考强度覆盖：入口模型配置了就统一整个入口模型下的所有请求，
    # 请求侧传的强度按 effort_mode 决定是忽略还是保留。
    effort = routing.apply_effort_override(entry, body)
    source_by_member = {(m.get("id") or ""): src for m, src in ordered}
    blocked_platforms = {
        platform for platform, state in availability.items()
        if state.get("state") == pool.PLATFORM_CIRCUIT_OPEN
    }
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
            "state": ("circuit_open" if m["platform"] in blocked_platforms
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
                     else (availability.get(m["platform"]) or {}).get("reason") or ""),
            "source": (routing.ROUTE_CIRCUIT_OPEN
                       if m["platform"] in blocked_platforms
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
        flow_rec["members"][idx]["state"] = "failed"
        dirty_platforms.add(member["platform"])
        # 其余（含请求级错误 / 权益不足 / 风控）：跳过该成员继续下一个可用成员
        continue

    return _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                             flow_rec.get("member_model") or requested,
                             last_source, flow_rec)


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
    finished = False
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
                flow_bus.finish(user_id, flow_rec, True)
                finished = True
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
        finished = True
    finally:
        if not finished:
            if interrupted:
                # 客户端断开：与 _logged_stream 口径一致（断开前已有内容流出，
                # 不算成员失败），只把 flow 收尾，避免永远显示「进行中」。
                flow_bus.finish(user_id, flow_rec, True)
            else:
                flow_bus.finish(user_id, flow_rec, False,
                                reason or "服务内部错误")


def _deliver(user_id, key_id, key_name, outcome, stream, requested, member_model,
             route_source, flow_rec=None, entry_id="", member_id="",
             ttfb_ms=None):
    """把成功结果交给调用方：流式延后写日志，非流式立即写。

    ``entry_id``/``member_id`` 非空时同时记录成员统计：非流式在这里拿到
    完整结果（usage + 总耗时），流式把首字节耗时交给 ``_logged_stream``，
    由它在流结束时补上输出速度。
    """
    account = outcome.get("account")
    if outcome.get("stream") is not None:
        return {"stream": _logged_stream(outcome["stream"], user_id, key_id,
                                         key_name, account, requested,
                                         member_model, route_source, flow_rec,
                                         entry_id, member_id, ttfb_ms)}
    if entry_id and member_id:
        usage = {}
        if isinstance(outcome.get("result"), dict):
            usage = outcome["result"].get("usage") or {}
        # 非流式没有首字节：完整耗时即快慢样本；速度按输出 token / 总耗时。
        # 上游不报 usage 时与流式一样按文本量估算（bytes/4），否则这类成员
        # 的速度会永远是「暂无数据」。
        duration = ttfb_ms or 0
        tokens = _out_tokens(usage)
        if not tokens:
            chars = _result_text_chars(outcome.get("result"))
            tokens = chars // 4 if chars else 0
        member_stats.note_result(user_id, entry_id, member_id, ok=True,
                                 ttfb_ms=duration,
                                 speed_tps=_speed_tps(tokens, duration))
    _log(user_id, key_id, key_name, account, requested, "ok", stream, outcome,
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, True)
    return {"result": outcome["result"]}


def _failure_verdict(last: dict | None, user_id: str) -> tuple[str, str, int]:
    """全部尝试失败后给客户端的 (reason, code, status)。

    ``_raise_all_failed``（非流式抛错）与 ``_entry_stream``（流式收尾帧）共用，
    保证两条路径对客户端的错误口径一致。``last`` 为最后一个成员/账号的失败
    摘要；一个账号都没选到（全部冷却/未启用）时用池状态解释原因。
    """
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
        last_kind = pool.blocking_reason(
            platform, user_id, model=str(last.get("model") or ""))
        if last_kind == pool.ERR_RESTRICTED:
            reason = ("所有账号都被上游风控限制（unusual activity / 账号存在异常行为）。"
                      "请停止高频重试，等待解除或按官方渠道申诉。")
        elif last_kind == pool.ERR_PLAN_LIMIT:
            reason = "所有账号在该模型上额度/权益不足，请稍后再试"
        elif last_kind == pool.ERR_SOFT_RATE:
            reason = "所有账号在该模型上触发限流，请稍后再试"
        elif last_kind == pool.ERR_SESSION_DEAD:
            reason = "所有账号登录已失效，请重新授权"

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
    return reason, code, status


def _raise_all_failed(user_id, key_id, key_name, last, stream, requested,
                      member_model, route_source, flow_rec=None):
    """全部尝试失败：写错误日志并抛出带分类的 ProxyError。"""
    last = last or {}
    reason, code, status = _failure_verdict(last, user_id)
    last_account = last.get("account")
    _log(user_id, key_id, key_name, last_account, requested, "error", stream,
         {"error": reason if not last_account else last.get("error", "")},
         route_source, member_model)
    if flow_rec is not None:
        flow_bus.finish(user_id, flow_rec, False, reason)
    raise ProxyError(reason, status=status, code=code)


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

    「一个账号都没选到」（全部冷却）也记一次失败但标注原因：性能排序会把
    长期不可用的成员排到最后，避免每个请求都在它身上先空转一次。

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
        # 模型用量统计：账号级日聚合（仅成功请求计入 token；失败请求没有
        # usage，只会在 proxy_logs 里留失败记录，不进统计表）
        if status == "ok" and account:
            db.bump_usage_daily(
                user_id, account.get("platform") or "",
                account.get("id") or "",
                account.get("name") or "",
                member_model or model,
                int(usage.get("prompt_tokens") or 0),
                int(usage.get("completion_tokens") or 0),
            )
    except Exception:
        pass
