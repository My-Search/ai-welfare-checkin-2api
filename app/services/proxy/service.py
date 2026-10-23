"""反代编排：令牌准备、账号轮转、错误分类、日志记录。

**Trae 双通道**：``trae_solo``（通用积分）与 ``trae_work``（Work 积分）由
``pool.pick`` 返回的 ``account["_channel"]`` 决定——solo 失败/冷却时同一请求
可继续尝试该账号的 work 通道，对外表现为 work 积分与通用积分一样被透明消耗。
显式请求 Work 模型（``*-Official`` / 含 ``work``）时优先调度到 work 通道。
"""
import json
import time

from fastapi.concurrency import run_in_threadpool

from ... import config, db
from ..checkin_service import make_client
from ...clients.base import PlatformError
from . import (catalog, codebuddy, pool, qoder_chat, trae_solo, trae_work,
               zcode_chat, zen_chat)

# 单次请求的最大尝试次数（双通道下同一账号可各试一次 solo/work，
# 3 个账号 × 最多 2 通道也兜得住）
MAX_ATTEMPTS = 6


class ProxyError(Exception):
    def __init__(self, message: str, status: int = 502, code: str = "api_error"):
        self.message = message
        self.status = status
        self.code = code
        super().__init__(message)


MODULES = {"workbuddy": codebuddy, "workbuddy-intl": codebuddy,
           "trae": trae_solo,
           "qoder": qoder_chat, "zcode": zcode_chat, "opencode-zen": zen_chat}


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


async def _logged_stream(gen, user_id, key_id, key_name, account, model):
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
                 {"error": _short(err, 200)})
        else:
            usage = account.get("_stream_usage") or {}
            _log(user_id, key_id, key_name, account, model, "ok", True,
                 {"result": {"usage": usage}})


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
    """
    if not config.PROXY_ENABLED:
        raise ProxyError("反代功能未启用", status=403, code="proxy_disabled")

    if not api_key or not api_key.get("user_id"):
        # 无 Key（或旧库无归属）时无法确定账号归属，拒绝请求
        raise ProxyError("需要有效的 API Key", status=401, code="invalid_api_key")
    user_id = api_key["user_id"]

    body = dict(raw_body or {})
    stream = bool(body.get("stream"))
    platform, model = catalog.resolve_model(str(body.get("model") or ""))
    if not model:
        raise ProxyError(
            "请求未指定模型：请在 model 字段填写模型名"
            "（可带平台前缀，例如 workbuddy-intl/deepseek-v4.1-flash）",
            status=400, code="invalid_request")
    model, prefer = _apply_work_model_policy(body, platform, model)
    body["model"] = model

    # 模型元信息（含上游下发的上下文窗口 / MAX 能力）：**只读缓存**，不打网络。
    # 请求路径绝不能触发同步拉取（会阻塞事件循环）；冷缓存时返回 {}，
    # Trae 退化为不带 MAX 参数的 dev 模式请求，行为与改动前一致。
    model_meta = (catalog.cached_model_meta(user_id, platform, model)
                  if platform == "trae" else {})

    session_key = _session_key(headers)
    tried: set = set()
    last_error = None
    last_account = None
    key_id = api_key["id"] if api_key else None
    key_name = api_key["name"] if api_key else ""

    for _ in range(MAX_ATTEMPTS):
        account = pool.pick(platform, session_key, user_id=user_id,
                            exclude=tried, prefer_channel=prefer)
        if not account:
            break
        channel = _channel_of(account)
        tried.add(_attempt_key(platform, account))
        last_account = account
        # 会话粘性：国际版把客户端会话标识派生成上游 X-Conversation-ID，
        # 同一会话多轮复用同一个 id（贴近官方客户端画像，见 workbuddy_intl）。
        account["_session_key"] = session_key
        pool.acquire(account["id"], channel)
        started = time.time()
        try:
            outcome = await _run_once(platform, account, body, stream, model_meta,
                                      user_id)
        finally:
            pool.release(account["id"], channel)

        if outcome.get("ok"):
            pool.note_success(account["id"], channel)
            if outcome.get("stream"):
                # 流式：日志推迟到流结束再写。若中途出现业务错误（已输出内容后
                # 无法换号），模块会设置 account["_stream_error"]，据此记 error。
                return {"stream": _logged_stream(outcome["stream"], user_id,
                                                 key_id, key_name, account, model)}
            _log(user_id, key_id, key_name, account, model, "ok", stream, outcome)
            return {"result": outcome["result"]}

        last_error = outcome
        # 请求本身被上游拒绝（如 4001 参数/模型名错误）：换号也不会好，直接返回
        if outcome.get("kind") in (pool.ERR_CLIENT, pool.ERR_NOT_FOUND):
            break
        # 账号级风控（403 + 11140）：**立即停手**，不把同一条请求换到下一个号
        # 继续打。上游按设备指纹关联，一条请求遍历整个池子是「一封全封」的放大器
        # （参考实现 wb-proxy #422：7 个号在一次任务里全被限制）。该号已在
        # _run_once 里被 note_error 打进 2h 冷却，下一次请求自然落到别的账号。
        if outcome.get("kind") == pool.ERR_RESTRICTED:
            break
        # 其余（含权益不足）：换号/换通道继续
        continue

    reason = (last_error or {}).get("error") or "没有可用账号"
    last_kind = (last_error or {}).get("kind")
    if last_kind == pool.ERR_RESTRICTED:
        # 风控说明必须盖掉上游原始 JSON（里面只有 requestId，用户看不懂，还会
        # 误以为要重新授权）。措辞对齐参考实现：别换号、别高频重试、去申诉。
        reason = ("上游对该账号做了账号级风控限制（403 / code 11140，账号存在异常行为）。"
                  "请勿换号或高频重试（同设备账号会连坐），按官方渠道申诉，"
                  "通常 1-3 个工作日自动解除；其它账号不受影响。")
    if not last_kind and not last_account:
        # 一个账号都没选到（都在冷却/未启用）：用池状态解释原因
        last_kind = pool.blocking_reason(platform, user_id)
        if last_kind == pool.ERR_RESTRICTED:
            reason = ("所有账号都被上游风控限制（403 / code 11140）。请停止高频重试，"
                      "按官方渠道申诉，通常 1-3 个工作日自动解除。")
        elif last_kind == pool.ERR_PLAN_LIMIT:
            reason = "所有账号额度/权益不足，请稍后再试"
        elif last_kind == pool.ERR_SOFT_RATE:
            reason = "所有账号触发限流，请稍后再试"
        elif last_kind == pool.ERR_SESSION_DEAD:
            reason = "所有账号登录已失效，请重新授权"
    # 全部失败：错误日志带上最后尝试的账号（未选到号时记录原因）
    _log(user_id, key_id, key_name, last_account, model, "error", stream,
         last_error or {"error": reason if not last_account else ""})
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
        upstream_status = int((last_error or {}).get("status") or 400)
        status = upstream_status if 400 <= upstream_status < 500 else 400
    raise ProxyError(reason, status=status, code=code)


def _log(user_id, key_id, key_name, account, model, status, stream, outcome):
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
        )
    except Exception:
        pass
