"""版本号比较（semver）：只用于「哪个更新」的排序，不参与任何安全判定。"""
import re

_VERSION_RE = re.compile(
    r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$")


def _prerelease_key(pre: str) -> tuple:
    """预发布段排序键：数字段数值比、字母段字典比，数字段 < 字母段。"""
    out = []
    for part in pre.split("."):
        if part.isdigit():
            out.append((0, int(part), ""))
        else:
            out.append((1, 0, part))
    return tuple(out)


def version_key(value: str) -> tuple:
    """版本排序键：正式版 > 预发布版；同预发布段按 semver 规则比。

    非版本号文本排最后，只按字符串比——比较任何两个键都不会抛 TypeError。
    """
    text = (value or "").strip()
    match = _VERSION_RE.match(text)
    if not match:
        return (0, 0, 0, 0, ((1, 0, text),))
    major, minor, patch, pre = match.groups()
    parts = (int(major or 0), int(minor or 0), int(patch or 0))
    if not pre:
        return (*parts, 1, ())
    return (*parts, 0, _prerelease_key(pre))


def is_newer(candidate: str, current: str) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    if candidate == current:
        return False
    return version_key(candidate) > version_key(current)
