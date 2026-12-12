"""面板可改的全局运行期设置（存 meta 表；环境变量只是首次默认值/兜底）。

为什么要有这一层：`WBINTL_*` 这类是「部署之后还要调」的运行参数——上游把免费
模型改名、沙箱链路不稳要临时关掉网页通道——每改一次都重建容器不现实。meta 表
本来就是全局 KV（SECRET_KEY 等已在用），写进去立即生效、无需重启。

读取路径必须便宜：后台每次跑每日活跃都要问一次模型，所以带进程内缓存，写入
时失效。缓存是每进程一份：单进程 uvicorn（本项目默认部署形态）下立即一致；
多 worker 时各自缓存，改完最多在其它 worker 上滞后到下次写入/重启。

只放**全局**设置（不分用户）：这里的值影响后台签到链路，本身没有
「按用户不同」的语义。用户级设置仍走 users 表（见 checkin_router 的 /api/settings）。
"""
import json
import re
import threading

from . import config, db
from .plugin_runtime.kinds import RUNTIME_MAGPIE, RUNTIME_WASM

# meta 键：加前缀避免与其它全局 KV 撞名
K_DAILY_MODEL = "wbintl_daily_model"
K_DAILY_WEB = "wbintl_daily_web"
K_WEB_TIMEOUT = "wbintl_web_turn_timeout"
K_COOLDOWN_CLEAR_MODES = "cooldown_clear_modes"   # {平台: off|any|balance}
# 旧键（平台勾选数组）。值形状与新设置不兼容，**永不读取**——升级前的勾选按
# 「全部重置为关闭」处理（新键缺省即全关），只在保存/复位时顺手清掉，
# 避免库里留着一个看起来还生效、实际已被废弃的值。
K_COOLDOWN_CLEAR_LEGACY = "cooldown_clear_platforms"

# 插件自动更新：按外部插件系统分别开关（默认开启）
K_PLUGIN_AUTOUPDATE_MAGPIE = "plugin_autoupdate_magpie"
K_PLUGIN_AUTOUPDATE_WASM = "plugin_autoupdate_wasm"
_PLUGIN_AUTOUPDATE_KEYS = {
    RUNTIME_MAGPIE: K_PLUGIN_AUTOUPDATE_MAGPIE,
    RUNTIME_WASM: K_PLUGIN_AUTOUPDATE_WASM,
}
_PLUGIN_AUTOUPDATE_LABELS = {
    RUNTIME_MAGPIE: "Magpie 插件",
    RUNTIME_WASM: "Agent2Providers WASM 插件",
}

def _cooldown_clear_choices() -> tuple[str, ...]:
    """可配「全冷却自动消除」的平台 = 有真实账号且未关闭该能力的固定平台。

    唯一来源：平台注册表（``supports_cooldown_clear``）。OpenCode Zen（虚拟
    无账号）与自定义提供商（custom:<id>，每家账号数通常很少）不在选项里。
    """
    from . import platforms
    return tuple(p.key for p in platforms.all_platforms()
                 if p.spec.supports_cooldown_clear and not p.spec.virtual)


def cooldown_clear_label(platform: str) -> str:
    """平台展示名（唯一来源：注册表；custom:<id> 由 providers 解析）。"""
    from . import platforms
    p = platforms.get(platform)
    return p.label if p else platform

# 冷却消除的三态模式（每个平台独立选择，默认 off）
COOLDOWN_MODE_OFF = "off"           # 关闭：保持既有行为，不动冷却
COOLDOWN_MODE_ANY = "any"           # 无差别消除：平台全冷却 → 整平台解冷却（含确凿 0 额度）
COOLDOWN_MODE_BALANCE = "balance"   # 有余额消除：只解「快照确凿有余额」的账号，0 额度的保持冷却
COOLDOWN_MODES = (COOLDOWN_MODE_OFF, COOLDOWN_MODE_ANY, COOLDOWN_MODE_BALANCE)
COOLDOWN_MODE_LABELS = {
    COOLDOWN_MODE_OFF: "关闭",
    COOLDOWN_MODE_ANY: "无差别消除",
    COOLDOWN_MODE_BALANCE: "有余额消除",
}

# 模型 ID 的形状（上游模型名只含字母数字与 . _ : -，如 deepseek-v4.1-flash）
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}$")
_TIMEOUT_MIN, _TIMEOUT_MAX = 10, 600

_lock = threading.Lock()
_cache: dict[str, str] = {}


def _raw(key: str) -> str:
    """读 meta（带进程内缓存）；未设置返回空串。"""
    with _lock:
        if key in _cache:
            return _cache[key]
    value = ""
    try:
        value = db.meta_get(key, "") or ""
    except Exception:
        # 库还没建好（极早期调用）不该让调用方崩：退回空 = 用环境变量兜底
        value = ""
    with _lock:
        _cache[key] = value
    return value


def _store(key: str, value: str) -> None:
    db.meta_set(key, value)
    with _lock:
        _cache[key] = value


def invalidate() -> None:
    """清空缓存（测试与多进程收敛用）。"""
    with _lock:
        _cache.clear()


def _as_bool(raw: str, default: bool) -> bool:
    if raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


# ---------------------------------------------------------------------------
# WorkBuddy 国际版
# ---------------------------------------------------------------------------
def wbintl_daily_model() -> str:
    """每日活跃（签到）用的对话模型。面板未设置时用环境变量默认值。"""
    return _raw(K_DAILY_MODEL) or config.WBINTL_DAILY_MODEL


def wbintl_daily_web() -> bool:
    """每日活跃是否走网页端云 agent 会话（只有跑完才计入官方活跃奖励）。"""
    return _as_bool(_raw(K_DAILY_WEB), config.WBINTL_DAILY_WEB)


def wbintl_web_turn_timeout() -> int:
    """网页会话单轮等待上限（秒）。"""
    raw = _raw(K_WEB_TIMEOUT)
    if raw == "":
        return config.WBINTL_WEB_TURN_TIMEOUT
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return config.WBINTL_WEB_TURN_TIMEOUT
    return val if _TIMEOUT_MIN <= val <= _TIMEOUT_MAX else config.WBINTL_WEB_TURN_TIMEOUT


def wbintl_snapshot() -> dict:
    """当前生效值 + 各项是否被面板显式覆盖过（供设置页展示）。"""
    daily = _raw(K_DAILY_MODEL)
    web = _raw(K_DAILY_WEB)
    timeout = _raw(K_WEB_TIMEOUT)
    return {
        "daily_model": wbintl_daily_model(),
        "daily_web": wbintl_daily_web(),
        "web_turn_timeout": wbintl_web_turn_timeout(),
        # 未覆盖时用环境变量/内置默认：前端据此提示「当前来自环境变量」
        "overridden": {
            "daily_model": daily != "",
            "daily_web": web != "",
            "web_turn_timeout": timeout != "",
        },
        "limits": {"timeout_min": _TIMEOUT_MIN, "timeout_max": _TIMEOUT_MAX,
                   "model_max_len": 64},
    }


# ---------------------------------------------------------------------------
# 冷却消除：某平台账号「全部冷却」时自动解冷却（每平台三选一，默认关闭）
# ---------------------------------------------------------------------------
def cooldown_clear_modes() -> dict[str, str]:
    """各平台的冷却消除模式（``{平台: off|any|balance}``，只含白名单平台）。

    存 JSON 对象字符串（meta 值只能是 str）。**新键未设置 / 解析失败 → 全部
    视为关闭**：升级前的旧勾选存在另一个键里，按「全部重置为关闭」处理，
    不读旧值（见 ``K_COOLDOWN_CLEAR_LEGACY``）。非法模式也回退为关闭，
    避免历史脏值生效。
    """
    raw = _raw(K_COOLDOWN_CLEAR_MODES)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for p, mode in data.items():
        p = str(p).strip()
        if p in _cooldown_clear_choices() and mode in COOLDOWN_MODES:
            out[p] = mode
    return out


def cooldown_clear_mode(platform: str) -> str:
    """该平台当前模式（反代热路径用；读缓存，代价低）；未知平台 = 关闭。

    返回值：``off``（关闭）/ ``any``（无差别消除）/ ``balance``（有余额消除）。
    """
    if not platform:
        return COOLDOWN_MODE_OFF
    return cooldown_clear_modes().get(platform, COOLDOWN_MODE_OFF)


def cooldown_clear_snapshot() -> dict:
    """供设置页展示：各平台当前模式 + 全部可选平台（带标签 + 模式文案）。

    ``modes`` 对**全部**白名单平台都给出显式模式（未配置的补 ``off``），
    前端可直接按下拉渲染，无需再兜底。
    """
    modes = cooldown_clear_modes()
    return {
        "modes": {p: modes.get(p, COOLDOWN_MODE_OFF)
                  for p in _cooldown_clear_choices()},
        "mode_labels": COOLDOWN_MODE_LABELS,
        "choices": [{"id": p, "label": cooldown_clear_label(p)}
                    for p in _cooldown_clear_choices()],
    }


def save_cooldown_clear(modes) -> None:
    """写入各平台模式（``{平台: 模式}``）。

    白名单过滤：未知平台、非法模式一律丢弃；**未出现的平台即为关闭**（前端
    每次提交全量字典）。同时清掉旧勾选键，防止它残留成「看似生效」的死值。
    """
    if modes is None:
        return
    if not isinstance(modes, dict):
        return
    clean: dict[str, str] = {}
    for p, mode in modes.items():
        p = str(p).strip()
        mode = str(mode).strip()
        if p in _cooldown_clear_choices() and mode in COOLDOWN_MODES:
            clean[p] = mode
    _store(K_COOLDOWN_CLEAR_MODES, json.dumps(clean, ensure_ascii=False,
                                               sort_keys=True))
    # 顺手中和旧键（若库里还有）：值形状与新设置不兼容，留着只会误导排障
    if db.meta_get(K_COOLDOWN_CLEAR_LEGACY, ""):
        _store(K_COOLDOWN_CLEAR_LEGACY, "[]")


def validate_wbintl(payload: dict) -> str:
    """校验面板提交；返回错误文案，空串表示通过。

    模型字段**允许留空**：留空即「恢复该字段的默认值」（存空串，读取时回退到
    环境变量/内置默认），与设置页「留空并保存 = 回到默认」的说明一致。
    """
    if not isinstance(payload, dict):
        return "请求体应为 JSON 对象"
    if K_DAILY_MODEL in payload:
        value = str(payload.get(K_DAILY_MODEL) or "").strip()
        if value and not _MODEL_RE.match(value):
            return "每日活跃模型格式不合法：只允许字母数字与 . _ : -，最长 64 字符"
    if K_WEB_TIMEOUT in payload:
        raw = str(payload.get(K_WEB_TIMEOUT) or "").strip()
        if raw:
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return "网页会话等待上限应为整数秒"
            if not (_TIMEOUT_MIN <= val <= _TIMEOUT_MAX):
                return f"网页会话等待上限应在 {_TIMEOUT_MIN}~{_TIMEOUT_MAX} 秒之间"
    return ""


def save_wbintl(payload: dict) -> None:
    """写入面板提交（只写出现过的键；值为空串表示「恢复默认」即清掉该键）。"""
    for key in (K_DAILY_MODEL, K_WEB_TIMEOUT):
        if key in payload:
            _store(key, str(payload.get(key) or "").strip())
    if K_DAILY_WEB in payload:
        _store(K_DAILY_WEB, "1" if payload.get(K_DAILY_WEB) else "0")


def reset_wbintl() -> None:
    """全部恢复默认（清掉 meta 里的覆盖，回到环境变量/内置默认值）。

    只清 WBINTL_* 三项；冷却消除设置是独立功能，由 ``reset_cooldown_clear``
    单独处理（不要在这里连带清掉，否则「恢复默认」会误关用户已开的平台）。
    """
    for key in (K_DAILY_MODEL, K_DAILY_WEB, K_WEB_TIMEOUT):
        _store(key, "")


def reset_cooldown_clear() -> None:
    """关闭全部平台的自动解冷却（三态模式全部回到 off）。"""
    _store(K_COOLDOWN_CLEAR_MODES, "{}")
    if db.meta_get(K_COOLDOWN_CLEAR_LEGACY, ""):
        _store(K_COOLDOWN_CLEAR_LEGACY, "[]")


# ---------------------------------------------------------------------------
# 插件自动更新：两套外部插件系统各自开关（默认开启）
# ---------------------------------------------------------------------------
def plugin_autoupdate(runtime: str) -> bool:
    """该外部插件系统是否自动更新。未设置时默认 **开启**。"""
    key = _PLUGIN_AUTOUPDATE_KEYS.get(str(runtime or ""))
    if not key:
        return False
    return _as_bool(_raw(key), True)


def plugin_autoupdate_snapshot() -> dict:
    """设置页展示：两套系统当前值、哪些被面板显式覆盖、后台检查间隔。"""
    return {
        "autoupdate": {
            runtime: plugin_autoupdate(runtime)
            for runtime in _PLUGIN_AUTOUPDATE_KEYS
        },
        "overridden": {
            runtime: _raw(key) != ""
            for runtime, key in _PLUGIN_AUTOUPDATE_KEYS.items()
        },
        "labels": dict(_PLUGIN_AUTOUPDATE_LABELS),
        "interval_hours": config.PLUGIN_AUTOUPDATE_INTERVAL_HOURS,
    }


def save_plugin_autoupdate(payload: dict) -> str:
    """写入两套自动更新开关；返回错误文案，空串表示通过。

    兼容 ``{"autoupdate": {"magpie": true, ...}}`` 与扁平
    ``{"magpie": true, ...}`` 两种请求体。缺省的运行时保持原值。
    """
    if not isinstance(payload, dict):
        return "请求体应为 JSON 对象"
    data = payload.get("autoupdate")
    if not isinstance(data, dict):
        data = payload
    for runtime in _PLUGIN_AUTOUPDATE_KEYS:
        if runtime in data and not isinstance(data[runtime], bool):
            return f"{_PLUGIN_AUTOUPDATE_LABELS[runtime]}开关应为布尔值"
    for runtime, key in _PLUGIN_AUTOUPDATE_KEYS.items():
        if runtime in data:
            _store(key, "1" if data[runtime] else "0")
    return ""


def reset_plugin_autoupdate() -> None:
    """恢复默认：两套外部插件系统都自动更新。"""
    for key in _PLUGIN_AUTOUPDATE_KEYS.values():
        _store(key, "")
