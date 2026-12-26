"""插件市场（目录层）：本仓库平台包与外部 Python 插件的统一清单。

平台包在进程内加载（``app.platforms`` 注册表）；本包负责回答「有哪些平台
插件、装没装、怎么装/卸载」。
"""
from .model import MarketEntry  # noqa: F401