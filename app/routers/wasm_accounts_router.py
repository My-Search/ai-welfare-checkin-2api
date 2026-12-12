"""WASM 动态平台的账号鉴权桥（普通用户，按账号归属）。

``wasm-<provider>`` 平台与内置平台走同一套账号/树/反代/签到/额度，但凭证
由**插件自己定义**（zcode 是 ``{type:"oauth", access, refresh, ...}``，
别的包可能完全不同）。本路由把插件的 ``account.normalize`` / ``account.view``
翻译成前端能用的两个动作：

- ``POST /platforms/<platform>/probe``：把粘贴的凭证交给插件校验；
- ``POST /platforms/<platform>/normalize``：把用户输入规范成可入库凭证。

登录流程（``login.start`` / ``poll`` / ``callback`` / ``cancel``）由插件声明，
本路由负责分配「主程序流程标识」并把插件的应答归一成前端可直接用的形状。
插件声明的登录方式见 ``provider.loginMethods``（``token`` / ``browser`` / …）。
"""
import json
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from .. import platforms as platform_registry
from ..core.auth import require_user
from ..plugin_runtime.errors import PluginRuntimeError
from ..plugin_runtime.kinds import RUNTIME_WASM
from ..plugin_runtime.wasm.runtime import runtime

router = APIRouter(prefix="/api/wasm", dependencies=[Depends(require_user)])

#: 托管登录流程的有效期（官方宿主上限 15 分钟，插件也按这个上限校验）。
MANAGED_TTL_MS = 15 * 60 * 1000


def _platform(platform: str):
    p = platform_registry.get(platform)
    if p is None:
        raise HTTPException(404, "该 WASM 平台未安装/未启用")
    extra = p.spec.extra or {}
    if extra.get("pluginRuntime") != RUNTIME_WASM:
        raise HTTPException(400, "该平台不是 WASM 插件平台")
    provider = str(extra.get("pluginProvider") or "").strip()
    if not provider:
        raise HTTPException(500, "平台缺少 provider 声明")
    return p, provider


def _runtime_ready():
    status = runtime.ensure_started()
    if not status.get("running"):
        raise HTTPException(503, status.get("error") or "WASM 运行时未启动")
    return status


def _secret_from(body: dict) -> dict:
    """从请求体取插件凭证：支持直接给 secret，或给一段 JSON 文本。"""
    raw = body.get("secret")
    if isinstance(raw, dict) and raw:
        return raw
    text = str(body.get("credentials") or body.get("json") or "").strip()
    if text:
        try:
            parsed = json.loads(text)
        except ValueError:
            raise HTTPException(400, "凭证不是合法 JSON") from None
        if isinstance(parsed, dict) and parsed:
            return parsed
    raise HTTPException(400, "缺少插件凭证")


def _manual_payload(body: dict):
    """``account.normalize`` 的手填入参。

    官方 ``NormalizeSource::Manual`` 的 payload 是「表单原样 JSON」。但很多
    provider（trae 的 accessToken、dumate 的整段 Cookie）本来就是**裸文本**，
    插件自己在 normalize 里解析。所以：能解析成 JSON 对象就交对象，否则交
    原文——统一包成 ``{"accessToken": ...}`` 会让 Cookie 类插件直接判非法。
    """
    payload = body.get("payload")
    if isinstance(payload, (dict, str)) and payload != "":
        return payload
    text = str(body.get("credentials") or body.get("json") or "").strip()
    if not text:
        raise HTTPException(400, "缺少插件凭证")
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise HTTPException(400, "凭证不是合法 JSON") from None
        if not isinstance(parsed, dict) or not parsed:
            raise HTTPException(400, "凭证必须是 JSON 对象")
        return parsed
    return text


@router.get("/platforms/{platform}")
async def platform_info(platform: str, user=Depends(require_user)):
    """前端添加账号时读取：provider、能力位、静态模型。"""
    p, provider = _platform(platform)
    status = _runtime_ready()
    item = await run_in_threadpool(runtime.provider, provider)
    if item is None:
        raise HTTPException(503, f"运行时不健康或没有 provider {provider}")
    return {
        "platform": platform,
        "provider": item,
        "capabilities": item.get("capabilities") or [],
        "runtime": status,
    }


@router.post("/platforms/{platform}/probe")
async def probe_credentials(platform: str, body: dict,
                            user=Depends(require_user)):
    """把凭证交给插件的 ``account.view`` 校验（不落库）。"""
    p, provider = _platform(platform)
    _runtime_ready()
    secret = _secret_from(body or {})
    try:
        reply = await run_in_threadpool(
            runtime.invoke, provider, "account.view", {"secret": secret})
    except Exception as exc:  # noqa: BLE001 - 插件/上游错误直接展示
        raise HTTPException(400, f"凭证校验失败：{exc}") from exc
    if isinstance(reply, dict) and reply.get("error"):
        err = reply["error"]
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise HTTPException(400, f"凭证校验失败：{message}")
    return {"ok": True, "platform": platform, "view": reply.get("result")}


@router.post("/platforms/{platform}/normalize")
async def normalize_credentials(platform: str, body: dict,
                                user=Depends(require_user)):
    """把用户输入规范成插件认可的凭证形态（``account.normalize``）。"""
    p, provider = _platform(platform)
    _runtime_ready()
    body = body or {}
    source = {"kind": "manual", "payload": _manual_payload(body)}
    try:
        reply = await run_in_threadpool(
            runtime.invoke, provider, "account.normalize", {"source": source})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"凭证解析失败：{exc}") from exc
    if isinstance(reply, dict) and reply.get("error"):
        err = reply["error"]
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise HTTPException(400, f"凭证解析失败：{message}")
    return {"ok": True, "platform": platform, "account": reply.get("result")}


@router.get("/platforms/{platform}/accounts/{account}/view")
async def account_view(platform: str, account: str,
                       user=Depends(require_user)):
    """读某个已存账号的公开视图（插件 ``account.view``）。"""
    p, provider = _platform(platform)
    _runtime_ready()
    rows = await run_in_threadpool(runtime.get_accounts, provider)
    row = next((r for r in rows if str(r.get("id")) == account), None)
    if row is None:
        raise HTTPException(404, "插件侧没有这个账号")
    return {"ok": True, "account": row}


# ---------------------------------------------------------------------------
# 登录流程（插件声明 login_methods，宿主转发 login.*）
# ---------------------------------------------------------------------------
def _plugin_result(reply, what: str):
    """拆插件应答：error → 400（信息可直接展示），否则返回 result。"""
    if isinstance(reply, dict) and reply.get("error"):
        err = reply["error"]
        if isinstance(err, dict):
            message = str(err.get("message") or "").strip()
            code = str(err.get("code") or "").strip()
        else:
            message, code = str(err).strip(), ""
        raise HTTPException(400, f"{what}：{message}"
                            + (f"（{code}）" if code else ""))
    return reply.get("result") if isinstance(reply, dict) else None


def _login_start_view(result, flow: str) -> dict:
    """归一 ``LoginStart``：新旧 SDK 的字段名不一致（url / authorize_url）。

    托管型插件把授权页放在 ``interaction.browser.url``（顶层 ``url`` 是空串），
    并且用 ``callbackInput`` 声明回调要不要手工粘贴——这两处都必须透给前端，
    否则用户看到的是一句「等待登录」而没有任何可点的授权入口。
    """
    result = result if isinstance(result, dict) else {}
    interval = result.get("poll_interval_ms")
    if not interval and result.get("poll_interval_sec"):
        interval = int(float(result["poll_interval_sec"]) * 1000)
    ui = result.get("login_ui")
    step = result.get("interaction")
    url = str(result.get("url") or result.get("authorize_url") or "")
    callback_input = ""
    if isinstance(step, dict):
        browser = step.get("browser")
        if isinstance(browser, dict):
            url = url or str(browser.get("url") or "")
            callback_input = str(browser.get("callbackInput") or "")
    if isinstance(ui, dict) and ui.get("callbackInput"):
        callback_input = str(ui["callbackInput"])
    return {
        "flow": str(result.get("flow") or result.get("flow_id") or flow),
        "url": url,
        "instructions": str(result.get("instructions") or result.get("hint") or ""),
        "pollIntervalMs": int(interval or 0),
        "externalBrowser": bool(result.get("external_browser")),
        "allowedHosts": [str(h) for h in (result.get("allowed_hosts") or [])
                         if isinstance(h, str)],
        "loginUi": ui if isinstance(ui, dict) else {},
        "interaction": step if isinstance(step, dict) else None,
        "callbackInput": callback_input,
        "state": str(result.get("state") or ""),
    }


def _login_poll_view(result) -> dict:
    """归一 ``LoginPoll``：pending / done(+account) / failed。"""
    result = result if isinstance(result, dict) else {}
    view = {
        "state": str(result.get("state") or "pending"),
        "hint": str(result.get("hint") or ""),
    }
    if result.get("message"):
        view["message"] = str(result["message"])
    account = result.get("account")
    if isinstance(account, dict):
        view["secret"] = account.get("secret")
        view["public"] = account.get("public") if isinstance(account.get("public"), dict) else {}
        view["identity"] = str(account.get("identity") or "")
    return view


def _code_from_url(url: str) -> str:
    try:
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return ""
    for key in ("code", "authorization_code", "authCode"):
        values = query.get(key)
        if values and values[0]:
            return values[0]
    return ""



#: 托管登录信封里插件的字段白名单（见 trae 的 ``login_stage::context``）。
def _login_start_params(provider: str, flow: str, interaction: str,
                        index: int, variant: str, managed: bool,
                        extra_payload=None) -> dict:
    """写给插件 ``login.start`` 的入参。

    - 普通插件（zcode / dumate…）只认最小的 ``{methodIndex, flow}``：多塞字段
      会让它切到别的分支（实测 zcode 的 models.list 类问题同源）；
    - 托管型插件（trae）要求**恰好**那 8 个键，且 ``payload.methodIndex`` 必须
      等于托管上下文里的 methodIndex —— 顶层再带一个 methodIndex 会被判非法。
    """
    if not managed:
        params = {"methodIndex": int(index), "flow": flow}
        if isinstance(extra_payload, dict):
            params["payload"] = extra_payload
        return params
    inputs = {"variant": variant} if variant in ("solo", "cn") else {}
    return {
        "provider": provider,
        "flow": flow,
        "account": "",
        "method": "browser",
        "payload": {
            "methodIndex": int(index),
            "inputs": inputs,
            "locale": "zh-CN",
        },
        "interaction": interaction,
        "proxy": {},
    }


def _managed_envelope(provider: str, flow: str, interaction: str) -> dict:
    """托管流程的 poll/callback 信封：``payload`` 必须是 null。

    trae 的 ``login.poll`` / ``login.callback`` 都重新校验 ``context``，且明确
    拒绝任何非 null 的 ``payload``——授权码只走宿主，不进插件参数。
    """
    return {
        "provider": provider,
        "flow": flow,
        "account": "",
        "method": "browser",
        "payload": None,
        "interaction": interaction,
        "proxy": {},
    }


@router.post("/platforms/{platform}/login/start")
async def login_start(platform: str, body: dict,
                      user=Depends(require_user)):
    """发起插件声明的登录方式。

    流程标识由**主程序**分配（官方口径：交互式登录必须使用主程序分配的流程
    标识）；托管型插件还要求一个配套的 ``interaction``，宿主用它把「授权页 /
    回环回调 / 一次换码」绑到本次流程上。
    """
    p, provider = _platform(platform)
    _runtime_ready()
    body = body or {}
    try:
        index = int(body.get("methodIndex") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "methodIndex 必须是整数") from None
    view = await run_in_threadpool(runtime.provider, provider) or {}
    methods = view.get("loginMethods")
    methods = methods if isinstance(methods, list) else []
    method = methods[index] if 0 <= index < len(methods) else {}
    kind = str(method.get("kind") or "")
    managed = bool(view.get("managedLogin")) and kind == "browser"
    variant = str(body.get("variant") or "solo").strip() or "solo"
    if variant not in ("solo", "cn"):
        raise HTTPException(400, "variant 只能是 solo 或 cn")
    flow = ("managed_" if managed else "") + secrets.token_hex(16)
    interaction = "int_" + secrets.token_hex(16)
    if managed:
        try:
            await run_in_threadpool(
                runtime.managed_open, provider, flow, interaction, index,
                int(time.time() * 1000) + MANAGED_TTL_MS, variant)
        except PluginRuntimeError as exc:
            raise HTTPException(503, f"登记托管登录失败：{exc}") from exc
    params = _login_start_params(provider, flow, interaction, index, variant,
                                 managed, body.get("payload"))
    reply = await run_in_threadpool(runtime.invoke, provider, "login.start", params)
    result = _plugin_result(reply, "发起登录失败")
    return {"ok": True, "platform": platform, **_login_start_view(result, flow)}


@router.post("/platforms/{platform}/login/poll")
async def login_poll(platform: str, body: dict,
                     user=Depends(require_user)):
    """轮询登录进度；``state=done`` 时带回可入库的插件原生 secret。"""
    p, provider = _platform(platform)
    _runtime_ready()
    body = body or {}
    flow = str(body.get("flow") or "").strip()
    if not flow:
        raise HTTPException(400, "缺少 flow")
    if flow.startswith("managed_"):
        return {"ok": True, "platform": platform,
                **await _await_managed_login(provider, flow)}
    reply = await run_in_threadpool(
        runtime.invoke, provider, "login.poll", {"flow": flow})
    result = _plugin_result(reply, "轮询登录失败")
    return {"ok": True, "platform": platform, **_login_poll_view(result)}


async def _await_managed_login(provider: str, flow: str) -> dict:
    """托管流程的轮询。

    trae 的 ``login.poll`` 恒返回 pending（它把「有没有授权结果」完全交给宿主），
    所以这里以**宿主状态**为准：浏览器回调落到回环服务后宿主拿到授权码，此时
    才调一次插件 ``login.callback`` 去换码——换码是一次性的，不能每轮都调。
    """
    try:
        status = await run_in_threadpool(runtime.managed_status, flow)
    except PluginRuntimeError as exc:
        return {"state": "failed", "message": f"读取托管登录状态失败：{exc}"}
    if not status.get("ok") or status.get("state") == "closed":
        return {"state": "failed", "message": "托管登录流程已结束，请重新发起"}
    if status.get("state") == "done" and isinstance(status.get("account"), dict):
        return _login_poll_view({"state": "done", "account": status["account"]})
    if status.get("error"):
        return {"state": "failed", "message": str(status["error"])}
    if status.get("hasCode"):
        envelope = _managed_envelope(provider, flow, str(status.get("interaction") or ""))
        reply = await run_in_threadpool(
            runtime.invoke, provider, "login.callback", envelope)
        result = _plugin_result(reply, "完成登录失败")
        return _login_poll_view(result)
    return {"state": "pending", "hint": ""}


@router.post("/platforms/{platform}/login/callback")
async def login_callback(platform: str, body: dict,
                         user=Depends(require_user)):
    """回调型流程：把用户粘贴的授权回调链接交给插件（或宿主）换取账号。"""
    p, provider = _platform(platform)
    _runtime_ready()
    body = body or {}
    flow = str(body.get("flow") or "").strip()
    url = str(body.get("url") or body.get("callbackUrl") or "").strip()
    code = str(body.get("code") or "").strip() or _code_from_url(url)
    if not flow or not (url or code):
        raise HTTPException(400, "缺少 flow 或回调链接")
    if flow.startswith("managed_"):
        # 授权码只走宿主：插件明确拒绝在参数里看到它（payload 必须为 null）。
        try:
            await run_in_threadpool(runtime.managed_callback, flow, url or code)
        except PluginRuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "platform": platform,
                **await _await_managed_login(provider, flow)}
    reply = await run_in_threadpool(
        runtime.invoke, provider, "login.callback",
        {"flow": flow, "code": code, "url": url})
    result = _plugin_result(reply, "提交回调失败")
    return {"ok": True, "platform": platform, **_login_poll_view(result)}


@router.post("/platforms/{platform}/login/cancel")
async def login_cancel(platform: str, body: dict,
                       user=Depends(require_user)):
    """取消登录流程（关掉弹窗/离开页面时调用，避免插件侧残留）。"""
    p, provider = _platform(platform)
    body = body or {}
    flow = str(body.get("flow") or "").strip()
    if not flow:
        raise HTTPException(400, "缺少 flow")
    try:
        if flow.startswith("managed_"):
            # 托管流程：先把宿主侧的回环监听与流程记录收掉，再让插件收尾。
            await run_in_threadpool(runtime.managed_close, flow)
            await run_in_threadpool(
                runtime.invoke, provider, "login.cancel",
                {"provider": provider, "flow": flow})
        else:
            await run_in_threadpool(
                runtime.invoke, provider, "login.cancel", {"flow": flow})
    except Exception:  # noqa: BLE001 - 取消失败无需打扰用户
        pass
    return {"ok": True, "platform": platform}
