"""OpenAI 兼容反代接口（``/v1/*``）。

鉴权：``Authorization: Bearer sk-...``（或 ``x-api-key``），Key 存 api_keys 表。
Key 归属决定账号池：每个 Key 只能调度**创建它的用户**的账号（多用户隔离）。
``PROXY_REQUIRE_KEY=false`` 时可不带 Key 访问，但这种请求无法确定账号归属，
会返回 401（若带了 Key 则照常按 Key 归属调度）。
"""
import json

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse

from .. import config, db
from ..services.proxy import catalog, formats, routing, service as proxy_service

router = APIRouter(prefix="/v1")
# 兼容不同客户端的 URL 拼接习惯：部分工具 Base URL 不含 /v1（直接拼
# /chat/completions），部分在「完整 URL」模式下会直接 POST 到 /v1。
root_router = APIRouter()

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def extract_api_key(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if x_api_key:
        return x_api_key.strip()
    return None


async def require_api_key(authorization: str | None = Header(default=None),
                          x_api_key: str | None = Header(default=None)):
    """校验反代 API Key，返回 Key 记录（含 user_id，决定可调度哪些账号）。"""
    key = extract_api_key(authorization, x_api_key)
    if not config.PROXY_REQUIRE_KEY:
        # 免鉴权模式：带了 Key 仍按其归属调度；不带 Key 返回 None（路由侧拒绝）
        return db.find_api_key_by_value(key) if key else None
    if not key:
        raise HTTPException(401, "缺少 API Key")
    record = db.find_api_key_by_value(key)
    if not record or not record["enabled"]:
        raise HTTPException(401, "API Key 无效")
    db.touch_api_key(record["id"])
    return record


def _error(message: str, status: int, code: str = "api_error") -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "api_error", "code": code}},
        status_code=status,
    )


@router.get("/models")
@root_router.get("/models")
async def list_models(key=Depends(require_api_key)):
    if not key or not key.get("user_id"):
        return _error("需要有效的 API Key（反代按 Key 归属调度账号）", 401,
                      "invalid_api_key")
    uid = key["user_id"]
    # 两个平台都走动态拉取（带 1h 缓存 / 5min 负缓存，失败回退静态表）；
    # 动态拉取与清单组装都涉及同步网络 IO，一律放线程池避免阻塞事件循环
    #（缓存未命中时 openai_model_list 内部还会再拉一次）。
    return {"object": "list",
            "data": await run_in_threadpool(_model_list, uid)}


def _model_list(uid: str) -> list[dict]:
    # openai_model_list 内部按平台并发拉取动态清单（带 1h 缓存 / 5min 负缓存，
    # 失败回退静态表）；动态拉取与清单组装都是同步网络 IO，调用方须放线程池。
    models = catalog.openai_model_list(uid)
    # 入口模型也要出现在 /v1/models 里，否则客户端下拉里看不到聚合路由
    for e in routing.entry_summary(uid):
        if not e["enabled"] or not e["members"]:
            continue
        models.insert(0, {
            "id": e["name"],
            "object": "model",
            "created": catalog.MODEL_CREATED,
            "owned_by": "聚合路由",
            "context_length": catalog.DEFAULT_CONTEXT_LENGTH,
        })
    return models


@router.post("/chat/completions")
@router.post("")          # 「完整 URL」模式只填到 /v1
@router.post("/")
@root_router.post("/chat/completions")
@root_router.post("/")
async def chat_completions(request: Request, key=Depends(require_api_key)):
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return _error("请求体不是合法 JSON", 400, "invalid_request")
    if not isinstance(body, dict):
        return _error("请求体应为 JSON 对象", 400, "invalid_request")

    try:
        outcome = await proxy_service.chat_completions(body, request.headers, key)
    except proxy_service.ProxyError as e:
        status = e.status if 400 <= e.status < 600 else 502
        return _error(e.message, status, e.code)

    if outcome.get("stream") is not None:
        return StreamingResponse(outcome["stream"], media_type="text/event-stream",
                                 headers=SSE_HEADERS)
    return JSONResponse(outcome["result"])


@router.post("/images/generations")
@root_router.post("/images/generations")
async def images_generations(request: Request, key=Depends(require_api_key)):
    """生图入口（OpenAI images 形态）。

    上游生图应答是**普通 JSON**（``{"created":…,"data":[{"url":…}],"points_consumed":…}``，
    magpie loomy #609 实测，index.mjs L396-401），没有流式形态——恒按非流式
    转发（剥掉 stream 再进编排，命中 openai_compat 的 loomy 生图分流
    ``_loomy_images_once``）。编排完全复用 chat_completions：Key 校验、模型
    解析、账号轮转、错误分类与日志都是同一套；不支持生图的平台在各自
    proxy 模块里得到语义错误（400/502）而非 404。
    """
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return _error("请求体不是合法 JSON", 400, "invalid_request")
    if not isinstance(body, dict):
        return _error("请求体应为 JSON 对象", 400, "invalid_request")
    body.pop("stream", None)     # 生图无流式形态：强制非流式 JSON 直传

    try:
        outcome = await proxy_service.chat_completions(body, request.headers, key)
    except proxy_service.ProxyError as e:
        status = e.status if 400 <= e.status < 600 else 502
        return _error(e.message, status, e.code)

    if outcome.get("stream") is not None:
        # 防御：模块仍回了流（生图分流未生效的平台），照常按流式交付
        return StreamingResponse(outcome["stream"], media_type="text/event-stream",
                                 headers=SSE_HEADERS)
    return JSONResponse(outcome["result"])


@router.post("/embeddings")
@root_router.post("/embeddings")
async def embeddings(request: Request, key=Depends(require_api_key)):
    """向量模型入口（OpenAI Embeddings 形态，非流式透传）。

    仅自定义提供商支持（上游本就是 OpenAI 兼容网关，有 ``{base}/embeddings``）；
    固定平台的上游没有向量端点，明确报错。账号轮转 / 冷却 / 日志复用编排层。
    """
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return _error("请求体不是合法 JSON", 400, "invalid_request")
    if not isinstance(body, dict):
        return _error("请求体应为 JSON 对象", 400, "invalid_request")
    try:
        outcome = await proxy_service.embeddings(body, key)
    except proxy_service.ProxyError as e:
        status = e.status if 400 <= e.status < 600 else 502
        return _error(e.message, status, e.code)
    return JSONResponse(outcome["result"])


# ---------------------------------------------------------------------------
# 多格式入站：Anthropic /v1/messages 与 OpenAI /v1/responses
# ---------------------------------------------------------------------------
_ANTHROPIC_ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error",
                          403: "permission_error", 404: "not_found_error",
                          429: "rate_limit_error", 503: "overloaded_error"}


def _anthropic_error(message: str, status: int) -> JSONResponse:
    etype = _ANTHROPIC_ERROR_TYPES.get(status, "api_error")
    return JSONResponse({"type": "error",
                         "error": {"type": etype, "message": message}},
                        status_code=status)


async def _read_json(request: Request):
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


@router.post("/messages")
@root_router.post("/messages")
async def anthropic_messages(request: Request, key=Depends(require_api_key)):
    """Anthropic Messages 入站（``x-api-key`` / Bearer 鉴权均支持）。

    请求体转成 chat/completions 后走同一套编排（入口路由 / 账号轮转 / 日志），
    应答（含流式）再转回 Anthropic 形态——流中错误帧转成 ``event: error``。
    """
    body = await _read_json(request)
    if body is None:
        return _anthropic_error("请求体不是合法 JSON 对象", 400)
    requested = str(body.get("model") or "")
    chat_body = formats.anthropic_request_to_chat(body)
    try:
        outcome = await proxy_service.chat_completions(chat_body, request.headers, key)
    except proxy_service.ProxyError as e:
        status = e.status if 400 <= e.status < 600 else 502
        return _anthropic_error(e.message, status)
    if outcome.get("stream") is not None:
        return StreamingResponse(formats.anthropic_stream(outcome["stream"], requested),
                                 media_type="text/event-stream", headers=SSE_HEADERS)
    return JSONResponse(formats.chat_result_to_anthropic(outcome["result"], requested))


@router.post("/responses")
@root_router.post("/responses")
async def openai_responses(request: Request, key=Depends(require_api_key)):
    """OpenAI Responses API 入站（Codex CLI 等客户端）。

    与 /v1/messages 同一模式：Responses ⇄ chat 双向转换，编排层零改动；
    ``previous_response_id`` 忽略（网关无状态，历史由客户端拼进 input）。
    """
    body = await _read_json(request)
    if body is None:
        return _error("请求体不是合法 JSON 对象", 400, "invalid_request")
    requested = str(body.get("model") or "")
    chat_body = formats.responses_request_to_chat(body)
    try:
        outcome = await proxy_service.chat_completions(chat_body, request.headers, key)
    except proxy_service.ProxyError as e:
        status = e.status if 400 <= e.status < 600 else 502
        return _error(e.message, status, e.code)
    if outcome.get("stream") is not None:
        return StreamingResponse(formats.responses_stream(outcome["stream"], requested),
                                 media_type="text/event-stream", headers=SSE_HEADERS)
    return JSONResponse(formats.chat_result_to_responses(outcome["result"], requested))
