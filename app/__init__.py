"""包初始化：在所有子模块 import 前把标准输出钉为 UTF-8。

Windows 下 stdout 被重定向/管道（日志文件、docker logs 收集等）时，Python 会
退回系统 ANSI 代码页（中文系统是 GBK/cp936）编码中文，读取端按 UTF-8 解码
就变成「����」。start.bat 的 chcp 65001 只对真实控制台有效，管不到管道；
这里在进程层面统一 reconfigure，无论以哪种方式启动都输出 UTF-8。
"""
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None and (_stream.encoding or "").lower().replace("-", "") != "utf8":
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass  # 个别环境（pythonw、非标准流）不支持 reconfigure，保底不阻塞启动
