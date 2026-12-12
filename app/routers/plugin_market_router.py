"""插件市场 API（仅管理员）。

所有网络/进程/安装动作都放线程池：目录抓取、sidecar 启停、包下载都是同步
阻塞调用，直接放在事件循环里会拖垮其它请求。
"""
from fastapi import (APIRouter, Depends, File, HTTPException, Request,
                     UploadFile)
from fastapi.concurrency import run_in_threadpool

from .. import platforms as platform_registry
from ..core.auth import require_admin
from ..platforms._registry import reset_cache
from ..plugin_market import adapters, service
from ..plugin_market.errors import MarketError
from ..plugin_market.icons import resolve_icon
from ..plugin_runtime.errors import PluginRuntimeError
from ..plugin_runtime.kinds import RUNTIME_MAGPIE, RUNTIME_WASM
from ..plugin_runtime.magpie import accounts as magpie_accounts
from ..plugin_runtime.magpie.runtime import runtime as magpie_runtime
from ..plugin_runtime.wasm.runtime import runtime as wasm_runtime
from ..services.proxy import entry_sync

router = APIRouter(prefix="/api/plugin-market",
                    dependencies=[Depends(require_admin)])


def _market_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, (MarketError, ValueError)):
        return HTTPException(400, str(exc))
    if isinstance(exc, PluginRuntimeError):
        return HTTPException(502, str(exc))
    return HTTPException(500, str(exc))


def _import_provider_safe(provider: str, user_id: str) -> None:
    """鉴权成功后把授权槽位落成账号；失败不反向打断鉴权主流程。"""
    try:
        magpie_accounts.import_provider(
            provider, user_id, enable_existing=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
@router.get("/entries")
async def entries(q: str = "", source: str = "", refresh: str = ""):
    try:
        return await run_in_threadpool(
            service.catalog, refresh in ("1", "true", "yes"), q, source)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/refresh")
async def refresh():
    try:
        return await run_in_threadpool(service.catalog, True, "", "")
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/install")
async def install_plugin(body: dict, request: Request,
                         user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    version = str(body.get("version") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        result = await run_in_threadpool(
            service.install, entry_id, version, user["id"])
        # 本仓库平台带自有路由（OAuth / 领取）：装完即挂载，无需重启。
        for key in result.get("mount") or []:
            p = platform_registry.get(key)
            if p is not None:
                platform_registry.mount_routers(request.app, p)
        # 新平台安装：后台对齐所有用户的规则方式入口（不阻塞安装响应）。
        for platform in result.get("platforms") or []:
            entry_sync.platform_installed(platform)
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/uninstall")
async def uninstall_plugin(body: dict, user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    if not entry_id:
        raise HTTPException(400, "缺少插件 id")
    try:
        return await run_in_threadpool(
            service.uninstall, entry_id, user["id"])
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/enable")
async def enable_plugin(body: dict, user=Depends(require_admin)):
    entry_id = str(body.get("id") or "").strip()
    enabled = body.get("enabled")
    if not entry_id or not isinstance(enabled, bool):
        raise HTTPException(400, "缺少插件 id / enabled")
    try:
        result = await run_in_threadpool(
            service.set_enabled, entry_id, enabled, user["id"])
        # 重新启用平台同样视为「新平台加入」：后台按规则补齐成员。
        for platform in result.get("platforms") or []:
            entry_sync.platform_installed(platform)
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/cleanup-unused")
async def cleanup_unused_plugins(body: dict | None = None,
                                 user=Depends(require_admin)):
    """一键清理所有没有账号的已安装插件；dry_run 只返回候选清单。"""
    body = body or {}
    dry_run = bool(body.get("dryRun"))
    try:
        return await run_in_threadpool(
            service.cleanup_unused, dry_run)
    except Exception as exc:
        raise _market_error(exc) from exc


# ---------------------------------------------------------------------------
# Magpie 运行时
# ---------------------------------------------------------------------------
@router.get("/magpie/runtime")
async def magpie_runtime_status():
    return await run_in_threadpool(magpie_runtime.status)


@router.post("/magpie/start")
async def magpie_start():
    return await run_in_threadpool(magpie_runtime.ensure_started)


@router.post("/magpie/reload")
async def magpie_reload():
    try:
        return await run_in_threadpool(magpie_runtime.reload)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/stop")
async def magpie_stop():
    await run_in_threadpool(magpie_runtime.stop)
    return await run_in_threadpool(magpie_runtime.status)


@router.get("/magpie/providers")
async def magpie_providers(user=Depends(require_admin)):
    status = await run_in_threadpool(magpie_runtime.ensure_started)
    if not status.get("running"):
        return {"runtime": status, "providers": []}
    try:
        items = await run_in_threadpool(magpie_runtime.providers)
    except Exception as exc:
        return {"runtime": status, "providers": [], "error": str(exc)}
    from .. import db
    from ..plugin_runtime.magpie import registry as magpie_registry
    by_provider = adapters.get(RUNTIME_MAGPIE).provider_map()
    icons: dict[str, str] = {}
    for record in magpie_registry.list_installed():
        icon = str(record.get("icon") or "").strip()
        if not icon:
            continue
        for provider in record.get("providers") or []:
            icons[str(provider)] = icon
    counts: dict[str, int] = {}
    for a in db.list_accounts(user["id"]):
        counts[a["platform"]] = counts.get(a["platform"], 0) + 1
    for item in items:
        provider = str(item.get("id") or "")
        key = by_provider.get(provider, "")
        item["platform"] = key
        item["accounts"] = counts.get(key, 0) if key else 0
        item["icon"] = resolve_icon(
            str(item.get("icon") or "") or icons.get(provider, ""))
    return {"runtime": status, "providers": items}


@router.get("/magpie/models/{provider}")
async def magpie_models(provider: str):
    try:
        return await run_in_threadpool(magpie_runtime.models, provider)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/auth")
async def magpie_auth(body: dict, user=Depends(require_admin)):
    provider = str(body.get("provider") or "").strip()
    auth = body.get("auth")
    if not provider or not isinstance(auth, dict):
        raise HTTPException(400, "缺少 provider / auth")
    try:
        result = await run_in_threadpool(
            magpie_runtime.set_auth, provider, auth)
        await run_in_threadpool(_import_provider_safe, provider, user["id"])
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/auth/method")
async def magpie_auth_method(body: dict, user=Depends(require_admin)):
    provider = str(body.get("provider") or "").strip()
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        raise HTTPException(400, "index 必须是整数") from None
    inputs = body.get("inputs") if isinstance(body.get("inputs"), dict) else {}
    if not provider:
        raise HTTPException(400, "缺少 provider")
    try:
        result = await run_in_threadpool(
            magpie_runtime.auth_method, provider, index, inputs)
        if isinstance(result, dict) and result.get("auth"):
            await run_in_threadpool(_import_provider_safe, provider, user["id"])
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.get("/magpie/oauth/{flow_id}")
async def magpie_oauth(flow_id: str, user=Depends(require_admin)):
    try:
        result = await run_in_threadpool(magpie_runtime.flow, flow_id)
        if isinstance(result, dict) and result.get("status") == "success":
            provider = str(result.get("provider") or "").strip()
            if provider:
                await run_in_threadpool(_import_provider_safe, provider, user["id"])
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/oauth/{flow_id}/code")
async def magpie_oauth_code(flow_id: str, body: dict,
                            user=Depends(require_admin)):
    code = str((body or {}).get("code") or (body or {}).get("url") or "").strip()
    if not code:
        raise HTTPException(400, "请填写验证码或回调链接")
    try:
        result = await run_in_threadpool(
            magpie_runtime.oauth_code, flow_id, code)
        if isinstance(result, dict) and result.get("status") == "success":
            provider = str(result.get("provider") or "").strip()
            if provider:
                await run_in_threadpool(_import_provider_safe, provider, user["id"])
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


@router.get("/magpie/providers/{provider}/options")
async def magpie_provider_options(provider: str):
    try:
        return await run_in_threadpool(magpie_runtime.provider_options, provider)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/providers/{provider}/options")
async def magpie_set_provider_options(provider: str, body: dict,
                                      user=Depends(require_admin)):
    options = (body or {}).get("options")
    if not isinstance(options, dict):
        options = {k: v for k, v in (body or {}).items() if k != "options"}
    try:
        return await run_in_threadpool(
            magpie_runtime.set_provider_options, provider, options)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/usage")
async def magpie_usage(body: dict):
    provider = str(body.get("provider") or "").strip()
    if not provider:
        raise HTTPException(400, "缺少 provider")
    try:
        return await run_in_threadpool(magpie_runtime.usage, provider)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/checkin")
async def magpie_checkin(body: dict):
    provider = str(body.get("provider") or "").strip()
    if not provider:
        raise HTTPException(400, "缺少 provider")
    try:
        return await run_in_threadpool(magpie_runtime.checkin, provider)
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/magpie/connect")
async def magpie_connect(user=Depends(require_admin)):
    try:
        result = await run_in_threadpool(
            service.connect_magpie_gateway, user["id"])
        # 接入运行时也是「新平台加入」：按规则补齐命中该平台的入口成员
        if result.get("platform"):
            entry_sync.platform_joined(user["id"], result["platform"])
        return result
    except Exception as exc:
        raise _market_error(exc) from exc


# ---------------------------------------------------------------------------
# 自研 WASM 插件宿主
# ---------------------------------------------------------------------------
_KNOWN_PLATFORMS: set[str] = set()
_KNOWN_PLATFORMS_READY = False


def _after_host_change() -> None:
    service.reconcile_plugin_platforms()
    reset_cache()
    # WASM 宿主重载/插件上传/启停也会新增平台：对比平台集合，把新加入的平台
    # 交给规则同步（后台线程）。首次调用只建立基线，不把存量平台当新平台。
    global _KNOWN_PLATFORMS_READY
    keys = set(platform_registry.keys())
    if not _KNOWN_PLATFORMS_READY:
        _KNOWN_PLATFORMS.clear()
        _KNOWN_PLATFORMS.update(keys)
        _KNOWN_PLATFORMS_READY = True
        return
    for platform in keys - _KNOWN_PLATFORMS:
        entry_sync.platform_installed(platform)
    _KNOWN_PLATFORMS.clear()
    _KNOWN_PLATFORMS.update(keys)


@router.get("/wasm/runtime")
async def wasm_runtime_status():
    return await run_in_threadpool(wasm_runtime.status)


@router.post("/wasm/start")
async def wasm_start():
    try:
        status = await run_in_threadpool(wasm_runtime.ensure_started)
        await run_in_threadpool(_after_host_change)
        return status
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/wasm/reload")
async def wasm_reload():
    try:
        status = await run_in_threadpool(wasm_runtime.reload)
        await run_in_threadpool(_after_host_change)
        return status
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/wasm/stop")
async def wasm_stop():
    await run_in_threadpool(wasm_runtime.stop)
    return await run_in_threadpool(wasm_runtime.status)


@router.get("/wasm/providers")
async def wasm_providers(user=Depends(require_admin)):
    from .. import db
    from ..plugin_runtime.dynamic import brand_logo
    from ..plugin_runtime.wasm import registry as wasm_registry

    installed = await run_in_threadpool(wasm_registry.list_installed)
    status = await run_in_threadpool(wasm_runtime.status)
    live: dict[str, dict] = {}
    if status.get("running"):
        try:
            for item in await run_in_threadpool(wasm_runtime.providers):
                live[str(item.get("id") or "")] = item
        except Exception:
            live = {}

    by_provider = adapters.get(RUNTIME_WASM).provider_map()
    counts: dict[str, int] = {}
    for a in db.list_accounts(user["id"]):
        counts[a["platform"]] = counts.get(a["platform"], 0) + 1

    rows = []
    for record in installed:
        provider = str(record.get("provider") or "")
        key = by_provider.get(provider, f"wasm-{provider}")
        view = live.get(provider) or {}
        rows.append({
            "id": record.get("id"),
            "provider": provider,
            "label": record.get("label") or view.get("label") or provider,
            "version": record.get("version") or "",
            "enabled": bool(record.get("enabled", True)),
            "platform": key,
            "logo": brand_logo(record, provider),
            "icon": resolve_icon(str(record.get("icon") or "")),
            "accounts": counts.get(key, 0),
            "ready": bool(view.get("ready")),
            "error": view.get("error") or "",
            "capabilities": view.get("capabilities") or [],
        })
    return {"runtime": status, "providers": rows}


@router.post("/wasm/plugins/upload")
async def wasm_plugin_upload(user=Depends(require_admin),
                             file: UploadFile = File(...)):
    from .. import config

    data = await file.read()
    if len(data) > config.PLUGIN_PACKAGE_MAX:
        raise HTTPException(
            413, f"插件包过大（上限 {config.PLUGIN_PACKAGE_MAX // 1024 // 1024}MB）")
    try:
        record = await run_in_threadpool(wasm_runtime.install_from_zip, data)
        await run_in_threadpool(wasm_runtime.reload)
        await run_in_threadpool(_after_host_change)
        return {"ok": True, "plugin": record}
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/wasm/plugins/discover")
async def wasm_plugin_discover(body: dict | None = None,
                               user=Depends(require_admin)):
    from pathlib import Path

    body = body or {}
    try:
        if body.get("root"):
            result = await run_in_threadpool(
                wasm_runtime.import_library, Path(str(body["root"])))
        else:
            result = await run_in_threadpool(
                wasm_runtime.adopt_local_library, True)
        if result.get("added"):
            await run_in_threadpool(wasm_runtime.reload)
            await run_in_threadpool(_after_host_change)
        return {"ok": True, **result}
    except Exception as exc:
        raise _market_error(exc) from exc


@router.post("/wasm/plugins/toggle")
async def wasm_plugin_toggle(body: dict):
    from ..plugin_runtime.wasm import registry as wasm_registry

    plugin_id = str((body or {}).get("id") or "").strip()
    if not plugin_id:
        raise HTTPException(400, "缺少插件 id")
    enabled = bool((body or {}).get("enabled", True))
    record = await run_in_threadpool(
        wasm_registry.set_enabled, plugin_id, enabled)
    if record is None:
        raise HTTPException(404, "插件不存在")
    await run_in_threadpool(wasm_runtime.reload)
    await run_in_threadpool(_after_host_change)
    return {"ok": True, "plugin": record}


@router.post("/wasm/plugins/uninstall")
async def wasm_plugin_uninstall(body: dict):
    from ..plugin_runtime.wasm import registry as wasm_registry

    plugin_id = str((body or {}).get("id") or "").strip()
    if not plugin_id:
        raise HTTPException(400, "缺少插件 id")
    record = wasm_registry.get_installed(plugin_id)
    ok = await run_in_threadpool(wasm_runtime.uninstall, plugin_id)
    await run_in_threadpool(wasm_runtime.reload)
    await run_in_threadpool(_after_host_change)
    # 插件没了，平台映射随之消失：摘掉聚合路由里指向它的成员。
    if ok and record is not None:
        provider = str(record.get("provider") or "")
        key = adapters.get(RUNTIME_WASM).provider_map().get(provider, "")
        if key:
            entry_sync.platform_removed([key])
    return {"ok": bool(ok)}


@router.get("/wasm/providers/{provider}/models")
async def wasm_provider_models(provider: str):
    try:
        reply = await run_in_threadpool(
            wasm_runtime.invoke, provider, "models.list", {})
    except Exception as exc:
        raise _market_error(exc) from exc
    if isinstance(reply, dict) and reply.get("error"):
        err = reply["error"]
        raise HTTPException(
            400, err.get("message") if isinstance(err, dict) else str(err))
    result = reply.get("result") if isinstance(reply, dict) else None
    models = (result or {}).get("models") if isinstance(result, dict) else None
    return {"provider": provider, "models": models or []}


@router.post("/wasm/providers/{provider}/hostcall")
async def wasm_provider_hostcall(provider: str, body: dict):
    """直接验证宿主内部能力（``state.*`` / ``catalog.get`` / ``ledger.*``）。"""
    from .. import config

    if not getattr(config, "WASM_RUNTIME_DEBUG", False):
        raise HTTPException(404, "hostcall 诊断通道未开启（WASM_RUNTIME_DEBUG=1）")
    method = str((body or {}).get("method") or "").strip()
    if not method:
        raise HTTPException(400, "缺少 host 方法名")
    params = (body or {}).get("params")
    if not isinstance(params, dict):
        params = {}
    try:
        return await run_in_threadpool(
            wasm_runtime.hostcall, provider, method, params)
    except Exception as exc:
        raise _market_error(exc) from exc