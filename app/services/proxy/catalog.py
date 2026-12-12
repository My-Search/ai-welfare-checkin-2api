"""反代模型目录：平台识别、模型名前缀解析与 /v1/models 列表。

命名约定：``<platform>/<model>``，例如 ``workbuddy/glm-5.2``、``trae/DeepSeek-V4-Pro``。
- ``codebuddy/*`` / ``cbcn/*`` 视为 workbuddy 别名。
- 不带前缀时使用 ``config.PROXY_DEFAULT_PLATFORM``。

WorkBuddy / Trae 支持**动态拉取账号真实可用模型**，失败时回退静态表：

- **WorkBuddy（国内版）**：``GET copilot.tencent.com/v2/enterprises/personal/models``
  （Bearer 鉴权 + IDE 头），参考 CodeRelay-tools CLIProxyAPI。
- **WorkBuddy（国际版）**：``GET www.workbuddy.ai/v2/enterprises/personal/models``
  （同一路径，模型挂在 ``data.agents[].models`` 下）。
- **Trae**：``POST trae-api-cn.mchost.guru/api/ide/v1/get_detail_param``，
  参考 trae2api internal/server/handler.go。

缓存策略（对齐 trae2api）：成功 1h、失败负缓存 5min、兜底静态表。
"""
import threading
import time

from ... import config, platforms as platform_registry

MODEL_CREATED = 1753600000

# /v1/models 暴露的默认上下文窗口（token）。WorkBuddy 优先透传上游
# maxInputTokens；Trae SOLO 无可解析来源、且上游未给窗口时按配置值开放。
DEFAULT_CONTEXT_LENGTH = 1_000_000

# 动态模型缓存 TTL（对齐 trae2api：成功 1h / 失败 5min 负缓存）
DYNAMIC_TTL = 3600
FAIL_COOLDOWN = 300

# 兼容别名：平台清单/别名的唯一来源是平台注册表。
# 平台 key 常量一律用字符串（新平台零改动接入，注册表校验兜底拼写）。
ALL_PLATFORMS = None          # 用 platforms.keys() / catalog.user_platforms()
PLATFORM_ALIASES = None       # 用 platforms.resolve_alias()
PLATFORM_LABELS = None        # 用 catalog.platform_label()


def _all_platform_keys() -> tuple[str, ...]:
    return tuple(platform_registry.keys())


def _context_fallback(platform: str) -> int:
    """spec 数据兜底（autoclaw 1M）或环境变量兜底（其余平台），0 = 未提供。"""
    p = platform_registry.get(platform)
    if p is None:
        return 0
    if p.spec.context_fallback:
        return int(p.spec.context_fallback)
    env = p.spec.context_fallback_env
    if env and hasattr(config, env):
        try:
            return int(getattr(config, env) or 0)
        except (TypeError, ValueError):
            return 0
    return 0


_cache_lock = threading.Lock()
# (user_id, platform) -> {"models": [...], "fetched": ts}
_dynamic: dict[tuple[str, str], dict] = {}
# (user_id, platform) -> {"at": ts, "error": str}  最近一次拉取失败（负缓存 + 展示原因）
_last_fail: dict[tuple[str, str], dict] = {}


def _static_models(platform: str, user_id: str = "") -> list[dict]:
    """静态兜底模型表；自定义提供商读 provider 记录上手填的 ``staticModels``。"""
    if platform.startswith("custom:") and user_id:
        from ..providers import get_provider
        provider = get_provider(user_id, platform.split(":", 1)[1])
        if provider:
            return [{"id": m, "name": ""} for m in provider.get("static_models") or []]
        return []
    p = platform_registry.get(platform)
    if p is None:
        return []
    return [{"id": m, "name": ""} for m in p.spec.static_models]


def platform_label(user_id: str, platform: str) -> str:
    """平台显示名：固定平台查表；自定义提供商用 provider 名称，缺失回退原串。"""
    if platform.startswith("custom:") and user_id:
        from ..providers import get_provider
        provider = get_provider(user_id, platform.split(":", 1)[1])
        if provider:
            return str(provider.get("name") or platform)
    return platform_registry.get(platform).label \
        if platform_registry.get(platform) else platform


def user_platforms(user_id: str) -> tuple[str, ...]:
    """该用户可见的全部平台：固定平台 + 其自定义提供商平台（custom:<id>）。

    顺序按账号管理页拖拽保存的平台优先级（越靠上越优先）；未显式排序的平台
    保持注册表自然顺序排在后面。
    """
    fixed = _all_platform_keys()
    if not user_id:
        return fixed
    from .. import platform_order
    from ..providers import list_providers
    platforms = fixed + tuple(f"custom:{p['id']}" for p in list_providers(user_id))
    return tuple(platform_order.ordered(user_id, platforms))


def _model_prefix(user_id: str, platform: str) -> str:
    """模型对外 ID 的平台前缀：固定平台用平台串；自定义提供商用**路由前缀**（slug）。

    客户端-facing 的模型名（/v1/models、目录快照）形如 ``<slug>/<model>``；
    成员/直连请求按 slug 解析回 ``custom:<id>``（见 resolve_model）。
    """
    if platform.startswith("custom:") and user_id:
        from ..providers import get_provider
        provider = get_provider(user_id, platform.split(":", 1)[1])
        if provider:
            return str(provider["slug"] or platform)
    return platform


def model_prefix(user_id: str, platform: str) -> str:
    """``_model_prefix`` 的公开入口（规则同步匹配自定义提供商前缀用）。"""
    return _model_prefix(user_id, platform)


def resolve_model(model: str, user_id: str = "") -> tuple[str, str]:
    """解析客户端传入的模型名 → (platform, model_id)。

    - 带平台前缀：``workbuddy/x``、``trae/x``、``cbcn/x`` 等。
    - 前缀不在别名表时，尝试解析为该用户的自定义提供商：路由前缀（slug，
      如 ``myrelay/x``）或内部平台串（``custom:<id>/x``，管理页遗留引用）。
    - 不带前缀：使用默认平台。
    - 空模型名返回空串，由调用方拒绝——**不做默认模型兜底**。
    """
    raw = (model or "").strip()
    default_p = platform_registry.resolve_alias(config.PROXY_DEFAULT_PLATFORM) \
        if config.PROXY_DEFAULT_PLATFORM else None
    platform = default_p.key if default_p else "workbuddy"
    if "/" in raw:
        prefix, _, rest = raw.partition("/")
        prefix = prefix.strip().lower()
        mapped = platform_registry.resolve_alias(prefix)
        if mapped:
            platform, raw = mapped.key, rest.strip()
        elif user_id:
            from ..providers import get_provider, owns_platform, resolve_slug
            if owns_platform(user_id, prefix):
                platform, raw = prefix, rest.strip()
            else:
                provider = resolve_slug(user_id, prefix) \
                    or get_provider(user_id, prefix.split(":", 1)[-1])
                if provider:
                    platform, raw = f"custom:{provider['id']}", rest.strip()
    return platform, raw


def _cache_key(user_id: str, platform: str) -> tuple[str, str]:
    return (user_id, platform)


def _cache_valid(key: tuple[str, str], now: float) -> bool:
    cached = _dynamic.get(key)
    return bool(cached and cached.get("fetched") and now - cached["fetched"] < DYNAMIC_TTL)


def _in_fail_cooldown(key: tuple[str, str], now: float) -> bool:
    last = _last_fail.get(key)
    return bool(last and now - last["at"] < FAIL_COOLDOWN)


def _fetch_from_account(platform: str, account: dict, client) -> list[dict]:
    """按平台拉取模型清单，返回 ``[{"id","name",...}, ...]``。

    方式由 ``spec.models_fetch`` 声明：``client``=客户端方法；``sync:<点路径>``
    同步函数（签名 ``(account, token)``，Trae/Qoder/ZCode 用——全程同步 HTTP，
    不为它临时建事件循环，避免全局异步客户端被两个事件循环共用的连接池/锁
    归属混乱，表现为偶发 502 "Event loop is closed" 或挂起）。
    """
    p = platform_registry.get(platform)
    mode = p.spec.models_fetch if p else "client"
    if mode.startswith("sync:"):
        fn = p.resolve(mode[len("sync:"):])
        token = client.primary_token()
        account["_cred"] = client.cred
        return fn(account, token)
    return client.fetch_models()


def _post_process_models(platform: str, models: list[dict]) -> list[dict]:
    """按平台对动态清单做后处理（钩子来自 spec.post_process_models）。

    当前仅国际版注册（清洗档位别名 + 静态表合并），见
    app/platforms/workbuddy_intl/models.py。
    """
    p = platform_registry.get(platform)
    hook = p.post_process_models if p else None
    return hook(models) if hook else models


def _fetch_dynamic(platform: str, user_id: str) -> tuple[list[dict], str]:
    """从**该用户**的池中依次尝试健康账号拉取动态模型。

    返回 ``(models, error)``：成功时 error 为空；全部失败时返回
    ``([], 原因)``，原因用于在管理页展示（区分「未拉取」与「拉取失败」）。

    OpenCode Zen 特判：无账号平台，不选号，直调 zen_chat.fetch_models()
    （同步 HTTP，放线程池的约定由调用方 catalog.dynamic_models 的调用链保证）。
    """
    p = platform_registry.get(platform)
    if p is not None and p.spec.models_fetch.startswith("keyless:"):
        # 无账号平台（OpenCode Zen）：不选号，直调清单函数
        fn = p.resolve(p.spec.models_fetch[len("keyless:"):])
        try:
            models = fn()
            return (models, "") if models else ([], "上游未返回免费模型")
        except Exception as e:
            return [], f"{type(e).__name__}: {str(e)[:160]}"

    from . import pool       # 延迟导入，避免与 pool 的循环依赖
    from ..checkin_service import make_client

    tried: set[str] = set()
    last_error = ""
    for _ in range(3):
        # 模型列表接口不吃额度、也不是一次模型调用：账号即使因其它模型真实失败
        # 在冷却也能返回真实清单，故 ignore_cooldown=True（登录失效 disabled /
        # 账号级风控仍会被排除）。
        account = pool.pick(platform, user_id=user_id, exclude=tried,
                            ignore_cooldown=True)
        if not account:
            break
        tried.add(account["id"])
        try:
            client = make_client(account)
            if not client.ensure_token():
                last_error = "账号登录已失效"
                continue
            models = _fetch_from_account(platform, account, client)
            if models:
                return models, ""
            last_error = "上游返回空列表"
        except Exception as e:
            last_error = f"{type(e).__name__}: {str(e)[:160]}"
            continue
    if not last_error:
        # 没有候选账号（未启用/都在冷却）
        last_error = "没有可用的账号参与反代"
    return [], last_error


def dynamic_models(user_id: str, platform: str, force: bool = False) -> list[dict]:
    """取该用户该平台的动态模型表（带缓存 + 失败负缓存）。

    返回 ``[{"id","name"}, ...]``；不可用时返回空列表（由调用方回退静态表）。
    """
    key = _cache_key(user_id, platform)
    if platform_registry.get(platform) is None and not platform.startswith("custom:"):
        return []
    now = time.time()
    with _cache_lock:
        if not force and _cache_valid(key, now):
            return list(_dynamic[key]["models"])
        if not force and _in_fail_cooldown(key, now):
            return []

    models, error = _fetch_dynamic(platform, user_id)
    if models:
        models = _post_process_models(platform, models)

    with _cache_lock:
        if models:
            _dynamic[key] = {"models": models, "fetched": time.time()}
            _last_fail.pop(key, None)
        else:
            _last_fail[key] = {"at": time.time(), "error": error}
        return list(models)


def model_entries(user_id: str, platform: str) -> dict:
    """供管理页展示：``{source, models, fetched_at, error}``。

    ``source`` 四态：
    - ``dynamic`` 动态拉取成功
    - ``static``  有失败记录（回退静态表，error 说明原因）
    - ``none``    尚未拉取（无缓存、无失败记录）
    - ``builtin`` 该平台未接入动态清单，恒用内置表
    """
    key = _cache_key(user_id, platform)
    if platform_registry.get(platform) is None and not platform.startswith("custom:"):
        return {"source": "builtin", "models": _static_models(platform, user_id),
                "fetched_at": None, "error": ""}
    with _cache_lock:
        cached = _dynamic.get(key)
        if cached and cached.get("models"):
            return {"source": "dynamic", "models": list(cached["models"]),
                    "fetched_at": cached.get("fetched"), "error": ""}
        failed = _last_fail.get(key)
    if failed:
        return {"source": "static", "models": _static_models(platform, user_id),
                "fetched_at": None, "error": failed.get("error", "")}
    return {"source": "none", "models": _static_models(platform, user_id),
            "fetched_at": None, "error": ""}


def _context_length_for(platform: str, model: dict) -> int:
    """取模型上下文窗口（token）。

    优先级：模型自带窗口字段 → 平台窗口钩子（trae 的 MAX/dev 选择，见
    ``app/platforms/trae/proxy_solo.context_window``）→ spec 兜底（autoclaw
    固定 1M，或 ``context_fallback_env`` 指向的 config 值）→ 全局默认。
    模型自带字段的键名按平台历史口径逐一探测（maxInputTokens /
    context_window / context_length）。
    """
    for key in ("max_input_tokens", "maxInputTokens", "context_window",
                "context_length"):
        val = model.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    p = platform_registry.get(platform)
    if p is None:
        return DEFAULT_CONTEXT_LENGTH
    hook = p.context_hook
    if hook is not None:
        try:
            val = hook(model)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)
        except Exception:
            pass
    fallback = _context_fallback(platform)
    if fallback > 0:
        return fallback
    return DEFAULT_CONTEXT_LENGTH


def cached_model_meta(user_id: str, platform: str, model_id: str) -> dict:
    """读取缓存里的模型元信息（**不打网络**，冷缓存返回 {}）。

    供请求路径使用：``prepare_body`` 需要模型的 ``prompt_max_tokens`` /
    窗口信息来拼 MAX 模式参数。动态拉取是同步阻塞的，绝不能在事件循环里
    为它触发网络请求，故这里只读缓存。
    """
    key = _cache_key(user_id, platform)
    with _cache_lock:
        cached = _dynamic.get(key)
        if not cached:
            return {}
        for m in cached.get("models") or []:
            if str(m.get("id")) == model_id:
                return dict(m)
    return {}


def _rate_of(model: dict) -> float | None:
    """取模型消耗倍率；无该字段返回 None。

    三个可签到平台的倍率来源不同，由各自解析层统一成 ``rate`` 键：
    Trae ``display_contact_config.consumption_rate.data.rate``、
    WorkBuddy ``credits`` 串（形如 "x0.79 credits"）、Qoder ``price_factor``。
    静态兜底表没有倍率（上游未下发），返回 None，由前端只显示模型名。
    """
    val = model.get("rate")
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    return None


def _fetch_dynamic_many(user_id: str, platforms, force: bool = False) -> dict:
    """按平台**并发**拉取动态模型，返回 ``{platform: models}``。

    动态拉取是同步阻塞 HTTP（每平台最多 3 账号 × 20s 超时），平台一多，
    串行预热的耗时按平台数线性放大——客户端 ``/v1/models`` 冷缓存与管理页
    「刷新模型」都要走这一步，正是「获取上游模型很慢」的来源。这里按平台
    粒度并行：每平台一条线程，线程内仍是原来的「串行选号重试 + 缓存/失败
    记录」语义（``dynamic_models`` 自带锁，线程安全）；整体耗时从
    O(平台数 × 单平台最慢) 压到 ≈ 单平台最慢耗时。单平台异常按空列表处理
    （与 ``dynamic_models`` 失败路径同口径），不拖垮其余平台。
    """
    def _one(pf: str) -> list[dict]:
        try:
            return dynamic_models(user_id, pf, force=force)
        except Exception:
            return []

    if len(platforms) <= 1:
        return {pf: _one(pf) for pf in platforms}
    from concurrent.futures import ThreadPoolExecutor
    workers = min(8, len(platforms))
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="dyn-models") as executor:
        return dict(zip(platforms, executor.map(_one, platforms)))


def openai_model_list(user_id: str, platform: str | None = None) -> list[dict]:
    """构造 OpenAI ``/v1/models`` 的 data 数组（带 platform 前缀）。

    每个模型带 ``context_length``，让下游客户端（Trae/Cline 等）按窗口控制
    上下文长度——默认即渠道模型最大上下文。
    """
    platforms = [platform] if platform else list(user_platforms(user_id))
    dynamic = _fetch_dynamic_many(user_id, platforms)
    out = []
    for pf in platforms:
        model_dicts = dynamic.get(pf) or _static_models(pf, user_id)
        prefix = _model_prefix(user_id, pf)
        for m in model_dicts:
            entry = {
                "id": f"{prefix}/{m['id']}",
                "object": "model",
                "created": MODEL_CREATED,
                "owned_by": platform_label(user_id, pf),
                "context_length": _context_length_for(pf, m),
            }
            rate = _rate_of(m)
            if rate is not None:
                entry["rate"] = rate
            out.append(entry)
    return out


def catalog_snapshot(user_id: str) -> list[dict]:
    """分平台模型目录快照（管理页「可用模型」块）。"""
    out = []
    for pf in user_platforms(user_id):
        info = model_entries(user_id, pf)
        models = []
        prefix = _model_prefix(user_id, pf)
        for m in info["models"]:
            item = {"id": f"{prefix}/{m['id']}", "name": m.get("name") or ""}
            rate = _rate_of(m)
            if rate is not None:
                item["rate"] = rate
            models.append(item)
        out.append({
            "platform": pf,
            "label": platform_label(user_id, pf),
            "source": info["source"],
            "fetched_at": info["fetched_at"],
            "error": info["error"],
            "models": models,
        })
    return out


def refresh_platforms(user_id: str, platforms) -> dict:
    """强制刷新指定平台的动态模型（规则同步用；平台间并发拉取）。"""
    platforms = list(platforms)
    if not platforms:
        return {}
    dynamic = _fetch_dynamic_many(user_id, platforms, force=True)
    return {pf: len(dynamic.get(pf) or []) or len(_static_models(pf, user_id))
            for pf in platforms}


def refresh_all(user_id: str) -> dict:
    """强制刷新该用户各平台的动态模型（管理页「刷新模型」）。

    平台间并发拉取（见 ``_fetch_dynamic_many``）；拉取失败时回退静态表，
    避免前端显示成「0 个模型」。
    """
    platforms = list(user_platforms(user_id))
    dynamic = _fetch_dynamic_many(user_id, platforms, force=True)
    return {pf: len(dynamic.get(pf) or []) or len(_static_models(pf, user_id))
            for pf in platforms}
