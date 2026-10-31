"""阿里云无痕验证求解：真浏览器（``captcha_node/solver.js``）产出 verifyParam。

ZCode 的活动套餐领取（``billing/claim``）与 Plan 通道反代都必须携带该参数
（``X-Aliyun-Captcha-Verify-Param``）。该参数只能在真实浏览器里跑阿里云官方
SDK 产出，故本模块以子进程方式调用 Node 求解器：

    node captcha_node/solver.js <scene> <region> <prefix>  →  VERIFY_PARAM=<param>

**求解重**（启动浏览器 10–40s），故用「预解池 + 热路径直取」：

- 后台线程持续把库存补到 ``POOL_MIN``（默认 1），手动/定时签到时取现货（亚毫秒）；
- 池空才同步现解一次；
- 每枚 token 实际 TTL ~2 分钟，按 FIFO + 年龄淘汰。

**未安装/无浏览器时自动降级**：``available()`` 为 False → 签到只「发现」不「领取」，
报告可领计划并提示去页面过码；领取端点仍走前端浏览器过码（``ZcodeClaim``）。
这是刻意的：不因缺少可选依赖而让整个平台功能不可用。

线程模型与服务一致（threading，非 asyncio）；反代热路径只读缓存
（``peek()``，不阻塞），需要现解时由签到线程承担等待。
"""
import collections
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .... import config
from . import billing, constants

SOLVER_DIR = Path(config.BASE_DIR) / "captcha_node"
SOLVER_JS = SOLVER_DIR / "solver.js"

NODE_PATH = os.environ.get("ZCODE_NODE_PATH", "node")
# 单次求解超时（秒）：启动浏览器 + 过码，冷启动可达 30s+，留足余量
try:
    SOLVE_TIMEOUT = int(os.environ.get("ZCODE_CAPTCHA_TIMEOUT", "90"))
except ValueError:
    SOLVE_TIMEOUT = 90
# 单次求解失败重试次数（求解器内部已自旋 3 次，这里再兜一层）
try:
    SOLVE_RETRIES = int(os.environ.get("ZCODE_CAPTCHA_RETRIES", "2"))
except ValueError:
    SOLVE_RETRIES = 2
# 预解池：目标库存 / 上限 / 单枚最大可用时长（秒）
try:
    POOL_MIN = int(os.environ.get("ZCODE_CAPTCHA_POOL_MIN", "1"))
except ValueError:
    POOL_MIN = 1
try:
    POOL_MAX = int(os.environ.get("ZCODE_CAPTCHA_POOL_MAX", "2"))
except ValueError:
    POOL_MAX = 2
try:
    TOKEN_TTL = float(os.environ.get("ZCODE_CAPTCHA_TTL", "95"))
except ValueError:
    TOKEN_TTL = 95.0

_LOCK = threading.Lock()
_pool: "collections.deque[tuple[str, float]]" = collections.deque()  # (param, born_at)
_refilling = False
_last_error = ""
_ever_succeeded = False


class CaptchaError(Exception):
    """验证码求解失败（求解器不可用 / 多次重试无结果）。"""


def solver_present() -> bool:
    """求解器脚本与 Node 运行时是否就绪（不含浏览器探测）。"""
    return SOLVER_JS.is_file() and bool(shutil.which(NODE_PATH))


def browser_present() -> bool:
    """能否定位到 Chrome/Edge/Chromium（与 solver.js 的候选路径一致）。"""
    explicit = os.environ.get("ZCODE_CHROMIUM_PATH")
    if explicit and Path(explicit).is_file():
        return True
    if os.name == "nt":
        bases = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")]
        rels = [(("Google", "Chrome", "Application", "chrome.exe")),
                (("Microsoft", "Edge", "Application", "msedge.exe"))]
        for base in bases:
            if not base:
                continue
            for rel in rels:
                if Path(base).joinpath(*rel).is_file():
                    return True
        return False
    if os.uname().sysname == "Darwin":  # pragma: no cover - 非目标平台
        return any(Path(p).is_file() for p in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))
    return any(Path(p).is_file() for p in (
        "/usr/local/bin/chromium", "/usr/local/bin/google-chrome",
        "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"))


def puppeteer_present() -> bool:
    """``puppeteer-core`` 是否已安装（``captcha_node/node_modules``）。"""
    return (SOLVER_DIR / "node_modules" / "puppeteer-core").is_dir()


def available() -> bool:
    """自动过码是否可用（求解器 + Node + puppeteer-core + 浏览器齐备）。

    任一缺失即视为不可用，签到自动降级为「只发现、页面过码领取」。
    """
    return solver_present() and puppeteer_present() and browser_present()


def status() -> dict:
    """求解器状态（供设置页/接口展示与排障）。"""
    return {
        "available": available(),
        "node": bool(shutil.which(NODE_PATH)),
        "solver": SOLVER_JS.is_file(),
        "puppeteer": puppeteer_present(),
        "browser": browser_present(),
        "node_path": NODE_PATH,
        "pooled": _pool_size(),
        "last_error": _last_error,
        "ever_succeeded": _ever_succeeded,
    }


def solve_param(scene: str, region: str, prefix: str) -> str:
    """通用阿里云无痕验证求解（供 AutoClaw 的 OAuth 风控复用同一求解器）。

    与 ZCode 的区别只在**配置来源**：scene/region/prefix 由调用方传入
    （AutoClaw 从 ``oauth-captcha-config`` 取），其余（真浏览器、子进程、
    重试）完全一致。失败抛 ``CaptchaError``。
    """
    scene = str(scene or "").strip()
    region = str(region or "").strip()
    prefix = str(prefix or "").strip()
    if not scene:
        raise CaptchaError("缺少验证码 scene 参数")
    if not available():
        raise CaptchaError("验证码求解器不可用（需 Node + puppeteer-core + Chrome/Edge）")
    for attempt in range(SOLVE_RETRIES + 1):
        param = _run_solver(scene, region, prefix)
        if param:
            return param
        if attempt < SOLVE_RETRIES:
            print(f"[captcha] 第 {attempt + 1}/{SOLVE_RETRIES + 1} 次求解未果，重试…",
                  flush=True)
    raise CaptchaError("验证码求解失败（多次重试无结果）")


def invalidate() -> None:
    """清空整池（上游拒绝验证码时调用；避免继续复用可疑 token）。"""
    with _LOCK:
        drained = len(_pool)
        _pool.clear()
    if drained:
        print(f"[zcode-captcha] 验证码失效，清空池 {drained} 枚", flush=True)


def _pool_size() -> int:
    with _LOCK:
        return len(_pool)


def _evict_expired_locked(now: float) -> None:
    while _pool and now - _pool[0][1] >= TOKEN_TTL:
        _pool.popleft()


def peek() -> str:
    """非阻塞取一枚未过期 token；无现货返回 ""（反代热路径用，不触发求解）。

    ⚠️ 名为 peek 实为**取出**（消费池存）：只做布尔判断用 ``has_token()``。
    """
    now = time.time()
    with _LOCK:
        _evict_expired_locked(now)
        while _pool:
            param, _born = _pool.popleft()
            return param
    return ""


def has_token() -> bool:
    """池里是否有未过期现货（**只读、不消费**；布尔判断一律用它）。"""
    now = time.time()
    with _LOCK:
        _evict_expired_locked(now)
        return bool(_pool)


def get_param(wait: bool = True) -> str:
    """取一枚 verifyParam：池内优先；池空且 ``wait`` 时现解一次。

    现解成功后会触发一次后台补货（保持下一枚就绪）。求解失败抛 ``CaptchaError``。
    """
    param, _region = get_param_with_region(wait)
    return param


def get_param_with_region(wait: bool = True) -> tuple[str, str]:
    """取一枚 (verifyParam, region)。

    ⚠️ **region 必须与 verifyParam 成对使用**：上游实测缺
    ``X-Aliyun-Captcha-Verify-Region`` 头时，即使 verifyParam 完全有效也会
    3007 ``captcha verify failed``（param 本身能解出 certifyId/sceneId，只是
    校验不过）。故领取/反代都必须带上与求解时相同的 region。
    """
    param = peek()
    if param:
        _kick_refill()
        return param, current_region()
    if not wait:
        return "", current_region()
    if not available():
        raise CaptchaError(_unavailable_reason())
    token = _solve_with_retries()
    if not token:
        raise CaptchaError(_last_error or "验证码求解失败（多次重试无结果）")
    _kick_refill()
    return token, current_region()


def current_region() -> str:
    """当前求解 region（claim/chat 取参数时应与参数成对使用的那个）。

    优先级：3007 换区成功后记忆的 ``_region_override`` > 上游 client/configs >
    内置默认。⚠️ 必须与 verifyParam 成对下发：region 与签发区不一致时上游
    3007（param 本身有效也过不了）。
    """
    if _region_override:
        return _region_override
    try:
        cfg = billing.captcha_config()
    except Exception:
        cfg = dict(constants.CAPTCHA_DEFAULTS)
    return str(cfg.get("region") or constants.CAPTCHA_DEFAULTS["region"])


# 3007 换区记忆（进程内）：TraeSign 2026-10-23 实测 client/configs 下发的
# region 可能与后端实际校验区漂移（配置 cn、校验 sgp），换区成功后记下来，
# 后续求解/取用直接走已验证的区，避免每枚参数都先撞一次 3007。
_region_override = ""
_ALT_REGIONS = {"cn": "sgp", "sgp": "cn"}


def alternate_region(region: str) -> str:
    """给定区的备用校验区（cn↔sgp；未知区兜底 sgp——TraeSign 实测首选区）。"""
    return _ALT_REGIONS.get((region or "").strip().lower(), "sgp")


def solve_for_region(region: str) -> str:
    """按**指定** region 现解一枚（不走池、不读配置 region）。

    3007 换区重试用：求解成功即把该区记忆为当前区并入库，后续
    ``get_param_with_region`` / 反代取用自动跟上来（池在入库前已清空，
    不会残留旧区参数造成 param/region 配对错乱）。
    """
    global _region_override, _last_error, _ever_succeeded
    if not available():
        raise CaptchaError(_unavailable_reason())
    try:
        cfg = billing.captcha_config()
    except Exception:
        cfg = dict(constants.CAPTCHA_DEFAULTS)
    scene = cfg.get("sceneId") or constants.CAPTCHA_DEFAULTS["sceneId"]
    prefix = cfg.get("prefix") or constants.CAPTCHA_DEFAULTS["prefix"]
    param = _run_solver(scene, region, prefix)
    if not param:
        raise CaptchaError(_last_error or f"验证码求解失败（region={region}）")
    _ever_succeeded = True
    _last_error = ""
    with _LOCK:
        _pool.clear()
        _region_override = region
    _put(param)
    return param


def _unavailable_reason() -> str:
    if not solver_present():
        return "未找到求解器或 Node（captcha_node/solver.js / ZCODE_NODE_PATH）"
    if not puppeteer_present():
        return "puppeteer-core 未安装（在 captcha_node 下执行 npm install）"
    if not browser_present():
        return "未找到 Chrome/Edge/Chromium（可设 ZCODE_CHROMIUM_PATH）"
    return "验证码求解不可用"


def _run_solver(scene: str, region: str, prefix: str) -> str | None:
    """以子进程调用 Node 求解一次；成功返回 verifyParam，失败返回 None。

    求解出口与 billing 一致（直连）：剥离代理环境变量，避免过码出口与
    领取出口不一致触发风控。
    """
    env = {**os.environ, "CAPTCHA_DEBUG": os.environ.get("CAPTCHA_DEBUG", "")}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    try:
        proc = subprocess.run(
            [NODE_PATH, str(SOLVER_JS), scene, region, prefix],
            cwd=str(SOLVER_DIR), env=env, capture_output=True,
            timeout=SOLVE_TIMEOUT, text=True, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        return None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("VERIFY_PARAM="):
            value = line[len("VERIFY_PARAM="):].strip()
            return value or None
    return None


def _solve_with_retries() -> str | None:
    """读配置 + 多次重试求解（成功缓存到池）。

    region 取 ``current_region()``（含 3007 换区后的覆盖记忆）：池内参数出池
    时与 ``current_region()`` 成对下发，两处必须同源，否则配对错乱必 3007。
    """
    global _last_error, _ever_succeeded
    try:
        cfg = billing.captcha_config()
    except Exception:
        cfg = dict(constants.CAPTCHA_DEFAULTS)
    scene = cfg.get("sceneId") or constants.CAPTCHA_DEFAULTS["sceneId"]
    region = current_region()
    prefix = cfg.get("prefix") or constants.CAPTCHA_DEFAULTS["prefix"]
    for attempt in range(SOLVE_RETRIES + 1):
        param = _run_solver(scene, region, prefix)
        if param:
            _ever_succeeded = True
            _last_error = ""
            _put(param)
            return param
        if attempt < SOLVE_RETRIES:
            print(f"[zcode-captcha] 第 {attempt + 1}/{SOLVE_RETRIES + 1} 次求解未果，重试…",
                  flush=True)
    _last_error = "验证码求解失败（多次重试无结果）"
    print(f"[zcode-captcha] {_last_error}", flush=True)
    return None


def _put(param: str) -> None:
    now = time.time()
    with _LOCK:
        _evict_expired_locked(now)
        if len(_pool) < POOL_MAX:
            _pool.append((param, now))


def put_external(param: str) -> None:
    """存入一枚**外部产出**的 verifyParam（前端浏览器过码的结果）。

    与内部求解共用同一池：反代 Plan 通道取用时不必关心它从哪来。
    """
    value = (param or "").strip()
    if value:
        _put(value)


def _kick_refill() -> None:
    """后台补货到 POOL_MIN（fire-and-forget，单飞）。"""
    global _refilling
    if POOL_MIN <= 0 or not available():
        return
    with _LOCK:
        if _refilling or len(_pool) >= POOL_MIN:
            return
        _refilling = True

    def _worker():
        global _refilling
        try:
            while _pool_size() < POOL_MIN:
                if not _solve_with_retries():
                    break
        finally:
            with _LOCK:
                _refilling = False

    threading.Thread(target=_worker, daemon=True, name="zcode-captcha-refill").start()


def prefetch() -> None:
    """外部（如签到开始前）主动预热一枚。"""
    _kick_refill()
