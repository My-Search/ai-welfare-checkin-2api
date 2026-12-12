"""WASM 能力表：官方能力清单、方法到能力的映射、本宿主的支持范围。

单一数据源是同目录的 ``capabilities.json``（对齐官方 3.6.8）：安装期用它校验
插件清单，市场用它算兼容性，``host.mjs`` 用它在每次宿主调用前做权限闸。
改能力只改那一份，Python 与宿主不会各写一套而漂移。

官方对个别提供商还有专属约束（哪个 provider 才能声明哪项能力、原生辅助的
归属等）。那些能力本宿主一律不实现，插件装上也调不通，所以这里不重复校验。
"""
import json
from functools import lru_cache
from pathlib import Path

TARGET = "wasm32-unknown-unknown"
ABI = 1

#: 能力必须与 wasm.json 里对应的声明同时出现，少一边都是无效清单。
PAIRED_DECLARATIONS = {
    "desktop.launch.v1": "desktop_launch",
    "login.managed.v1": "managed_login",
    "http.account-origin.v1": "account_origin",
}


class ManifestError(ValueError):
    """插件清单（pack.json / wasm.json）不合法，信息直接展示给用户。"""


@lru_cache(maxsize=1)
def table() -> dict:
    raw = json.loads(
        Path(__file__).with_name("capabilities.json").read_text(encoding="utf-8"))
    return raw


def official() -> list[str]:
    return list(table()["official"])


def method_rule(method: str) -> dict | None:
    return table()["methods"].get(method)


def labels(capabilities) -> list[str]:
    known = table()["labels"]
    return [known.get(cap, cap) for cap in capabilities]


def _text_list(value, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ManifestError(f"Wasm 权限清单的 {name} 必须是字符串数组")
    return list(value)


def _int(value) -> int | None:
    """清单里的整数；不是整数（缺失、字符串、布尔）返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def validate_manifest(pack: dict, spec: dict) -> list[str]:
    """按官方规则校验 pack.json / wasm.json，返回插件声明的能力列表。"""
    protocol = _int(pack.get("protocol"))
    if protocol != 1:
        raise ManifestError(
            f"插件协议版本 {pack.get('protocol')!r} 不受支持（当前支持 1）")
    entry = pack.get("entry")
    if not isinstance(entry, dict) or list(entry) != [TARGET]:
        raise ManifestError("Wasm 插件包必须只声明一个跨平台入口")
    wasm_name = str(entry[TARGET] or "")
    if not wasm_name.endswith(".wasm") or "\\" in wasm_name \
            or wasm_name.startswith("/") or ".." in wasm_name.split("/"):
        raise ManifestError(f"Wasm 入口必须是包内的 .wasm 文件：{wasm_name!r}")
    providers = pack.get("providers")
    if not isinstance(providers, list) or len(providers) != 1 \
            or not isinstance(providers[0], dict) \
            or not isinstance(providers[0].get("id"), str) \
            or not providers[0]["id"] \
            or _int(providers[0].get("order", 0)) is None \
            or not isinstance(providers[0].get("default_enabled", True), bool):
        raise ManifestError("Wasm 插件包必须只声明一个提供商")

    if not isinstance(spec, dict):
        raise ManifestError("Wasm 权限清单格式无效")
    abi = _int(spec.get("abi"))
    if abi != ABI:
        raise ManifestError(
            f"插件需要 Wasm 接口 {spec.get('abi')!r}，当前支持 {ABI}")

    requires = _text_list(spec.get("requires"), "requires")
    limits = table()["limits"]
    if len(requires) > len(official()):
        raise ManifestError("Wasm 能力声明过多")
    known, retired = set(official()), set(table()["retired"])
    for capability in requires:
        if capability in known:
            continue
        if capability in retired:
            raise ManifestError(
                f"当前插件版本过旧，所依赖的旧能力（{capability}）已下线，"
                "请更新插件到最新版本")
        raise ManifestError(
            f"插件与当前软件版本不兼容（不支持能力 {capability}），"
            "请先更新插件或升级软件")

    declared = set(requires)
    for capability, dependencies in table()["dependencies"].items():
        if capability not in declared:
            continue
        missing = [dep for dep in dependencies if dep not in declared]
        if missing:
            raise ManifestError(
                f"Wasm 能力 {capability} 缺少依赖声明（{', '.join(missing)}）")
    if "login.captcha.aliyun.v1" in declared and not declared & {
            "login.managed.v1", "login.interaction.v1", "login.sms.v1"}:
        raise ManifestError(
            "Wasm 能力 login.captcha.aliyun.v1 需要搭配托管登录、"
            "交互式登录或短信登录能力声明")

    for capability, field in PAIRED_DECLARATIONS.items():
        if (capability in declared) != (spec.get(field) is not None):
            raise ManifestError(
                f"能力 {capability} 必须与 wasm.json 的 {field} 声明同时出现")

    low, high = limits["memory_mib"]
    clo, chi = limits["concurrency"]
    memory = _int(spec.get("memory_mib"))
    concurrency = _int(spec.get("concurrency"))
    hard_limit = spec.get("concurrency_hard_limit")
    hard_limit = chi if hard_limit is None else _int(hard_limit)
    if (memory is None or not low <= memory <= high) \
            or (concurrency is None or not clo <= concurrency <= chi) \
            or not clo <= hard_limit <= chi:
        raise ManifestError(
            f"Wasm 资源声明超出允许范围（内存 {low}–{high} MiB，并发 {clo}–{chi}）")

    helpers = _text_list(spec.get("helpers"), "helpers")
    if len(helpers) > limits["helpers"] or any(
            not helper or len(helper) > 80
            or not all(c.isalnum() and c.isascii() or c in "-_." for c in helper)
            for helper in helpers):
        raise ManifestError("Wasm 原生辅助能力声明无效")
    if helpers and "native.helpers.v1" not in declared:
        raise ManifestError("Wasm 原生辅助能力声明无效")

    origins = _text_list(spec.get("origins"), "origins")
    if len(origins) > limits["origins"]:
        raise ManifestError("Wasm 网络地址声明过多")
    return requires


def check_manifest_size(size: int) -> None:
    if size > table()["limits"]["manifest_bytes"]:
        raise ManifestError("Wasm 权限清单过大")


def capability_status(capability: str) -> str:
    """本宿主对一项能力的实现程度：``full`` / ``partial`` / ``none``。"""
    if capability in table()["unsupported"]:
        return "none"
    rules = [rule for rule in table()["methods"].values()
             if capability in rule["requires"]]
    refused = [rule for rule in rules if rule.get("unsupported")]
    if not refused:
        return "full"
    return "partial" if len(refused) < len(rules) else "none"


def analyze(requires) -> dict:
    """插件声明的能力里，本宿主没实现（``missing``）与只实现了一部分
    （``degraded``）的各是哪些。"""
    missing, degraded = [], []
    for capability in requires:
        status = capability_status(capability)
        if status == "none":
            missing.append(capability)
        elif status == "partial":
            degraded.append(capability)
    return {"missing": missing, "degraded": degraded,
            "level": "full" if not missing and not degraded else "partial"}


def compat_note(requires) -> str:
    """市场条目的兼容性说明：按插件实际声明的能力写，不再是一句通用文案。"""
    result = analyze(requires)
    if result["level"] == "full":
        return "插件声明的宿主能力本宿主全部实现。"
    parts = []
    if result["missing"]:
        parts.append("本宿主未实现：" + "、".join(labels(result["missing"])))
    if result["degraded"]:
        parts.append("仅部分实现：" + "、".join(labels(result["degraded"])))
    return "；".join(parts) + "。用到这些能力的功能会返回「不支持」。"
