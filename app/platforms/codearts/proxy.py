"""CodeArts → OpenAI 兼容反代（华为签名 + 流式透传 + 非流式聚合）。

独立于 openai_compat 的原因：华为 SDK-HMAC-SHA256 签名覆盖**请求体的确切
字节**，httpx 用 ``json=`` 发送会重新序列化导致签名失配——这里序列化一次、
签名、再按原字节（``content=``）发送。

协议要点（magpie packages/codearts 实测口径）：

- **只有流式被计量**：出站恒 ``stream: true``；调用方要非流式时聚合回
  chat.completion（collect_chat 走的也是流式请求）。
- **模型 id**：剥 ``codearts/`` 前缀（网关只认裸 id，带前缀报
  ``InferHub.002002009.404``，可能包在 200 流里）。
- **thinking**：``reasoning_effort: none/off`` 换成 ``thinking: disabled``
  （档位停不掉思考）；给了合法档位就透传；什么都没给注入 ``enabled``
  （reasoning 落 reasoning_content，content 只有正文）。
- **max_tokens** 钳到 65536。
- **福利（免费）模型**：``maas_type: benefit`` 头**参与签名**（magpie
  signedFetch L1754 / agent2api chat.rs build_upstream_request），判据是
  账号自己的免费清单（gateway/config，:mod:`.constants` 的账号状态）；
  ``benefit not found`` 时先领当日权益重发一次、再不行去头按 builtin 重发。
- **工具名 >64 字符**：只裁 ``tools`` 定义（Agent2API tool_names.rs 口径，
  历史 tool_calls 上游本来就收），响应侧按映射还原。
- **tool_choice 指名对象形态**：本家必拒（``InferHub.001001005.400``），
  出站前折成字符串 ``required``（agent2api fold_forced_tool_choice）。
- 会话：每账号固定 Session-Id/Chat-Id（网关按账号计 3 并发会话，
  ``TM.00001041`` = 会话满），每请求新 trace。
- 错误：200 流里内嵌的 ``error_code``（额度耗尽/模型不存在）换算为
  429/400/502 带厂商原话；401/403 与 ``APIG.0602`` = 登录失效；图片发给
  纯文本模型（``InferHub.001001020.406``）= 400（换号无解，不该 502）。
"""
import hashlib
import json
import logging
import re
import time
import uuid

import httpx
from fastapi.concurrency import run_in_threadpool

from ..base import PlatformError
from ...platforms.codearts import constants as C
from ...services.proxy import http as proxy_http

logger = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = C.MAX_OUTPUT_TOKENS
NO_THINKING = C.NO_THINKING

#: GLM 系列：一次工具调用的参数会憋到整段写完才一次性发，网关 60s 收不到字节
#: 就掐流（plugins#1120，2026-11-25 实测 glm-5.3-flash：600 行工具参数在 60s
#: 处被切、ECONNRESET）。带工具时显式要 ``tool_stream``，参数边写边发。
_GLM_MODEL_RE = re.compile(r"^glm-", re.I)

#: benefit 纠偏重发的上限：带头原发 → 领取后重发 → 去头重发（上游循环里
#: claimTried/noBenefit 两个标记天然把它收敛到 3 次以内）
_BENEFIT_MAX_ATTEMPTS = 3

#: 网关对函数名的字符数硬限（``InferHub.001001017.413`` "Function name […]
#: length over limit, maximum is 64"；Agent2API tool_names.rs 2026-10-10 实测
#: 64 过 / 66 拒，属于收请求前的预校验，被拒不计费）。MCP 工具名常超：
#: ``mcp__plugin_android-emulator_android-emulator__`` 光前缀就 47 字符。
TOOL_NAME_MAX = 64
#: 哈希后缀的宽度序列：先试 7 位，撞上已有名字就加长；每档保证
#: 「前缀 + 一个下划线 + 哈希」正好落在上限内（agent2api HASH_WIDTHS）。
_TOOL_HASH_WIDTHS = (7, 10, 14)


class UpstreamError(Exception):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"upstream {status}: {str(body)[:200]}")


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------
def _normalize_stop(body: dict) -> None:
    """stop 参数：大陆网关**任何非空 stop 都拒收**，一律整条删掉。

    magpie 0.3.25（plugins#1120，2026-11-25 逐模型实测）：曾按 magpie#6342 的
    「只收单个字符串」口径发首个非空串，现已不成立——字符串也会回
    ``InferHub.001001005.400`` The request param is invalid。回复跑到停止词之外，
    好过整条请求被 400 拒掉；空串/空数组本来也没有语义，一并删。
    """
    body.pop("stop", None)


def prepare_chat_body(body: dict) -> dict:
    """聊天体规整：``{"body": 出站体, "fold": 调用方是否要非流式,
    "tool_names": 工具名还原表或 None}``。"""
    out = dict(body or {})
    out["model"] = C.upstream_model_id(str(out.get("model") or ""))
    _normalize_stop(out)
    if (_GLM_MODEL_RE.match(str(out.get("model") or ""))
            and out.get("tools") and out.get("tool_stream") is None):
        out["tool_stream"] = True

    # 工具名裁剪在前、tool_choice 折叠在后（agent2api 同序）：指名对象形态
    # 会被整个折掉，裁剪给它留不留短名都无所谓
    tool_names = _shorten_tool_names(out)
    folded = _fold_forced_tool_choice(out)

    spoken = out.get("reasoning_effort")
    spoken = spoken.strip().lower() if isinstance(spoken, str) else ""
    if spoken:
        if spoken in NO_THINKING:
            out.pop("reasoning_effort", None)
            if out.get("thinking") is None:
                out["thinking"] = dict(C.DISABLE_THINKING)
        # 合法档位原样透传，且不再注入自己的 thinking 开关——
        # ``thinking: enabled`` 会覆盖档位（magpie prepareChatBody 同款语义）
    elif out.get("thinking") is None:
        out["thinking"] = dict(C.ENABLE_THINKING)

    for key in ("max_tokens", "max_completion_tokens"):
        value = out.get(key)
        if isinstance(value, (int, float)) and value > MAX_OUTPUT_TOKENS:
            out[key] = MAX_OUTPUT_TOKENS
    fold = out.get("stream") is not True
    out["stream"] = True
    return {"body": out, "fold": fold, "tool_names": tool_names,
            "folded_choice": folded}


# ---------------------------------------------------------------------------
# 工具名 >64 字符：裁剪 tools 定义 + 响应还原（Agent2API tool_names.rs 口径）
# ---------------------------------------------------------------------------
def _tool_function_name(tool) -> str | None:
    """``tools[i].function.name``（形状不对或空串当没有）。"""
    if not isinstance(tool, dict):
        return None
    fn = tool.get("function")
    if not isinstance(fn, dict):
        return None
    name = fn.get("name")
    return name if isinstance(name, str) and name else None


def _short_tool_name(original: str, taken: set[str]) -> str | None:
    """截短到上限以内并带可判重的哈希后缀；避不开返回 None。

    上游**不判重名**（tools 里两个同名函数也回 200），纯截断撞名只会让模型
    无从区分——所以截短后补 SHA1 后缀，并对「客户端本来就有的名字」一起查重
    （agent2api short_name：先 7 位，撞了加长到 10/14 位；三档都撞就不改，
    让上游照旧拒这一发，比替客户端造一个可能错的名字安全）。
    """
    digest = hashlib.sha1(original.encode("utf-8")).hexdigest()
    for width in _TOOL_HASH_WIDTHS:
        head = TOOL_NAME_MAX - (width + 1)
        candidate = f"{original[:head]}_{digest[:width]}"
        if candidate not in taken:
            taken.add(candidate)
            return candidate
    return None


def _shorten_tool_names(payload: dict) -> dict[str, str] | None:
    """超限的 ``tools[].function.name`` 改短，返回 ``{发出名: 原名}``。

    Agent2API 口径（tool_names.rs 模块头）：**只改 tools 定义、不改历史**——
    ``messages`` 里 assistant 的 tool_calls 名字给 71 字符上游照样 200，而模型
    回的是 tools 里那份短名，还原只需覆盖响应侧。裁剪映射按请求内确定
    （同输入同输出，SHA1 派生天然满足）：多轮对话每轮重发同名 tools，裁出来
    的短名一致，历史里的原名与本轮响应的还原互不干扰。没有超限名返回 None
    （请求体零改动：改流的风险远大于「少改一次名」的收益）。

    ⚠️ 只动本请求的副本：tools 列表与被改名的元素**复制后替换**——调用方的
    body 在入口模型重试时会原样递给下一个成员，就地改名会把短名泄漏给别的平台。
    """
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return None
    originals = [n for n in (_tool_function_name(t) for t in tools) if n]
    if not originals or not any(len(n) > TOOL_NAME_MAX for n in originals):
        return None
    # 判重的底账：客户端本来就有的名字一个都不许占用——生成的短名撞上真名，
    # 等于把两个不同工具并成一个，而上游不报错
    taken = set(originals)
    names: dict[str, str] = {}
    new_tools = list(tools)
    for i, tool in enumerate(new_tools):
        original = _tool_function_name(tool)
        if not original or len(original) <= TOOL_NAME_MAX:
            continue
        sent = _short_tool_name(original, taken)
        if sent is None:
            continue
        fn = tool.get("function")
        if isinstance(fn, dict):
            new_tools[i] = {**tool, "function": {**fn, "name": sent}}
        names[sent] = original
    if not names:
        return None
    payload["tools"] = new_tools
    return names


def _restore_tool_names(chunk: dict, names: dict[str, str] | None) -> None:
    """把响应里的短名还原回客户端原名（就地修改）。

    流式 ``choices[].delta.tool_calls[]`` 与非流式 ``choices[].message.tool_calls[]``
    两种形状都覆盖（agent2api Restorer.apply 同款，按整名精确匹配：调用名
    通常整个出现在一个 delta 里；分片到两帧的场景上游同款不处理）。
    """
    if not names:
        return
    for choice in chunk.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for slot in ("delta", "message"):
            part = choice.get(slot)
            if not isinstance(part, dict):
                continue
            for call in part.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if isinstance(fn, dict) and fn.get("name") in names:
                    fn["name"] = names[fn["name"]]


# ---------------------------------------------------------------------------
# tool_choice 对象形态折叠（agent2api chat.rs fold_forced_tool_choice）
# ---------------------------------------------------------------------------
def _fold_forced_tool_choice(payload: dict) -> str | None:
    """把指名函数的对象形态 ``tool_choice`` 折成字符串 ``"required"``。

    依据（agent2api 2026-10-10 dev 实测，同一模型同一套短工具名只变
    tool_choice）：对象形态 ``{"type":"function","function":{"name":X}}``
    **必拒** ``InferHub.001001005.400 The request param is invalid``——与
    名字长短无关、与有无 tools 无关；``"required"`` 200 且真产生 tool_call。
    语义损失：保住「这轮必须调工具」但不再指定调哪个（只有一个工具时等价
    于强制）。只动 ``type == "function"`` 这一种，不认识的对象形态原样发。
    """
    choice = payload.get("tool_choice")
    if not isinstance(choice, dict) or choice.get("type") != "function":
        return None
    fn = choice.get("function")
    name = fn.get("name") if isinstance(fn, dict) else None
    if not isinstance(name, str) or not name.strip():
        return None
    payload["tool_choice"] = "required"
    logger.info("CodeArts 出站前把 tool_choice 指名折成 required"
                "（客户端点名 %s）：本家不收对象形态", name)
    return name


def _cred(account: dict) -> dict:
    cred = account.get("_cred")
    if isinstance(cred, dict):
        return cred
    try:
        return json.loads(account.get("credentials") or "{}")
    except (ValueError, TypeError):
        return {}


def session_pair(cred: dict) -> tuple[str, str]:
    """账号恒定的 (Session-Id, Chat-Id)：种子跨刷新保留（credentials.session_id）。"""
    seed = str(cred.get("session_id") or cred.get("user_id")
               or cred.get("access_key_id") or "codearts")
    digest = C.sha256_hex(f"codearts-session:{seed}".encode())
    return digest[:32], digest[32:64]


def chat_headers(account: dict) -> dict:
    _, chat_id = session_pair(_cred(account))
    session_id, _ = session_pair(_cred(account))
    return {
        C.SESSION_HEADER: session_id,
        "Session-Id": session_id,
        "user-session-id": session_id,
        "Chat-Id": chat_id,
        "x-ot-parent-session-id": "",
        "x-ot-trace-id": uuid.uuid4().hex[:32],
        "x-ot-span-id": uuid.uuid4().hex[:16],
        "x-snap-traceid": uuid.uuid4().hex[:32],
        "lang": "en",
    }


def describe_error_text(status: int, raw: str) -> str:
    """上游错误一行化：网关自己的 error_code + error_msg。"""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if isinstance(data, dict):
        code = data.get("error_code") or data.get("code")
        message = next((str(v).strip() for v in
                        (data.get("error_msg"), data.get("message"), data.get("msg"))
                        if v is not None and str(v).strip()), "")
        if code or message:
            return f"HTTP {status}: {code or ''} {message}".strip()
    text = str(raw or "").strip()[:200]
    return f"HTTP {status}: {text}" if text else f"HTTP {status}"


CHAT_URL = f"{C.SNAP_HOST}/api/v2/chat/completions"


def _build_request(account: dict, body: dict) -> tuple[bytes, dict, str, dict | None]:
    """出站字节 + 签名头 + 回显模型名 + 工具名还原表（签名覆盖字节，序列化只此一次）。"""
    prepared = prepare_chat_body(body)
    payload = prepared["body"]
    requested = str(body.get("model") or "")
    body_bytes = json.dumps(payload, ensure_ascii=False,
                            separators=(",", ":")).encode()
    cred = _cred(account)
    # 福利（免费）模型必须带**参与签名的** ``maas_type: benefit`` 头，否则
    # ``InferHub.002002009.404`` "model is not registered"（magpie L253-273、
    # signedFetch L1754；agent2api chat.rs 的 benefit 参数同款）。头进了规范
    # 请求，所以必须在签名时带上；判据照上游 isBenefitModel——账号自己的
    # 免费集合（gateway/config 读到后）优先，兜底静态表，扣掉 no_benefit。
    extra = ({"maas_type": "benefit"}
             if C.is_benefit_model(C.benefit_seed(cred), str(payload.get("model") or ""))
             else None)
    headers = C.sign_huawei(str(cred.get("access_key_id") or ""),
                            str(cred.get("secret_access_key") or ""),
                            str(cred.get("security_token") or ""),
                            "POST", CHAT_URL, body_bytes, extra_headers=extra)
    headers.update(chat_headers(account))
    # ⚠️ 不要再赋 ``Content-Type``：sign_huawei 已以小写键 ``content-type`` 同值
    # 签名，这里若加大写键，httpx 的不区分大小写头模型会把两个键合并成
    # ``application/json, application/json``——与签名值不一致，上游直接
    # APIG.0301 验签失败（实测踩坑）。Accept 不参与签名，可以后补。
    headers["Accept"] = "text/event-stream"
    return body_bytes, headers, requested, prepared.get("tool_names")


def _http_error(status_code: int, raw: str) -> UpstreamError:
    """HTTP >=400 → UpstreamError：401/403 归登录失效；图片发给纯文本模型
    （``InferHub.001001020.406``）归 400——请求内容的问题，任何重试/换号都
    无解（magpie L1886-1888：502 会让上层反复换号重试），状态码照改、文案
    保留厂商原话。"""
    status = 401 if status_code in (401, 403) else status_code
    if status not in (401, 403) and C.NOT_MULTIMODAL_RE.search(raw or ""):
        status = 400
    return UpstreamError(status, describe_error_text(status_code, raw))


# ---------------------------------------------------------------------------
# 200 流内嵌错误（额度耗尽/模型不存在/会话满）
# ---------------------------------------------------------------------------
def _embedded_error(data: dict) -> UpstreamError | None:
    """流帧里无 choices 却带 error/code 时的换算（magpie embeddedErrorStatus）。"""
    if data.get("choices"):
        return None
    err = data.get("error")
    if isinstance(err, (dict, str)):
        text = err if isinstance(err, str) else str(
            err.get("message") or err.get("msg") or err)
        code = str((err or {}).get("code") or "") if isinstance(err, dict) else ""
        status = 429 if ("quota" in text.lower() or "欠费" in text) else 400
        return UpstreamError(status, f"{code} {text}".strip())
    code = str(data.get("code") or data.get("error_code") or "")
    if not code:
        return None
    text = str(next((v for v in (data.get("message"), data.get("error_msg"),
                                 data.get("msg")) if v), ""))
    if code == C.SESSION_LIMIT_ERROR:
        return UpstreamError(429, f"{code} {text or '并发会话已达上限'}")
    combined = f"{code} {text}"
    # 图片发给纯文本模型（InferHub.001001020.406 / not multimodal）：请求内容
    # 的问题，换号重试都无解 → 400（magpie embeddedErrorStatus L1319 同款；
    # 此前落 502 兜底会被上层当成网关故障反复换号烧整池）
    if C.NOT_MULTIMODAL_RE.search(combined):
        return UpstreamError(400, combined.strip())
    # InferHub.400x = 模型/权益/参数类拒绝（embeddedErrorStatus 的
    # ``InferHub\.400[0-9]\.`` 规则）：换号不好，透传 400
    if re.search(r"InferHub\.400[0-9]\.", code):
        return UpstreamError(400, combined.strip())
    if code.startswith("InferHub.002002009") or "model" in text.lower() \
            and "not" in text.lower():
        return UpstreamError(400, combined.strip())
    if code == "APIG.0602" or "credential" in text.lower():
        return UpstreamError(401, f"{code} {text or '凭证已失效'}".strip())
    return UpstreamError(502, combined.strip())


# ---------------------------------------------------------------------------
# 流式透传 / 非流式聚合（与 openai_compat 的清洗语义一致）
# ---------------------------------------------------------------------------
def _clean_chunk(chunk: dict, model: str) -> None:
    if chunk.get("choices") is not None and not chunk.get("object"):
        chunk["object"] = "chat.completion.chunk"
    if not chunk.get("created"):
        chunk["created"] = int(time.time())
    if not chunk.get("id"):
        chunk["id"] = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    if model and chunk.get("model") not in (None, "", model):
        chunk["model"] = model
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict):
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and not calls:
                delta.pop("tool_calls", None)


def _is_error_frame(data: dict) -> bool:
    if data.get("choices"):
        return False
    if isinstance(data.get("error"), (dict, str)):
        return True
    code = data.get("code") or data.get("error_code")
    if code not in (None, 0, "0", ""):
        try:
            return int(code) not in (0, 200)
        except (TypeError, ValueError):
            return bool(str(code).startswith(("InferHub", "APIG", "TM.")))
    return False


async def stream_chat(account: dict, body: dict, access_token: str):
    """流式透传（已清洗的 OpenAI SSE 文本，含结尾 ``[DONE]``）。

    benefit not found 的纠偏重发只发生在**任何内容输出之前**（流不可回退）：
    当天未领权益 → 领取后带头发重发一次；该模型吃不到免费池 → 去头按
    builtin 重发一次（magpie signedFetch L1862-1877 同语义）。
    """
    client = proxy_http.get_client()
    claim_tried = False
    for _attempt in range(_BENEFIT_MAX_ATTEMPTS):
        body_bytes, headers, requested, tool_names = _build_request(account, body)
        echo_model = requested or C.upstream_model_id(requested)
        # 与上游 ``extra &&`` 守卫同款：只有这发真的带了 benefit 头才纠偏
        sent_benefit = any(str(k).lower() == "maas_type" for k in headers)
        emitted = False
        saw_done = False
        pending: UpstreamError | None = None
        refusal: UpstreamError | None = None
        async with client.stream("POST", CHAT_URL, content=body_bytes,
                                 headers=headers,
                                 timeout=proxy_http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                err = _http_error(resp.status_code, raw)
                if C.BENEFIT_ERROR_RE.search(raw or ""):
                    refusal = err
                else:
                    pending = err
            else:
                async for _event, data in proxy_http.iter_sse(resp):
                    if data == "[DONE]":
                        saw_done = True
                        yield "data: [DONE]\n\n"
                        continue
                    if not isinstance(data, dict):
                        continue
                    if _is_error_frame(data):
                        err = _embedded_error(data) or UpstreamError(502, json.dumps(data))
                        if not emitted and C.BENEFIT_ERROR_RE.search(err.body or ""):
                            refusal = err
                            break
                        raw = json.dumps({"error": {"message": err.body,
                                                    "code": err.status}},
                                         ensure_ascii=False)
                        if not emitted:
                            pending = err
                            break
                        account["_stream_error"] = raw[:300]
                        yield f"data: {raw}\n\n"
                        yield "data: [DONE]\n\n"
                        saw_done = True
                        break
                    for choice in data.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta") or {}
                        if (delta.get("content") or delta.get("reasoning_content")
                                or delta.get("tool_calls")):
                            emitted = True
                    if data.get("usage"):
                        account["_stream_usage"] = data["usage"]
                    _restore_tool_names(data, tool_names)
                    _clean_chunk(data, echo_model)
                    yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        if pending is not None:
            raise pending
        if refusal is not None and sent_benefit and not emitted \
                and await _retry_benefit_refusal(account, body, claim_tried):
            claim_tried = True
            continue
        if refusal is not None:
            raise refusal
        if not saw_done:
            yield "data: [DONE]\n\n"
        return
    raise UpstreamError(502, "benefit 纠偏重发次数用尽")


async def collect_chat(account: dict, body: dict, access_token: str) -> dict:
    """非流式：聚合上游 SSE 为单个 chat.completion（上游只计量流式）。

    benefit 纠偏与 stream_chat 同语义（非流式在返回前都可安全重发）。
    """
    client = proxy_http.get_client()
    claim_tried = False
    for _attempt in range(_BENEFIT_MAX_ATTEMPTS):
        body_bytes, headers, requested, tool_names = _build_request(account, body)
        sent_benefit = any(str(k).lower() == "maas_type" for k in headers)
        content: list[str] = []
        reasoning: list[str] = []
        tool_calls: dict[int, dict] = {}
        tool_open: dict[int, int] = {}   # 上游 index → 槽位（见 _merge_tool_call）
        tool_slots = [0]
        finish_reason = "stop"
        usage = None
        got_content = False
        pending: UpstreamError | None = None
        refusal: UpstreamError | None = None
        async with client.stream("POST", CHAT_URL, content=body_bytes,
                                 headers=headers,
                                 timeout=proxy_http.STREAM_TIMEOUT) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                err = _http_error(resp.status_code, raw)
                if C.BENEFIT_ERROR_RE.search(raw or ""):
                    refusal = err
                else:
                    pending = err
            else:
                async for _event, data in proxy_http.iter_sse(resp):
                    if not isinstance(data, dict):
                        continue
                    if _is_error_frame(data):
                        err = _embedded_error(data) or UpstreamError(502, json.dumps(data))
                        if not got_content and C.BENEFIT_ERROR_RE.search(err.body or ""):
                            refusal = err
                            break
                        pending = err
                        break
                    if data.get("usage"):
                        usage = data["usage"]
                    for choice in data.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            content.append(delta["content"])
                            got_content = True
                        if delta.get("reasoning_content"):
                            reasoning.append(delta["reasoning_content"])
                            got_content = True
                        for call in delta.get("tool_calls") or []:
                            if isinstance(call, dict):
                                _merge_tool_call(tool_calls, call, tool_open, tool_slots)
                                got_content = True
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
        if pending is not None:
            raise pending
        if refusal is not None and sent_benefit and not got_content \
                and await _retry_benefit_refusal(account, body, claim_tried):
            claim_tried = True
            continue
        if refusal is not None:
            raise refusal
        message = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if tool_calls:
            message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        result = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": requested,
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish_reason}],
        }
        if usage:
            result["usage"] = usage
        _restore_tool_names(result, tool_names)
        return result
    raise UpstreamError(502, "benefit 纠偏重发次数用尽")


async def _retry_benefit_refusal(account: dict, body: dict,
                                 claim_tried: bool) -> bool:
    """benefit 头被拒（``InferHub.400[45].200`` / benefit not found）后的纠偏。

    magpie signedFetch L1862-1877：当天还没领权益 → 领一次（同步网络调用放
    线程池），成功就带头发重发；领取失败/已领过 → 该模型是账号 builtin 时记
    ``no_benefit``、去头按 builtin 重发（免费模型在普通池上也可用，只是不吃
    免费额度）。返回是否重发。
    """
    seed = C.benefit_seed(_cred(account))
    model_id = C.upstream_model_id(str(body.get("model") or ""))
    if not claim_tried:
        # 本请求内只试一次领取（上游 claimTried 同款）；领取失败落到下面
        # 的 builtin 兜底判定
        try:
            if await run_in_threadpool(_claim_for_account, account):
                return True
        except Exception:           # 防御：领取链路的任何异常都不改写错误语义
            pass
    if C.is_regular_model(seed, model_id):
        C.note_benefit_refused(seed, model_id)
        return True
    return False


def _claim_for_account(account: dict) -> bool:
    """领取当日免费权益（同步网络调用，供线程池）。异常一律 False。"""
    try:
        from .client import CodeArtsClient
        return bool(CodeArtsClient(_cred(account)).ensure_benefit_claimed())
    except Exception:
        return False


def _merge_tool_call(store: dict, delta: dict, open_idx: dict[int, int],
                     slot_count: list[int]) -> None:
    """流式 tool_call 片段聚合（同 index 新 id = 新调用，plugins#930 语义）。

    上游同 ``index`` 带新 id 的片段是另一个调用；槽位与 index 分离，
    ``store`` key 编码 ``index * 10000 + 槽内序``，排序输出时新调用跟在
    同 index 前一个后面。
    """
    idx = int(delta.get("index") or 0)
    slot = open_idx.get(idx)
    if slot is not None:
        cur = store.get(slot)
        did = delta.get("id")
        if cur is not None and isinstance(did, str) and did \
                and isinstance(cur.get("id"), str) and cur["id"] \
                and did != cur["id"]:
            slot = None
    if slot is None:
        seq = slot_count[0]
        slot_count[0] += 1
        slot = idx * 10000 + seq
        open_idx[idx] = slot
        cur = {"index": idx, "id": delta.get("id", ""),
               "type": delta.get("type") or "function",
               "function": {"name": "", "arguments": ""}}
        store[slot] = cur
    else:
        cur = store[slot]
    if delta.get("id"):
        cur["id"] = delta["id"]
    if delta.get("type"):
        cur["type"] = delta["type"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        cur["function"]["name"] = fn["name"]
    if fn.get("arguments"):
        cur["function"]["arguments"] += fn["arguments"]


# ---------------------------------------------------------------------------
# 同步模型清单（供 catalog 同步上下文，qoder 模式）
# ---------------------------------------------------------------------------
def fetch_models_sync(account: dict, access_token: str) -> list[dict]:
    """拉取账号真实可用模型（同步）。异常抛 UpstreamError。"""
    from .client import CodeArtsClient
    client = CodeArtsClient(_cred(account))
    if not client.ensure_token():
        raise UpstreamError(401, "账号登录已失效，请重新授权")
    account["_cred"] = client.cred
    try:
        models = client.fetch_models()
    except PlatformError as e:
        raise UpstreamError(502, str(e)) from e
    if not models:
        raise UpstreamError(200, "models api returned empty list")
    return models
