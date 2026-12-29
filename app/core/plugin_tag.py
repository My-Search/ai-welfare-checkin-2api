"""插件独立发版标签约定（纯标准库，发版脚本与后端共用）。

标签形态 ``plugin-<pkg>-v<version>``：
- ``pkg`` 是包目录名（内置 ``app/platforms/<pkg>/`` 或外部 ``ext_plugins/<pkg>/``，
  小写字母/数字/下划线）；
- ``version`` 是该包所有 PlatformSpec 声明的独立 semver，与软件主体版本无关。

发行资产名统一为 ``plugin-<pkg>-<version>.zip``（与标签不同：不带 v 前缀）。
"""
import re

TAG_RE = re.compile(
    r"^plugin-([a-z][a-z0-9_]*)-v(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$")


def parse_tag(tag: str) -> tuple[str, str] | None:
    """``plugin-<pkg>-v<version>`` → ``(pkg, version)``；不匹配返回 None。"""
    match = TAG_RE.match(str(tag or "").strip())
    return (match.group(1), match.group(2)) if match else None


def asset_name(pkg: str, version: str) -> str:
    return f"plugin-{pkg}-{version}.zip"