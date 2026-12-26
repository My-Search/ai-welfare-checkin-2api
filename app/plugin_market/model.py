"""插件市场的统一清单模型。

一条 ``MarketEntry`` 描述一个平台插件：名称、来源、能力、权限、兼容性与
安装状态。前端只消费 ``public()`` 的 JSON（不暴露 ``source_ref`` 内部字段）。
"""
from dataclasses import dataclass, field
from typing import Any

from ..plugin_runtime.kinds import RUNTIME_NATIVE
from .icons import resolve_icon

COMPAT_FULL = "full"
COMPAT_UNSUPPORTED = "unsupported"

_PUBLISHER_LABELS = {
    "official": "官方",
    "local": "本地",
    "third-party": "第三方",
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
    "filesystem": "读写本机文件",
    "local-process": "启动本机进程",
}

_COMPAT_LABELS = {
    COMPAT_FULL: "完整支持",
    COMPAT_UNSUPPORTED: "本地不支持",
}


def publisher_label(value: str) -> str:
    return _PUBLISHER_LABELS.get(value, value or "第三方")


def capability_labels(values: list[str]) -> list[str]:
    return [_CAPABILITY_LABELS.get(v, v) for v in values]


def permission_labels(values: list[str]) -> list[str]:
    return [_PERMISSION_LABELS.get(v, v) for v in values]


def compatibility_label(value: str) -> str:
    return _COMPAT_LABELS.get(value, value)


@dataclass
class MarketEntry:
    """市场里的一条插件（与「是否已安装」解耦，安装状态由市场服务叠加）。"""

    id: str
    name: str
    title: str
    version: str = ""
    source: str = "native"
    runtime: str = RUNTIME_NATIVE
    kind: str = "platform"
    description: str = ""
    publisher: str = "local"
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

    # ---- 独立版本 / 更新信息 ----
    package: str = ""              # 内置平台包目录名（app/platforms/<package>）
    overlaid: bool = False         # 当前生效的是独立更新覆盖包
    bundled_version: str = ""      # 覆盖生效时，软件主体随附的版本
    latest_version: str = ""       # 插件发行索引里的最新版本（最近一次检查）
    origin: dict[str, Any] | None = None   # 外部插件安装来源记录

    # ---- 运行期叠加（不是插件自身的声明）----
    installed: bool = False
    installed_version: str = ""
    enabled: bool = False
    update_available: bool = False
    external: bool = False

    def public(self) -> dict:
        """前端载荷：只给渲染需要的字段（不泄漏内部登记信息）。"""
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
            "package": self.package,
            "overlaid": self.overlaid,
            "bundledVersion": self.bundled_version,
            "latestVersion": self.latest_version,
            "origin": dict(self.origin) if self.origin else None,
            "meta": dict(self.meta),
        }