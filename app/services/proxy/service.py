"""反代编排：令牌准备、账号轮转、错误分类、日志记录。"""
import json
import time

from ... import config, db
from ..checkin_service import make_client
from ...clients.base import PlatformError
from . import catalog, codebuddy, pool, trae_solo


class ProxyError(Exception):
    def __init__(self, message: str, status: int = 502, code: str = "api_error"):
        self.message = message
        self.status = status
        self.code = code
        super().__init__(message)


MODULES = {"workbuddy": codebuddy, "trae": trae_solo}


def _session_key(headers) -> str:
    for h in ("x-session-id", "x-conversation-id", "session-id"):
        v = headers.get(h)
        if v:
            return v
    return ""


def _prepare_account(account: dict):
    """构造客户端并确保 token 可用，返回 (client, access_token)。

    失败抛 ProxyError（session_dead）。
    """
    client = make_client(account)
    if not client.ensure_token():
        raise ProxyError("账号登录已失效", status=401, code="account_expired")
    token = client.cred.get("accessToken", "")
    if not token:
        raise ProxyError("账号缺少 accessToken", status=401, code="account_expired")
    return client, token


async def _run_once(platform: str, account: dict, body: dict, stream: bool):
    """对单个账号执行一次请求。返回 (成功?, 结果或上游异常信息)。

    流式时返回异步生成器；非流式返回 dict。
    """
    module = MODULES[platform]
    try:
        client, token = _prepare_account(account)
    except ProxyError as e:
        pool.note_error(account["id"], pool.ERR_SESSION_DEAD)
        return {"ok": False, "kind": pool.ERR_SESSION_DEAD, "error": e.message,
                "status": 401}

    # 供 trae_solo 读取稳定设备指纹
    account["_cred"] = client.cred

    try:
        if stream:
            gen = module.stream_chat(account, body, token)
            # 触发首个 chunk，以尽早捕获上游 HTTP 错误（如 401/内容过滤）
            first = await gen.__anext__()
            return {"ok": True, "stream": _chain(first, gen)}
        result = await module.collect_chat(account, body, token)
        return {"ok": True, "result": result}
    except StopAsyncIteration:
        return {"ok": True, "stream": _empty_stream()}
    except module.UpstreamError as e:
        kind = pool.classify(e.status, e.body)
        pool.note_error(account["id"], kind)
        return {"ok": False, "kind": kind, "error": _short(e.body),
                "status": e.status if e.status >= 400 else 502}
    except PlatformError as e:
        pool.note_error(account["id"], pool.ERR_SERVER)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e), "status": 502}
    except Exception as e:  # 防御
        pool.note_error(account["id"], pool.ERR_SERVER)
        return {"ok": False, "kind": pool.ERR_SERVER, "error": str(e), "status": 502}


async def _chain(first, gen):
    yield first
    async for item in gen:
        yield item


async def _empty_stream():
    yield "data: [DONE]\n\n"


def _short(text: str, n: int = 300) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text[:n]


async def chat_completions(raw_body: dict, headers, api_key: dict | None = None):
    """反代主入口。

    返回 ``{"stream": async_gen}`` 或 ``{"result": dict}``；
    全部账号失败时抛 ProxyError。
    """
    if not config.PROXY_ENABLED:
        raise ProxyError("反代功能未启用", status=403, code="proxy_disabled")

    body = dict(raw_body or {})
    stream = bool(body.get("stream"))
    platform, model = catalog.resolve_model(str(body.get("model") or ""))
    body["model"] = model

    session_key = _session_key(headers)
    tried: set[str] = set()
    last_error = None
    key_id = api_key["id"] if api_key else None
    key_name = api_key["name"] if api_key else ""

    for _ in range(3):
        account = pool.pick(platform, session_key, exclude=tried)
        if not account:
            break
        tried.add(account["id"])
        pool.acquire(account["id"])
        started = time.time()
        try:
            outcome = await _run_once(platform, account, body, stream)
        finally:
            pool.release(account["id"])

        if outcome.get("ok"):
            pool.note_success(account["id"])
            _log(key_id, key_name, account, model, "ok", stream, outcome)
            if outcome.get("stream"):
                return {"stream": outcome["stream"]}
            return {"result": outcome["result"]}

        last_error = outcome
        # session_dead 不再重试该账号；其余也换号重试
        if outcome.get("kind") == pool.ERR_PLAN_LIMIT:
            # 权益不足：换号继续
            continue
        continue

    reason = (last_error or {}).get("error") or "没有可用账号"
    _log(key_id, key_name, None, model, "error", stream, last_error or {})
    code = "no_healthy_account"
    if last_error and last_error.get("kind") == pool.ERR_SESSION_DEAD:
        code = "account_expired"
    raise ProxyError(reason, status=502, code=code)


def _log(key_id, key_name, account, model, status, stream, outcome):
    try:
        usage = {}
        if isinstance(outcome.get("result"), dict):
            usage = outcome["result"].get("usage") or {}
        db.add_proxy_log(
            key_id, key_name,
            account["id"] if account else "",
            account["platform"] if account else "",
            model, status, stream,
            usage.get("prompt_tokens"), usage.get("completion_tokens"),
            _short(outcome.get("error", ""), 200),
        )
    except Exception:
        pass
