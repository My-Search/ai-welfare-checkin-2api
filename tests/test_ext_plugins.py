"""外部平台插件安装器回归：zip 安装 / 升级覆盖 / 安全护栏 / 卸载。

不联网。EXT_PLUGINS_DIR 用 tmp 目录隔离，结束后清掉 sys.path 与
sys.modules 污染（plugins.* 命名空间），避免影响其它用例。
"""
import io
import sys
import zipfile

import pytest

from app import config
from app.platforms._registry import reset_cache
from app.platforms import ext_install


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


SPEC_SRC = '''\
from app.platforms._registry import PlatformSpec
SPEC = PlatformSpec(key="{key}", label="{label}", version="{version}",
                    client_class="plugins.{key}.client:DemoClient",
                    credit_parser="plugins.{key}.client:parse_quota")
'''
CLIENT_SRC = '''\
from app.platforms.base import BaseClient


class DemoClient(BaseClient):
    def refresh(self):
        return True

    def run_checkin(self):
        return {"ok": True, "status": "demo"}


def parse_quota(payload):
    return {"ok": True, "remaining": 0}
'''


def plugin_files(key: str, label: str = "Demo", version: str = "1.0.0") -> dict[str, bytes]:
    return {
        f"{key}/spec.py": SPEC_SRC.format(key=key, label=label, version=version).encode(),
        f"{key}/client.py": CLIENT_SRC.encode(),
    }


@pytest.fixture
def ext_env(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setattr(config, "EXT_PLUGINS_DIR", plugins)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    reset_cache()
    yield plugins
    # 清理命名空间模块与 sys.path 追加，避免串场
    for m in [m for m in sys.modules if m == "plugins" or m.startswith("plugins.")]:
        sys.modules.pop(m, None)
    for p in [p for p in list(sys.path) if p.startswith(str(tmp_path))]:
        sys.path.remove(p)
    reset_cache()


def test_install_zip_ok(ext_env):
    data = make_zip(plugin_files("demoext"))
    p = ext_install.install_from_zip(data)
    assert p.external is True
    assert p.key == "demoext"
    assert (ext_env / "demoext" / "spec.py").is_file()
    # 注册表立即可见，钩子点路径可解析
    from app.platforms import available
    p2 = available("demoext")
    assert p2 is not None and p2.external
    assert p2.client_cls.__name__ == "DemoClient"
    assert p2.credit_parser({"x"}) == {"ok": True, "remaining": 0}


def test_install_zip_root_layout(ext_env):
    """spec.py 在 zip 根（无外层目录）→ 按 spec.key 落位。"""
    data = make_zip({
        "spec.py": SPEC_SRC.format(key="rootext", label="Root", version="1.0.0").encode(),
        "client.py": CLIENT_SRC.encode(),
    })
    p = ext_install.install_from_zip(data)
    assert p.key == "rootext"
    assert (ext_env / "rootext" / "spec.py").is_file()


def test_reinstall_upgrade(ext_env):
    ext_install.install_from_zip(make_zip(plugin_files("demoext", "Demo", "1.0.0")))
    p = ext_install.install_from_zip(
        make_zip(plugin_files("demoext", "Demo v2", "1.0.1")),
        source={"kind": "zip", "filename": "demo-1.0.1.zip"})
    assert p.spec.label == "Demo v2"
    assert p.spec.version == "1.0.1"
    from app.platforms import available, plugin_sources
    assert available("demoext").spec.label == "Demo v2"
    assert plugin_sources.get("demoext")["version"] == "1.0.1"
    assert plugin_sources.get("demoext")["filename"] == "demo-1.0.1.zip"


def test_zip_slip_rejected(ext_env):
    data = make_zip({"demoext/spec.py": SPEC_SRC.format(
        key="demoext", label="D", version="1.0.0").encode(),
        "../evil.py": b"boom"})
    with pytest.raises(ext_install.PluginInstallError, match="不安全路径"):
        ext_install.install_from_zip(data)
    assert not (ext_env / "demoext").exists()
    assert not (ext_env.parent / "evil.py").exists()


def test_conflict_builtin_rejected(ext_env):
    data = make_zip(plugin_files("zcode"))
    with pytest.raises(ext_install.PluginInstallError, match="内置平台"):
        ext_install.install_from_zip(data)
    assert not (ext_env / "zcode").exists()


def test_dir_name_normalized_to_key(ext_env):
    """目录名与 spec.key 不一致（GitHub zipball 外层 / 随意命名的包装目录）
    → 统一归一化为 spec.key 落位，以 key 为唯一事实来源。"""
    files = {
        "any-wrapper-name/spec.py": SPEC_SRC.format(
            key="demoext", label="X", version="1.0.0").encode(),
        "any-wrapper-name/client.py": CLIENT_SRC.encode(),
    }
    p = ext_install.install_from_zip(make_zip(files))
    assert p.key == "demoext"
    assert (ext_env / "demoext" / "spec.py").is_file()
    assert not (ext_env / "any-wrapper-name").exists()


def test_missing_client_class(ext_env):
    src = 'from app.platforms._registry import PlatformSpec\n' \
          'SPEC = PlatformSpec(key="noclient", label="N", version="1.0.0")\n'
    data = make_zip({"noclient/spec.py": src.encode()})
    with pytest.raises(ext_install.PluginInstallError, match="client_class"):
        ext_install.install_from_zip(data)


def test_missing_version_rejected(ext_env):
    src = 'from app.platforms._registry import PlatformSpec\n' \
          'SPEC = PlatformSpec(key="noversion", label="N",\n' \
          '                    client_class="plugins.noversion.c:C",\n' \
          '                    credit_parser="plugins.noversion.c:p")\n'
    data = make_zip({"noversion/spec.py": src.encode()})
    with pytest.raises(ext_install.PluginInstallError, match="version"):
        ext_install.install_from_zip(data)


def test_bad_zip(ext_env):
    with pytest.raises(ext_install.PluginInstallError, match="zip"):
        ext_install.install_from_zip(b"not a zip at all")


def test_no_spec_in_zip(ext_env):
    data = make_zip({"demoext/README.md": b"hi"})
    with pytest.raises(ext_install.PluginInstallError, match="spec.py"):
        ext_install.install_from_zip(data)


def test_github_bad_url(ext_env):
    with pytest.raises(ext_install.PluginInstallError, match="无法识别"):
        ext_install.install_from_github("https://github.com/only-owner")
    with pytest.raises(ext_install.PluginInstallError, match="只支持 .zip 直链"):
        ext_install.install_from_github("https://example.com/something")


def test_remove_external(ext_env):
    ext_install.install_from_zip(make_zip(plugin_files("demoext")))
    ext_install.remove_external("demoext")
    assert not (ext_env / "demoext").exists()
    from app.platforms import available
    assert available("demoext") is None
