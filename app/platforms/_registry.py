"""平台注册表：PlatformSpec 契约与加载器。

**加一个平台 = 在 ``app/platforms/<key>/`` 写一个包**，包内 ``spec.py`` 提供
``SPEC = PlatformSpec(...)``（纯数据），注册表在导入时扫描加载。

设计要点：
- ``spec.py`` **不 import 客户端/路由模块**——代码钩子一律用点路径字符串
  （``"app.platforms.workbuddy.client:WorkBuddyClient"``），由 ``resolve()``
  延迟导入。原因：runtime_settings / catalog 等在 import 期就需要平台清单，
  若 spec 直接拉起 client（client 又读 runtime_settings / db）会成环。
- ``custom:<providerId>`` 动态平台**不走本注册表**：它是运行时数据驱动的
  （见 services/providers.py），注册表只承载"写代码才能接入"的固定平台。
"""
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Callable

# 冷却消除的 kind 常量（与 pool 对齐；此处仅作 spec 默认值引用的说明）
KINDS = ("plan_limit", "session_dead", "soft_rate", "restricted", "client", "none")


@dataclass
class AuthFlow:
    """鉴权流描述：前端按 type 通用渲染，端点/文案即原文迁移自旧 AuthFlow。"""

    type: str                       # device-poll | url-poll | sms | none
    start: str = ""                 # POST，返回 {auth_url|login_url, flow_id}
    poll: str = ""                  # GET ?flow_id=
    interval: int = 3000            # 前端轮询间隔 ms
    url_field: str = "auth_url"     # start 响应里授权地址的字段名（qoder/trae 用 login_url）
    hint: str = ""                  # 授权弹窗文案（HTML，原文迁移）
    reauth_hint: str = ""           # 重新授权弹窗文案；空 = 前端按 label 组装通用文案
    manual: bool = False            # url-poll 时是否提供「粘贴回调链接」
    callback_paste: dict = field(default_factory=dict)
    # ^ {"endpoint": 提交端点, "validate": {"hosts": [...], "paths": [...], "schemes": [...]}}
    slow_prepare: bool = False      # autoclaw-intl：先展示「准备风控验证…」
    captcha: str = ""               # "slider" = 浏览器内阿里云滑块（autoclaw-intl）
    vendor: dict = field(default_factory=dict)   # {"options": [...], "default": "..."}
    sms: dict = field(default_factory=dict)      # {"send": path, "login": path, "tip": str}
    prestart: dict = field(default_factory=dict)
    # ^ {"captchaConfig": path}  滑块平台：前端先拉验证码配置


@dataclass
class PasteSpec:
    """粘贴凭证添加（无 OAuth 或 OAuth 兜底）。"""

    enabled: bool = True
    tip: str = ""
    placeholder: str = ""
    #: 凭证字段约定：custom 平台 → apiKey；其余 → accessToken 家族
    token_field: str = "accessToken"
    #: 粘贴后的**测活端点**（POST，body ``{"cookie": <粘贴原文>}``）；
    #: 空 = 不测活。声明了它的平台在保存账号前会先探一次上游，
    #: 把「Cookie 拼错 / 缺 httpOnly 会话键 / 已过期」挡在入库之前。
    check: str = ""


@dataclass
class QuotaSpec:
    tokens_per_credit: float = 0.0   # >0 = 上游按 token 计量需折算（zcode）
    unit_hint: str = ""              # 前端 tooltip（token 口径说明）
    #: 额度结构证据字段：Trae 用 general/work 分池证据，ZCode 用 quota_parsed
    evidence: str = "capacity"       # capacity | parsed


@dataclass
class CallbackRoute:
    """共享 18080 回调服务的路径注册（trae / raccoon / autoclaw-intl）。"""

    paths: tuple[str, ...]           # 服务端匹配的路径（/authorize、/auth/callback…）
    take: str                        # 点路径：取走回调参数的函数


@dataclass
class PlatformSpec:
    key: str
    label: str
    name_prefix: str = ""            # 备注名前缀；空 = 用 label
    aliases: tuple[str, ...] = ()    # 路由前缀别名（catalog.PLATFORM_ALIASES 旧来源）
    backup_provider: str = ""        # 9router 备份的 provider 名；空 = key 本身
    backup_aliases: tuple[str, ...] = ()  # 备份导入时识别的 provider 别名
    add_order: int = 100             # 树/添加下拉的展示顺序
    addable: bool = True             # zen=False（无账号平台）
    context_fallback_env: str = ""   # 上下文窗口兜底值的环境变量名（config.py）
    has_checkin: bool = True
    renewable: bool = True           # False = 凭证不可续期（zcode JWT），保活跳过
    token_field: str = "accessToken"
    credential_display: str = "mask_token"   # mask_token|device|jwt_expiry|api_key
    virtual: bool = False            # zen：无账号虚拟平台
    supports_cooldown_clear: bool = True
    # ---- 代码钩子（点路径，延迟解析）----
    client_class: str = ""           # BaseClient 子类；virtual 平台为空
    proxy_module: str = ""           # 反代适配模块（提供 stream_chat/collect_chat/UpstreamError）
    credit_parser: str = ""          # (payload) -> dict 的额度解析函数
    account_view_hook: str = ""      # (account) -> dict（树账号行的平台特有展示字段）
    uid_extractor: str = ""          # (credentials) -> uid（OAuth 去重）
    post_process_models: str = ""    # (models) -> models（intl 清洗）
    context_hook: str = ""           # (model) -> int|None（trae MAX 窗口；None 走数据回退）
    backup_export: str = ""          # (cred, conn) -> None（补平台特有连接字段）
    backup_import: str = ""          # (conn, access, refresh, exp) -> (cred, uid)
    backup_bare: str = ""            # (cred) -> (normalized, uid)（裸凭证归一）
    backup_guess: str = ""           # (cred, hint) -> platform|None（裸凭证平台识别）
    # 凭证方言（插件运行时私有结构）：装饰/校验/重新授权时沿用哪些身份键。
    credential_normalizer: str = ""  # (spec, credentials) -> dict
    credential_validator: str = ""   # (spec, credentials) -> bool
    credential_identity_keys: tuple[str, ...] = ()
    # 凭证指纹钩子：默认只哈希 accessToken|refreshToken；插件私有结构
    # （Magpie / WASM）由平台自己生成稳定指纹，否则同步/失效重试会把
    # 「换了凭证」误判成没变。
    credential_fingerprint: str = ""  # (credentials) -> str
    callback_route: CallbackRoute | None = None
    routers: tuple[str, ...] = ()    # 平台自有 APIRouter 所在模块（main 启动时 include）
    classify_extra: str = ""         # (status, body) -> kind|None；平台私有业务码判定钩子
    # ---- 声明式数据 ----
    auth: AuthFlow | None = None
    paste: PasteSpec | None = None
    quota: QuotaSpec = field(default_factory=QuotaSpec)
    logo: str = ""                   # static/logos/ 下的文件名；空 = 用 glyph/兜底图标
    glyph: str = ""                  # 内联字形（stat-*）；logo 缺省时展示
    static_models: tuple[str, ...] = ()
    context_fallback: int = 0        # 上下文窗口兜底值；0 = 用全局默认
    channels: tuple[str, ...] = ("solo",)
    #: 单账号最大并发（同时在途的上游请求数）。0 = 不限（绝大多数平台：
    #: 上游不按在途数限流）。由插件按上游协议声明（CodeArts 每账号 3 路会话、
    #: ZCode Plan 通道 3 并发位）；反代选号据此跳过满载账号，平台全部满载时
    #: 让位给其它平台（聚合路由）。调度侧消费方见 services/proxy/pool.py。
    max_concurrency: int = 0
    # 模型清单拉取方式："client"=客户端方法；"sync:<dotted>"=同步函数；"none"
    models_fetch: str = "client"
    # 前端特例标志（额度卡/按钮门控）
    extra: dict = field(default_factory=dict)


def _resolve(dotted: str) -> Any:
    """``"pkg.mod:attr"`` → 对象；空串返回 None。带 1 级缓存。"""
    if not dotted:
        return None
    mod_path, _, attr = dotted.partition(":")
    module = import_module(mod_path)
    return getattr(module, attr) if attr else module


class Platform:
    """已加载平台：spec + 惰性钩子解析。"""

    def __init__(self, spec: PlatformSpec):
        self.spec = spec
        self.key = spec.key
        self._cache: dict[str, Any] = {}
        # 外部插件（DATA_DIR/plugins 安装）vs 内置平台包；卸载语义不同（删目录）
        self.external = False

    def resolve(self, dotted: str) -> Any:
        if not dotted:
            return None
        if dotted not in self._cache:
            self._cache[dotted] = _resolve(dotted)
        return self._cache[dotted]

    # 常用钩子的便捷访问
    @property
    def client_cls(self):
        return self.resolve(self.spec.client_class)

    @property
    def proxy(self):
        return self.resolve(self.spec.proxy_module)

    @property
    def credit_parser(self) -> Callable | None:
        return self.resolve(self.spec.credit_parser)

    @property
    def account_view_hook(self):
        return self.resolve(self.spec.account_view_hook)

    @property
    def uid_extractor(self):
        return self.resolve(self.spec.uid_extractor)

    @property
    def post_process_models(self):
        return self.resolve(self.spec.post_process_models)

    @property
    def context_hook(self):
        return self.resolve(self.spec.context_hook)

    @property
    def credential_normalizer(self):
        return self.resolve(self.spec.credential_normalizer)

    @property
    def credential_validator(self):
        return self.resolve(self.spec.credential_validator)

    @property
    def credential_fingerprint(self):
        return self.resolve(self.spec.credential_fingerprint)

    @property
    def backup_hooks(self) -> dict:
        return {
            "export": self.resolve(self.spec.backup_export),
            "import": self.resolve(self.spec.backup_import),
            "bare": self.resolve(self.spec.backup_bare),
            "guess": self.resolve(self.spec.backup_guess),
        }

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def token_field(self) -> str:
        if self.spec.paste and self.spec.paste.token_field:
            return self.spec.paste.token_field
        return self.spec.token_field


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------
def _load() -> dict[str, Platform]:
    global _builtin_keys
    from . import (
        autoclaw as _autoclaw, autoclaw_intl as _autoclaw_intl,
        codearts as _codearts, dumate as _dumate, loomy as _loomy,
        minimax as _minimax, officeace as _officeace, qoder as _qoder,
        raccoon as _raccoon, trae as _trae,
        workbuddy as _wb, workbuddy_intl as _wbintl, zen as _zen,
        zcode as _zcode,
    )
    out: dict[str, Platform] = {}
    for mod in (_wb, _wbintl, _officeace, _trae, _qoder, _zcode, _raccoon,
                _autoclaw, _autoclaw_intl, _loomy, _codearts,
                _dumate, _minimax, _zen):
        spec = mod.SPEC
        out[spec.key] = Platform(spec)
        # 一包多平台的站点（如 minimax 的 CN/国际站）用 ``SPEC_<站点>`` 追加：
        # 包目录名与 spec.key 只在首个（主）平台上必须一致。
        for extra in getattr(mod, "EXTRA_SPECS", ()):
            out[extra.key] = Platform(extra)
    _builtin_keys = frozenset(out)
    _load_external(out)
    _load_dynamic(out)
    return out


#: 把 provider 映射成平台包的动态运行时模块（顺序即同 key 冲突时的优先级）。
_DYNAMIC_MODULES = (
    ("app.plugin_runtime.magpie.dynamic", "magpie"),
    ("app.plugin_runtime.wasm.dynamic", "wasm"),
)


def _load_dynamic(out: dict[str, Platform]) -> None:
    """把已启用插件的 provider 注册成平台。

    失败只告警：动态插件是可选能力，运行时不可用或插件目录损坏都不应拖垮
    整个平台注册表。
    """
    for mod_path, label in _DYNAMIC_MODULES:
        try:
            build_specs = import_module(mod_path).build_specs
            for spec in build_specs(frozenset(out)):
                if spec.key not in out:
                    out[spec.key] = Platform(spec)
        except Exception as e:  # noqa: BLE001 - 动态插件是可选能力
            print(f"[{label}] 动态平台加载失败: {e}")


def _ensure_plugin_path() -> None:
    """把外部插件目录的父目录（DATA_DIR）追加到 sys.path 末尾（幂等）。

    追加而非插入：stdlib / site-packages 里若真有名撞的模块，它们优先，
    外部插件只做「没人叫这个名字时才生效」。插件以 ``plugins.<key>.spec``
    命名空间包形式导入（PEP 420，目录无需 __init__.py）。
    """
    import sys
    from .. import config
    parent = str(config.EXT_PLUGINS_DIR.parent)
    if parent not in sys.path:
        sys.path.append(parent)


def _load_external(out: dict[str, Platform]) -> None:
    """扫描外部插件目录（DATA_DIR/plugins/<key>/spec.py）并注册。

    单个插件失败（语法错 / 依赖缺失 / key 冲突）只打印警告并跳过，
    绝不影响应用启动与其它插件——安装期已做过严格校验，运行期这里的
    容错只为「用户手工改坏了插件文件」时不至于整站起不来。
    """
    from .. import config
    ext = config.EXT_PLUGINS_DIR
    if not ext.is_dir():
        return
    _ensure_plugin_path()
    for child in sorted(ext.iterdir()):
        if not child.is_dir() or child.name.startswith(("_", ".")):
            continue
        if not (child / "spec.py").is_file():
            continue
        try:
            spec = import_module(f"plugins.{child.name}.spec").SPEC
            if not isinstance(spec, PlatformSpec):
                raise TypeError("SPEC 不是 PlatformSpec 实例")
            if spec.key != child.name:
                raise ValueError(f"目录名 {child.name!r} 与 spec.key {spec.key!r} 不一致")
            if spec.key in out:
                # 内置平台 / 先扫描到的外部插件优先，外部永不覆盖内置
                print(f"[plugins] 跳过外部插件 {child.name}: key 与已有平台冲突")
                continue
            platform = Platform(spec)
            platform.external = True
            out[spec.key] = platform
        except Exception as e:  # 防御：一个坏插件不能拖垮注册表
            print(f"[plugins] 加载外部插件 {child.name} 失败: {e}")


_platforms: dict[str, Platform] | None = None
_builtin_keys: frozenset[str] = frozenset()   # 内置平台 key 集合（外部插件不可覆盖）


def _all() -> dict[str, Platform]:
    global _platforms
    if _platforms is None:
        _platforms = _load()
    return _platforms


def reset_cache() -> None:
    """测试用：清空已加载注册表。"""
    global _platforms
    _platforms = None
