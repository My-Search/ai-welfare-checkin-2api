"""Magpie 动态平台的账号鉴权桥（普通用户，按账号归属）。

动态平台 ``magpie-<provider>`` 与内置平台走同一套账号/树/反代/签到/额度，
但鉴权方式由**插件自己声明**（API Key 或 OAuth），不能套内置平台的固定
AuthFlow。本路由把插件的鉴权方法翻译成前端可用的两个动作：

- ``POST /platforms/<platform>/auth``：API 方式直接返回可入库 credentials；
  OAuth 方式返回登录 URL + flowId，由前端轮询；
- ``GET /flows/<flowId>``：轮询 OAuth；成功后返回 credentials，交给现有
  ``POST /api/accounts``（添加）或 ``/api/accounts/<aid>/reauth``（覆盖）。

运行时的鉴权按 ``(provider, account)`` 分层；``magpieAccount`` 是本系统生成
的账号槽位 id（不是 vendor 的账号 id），同一 provider 可添加多个账号。
"""
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from .. import db
from .. import platforms as platform_registry
from ..core.auth import require_user
from ..plugin_runtime.kinds import RUNTIME_MAGPIE
from ..plugin_runtime.magpie import accounts
from ..plugin_runtime.magpie.runtime import runtime

router = APIRouter(prefix="/api/magpie", dependencies=[Depends(require_user)])

_FLOWS: dict[str, dict] = {}
_FLOWS_LOCK = threading.Lock()
_FLOW_TTL = 15 * 60


def _platform(platform: str, user_id: str):
    p = platform_registry.get(platform)
    if p is None:
        raise HTTPException(404, "该 Magpie 平台未安装/未启用")
    extra = p.spec.extra or {}
    if extra.get("pluginRuntime") != RUNTIME_MAGPIE:
        raise HTTPException(400, "该平台不是 Magpie 插件平台")
    provider = str(extra.get("pluginProvider") or "").strip()
    if not provider:
        raise HTTPException(500, "平台缺少 provider 声明")
    return p, provider


def _runtime_ready():
    status = runtime.ensure_started()
    if not status.get("running"):
        raise HTTPException(503, status.get("error") or "Magpie 运行时未启动")
    return status


def _credentials(provider: str, account: str, auth: dict) -> dict:
    return accounts.credentials(provider, account, auth)


def _clean_flows() -> None:
    now = time.time()
    with _FLOWS_LOCK:
        for flow_id in [k for k, v in _FLOWS.items()
                        if now - float(v.get("at") or 0) > _FLOW_TTL]:
            _FLOWS.pop(flow_id, None)


def _flow_owned(flow_id: str, user_id: str) -> dict:
    _clean_flows()
    with _FLOWS_LOCK:
        record = _FLOWS.get(flow_id)
    if not record or record.get("user_id") != user_id:
        raise HTTPException(404, "OAuth 流程不存在或已过期")
    return record


@router.get("/platforms/{platform}")
async def platform_auth_info(platform: str, user=Depends(require_user)):
    """前端添加账号时读取：provider、鉴权方式、静态模型。"""
    p, provider = _platform(platform, user["id"])
    status = _runtime_ready()
    item = await run_in_threadpool(runtime.provider, provider)
    if item is None:
        raise HTTPException(503, f"运行时不健康或没有 provider {provider}")
    return {
        "platform": platform,
        "provider": item,
        "methods": (item.get("auth") or {}).get("methods") or [],
        "models": item.get("models") or [],
        "runtime": status,
    }


@router.post("/platforms/{platform}/import-current")
async def import_current_auth(platform: str, body: dict, user=Depends(require_user)):
    """把插件市场里已经鉴权好的 provider 凭证直接落成一个账号。

    插件市场的「鉴权」按钮只写 ``magpie/auth.json``，过去不会出现在账号树里；
    这里补上最后一公里：已授权 → 账号（同一 uid 幂等更新，不重复创建）。
    """
    p, provider = _platform(platform, user["id"])
    _runtime_ready()
    slots = accounts.auth_slots(provider)
    slot = str((body or {}).get("account_id") or "").strip()
    if slot not in slots:
        slot = "default" if "default" in slots else (next(iter(slots), ""))
    auth = slots.get(slot) if slot else None
    if not isinstance(auth, dict) or not auth:
        raise HTTPException(400, "该 provider 还没有鉴权，请先完成鉴权")

    result = accounts.import_slot(
        provider, slot, auth, user["id"],
        name=str((body or {}).get("name") or "").strip(),
        group_id=str((body or {}).get("group_id") or f"root:{platform}"),
        platform=platform, checkin=True, enable_existing=True)
    if result is None:
        raise HTTPException(400, "该平台不是可用的 Magpie 平台")
    return result


@router.post("/platforms/{platform}/auth")
async def platform_auth(platform: str, body: dict, user=Depends(require_user)):
    """按插件鉴权方式发起/保存。API 直接返回 credentials；OAuth 返回 flow。"""
    p, provider = _platform(platform, user["id"])
    _runtime_ready()
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        raise HTTPException(400, "index 必须是整数") from None
    inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
    account = str(body.get("account_id") or "").strip() or uuid.uuid4().hex

    info = await run_in_threadpool(runtime.provider, provider, account)
    if info is None:
        raise HTTPException(503, f"运行时不健康或没有 provider {provider}")
    methods = (info.get("auth") or {}).get("methods") or []
    method = next((m for m in methods if int(m.get("index", -1)) == index), None)
    if method is None:
        raise HTTPException(400, "鉴权方式不存在")
    if str(method.get("type") or "").lower() == "api":
        # 统一交给宿主 /method 处理（对齐 Agent2API provider.mjs 的 normalize）：
        # - needsKey 为真才要单独的 API Key；
        # - 粘贴的 JSON（插件导出的账号文件 / JWT.json）直接走凭据解析；
        # - 其余交给插件自己的 authorize 校验。
        inputs = dict(inputs or {})
        key = str(body.get("key") or inputs.get("key") or inputs.get("apiKey") or "").strip()
        needs_key = method.get("needsKey")
        if needs_key is None:
            needs_key = not method.get("keyless") and not method.get("keyAsked")
        if needs_key and not key:
            raise HTTPException(400, "缺少 API Key")
        try:
            await run_in_threadpool(
                runtime.auth_method, provider, index, inputs, account, key=key)
        except Exception as exc:  # noqa: BLE001 - 上游/运行时错误直接展示
            raise HTTPException(400, f"鉴权未通过：{exc}") from exc
        slots = accounts.auth_slots(provider)
        auth = slots.get(account) if isinstance(slots, dict) else None
        if not isinstance(auth, dict) or not auth:
            raise HTTPException(502, "插件没有返回可保存的凭证")
        try:
            models = await run_in_threadpool(runtime.models, provider, account)
        except Exception:  # noqa: BLE001 - 模型列表失败不影响保存凭证
            models = {}
        return {
            "ok": True,
            "oauth": False,
            "platform": platform,
            "provider": provider,
            "accountId": account,
            "credentials": _credentials(provider, account, auth),
            "models": models.get("models") or [],
        }

    try:
        result = await run_in_threadpool(
            runtime.auth_method, provider, index, inputs, account)
    except Exception as exc:  # noqa: BLE001 - 例如服务器缺少 DevEco 协议记录
        # 用 400 而不是 502：插件启动失败的说明（如需要本机协议记录）应原样
        # 穿过 Cloudflare 等反代展示给用户，避免被替换成通用 502 错误页。
        raise HTTPException(400, str(exc)) from exc
    flow_id = str(result.get("flowId") or "").strip()
    if not flow_id:
        raise HTTPException(502, "插件没有返回 OAuth flow")
    with _FLOWS_LOCK:
        _FLOWS[flow_id] = {
            "user_id": user["id"],
            "platform": platform,
            "provider": provider,
            "account": account,
            "at": time.time(),
        }
    mode = str(result.get("method") or "auto")
    manual = bool(result.get("manualCallback"))
    ports = result.get("loopbackPorts") if isinstance(result.get("loopbackPorts"), list) else []
    return {
        "ok": True,
        "oauth": True,
        "platform": platform,
        "provider": provider,
        "accountId": account,
        "flowId": flow_id,
        "url": result.get("url") or "",
        "instructions": result.get("instructions") or "",
        "status": result.get("status") or "pending",
        # "code"：插件要用户把短信验证码 / 回调链接交给宿主才能完成登录
        # （AutoClaw/Loomy 短信验证码、Raccoon 粘贴回调）；"auto" 由插件自己等回调。
        # manualCallback：auto 方式，但授权页回调到本机回环端口（如 DevEco ?port=10101），
        # 远程/容器部署可粘贴浏览器最终地址，由宿主重放到本机端口。
        "method": mode,
        "acceptsCode": mode == "code",
        "manualCallback": manual,
        # callbackInput：让用户提交「回调地址」还是「验证码」；
        # browserMode：宿主开页 / 插件自己开 / 不能开页（本机客户端方式）。
        "callbackInput": str(result.get("callbackInput") or "url"),
        "browserMode": str(result.get("browserMode") or "choice"),
        "loopbackPorts": [str(p) for p in ports],
    }


@router.post("/flows/{flow_id}/code")
async def platform_flow_code(flow_id: str, body: dict, user=Depends(require_user)):
    """method=code 的 OAuth 流程：提交短信验证码 / 授权回调链接。

    插件（host.mjs）把 callback 留到用户提交后才调用、且只消费一次；成功后直接
    复用 ``platform_flow`` 的收尾逻辑返回可入库凭证，失败则结束该 flow。
    """
    record = _flow_owned(flow_id, user["id"])
    _runtime_ready()
    code = str((body or {}).get("code") or "").strip()
    if not code:
        raise HTTPException(400, "请填写验证码或回调链接")
    try:
        data = await run_in_threadpool(runtime.oauth_code, flow_id, code)
    except Exception as exc:  # noqa: BLE001 - 运行时/插件错误直接展示
        raise HTTPException(400, f"提交失败：{exc}") from exc
    status = str(data.get("status") or "pending")
    if status == "failed":
        with _FLOWS_LOCK:
            _FLOWS.pop(flow_id, None)
        return {"status": "failed", "error": data.get("error") or "验证码校验失败"}
    if status == "success":
        return await platform_flow(flow_id, user)
    return {
        "status": "pending",
        "error": str(data.get("error") or ""),
        "hint": str(data.get("hint") or ""),
        "nextUrl": str(data.get("nextUrl") or ""),
        "retryable": bool(data.get("retryable")),
    }


@router.get("/flows/{flow_id}")
async def platform_flow(flow_id: str, user=Depends(require_user)):
    record = _flow_owned(flow_id, user["id"])
    runtime_status = _runtime_ready()
    data = await run_in_threadpool(runtime.flow, flow_id, True)
    status = str(data.get("status") or "pending")
    if status == "pending":
        ports = data.get("loopbackPorts") if isinstance(data.get("loopbackPorts"), list) else []
        return {"status": "pending",
                "method": str(data.get("method") or "auto"),
                "acceptsCode": bool(data.get("acceptsCode")),
                "manualCallback": bool(data.get("manualCallback")),
                "callbackInput": str(data.get("callbackInput") or "url"),
                "browserMode": str(data.get("browserMode") or "choice"),
                "loopbackPorts": [str(p) for p in ports],
                "url": str(data.get("url") or ""),
                "instructions": data.get("instructions") or "",
                "runtime": runtime_status}
    if status != "success":
        with _FLOWS_LOCK:
            _FLOWS.pop(flow_id, None)
        return {"status": "failed", "error": data.get("error") or "OAuth 未完成"}
    auth = data.get("authFull")
    if not isinstance(auth, dict) or not auth:
        auth = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    creds = _credentials(record["provider"], record["account"], auth)
    with _FLOWS_LOCK:
        _FLOWS.pop(flow_id, None)
    return {
        "status": "done",
        "credentials": creds,
        "uid": creds.get("magpieUid") or "",
        "platform": record["platform"],
        "provider": record["provider"],
        "accountId": record["account"],
    }


@router.get("/accounts/{aid}/context")
async def account_context(aid: str, user=Depends(require_user)):
    """重新鉴权时读取该账号的 provider/account 槽位。"""
    a = db.get_account(aid, user["id"])
    if not a:
        raise HTTPException(404, "账号不存在")
    p, provider = _platform(a["platform"], user["id"])
    try:
        import json
        cred = json.loads(a.get("credentials") or "{}")
    except (ValueError, TypeError):
        cred = {}
    if not isinstance(cred, dict):
        cred = {}
    account = str(cred.get("magpieAccount") or "").strip()
    if not account:
        raise HTTPException(400, "该账号不是 Magpie 插件账号")
    info = await run_in_threadpool(runtime.provider, provider, account)
    return {
        "platform": a["platform"],
        "provider": provider,
        "accountId": account,
        "methods": (info or {}).get("auth", {}).get("methods") or [],
        "configured": bool((info or {}).get("auth", {}).get("configured")),
    }