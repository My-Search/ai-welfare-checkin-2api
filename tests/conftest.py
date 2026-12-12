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


@pytest.fixture(autouse=True)
def _isolate_local_wasm_library(monkeypatch, tmp_path):
    """测试绝不能去读开发者本机 ``~/.agent2api/plugins``。

    首次启动会从那里采纳官方 wasm 插件；若指向真实目录，跑一次测试就会把
    十几套插件复制进测试数据卷、并真的把宿主拉起来。
    """
    from app import config

    monkeypatch.setattr(config, "WASM_LOCAL_PLUGIN_DIR",
                        tmp_path / "no-local-wasm-library")
