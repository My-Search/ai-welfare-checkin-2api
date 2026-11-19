"""MiniMax Code 平台包（CN ``minimax`` + 国际 ``minimax-global``）。

双站点共用一份包（与 autoclaw / autoclaw_intl 的拆包做法不同：两站只有主机
不同，client/proxy/router 全量复用），``EXTRA_SPECS`` 携带国际站声明。
"""
from .spec import SPEC, SPEC_GLOBAL  # noqa: F401

#: 注册表加载时追加挂载的站点（见 _registry._load）
EXTRA_SPECS = (SPEC_GLOBAL,)
