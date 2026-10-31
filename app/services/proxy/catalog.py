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

from ... import config
from . import trae_solo

WORKBUDDY = "workbuddy"
WORKBUDDY_INTL = "workbuddy-intl"   # WorkBuddy 国际版（www.workbuddy.ai）
TRAE = "trae"
QODER = "qoder"
ZCODE = "zcode"        # ZCode（zcode.z.ai）：Anthropic Messages 上游 + 验证码通道
RACCOON = "raccoon"       # 商汤小浣熊（xiaohuanxiong.com）：OpenAI 兼容
AUTOCLAW = "autoclaw"     # AutoClaw 国内版（智谱 autoglm）
AUTOCLAW_INTL = "autoclaw-intl"  # AutoClaw 国际版（autoglm.ai）
ZEN = "opencode-zen"   # 无账号平台：免费层按客户端指纹校验，不走账号池（见 pool.VIRTUAL_ACCOUNTS）

PLATFORM_ALIASES = {
    "workbuddy": WORKBUDDY,
    "codebuddy": WORKBUDDY,
    "codebuddy-cn": WORKBUDDY,
    "cbcn": WORKBUDDY,
    "workbuddy-intl": WORKBUDDY_INTL,
    "workbuddy-ai": WORKBUDDY_INTL,
    "codebuddy-ai": WORKBUDDY_INTL,
    "wbintl": WORKBUDDY_INTL,
    "wbi": WORKBUDDY_INTL,
    "trae": TRAE,
    "trae-work": TRAE,
    "qoder": QODER,
    "qoder-cn": QODER,
    "qd": QODER,
    "zcode": ZCODE,
    "z-code": ZCODE,
    "zai": ZCODE,
    "bigmodel": ZCODE,
    "glm": ZCODE,
    "raccoon": RACCOON,
    "xiaohuanxiong": RACCOON,
    "xhx": RACCOON,
    "autoclaw": AUTOCLAW,
    "autoglm": AUTOCLAW,
    "autoclaw-intl": AUTOCLAW_INTL,
    "autoglm-intl": AUTOCLAW_INTL,
    "opencode-zen": ZEN,
    "zen": ZEN,
    "opencode": ZEN,
}

PLATFORM_LABELS = {WORKBUDDY: "WorkBuddy", WORKBUDDY_INTL: "WorkBuddy 国际版",
                   TRAE: "Trae", QODER: "Qoder",
                   ZCODE: "ZCode",
                   RACCOON: "商汤小浣熊", AUTOCLAW: "AutoClaw 国内版",
                   AUTOCLAW_INTL: "AutoClaw 国际版", ZEN: "OpenCode Zen"}

# 全部固定平台（/v1/models、目录快照、管理页遍历的基础来源；
# 用户的自定义提供商平台（custom:<id>）按需追加，见 user_platforms()）
ALL_PLATFORMS = (WORKBUDDY, WORKBUDDY_INTL, TRAE, QODER, ZCODE,
                 RACCOON, AUTOCLAW, AUTOCLAW_INTL, ZEN)

# WorkBuddy（CodeBuddy 国内版）静态兜底表。
# 来源：9router open-sse/providers/registry/codebuddy-cn.js
# 注意：kimi-k3-1 是客户端思考变体后缀，上游只认 kimi-k3（与动态拉取一致）。
WORKBUDDY_MODELS = [
    "glm-5.2", "glm-5.1", "glm-5v-turbo", "minimax-m3",
    "kimi-k2.7", "kimi-k2.6", "kimi-k3", "hy3", "hy4-preview",
    "glm-5.3", "glm-5.3-flash", "deepseek-v4-pro", "deepseek-v4.1-flash",
]

# WorkBuddy 国际版静态兜底表。
# 来源：wb-proxy 的 intl 目录（workbuddy.ai 桌面端模型快照的 UI 顺序子集）。
# 注意与国际版的区域独占：gpt-* / gemini-* / grok-* 只在国际版可用，
# deepseek-v4-pro / minimax-* 等只在（国内版）可用——两边用各自平台前缀区分。
WORKBUDDY_INTL_MODELS = [
    "deepseek-v4.1-flash", "hy4-preview-f", "hy3",
    "gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-5.5", "gpt-5.4", "gpt-5.3-codex", "grok-4.7", "gemini-3.5-flash",
    "glm-5.3-flash", "glm-5.3", "glm-5.2",
    "kimi-k3", "kimi-k2.8-preview", "kimi-k2.6",
]

# 国际版动态清单的清洗规则（参考实现 curate_remote_catalog 的同名集合）。
# 上游窄端点（CLI 面向）会把桌面端的**档位别名**当模型下发（Auto/Fast/Balanced/
# Primary/Deep），它们不是可长期依赖的模型身份，与补全通道、专线变体一并剔除。
_INTL_ALIAS_MODELS = frozenset({
    "default-model", "fast-model", "balanced-model", "primary-model",
    "deep-model", "auto",
})
_INTL_NON_CHAT_PREFIXES = ("codewise-", "completion-")
_INTL_NON_CHAT_SUFFIXES = ("-image-alpha", "-image-alpha-edit", "-taco-completion")
_INTL_VARIANT_SUFFIXES = ("-sg", "-x")

# Trae SOLO 静态模型表（动态拉取失败时的兜底）。
# 来源：trae2api internal/server/handler.go staticModels
TRAE_MODELS = [
    "DeepSeek-V4-Flash-Official", "Doubao-Seed-2.1-Pro", "seed-code-pro-0430",
    "Doubao-Seed-2.1-Turbo", "Doubao-Seed-2.0-Code", "glm-5.2", "glm-5-turbo",
    "glm-5", "DeepSeek-V4-Pro", "DeepSeek-V4-Flash", "kimi-k3",
    "kimi-k2.7-code", "kimi-k2.6", "minimax-m3", "qwen-3.7-plus",
]

# Qoder 静态兜底表（动态拉取 /model/list 失败时回退）。
# ⚠️ 只放**国内站真实可用**的 key：本项目只接 CN（qoder.com.cn），而上游的
# ``ultimate`` / ``performance`` / ``efficient`` 是**国际站独占档位**，在 CN
# 请求会被 ``invalid_model_error: Unsupported model`` 直接拒（2026-10-20 实测），
# 放进兜底表只会让「静态表可用」变成假象。
# 表内容对齐 2026-10-20 实拉 ``GET /algo/api/v2/model/list`` 的 assistant 类目
# （14 条，见 qoder2api README「模型总表」）；上游上新由动态拉取自动带出，
# 静态表只负责冷启动/拉取失败时的可用性。
QODER_MODELS = [
    "auto", "qmodel_38max", "qfmodel", "qmodel_latest", "qmodel", "q37fmodel",
    "dmodel", "dfmodel", "gmodel", "gfmodel", "gm51model", "kmodel_latest",
    "kmodel", "mmodel",
]

# OpenCode Zen 静态兜底表（动态拉取失败时的回退）。来源：2026-09 实测
# GET https://opencode.ai/zen/v1/models 的 ``*-free`` 子集（全表 76 个模型，
# 免费层只放行这 9 个）。模型名透传，上游上新不改表也能直接调用。
ZEN_MODELS = [
    "mimo-v2.6-flash-free", "mimo-v2.5-free", "deepseek-v4-flash-free",
    "jev-1.13-free", "ling-3.0-flash-fin-free", "nemotron-3-ultra-free",
    "nemotron-3.5-lightning-free", "muse-spark-1.2-contributor-free",
    "muse-spark-1.3-contributor-free",
]

# ZCode 静态兜底表（账号额度快照拉不到时的回退）。
# 上游模型名大小写敏感，取自 clients/zcode/constants.py 单一真相源。
from ...clients.zcode import constants as _zcode_constants  # noqa: E402

ZCODE_MODELS = list(_zcode_constants.ZCODE_MODELS)

# 商汤小浣熊：静态兜底（参考实现 FALLBACK_MODELS 的 5 条）。
RACCOON_MODELS = [
    "raccoon-8c4485", "raccoon-19b265", "raccoon-405a1c",
    "raccoon-chat-ml-5-5", "sn-sensenova-6-8-flash-lite",
]

# AutoClaw：官方客户端模型选择器当前提供 GLM-5.3 与 GLM-5.3-Flash；另保留
# 服务端自动选型的 auto（GLM-5.3 免费额度用完时仍可用，参考运行时也暴露它）。
# 路由前缀（zaicoding_ / zai_）由代理层解析，对外只暴露裸模型名。
AUTOCLAW_MODELS = ["auto", "glm-5.3", "glm-5.3-flash"]

_STATIC_TABLES = {WORKBUDDY: WORKBUDDY_MODELS, WORKBUDDY_INTL: WORKBUDDY_INTL_MODELS,
                  TRAE: TRAE_MODELS,
                  QODER: QODER_MODELS, ZCODE: ZCODE_MODELS, ZEN: ZEN_MODELS,
                  RACCOON: RACCOON_MODELS,
                  AUTOCLAW: AUTOCLAW_MODELS,
                  AUTOCLAW_INTL: AUTOCLAW_MODELS}

MODEL_CREATED = 1753600000

# /v1/models 暴露的默认上下文窗口（token）。WorkBuddy 优先透传上游
# maxInputTokens；Trae SOLO 无可解析来源、且上游未给窗口时按配置值（默认 128K）
# 开放。超过上游实际能力（～168K）会导致请求被上游拒绝，故不可盲目设大。
DEFAULT_CONTEXT_LENGTH = 1_000_000

# 动态模型缓存 TTL（对齐 trae2api：成功 1h / 失败 5min 负缓存）
DYNAMIC_TTL = 3600
FAIL_COOLDOWN = 300

# 实际接入动态拉取的固定平台。
# OpenCode Zen 无需账号：`_fetch_dynamic` 对它特判直调 zen_chat.fetch_models()
# （GET /zen/v1/models 只需 UA），不走 pool.pick 选号。
# Qoder 走账号池（cosy 签名 GET /model/list）。
# 自定义提供商（custom:<id>）不在本表：dynamic_models() 对 custom: 前缀放行，
# 走通用账号池路径（make_client → fetch_models = GET {base}/models）。
DYNAMIC_PLATFORMS = (WORKBUDDY, WORKBUDDY_INTL, TRAE, QODER, ZCODE,
                     RACCOON, AUTOCLAW, AUTOCLAW_INTL, ZEN)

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
    table = _STATIC_TABLES.get(platform)
    if table is None:
        return []
    return [{"id": m, "name": ""} for m in table]


def platform_label(user_id: str, platform: str) -> str:
    """平台显示名：固定平台查表；自定义提供商用 provider 名称，缺失回退原串。"""
    if platform.startswith("custom:") and user_id:
        from ..providers import get_provider
        provider = get_provider(user_id, platform.split(":", 1)[1])
        if provider:
            return str(provider.get("name") or platform)
    return PLATFORM_LABELS.get(platform, platform)


def user_platforms(user_id: str) -> tuple[str, ...]:
    """该用户可见的全部平台：固定平台 + 其自定义提供商平台（custom:<id>）。"""
    if not user_id:
        return ALL_PLATFORMS
    from ..providers import list_providers
    return ALL_PLATFORMS + tuple(f"custom:{p['id']}" for p in list_providers(user_id))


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


def resolve_model(model: str, user_id: str = "") -> tuple[str, str]:
    """解析客户端传入的模型名 → (platform, model_id)。

    - 带平台前缀：``workbuddy/x``、``trae/x``、``cbcn/x`` 等。
    - 前缀不在别名表时，尝试解析为该用户的自定义提供商：路由前缀（slug，
      如 ``myrelay/x``）或内部平台串（``custom:<id>/x``，管理页遗留引用）。
    - 不带前缀：使用默认平台。
    - 空模型名返回空串，由调用方拒绝——**不做默认模型兜底**。
    """
    raw = (model or "").strip()
    platform = config.PROXY_DEFAULT_PLATFORM or WORKBUDDY
    if "/" in raw:
        prefix, _, rest = raw.partition("/")
        prefix = prefix.strip().lower()
        mapped = PLATFORM_ALIASES.get(prefix)
        if mapped:
            platform, raw = mapped, rest.strip()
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
    """按平台调用对应上游接口，返回 ``[{"id","name",...}, ...]``。

    全程同步：Trae 走 ``fetch_models_sync``（同步 HTTP 客户端），不再为它临时
    新建事件循环 —— 那种做法会让全局异步客户端被两个事件循环共用（连接池/
    锁归属混乱），表现为反代请求偶发 502 "Event loop is closed" 或挂起。

    调用方已用 ``DYNAMIC_PLATFORMS`` 过滤，这里只会收到 Trae / WorkBuddy /
    Qoder。
    """
    if platform == TRAE:
        from . import trae_solo as _ts
        token = client.cred.get("accessToken", "")
        account["_cred"] = client.cred
        return _ts.fetch_models_sync(account, token)
    if platform == QODER:
        from . import qoder_chat as _qc
        token = client.cred.get("deviceToken", "")
        account["_cred"] = client.cred
        return _qc.fetch_models_sync(account, token)
    if platform == ZCODE:
        from . import zcode_chat as _zc
        token = client.primary_token()
        account["_cred"] = client.cred
        return _zc.fetch_models_sync(account, token)
    return client.fetch_models()


def _curate_intl_models(models: list[dict]) -> list[dict]:
    """清洗国际版动态清单：剔档位别名、补全通道与区域变体。"""
    out = []
    for m in models:
        mid = str((m or {}).get("id") or "").strip()
        if not mid or mid.lower() in _INTL_ALIAS_MODELS:
            continue
        low = mid.lower()
        if low.startswith(_INTL_NON_CHAT_PREFIXES):
            continue
        if low.endswith(_INTL_NON_CHAT_SUFFIXES) or low.endswith(_INTL_VARIANT_SUFFIXES):
            continue
        out.append(m)
    return out


def _merge_intl_static(live: list[dict]) -> list[dict]:
    """静态表打底 + live 元数据覆盖 + 追加 live 独有模型。

    上游窄端点（CLI 面向）**会漏模型**：实测 18 条里没有 deepseek-v4.1-flash /
    gpt-6-astra / grok-4.7 / kimi-k2.8-preview，而这些在桌面端目录里是有的
    （参考实现同样靠静态表补齐）。所以「有 live 就完全不用静态表」是错的：
    必须以静态表为底，live 拿到的倍率/窗口/名称逐字段覆盖，live 独有的新模型
    再追加在后面——上游上新不发版也能进 /v1/models。
    """
    live_by_id: dict[str, dict] = {}
    for m in live:
        mid = str((m or {}).get("id") or "").strip()
        if mid and mid not in live_by_id:
            live_by_id[mid] = m
    out = []
    for mid in WORKBUDDY_INTL_MODELS:
        entry = dict(live_by_id.get(mid) or {})
        entry["id"] = mid          # live 缺该模型时只剩 id（名称留空由前端回落显示 ID）
        out.append(entry)
    seen = set(WORKBUDDY_INTL_MODELS)
    for m in live:
        mid = str((m or {}).get("id") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(m)
    return out


def _post_process_models(platform: str, models: list[dict]) -> list[dict]:
    """按平台对动态清单做后处理（当前只有国际版需要清洗 + 静态表合并）。"""
    if platform == WORKBUDDY_INTL:
        return _merge_intl_static(_curate_intl_models(models))
    return models


def _fetch_dynamic(platform: str, user_id: str) -> tuple[list[dict], str]:
    """从**该用户**的池中依次尝试健康账号拉取动态模型。

    返回 ``(models, error)``：成功时 error 为空；全部失败时返回
    ``([], 原因)``，原因用于在管理页展示（区分「未拉取」与「拉取失败」）。

    OpenCode Zen 特判：无账号平台，不选号，直调 zen_chat.fetch_models()
    （同步 HTTP，放线程池的约定由调用方 catalog.dynamic_models 的调用链保证）。
    """
    if platform == ZEN:
        from . import zen_chat
        try:
            models = zen_chat.fetch_models()
            return (models, "") if models else ([], "上游未返回免费模型")
        except Exception as e:
            return [], f"{type(e).__name__}: {str(e)[:160]}"

    from . import pool       # 延迟导入，避免与 pool 的循环依赖
    from ..checkin_service import make_client

    tried: set[str] = set()
    last_error = ""
    for _ in range(3):
        # 模型列表接口不吃额度：额度用尽而冷却中的账号也能返回真实清单，
        # 故 ignore_cooldown=True（登录失效 disabled 的账号仍会被排除）。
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
    if platform not in DYNAMIC_PLATFORMS and not platform.startswith("custom:"):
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
    if platform not in DYNAMIC_PLATFORMS and not platform.startswith("custom:"):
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

    - Trae：优先用上游 ``get_detail_param`` 下发的 ``context_window_tokens``
      （``{"dev": N}`` 或 ``{"dev": N, "max": M}``；官方模型实测 dev 多为
      200000、custom_model_1M 系为 1000000）。有 ``max`` 键且模型被判定支持
      MAX 模式时取 ``max``（长上下文），否则取 ``dev``。上游没给（静态兜底表）
      才回 ``config.PROXY_TRAE_CONTEXT_LENGTH``（默认 200000 —— 与上游官方
      模型的 dev 窗口一致，勿再压回 128K：那会让下游客户端无谓截断）。
    - WorkBuddy：优先透传上游 ``maxInputTokens``（动态拉取已解析）；拿不到
      回 ``config.PROXY_WORKBUDDY_CONTEXT_LENGTH``（>0时），否则默认值。
    - OpenCode Zen：上游清单无窗口字段，回 ``config.PROXY_ZEN_CONTEXT_LENGTH``
      （默认 131072 保守值：低估只让下游提前截断，虚高会被上游拒），
      设 0 才退回 ``DEFAULT_CONTEXT_LENGTH``。
    - Qoder：优先用 ``context_config.token_count`` / ``max_input_tokens``
      （动态拉取已解析），否则回 ``config.PROXY_QODER_CONTEXT_LENGTH``。
    """
    if platform == WORKBUDDY:
        val = model.get("max_input_tokens") or model.get("maxInputTokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if config.PROXY_WORKBUDDY_CONTEXT_LENGTH > 0:
            return config.PROXY_WORKBUDDY_CONTEXT_LENGTH
    elif platform == WORKBUDDY_INTL:
        val = model.get("max_input_tokens") or model.get("maxInputTokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if config.PROXY_WORKBUDDY_INTL_CONTEXT_LENGTH > 0:
            return config.PROXY_WORKBUDDY_INTL_CONTEXT_LENGTH
    elif platform == TRAE:
        cw = model.get("context_window_tokens")
        if isinstance(cw, dict):
            val = _pick_trae_window(cw, model)
            if val > 0:
                return val
        # 无上游窗口信息（静态兜底表 / 冷缓存）：MAX 开启时按 MAX 窗口上报，
        # 否则退回配置的 dev 兜底值。绝不能恒报 dev——那会让下游提前截断。
        win = trae_solo.trae_max_window()
        if win > 0:
            return win
        if config.PROXY_TRAE_CONTEXT_LENGTH > 0:
            return config.PROXY_TRAE_CONTEXT_LENGTH
    elif platform == QODER:
        val = model.get("context_window") or model.get("max_input_tokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if config.PROXY_QODER_CONTEXT_LENGTH > 0:
            return config.PROXY_QODER_CONTEXT_LENGTH
    elif platform == ZCODE:
        # 上游不单独下发窗口；按旗舰模型 GLM-5.3 的公开窗口公告（200K）
        val = model.get("context_length") or model.get("max_input_tokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if config.PROXY_ZCODE_CONTEXT_LENGTH > 0:
            return config.PROXY_ZCODE_CONTEXT_LENGTH
    elif platform == ZEN:
        # 上游清单无窗口字段：保守配置值（默认 128K），0 才退回 DEFAULT
        if config.PROXY_ZEN_CONTEXT_LENGTH > 0:
            return config.PROXY_ZEN_CONTEXT_LENGTH
    elif platform == RACCOON or platform.startswith("custom:"):
        val = model.get("max_input_tokens") or model.get("context_length")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    elif platform in (AUTOCLAW, AUTOCLAW_INTL):
        # AutoClaw 官方目录：GLM-5.3 窗口 1M（与客户端设置页一致）
        val = model.get("context_length") or model.get("max_input_tokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        return 1_048_576
    return DEFAULT_CONTEXT_LENGTH


def _pick_trae_window(cw: dict, model: dict | None = None) -> int:
    """从 ``context_window_tokens`` 里选窗口：优先 MAX（支持时），否则 dev。

    字段语义对齐 Trae 客户端：开关打开且模型支持 MAX 时用 ``max`` 键，
    否则用 ``dev`` 键。缺少所选键时回退另一个键上的有效数值。

    ⚠️ 上游实测几乎只下发 ``dev``（官方模型 200000），MAX 的真实可用窗口
    远大于它（实测 900K tokens 正常返回）。故 MAX 模式下窗口由
    ``trae_solo.trae_max_window()`` 给出（默认 1000000），**不再沿用 dev**，
    否则下游客户端会按 200K 提前截断。
    """
    if config.PROXY_TRAE_MAX_MODE != "off":
        win = trae_solo.trae_max_window(cw)
        if win > 0:
            return win
    supports_max = bool((model or {}).get("max_mode")) or "max" in cw
    order = ("max", "dev") if supports_max else ("dev", "max")
    for key in order:
        val = cw.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    return 0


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


def openai_model_list(user_id: str, platform: str | None = None) -> list[dict]:
    """构造 OpenAI ``/v1/models`` 的 data 数组（带 platform 前缀）。

    每个模型带 ``context_length``，让下游客户端（Trae/Cline 等）按窗口控制
    上下文长度——默认即渠道模型最大上下文。
    """
    platforms = [platform] if platform else list(user_platforms(user_id))
    out = []
    for pf in platforms:
        model_dicts = dynamic_models(user_id, pf)
        if not model_dicts:
            model_dicts = _static_models(pf, user_id)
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


def refresh_all(user_id: str) -> dict:
    """强制刷新该用户各平台的动态模型（管理页「刷新模型」）。

    拉取失败时回退静态表，避免前端显示成「0 个模型」。
    """
    out = {}
    for pf in user_platforms(user_id):
        models = dynamic_models(user_id, pf, force=True) or _static_models(pf, user_id)
        out[pf] = len(models)
    return out
