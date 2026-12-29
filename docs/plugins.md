# 插件编写指南（外部平台插件）

本系统里**一个平台 = 一个插件包**。本仓库内置平台随主体分发在 `app/platforms/<pkg>/`；
独立外部插件的源码放在仓库 `ext_plugins/<pkg>/`，**不进入主体注册表**，通过「插件中心 →
本地安装（压缩包）/ GitHub 安装」装入后在 `data/plugins/<key>/` 被自动发现
（随数据卷持久化，Docker 重建镜像不丢）。

**插件有独立版本号，发版与软件主体隔离**：每个 `PlatformSpec` 必须声明 `version`
（完整 semver，如 `1.0.0`），内置插件与外部插件都按 `plugin-<pkg>-v<version>` 标签单独发版，
已部署实例可在插件中心检查更新、一键/自动升级，不必等软件主体发版（见下文「插件独立版本与发版」）。

带 `spec.py` 的外部插件都是进程内 Python 平台插件；系统不提供外部 JS 插件运行时。

两类插件的结构与能力完全一致，只是存放位置与发现方式不同：

| | 内置插件 | 外部插件 |
|---|---|---|
| 位置 | `app/platforms/<pkg>/` | `data/plugins/<key>/` |
| 导入名 | `app.platforms.<pkg>.*` | `plugins.<key>.*`（`DATA_DIR` 在 `sys.path`，命名空间包） |
| 发现 | 注册表硬编码 import | 启动时扫描目录，含 `spec.py` 的一级子目录即插件 |
| 安装 | 插件中心「安装」（= 启用） | 压缩包 / GitHub 装入并自动启用 |
| 卸载 | 从启用清单移除（账号数据保留） | 同左，**并删除插件目录** |
| 更新 | 独立发版 + 插件中心一键升级（`data/plugin_packages/<pkg>/` 覆盖包） | 独立发版（发行索引 `plugin-<key>-v*`）自动/一键升级；没有发行版时 GitHub/zip 直链可「从来源更新」，本地 zip 需重新上传 |

启用清单落盘在 `data/installed_platforms.json`：

- 写入是**原子**的（临时文件写完再替换），不会留下半份 JSON；
- 读取有进程内缓存，按文件的 inode / 修改时间 / 大小命中，别的进程改了文件
  自动失效；
- **读失败绝不当作「没装」**：抛出明确错误让本次操作失败，文件原样保留——
  把读不了当成空清单，下一次保存就会把用户装好的平台全抹掉；
- 内容损坏时把文件挪成 `installed_platforms.json.corrupt-<时间>` 留底，再按
  「未初始化」处理（首次启动按已有账号重建）。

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
    version="1.0.0",                  # 插件独立版本号（必填：完整 semver，与软件主体版本无关）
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
- **凭证刷新只实现 `refresh()`，调用交给基类**：普通请求前用 `ensure_token()`（临期
  才刷），上游明确 401 后用 `refresh_now()`（强制刷一次）。两者都持账号级单飞锁、
  先重读库里最新凭证，并经过「继任者缓存」——刷新成功但落库失败时，下一个请求
  直接接替新凭证，不会把一次性 refreshToken 花第二次（二次消费会被平台判
  `invalid_grant` 并登出账号）。**不要自己调 `client.refresh()`**，那会绕过这三层
  保护；插件反代模块里的 401 重试同理。反代的 `stream_chat`/`collect_chat`
  是 async 路径，刷新本身是同步 HTTP + 落库，必须用 `await asyncio.to_thread(...)`
  放进线程池，直接调用会把整个事件循环冻住（所有并发请求一起卡）。
- **额度解析**：返回结构必须与其它平台同构（`ok/expired/unlimited/remaining/capacity/
  segments[]`），前端额度卡按同一契约渲染；分片到期用 `expires_at`（epoch 秒）。
- **加载容错**：启动扫描时单个插件失败只打印 `[plugins] 加载外部插件 <key> 失败: …`
  并跳过，不影响应用与其它插件；安装期则会**试导入**并给出明确报错。

## PlatformSpec 常用字段速查

```python
PlatformSpec(
    key=..., label=..., version="1.0.0",            # version 必填：插件独立 semver
    aliases=("demo",),                            # 反代路由前缀别名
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

## 插件独立版本与发版（与软件主体隔离）

- **版本号来源**：每个 `PlatformSpec.version` 是插件自己的 semver（必填）。一个平台包目录
  （内置 `app/platforms/<pkg>/` 或独立插件 `ext_plugins/<pkg>/`）的 `spec.py` 里所有
  `PlatformSpec`（含 `EXTRA_SPECS` 的站点）必须声明**同一个版本**；这个版本与软件主体
  `app/version.py` 的 `DEFAULT_VERSION` 完全无关。
- **独立发版**：只改某个插件时，不必递增/发布软件主体版本。改 `spec.py` 版本 →
  提交 → 打标签 `plugin-<pkg>-v<version>` → 推送。`.github/workflows/plugin-release.yml`
  会校验标签版本与包内 spec 版本一致，把对应包目录（内置或 `ext_plugins/<pkg>/`）打成
  `plugin-<pkg>-<version>.zip`，创建 **prerelease** 插件 Release（主体版本检查走
  `/releases/latest`，只看正式版，不会被插件发行版干扰）。本地校验/试打包用
  `python scripts/plugin_release.py check|pack|notes|list`。
- **独立外部插件（不内置主体）**：新增平台优先做成 `ext_plugins/<pkg>/`，钩子统一写
  `plugins.<key>.*`、宿主能力用 `app.*` 绝对导入；打 `plugin-<pkg>-v<version>` 标签即可
  产出可安装 zip，插件中心通过「本地安装 zip / GitHub 子目录 / 发行 zip 直链」装入，主体
  无需发版。`ext_plugins/deveco/` 即此形态范例。
- **在线更新（覆盖包）**：插件中心「检查更新」读取 GitHub Releases 里 `plugin-*` 标签
  （接口可用 `PLUGIN_RELEASES_URL` 覆盖，TTL 见 `PLUGIN_UPDATE_CHECK_TTL`）。一键升级会把
  zip 解到数据卷 `data/plugin_packages/<pkg>/`（状态记录在同目录 `state.json`），
  **不改镜像**；加载时覆盖包版本严格高于软件主体随附版本才生效，按同名包
  `app.platforms.<pkg>` 导入（包内 `app.platforms.<pkg>.*` 钩子路径与相对导入无需改写）。
  已挂载的平台自有路由会在更新后摘旧挂新，钩子/路由无需重启即生效。
- **自动更新（默认开启）**：后台线程按间隔（默认 6 小时，`PLUGIN_AUTO_UPDATE_INTERVAL_HOURS`
  可调）检查插件独立发行版，发现已安装插件有新版本就自动走与手动「更新」相同的升级路径
  （sha256 校验、安装覆盖包、热重挂路由）。管理员可在「设置 → 系统全局 → 插件自动更新」
  关闭（存 meta 表，立即生效；环境变量 `PLUGIN_AUTO_UPDATE=0` 可改首次默认值）。最近一轮
  自动检查/更新的时间、已更新与失败清单记在 meta（`plugin_auto_update_last`）并在设置页展示。
  自动更新覆盖内置包与外部插件：只要发行索引里有对应 `plugin-<pkg>-v*` 版本，外部插件
  （包括本地 zip 安装的）也走同一套自动升级；没有发行版的外部插件仍可手动「从来源更新」。
- **自动退场 / 还原**：软件主体后续发版追平或超过覆盖包版本时，覆盖包在下次加载自动挪到
  `data/plugin_packages/_superseded/` 并失效，不会用旧代码挡住主体新版本；管理员也可在插件
  详情点「还原主体随附版本」立即移除覆盖包。坏覆盖包（版本与索引不符/导入失败）只回退该包
  到主体随附版本，不影响启动与其它插件。
- **外部插件来源记录**：安装到 `data/plugins/<key>/` 时把来源写入
  `data/plugin_sources.json`（本地 zip 文件名 / GitHub 地址或 zip 直链 / 插件发行包）；
  发行索引升级会记录 `release` 来源；GitHub 地址与 zip 直链可在详情「从来源更新」重新
  拉取覆盖安装；没有发行版本地 zip 的只能重新上传新版本覆盖。
- **兼容性**：插件与软件主体共享 `app.*` 宿主接口。插件新版若用到主体新版本才有的接口/
  字段，需要先升级软件主体；纯插件逻辑修复只发插件即可。

## 从 GitHub 安装

插件中心「GitHub 安装」支持三种地址：

- `https://github.com/<owner>/<repo>` —— 取默认分支整仓（spec.py 在仓库根）
- `https://github.com/<owner>/<repo>/tree/<分支>/<子目录>` —— 插件在仓库子目录时
- 任意 `.zip` 直链（含 `releases/latest/download/xxx.zip`）

私有仓库在服务端配置环境变量 `GITHUB_TOKEN`。重复安装同 key 插件 = **升级覆盖**
（目录整体替换，账号数据不动；上一版模块缓存会清掉后重新加载，安装来源记录同步更新）。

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

## 安全与卸载

- 安装插件等于向服务端引入**任意 Python 代码**，两个安装入口均仅限**管理员**；
  系统侧另有护栏：路径穿越/体积上限（zip 20MB、解压 100MB、4000 条目）、key 白名单、
  暂存区试导入（语法错/缺钩子/不可导入模块直接拒绝）。
- 卸载：平台下**全部用户**合计仍有账号时默认 409 拒绝，`force` 会**级联删除全部
  用户**在该平台的账号、签到日志与分组（不可恢复）；外部插件同时删除
  `data/plugins/<key>/` 目录。插件中心与插件市场走**同一条卸载实现**，规则与
  提示一致（前端被拒时会询问是否强制）。
- 平台自有路由安装后立即挂载；卸载后路由虽保留到重启，但统一依赖会检查启用
  清单并返回 404，已卸载插件不会继续对外提供服务。插件市场、插件中心与外部插件
  安装共用同一条收尾路径：挂载自有路由并同步所有用户的规则聚合路由入口。

> 插件市场与插件中心的入口、API、数据布局与清理规则，见
> [plugin-market.md](plugin-market.md)。
