"""插件市场目录源：本仓库平台包与已安装的外部 Python 插件。

目录只读元数据，不执行包代码；外部插件安装入口见
``app.platforms.ext_install``（本地 zip / GitHub 仓库）。
"""
from . import model


def source_labels() -> dict:
    return {"native": "本仓库"}


def native_entries() -> list[model.MarketEntry]:
    """全部可用平台包（内置平台 + DATA_DIR/plugins 下的外部插件）。"""
    from .. import platforms as registry
    from ..platforms import installed as installed_store

    chosen = set(installed_store.load_installed() or [])
    out = []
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
            version="",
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
            icon=spec.logo or "",
            installable=True,
            source_ref={"kind": "native", "key": spec.key},
            meta={"order": int(spec.add_order or 100)},
        )
        entry.installed = spec.key in chosen
        entry.enabled = entry.installed
        entry.external = external
        out.append(entry)
    return out