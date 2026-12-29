"""插件市场目录源：本仓库平台包与已安装的外部 Python 插件。

目录只读元数据，不执行包代码；外部插件安装入口见
``app.platforms.ext_install``（本地 zip / GitHub 仓库），内置平台包的独立
更新包见 ``app.platforms.overlays``。
"""
from . import model


def source_labels() -> dict:
    return {"native": "本仓库"}


def native_entries() -> list[model.MarketEntry]:
    """全部可用平台包（内置平台 + DATA_DIR/plugins 下的外部插件）。"""
    from .. import platforms as registry
    from ..platforms import installed as installed_store
    from ..platforms import plugin_sources

    chosen = set(installed_store.load_installed() or [])
    origins = plugin_sources.load()
    out = []
    seen_pkgs: set[str] = set()
    for p in registry.available_platforms():
        spec = p.spec
        capabilities = ["auth"]
        if spec.static_models or spec.models_fetch != "none":
            capabilities.append("models")
        if spec.proxy_module:
            capabilities.append("chat")
        if spec.has_checkin:
            capabilities.append("checkin")
        if spec.credit_parser:
            capabilities.append("usage")
        permissions = ["server-code"]
        external = bool(getattr(p, "external", False))
        entry = model.MarketEntry(
            id=f"native:{spec.key}",
            name=spec.key,
            title=spec.label,
            version=str(getattr(spec, "version", "") or ""),
            source="native",
            runtime=model.RUNTIME_NATIVE,
            kind="platform",
            description=(f"{spec.label} 平台包（进程内 Python 插件）"
                         + ("；外部安装" if external else "；随仓库分发")),
            publisher="local",
            providers=[spec.key],
            capabilities=capabilities,
            permissions=permissions,
            compatibility=model.COMPAT_FULL,
            compatibility_note="进程内执行；安装即启用，卸载只隐藏入口，账号数据保留。",
            icon=p.logo_url or "",
            installable=True,
            source_ref={"kind": "native", "key": spec.key},
            meta={"order": int(spec.add_order or 100)},
        )
        entry.installed = spec.key in chosen
        entry.enabled = entry.installed
        entry.external = external
        entry.installed_version = entry.version if entry.installed else ""
        entry.package = str(getattr(p, "package", "") or "")
        seen_pkgs.add(entry.package or spec.key)
        entry.overlaid = bool(getattr(p, "overlaid", False))
        entry.bundled_version = str(getattr(p, "bundled_version", "") or "")
        if external:
            rec = origins.get(spec.key)
            entry.origin = dict(rec) if rec else None
        out.append(entry)
    out.extend(_release_entries(seen_pkgs))
    return out


def _release_entries(seen_pkgs: set[str]) -> list[model.MarketEntry]:
    """插件发行索引里尚未安装的外部插件：让插件市场能直接发现并一键安装。

    已安装的外部插件与内置包（按包目录名）已在 ``seen_pkgs`` 里，这里跳过；
    只用发行说明里的元数据展示，不下载、不执行插件代码。
    """
    from . import releases

    latest = releases.cached_latest() or {}
    out: list[model.MarketEntry] = []
    for pkg, rel in sorted(latest.items()):
        if pkg in seen_pkgs:
            continue
        asset = rel.get("asset") if isinstance(rel.get("asset"), dict) else {}
        if not asset.get("url"):
            continue
        meta = rel.get("meta") if isinstance(rel.get("meta"), dict) else {}
        version = str(rel.get("version") or "")
        capabilities = list(meta.get("capabilities") or ["auth"])
        permissions = list(meta.get("permissions") or ["server-code"])
        title = str(meta.get("title") or pkg)
        description = str(
            meta.get("description")
            or f"外部平台插件（来自插件发行索引 {rel.get('tag') or pkg}）")
        order = meta.get("order")
        entry = model.MarketEntry(
            id=f"native:{pkg}",
            name=pkg,
            title=title,
            version=version,
            source="native",
            runtime=model.RUNTIME_NATIVE,
            kind="platform",
            description=description,
            publisher="local",
            providers=[pkg],
            capabilities=capabilities,
            permissions=permissions,
            compatibility=model.COMPAT_FULL,
            compatibility_note="外部平台插件；点击安装会下载插件发行包到数据目录并自动启用。",
            icon=str(meta.get("icon") or ""),
            installable=True,
            source_ref={"kind": "native", "key": pkg, "release": True},
            meta={"order": order if isinstance(order, int) else 100,
                  "release": True, "tag": rel.get("tag") or ""},
        )
        entry.external = True
        entry.latest_version = version
        entry.origin = {
            "kind": "release",
            "url": str(asset.get("url") or ""),
            "filename": str(asset.get("name") or ""),
            "version": version,
        }
        out.append(entry)
    return out