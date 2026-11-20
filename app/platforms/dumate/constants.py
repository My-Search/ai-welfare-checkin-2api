"""百度搭子（DuMate / qianfan 桌面版）端点与常量。

三个平面（参考 magpie-dumate 0.3.0 index.mjs）：

- **控制台域** ``console.bce.baidu.com``：登录态 Cookie 换 gateway token
  （``/api/dumate/app/token/get``）、额度（``/api/dumate/points/quota_overview``、
  ``/api/dumate/points/loginBonusInfo``）、签到（``/api/dumate/points/loginBonus``）；
- **网关域** ``dumate-svc.baidu.com``：OpenAI 兼容聊天
  （``/gateway/apis/v1/chat/completions``），凭 Bearer gateway token；
- **登录域** ``login.bce.baidu.com``：百度账号网页 OAuth（人工在浏览器完成）。

会话形态：**Cookie**（百度网盘/搭子会话）→ 换取 gateway token（服务端约 14 小时
有效，客户端每小时主动刷新）。Cookie 本身由百度会话决定，没有客户端可续期的
refresh token——Cookie 失效只能重新登录粘贴。

Cookie 头构造有两处非显然约束（magpie 同款）：

1. **按域名过滤**：Cookie 里混着多个域的键，控制台只认
   ``console.bce.baidu.com`` / ``.baidu.com`` / ``.bce.baidu.com`` 三个域，
   其它域的键必须剔除，否则上游可能因非法 Cookie 拒签；
2. **csrftoken 单独取**：POST 端点要 ``csrftoken`` 请求头，其值来自 Cookie 里的
   ``csrftoken`` 键（不是别的 token）。
"""
from urllib.parse import quote

#: 控制台域（登录态 Cookie 的服务方）
CONSOLE_BASE = "https://console.bce.baidu.com"
#: 百度账号登录页（人工登录用，redirect 回控制台）
LOGIN_URL = ("https://login.bce.baidu.com/?from=oa_dumate"
             "&redirect=https%3A%2F%2Fconsole.bce.baidu.com%2F")
#: 网关域（OpenAI 兼容聊天）
GATEWAY_BASE = "https://dumate-svc.baidu.com/gateway/apis/v1"

#: 端点路径
TOKEN_PATH = "/api/dumate/app/token/get"
QUOTA_OVERVIEW_PATH = ("/api/dumate/points/quota_overview"
                        "?timezone=Asia%2FShanghai&clientType=desktop"
                        "&ignoreLoginBonus=true")
LOGIN_BONUS_INFO_PATH = "/api/dumate/points/loginBonusInfo"
LOGIN_BONUS_PATH = "/api/dumate/points/loginBonus"

#: 桌面端 UA（magpie 实测口径；上游对 UA 敏感）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) DuMate/1.0.82 Chrome/130.0.0.0 Electron/33.0.0 "
      "Safari/537.36")

#: gateway token 服务端有效期约 14 小时，客户端提前 5 分钟判过期
TOKEN_TTL_SECONDS = 14 * 3600
#: 刷新提前量（秒）：到期前 30 分钟主动换新，保证使用无感
TOKEN_REFRESH_MARGIN = 30 * 60

#: 控制台 cookie 允许的域名（点后缀匹配）
COOKIE_DOMAINS = ("console.bce.baidu.com", ".baidu.com", ".bce.baidu.com")

#: 控制台 API 必须带的会话 Cookie（magpie 实测口径）。
#: ``bce-sessionid`` 是 httpOnly，``document.cookie`` 永远拿不到——用户从
#: Application 面板或 ``document.cookie`` 复制时必然缺它，表现为「整串看似
#: 齐全，但每个接口都回登录页」。这里显式前置校验，把「登录失效」的模糊
#: 报错换成「缺哪个键、该怎么复制」的可操作提示。
REQUIRED_COOKIES = ("bce-sessionid",)

#: 缺关键 Cookie 时的提示（前后端共用文案，避免两边不一致）
MISSING_COOKIE_HINT = (
    "请从 DevTools → Network 里复制请求头中的 Cookie 整行"
    "（关键 Cookie 是 httpOnly，document.cookie 拿不到）"
)

#: 积分包状态：只有 active 的包参与「最近到期」计算
PACK_ACTIVE = "active"

#: 网关模型回写：上游响应始终回显 "model-text"（智能路由隐藏上游身份）
DEFAULT_MODEL = "model-text"

#: 兜底模型清单（网关没有公开 /models 元数据端点时的回退）。
#: 口径 = magpie-dumate 0.3.0 的 models.default.json（22 个聊天模型）；
#: 该清单源自桌面端 opencode.json 的快照，元数据与上游真实口径一致。
#: ``model-text`` 是智能路由（上游响应恒回此名），必须保留。
FALLBACK_MODELS = (
    ("model-text", "DuMate Auto（智能路由）", 1000000, 384000, False),
    ("dm-auto-model/text.L0", "dm-auto-model/text.L0", 1000000, 384000, False),
    ("dm-auto-model/text.L1", "dm-auto-model/text.L1", 1048576, 1048576, False),
    ("dm-auto-model/text.L2", "dm-auto-model/text.L2", 983000, 128000, False),
    ("dm-auto-model/mm.L0", "dm-auto-model/mm.L0", 1000000, 384000, False),
    ("dm-auto-model/mm.L1", "dm-auto-model/mm.L1", 1000000, 384000, False),
    ("dm-auto-model/mm.L2", "dm-auto-model/mm.L2", 1000000, 384000, False),
    ("deepseek-v4-flash-0731", "deepseek-v4-flash-0731", 200000, 32000, False),
    ("deepseek-v4-pro", "deepseek-v4-pro", 1000000, 384000, False),
    ("deepseek-v41-flash", "deepseek-v41-flash", 1000000, 384000, True),
    ("doubao-seed-2-0-pro", "doubao-seed-2-0-pro", 200000, 32000, False),
    ("ernie-4.5-turbo-vl-32k", "ernie-4.5-turbo-vl-32k", 200000, 32000, False),
    ("glm-53", "glm-53", 1000000, 128000, False),
    ("glm-53-flash", "glm-53-flash", 1000000, 128000, False),
    ("kimi-k3", "kimi-k3", 1048576, 1048576, False),
    ("kimi-k31", "kimi-k31", 1048576, 1048576, False),
    ("qwen2.5-vl-32b-instruct", "qwen2.5-vl-32b-instruct", 200000, 32000, False),
    ("qwen3.5-27b", "qwen3.5-27b", 200000, 32000, False),
    ("qwen3.5-35b-a3b", "qwen3.5-35b-a3b", 200000, 32000, False),
    ("qwen3.5-397b-a17b", "qwen3.5-397b-a17b", 200000, 32000, False),
    ("qwen3.8-max", "qwen3.8-max", 983000, 128000, False),
    ("qwen38-flash", "qwen38-flash", 983000, 128000, False),
)


def parse_cookie_string(raw: str) -> list[dict]:
    """把 Cookie 字符串 / JSON 数组 / 映射解析成 ``[{"name","value"}]``。

    支持三种输入（magpie 同款，登录方式 2/3 的产物）：

    - ``"a=1; b=2"``：浏览器 DevTools 复制的整行 Cookie；
    - ``[{"name": "a", "value": "1"}]``：桌面端 auth.json 里的形态；
    - ``{"a": "1"}``：单层映射。

    值首尾的引号会被剥掉（浏览器复制时常见 ``name="value"``）。
    """
    raw = str(raw or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        import json
        try:
            items = json.loads(raw)
        except ValueError:
            items = []
        out = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = _unquote(str(item.get("value") or ""))
            if name:
                out.append({"name": name, "value": value})
        return out
    if raw.startswith("{"):
        import json
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        if isinstance(data, dict):
            return [{"name": str(k), "value": _unquote(str(v))}
                    for k, v in data.items() if str(k).strip()]
        return []
    out = []
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if name:
            out.append({"name": name, "value": _unquote(value.strip())})
    return out


def _unquote(value: str) -> str:
    """剥掉值首尾的单/双引号（浏览器复制常见 ``name="value"``）。"""
    text = str(value or "")
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def cookie_matches_domain(name: str, hostname: str) -> bool:
    """Cookie 键是否属于该主机。

    **粘贴的 Cookie 串不带域信息**（magpie 口径），统一按 ``.baidu.com`` 处理
    ——``console.bce.baidu.com`` 是它的子域，正好匹配我们调用的所有主机。
    键名里带点的（如 ``other.com``）是别的域的 Cookie，剔除。
    """
    key = str(name or "").strip().lower()
    host = str(hostname or "").strip().lower()
    if not key or not host:
        return False
    if "." in key:
        # 带点的键是显式域 Cookie：必须精确匹配该主机（或其父域）
        domain = key.lstrip(".")
        return host == domain or host.endswith("." + domain)
    # 不带点的键是域级 Cookie：发往 baidu 系主机都带上
    return any(host == dom.lstrip(".") or host.endswith("." + dom.lstrip("."))
               for dom in COOKIE_DOMAINS)


def filter_cookies(cookies: list[dict], hostname: str) -> list[dict]:
    """按域名过滤 Cookie（保留控制台需要的域，剔除其余）。"""
    out = []
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if cookie_matches_domain(name, hostname):
            out.append({"name": name, "value": str(item.get("value") or "")})
    return out


def build_cookie_header(cookies: list[dict], hostname: str) -> str:
    """过滤后的 Cookie 头值（``name=value; ...``）。

    含 ``:`` / ``|`` / ``;`` / ``=`` 或空白的值要加引号——上游（百度）
    的 Cookie 解析器对裸值里的这些字符敏感（magpie 同款）。
    """
    parts = []
    for item in filter_cookies(cookies, hostname):
        name = item["name"]
        value = item["value"]
        if any(ch in value for ch in " :|;=") or value != value.strip():
            value = '"' + value.replace('"', '\\"') + '"'
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def csrf_token_of(cookies: list[dict], hostname: str) -> str:
    """取 csrftoken：来自 ``bce-user-info`` cookie 的值（magpie 口径）。

    注意**不是** Cookie 里名为 ``csrftoken`` 的键——百度控制台的 csrf 值
    藏在 ``bce-user-info`` 里。
    """
    for item in filter_cookies(cookies, hostname):
        if item["name"].lower() == "bce-user-info":
            return item["value"]
    return ""


def missing_required_cookies(cookies: list[dict]) -> list[str]:
    """缺哪些必需会话 Cookie（空列表 = 通过）。

    ``bce-sessionid`` 是 httpOnly：用户若从 ``document.cookie`` 或
    Application 面板里手抄，拿到的串看着像样但缺它，上游每个接口都回登录页。
    提前判定能给出可操作的提示，而不是让用户对着「登录态已失效」反复重试。
    """
    names = {str(item.get("name") or "").strip().lower()
             for item in (cookies or []) if isinstance(item, dict)}
    return [name for name in REQUIRED_COOKIES if name.lower() not in names]


def console_host() -> str:
    """控制台主机名（Cookie 过滤与 csrftoken 取值用）。"""
    return "console.bce.baidu.com"


def mask_cookie(cookies: list[dict]) -> str:
    """Cookie 掩码（前端展示用：只露键名与长度）。"""
    items = filter_cookies(cookies or [], console_host())
    if not items:
        return ""
    names = ",".join(item["name"] for item in items[:4])
    if len(items) > 4:
        names += f",+{len(items) - 4}"
    return f"{names}（{len(items)} 项）"


def encode_cookie(raw: str) -> str:
    """Cookie 串 → URL 编码（用于设备码式登录链接携带）。"""
    return quote(str(raw or ""), safe="")
