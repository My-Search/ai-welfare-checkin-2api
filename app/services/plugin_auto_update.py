"""插件自动更新：后台定时检查插件独立发行版，发现新版本自动升级。

默认开启（``runtime_settings.auto_plugin_update_enabled``，管理员可在「设置 →
系统全局」关闭，写入立即生效）。后台线程每 60 秒 tick 一次：开关开启且距上次
检查已满 ``config.PLUGIN_AUTO_UPDATE_INTERVAL_HOURS`` 小时，才真正执行一轮：

1. 拉取插件发行索引（与插件中心「检查更新」同一个 ``service.check_updates``）；
2. 对「已安装 + 有新版」的插件逐个调用 ``service.update_plugin``——与手动点
   「更新」完全同一条路径（校验 sha256、安装覆盖包、热重挂路由）；
3. 把本轮结果（时间 / 已更新 / 失败）记入 meta，供设置页展示。

自动更新覆盖所有安装形态的插件：内置平台包走覆盖包，独立外部插件（含本地
zip / GitHub 安装）只要发行索引里有同 key 的 ``plugin-<pkg>-v*`` 发行版，也
按同一条检查/更新路径自动升级；没有发行版的普通外部插件仍由管理员在插件
中心手动「从来源更新」。
"""
import sys
import time

from .. import config, runtime_settings
from ..plugin_market import service as market_service

_TICK_SECONDS = 60
# 启动稍等：让建库/迁移/首次额度刷新先跑完，避免与启动期抢资源
_STARTUP_DELAY_SECONDS = 30


def interval_seconds() -> int:
    return max(1, int(config.PLUGIN_AUTO_UPDATE_INTERVAL_HOURS)) * 3600


def due(now: float | None = None) -> bool:
    """本轮是否该执行自动检查：开关关闭或未到间隔都返回 False。"""
    ts = time.time() if now is None else float(now)
    if not runtime_settings.auto_plugin_update_enabled():
        return False
    last = runtime_settings.plugin_auto_update_last()
    try:
        last_at = float(last.get("at") or 0)
    except (TypeError, ValueError):
        last_at = 0.0
    return last_at <= 0 or ts - last_at >= interval_seconds()


def run(now: float | None = None, mount_app=None) -> dict:
    """执行一轮「检查 + 自动更新」，记录并返回结果。

    检查失败（网络/限流）只记录不抛出，下一轮到间隔后自然重试；单个插件
    更新失败不影响其余插件，失败项记入 ``failed``。结果同时写入 meta，设置页
    据此展示「上次自动检查」。
    """
    ts = time.time() if now is None else float(now)
    result: dict = {"at": ts, "ok": False, "error": "", "updated": [], "failed": []}
    try:
        payload = market_service.check_updates(force=True)
    except Exception as exc:  # noqa: BLE001 - 后台线程不能因单轮失败退出
        result["error"] = f"检查插件更新失败：{exc}"
        runtime_settings.set_plugin_auto_update_last(result)
        return result
    error = str((payload.get("updates") or {}).get("error") or "")
    if error:
        result["error"] = error
        runtime_settings.set_plugin_auto_update_last(result)
        return result
    targets = [e for e in payload.get("entries") or []
               if e.get("installed") and e.get("updateAvailable")]
    for entry in targets:
        entry_id = str(entry.get("id") or "")
        info = {
            "id": entry_id,
            "title": str(entry.get("title") or entry.get("name") or ""),
            "from": str(entry.get("version") or ""),
            "to": str(entry.get("latestVersion") or ""),
        }
        try:
            res = market_service.update_plugin(entry_id, "", mount_app)
        except Exception as exc:  # noqa: BLE001 - 单个失败不打断整批
            result["failed"].append({**info, "error": str(exc)})
            continue
        if res.get("updated"):
            info["to"] = str(res.get("version") or info["to"])
            result["updated"].append(info)
    result["ok"] = not result["failed"]
    runtime_settings.set_plugin_auto_update_last(result)
    return result


def _report(result: dict) -> None:
    if result.get("error"):
        print(f"[plugin-auto-update] ⚠ {result['error']}", flush=True)
    for item in result.get("updated") or []:
        print(f"[plugin-auto-update] ✓ 已自动更新 {item.get('title') or item.get('id')} "
              f"{item.get('from')} → {item.get('to')}", flush=True)
    for item in result.get("failed") or []:
        print(f"[plugin-auto-update] ⚠ {item.get('title') or item.get('id')} "
              f"自动更新失败：{item.get('error')}", flush=True)


def _running_app():
    """正在运行的 FastAPI 应用（未导入 main 时返回 None，仅跳过路由重挂）。"""
    module = sys.modules.get("app.main")
    return getattr(module, "app", None)


def auto_update_loop() -> None:
    """后台线程：每 60 秒 tick，到期且开关开启时执行一轮自动检查+更新。"""
    time.sleep(_STARTUP_DELAY_SECONDS)
    while True:
        try:
            if due():
                _report(run(mount_app=_running_app()))
        except Exception as exc:  # noqa: BLE001 - 线程不能因单轮异常退出
            print(f"[plugin-auto-update] 自动更新线程异常: {exc}", flush=True)
        time.sleep(_TICK_SECONDS)