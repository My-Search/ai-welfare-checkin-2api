"""插件市场服务门面：目录聚合、安装/启停/卸载、运行时接入。

前端只经这里与市场交互；动作按 ``MarketEntry.runtime`` 分派给适配器：

- ``native-python`` → 写平台启用清单（代码随进程加载）；
- ``magpie`` → ``installer`` 落盘 + sidecar 重载，每个 provider 映射成平台；
- ``wasm`` → 自研 WASM 宿主落盘 + 重载，每个 provider 映射成平台。

**不连任何外部 Agent2API 进程**：provider 插件只有两条本地执行路径。
"""
import threading
import time

from .. import db
from .. import platforms as platform_registry
from ..platforms import installed as installed_store
from ..plugin_runtime.kinds import SIDECAR_RUNTIMES
from ..plugin_runtime.magpie.runtime import runtime as magpie_runtime
from ..services import providers as providers_service
from ..services.proxy import entry_sync
from . import adapters, model, sources, store
from .errors import MarketError

# 目录对象缓存：安装/卸载/启停紧接在同一次页面操作之后，不能为了拿
# source_ref 再走一遍 10 秒级网络；动作完成时显式作废。
_ENTRY_CACHE = {"at": 0.0, "entries": [], "warnings": []}
_ENTRY_LOCK = threading.Lock()
_ENTRY_TTL = 90
# 目录构建单飞：首屏冷缓存要抓多个远程源，重复点击/多个页面同时打开
# 不能各跑一遍，否则网络与 CPU 成倍放大。
_BUILD_LOCK = threading.Lock()

# 安装/卸载/启停与自动更新串行：同一时刻只允许一个插件落盘动作。
_ACTION_LOCK = threading.RLock()


def _sort(entries: list[model.MarketEntry]) -> list[model.MarketEntry]:
    runtime_rank = {model.RUNTIME_NATIVE: 0, model.RUNTIME_MAGPIE: 1,
                    model.RUNTIME_WASM: 2}
    publisher_rank = {"official": 0, "recommended": 1, "community": 2,
                      "third-party": 3, "local": 4}
    return sorted(entries, key=lambda e: (
        0 if e.installed else 1,
        runtime_rank.get(e.runtime, 3),
        0 if e.compatibility != model.COMPAT_UNSUPPORTED else 1,
        publisher_rank.get(e.publisher, 5),
        int(e.meta.get("order", 500)) if e.runtime == model.RUNTIME_NATIVE else 0,
        e.title.lower(),
    ))


def invalidate_cache() -> None:
    with _ENTRY_LOCK:
        _ENTRY_CACHE["at"] = 0.0


def _cached_entries() -> tuple[list[model.MarketEntry], list[str]] | None:
    """TTL 内的目录快照；空目录也缓存，避免无条目时反复抓远程源。"""
    with _ENTRY_LOCK:
        if _ENTRY_CACHE["at"] and time.time() - _ENTRY_CACHE["at"] < _ENTRY_TTL:
            return list(_ENTRY_CACHE["entries"]), list(_ENTRY_CACHE["warnings"])
    return None


def _all_entries(force: bool = False) -> tuple[list[model.MarketEntry], list[str]]:
    from concurrent.futures import ThreadPoolExecutor

    if not force:
        cached = _cached_entries()
        if cached is not None:
            return cached
    with _BUILD_LOCK:
        # 等锁期间可能已有别的请求构建完成，再查一次避免重复抓取。
        if not force:
            cached = _cached_entries()
            if cached is not None:
                return cached
        warnings: list[str] = []
        entries: list[model.MarketEntry] = sources.native_entries()
        # 三个远程源互不依赖：并发抓，首屏等待取最大值而不是相加。
        with ThreadPoolExecutor(max_workers=3) as pool:
            magpie_future = pool.submit(sources.magpie_entries, force)
            github_future = pool.submit(sources.github_entries, force)
            a2p_future = pool.submit(sources.agent2providers_entries, force)
            magpie_list, w = magpie_future.result()
            github_list, w2 = github_future.result()
            a2p_list, w3 = a2p_future.result()
        warnings.extend(w)
        warnings.extend(w2)
        warnings.extend(w3)
        # 已装的 GitHub 三方包再逐仓库直查 API：不受 topic 榜单前 30 限制，
        # 跌出榜单的包也能拿到最新 pushed_at 判断更新；按 id 合并，直查结果优先。
        github_list, extra_w = _merge_github_repos(github_list, force)
        warnings.extend(extra_w)
        entries.extend(magpie_list)
        entries.extend(github_list)
        entries.extend(a2p_list)
        entries = adapters.annotate(entries)
        with _ENTRY_LOCK:
            _ENTRY_CACHE.update({"at": time.time(), "entries": entries,
                                 "warnings": warnings})
        return entries, warnings


def _merge_github_repos(
        topic_entries: list[model.MarketEntry],
        force: bool) -> tuple[list[model.MarketEntry], list[str]]:
    """把已装 GitHub 仓库的直查结果并入 topic 榜单条目（同 id 用直查结果）。

    返回 ``(合并后的列表, 直查产生的 warnings)``；没有已装 GitHub 包时原样返回。
    """
    from ..plugin_runtime.magpie import registry as magpie_registry

    installed = {str(r.get("id") or "") for r in magpie_registry.list_installed()
                 if str(r.get("source") or "") == "github"}
    if not installed:
        return topic_entries, []
    repos: list[str] = []
    for entry in topic_entries:
        if entry.id in installed and entry.name not in repos:
            repos.append(entry.name)
    for record in magpie_registry.list_installed():
        if str(record.get("source") or "") != "github":
            continue
        repo = str((record.get("sourceRef") or {}).get("repository") or "").strip()
        if repo and repo not in repos:
            repos.append(repo)
    if not repos:
        return topic_entries, []
    fresh, warnings = sources.github_repo_entries(repos, force=force)
    by_id = {e.id: e for e in fresh}
    topic_ids = {e.id for e in topic_entries}
    merged = [by_id.get(e.id, e) for e in topic_entries]
    merged.extend(e for e in fresh if e.id not in topic_ids)
    return merged, warnings


def catalog(force: bool = False, query: str = "", source: str = "") -> dict:
    """聚合目录。本地源恒成功；远程源失败时回退缓存并给 warning。"""
    entries, warnings = _all_entries(force=force)
    q = (query or "").strip().lower()
    if q:
        entries = [e for e in entries if q in " ".join((
            e.id, e.name, e.title, e.description, " ".join(e.providers))).lower()]
    if source:
        entries = [e for e in entries if e.source == source]
    entries = _sort(entries)
    return {
        "entries": [e.public() for e in entries],
        "warnings": warnings,
        "sources": sources.source_labels(),
        "runtimes": adapters.statuses(),
        "counts": {
            "total": len(entries),
            "installed": sum(1 for e in entries if e.installed),
            "magpie": sum(1 for e in entries if e.runtime == model.RUNTIME_MAGPIE),
            "wasm": sum(1 for e in entries if e.runtime == model.RUNTIME_WASM),
        },
    }


def _find_entry(entry_id: str) -> model.MarketEntry:
    entries, _ = _all_entries()
    for entry in entries:
        if entry.id == entry_id:
            return entry
    raise MarketError(f"目录里没有插件 {entry_id}")


def _installed_entry(entry_id: str) -> model.MarketEntry:
    """启停/卸载用的条目：只读本地登记表，不碰远程目录。

    卸载是「收拾现场」的动作：离线、目录源故障、插件已从官方目录下架时都
    必须做得了，所以这里不走 ``_find_entry``。
    """
    if entry_id.startswith("native:"):
        key = entry_id[len("native:"):]
        if key:
            return model.MarketEntry(
                id=entry_id, name=key, title=key, source="native",
                runtime=model.RUNTIME_NATIVE,
                source_ref={"kind": "native", "key": key})
    for runtime in SIDECAR_RUNTIMES:
        for entry in adapters.get(runtime).local_entries():
            if entry.id == entry_id:
                return entry
    raise MarketError(f"插件 {entry_id} 未安装")


def _adapter_for(entry: model.MarketEntry):
    adapter = adapters.get(entry.runtime)
    if adapter is None:
        raise MarketError(
            entry.compatibility_note or "该插件不属于本地运行时支持的类型")
    return adapter


def install(entry_id: str, version: str = "", user_id: str = "") -> dict:
    entry = _find_entry(entry_id)
    if entry.compatibility == model.COMPAT_UNSUPPORTED and entry.runtime != model.RUNTIME_NATIVE:
        raise MarketError(entry.compatibility_note or "该插件不属于本地运行时支持的类型")
    with _ACTION_LOCK:
        result = _adapter_for(entry).install(entry, version, user_id)
        reconcile_plugin_platforms()
        invalidate_cache()
    return result


def _uninstall(entry: model.MarketEntry, user_id: str, force: bool) -> dict:
    """卸载的唯一实现：账号守卫 → 适配器卸载 → 平台映射对齐 → 摘掉反代入口。

    调用方须持有 ``_ACTION_LOCK``。
    """
    adapter = _adapter_for(entry)
    # 先取卸载前的平台映射：卸载后 key 已从注册表消失，查不回来。
    keys = adapter.owned_keys(entry)
    result = adapter.uninstall(entry, user_id, force=force)
    reconcile_plugin_platforms()
    invalidate_cache()
    if keys:
        entry_sync.platform_removed(keys)
    return result


def uninstall(entry_id: str, user_id: str, force: bool = False) -> dict:
    """按市场条目卸载；``force=True`` 连同全部用户在该插件下的账号一起删。"""
    with _ACTION_LOCK:
        return _uninstall(_installed_entry(entry_id), user_id, force)


def uninstall_native(key: str, user_id: str, force: bool = False) -> dict:
    """插件中心卸载本仓库平台：与市场卸载同一条路径（同一套账号守卫与级联规则）。"""
    with _ACTION_LOCK:
        result = _uninstall(_installed_entry(f"native:{key}"), user_id, force)
        return {**result, "installed": platform_registry.keys()}


def set_enabled(entry_id: str, enabled: bool, user_id: str = "") -> dict:
    with _ACTION_LOCK:
        entry = _installed_entry(entry_id)
        result = _adapter_for(entry).set_enabled(entry, enabled, user_id)
        reconcile_plugin_platforms()
        invalidate_cache()
        # 重新启用也是「新平台加入」：后台按规则补齐各用户的入口成员。
        for platform in result.get("platforms") or []:
            entry_sync.platform_installed(platform)
        return result


def detect_updates(runtimes) -> dict:
    """检测一轮更新：逐插件给出「可更新 / 跳过（含原因）」判定，附目录告警。

    只读目录不落盘，供自动更新与设置页「立即检查更新」共用。
    """
    wanted = {str(r) for r in (runtimes or ())}
    wanted &= {model.RUNTIME_MAGPIE, model.RUNTIME_WASM}
    report = {
        "checked_at": time.time(),
        "runtimes": sorted(wanted),
        "warnings": [],
        "items": [],
    }
    if not wanted:
        return report
    entries, warnings = _all_entries(force=True)
    report["warnings"] = warnings
    for entry in entries:
        if entry.runtime not in wanted or not entry.installed:
            continue
        item = {
            "id": entry.id,
            "title": entry.title,
            "runtime": entry.runtime,
            "installed_version": entry.installed_version,
            "latest_version": entry.version,
        }
        if entry.update_available and entry.installable \
                and entry.compatibility != model.COMPAT_UNSUPPORTED:
            item["action"] = "update"
        elif entry.update_available:
            item["action"] = "skip"
            item["reason"] = entry.compatibility_note or "该条目当前不可安装"
        else:
            item["action"] = "skip"
            item["reason"] = "已是最新版本"
        report["items"].append(item)
    return report


def auto_update(runtimes, user_id: str = "") -> list[dict]:
    """自动更新指定运行时里「已安装且有新版本」的插件。

    只走市场安装器，不碰账号：更新成功后平台 key 与账号数据原样保留。
    单个插件失败保留旧版本并继续下一个；检测与执行结果落盘为报告，供设置页展示。
    """
    wanted = {str(r) for r in (runtimes or ())}
    wanted &= {model.RUNTIME_MAGPIE, model.RUNTIME_WASM}
    report = detect_updates(wanted)
    results: list[dict] = []
    if wanted:
        with _ACTION_LOCK:
            for item in report["items"]:
                if item["action"] != "update":
                    continue
                entry = _find_entry(item["id"])
                try:
                    result = _adapter_for(entry).install(entry, "", user_id)
                    item["action"] = "updated"
                    item["version"] = str(result.get("version")
                                          or entry.version or "")
                    results.append({
                        "id": entry.id,
                        "title": entry.title,
                        "runtime": entry.runtime,
                        "ok": True,
                        "version": item["version"],
                    })
                except Exception as exc:  # noqa: BLE001 - 单个坏包不拖垮整轮
                    item["action"] = "failed"
                    item["error"] = str(exc)
                    results.append({
                        "id": entry.id,
                        "title": entry.title,
                        "runtime": entry.runtime,
                        "ok": False,
                        "error": str(exc),
                    })
            reconcile_plugin_platforms()
            invalidate_cache()
    report["results"] = results
    store.save_report(report)
    return results


def account_counts() -> dict[str, int]:
    """全用户账号按平台计数：卸载守卫与清理动作的「在用」判定基准。"""
    counts: dict[str, int] = {}
    for user in db.list_users():
        for account in db.list_accounts(user["id"]):
            key = str(account.get("platform") or "")
            counts[key] = counts.get(key, 0) + 1
    return counts


def _installed_entries() -> list[model.MarketEntry]:
    """已安装插件的本地清单：只读登记表与启用清单，不抓远程目录。

    清理是维护动作，离线可用、即时返回；每条记录带卸载所需的
    ``source_ref``（native key / wasm plugin id / magpie entry id）。
    """
    entries: list[model.MarketEntry] = []
    chosen = set(installed_store.load_installed() or [])
    for p in platform_registry.available_platforms():
        spec = p.spec
        # 动态插件平台由各自运行时的登记表列出（local_entries），不在这里重复。
        if (spec.extra or {}).get("pluginRuntime"):
            continue
        if spec.key not in chosen:
            continue
        entry = model.MarketEntry(
            id=f"native:{spec.key}",
            name=spec.key,
            title=spec.label,
            source="native",
            runtime=model.RUNTIME_NATIVE,
            providers=[spec.key],
            source_ref={"kind": "native", "key": spec.key},
        )
        entry.installed = True
        entry.enabled = True
        entries.append(entry)
    for runtime in SIDECAR_RUNTIMES:
        adapter = adapters.get(runtime)
        if adapter is not None:
            entries.extend(adapter.local_entries())
    return entries


def _plugin_idle(adapter, entry: model.MarketEntry,
                 counts: dict[str, int]) -> bool:
    """插件在用 = 映射出的任一平台有账号。

    virtual 平台（如 zen）设计上无账号运行，恒豁免；已停用的动态插件映射
    不出平台，由调用方先行跳过（停用是刻意行为，不当垃圾清）。
    与卸载守卫用同一份平台清单（``owned_keys``）：这里判定的「没有账号」
    才是 ``ensure_no_accounts`` 复核时看到的那个「没有账号」。
    """
    for key in adapter.owned_keys(entry):
        if counts.get(key):
            return False
        p = platform_registry.available(key)
        if p is not None and p.spec.virtual:
            return False
    return True


def cleanup_unused(dry_run: bool = False) -> dict:
    """卸载所有没有任何账号的已安装插件（native / Magpie / WASM 统一处理）。

    ``dry_run=True`` 只返回候选清单不落盘；执行时重新计算候选，预览与执行
    之间账号/插件的变化自动被吸收。单个失败保留现场并继续下一个；卸载走
    与手动卸载同一条路径，卸载前还会按 ``ensure_no_accounts`` 复核一次。
    """
    with _ACTION_LOCK:
        counts = account_counts()
        installed = _installed_entries()
        targets = [entry for entry in installed
                   if entry.enabled is not False   # 刻意停用的插件不算闲置垃圾
                   and _plugin_idle(_adapter_for(entry), entry, counts)]
        candidates = [{"id": e.id, "title": e.title, "runtime": e.runtime}
                      for e in targets]
        if dry_run:
            return {"candidates": candidates,
                    "kept": len(installed) - len(candidates)}
        removed: list[dict] = []
        failed: list[dict] = []
        for entry in targets:
            info = {"id": entry.id, "title": entry.title,
                    "runtime": entry.runtime}
            try:
                _uninstall(entry, "", force=False)
                removed.append(info)
            except Exception as exc:  # noqa: BLE001 - 单个失败不打断整批
                failed.append({**info, "error": str(exc)})
        return {"removed": removed, "failed": failed,
                "kept": len(installed) - len(removed)}


def reconcile_plugin_platforms() -> None:
    """启动期把「已启用插件」与平台启用清单对齐。

    覆盖升级场景：插件早已装好、启用清单里还没有对应的 ``magpie-*`` /
    ``wasm-*`` key；同时清掉已不存在/已停用插件留下的陈旧 key（账号数据保留，
    重新启用后自动挂回）。
    """
    with _ACTION_LOCK:
        platform_registry.reset_cache()
        prefixes = tuple(a.platform_prefix for a in adapters.all_adapters().values()
                         if a.platform_prefix)
        # 插件平台的 key 只由「已启用的插件」决定：旧的先清掉再按现状并回去。
        # 与并发的安装/卸载在同一把锁里完成，谁的结果都不会被对方覆盖。
        installed_store.sync(lambda key: not key.startswith(prefixes),
                             adapters.reconcile_keys())
        platform_registry.reset_cache()


# ---------------------------------------------------------------------------
# 运行时 → 自定义提供商（对话/模型走既有反代编排）
# ---------------------------------------------------------------------------
def _ensure_account(user_id: str, platform: str, name: str, api_key: str,
                    base_url: str) -> str:
    existing = [a for a in db.list_accounts(user_id) if a.get("platform") == platform]
    if existing:
        account = existing[0]
        db.update_account(account["id"], user_id,
                          credentials={"apiKey": api_key, "baseUrl": base_url},
                          enabled=1)
        return account["id"]
    return db.create_account(
        user_id, platform, name, "",
        {"apiKey": api_key, "baseUrl": base_url},
        f"root:{platform}")


def _ensure_custom_provider(user_id: str, name: str, slug: str, base_url: str,
                            api_key: str, account_name: str) -> dict:
    # 先按托管名称找（端口/Key 变化时 baseUrl 会变），再按 slug 找。
    existing = next((p for p in providers_service.list_providers(user_id)
                     if p.get("name") == name), None)
    if existing is None:
        candidate = providers_service.resolve_slug(user_id, slug)
        if candidate and candidate.get("name") == name:
            existing = candidate
    if existing:
        provider = providers_service.update_provider(
            user_id, existing["id"], name=name, base_url=base_url)
    else:
        provider = providers_service.create_provider(
            user_id, name, base_url, slug=slug)
    if not provider.get("enabled", True):
        db.update_custom_provider(provider["id"], user_id, enabled=1)
        provider = providers_service.get_provider(user_id, provider["id"]) or provider
    platform = provider["platform"]
    account_id = _ensure_account(user_id, platform, account_name, api_key, base_url)
    return {"provider": provider, "accountId": account_id, "platform": platform}


def connect_magpie_gateway(user_id: str) -> dict:
    """启动本地 Magpie 运行时，并把它接成一个自定义提供商。"""
    status = magpie_runtime.ensure_started()
    if not status.get("running"):
        raise MarketError(status.get("error") or "Magpie 运行时未能启动")
    providers = magpie_runtime.providers()
    if not providers:
        raise MarketError("运行时不健康或没有已启用的 Magpie provider")
    base_url = magpie_runtime.proxy_base_url()
    key = magpie_runtime.gateway_key()
    result = _ensure_custom_provider(
        user_id, "Magpie Runtime", "magpie-runtime", base_url, key,
        "Magpie 运行时")
    return {
        **result,
        "baseUrl": base_url,
        "providers": [p.get("id") for p in providers],
        "runtime": magpie_runtime.status(),
    }


def status() -> dict:
    return adapters.statuses()