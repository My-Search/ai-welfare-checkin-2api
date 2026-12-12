"""市场统一清单（manifest）的数据模型与归一化工具。

一条 ``MarketEntry`` 同时回答四个问题：

1. **是什么**：id / 名称 / 版本 / 来源 / 作者（official / recommended / ...）；
2. **能做什么**：capabilities（auth / models / chat / usage / checkin / tools）；
3. **要什么权限**：permissions（network / browser / local-process / ...）；
4. **在本系统里跑到什么程度**：runtime + compatibility（full / partial）。

前端只消费 ``public()`` 的 JSON；下载地址、完整性校验等安装细节留在
``source_ref`` 里，由安装器消费，不暴露给普通页面。
"""
import re
from dataclasses import dataclass, field
from typing import Any

from ..plugin_runtime.kinds import (  # noqa: F401 - 市场侧从这里取运行时名
    RUNTIME_MAGPIE, RUNTIME_NATIVE, RUNTIME_WASM,
)
from .icons import resolve_icon

COMPAT_FULL = "full"
COMPAT_PARTIAL = "partial"
COMPAT_UNSUPPORTED = "unsupported"

_PUBLISHER_LABELS = {
    "official": "官方",
    "recommended": "推荐",
    "community": "社区",
    "third-party": "第三方",
    "local": "本地",
}

_CAPABILITY_LABELS = {
    "auth": "登录/鉴权",
    "models": "模型清单",
    "chat": "对话转发",
    "usage": "额度查询",
    "checkin": "签到/领取",
    "tools": "工具调用",
    "events": "事件钩子",
    "images": "生图",
}

_PERMISSION_LABELS = {
    "network": "访问上游网络",
    "server-code": "服务端任意代码",
    "browser": "打开/控制浏览器",
    "local-process": "启动本机进程",
    "filesystem": "读取本机文件",
    "desktop-credentials": "读取桌面客户端凭据",
    "websocket": "建立 WebSocket",
    "storage": "读写插件存储",
}

_COMPAT_LABELS = {
    COMPAT_FULL: "完整支持",
    COMPAT_PARTIAL: "部分支持",
    COMPAT_UNSUPPORTED: "本地不支持",
}


def _text(value: Any, limit: int = 4000) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def publisher_label(value: str) -> str:
    return _PUBLISHER_LABELS.get(value, value or "第三方")


def capability_labels(values: list[str]) -> list[str]:
    return [_CAPABILITY_LABELS.get(v, v) for v in values]


def permission_labels(values: list[str]) -> list[str]:
    return [_PERMISSION_LABELS.get(v, v) for v in values]


def compatibility_label(value: str) -> str:
    return _COMPAT_LABELS.get(value, value)


# 只按「包自述文本」粗判权限：没有执行插件就不能更精确。页面会标注
# 「按包描述推断」，真正的高危动作仍由管理员安装 + 运行时边界兜底。
_PERMISSION_HINTS = (
    ("browser", (r"\bbrowser\b", r"\bchrome\b", r"\bchromium\b", "浏览器")),
    ("local-process", (r"\bcli\b", r"\blocal process\b", r"\bspawn\b",
                       r"\bdesktop app\b", "本机进程", "桌面端进程")),
    ("filesystem", (r"\bread-only\b", r"credentials\.json", r"\bfiles?\b",
                    r"\bcredentials?\b", "读取本机", "凭据文件")),
    ("websocket", (r"\bwebsockets?\b", r"\bwss?://")),
    ("desktop-credentials", (r"\bdesktop credentials?\b", r"desktop's saved",
                             "桌面客户端凭据", "本机凭据")),
)


def infer_permissions(description: str, readme: str = "",
                      repository: str = "") -> list[str]:
    """按包描述推断权限（保守：network 恒有，关键字命中才追加）。

    英文用词边界，避免 ``file`` 命中 ``profile``、``cli`` 命中 ``click`` 这类
    假阳性；中文仍按短语命中。这里不追求精确，市场必须让管理员看到「可能碰
    什么」；真正的边界是「安装/启用仅限管理员」与运行时只给插件一个受限宿主。
    """
    text = f"{description}\n{readme}\n{repository}".lower()
    out = ["network"]
    for name, needles in _PERMISSION_HINTS:
        if any(re.search(needle, text) for needle in needles):
            out.append(name)
    return out


def infer_capabilities(description: str, readme: str = "",
                       providers: list[str] | None = None) -> list[str]:
    """按包描述推断能力；provider 包默认至少 auth + models。"""
    text = f"{description}\n{readme}".lower()
    out: list[str] = []
    if providers:
        out.extend(["auth", "models"])
    needles = (
        ("chat", ("chat", "completion", "messages", "对话", "请求")),
        ("usage", ("usage", "quota", "balance", "额度", "用量")),
        ("checkin", ("check-in", "checkin", "claim", "daily", "签到", "领取")),
        ("tools", ("tool", "mcp", "工具")),
        ("events", ("event", "hook", "事件")),
        ("images", ("image", "生图", "图片")),
    )
    for name, words in needles:
        if any(word in text for word in words) and name not in out:
            out.append(name)
    return out


@dataclass
class MarketEntry:
    """市场里的一条插件（与「是否已安装」解耦，安装状态由市场服务叠加）。"""

    id: str
    name: str
    title: str
    version: str = ""
    source: str = "native"           # native | magpie | github | agent2api-wasm
    runtime: str = RUNTIME_NATIVE
    kind: str = "platform"           # platform | provider
    description: str = ""
    publisher: str = "third-party"
    providers: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    compatibility: str = COMPAT_FULL
    compatibility_note: str = ""
    homepage: str = ""
    repository: str = ""
    icon: str = ""
    installable: bool = True
    source_ref: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    # ---- 运行期叠加（不是插件自身的声明）----
    installed: bool = False
    installed_version: str = ""
    enabled: bool = False
    update_available: bool = False
    external: bool = False

    def public(self) -> dict:
        """前端载荷：只给渲染需要的字段（不泄漏下载细节）。"""
        return {
            "id": self.id,
            "name": self.name,
            "title": self.title,
            "version": self.version,
            "source": self.source,
            "runtime": self.runtime,
            "kind": self.kind,
            "description": self.description,
            "publisher": self.publisher,
            "publisherLabel": publisher_label(self.publisher),
            "providers": list(self.providers),
            "capabilities": list(self.capabilities),
            "capabilityLabels": capability_labels(self.capabilities),
            "permissions": list(self.permissions),
            "permissionLabels": permission_labels(self.permissions),
            "compatibility": self.compatibility,
            "compatibilityLabel": compatibility_label(self.compatibility),
            "compatibilityNote": self.compatibility_note,
            "homepage": self.homepage,
            "repository": self.repository,
            "icon": resolve_icon(self.icon),
            "installable": self.installable,
            "installed": self.installed,
            "installedVersion": self.installed_version,
            "enabled": self.enabled,
            "updateAvailable": self.update_available,
            "external": self.external,
            "meta": dict(self.meta),
        }