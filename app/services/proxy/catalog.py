"""反代模型目录：平台识别、模型名前缀解析与 /v1/models 列表。

命名约定：``<platform>/<model>``，例如 ``workbuddy/glm-5.2``、``trae/DeepSeek-V4-Pro``。
- ``codebuddy/*`` / ``cbcn/*`` 视为 workbuddy 别名。
- 不带前缀时使用 ``config.PROXY_DEFAULT_PLATFORM``。
"""
from ... import config

WORKBUDDY = "workbuddy"
TRAE = "trae"

PLATFORM_ALIASES = {
    "workbuddy": WORKBUDDY,
    "codebuddy": WORKBUDDY,
    "codebuddy-cn": WORKBUDDY,
    "cbcn": WORKBUDDY,
    "trae": TRAE,
    "trae-work": TRAE,
}

PLATFORM_LABELS = {WORKBUDDY: "WorkBuddy", TRAE: "Trae"}

# WorkBuddy（CodeBuddy 国内版）统一 OpenAI 兼容网关的模型表。
# 来源：9router open-sse/providers/registry/codebuddy-cn.js
WORKBUDDY_MODELS = [
    "glm-5.2", "glm-5.1", "glm-5v-turbo", "minimax-m3",
    "kimi-k2.7", "kimi-k2.6", "kimi-k3-1", "hy3", "hy4-preview",
    "glm-5.3", "glm-5.3-flash", "deepseek-v4-pro", "deepseek-v4.1-flash",
]

# Trae SOLO 静态模型表（动态拉取失败时的兜底）。
# 来源：trae2api internal/server/handler.go staticModels
TRAE_MODELS = [
    "DeepSeek-V4-Flash-Official", "Doubao-Seed-2.1-Pro", "seed-code-pro-0430",
    "Doubao-Seed-2.1-Turbo", "Doubao-Seed-2.0-Code", "glm-5.2", "glm-5-turbo",
    "glm-5", "DeepSeek-V4-Pro", "DeepSeek-V4-Flash", "kimi-k3",
    "kimi-k2.7-code", "kimi-k2.6", "minimax-m3", "qwen-3.7-plus",
]

TRAE_DEFAULT_MODEL = "glm-5.2"


def resolve_model(model: str) -> tuple[str, str]:
    """解析客户端传入的模型名 → (platform, model_id)。

    - 带平台前缀：``workbuddy/x``、``trae/x``、``cbcn/x`` 等。
    - 不带前缀：使用默认平台；``auto`` / 空 → 该平台默认模型。
    """
    raw = (model or "").strip()
    platform = config.PROXY_DEFAULT_PLATFORM or WORKBUDDY
    if "/" in raw:
        prefix, _, rest = raw.partition("/")
        mapped = PLATFORM_ALIASES.get(prefix.strip().lower())
        if mapped:
            platform, raw = mapped, rest.strip()
    if not raw or raw.lower() == "auto":
        raw = TRAE_DEFAULT_MODEL if platform == TRAE else WORKBUDDY_MODELS[0]
    return platform, raw


def models_for(platform: str) -> list[str]:
    if platform == TRAE:
        return list(TRAE_MODELS)
    return list(WORKBUDDY_MODELS)


def openai_model_list(platform: str | None = None) -> list[dict]:
    """构造 OpenAI ``/v1/models`` 的 data 数组（带 platform 前缀）。"""
    platforms = [platform] if platform else [WORKBUDDY, TRAE]
    out = []
    for pf in platforms:
        for mid in models_for(pf):
            out.append({
                "id": f"{pf}/{mid}",
                "object": "model",
                "created": 1753600000,
                "owned_by": PLATFORM_LABELS.get(pf, pf),
            })
    return out
