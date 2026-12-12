"""前端脚本拆分的加载契约：dashboard 必须按顺序加载全部 ``app-*.js``。

拆成多个经典脚本后（非 ES module，共享全局词法作用域），漏加载一个文件就是
「某个按钮静默不工作」；顺序错乱则可能让顶层立即执行的代码读不到后定义的
全局。这里把「模板引用的文件」与「磁盘上的文件」钉成同一份清单，防止以后
加/改名时只改一边。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 加载顺序 = 原单文件内的区块顺序（core → 各功能页），见 dashboard.html。
APP_JS_ORDER = (
    "app-core.js", "app-plugins.js", "app-tree.js", "app-auth.js",
    "app-accounts.js", "app-settings.js", "app-data.js", "app-proxy.js",
)


def _html() -> str:
    return (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")


def test_dashboard_loads_split_scripts_in_order():
    html = _html()
    assert "/static/app.js?" not in html, "旧的单文件 app.js 已拆分，不应再被引用"
    positions = [html.index(f"/static/{name}?") for name in APP_JS_ORDER]
    assert positions == sorted(positions), "app-*.js 的加载顺序必须保持拆分前的区块顺序"


def test_every_split_script_is_loaded_once():
    html = _html()
    for name in APP_JS_ORDER:
        assert html.count(f"/static/{name}?") == 1, f"{name} 应且仅应被加载一次"
    # 磁盘上不允许存在模板未加载的 app-*.js（新增文件必须同步进模板）
    on_disk = {p.name for p in (ROOT / "static").glob("app-*.js")}
    assert on_disk == set(APP_JS_ORDER)


def test_core_defines_shared_globals_before_use():
    """共享工具必须在 core 里（后续文件只声明本页对象，不重复定义）。"""
    core = (ROOT / "static/app-core.js").read_text(encoding="utf-8")
    for name in ("api", "toast", "esc", "platformMeta", "CreditTooltip"):
        assert f"function {name}(" in core or f"const {name} = " in core, name