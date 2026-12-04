"""OfficeAce 官方目录白名单（展示用，不是调用权限）。

名单外模型仍可点名调用；0 命中时目录回退完整清单，避免官方收紧白名单后
把用户正在用的模型从界面隐藏。
"""

WHITELIST = (
    "glm-5",
    "glm-5.1",
    "glm-5.2",
    "glm-5.3",
    "glm-5.3-flash",
    "deepseek-v4-flash-0731",
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1017",
    "kimi-k3",
    "kimi-k3.1-pro-highspeed",
    "openpangu-2.1-pro",
)