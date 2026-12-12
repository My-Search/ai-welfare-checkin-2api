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


@pytest.fixture(autouse=True)
def _isolate_local_wasm_library(monkeypatch, tmp_path):
    """测试绝不能去读开发者本机 ``~/.agent2api/plugins``。

    首次启动会从那里采纳官方 wasm 插件；若指向真实目录，跑一次测试就会把
    十几套插件复制进测试数据卷、并真的把宿主拉起来。
    """
    from app import config

    monkeypatch.setattr(config, "WASM_LOCAL_PLUGIN_DIR",
                        tmp_path / "no-local-wasm-library")


# ---------------------------------------------------------------------------
# 真实官方插件包（固定版本，见 plugin_fixtures.py）
# ---------------------------------------------------------------------------
def _need_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("需要 Node 才能运行插件宿主")


@pytest.fixture(scope="session")
def wasm_packs() -> dict[str, Path | None]:
    """固定版本的官方 wasm 插件包目录，按插件 id 取；取不到的是 None。

    整个会话只解析一次（首次可能要下载），各用例按需取、取不到就跳过。
    """
    return {plugin_id: plugin_fixtures.wasm_pack(plugin_id)
            for plugin_id in plugin_fixtures.WASM_PINS}


def _pinned_pack(packs: dict[str, Path | None], plugin_id: str) -> Path:
    _need_node()
    pack = packs.get(plugin_id)
    if pack is None:
        pytest.skip(f"取不到固定版本的官方 {plugin_id} 包（离线且无缓存，"
                    "见 tests/plugin_fixtures.py）")
    return pack


@pytest.fixture
def zcode_pack(wasm_packs) -> Path:
    return _pinned_pack(wasm_packs, "agent2api-wasm-zcode")


@pytest.fixture
def trae_pack(wasm_packs) -> Path:
    return _pinned_pack(wasm_packs, "agent2api-wasm-trae")


@pytest.fixture
def officeace_pack(wasm_packs) -> Path:
    return _pinned_pack(wasm_packs, "agent2api-wasm-officeace")


@pytest.fixture
def real_zcode_magpie() -> bytes:
    """真实官方 Magpie 包（zcode 0.1.80）的 tgz 字节。"""
    _need_node()
    data = plugin_fixtures.magpie_tarball("@magpie-community/opencode-zcode-auth")
    if data is None:
        pytest.skip("取不到固定版本的官方 Magpie zcode 包（离线且无缓存，"
                    "见 tests/plugin_fixtures.py）")
    return data
