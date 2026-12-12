"""插件执行运行时：Magpie ESM sidecar 与自研 WASM 宿主。

目录层（市场清单）在 ``app/plugin_market``；本包只放执行与控制面。两个运行时
共用 ``sidecar``（进程/健康/请求）、``bridge``（额度/签到/反代）与 ``dynamic``
（provider → PlatformSpec）三个基座。
"""
from .kinds import (  # noqa: F401
    RUNTIME_MAGPIE, RUNTIME_NATIVE, RUNTIME_WASM, RUNTIMES, SIDECAR_RUNTIMES,
)
__all__ = [
    "RUNTIME_MAGPIE", "RUNTIME_NATIVE", "RUNTIME_WASM", "RUNTIMES",
    "SIDECAR_RUNTIMES",
]
