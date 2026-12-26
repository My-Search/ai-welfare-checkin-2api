"""插件执行运行时：原生 Python 平台包（进程内加载）。

目录层（市场清单）在 ``app.plugin_market``；本包只放运行时名称常量。
"""
from .kinds import RUNTIME_NATIVE, RUNTIMES  # noqa: F401

__all__ = ["RUNTIME_NATIVE", "RUNTIMES"]