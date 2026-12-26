"""原生平台插件的安装/卸载适配器。

插件中心、插件市场、一键清理和 ``/api/platforms/center`` 都经这里走同一套
账号守卫与级联删除规则，避免不同入口行为漂移。
"""
from .. import db
from .. import platforms as platform_registry
from ..plugin_runtime.kinds import RUNTIME_NATIVE
from . import model
from .errors import MarketError


def ensure_no_accounts(keys: list[str], action: str, *,
                       force: bool = False) -> int:
    """卸载前的账号守卫：插件会从**所有用户**的树里消失。

    任一用户仍有账号就拒绝；``force=True`` 则级联删除这些平台上全部用户的
    账号、签到日志与分组（不可恢复），返回删除的账号数。安装状态是全局的，
    所以这里数的是全部用户，而不是当前操作者自己名下的。
    """
    if not keys:
        return 0
    count = 0
    for user in db.list_users():
        count += sum(1 for a in db.list_accounts(user["id"])
                     if a.get("platform") in keys)
    if not count:
        return 0
    if not force:
        raise MarketError(f"该插件下仍有 {count} 个账号，请先删除账号再{action}")
    return sum(db.delete_platform_data(key) for key in keys)


class NativeAdapter:
    """本仓库平台包 / 外部 Python 插件：安装 = 写启用清单，代码随进程加载。"""

    key = RUNTIME_NATIVE

    def plugin_id_of(self, entry: model.MarketEntry) -> str:
        return str((entry.source_ref or {}).get("key") or "")

    def entry_id_of(self, plugin_id: str) -> str:
        return f"native:{plugin_id}"

    def platform_keys_for(self, entry: model.MarketEntry) -> list[str]:
        key = self.plugin_id_of(entry)
        return [key] if key else []

    def owned_keys(self, entry: model.MarketEntry) -> list[str]:
        return self.platform_keys_for(entry)

    def install(self, entry: model.MarketEntry, version: str = "",
                user_id: str = "") -> dict:
        key = self.plugin_id_of(entry)
        if not platform_registry.install(key):
            raise MarketError("平台插件不存在")
        platform_registry.reset_cache()
        return {"ok": True, "id": entry.id, "installed": True,
                "platforms": [key], "mount": [key]}

    def uninstall(self, entry: model.MarketEntry, user_id: str = "",
                  *, force: bool = False) -> dict:
        key = self.plugin_id_of(entry)
        p = platform_registry.available(key)
        if p is None:
            raise MarketError("平台插件不存在")
        if platform_registry.get(key) is None:
            return {"ok": True, "id": entry.id, "installed": False}
        ensure_no_accounts([key], "卸载", force=force)
        external = bool(getattr(p, "external", False))
        platform_registry.uninstall(key)
        if external:
            from ..platforms import ext_install
            ext_install.remove_external(key)
        platform_registry.reset_cache()
        return {"ok": True, "id": entry.id, "installed": False}

    def set_enabled(self, entry: model.MarketEntry, enabled: bool,
                    user_id: str = "") -> dict:
        if not enabled:
            raise MarketError("本仓库平台请用「卸载」停用（需要账号占用检查）")
        return self.install(entry, "", user_id)

    def annotate(self, entries: list[model.MarketEntry]) -> None:
        for entry in entries:
            if entry.runtime == self.key:
                entry.meta["platformKeys"] = self.platform_keys_for(entry)


_ADAPTER = NativeAdapter()


def get(runtime: str) -> NativeAdapter | None:
    return _ADAPTER if str(runtime or "") == RUNTIME_NATIVE else None


def annotate(entries: list[model.MarketEntry]) -> list[model.MarketEntry]:
    """把已装状态 / 平台 key 叠加到目录条目。"""
    _ADAPTER.annotate(entries)
    return entries