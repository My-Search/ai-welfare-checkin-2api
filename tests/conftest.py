"""全局测试夹具：清掉进程内的一次性 refreshToken「继任者」缓存，并提供真实
官方插件包夹具。

该缓存（``app.platforms.base._ROTATIONS``）是为「换回来的凭证没落库」兜底的，
生产环境 key 里含真实 token，账号之间不会撞；但测试用同一组字面量 token，
不清就会串味（例如前一个用例缓存了 R0→R1，后面期望 invalid_grant 的用例
直接接班成功）。
"""
import shutil
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
# 仓库根在前、tests/ 在后：tests 里只放测试与夹具，不能让它遮住同名的东西。
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS.parent))

import plugin_fixtures  # noqa: E402
from app.platforms import base  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_rotation_cache():
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()
    yield
    with base._ROTATIONS_LOCK:
        base._ROTATIONS.clear()


def _need_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("需要 Node 才能运行插件宿主")


@pytest.fixture
def real_zcode_magpie() -> bytes:
    """真实官方 Magpie 包（zcode 0.1.80）的 tgz 字节。"""
    _need_node()
    data = plugin_fixtures.magpie_tarball("@magpie-community/opencode-zcode-auth")
    if data is None:
        pytest.skip("取不到固定版本的官方 Magpie zcode 包（离线且无缓存，"
                    "见 tests/plugin_fixtures.py）")
    return data