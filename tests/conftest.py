"""全局测试夹具：清掉进程内的一次性 refreshToken「继任者」缓存。

该缓存（``app.platforms.base._ROTATIONS``）是为「换回来的凭证没落库」兜底的，
生产环境 key 里含真实 token，账号之间不会撞；但测试用同一组字面量 token，
不清就会串味（例如前一个用例缓存了 R0→R1，后面期望 invalid_grant 的用例
直接接班成功）。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.platforms import base  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_rotation_cache():
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()
    yield
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()
