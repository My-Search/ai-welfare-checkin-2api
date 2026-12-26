"""静态读取平台包 ``spec.py`` 里的 PlatformSpec 声明（key / version）。

用于两处「不全量执行插件代码」的校验：
- 插件更新包安装前：校验包的 key 集合与内置包一致、版本号符合预期；
- 发版脚本（``scripts/plugin_release.py``）：校验标签版本与各 PlatformSpec
  声明的 ``version`` 一致，打包前无需启动整个应用。

只识别字面量或模块级字符串常量（如 ``version="1.0.0"`` / ``VERSION = "1.0.0"``），
约定 spec.py 里的版本号必须写成这两种形式之一。
"""
import ast
from pathlib import Path


class SpecMetaError(ValueError):
    """spec.py 无法解析或缺少必要字段（信息可直接展示）。"""


def _const_str(node, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def read_spec_meta(spec_py: str | Path) -> list[dict]:
    """解析 spec.py，返回所有 ``PlatformSpec(...)`` 的 ``[{key, version}]``。"""
    path = Path(spec_py)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except OSError as exc:
        raise SpecMetaError(f"读取 {path.name} 失败：{exc}") from exc
    except SyntaxError as exc:
        raise SpecMetaError(f"{path.name} 语法错误：{exc}") from exc

    constants: dict[str, str] = {}
    for stmt in tree.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)):
            constants[stmt.targets[0].id] = stmt.value.value

    specs: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (func.id if isinstance(func, ast.Name)
                else func.attr if isinstance(func, ast.Attribute) else "")
        if name != "PlatformSpec":
            continue
        fields: dict[str, str] = {}
        for kw in node.keywords:
            if kw.arg in ("key", "version"):
                value = _const_str(kw.value, constants)
                if value is not None:
                    fields[kw.arg] = value.strip()
        specs.append({"key": fields.get("key", ""),
                      "version": fields.get("version", "")})
    if not specs:
        raise SpecMetaError(f"{path.name} 里没有 PlatformSpec(...) 声明")
    return specs