"""插件自动更新后台线程。

两套外部插件系统（Magpie / Agent2Providers WASM）默认都自动更新；设置页按系统
分别开关。启动 60 秒后首检，之后按 ``PLUGIN_AUTOUPDATE_INTERVAL_HOURS`` 周期检查。
只更新市场里「已安装 + 检测到新版本」的插件；失败保留旧版本并继续下一个。

节奏策略：某轮出现更新失败或目录告警时，下一轮间隔按指数退避缩短（30 分钟起步，
逐轮翻倍，封顶为正常间隔），恢复正常后回到默认周期；设置页「立即检查更新」可随时
手动触发一轮，与后台线程共用同一把锁。
"""
import threading
import time

from .. import config, runtime_settings
from ..plugin_runtime.kinds import RUNTIME_MAGPIE, RUNTIME_WASM
from . import service, store

_RUNTIMES = (RUNTIME_MAGPIE, RUNTIME_WASM)
_RUN_LOCK = threading.Lock()
_START_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None

# 异常轮的退避间隔（秒）：30 分钟起步，每轮翻倍，封顶为正常间隔。
_BACKOFF_BASE_SEC = 30 * 60
_BACKOFF_MAX_STEPS = 4


def enabled_runtimes() -> set[str]:
    """设置页当前开启自动更新的运行时集合。"""
    return {runtime for runtime in _RUNTIMES
            if runtime_settings.plugin_autoupdate(runtime)}


def run_once(runtimes=None) -> list[dict]:
    """执行一轮自动更新；``runtimes`` 缺省时读设置页开关。

    返回 ``service.auto_update`` 的逐插件结果；同一时刻只允许一轮执行。
    """
    wanted = set(runtimes) if runtimes is not None else enabled_runtimes()
    if not wanted:
        return []
    with _RUN_LOCK:
        return service.auto_update(wanted)


def trigger_now(runtimes=None) -> dict:
    """手动立即触发一轮（设置页「立即检查更新」），返回完整报告。

    与后台线程共用同一把锁；报告含逐插件结果、跳过原因与目录告警。
    """
    wanted = set(runtimes) if runtimes is not None else enabled_runtimes()
    if not wanted:
        report = service.detect_updates(wanted)
        report["results"] = []
        return report
    with _RUN_LOCK:
        service.auto_update(wanted)
        return store.load_report()


def _backoff_interval(failures: int) -> float:
    """连续异常轮的间隔：退避封顶为正常间隔，回正后恢复默认。"""
    base = max(1, config.PLUGIN_AUTOUPDATE_INTERVAL_HOURS) * 3600
    if failures <= 0:
        return base
    steps = min(failures, _BACKOFF_MAX_STEPS)
    return min(base, _BACKOFF_BASE_SEC * (2 ** (steps - 1)))


def _log_round(report: dict) -> None:
    """打印一轮的更新结果与目录告警，不再静默。"""
    for row in report.get("results") or []:
        if row.get("ok"):
            print(f"[plugin-autoupdate] ✓ {row.get('title') or row['id']} "
                  f"已更新到 {row.get('version') or '最新版本'}", flush=True)
        else:
            print(f"[plugin-autoupdate] ⚠ {row.get('title') or row['id']} "
                  f"更新失败（保留旧版本）：{row.get('error')}", flush=True)
    for warning in report.get("warnings") or []:
        print(f"[plugin-autoupdate] ⚠ 目录告警：{warning}", flush=True)


def loop() -> None:
    """后台线程主体：首检等应用就绪，异常轮按退避间隔重试。"""
    time.sleep(60)
    failures = 0
    while True:
        try:
            results = run_once()
            report = store.load_report()
            _log_round(report)
            failed = [r for r in results if not r.get("ok")]
            has_warnings = bool(report.get("warnings"))
            failures = failures + 1 if (failed or has_warnings) else 0
        except Exception as exc:  # noqa: BLE001 - 后台线程不能因单轮异常退出
            print(f"[plugin-autoupdate] 检查异常：{exc}", flush=True)
            failures += 1
        time.sleep(_backoff_interval(failures))


def start() -> None:
    """幂等启动后台线程；间隔配成 0 时不启动。"""
    global _THREAD
    if config.PLUGIN_AUTOUPDATE_INTERVAL_HOURS <= 0:
        return
    with _START_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _THREAD = threading.Thread(target=loop, daemon=True,
                                   name="plugin-autoupdate")
        _THREAD.start()
