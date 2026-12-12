# 插件编写指南（外部平台插件）

本系统里**一个平台 = 一个插件包**。内置平台随仓库分发在 `app/platforms/<key>/`；第三方平台
可以不碰仓库代码，通过「插件中心 → 本地安装（压缩包）/ GitHub 安装」装入，
落盘在 **`data/plugins/<key>/`**（随数据卷持久化，Docker 重建镜像不丢）。

两类插件的结构与能力完全一致，只是存放位置与发现方式不同：

| | 内置插件 | 外部插件 |
|---|---|---|
| 位置 | `app/platforms/<key>/` | `data/plugins/<key>/` |
| 导入名 | `app.platforms.<key>.*` | `plugins.<key>.*`（`DATA_DIR` 在 `sys.path`，命名空间包） |
| 发现 | 注册表硬编码 import | 启动时扫描目录，含 `spec.py` 的一级子目录即插件 |
| 安装 | 插件中心「安装」（= 启用） | 压缩包 / GitHub 装入并自动启用 |
| 卸载 | 从启用清单移除（账号数据保留） | 同左，**并删除插件目录** |

## 最小插件

```
demoext/
├── spec.py        # 必需：SPEC = PlatformSpec(...)（纯数据清单，即 manifest）
└── client.py      # 签到/续期/额度客户端（BaseClient 子类）
```

`demoext/spec.py`：

```python
from app.platforms._registry import PlatformSpec

SPEC = PlatformSpec(
    key="demoext",                    # 唯一 ID：同时是目录名 / 数据库 platform 值 / 反代路由前缀
    label="Demo",                     # 树与插件中心显示名
    add_order=90,                     # 树/添加下拉的展示顺序（越小越靠前）
    client_class="plugins.demoext.client:DemoClient",      # 点路径钩子（延迟导入）
    credit_parser="plugins.demoext.client:parse_quota",    # (payload) -> 统一额度结构
    paste={"tip": "粘贴 Demo 的 accessToken", "placeholder": "eyJ..."},
    # token_field 默认 "accessToken"；auth 省略时走 paste 添加
)
```

`demoext/client.py`：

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

打包成 zip（目录名任意，安装时自动归一化为 `spec.key`）：

```bash
zip -r demoext.zip demoext/
```

插件中心「本地安装」上传即可；或把仓库推到 GitHub 后用仓库主页地址安装。

## 关键约定

- **钩子一律点路径字符串**：`"plugins.<key>.模块:属性"`，注册表在首次使用时才导入——
  spec.py 里**不要** import client/proxy，避免启动期成环。
- **共享基建用绝对导入**：`from app.platforms.base import BaseClient, PlatformError`、
  `from app.clients.credit_parse import ...`。包内部之间可用相对导入
  （`from .protocol import constants`）。
- **key 规则**：`^[a-z][a-z0-9_-]*$`，且不得与内置平台（zcode/trae/qoder/…）重名；
  它同时是数据库里的 `platform` 值与反代路由前缀，装完后不可改。
- **依赖需预装**：插件没有独立 pip 依赖机制，`import` 到的三方库必须先装进运行环境
  （Docker 需自行构建镜像补依赖）。
- **额度解析**：返回结构必须与其它平台同构（`ok/expired/unlimited/remaining/capacity/
  segments[]`），前端额度卡按同一契约渲染；分片到期用 `expires_at`（epoch 秒）。
- **加载容错**：启动扫描时单个插件失败只打印 `[plugins] 加载外部插件 <key> 失败: …`
  并跳过，不影响应用与其它插件；安装期则会**试导入**并给出明确报错。

## PlatformSpec 常用字段速查

```python
PlatformSpec(
    key=..., label=..., aliases=("demo",),        # 反代路由前缀别名
    add_order=100, addable=True,                  # False = 纯虚拟平台（如 opencode-zen）
    has_checkin=True,                             # False = 无签到概念（树行显示「无需签到」）
    renewable=True,                               # False = 凭证不可续期（保活跳过）
    token_field="accessToken",                    # 凭证字段名（粘贴/调度统一按它取值）
    credential_display="mask_token",              # mask_token|device|jwt_expiry|api_key
    client_class="plugins.demoext.client:DemoClient",
    proxy_module="plugins.demoext.proxy",         # 反代适配（提供 stream_chat/collect_chat/UpstreamError）
    credit_parser="plugins.demoext.client:parse_quota",
    account_view_hook="plugins.demoext.spec:account_view",   # 树账号行平台特有展示（可选）
    uid_extractor="plugins.demoext.client:uid_of",           # OAuth 去重（可选）
    credential_normalizer="plugins.demoext.client:decorate", # 凭证入库前补槽位（可选）
    credential_validator="plugins.demoext.client:has_primary", # 主凭据判定（可选）
    credential_identity_keys=("providerKey", "accountKey"),  # 重新鉴权时从旧凭证续上的身份键
    routers=("plugins.demoext.router",),          # 平台自有 APIRouter（OAuth/领取端点，安装即挂载）
    auth=AuthFlow(type="device-poll", start="/api/oauth/demo/start",
                  poll="/api/oauth/demo/poll", hint="…"),
    paste=PasteSpec(enabled=True, tip="…", placeholder="…"),
    static_models=("model-a", "model-b"),         # 模型清单打底（可配 models_fetch 动态拉）
    quota=QuotaSpec(tokens_per_credit=0.0),       # >0 = 上游按 token 计量需折算
    logo="demo.svg",                              # static/logos/ 下文件名（内置插件）；外部插件用 glyph
    extra={},                                     # 前端特例标志
)
```

完整字段见 `app/platforms/_registry.py` 的 `PlatformSpec`；鉴权流/粘贴凭证/额度分片等
子结构的语义都有注释。**写一个新内置平台的完整范例**：`app/platforms/raccoon/`（最简常规平台，
含 AuthFlow + router），`app/platforms/zen/`（最简 virtual 平台）。

## 从 GitHub 安装

插件中心「GitHub 安装」支持三种地址：

- `https://github.com/<owner>/<repo>` —— 取默认分支整仓（spec.py 在仓库根）
- `https://github.com/<owner>/<repo>/tree/<分支>/<子目录>` —— 插件在仓库子目录时
- 任意 `.zip` 直链（含 `releases/latest/download/xxx.zip`）

私有仓库在服务端配置环境变量 `GITHUB_TOKEN`。重复安装同 key 插件 = **升级覆盖**
（目录整体替换，账号数据不动）。

## 安全与卸载

- 安装插件等于向服务端引入**任意 Python 代码**，两个安装入口均仅限**管理员**；
  系统侧另有护栏：路径穿越/体积上限（zip 20MB、解压 100MB、4000 条目）、key 白名单、
  暂存区试导入（语法错/缺钩子/不可导入模块直接拒绝）。
- 卸载：平台下有账号时默认 409 拒绝，`force` 会**级联删除全部用户**在该平台的账号、
  签到日志与分组（不可恢复）；外部插件同时删除 `data/plugins/<key>/` 目录。
- 平台自有路由安装后立即挂载；卸载后路由保留至重启（注册表已过滤，handler 自然失效）。

> Magpie / OpenCode 社区包与 Agent2Providers WASM 插件的安装、运行时与兼容边界，
> 见 [plugin-market.md](plugin-market.md)。装好的三方插件会映射成 `magpie-*` /
> `wasm-*` 平台，与本仓库平台共用插件中心、账号树、添加账号与反代；
> 两者都由本机自己的 sidecar 执行，**不连接任何外部 Agent2API 进程**。
