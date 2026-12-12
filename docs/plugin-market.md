# 插件市场与三方插件接入

插件市场不只是目录：**装好的三方插件会变成平台**，与本仓库
`app/platforms/*` 的插件共用同一套管理/使用路径。

1. **目录层（统一）**：本仓库平台、Magpie / OpenCode 社区包、Agent2Providers
   WASM 插件都归一成一份清单（manifest），统一展示来源、版本、provider、能力、
   权限与兼容性。
2. **平台层（统一）**：每个 provider → 一个平台（`magpie-<provider>` /
   `wasm-<provider>`）。它们出现在同一份 `/api/platforms/meta`、插件中心、
   账号树、添加账号下拉、额度卡与反代前缀里，账号表的 `platform` 字段就是这些 key。
3. **执行层（各自，但都在本机）**：本仓库平台在 Python 进程内跑；Magpie 在
   Bun/Node sidecar 里跑；Agent2Providers 的 WASM 包在本仓库自研 `host.mjs`
   里跑。**不连接任何外部 Agent2API 进程。**
4. **控制面（统一）**：运行时适配收敛在 `app/plugin_runtime/`，两个 sidecar
   共用 `sidecar.py`（进程/健康/请求）、`bridge.py`（额度/签到/反代）与
   `dynamic.py`（provider → PlatformSpec）；市场只按 `runtime` 分派适配器。

```
目录源                         统一 manifest               执行 / 平台映射
─────────────────────────    ───────────────────────    ─────────────────────────
app/platforms/*（本仓库）  →  native-python            →  Python 进程内导入
magpie-community/plugins    →  magpie                   →  Bun/Node sidecar
GitHub topic:magpie-plugin  →  magpie                   →  同上（安装时读 package.json）
Agent2Providers WASM        →  wasm                     →  自研 wasm/runtime.py + host.mjs

平台映射：
Magpie provider       ──► magpie-<provider>   （一个 provider 一个平台，可多账号）
Agent2Providers WASM  ──► wasm-<provider>     （一个 provider 一个平台，可多账号）
```

> **平台粒度一律是 provider，不是「一个插件」。** 一个插件里有多个 provider，
> 就注册出多个平台；账号树因此按 provider 分组。
>
> 上游插件系统（Agent2API/Magpie）发版后的维护流程——能力表更新、ABI/签名升级、
> 目录协议适配、夹具换版与回归清单——见
> [plugin-system-maintenance.md](plugin-system-maintenance.md)。

## 三方插件如何变成平台

| 能力 | Magpie | WASM |
|---|---|---|
| 平台 key | `magpie-<provider>` | `wasm-<provider>` |
| 启用清单 | `installed_platforms.json` 的 `magpie-*` | 同文件的 `wasm-*` |
| 添加账号 | 插件声明的 `auth.methods`（API Key / OAuth / 验证码），页面动态渲染 | 粘贴插件原生凭证（`auth.type=wasm`），保存前经 `/api/wasm/platforms/<key>/probe` 校验 |
| 额度 | `auth.usage` → 统一额度结构 | `usage.query` → 统一额度结构 |
| 签到 / 领取 | `auth.checkin`（插件支持时） | `checkin.claim`（每日签到）；`claims` 能力位为真时另给「领取」入口（插件 `claim`） |
| 模型 | `provider.models` | `models.list` |
| 反代 | sidecar `/v1`，模型 `<provider>/<model>` | 自研 wasm 宿主 `/v1`，模型 `<provider>/<model>` |
| 启停/卸载 | 插件市场条目（有账号时拒绝） | 插件市场条目（有账号时拒绝） |

### 备份往返（两类插件平台）

动态平台的凭证是运行时私有结构，装不进 9router 的 `accessToken + refreshToken`
固定形状：

- **Magpie**：`magpieProvider` / `magpieAccount` / `magpieAuth` / `magpieUid`
- **WASM**：`wasmProvider` / `wasmAccount` / `wasmSecret`

按 `accessToken` 分支导入会把 Magpie 凭证改写成 trae 形状（`magpieProvider` 全丢，
多出 `userId`/`refreshToken`/`screenName`）、把 WASM 的 `wasm*` 字段冲掉。因此
往返规则统一为：**完整凭证原样进 `wcCredentials`**，9router 标准字段只做兼容
占位（`accessToken` 取该运行时的主令牌）。

这条规则由 `PlatformSpec.backup_export/import/bare/guess` 钩子声明
（`app/plugin_runtime/backup.py`），`backup_service` 按钩子分派、不再按平台名
硬编码。钩子缺失时回退到内置平台的固定分支。**只用 `providerConnections`（丢掉
`wcCheckin` 原生段）也必须无损还原**，这是被 `tests/test_plugin_backup.py` 锁死的
数据正确性契约。

## 为什么不是“一个 SDK 跑两种插件”

- **本仓库平台**是 Python 包（`PlatformSpec` + 钩子），只能进程内跑。
- **Magpie 插件**是 OpenCode 的 ESM JS 包，需要宿主注入 `client` / `magpie` /
  `$` 并按钩子调用；Python 进程不执行 JS，所以必须 sidecar。
- **Agent2Providers 的 provider 插件**是 WASM 包（`agent2api.call/read` ABI）。
  本系统用**自研的 `plugin_runtime/wasm/host.mjs`** 加载并执行它们，不内嵌、也不连接官方
  Agent2API 进程；native 二进制包不在自研宿主的能力范围内，市场如实标不可安装。
- **Agent2API 的“脚本插件”** 其实就是 Magpie 包（它自己写了一个 Bun 宿主加载
  Magpie 包）。因此本市场不重复拉一份脚本目录：Magpie 源已经覆盖。

## 目录源与配置

| 源 | 默认地址 | 说明 |
|---|---|---|
| 本仓库 | `app/platforms/*` | 安装 = 写启用清单；代码随仓库分发 |
| Magpie 分发 | `https://raw.githubusercontent.com/magpie-community/plugins/dist/index.json` | `tgz` + `sha512`；失败回退 Agent2API CDN 镜像 |
| Magpie registry | `.../plugins/main/registry.json` | provider、官方/推荐标记、多语言简介 |
| GitHub | `topic:magpie-plugin` | 第三方包；安装时下载 zipball 并读取 `package.json` |
| npm | `https://registry.npmjs.org`（`PLUGIN_MARKET_NPM_REGISTRY`） | 只在 npm 发布、没进分发索引的提供商包；取精简元数据里的 tarball + `sha512` |
| Agent2Providers | 官方 CDN `catalog.json` | 只下载 `*-wasm32-unknown-unknown.zip`，落进本机数据卷由自研 wasm 宿主执行 |

相关环境变量（均有默认值）：

```bash
PLUGIN_MARKET_DIR=...                 # 默认 DATA_DIR/plugin_market
PLUGIN_MARKET_CACHE_TTL=21600         # 目录缓存秒数
PLUGIN_MARKET_MAGPIE_INDEX=...
PLUGIN_MARKET_MAGPIE_REGISTRY=...
PLUGIN_MARKET_MAGPIE_INDEX_FALLBACK=...
PLUGIN_MARKET_MAGPIE_REGISTRY_FALLBACK=...
PLUGIN_MARKET_MAGPIE_DIST_BASE=...
PLUGIN_MARKET_GITHUB_ENABLED=1
PLUGIN_MARKET_GITHUB_TOPIC=magpie-plugin
PLUGIN_MARKET_NPM_REGISTRY=https://registry.npmjs.org   # 可指向自建镜像
GITHUB_TOKEN=...                      # 可选：放宽 GitHub API 限流 / 私有仓库；只发给 GitHub 自家域名
PLUGIN_PACKAGE_MAX=20971520          # 压缩包本体上限（三类插件共用）
PLUGIN_UNPACK_MAX=104857600          # 解压后总量上限
PLUGIN_MAX_ENTRIES=4000              # 归档条目数上限
PLUGIN_DOWNLOAD_MAX=52428800         # 单次下载上限
PLUGIN_AUTOUPDATE_INTERVAL_HOURS=6   # 后台自动更新检查间隔（0 = 关闭线程）
```

目录抓取失败不会阻塞页面：优先 TTL 缓存，失败回退旧缓存并在页面给出 warning。
本地已装但目录源下架的包仍会显示，可直接卸载。

动态插件平台（`magpie-*` / `wasm-*`）**不会**再伪装成
`native:<key>` 出现在本仓库目录里——市场已有各自来源的条目，重复一条只会
让用户把同一平台装/卸两次（`sources.native_entries()` 按 `spec.extra.pluginRuntime`
过滤）。插件中心对这些平台只读展示，「插件Id」统一取 `spec.extra.pluginId`。

## 安装与安全

- 只接受 `https`，且下载域名在白名单内（GitHub、npm、Magpie/Agent2API CDN）；
  重定向**逐跳**重新校验域名，`GITHUB_TOKEN` 只发给 `github.com` 及其子域
  （落到 raw / CDN / npm 的跳转不带令牌）。正文流式读取并限长。
- 完整性值：
  - Magpie 分发包 / npm 包**必须**带 `sha512-...` 且逐字节匹配，缺了就拒绝
    安装——这两类包没有签名，完整性值是唯一的来源保证；
  - WASM 发行包若目录给了 `sha256:`，下载后先验再解包；
  - GitHub 三方包没有完整性值可用，如实登记为「未校验」。
- 分发索引的包下不来（例如 GitHub raw 被网络重置）时，安装器会改从 npm 取
  **同名同版本**的包，但必须 **sha512 与索引完全一致**才认：换的只是下载源，
  校验的锚不变；对不上就如实报告原始的下载失败。
- WASM 清单校验（`plugin_runtime/wasm/capabilities.py`，规则对齐官方
  `plugin_host`）：协议版本、唯一入口/提供商、abi、能力是否在官方清单内、
  能力依赖、成对声明（`account_origin` / `managed_login` / `desktop_launch`）、
  资源与域名上限。任一不满足直接拒绝，信息可直接展示给用户。
- WASM 签名三态：**验证过**（官方 Ed25519，公钥随发版更新）/ **未签名**
  （允许安装并如实登记）/ **验不过**（一律拒绝）。只看 sha256 只能证明
  「下载没坏」，证不了「是谁发的」。
- tar/zip 解压拒绝绝对路径、`..`、符号链接/硬链接、设备文件；有包体大小、
  解压总量与条目数上限。
- 安装期**不执行插件代码**；启用后由 sidecar 加载。安装/启停/卸载仅限管理员。
- 权限列表按包描述推断（`network` 恒有；`browser`、`local-process`、
  `filesystem`、`desktop-credentials`、`websocket` 命中关键字才追加），页面标注
  “按包描述推断”，不是沙箱声明。WASM 的**兼容性**不是推断：见下文「兼容性实算」。

## 自动更新

已安装的 **Magpie**（含 GitHub 来源三方包）与 **Agent2Providers WASM** 插件
默认自动更新。设置页「系统全局」里有两套系统各自独立的开关，可分别关闭。

- 后台启动约 1 分钟后首检，之后按 `PLUGIN_AUTOUPDATE_INTERVAL_HOURS`
  （默认 6 小时）周期检查；配成 `0` 只关闭后台线程，手动更新/AI 页面按钮不受影响。
- 某轮出现更新失败或目录抓取告警时，下一轮间隔自动缩短（30 分钟起逐轮翻倍，
  封顶为正常间隔），恢复正常后回到默认周期——避免坏网络下每轮都空跑。
- 只处理「已安装 + 目录检测到新版本 + 当前可安装」的插件；本仓库平台随应用升级，
  不参与市场自动更新。
- 「有新版本」的判定：Magpie / WASM 按语义版本比较（支持 `1.2.3 > 1.2.3-beta.1`），
  版本号没变但发行内容完整性值（Magpie sha512 / WASM sha256）变了也算有新版本；
  GitHub 三方包按仓库最新 `pushed_at` 判断，避免用日期和包内语义版本硬比。
- GitHub 三方包除 topic 榜单外，还按**已装清单逐仓库直查** API，跌出榜单前 30
  的包也能检测到更新。
- 每轮检测结果（逐插件「已更新 / 失败 / 跳过（含原因）」+ 目录告警）落盘
  `autoupdate-report.json`，设置页展示并可「立即检查更新」。
- 更新失败保留旧版本并继续下一个；已停用的插件更新后仍保持停用，账号数据不受影响。

落盘布局：

```
DATA_DIR/plugin_market/
├── registry.json              # 已装 Magpie/GitHub 包（版本 / 路径 / provider / 启用状态）
├── gateway.json               # sidecar 端口、网关 Key、插件清单
├── provider_options.json      # provider 开关（free_first 等，sidecar 写）
├── magpie/auth.json           # provider 鉴权（API Key / OAuth 回调结果，运行时执行缓存）
├── magpie/plugins/<safe>/     # 解压后的包
├── cache/*.json               # 目录缓存
├── autoupdate-report.json     # 最近一轮自动更新报告（逐插件结果 + 目录告警）
└── magpie-runtime.log         # sidecar 日志
```

WASM 宿主的落盘（`DATA_DIR/plugin_market/wasm/`）见下文「WASM 插件宿主」。

## Magpie sidecar

启动：优先 `node`（≥ 18），其次 `bun`（Windows 上 npm 的 `bun.CMD` 不能直接
CreateProcess，必要时用 `MAGPIE_RUNTIME_BIN` 指到 `bun.exe`）。有已启用插件时，
应用启动会后台拉起；也可在插件中心手动启动/重载/停止。

```bash
MAGPIE_RUNTIME_PORT=18765
MAGPIE_RUNTIME_AUTOSTART=1
MAGPIE_RUNTIME_BIN=            # 留空自动找 node / bun
```

### 支持的钩子（子集）

| 插件钩子 | 状态 | 说明 |
|---|---|---|
| `config(cfg)` | ✅ | 读取 provider 名称、`npm`、`api`、静态模型 |
| `provider.models(provider, {auth})` | ✅ | 动态模型；失败回退静态表。返回对象的值可带 `name`（显示名）与 `rate`（消耗倍率），经 sidecar 透传到 `/v1/models` 与管理页「可用模型」块 |
| `auth.provider` / `auth.methods` | ✅ | `api` 与 `oauth` 两类方式 |
| `auth.refresh(auth)` / `auth.refreshLead` | ✅ | 到期前主动续期并写回（21/40 个社区包声明） |
| `auth.loader(getAuth, provider)` | ✅ | 返回 `baseURL/apiKey/fetch`，对话经它发上游 |
| `chat.headers(input, output)` | ✅ | 把 `x-session-id` 等请求头补上 |
| `auth.usage(getAuth, provider)` | ✅ | 页面「用量」按钮返回原始结构 |
| `auth.checkin(getAuth)` | ✅ | 页面「签到」按钮返回原始结构 |
| `auth.options` / `auth.icon` | ✅ | provider 开关（`free_first` 等）与图标；开关默认值语义见下 |
| `input.magpie`（`option` / `options` / `account` / `load` / `usage`） | ✅ | 与官方 `pluginEnvironment` 同语义，见下 |
| `chat.params` / `tool` / `event` | ❌ | 未实现，市场标“部分支持” |
| 浏览器控制 / 本地进程 / WebSocket / 桌面凭据 | ❌ | 宿主刻意不提供，调用即失败 |

### 鉴权续期

插件声明 `auth.refresh` 与 `auth.refreshLead` 时，宿主在**每次使用凭证之前**
（模型 / 对话 / 额度 / 签到四条路径）检查：`auth.type === "oauth"` 且
`expires` 落在 `refreshLead` 之内，就调用 `refresh(auth, providerId)`，把返回的
**变更字段**合并回原凭证并写盘。`expires` 为 0/缺失表示「不知道到期时间」，
不主动续；未声明 `refreshLead` 时按 5 分钟提前量。续期失败只记日志，不吞错——
上层拿到旧凭证继续尝试，真被上游拒绝时按 `session_dead` 处理。

没有这一层时，插件声明的 `refresh` 永远不会被调用，token 一过期就只能重新登录。

### 鉴权

- **API Key**：页面选 `type=api` 的方式，填 Key 与 prompts（如 `site`），保存为
  `{type:"api", key, metadata:{...}}`。
- **OAuth**：页面选 `type=oauth` 的方式，调用插件的 `authorize(inputs)`，拿到
  登录 URL 后轮询回调；成功后保存为 `{type:"oauth", refresh, access, ...}`。
  插件里 `client.auth.set(...)` 的刷新也会写回 `magpie/auth.json`。
- **验证码 / 粘贴回调**：`authorize` 返回 `method:"code"` 时（autoclaw、loomy
  的短信验证码，raccoon 的粘贴回调），流程停在 pending，页面显示输入框；
  提交后走 `POST /api/oauth/<flow>/code`，由插件 `callback(code)` 完成登录。
  一次提交即消费该 callback，连点不会让插件收到两次。
- 鉴权每个 provider 一份，存在本机；页面只显示是否已鉴权/账号名，不回显完整 Key。
- **provider 开关**：插件声明 `auth.options`（如 ZCode 的 `free_first`）时，
  插件中心的 provider 行会渲染成开关。语义与官方宿主一致：
  - 开关**生效值** = 用户设过的布尔值，否则取插件声明的 `default`；
    **没写 `default: true` 的开关默认是关**（不是「只要不是 false 就算开」）。
    声明的 key 先规范化：非法 key / 没 label / 重复的项直接丢弃，最多 16 个。
  - 接口回的每项都带 `on`（当前生效值）：前端勾选状态直接用它，不自己猜默认。
  - 写入只接受**声明过的 key + 布尔值**，值落 `provider_options.json`；
    插件在**每次请求**里通过 `magpie.options(id)` 读取，改完立即生效（不必重启
    sidecar），同时作废模型目录缓存（开关可能改变可用模型）。
  - `magpie.account(id)`：在某个 provider 的调用上下文里返回当前账号；
    `magpie.load(id, {...})` 上报模型负载（0–10000，`null` = 未知，非数值丢弃），
    宿主把它附在该 provider 的模型清单上（5 分钟内有效，与官方同）；
    `magpie.usage(id, {...})` 校验后记一条日志（用量统计归各自的平台层）。
- **鉴权即账号**：插件市场的鉴权成功后，后端会立即把该 provider 的授权槽位
  落成 `magpie-<provider>` 平台账号（同一 uid 幂等更新），账号树不需要再点
  「建账号」。**账号以数据库为准**：`magpie/auth.json` 只是运行时的执行缓存与
  历史授权来源，不再在启动/打开页面时后台全量扫描；用户删除账号后不会被复活，
  只有显式重新鉴权、安装/启用插件或点「建账号」才会重建。

### 网关接口

sidecar 只监听 `127.0.0.1`，除 `/health` 外都要 `Authorization: Bearer <gateway key>`：

```
GET  /health
GET  /api/providers
GET  /api/providers/:id/models
GET  /api/providers/:id/options          provider 开关与当前值
POST /api/providers/:id/options          {options} 写入（只接受插件声明的 key）
POST /api/auth/:id                       {auth}
POST /api/auth/:id/method                {index, inputs}
GET  /api/oauth/:flow                    含 acceptsCode / method
POST /api/oauth/:flow/code               {code} 提交验证码或回调链接
POST /api/usage/:id
POST /api/checkin/:id
POST /shutdown
GET  /v1/models
POST /v1/chat/completions
```

`/v1/models` 返回 `<provider>/<model>`；`/v1/chat/completions` 接受同名模型，
按 `npm` / `api` 判断 Anthropic Messages 或 OpenAI Chat，并在需要时做双向转换
（Anthropic 流式 → OpenAI SSE）。

### 接入既有反代

主路径是**平台映射**：启用（install）Magpie 插件后，每个 provider 自动成为
`magpie-<provider>` 平台，模型出现在 `/v1/models`，形如
`magpie-<provider>/<model>`；对话走既有账号池、冷却、日志与聚合路由。

插件中心的「接入反代」是另一条可选的**整栈入口**：

1. 启动 sidecar；
2. 创建一个自定义提供商 `Magpie Runtime`（slug `magpie-runtime`），
   baseUrl = `http://127.0.0.1:<port>/v1`，网关 Key 作为账号 API Key；
3. 模型形如 `magpie-runtime/zcode/GLM-5.3`，适合一次暴露运行时里全部 provider。
   若只想要单个 provider，直接用上面的 `magpie-*` 平台即可，无需这层。

Gateway Key 不返回前端；管理面需要它，因此也保存在服务端
`data/plugin_market/gateway.json` 的 `key` 字段里，对外响应会剔除。

## WASM 插件宿主（自研兼容层）

本仓库自己实现一个 Agent2API WASM 插件宿主：插件包由我们加载、宿主方法由我们
实现，**不要求跑 Agent2API**，也不占用它的 3065 端口。它不是「连别人的进程」，
而是和 Magpie sidecar 并列的第二个本地执行层。

```
本系统（平台/账号/签到/额度/反代）
   ↓ PlatformSpec + WasmClient（抽象层）
plugin_runtime/wasm/runtime.py → plugin_runtime/wasm/host.mjs（我们写的兼容实现层）
   ↓ Agent2API WASM ABI
第三方 .wasm 插件（官方 Agent2Providers 发行包）
```

在插件中心里，这三种运行时是并列的：**本仓库平台**（Python 进程内）、
**Magpie sidecar**（JS 包）、**自研 WASM 宿主**（wasm 包）。三者的安装、
启用、停用、卸载、平台映射、账号树、额度卡、反代前缀完全同一套入口。

> 旧路线「内嵌一个包装官方 Rust 内核的兼容宿主」已废弃并删除：
> 它依赖 `三方项目参考/Agent2API-latest` 与官方 crate，与「兼容插件系统
> 而不是依赖它」的目标相反，且从未构建成功。

### ABI 与执行模型

插件是 `wasm32-unknown-unknown` 模块，只 import 两个函数、export 五个符号：

| 方向 | 名称 | 语义 |
| --- | --- | --- |
| import | `agent2api.call(ptr, len) -> i32` | 宿主处理 JSON-RPC，返回**应答字节数**（应答先暂存在宿主） |
| import | `agent2api.read(dst, cap) -> i32` | 插件把暂存的应答拷进自己的内存，返回实际长度 |
| export | `a2a_abi_version` | 必须等于 1 |
| export | `a2a_alloc` / `memory` | 分配请求缓冲区 |
| export | `a2a_call(ptr, len) -> i64` | 打包返回 `ptr \| len<<32` |
| export | `a2a_message_limit` | 单条消息上限 |

`call` 是**同步** import，而宿主侧要做 HTTP / 读盘。所以 `plugin_runtime/wasm/host.mjs`
用 `Worker` + `SharedArrayBuffer` + `Atomics.wait` 搭桥：worker 线程里阻塞
在 `Atomics.wait`，主线程做异步活，完成后 `Atomics.notify` 把应答交回。
`read` 必须在 `call` 返回后由插件自己调用——宿主不能在 `call` 里再调
`a2a_alloc`，那会在插件自己的调用栈中途改堆。

应答信封必须是 `{result: ...}` 或 `{error: {...}}`；裸值会让插件报
「主程序缺少调用结果」。`id` 只在插件带了 `id` 时回填，`id: 0` 是通知保留位。

### 宿主语义要点（多账号正确性）

这几条不修会让“账号、额度、签到”读到错误的对象，优先于任何功能：

- **当前账号**：`invoke` 的 `params.account` 是本次调用的账号上下文。插件内部
  常发无参调用（`account.get {}` / `store.get {}` / `state.*` / `ledger.*` /
  `catalog.get` / `lock.acquire`），宿主必须按本次账号解析，而不是永远回
  字面上的 `"default"` 槽位；否则多账号额度/签到全落到同一个账号。`WasmClient`
  在每次 `invoke` 时都带上 `account=<wasmAccount>`，与这条对齐。
- **HTTP 白名单按完整 origin 比较**：`wasm.json.origins` 存的是完整 URL
  （`https://host[:port]`），宿主拿裸 hostname 比会全部拒绝；比较时校验
  `scheme + host + port`，禁止 userinfo/hash，兼容裸 hostname 与 `*.` 通配。
- **状态分命名空间**：`state.*` 按官方 `{key, scope, conversation}` 组织，
  `scope` 支持 `account` / `conversation` / `login`；不同账号、不同作用域、
  不同 key 互不覆盖。
- **账号锁返回唯一 id**：`lock.acquire` 回 `lock-<uuid>`，插件（Rust SDK 的
  `AccountLock` Drop）再用这个 id 调 `lock.release`。不能回固定的 `"account"`
  ——那样 release 匹配不到 owner，锁永远不释放，下一次签到 / 续期 / 模型刷新
  会全部排队到超时。调用结束、调用超时或 worker 退出时，宿主还会兜底释放该次
  调用仍持有的锁。
- **每次 invoke 有硬期限**：单次插件调用 60s；超时后会**真正终止该 provider 的
  worker**并按需重拉，而不是只丢弃 Promise（只丢 Promise 会让卡住的 wasm 继续
  占着串行队列与账号锁）。插件没显式传 `timeout_ms` 的 `http.open` 默认 25s
  上限，避免一个不回包的上游请求拖满整个调用期限。
- **账号委托来源按账号生成 URL**：声明了 `wasm.json.account_origin` 的插件
  （如 OfficeAce）额度/签到走 `http.open_account`，请求里只有
  `method/path/headers/body`，**不能带 URL**。宿主从当前账号 secret 的来源字段
  取基址，校验 HTTPS、443、域名后缀、基础路径与插件声明的精确方法/路径，
  再解析并固定公网地址出站；插件既不能访问别人的账号来源，也不能借这个入口
  打本机/私网。缺少来源字段时回 `account_origin_authorization_required`，
  前端据此提示「重新登录或导入账号」，而不是笼统的网关失败。
- **对话走 `conversation`，不是一次性 `chat`**：OfficeAce 等 Agent2Providers
  插件用 `conversation` + `stream.head` / `stream.chunk` 输出 OpenAI chat SSE。
  上游仍是 OpenAI Chat SSE 时，插件通过 `protocol.open|push|close` 做字节级透传
  与分帧校验；宿主提供这三个句柄（`chat` 协议原样返回，不复制协议转换树），
  缺了它们插件会在发上游请求前直接报 `protocol.open` unsupported。宿主直接把
  分片写进下游响应，等待上游首帧期间每 15s 发 SSE 注释保活；插件只支持 `chat`
  （完整 JSON）时再转换成一帧 delta。`conversation` 的单次调用期限是 1 小时，
  上游 HTTP 期限 15 分钟。
- **WASM 果办的开通走内置控制面**：插件 `subscription.ensure` 会先签云端新增的
  OfficeAce 隐私声明，当前网关对 `POST /v1/agreement` 回
  `AgentArts.00000126 验证服务声明错误`，整条开通被卡在签署阶段。官方
  Agent2API 的 `officeclaw` 声明已生效，直接提交零元订单即可；WASM 账号因此
  复用内置 `OfficeAceClient` / `activation` 做预览和开通，续期结果写回
  `wasmSecret`，对话与模型目录仍走插件。
- **模型目录要调 `models.refresh`**：插件的 `models.list` 只读账号缓存，真正
  拉远端目录的是 `models.refresh`。没有静态默认模型的插件（OfficeAce）只调
  `models.list` 会永远得到空清单；`WasmClient.fetch_models` 先 refresh，失败
  再回退 list，并把「套餐未开通 / 零积分」这类业务原因原样展示。

### 实现的能力边界

实现的是**核心 ABI 子集**，覆盖模型/额度/签到/账号这条主链路：

- 生命周期：`init` / `ping` / `shutdown` / `provider.info`
- 账号：`account.get|list|update|view|normalize|identity`、`store.*`
- 模型：`models.list|refresh`、`catalog.get`（账号级目录缓存）
- 对话：`conversation`、`chat`（一次性 JSON 回退）、`stream.head|chunk`
  （插件把 OpenAI chat SSE 写给宿主，宿主直通下游）、
  `protocol.open|push|close`（`chat` 协议 SSE 字节透传与句柄归属校验）
- 额度与签到：`usage.query`、`checkin.claim`、`claim`、`claim.status`
- token：`token.ensure|refresh|expiring`
- 存储与状态：`state.get` / `state.compare_exchange`（**官方信封**：
  `{revision, schema, value, compatible[, expires_at]}`）、`settings.*`、
  `ledger.get|put`（兼容旧名 `store.ledger_*`）
- 基础设施：`http.open|read|close`（按插件 `origins` 做域名白名单）、
  `http.open_account`（账号委托来源，URL 由宿主按 `account_origin` 生成）、
  `clock.*`、`random.bytes`、`lock.acquire|release`、`log`、`notify`、
  `runtime.platform|architecture`

**明确不实现**（统一回 `unsupported`）：读本机凭据（`desktop.credentials.*`）、
拉本机进程（`desktop.launch.*`）、一次性协议互转（`protocol.request`，流式
`protocol.open|push|close` 已实现）、
`verification.lease.*`、`resource.*`、`ws.*`、`native.call`、
`managed_task.*`、短信验证码（`login.sms.*`）、豆包任务领奖
（`claim.doubao.tasks`，官方也只允许「本次原调用」进入）。

需要这些能力的插件仍能装载、能读模型、能查额度；只是点到那几个功能时
返回明确的不支持原因，而不是崩掉。

### 插件目录与安装

```
data/plugin_market/wasm/
  plugins.json         已装插件登记（id/provider/label/version/wasmPath/enabled）
  plugins/<id>/        插件包（pack.json + wasm.json + *.wasm + assets）
  gateway.json         宿主端口与访问 Key
  accounts.json        插件账号凭证
  state.json           账号级状态（含模型目录缓存）
  settings.json        插件设置
  ledger.json          插件台账
  wasm-runtime.log     宿主日志
```

三种安装方式：

1. **插件市场直接安装（推荐）**：市场里筛选来源 `Agent2Providers`，点「安装」。
   目录来自官方 CDN（`PLUGIN_MARKET_AGENT2PROVIDERS_INDEX`），只下载
   `*-wasm32-unknown-unknown.zip` 发行包，落进我们自己的数据卷。**不读
   `~/.agent2api`、不连 3065、不要求本机有 Agent2API。** 装完即出现在
   「已安装」，可像 Magpie 包一样停用/卸载。
2. **导入本机官方插件**（运行环境页）：扫 `~/.agent2api/plugins` 把官方包
   复制进来。适合已经有 Agent2API 的场景；复制后同样由**我们的**宿主执行。
3. **本地 zip**（运行环境页）：按 `pack.json` 定位包根（注意不是 Magpie 的
   `package.json`），兼容「zip 直接是包」与「外面套一层目录」。

**首次启动会自动采纳本机官方插件库**：登记表为空且 `~/.agent2api/plugins`
存在时，启动过程会把那里的 wasm 包复制一份进来（只做一次，记在
`plugins.json` 的 `localAdopted`），然后才登记平台、拉起宿主。没有这一步，
新装一份本系统的登记表是空的，宿主会按设计拒绝启动——这就是「装了插件却
一直无法启动」的根因。用户之后卸掉的插件不会被下次启动复活；「导入本机官方
插件」按钮仍可随时补装缺失的包（忽略那次记账）。

> 宿主的健康检查会带回 `configHash`：运行中的 sidecar 若不是当前这份插件集
> （例如换了插件后旧进程还在端口上），下一次「启动 / 自动启动」会识别并重启，
> 不会出现「插件装了但没生效」。

卸载直接删目录并摘掉平台；**还有账号时拒绝**（见下文「卸载与停用只有一条路径」）。

目录里除提供商（`agent` / `web`）还并列着 **本机采集插件**（`local_collector`）
与**定时任务脚本插件**（`scheduled_task`）：它们也叫 wasm32、也带发行包，但
本系统不执行。市场按 `category` 分流，条目仍在、如实标「不支持」并说清是哪一类
（采集插件读本机 IDE 的用量库、脚本插件跑在官方沙箱里），不会被静默跳过，也
不会被当成「坏包」。未知类别整条丢弃（与官方同口径）。导入本机插件库时同样
逐个说明：不支持的进 `unsupported`，清单有问题的进 `failed`。

### 兼容性实算

WASM 条目的「完整支持 / 部分支持 / 本地不支持」不是按描述猜的，而是**按插件
自己声明的宿主能力算**：

- 目录里的发行包地址不会变，所以按地址缓存每个包的 `wasm.json`，只为新出现
  的版本再读一次；只读包里那几 KB，不整包下载（HTTP Range 分段读取，服务器
  不支持分段才回退整包）。
- 插件声明了本宿主没实现的能力 → 「部分支持」，说明里列出缺哪些；全部实现 →
  「完整支持」；声明了**官方清单里都没有**的能力 → 「本地不支持」且禁止安装
  （说明「请先更新插件或升级本系统」）。
- 读不到清单时仍可安装，但如实标「兼容性待分析」，不冒充完整支持。
- 本机宿主实际实现了哪些能力，唯一依据是 `plugin_runtime/wasm/capabilities.json`
  （能力表、方法权限、依赖、已下线项、资源上限都在这一份里，Python 与
  `host.mjs` 共用）。宿主侧按它做权限闸：插件没声明的能力 → `forbidden`；
  声明了但本宿主不提供 → `unsupported`；参数本身也是能力（`http.open` 带
  `timeout_ms` 要有 `http.timeout.v1`）。

跨盘导入（`C:` → `D:`）会先在数据卷内 staging 复制再原子落位：`os.replace`
跨盘会抛 `WinError 17`。

### 平台映射

每个装好且启用的 provider → 一个 `wasm-<provider>` 平台，与本仓库平台同源：
账号树、添加账号、额度卡、`/v1/models` 前缀 `wasm-<provider>/<model>`、
反代日志与聚合路由全部复用既有代码。

- **签到能力**取自插件握手申报的 `checkin` 能力位（`info.checkin.daily`），
  不是硬编码。zcode 已停掉每日签到、autoclaw 仍有，两者装在一起时
  `hasCheckin` 会正确分开。运行时没起时保守显示 False——宁可不给入口，
  也不给一个点了没反应的按钮。
- **领取能力**取自插件的 `claims` 能力位，映射到平台 `extra.claims`。为真时
  账号行会多一个「领取」按钮，走 `POST /api/accounts/<aid>/claim` → 客户端的
  `run_claim()`（WASM 客户端调用插件的 `claim` 方法；插件未实现时回退到
  `checkin.claim`）。它与每日签到是两条通道：zcode 的每日签到已下架，但活动
  套餐仍可领——过去因为没有入口，前端只能显示成「签到不可用」。
- 鉴权面板由插件声明的 `login_methods` 驱动（`auth.type=wasm`）：网页登录
  （`kind:"browser"`）、凭据/Token/Cookie（`kind:"token"`）分开渲染；也可以
  直接粘贴插件原生凭据作为兜底。保存前统一交给插件的 `account.normalize`
  校验并产出可入库的 `secret`（裸 Token / 整段 Cookie 按原文提交，不强行包成
  对象）。凭证整份进 `wasmSecret`，`wasmProvider` / `wasmAccount` 槽位由后端
  `_decorate_platform_credentials` 统一补齐。重新鉴权沿用原 `wasmAccount`
  槽位，不会新建账号。
- 登录流程入口（`/api/wasm/platforms/<key>/login/*`）：`start` 由**主程序**
  分配流程标识（官方口径：交互式登录必须使用主程序分配的流程标识），把插件
  返回的授权地址 / 轮询间隔 / 回调形态归一后交给前端；`poll` 按插件声明的
  间隔轮询，`done` 时带回 `secret`；回调型流程用 `callback` 提交粘贴的完整
  回调链接；`cancel` 在关闭弹窗时回收。
- **托管网页登录**（`provider.managedLogin`，目前是 trae）：插件把 PKCE、
  设备密钥、回环回调与**一次换码**全部委托给宿主，并要求主程序分配
  `managed_` 前缀的流程标识与配套 `interaction`。宿主实现了通用层
  （`login.context` / `login.step.publish` / `login.input.take`）和 trae 适配层
  （`login.trae.context.prepare` / `login.trae.exchange`）：`prepare` 生成
  P-256 设备密钥、PKCE(S256)、授权地址，并起一个只监听 `127.0.0.1` 的临时
  回环服务接收 `?code=…`；浏览器自动跳回时，轮询侧发现宿主已取到码，才调一次
  插件 `login.callback` 触发换码，换到的凭据要求本轮 `GetUserInfo` 给出真实
  UID（插件明确拒绝拿回调字段或 `unknown` 占位）。服务器部署时浏览器不在本机、
  回环跳不回来，界面会保留「粘贴完整回调链接」的兜底入口。
- **回调里的授权码不止 `code` 一种写法**。官方宿主的别名表是
  `authCode` / `auth_code` / `AuthCode` / `Token` / `AuthorizationCode` / `Code`，
  并且支持把整份结果打包在 `authCodeInfo`（`auth_code_info` / `AuthCodeInfo`）里
  当 JSON 传。Trae 的网页授权页正是后者，跳回地址形如
  `…/authorize?isRedirect=true&scope=…&authCodeInfo={"AuthCode":"…"}`；只认
  `?code=` 会得到「没有授权码」的误报。宿主对这三种形态（完整链接 / query 串 /
  裸 JSON）都会递归取码。
- 托管流程的信封是另一套形状：`login.start` 必须**恰好** 8 个键
  （`provider` / `flow` / `account` / `method` / `payload` / `interaction` /
  `proxy`），`payload.methodIndex` 与托管上下文一致；`poll` / `callback` 的
  `payload` 必须是 `null`，授权码只进宿主。普通插件仍用最小的
  `{methodIndex, flow}`，两者混用会让插件直接判非法。

### 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WASM_RUNTIME_PORT` | `18766` | 宿主监听端口（仅回环） |
| `WASM_RUNTIME_AUTOSTART` | `1` | 启动应用时自动拉起宿主 |
| `WASM_RUNTIME_BIN` | 空 | 指定 Node 可执行文件；空则查 PATH |
| `WASM_RUNTIME_DEBUG` | `0` | 打开宿主调用日志与 `/hostcall` 诊断通道 |
| `WASM_LOCAL_PLUGIN_DIR` | `~/.agent2api/plugins` | 首次启动采纳的本机官方插件库（只读、只复制） |
| `PLUGIN_MARKET_AGENT2PROVIDERS_INDEX` | 官方 CDN `catalog.json` | 市场目录源（可换镜像） |
| `PLUGIN_MARKET_AGENT2PROVIDERS_INDEX_FALLBACK` | `agent2api.dev/api/plugins/catalog` | 目录兜底地址 |

### 自检接口

`POST /api/plugin-market/wasm/providers/<provider>/hostcall`（仅
`WASM_RUNTIME_DEBUG=1`）能直接调宿主方法、绕过插件。这是验证
`state.*` / `catalog.get` / `ledger.*` / `lock.*` 这类**宿主内部能力**的唯一
途径——插件不会把它们暴露成自己的 RPC 入口（调插件的 `state.get` 只会得到
「插件不支持此操作」）。

宿主已实现的 ABI（`plugin_runtime/wasm/host.mjs`）：`http.open/read/close`、`account.*`、
`store.*`、`session.*`（带 TTL 的短时会话）、`state.get/compare_exchange`、
`catalog.get`、`ledger.*`、`settings.*`、`random.bytes`、`clock.now`、
`runtime.platform`（归一成 `win`/`mac`/`linux`/`other`）、`lock.*`，以及托管登录
的 `login.context` / `login.step.publish` / `login.input.take` /
`login.trae.context.prepare` / `login.trae.exchange`；读本机凭据 / 拉进程 /
协议互转 / 验证码租约（`login.loopback.*` 等未落地的方法）仍按「能力边界」
明确拒绝，不会假装成功。

> **二进制载荷的契约**：`http.open` 的请求体与 `http.read` 的应答都是 base64。
> `http.read` 的 `done=true` 表示**没有更多正文**——SDK 见到 `done=true` 会直接
> 丢弃同包的 `data`，所以最后一块正文必须配 `done=false`，再单独回一次空 data +
> done。违反这点，所有「POST 到上游再解析 JSON」的流程（登录、额度）都会得到
> 空 body（表现为「业务码未返回」）。

## 插件中心 Tab

`/plugins-view` 现在按三个 Tab 组织：**插件市场**（统一目录与安装）、
**已安装**（原生 / Magpie / WASM 平台插件，统一启停/卸载）、
**运行环境**（WASM / Magpie 宿主状态与宿主级操作）。刷新页面会记住上次 Tab，
`#market` / `#installed` / `#runtime` 可直接深链。

已安装页的「清理无账号插件」一键卸载**所有没有任何账号**的已安装插件
（本仓库 / Magpie / WASM 三类统一处理）：`POST /api/plugin-market/cleanup-unused`
先 `dryRun` 预览候选，确认后批量执行；单个失败保留现场继续下一个。
判定规则：插件名下的任一平台有账号即保留；virtual 平台（zen）无账号是设计
行为，恒豁免；刻意停用的插件不当闲置垃圾清。

### 卸载与停用只有一条路径

插件中心、插件市场、运行环境页（WASM）、一键清理四个入口，后端都走
`plugin_market/service.py` 的同一套实现，规则不会因入口不同而不同：

- **账号守卫数的是全部用户的账号**。插件安装状态是全局的，卸载会让它在
  **所有人**的树里消失；只看当前操作者自己名下的账号，会把别人的账号变成
  孤儿。
- **已停用的插件也算名下平台**：停用后平台映射为空，守卫不能因此拿到空清单
  直接放行，所以按 provider 再推算一遍平台 key（`owned_keys`）。
- 默认「有账号就拒绝」；`force: true`（管理员确认后）**级联删除**全部用户在该
  插件名下的账号、签到日志与分组再卸载——删除不可恢复。插件中心与插件市场
  都支持这个流程（前端在被拒时询问是否强制）。
- 启停/卸载只读**本地登记表**，不抓远程目录：离线、目录源故障、插件已从官方
  目录下架时都做得动。
- 运行环境页的 WASM 启停/卸载改为走市场条目接口（`/api/plugin-market/enable`
  / `uninstall`），不再有绕过守卫的旁路接口。

**清理（以及一切插件卸载）会同步摘掉聚合路由里的对应成员**：
`entry_sync.platform_removed(platforms)` 删除所有用户入口模型里指向已卸载
平台的成员（`entry_model_members`）并失效路由缓存。手动方式没有同步机制，
残留成员只能靠这条钩子清；规则方式摘完后立即重排一次——此时平台已卸载，
规则不会再把成员加回来。覆盖的卸载路径：市场单个卸载（含强制）/ 一键清理 /
运行环境页 WASM 卸载 / 插件中心强制卸载（后端同一条实现）。

## 测试与真实插件包

宿主契约的事实来源是**真实官方包**，合成包测不出真实插件怎么用宿主；但测试
不该依赖开发机上装没装 Agent2API 桌面端。`tests/plugin_fixtures.py` 钉住固定
版本与逐文件哈希（WASM：`pack.json` / `wasm.json` / 入口；Magpie：npm 的
`sha512`），依次从本机官方插件库（只读复制）、用户缓存目录、固定地址下载取包，
**每一处取到的内容都逐文件核对**，对不上就当没有；三处都没有时跳过而不是误报。

- 缓存默认在 `~/.cache/ai-welfare-checkin/test-plugins`，可用
  `PLUGIN_TEST_CACHE` 改位置；离线机器先预热一次即可。
- 当前钉住：`agent2api-wasm-zcode` 0.1.8、`agent2api-wasm-trae` 0.1.7、
  `agent2api-wasm-officeace` 0.1.3，`@magpie-community/opencode-zcode-auth` 0.1.80。
  换版本时同时换哈希——哈希就是「这份包没变」的证明。

市场图标统一兼容三类来源：本仓库 `spec.logo` 的相对文件名（解析到
`/static/logos/<name>`）、Magpie 注册表里的图标名（解析到
`/static/plugin-icons/<name>.<ext>`，随应用内置）、远程 `https://` 或
`data:image/` 图标；解析不到或加载失败时才回退到通用 glyph。

## 许可证与边界

- **Agent2API / Agent2Providers**：上游 AGPL-3.0。本项目**不连接、不内嵌、不复制**
  其宿主代码；`WASM 宿主（`plugin_runtime/wasm/host.mjs` / `plugin_runtime/wasm/runtime.py`）是本仓库自研实现**：
  依据公开的插件包格式与实测 ABI 行为重写。插件市场的 Agent2Providers 目录只读
  官方 CDN 的元数据与发行 zip，不内置其代码。
- **Magpie 各包**：多为 MIT（以包内 `license` 为准）；市场只分发/加载，不改写。
- **Magpie 品牌图标**（`static/plugin-icons/`）：来自 magpie-community/plugins 的
  MIT 图标资源，用于把注册表里的图标名解析成本地图片；来源与许可见该目录
  `README.md` / `LICENSE`。
- 安装 Magpie 包等于允许它在 sidecar 里执行任意 JS；管理员门、完整性校验、
  权限展示与运行时“不给高危宿主能力”是现有边界，不构成沙箱。
- sidecar 不执行 `npm install` / 包内 `postinstall`：包若 import 第三方 npm
  模块而未随包携带，会加载失败（错误进 `runtime.status.errors`）。当前 Magpie
  provider 包以 Node 内置模块为主。
- provider 鉴权（API Key / OAuth 结果）与本系统账号凭证一样**加密落盘**
  （`data/plugin_market/magpie/auth.json` 与 `wasm/accounts.json` 里是密文），
  密钥由 sidecar 启动时经进程环境传入，不写进任何配置文件；细节见
  [plugins.md](plugins.md#凭据的落盘加密)。

## 排查

- **运行时未启动**：看 `data/plugin_market/magpie-runtime.log`；确认 `node` 可执行，
  或设 `MAGPIE_RUNTIME_BIN`。
- **127.0.0.1 502**：Windows 系统代理会拦截本机回环；Magpie / WASM 两个 sidecar
  都优先用 `127.0.0.1`。自定义提供商地址也建议用回环名。
- **模型不出现**：先看 provider 是否已鉴权；动态模型失败会回退静态表。
  在 provider 行点「模型」查看运行时实际返回。
- **插件中心有平台但账号树是 0**：先确认该 provider 已鉴权；鉴权成功后后端会
  自动建号。若授权是旧版本/外部写入的，重启应用或打开一次插件市场即可补同步。
  用户手动删过账号的槽位不会被自动复活，需在 provider 行点「建账号」重建。
- **插件中心有平台但添加账号下拉没有**：确认插件市场里该条目是「已启用」，
  且平台 key 在 `data/installed_platforms.json` 里；前端在市场动作后会热刷新
  平台清单，若手动改过文件则刷新页面。
- **添加 Magpie 账号时没有鉴权表单**：`/api/magpie/platforms/<key>` 需要
  sidecar 已启动并加载该 provider；先点「重载运行时」，再看市场里的运行时错误。
- **WASM 插件装载了但点功能报「宿主未实现该能力」**：这是能力边界而非 bug。
  读本机凭据、拉进程、协议互转、资源读写、WebSocket、短信验证码都不在实现
  范围内；需要这些能力的插件仍可查模型/额度，只是对应功能不可用。
- **点「启动」只得到「没有已启用的 wasm 插件」**：宿主只执行我们数据卷里的
  包。确认 `data/plugin_market/wasm/plugins.json` 的 `plugins` 非空；为空时从
  市场装一个、或用「本地 zip」、或让首次启动去采纳
  `WASM_LOCAL_PLUGIN_DIR`（默认 `~/.agent2api/plugins`）。采纳只在第一次
  做（`localAdopted` 记账），「导入本机官方插件」按钮可随时补装。
- **已装插件在「已安装」里，但宿主状态 / provider 行还是旧的**：说明端口上
  跑的是旧插件集的 sidecar。宿主 `/health` 会带 `configHash`，重新点「启动 /
  重载」会自动识别并重启；仍不生效就看 `wasm-runtime.log` 里最后一次
  `start ... =====` 之后的加载行。
- **WASM 宿主显示「运行中」但 ready=0**：看
  `data/plugin_market/wasm-runtime.log`。最常见的是端口被占
  （`EADDRINUSE`，例如另一个 sidecar 配了同一端口）；改 `WASM_RUNTIME_PORT`
  或先释放该端口，宿主现在会把这条原因直接写进日志并在状态里报出来。
- **WASM 插件报「未知宿主方法：xxx」**：说明碰到了尚未实现的宿主方法。
  开 `WASM_RUNTIME_DEBUG=1` 后日志会打印每次宿主调用，用
  `POST /api/plugin-market/wasm/providers/<provider>/hostcall` 直接验证宿主侧。
- **WASM 平台没有签到入口**：看插件握手申报的 `info.checkin.daily`。zcode
  这类已停掉每日签到的 provider 本来就该没有入口；能力位取自运行时视图，
  宿主没启动时会保守显示 False，先点「启动」再刷新。但若插件还申报了
  `claims`，账号行会出现「领取」按钮（走插件 `claim`），别把「无签到」误判成
  「无福利」。
- **备份导入后 Magpie/WASM 账号变空或消失**：确认备份里有
  `wcCredentials`（本系统导出的都有）。这两类平台的凭证装不进 9router 的
  `accessToken` 槽位，失去 `wcCredentials` 时宁可如实报「缺少凭证」也不能
  伪造一份能入库但不可用的账号。
- **zip 安装报「插件包里没找到 pack.json」**：上传的不是 WASM provider 包。
  wasm 包的标志是 `pack.json` + `wasm.json` + `*.wasm`，Magpie 包是
  `package.json`，两者不能混装。
- **Magpie 登录卡在「等待浏览器完成登录」**：该方式可能是 `method:"code"`
  （短信验证码 / 粘贴回调），需要在弹窗里填验证码再点「提交」；若输入框没
  出现，说明插件返回的是 `auto`（由插件自己等回调），看插件日志里的说明。
- **Magpie token 过期后每次都要重新登录**：检查该包是否声明了 `auth.refresh`
  与 `refreshLead`。宿主会在到期前自动续期；未声明就只能重新鉴权。
  续期失败会写进 `data/plugin_market/magpie-runtime.log`。
- **改了插件目录不生效**：点「重载运行时」；安装/启停会自动重载。