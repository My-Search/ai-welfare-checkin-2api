"""插件市场（目录层）：统一清单、来源、安装器与服务。

执行层已独立到 ``app.plugin_runtime``：Magpie ESM sidecar 与自研 WASM 宿主各
自维护进程/桥接/动态平台；本包只回答「有什么插件、装没装、怎么装」。
"""
from .model import MarketEntry  # noqa: F401