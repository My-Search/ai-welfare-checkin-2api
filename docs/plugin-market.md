# 插件市场与三方插件接入

插件市场不只是目录：**装好的三方插件会变成平台**，与本仓库
`app/platforms/*` 的插件共用同一套管理/使用路径。

1. **目录层（统一）**：本仓库平台、Magpie / OpenCode 社区包与 GitHub 第三方包
   都归一成一份清单（manifest），统一展示来源、版本、provider、能力、
   权限与兼容性。
2. **平台层（统一）**：每个 provider → 一个平台（`magpie-<provider>`）。
   它们出现在同一份 `/api/platforms/meta`、插件中心、
   账号树、添加账号下拉、额度卡与反代前缀里，账号表的 `platform` 字段就是这些 key。
3. **执行层（各自，但都在本机）**：本仓库平台在 Python 进程内跑；Magpie 在
   Bun/Node sidecar 里跑。
4. **控制面（统一）**：运行时适配收敛在 `app/plugin_runtime/`，Magpie sidecar
   使用 `sidecar.py`（进程/健康/请求）、`bridge.py`（额度/签到/反代）与
   `dynamic.py`（provider → PlatformSpec）；市场只按 `runtime` 分派适配器。

```
目录源                         统一 manifest               执行 / 平台映射
─────────────────────────    ───────────────────────    ─────────────────────────
app/platforms/*（本仓库）  →  native-python            →  Python 进程内导入
magpie-community/plugins    →  magpie                   →  Bun/Node sidecar
GitHub topic:magpie-plugin  →  magpie                   →  同上（安装时读 package.json）

平台映射：
Magpie provider       ──► magpie-<provider>   （一个 provider 一个平台，可多账号）
```

> **平台粒度一律是 provider，不是「一个插件」。** 一个插件里有多个 provider，
> 就注册出多个平台；账号树因此按 provider 分组。
>
> 上游 Magpie 插件系统发版后的维护流程——钩子适配、分发索引协议、夹具换版与
> 回归清单——见 [plugin-system-maintenance.md](plugin-system-maintenance.md)。

## 三方插件如何变成平台

| 能力 | Magpie |
|---|---|
| 平台 key | `magpie-<provider>` |
| 启用清单 | `installed_platforms.json` 的 `magpie-*` |
| 添加账号 | 插件声明的 `auth.methods`（API Key / OAuth / 验证码），页面动态渲染 |
| 额度 | `auth.usage` → 统一额度结构 |
| 签到 / 领取 | `auth.checkin`（插件支持时） |
| 模型 | `provider.models` |
| 反代 | sidecar `/v1`，模型 `<provider>/<model>` |
| 启停/卸载 | 插件市场条目（有账号时拒绝） |

### 备份往返

插件平台的凭证是运行时私有结构，装不进 9router 的 `accessToken + refreshToken`
固定形状：

- **Magpie**：`magpieProvider` / `magpieAccount` / `magpieAuth` / `magpieUid`

按 `accessToken` 分支导入会把 Magpie 凭证改写成 trae 形状（`magpieProvider` 全丢，
多出 `userId`/`refreshToken`/`screenName`）。因此往返规则统一为：**完整凭证
原样进 `wcCredentials`**，9router 标准字段只做兼容占位（`accessToken` 取该
运行时的主令牌）。

这条规则由 `PlatformSpec.backup_export/import/bare/guess` 钩子声明
（`app/plugin_runtime/backup.py`），`backup_service` 按钩子分派、不再按平台名
硬编码。钩子缺失时回退到内置平台的固定分支。**只用 `providerConnections`（丢掉
`wcCheckin` 原生段）也必须无损还原**，这是被 `tests/test_plugin_backup.py` 锁死的
数据正确性契约。

## 为什么需要 sidecar

- **本仓库平台**是 Python 包（`PlatformSpec` + 钩子），只能进程内跑。
- **Magpie 插件**是 OpenCode 的 ESM JS 包，需要宿主注入 `client` / `magpie` /
  `$` 并按钩子调用；Python 进程不执行 JS，所以必须 sidecar。

## 目录源与配置

| 源 | 默认地址 | 说明 |
|---|---|---|
| 本仓库 | `app/platforms/*` | 安装 = 写启用清单；代码随仓库分发 |
| Magpie 分发 | `https://raw.githubusercontent.com/magpie-community/plugins/dist/index.json` | `tgz` + `sha512` |
| Magpie registry | `.../plugins/main/registry.json` | provider、官方/推荐标记、多语言简介 |
| GitHub | `topic:magpie-plugin` | 第三方包；安装时下载 zipball 并读取 `package.json` |
| npm | `https://registry.npmjs.org`（`PLUGIN_MARKET_NPM_REGISTRY`） | 只在 npm 发布、没进分发索引的提供商包；取精简元数据里的 tarball + `sha512` |

相关环境变量（均有默认值）：

```bash
PLUGIN_MARKET_DIR=...                 # 默认 DATA_DIR/plugin_market
PLUGIN_MARKET_CACHE_TTL=21600         # 目录缓存秒数
PLUGIN_MARKET_MAGPIE_INDEX=...
PLUGIN_MARKET_MAGPIE_REGISTRY=...
PLUGIN_MARKET_MAGPIE_DIST_BASE=...
PLUGIN_MARKET_GITHUB_ENABLED=1
PLUGIN_MARKET_GITHUB_TOPIC=magpie-plugin
PLUGIN_MARKET_NPM_REGISTRY=https://registry.npmjs.org   # 可指向自建镜像
GITHUB_TOKEN=...                      # 可选：放宽 GitHub API 限流 / 私有仓库；只发给 GitHub 自家域名
PLUGIN_PACKAGE_MAX=20971520          # 压缩包本体上限（本仓库平台 / Magpie 插件共用）
PLUGIN_UNPACK_MAX=104857600          # 解压后总量上限
PLUGIN_MAX_ENTRIES=4000              # 归档条目数上限
PLUGIN_DOWNLOAD_MAX=52428800         # 单次下载上限
PLUGIN_AUTOUPDATE_INTERVAL_HOURS=6   # 后台自动更新检查间隔（0 = 关闭线程）
```

目录抓取失败不会阻塞页面：优先 TTL 缓存，失败回退旧缓存并在页面给出 warning。
本地已装但目录源下架的包仍会显示，可直接卸载。

动态插件平台（`magpie-*`）**不会**再伪装成
`native:<key>` 出现在本仓库目录里——市场已有各自来源的条目，重复一条只会
让用户把同一平台装/卸两次（`sources.native_entries()` 按 `spec.extra.pluginRuntime`
过滤）。插件中心对这些平台只读展示，「插件Id」统一取 `spec.extra.pluginId`。

## 安装与安全

- 只接受 `https`，且下载域名在白名单内（GitHub、npm）；
  重定向**逐跳**重新校验域名，`GITHUB_TOKEN` 只发给 `github.com` 及其子域
  （落到 raw / npm 的跳转不带令牌）。正文流式读取并限长。
- 完整性值：
  - Magpie 分发包 / npm 包**必须**带 `sha512-...` 且逐字节匹配，缺了就拒绝
    安装——这类包没有签名，完整性值是唯一的来源保证；
  - GitHub 三方包没有完整性值可用，如实登记为「未校验」。
- 分发索引的包下不来（例如 GitHub raw 被网络重置）时，安装器会改从 npm 取
  **同名同版本**的包，但必须 **sha512 与索引完全一致**才认：换的只是下载源，
  校验的锚不变；对不上就如实报告原始的下载失败。
- tar/zip 解压拒绝绝对路径、`..`、符号链接/硬链接、设备文件；有包体大小、
  解压总量与条目数上限。
- 安装期**不执行插件代码**；启用后由 sidecar 加载。安装/启停/卸载仅限管理员。
- 权限列表按包描述推断（`network` 恒有；`browser`、`local-process`、
  `filesystem`、`desktop-credentials`、`websocket` 命中关键字才追加），页面标注
  “按包描述推断”，不是沙箱声明。

## 自动更新

已安装的 **Magpie**（含 GitHub 来源三方包）默认自动更新。设置页「系统全局」
里可关闭。

- 后台启动约 1 分钟后首检，之后按 `PLUGIN_AUTOUPDATE_INTERVAL_HOURS`
  （默认 6 小时）周期检查；配成 `0` 只关闭后台线程，手动更新/AI 页面按钮不受影响。
- 某轮出现更新失败或目录抓取告警时，下一轮间隔自动缩短（30 分钟起逐轮翻倍，
  封顶为正常间隔），恢复正常后回到默认周期——避免坏网络下每轮都空跑。
- 只处理「已安装 + 目录检测到新版本 + 当前可安装」的插件；本仓库平台随应用升级，
  不参与市场自动更新。
- 「有新版本」的判定：Magpie 按语义版本比较（支持 `1.2.3 > 1.2.3-beta.1`），
  版本号没变但发行内容完整性值（sha512）变了也算有新版本；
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
  的短信验证码，raccoon 的粘贴回调），流程停在 pending，页面显示输入框
  （添加账号/重新授权弹窗里的 `#*-magpie-code-wrap`）；提交后走
  `POST /api/magpie/flows/<flow>/code`（后端转发宿主 `POST /api/oauth/<flow>/code`），
  由插件 `callback(code)` 完成登录。一次提交即消费该 callback，连点不会让插件收到两次。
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

## 插件中心 Tab

`/plugins-view` 现在按三个 Tab 组织：**插件市场**（统一目录与安装）、
**已安装**（原生 / Magpie 平台插件，统一启停/卸载）、
**运行环境**（Magpie 运行时状态与宿主级操作）。刷新页面会记住上次 Tab，
`#market` / `#installed` / `#runtime` 可直接深链。

已安装页的「清理无账号插件」一键卸载**所有没有任何账号**的已安装插件
（本仓库 / Magpie 两类统一处理）：`POST /api/plugin-market/cleanup-unused`
先 `dryRun` 预览候选，确认后批量执行；单个失败保留现场继续下一个。
判定规则：插件名下的任一平台有账号即保留；virtual 平台（zen）无账号是设计
行为，恒豁免；刻意停用的插件不当闲置垃圾清。

### 卸载与停用只有一条路径

插件中心、插件市场、一键清理三个入口，后端都走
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

**清理（以及一切插件卸载）会同步摘掉聚合路由里的对应成员**：
`entry_sync.platform_removed(platforms)` 删除所有用户入口模型里指向已卸载
平台的成员（`entry_model_members`）并失效路由缓存。手动方式没有同步机制，
残留成员只能靠这条钩子清；规则方式摘完后立即重排一次——此时平台已卸载，
规则不会再把成员加回来。覆盖的卸载路径：市场单个卸载（含强制）/ 一键清理 /
插件中心强制卸载（后端同一条实现）。

## 测试与真实插件包

宿主契约的事实来源是**真实官方包**，合成包测不出真实插件怎么用宿主。
`tests/plugin_fixtures.py` 钉住固定版本与内容哈希（Magpie：npm 的
`sha512`），依次从用户缓存目录、固定地址下载取包，**每一处取到的内容都逐份
核对**，对不上就当没有；都拿不到时跳过而不是误报。

- 缓存默认在 `~/.cache/ai-welfare-checkin/test-plugins`，可用
  `PLUGIN_TEST_CACHE` 改位置；离线机器先预热一次即可。
- 当前钉住：`@magpie-community/opencode-zcode-auth` 0.1.80。
  换版本时同时换哈希——哈希就是「这份包没变」的证明。

市场图标统一兼容三类来源：本仓库 `spec.logo` 的相对文件名（解析到
`/static/logos/<name>`）、Magpie 注册表里的图标名（解析到
`/static/plugin-icons/<name>.<ext>`，随应用内置）、远程 `https://` 或
`data:image/` 图标；解析不到或加载失败时才回退到通用 glyph。

## 许可证与边界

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
  （`data/plugin_market/magpie/auth.json` 里是密文），
  密钥由 sidecar 启动时经进程环境传入，不写进任何配置文件；细节见
  [plugins.md](plugins.md#凭据的落盘加密)。

## 排查

- **运行时未启动**：看 `data/plugin_market/magpie-runtime.log`；确认 `node` 可执行，
  或设 `MAGPIE_RUNTIME_BIN`。
- **127.0.0.1 502**：Windows 系统代理会拦截本机回环；Magpie sidecar
  优先用 `127.0.0.1`。自定义提供商地址也建议用回环名。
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
- **备份导入后 Magpie 账号变空或消失**：确认备份里有
  `wcCredentials`（本系统导出的都有）。这类平台的凭证装不进 9router 的
  `accessToken` 槽位，失去 `wcCredentials` 时宁可如实报「缺少凭证」也不能
  伪造一份能入库但不可用的账号。
- **Magpie 登录卡在「等待浏览器完成登录」**：该方式可能是 `method:"code"`
  （短信验证码 / 粘贴回调），需要在弹窗里填验证码再点「提交」；若输入框没
  出现，说明插件返回的是 `auto`（由插件自己等回调），看插件日志里的说明。
- **Magpie token 过期后每次都要重新登录**：检查该包是否声明了 `auth.refresh`
  与 `refreshLead`。宿主会在到期前自动续期；未声明就只能重新鉴权。
  续期失败会写进 `data/plugin_market/magpie-runtime.log`。
- **改了插件目录不生效**：点「重载运行时」；安装/启停会自动重载。