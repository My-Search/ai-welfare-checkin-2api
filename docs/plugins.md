# 平台包编写指南（内置平台）

本系统里**一个平台 = 一个包**，全部内置在 `app/platforms/<key>/` 下，随仓库分发、
随应用升级。系统不再支持从外部安装第三方平台插件。

## 目录约定

```
app/platforms/<key>/
├── spec.py        # 必需：SPEC = PlatformSpec(...)（纯数据清单，即 manifest）
├── client.py      # 签到/续期/额度客户端（BaseClient 子类）
├── oauth.py       # OAuth 授权（可选）
├── proxy.py       # API 反代适配（可选）
├── router.py      # 平台自有 APIRouter（可选）
└── …
```

新增平台还需要在 `app/platforms/_registry.py` 的 `_load()` 中 `import_module` 并收集
`SPEC`（含 `EXTRA_SPECS` 的模块），无需维护任何启用清单——所有已注册平台默认可用。

## 最小平台包

`demo/spec.py`：

```python
from app.platforms._registry import PlatformSpec

SPEC = PlatformSpec(
    key="demo",                       # 唯一 ID：同时是目录名 / 数据库 platform 值 / 反代路由前缀
    label="Demo",                     # 树与添加账号面板显示名
    add_order=90,                     # 树/添加下拉的展示顺序（越小越靠前）
    client_class="app.platforms.demo.client:DemoClient",      # 点路径钩子（延迟导入）
    credit_parser="app.platforms.demo.client:parse_quota",    # (payload) -> 统一额度结构
    paste={"tip": "粘贴 Demo 的 accessToken", "placeholder": "eyJ..."},
    # token_field 默认 "accessToken"；auth 省略时走 paste 添加
)
```

`demo/client.py`：

```python
from app.platforms.base import BaseClient, PlatformError


class DemoClient(BaseClient):
    """必须实现 refresh()（凭证续期）与 run_checkin()（签到）；不支持的返回 False / 抛错。"""

    def refresh(self) -> bool:
        return True   # 凭证不可续期的平台：直接 False（配合 spec.renewable=False）

    def run_checkin(self) -> dict:
        data = self.http_request("POST", "https://api.example.com/checkin",
                                 headers={"Authorization": f"Bearer {self.cred['accessToken']}"})
        if data.get("_status", 200) >= 400:
            raise PlatformError(data.get("msg") or f"HTTP {data.get('_status')}")
        return {"ok": True, "status": data.get("msg", "已签到"), "credits": "0"}


def parse_quota(payload) -> dict:
    """额度响应 → 统一结构；解析失败抛异常由上层转成「查询失败」。"""
    return {
        "ok": True, "expired": False, "unlimited": False,
        "remaining": float(payload["data"]["remain"]),
        "capacity": float(payload["data"]["total"]),
        "segments": [{"remaining": ..., "source": "积分", "expires_at": ...}],
    }
```

## 关键约定

- **钩子一律点路径字符串**：`"app.platforms.<key>.模块:属性"`，注册表在首次使用时才导入——
  spec.py 里**不要** import client/proxy，避免启动期成环。
- **共享基建用绝对导入**：`from app.platforms.base import BaseClient, PlatformError`、
  `from app.clients.credit_parse import ...`。包内部之间可用相对导入
  （`from .protocol import constants`）。
- **key 规则**：`^[a-z][a-z0-9_-]*$`，且不得与已有平台（zcode/trae/qoder/…）重名；
  它同时是数据库里的 `platform` 值与反代路由前缀，上线后不可改。
- **依赖需预装**：平台包没有独立 pip 依赖机制，用到的三方库必须写进 `requirements.txt`。
- **凭证刷新只实现 `refresh()`，调用交给基类**：普通请求前用 `ensure_token()`（临期
  才刷），上游明确 401 后用 `refresh_now()`（强制刷一次）。两者都持账号级单飞锁、
  先重读库里最新凭证，并经过「继任者缓存」——刷新成功但落库失败时，下一个请求
  直接接替新凭证，不会把一次性 refreshToken 花第二次（二次消费会被平台判
  `invalid_grant` 并登出账号）。**不要自己调 `client.refresh()`**，那会绕过这三层
  保护；反代模块里的 401 重试同理。反代的 `stream_chat`/`collect_chat`
  是 async 路径，刷新本身是同步 HTTP + 落库，必须用 `await asyncio.to_thread(...)`
  放进线程池，直接调用会把整个事件循环冻住（所有并发请求一起卡）。
- **额度解析**：返回结构必须与其它平台同构（`ok/expired/unlimited/remaining/capacity/
  segments[]`），前端额度卡按同一契约渲染；分片到期用 `expires_at`（epoch 秒）。
- **模块加载**：`validate()` 在启动期检查每个平台声明的钩子都能解析，漏配会在
  启动日志里直接暴露。

## PlatformSpec 常用字段速查

```python
PlatformSpec(
    key=..., label=..., aliases=("demo",),        # 反代路由前缀别名
    add_order=100, addable=True,                  # False = 纯虚拟平台（如 opencode-zen）
    has_checkin=True,                             # False = 无签到概念（树行显示「无需签到」）
    renewable=True,                               # False = 凭证不可续期（保活跳过）
    token_field="accessToken",                    # 凭证字段名（粘贴/调度统一按它取值）
    credential_display="mask_token",              # mask_token|device|jwt_expiry|api_key
    client_class="app.platforms.demo.client:DemoClient",
    proxy_module="app.platforms.demo.proxy",      # 反代适配（提供 stream_chat/collect_chat/UpstreamError）
    credit_parser="app.platforms.demo.client:parse_quota",
    account_view_hook="app.platforms.demo.spec:account_view",   # 树账号行平台特有展示（可选）
    uid_extractor="app.platforms.demo.client:uid_of",           # OAuth 去重（可选）
    routers=("app.platforms.demo.router",),       # 平台自有 APIRouter（OAuth/领取端点）
    auth=AuthFlow(type="device-poll", start="/api/oauth/demo/start",
                  poll="/api/oauth/demo/poll", hint="…"),
    paste=PasteSpec(enabled=True, tip="…", placeholder="…"),
    static_models=("model-a", "model-b"),         # 模型清单打底（可配 models_fetch 动态拉）
    quota=QuotaSpec(tokens_per_credit=0.0),       # >0 = 上游按 token 计量需折算
    logo="demo.svg",                              # static/logos/ 下文件名
    extra={},                                     # 前端特例标志
)
```

完整字段见 `app/platforms/_registry.py` 的 `PlatformSpec`；鉴权流/粘贴凭证/额度分片等
子结构的语义都有注释。**写一个新内置平台的完整范例**：`app/platforms/raccoon/`（最简常规平台，
含 AuthFlow + router），`app/platforms/zen/`（最简 virtual 平台）。

## 凭据的落盘加密

下面这些「拿到就能直接冒用」的秘密，磁盘上都是**密文**：

| 位置 | 内容 |
|---|---|
| `checkin.db` 的 `accounts.credentials` | 各平台账号凭证（OAuth token / API Key 等） |
| `checkin.db` 的 `api_keys.key` | 反代 API Key（另存 `key_hash` 供反查，界面照旧可显示/复制） |

密钥管理（`core/secrets_store.py`，全系统**只有这一套**）：

- `SECRET_KEY` **环境变量**优先——密钥不进数据卷（容器/编排系统用 Secret 注入）；
- 否则用 `data/secret.key`（首次启动生成，0600）。它与数据库是**两个文件**：
  只拷走 `checkin.db`（备份脚本、SQL 导出、误提交）的人拿不到钥匙；
- 老版本把密钥存在数据库 `meta` 表里，首次启动会**搬到文件并删掉库里的副本**
  （密钥值不变，已加密的 WebDAV 设置仍可解）。

加密格式与用途隔离（`core/at_rest.py` + `core/secrets.py`）：`atrest:v1:` 前缀，
HKDF-SHA256 按用途派生（账号凭证 / API Key / WebDAV 设置互不可解）。

- **升级兼容**：没有前缀的历史明文照常读出，下一次写入自动变密文；启动时统一
  迁移（幂等），并打印迁移条数。
- **解不开就报错**：密钥丢失/被换时明确提示，绝不返回空值——否则下一次保存会
  把真实凭据覆盖掉。
- **边界**：这是同一台机器上的静态加密。整份 `data/` 被一起拷走时密钥也在其中；
  要更强的隔离就把 `SECRET_KEY` 放进环境变量/密钥管理服务。备份导出与 WebDAV
  同步的内容仍是明文（跨机器同步靠各自的密钥重新加密），链路的机密性由
  TLS / 同步文件的端到端加密负责。