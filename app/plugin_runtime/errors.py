"""插件运行时错误基类。"""


class PluginRuntimeError(RuntimeError):
    """运行时不可达 / 插件执行失败（信息可直接展示）。"""