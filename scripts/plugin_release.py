#!/usr/bin/env python3
"""插件独立发版工具（与软件主体发版隔离，只在有插件变更时单独打插件标签）。

约定（详见 docs/plugins.md / docs/plugin-market.md）：
- 标签：``plugin-<pkg>-v<version>``，pkg 是 ``app/platforms/<pkg>/`` 目录名；
- version 是该包 spec.py 里所有 PlatformSpec 声明的独立 semver（与软件主体
  版本 ``app/version.py`` 无关，改插件就递增插件版本）；
- 打包产物：``plugin-<pkg>-<version>.zip``（顶层目录 ``<pkg>/``）。

用法（在仓库根执行；推标签由 .github/workflows/plugin-release.yml 自动发版）：
  python scripts/plugin_release.py check plugin-zcode-v1.0.1
  python scripts/plugin_release.py pack  plugin-zcode-v1.0.1 --out dist
  python scripts/plugin_release.py notes plugin-zcode-v1.0.1
  python scripts/plugin_release.py list
"""
import argparse
import hashlib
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


def _specs(pkg: str) -> list[dict]:
    pkg_dir = _PLATFORMS_DIR / pkg
    spec_py = pkg_dir / "spec.py"
    if not spec_py.is_file():
        _die(f"平台包不存在：{pkg_dir.relative_to(_REPO)}")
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
    if problems:
        _die("；".join(problems))
    print(f"OK: {pkg} v{version}（平台：{', '.join(keys)}）")
    return pkg, version, specs


def pack(tag: str, out_dir: str = "dist") -> Path:
    """把 ``app/platforms/<pkg>/`` 打成发行 zip（固定时间戳，便于复现）。"""
    pkg, version, _ = check(tag)
    pkg_dir = _PLATFORMS_DIR / pkg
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
    print(body)
    print(f"\n资产：{asset_name(pkg, version)}")
    return body


def cmd_list() -> None:
    for pkg_dir in sorted(p for p in _PLATFORMS_DIR.iterdir() if p.is_dir()):
        if not (pkg_dir / "spec.py").is_file() or pkg_dir.name.startswith("_"):
            continue
        try:
            specs = read_spec_meta(pkg_dir / "spec.py")
        except SpecMetaError as exc:
            print(f"{pkg_dir.name}: <解析失败：{exc}>")
            continue
        versions = sorted({s["version"] for s in specs})
        keys = ", ".join(s["key"] for s in specs)
        print(f"{pkg_dir.name:16s} v{'/'.join(v or '?' for v in versions):10s} [{keys}]")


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
    sub.add_parser("list", help="列出所有内置平台包版本")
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