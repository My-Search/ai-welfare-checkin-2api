"""市场缓存与版本工具。

已装 Magpie 插件记录在 ``plugin_runtime.magpie.registry``；WASM 记录在
``plugin_runtime.wasm.registry``。本模块承载目录缓存、展示排序用的版本比较、
完整性值判定与自动更新报告落盘。
"""
import re
import time

from ..plugin_paths import cache_dir, root_dir
from ..core.jsonfile import read_json, write_json


# ---------------------------------------------------------------------------
# 目录缓存（成功写入 fetchedAt；失败不影响旧缓存）
# ---------------------------------------------------------------------------
def cache_get(name: str, ttl: int | None = None):
    """返回 ``(payload, fresh)``；无缓存返回 ``(None, False)``。"""
    raw = read_json(cache_dir() / f"{name}.json", None)
    if not isinstance(raw, dict) or "data" not in raw:
        return None, False
    from .. import config
    fetched = raw.get("fetchedAt") or 0
    ttl = config.PLUGIN_MARKET_CACHE_TTL if ttl is None else ttl
    try:
        age = time.time() - float(fetched)
    except (TypeError, ValueError):
        age = ttl + 1
    return raw["data"], 0 <= age < ttl


def cache_put(name: str, data) -> None:
    write_json(cache_dir() / f"{name}.json",
               {"fetchedAt": time.time(), "data": data})


# ---------------------------------------------------------------------------
# 版本号比较（只用于「有没有新版本」提示，不参与安全判定）
# ---------------------------------------------------------------------------
# 支持 semver 预发布段：``1.2.3`` > ``1.2.3-beta.2`` > ``1.2.3-beta.1``。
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


# ---------------------------------------------------------------------------
# 完整性值判定（版本号相同但发行内容变了，也算有新版本）
# ---------------------------------------------------------------------------
def integrity_changed(candidate: str, current: str) -> bool:
    """两个完整性值是否指向不同内容（``sha512-…`` / ``sha256:…`` 前缀归一）。

    任一为空则不判定（拿不到对比基准，宁可不动），避免误判出「永远可更新」。
    """
    left = _digest_key(candidate)
    right = _digest_key(current)
    return bool(left) and bool(right) and left != right


def _digest_key(value: str) -> str:
    text = (value or "").strip().lower()
    for prefix in ("sha512-", "sha256:", "sha256-"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


# ---------------------------------------------------------------------------
# 自动更新报告落盘（设置页展示最近一轮的逐插件结果与目录告警）
# ---------------------------------------------------------------------------
_REPORT_NAME = "autoupdate-report.json"


def save_report(report: dict) -> None:
    write_json(root_dir() / _REPORT_NAME, report)


def load_report() -> dict:
    return read_json(root_dir() / _REPORT_NAME, {})


def safe_package_dir(name: str) -> str:
    """npm 包名 → 目录名（``@scope/pkg`` → ``@scope__pkg`` 的扁平形式）。"""
    from .errors import MarketError

    text = re.sub(r"[^A-Za-z0-9_.@/-]+", "-", str(name or "")).strip("-/")
    text = text.replace("/", "__")
    if not text or text.startswith("."):
        raise MarketError("插件包名无效")
    if len(text) > 120:
        raise MarketError("插件包名过长")
    return text