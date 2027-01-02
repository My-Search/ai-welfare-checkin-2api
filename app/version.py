"""应用版本唯一来源。

构建镜像时由 Dockerfile 的 ``ARG VERSION`` 通过环境变量 ``APP_VERSION`` 注入；
本地源码运行（未构建镜像）时回退 ``DEFAULT_VERSION``。发布新版本时改这里并打
对应的 ``vX.Y.Z`` 标签，CI 的 release 工作流会校验 tag 与它一致。
"""
import os

DEFAULT_VERSION = "1.10.13"


def current_version() -> str:
    env = os.environ.get("APP_VERSION", "").strip()
    return env or DEFAULT_VERSION


# 常用别名
APP_VERSION = current_version()