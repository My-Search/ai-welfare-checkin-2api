#!/usr/bin/env python3
"""插件独立发版工具（与软件主体发版隔离，只在有插件变更时单独打插件标签）。

约定（详见 docs/plugins.md / docs/plugin-market.md）：
- 标签：``plugin-<pkg>-v<version>``，pkg 是插件包目录名：内置包在
  ``app/platforms/<pkg>/``，独立外部插件在 ``ext_plugins/<pkg>/``；
- version 是该包 spec.py 里所有 PlatformSpec 声明的独立 semver（与软件主体
  版本 ``app/version.py`` 无关，改插件就递增插件版本）；
- 打包产物：``plugin-<pkg>-<version>.zip``（顶层目录 ``<pkg>/``），内置与外部
  插件同一套标签/资产约定，插件中心与自动更新按发行索引识别两者。

用法（在仓库根执行；推标签由 .github/workflows/plugin-release.yml 自动发版）：
  python scripts/plugin_release.py check plugin-zcode-v1.0.1
  python scripts/plugin_release.py pack  plugin-zcode-v1.0.1 --out dist
  python scripts/plugin_release.py notes plugin-zcode-v1.0.1
  python scripts/plugin_release.py list
"""
import argparse
import ast
import base64
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from app.core.plugin_tag import asset_name, parse_tag  # noqa: E402
from app.core.spec_meta import SpecMetaError, read_spec_meta  # noqa: E402

_PLATFORMS_DIR = _REPO / "app" / "platforms"
_EXT_PLUGINS_DIR = _REPO / "ext_plugins"
_PACKAGE_ROOTS = (_PLATFORMS_DIR, _EXT_PLUGINS_DIR)
_SKIP_DIRS = {"__pycache__"}
_SKIP_SUFFIXES = {".pyc", ".pyo"}
_SKIP_NAMES = {".DS_Store"}


def _die(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)
    raise SystemExit(2)


def _parse(tag: str) -> tuple[str, str]:
    parsed = parse_tag(tag)
    if not parsed:
        _die(f"标签格式不合法：{tag!r}（应形如 plugin-zcode-v1.0.1）")
    return parsed


def _pkg_dir(pkg: str) -> Path:
    """定位插件包目录：先内置 ``app/platforms``，再独立插件 ``ext_plugins``。"""
    for root in _PACKAGE_ROOTS:
        pkg_dir = root / pkg
        if (pkg_dir / "spec.py").is_file():
            return pkg_dir
    _die(f"插件包不存在：{pkg}（应位于 app/platforms/{pkg}/ 或 ext_plugins/{pkg}/）")


def _specs(pkg: str) -> list[dict]:
    spec_py = _pkg_dir(pkg) / "spec.py"
    try:
        return read_spec_meta(spec_py)
    except SpecMetaError as exc:
        _die(str(exc))


def check(tag: str) -> tuple[str, str, list[dict]]:
    """校验标签版本与包内所有 PlatformSpec 的 version 一致。"""
    pkg, version = _parse(tag)
    specs = _specs(pkg)
    problems: list[str] = []
    keys: list[str] = []
    for spec in specs:
        keys.append(spec["key"])
        if not spec["key"]:
            problems.append("存在缺少 key 的 PlatformSpec")
        if spec["version"] != version:
            problems.append(
                f"PlatformSpec(key={spec['key']!r}) 的 version="
                f"{spec['version']!r}，与标签版本 {version!r} 不一致")
    if len(keys) != len(set(keys)):
        problems.append(f"PlatformSpec 的 key 有重复：{keys}")
    if _pkg_dir(pkg).parent == _EXT_PLUGINS_DIR and (
            len(specs) != 1 or specs[0]["key"] != pkg):
        problems.append(
            f"外部插件包 ext_plugins/{pkg}/ 必须只有一个 PlatformSpec 且 key 等于目录名"
            f"（当前 key：{keys}）")
    if problems:
        _die("；".join(problems))
    print(f"OK: {pkg} v{version}（平台：{', '.join(keys)}）")
    return pkg, version, specs


def pack(tag: str, out_dir: str = "dist") -> Path:
    """把插件包目录打成发行 zip（固定时间戳，便于复现）。"""
    pkg, version, _ = check(tag)
    pkg_dir = _pkg_dir(pkg)
    out = Path(out_dir)
    if not out.is_absolute():
        out = _REPO / out
    out.mkdir(parents=True, exist_ok=True)
    target = out / asset_name(pkg, version)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(pkg_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(pkg_dir)
            if any(part in _SKIP_DIRS for part in rel.parts):
                continue
            if path.suffix in _SKIP_SUFFIXES or path.name in _SKIP_NAMES:
                continue
            info = zipfile.ZipInfo(f"{pkg}/{rel.as_posix()}",
                                   date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f"packed: {target}")
    print(f"sha256: {digest}")
    return target


def _market_meta(pkg: str, version: str) -> dict:
    """从 spec.py 静态提取插件市场展示元数据（不执行插件代码）。"""
    spec_py = _pkg_dir(pkg) / "spec.py"
    try:
        tree = ast.parse(spec_py.read_text(encoding="utf-8"), filename=str(spec_py))
    except (OSError, SyntaxError):
        tree = None
    fields: dict = {}
    doc = ""
    if tree is not None:
        doc = ast.get_docstring(tree) or ""
        constants: dict[str, object] = {}
        for stmt in tree.body:
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)):
                try:
                    constants[stmt.targets[0].id] = ast.literal_eval(stmt.value)
                except Exception:  # noqa: BLE001 - 非常量定义忽略
                    pass
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (func.id if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute) else "")
            if name != "PlatformSpec":
                continue
            for kw in node.keywords:
                if kw.arg not in ("key", "label", "glyph", "add_order",
                                  "has_checkin", "models_fetch", "proxy_module",
                                  "credit_parser", "static_models", "logo"):
                    continue
                try:
                    fields[kw.arg] = ast.literal_eval(kw.value)
                except Exception:  # noqa: BLE001
                    val = constants.get(getattr(kw.value, "id", ""))
                    if val is not None:
                        fields[kw.arg] = val
            break
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", doc) if p.strip()]
    description = re.sub(r"\s+", " ", paragraphs[0])[:240] if paragraphs else ""
    capabilities = ["auth"]
    if fields.get("static_models") or fields.get("models_fetch", "client") != "none":
        capabilities.append("models")
    if fields.get("proxy_module"):
        capabilities.append("chat")
    if fields.get("has_checkin", True):
        capabilities.append("checkin")
    if fields.get("credit_parser"):
        capabilities.append("usage")
    order = fields.get("add_order", 100)
    meta = {
        "key": pkg,
        "version": version,
        "title": str(fields.get("label") or pkg),
        "description": description,
        "capabilities": capabilities,
        "permissions": ["server-code"],
        "glyph": str(fields.get("glyph") or ""),
        "order": order if isinstance(order, int) else 100,
    }
    icon = _logo_data_uri(pkg, fields.get("logo"))
    if icon:
        meta["icon"] = icon
    return meta


_LOGO_MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}


def _logo_data_uri(pkg: str, logo: object) -> str:
    """把插件包自带 logo 编码为 data URI，供未安装时的插件市场条目展示。"""
    name = str(logo or "").strip()
    if not name or name != Path(name).name or name in (".", ".."):
        return ""
    path = _pkg_dir(pkg) / name
    mime = _LOGO_MEDIA_TYPES.get(path.suffix.lower())
    if not mime:
        return ""
    try:
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            return ""
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        return ""
    return f"data:{mime};base64,{encoded}"


def notes(tag: str) -> str:
    """发行说明：优先取标签注释正文，没有则给默认一行。"""
    pkg, version = _parse(tag)
    body = ""
    try:
        body = subprocess.check_output(
            ["git", "for-each-ref", f"refs/tags/{tag}",
             "--format=%(contents)"], cwd=_REPO,
            text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001 - 没有 git/没打注释标签时用默认说明
        body = ""
    if not body:
        body = f"{pkg} 插件独立发版 v{version}"
    meta = _market_meta(pkg, version)
    print(body)
    print("\n<!-- plugin-meta "
          + json.dumps(meta, ensure_ascii=False, separators=(",", ":")) + " -->")
    print(f"\n资产：{asset_name(pkg, version)}")
    return body


def cmd_list() -> None:
    seen: set[str] = set()
    for root in _PACKAGE_ROOTS:
        if not root.is_dir():
            continue
        for pkg_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            if (not (pkg_dir / "spec.py").is_file()
                    or pkg_dir.name.startswith("_") or pkg_dir.name in seen):
                continue
            seen.add(pkg_dir.name)
            source = "内置" if root == _PLATFORMS_DIR else "外部"
            try:
                specs = read_spec_meta(pkg_dir / "spec.py")
            except SpecMetaError as exc:
                print(f"{pkg_dir.name}: <解析失败：{exc}>")
                continue
            versions = sorted({s["version"] for s in specs})
            keys = ", ".join(s["key"] for s in specs)
            print(f"{pkg_dir.name:16s} v{'/'.join(v or '?' for v in versions):10s} "
                  f"[{keys}] ({source})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="插件独立发版工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", help="校验插件标签与 spec.py 版本")
    p_check.add_argument("tag")
    p_pack = sub.add_parser("pack", help="校验并打包插件发行 zip")
    p_pack.add_argument("tag")
    p_pack.add_argument("--out", default="dist")
    p_notes = sub.add_parser("notes", help="输出插件发行说明")
    p_notes.add_argument("tag")
    sub.add_parser("list", help="列出所有插件包（内置 + 外部）版本")
    args = parser.parse_args(argv)
    if args.cmd == "check":
        check(args.tag)
    elif args.cmd == "pack":
        pack(args.tag, args.out)
    elif args.cmd == "notes":
        notes(args.tag)
    elif args.cmd == "list":
        cmd_list()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())