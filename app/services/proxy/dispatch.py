"""单账号的一次请求执行：平台/通道选择、令牌准备、上游调用与错误归类。

由 ``service``（入口模型编排）调用。这里只管「一个账号跑一次」：不选号、
不换号、不写日志——换号与失败继续交给上层，日志由 ``delivery`` 按最终结果补。
"""
import time

from fastapi.concurrency import run_in_threadpool

from ... import platforms
from ..checkin_service import make_client
from ...platforms.base import PlatformError
from . import openai_compat, pool
from .accounting import _short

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
        error = _short(getattr(e, "display", "") or e.body)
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

