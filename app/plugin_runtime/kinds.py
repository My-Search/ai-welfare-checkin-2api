"""插件运行时规范名。

原生插件（``native-python``）直接作为平台包在进程内加载；这里只保留运行时
名称常量，供插件市场清单与平台注册表共用，避免多处硬编码字符串。
"""
RUNTIME_NATIVE = "native-python"

RUNTIMES = (RUNTIME_NATIVE,)