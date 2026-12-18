"""插件运行时（执行层）的规范名称。

同一个运行时只允许一个名字：市场条目的 ``runtime``、平台 ``extra`` 里的
标记、启用清单前缀与凭证标记都从这里取值，不再出现多种写法。
"""
RUNTIME_NATIVE = "native-python"
RUNTIME_MAGPIE = "magpie"

RUNTIMES = (RUNTIME_NATIVE, RUNTIME_MAGPIE)
SIDECAR_RUNTIMES = (RUNTIME_MAGPIE,)