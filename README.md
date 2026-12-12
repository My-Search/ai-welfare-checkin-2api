# Web Auto Checkin — WorkBuddy（国内版/国际版）/ OfficeAce 果办 / Trae / Qoder / ZCode / 小浣熊 / AutoClaw / CodeArts / Loomy / MiniMax / DuMate / OpenCode Zen / 自定义提供商 自动签到与 API 反代平台

参考 [auto-checkin](https://github.com/iicookies/auto-checkin) 移植的 **Web 多账号版**：在网页上完成
WorkBuddy（腾讯 CodeBuddy 国内版 `codebuddy.cn`、国际版 `workbuddy.ai`）、
Trae（字节 Trae Work 国内版）、Qoder（qoder.com.cn 国内版）、
ZCode（zcode.z.ai / z.ai 国际站）、
商汤小浣熊（xiaohuanxiong.com）、AutoClaw（国内版 `autoglm` / 国际版 `autoglm.ai`）、
华为云 CodeArts、华为云 OfficeAce 果办、Loomy、MiniMax Code（国内 / 国际）、DuMate、OpenCode Zen（无账号免费层）
以及**自定义提供商**（任意 OpenAI 兼容中转/网关，每个 API Key 一个账号）
的账号添加、树状分组管理、手动/定时自动签到、活动福利领取、额度可视化与 API 反代。

> ⚠️ 第三方逆向接口，与官方无关，可能违反服务条款，接口随时可能失效。请自行评估风险。
>
> 📚 **后续维护只看两个参考仓库**：[magpie-community/plugins](https://github.com/magpie-community/plugins)（多平台反代合集，更新及时）与 [aimod-cc/Agent2API](https://github.com/aimod-cc/Agent2API)（小浣熊 / AutoClaw 的直接移植来源，含完整 Rust 服务端实现）。其余三方仓库仅作单平台补充，详见 [后续维护参考.md](后续维护参考.md)。

## 功能

- **首次访问建号**：系统无用户时，访问任意页面自动进入「创建管理员账号」页；之后由管理员在
  「设置 → 用户管理」添加普通账号
- **多用户数据隔离**：账号/分组/签到日志/签到时间/反代 Key/反代日志均按用户隔离，
  任何用户（含管理员）只能看到和操作自己的数据；管理员仅额外拥有「用户管理」权限
- **OAuth 添加账号**：
  - WorkBuddy（国内版）：设备授权流程（服务端轮询腾讯 SSO 授权状态）
  - WorkBuddy（国际版）：设备授权流程（服务端轮询 `www.workbuddy.ai/v2/plugin/auth/token`）
  - Trae：浏览器回调流程（trae.cn 登录后跳转回本服务，自动 ExchangeToken）
  - Qoder：设备授权流程（PKCE，服务端轮询 `deviceToken/poll`），也支持直接粘贴 PAT
  - ZCode：CLI 服务端中介流程（`oauth/cli/init` → 浏览器登录 → 服务端轮询 `cli/poll`），
    登录同时自动兑换 API Key（额度用尽时的回退通道）
  - 商汤小浣熊：**网页登录**（官方登录页 → `desktop_callback=loopback` 回调到
    `http://127.0.0.1:18080/auth/callback`；本机部署由内置回调服务自动接住，
    服务器部署时浏览器打不开该地址属正常，复制地址栏链接粘贴回来即可换码），也支持粘贴 token
  - AutoClaw 国际版：**Google / Zai OAuth**（浏览器内完成阿里云人机验证，
    再用验证参数换授权地址；Google 回调走内置 18080，本机部署自动完成，
    服务器部署粘贴地址栏链接换码。默认 Google，Zai 上游当前常返回 405）
  - AutoClaw 国内版：上游**没有 OAuth**（`oauth-captcha-config` 返回 `enabled:false`），
    支持**手机验证码登录**（`agent-send-code` → `agent-login`）与直接粘贴凭证
  - 自定义提供商：**无 OAuth**——粘贴 API Key 即添加（保存时自动请求 `{base}/models` 测活）
  - OfficeAce 果办：**网页登录**（华为云 OAuth + PKCE + DPoP，回调由官方云端接收，
    无需粘贴回调地址），也支持粘贴官方模型凭据 JSON（含完整 AK/SK 时额度与签到可用）
- **自定义提供商**：「添加提供商」填**名称 + baseUrl**（OpenAI 兼容中转/one-api/new-api/自建网关），
  每个提供商在树上是一个**动态平台根**，下面挂任意分组的 API Key 账号（一个 Key = 一个账号）。
  **创建时可顺带批量添加初始账号**：每行粘贴一个 API Key，保存时并发请求 `{base}/models`
  测活后一并落库（失败 Key 跳过并提示）。客户端用 `<路由前缀>/<模型>` 调用（前缀自动生成可改）；
  模型清单动态拉 `GET {base}/models`（各平台**并发获取**），失败回退手填静态表；
  额度自动尝试 one-api 风格余额接口（`/dashboard/billing/subscription` + `/usage`），
  不支持则显示 —；无签到/续期概念，调度自动跳过。可加入聚合路由作成员；
  提供商站点图标自动抓取，抓不到时树上回退通用 API 图标
- **平台插件化**：每个支持的平台是 `app/platforms/<key>/` 一个包——`spec.py` 声明
  标签/路由别名/鉴权流（device-poll/url-poll/sms/paste）/凭证字段/静态模型表，
  代码钩子（client/oauth/反代适配/额度解析）同包放置；经唯一注册表加载，
  `GET /api/platforms/meta` 下发渲染契约，前端零平台硬编码。新增平台 = 写一个
  目录 + 注册，不再改散落各处的清单（详见 README「平台接入」）
  - **外部插件（压缩包 / GitHub 安装）**：第三方平台无需改仓库代码——管理员在「插件中心」
    上传 zip 或填 GitHub 仓库地址即可装入，落盘 `data/plugins/<key>/`（随数据卷持久化，
    装完即用，卸载连目录一起删）。插件结构、PlatformSpec 字段与打包规范见
    [docs/plugins.md](docs/plugins.md)
  - **插件市场（三类运行时）**：插件中心按 Tab 组织——本仓库平台、Magpie / OpenCode
    社区包（`tgz` + sha512 + GitHub topic）、Agent2Providers WASM provider 插件；
    展示来源/版本/能力/权限/兼容性并支持安装、更新、启停、卸载。**装好的三方插件会变成平台**：
    每个 provider → `magpie-<provider>` / `wasm-<provider>`，账号以本系统数据库为准，
    插件运行时只是执行缓存；与本仓库平台共用插件中心/账号树/添加账号/额度卡/反代前缀。
    已安装的 Magpie / Agent2Providers WASM 插件默认自动更新，设置页可分别关闭。
    执行层仍各自独立（本仓库平台进程内跑，Magpie 包由 Bun/Node sidecar 加载，
    WASM provider 插件由本仓库自研宿主执行，本系统不内嵌、不连接任何外部 Agent2API 进程）。
    详见 [docs/plugin-market.md](docs/plugin-market.md)；
    上游插件系统发版后本仓库怎么跟进，见 [docs/plugin-system-maintenance.md](docs/plugin-system-maintenance.md)
- **树状管理**：平台根（WorkBuddy / WorkBuddy 国际版 / OfficeAce 果办 / Trae / Qoder / ZCode / 商汤小浣熊 / AutoClaw 国内版 / AutoClaw 国际版 / CodeArts / Loomy / MiniMax 国内 / MiniMax 国际 / DuMate + 各用户的自定义提供商）→ 任意层级分组 → 账号
  - 分组/账号均可**命名标记**、重命名、拖拽移动（限制：不能跨平台）
  - 账号可启用/停用、单账号签到、删除。**停用只表示不参与 API 反代**：
    定时/手动签到、token 续期、额度刷新都照常执行
- **WorkBuddy 双区域独立**：国内版与国际版是**两套独立上游**（凭证、额度、模型都不通用），
  在系统里是两个并列的平台根，各自授权、各自反代，不会互相串号
- **OfficeAce 果办（华为云）**：模型网关用 Basic(appKey:appSecret)，控制面（额度/签到）
  用网页登录得到的临时 AK/SK + 华为云 V11/SDK 签名；完整登录凭据含 DPoP 与 refreshToken，
  可自动续期。只有模型凭据时对话与目录可用，额度/签到会明确提示需网页登录补齐授权；
  签到=当天奖励结算，套餐需在官方客户端确认，本系统不会自动开通或续费。
  账号行提供「免费体验套餐」查询/开通：只读预览、明确勾选协议后才提交，
  严格校验 0 元/1 个月/唯一 SKU/区域，固定关闭自动续费，不会触碰付费套餐
- **WorkBuddy 国际版「签到」= 每日活跃对话**：国际版没有每日签到接口，福利是「每日活跃」
  （官方口径 30/50 积分），且**只有真跑完一次网页端云 agent 会话**才计入。本系统按官方链路
  完整驱动：桌面身分轻量对话 → 创建网页会话 → 接上沙箱（ACP over streamable HTTP，
  `initialize`/`session/load`/`session/prompt`）→ 轮询到 `completed` 才算完成，当天只跑一次。
- **国际版参数可在面板改（仅管理员）**：「设置 → WorkBuddy 国际版（全局设置）」里可改
  **每日活跃模型**、**是否走网页端会话**、**网页会话等待上限**，
  存 meta 表、**改完立即生效无需重启**，候选模型带免费档标注。环境变量
  `WBINTL_DAILY_MODEL` / `WBINTL_DAILY_WEB` / `WBINTL_WEB_TURN_TIMEOUT` 只作**首次默认值**，面板设置优先
- **账号级「优先使用该账号」**：账号管理 → 编辑账号里可勾选「优先使用该账号」。勾选后，**该账号所属平台**
  的反代选号会先只在勾选账号里挑；勾选账号对**当前模型**全部不可用（停用 / 未勾「参与 API 反代」/
  该模型真实失败后冷却中 / 凭证失效）时才回落到其它账号，勾选账号恢复可用后自动切回。
  这是**账号级**语义（「先把这个账号用完」），不是平台级；一个平台下没有账号勾选时行为与
  历史完全一致。多个勾选账号之间沿用既有评分（额度占比 / 闲置时间 / 成功率）轮转；
  **额度快照不参与分层**（0 / 查不到都仍先试，只有真实调用失败才冷却）。
  勾选账号可用时会**改绑**已有会话粘性，避免粘性架空优先级
- **反代冷却消除（仅管理员）**：「设置 → 反代冷却消除」对每个平台**三选一**：
  **关闭**（默认）/ **无差别消除** / **有余额消除**。触发条件相同——某平台下**参与
  反代的账号在当前请求模型上全部冷却**时按模式解冷却（立即生效）：**无差别消除**=
  整平台账号全部**解冷却、恢复可用**（治「上游把整个平台的账号一起限额/风控 → 反代
  长时间全平台不可用」；代价是上游真故障时会「冷却→清除→再冷却」反复重试）；
  **有余额消除**=只解**额度快照确凿有余额**的账号，额度为 0 / 查不到额度的保持冷却，
  不反复空打上游。任何模式都只清冷却、**不动登录失效与账号级风控**（凭证/封禁
  问题清了也不可用，自动解冷却只会让账号继续挨打）；默认全部关闭
- **模型级冷却（只有真实调用失败才触发）**：冷却键是 `(账号, 通道, 模型)`——同账号
  其它模型、其它账号的同模型都不受影响。额度快照（`quota_json`）**不触发冷却**，
  也不再作为选号 / 优先账号 / 满载 / 平台可用性的硬过滤，只参与评分。失败连续递增
  30s→60s→2min→4min；404 冷 60s，其它请求侧 4xx 累计 3 次冷 10min；登录失效与
  账号级风控仍按账号级处理（凭证/封禁问题，不是单模型故障）。冷却解除只有三条出路：
  自然到期、页面「手动恢复」、平台全部冷却的显式自动解冷却；调用成功、签到、额度刷新
  与领奖入账都**不**提前清冷却

- **ZCode「签到」= 发现并领取活动套餐**：ZCode 没有每日签到接口，福利是上游**不定时投放**的活动套餐。
  本系统把「签到」实现为「拉取可领计划 → 自动过阿里云无痕验证 → 逐个领取 → 汇报入账」，
  因此手动「全部签到」、定时调度、页面「立即领取全部」都会自动发现并领取（`1003 已领取` 视为幂等成功）。
  需要真浏览器过码，Docker 镜像已内置 Node + Chromium；无依赖时自动降级为「只发现、页面过码领取」
- **签到执行**：手动单号/全部签到；内置每日定时调度（cron 可配多个时间点，默认每天
  **7:00 / 14:00 / 18:00** 三次，每个时间点各自提前 30 分钟内随机触发），
  **每个用户可在「设置」页配置自己的签到时间**。签到完成后端即刷新额度快照（无论成败）；
  反代冷却是模型级、只由真实调用失败产生，签到/额度刷新不会提前解除；
  前端在签到完成（全部签到 / 单账号签到轮询结束）后**自动重拉额度展示**
- **token 自动维护**：按平台临期窗口自动刷新并持久化（多数平台 24h；AutoClaw 的
  accessToken 寿命恰好 24h，窗口收窄为 5 分钟，并每小时主动轮换一次 refreshToken）；
  **停用账号也定时保活**（后台每 10 分钟巡检，健康账号零请求），重新启用时登录状态仍然
  有效；凭证并发刷新走「同账号互斥 + 比较-再写」，失效快照会在凭证变化后自动重核；
  只有 refreshToken 被平台明确拒绝、且当前 accessToken 已过期，才标记「登录已失效，
  请重新授权」，重新授权后自动恢复保活
- **额度可视化**：账号树内联「剩余 + 到期分布条」，独立「额度」页汇总总积分/通用·Work 拆分/分片明细。
  WorkBuddy 与 Trae 的额度包按剩余量与到期紧迫度分色展示（越淡越紧迫），悬浮显示来源/金额/到期时间。
- **多格式兼容反代**：把已授权账号反代为标准 OpenAI API——`/v1/chat/completions` +
  `/v1/models` 之外，还支持 **OpenAI Responses**（`/v1/responses`，Codex CLI 等）、
  **Anthropic Messages**（`/v1/messages`）与**向量模型**（`/v1/embeddings`，自定义提供商
  透传），入站格式 ⇄ chat/completions 双向转换，流式/非流式均支持，可直接接入
  Cline / Cursor / Continue / Codex 等工具；sk- API Key 鉴权 + 多账号轮转/冷却。
  **每个 Key 只能调度创建者自己的账号**。详见下文。
- **日志**：每次签到记录状态与积分，支持按平台筛选、清空；反代页另有调用日志
- **主题模式**：**默认深色**，可切浅色。侧栏底部（登录页右上角）的太阳/月亮按钮一键切换，
  选择存浏览器 `localStorage`（纯本地展示偏好，各设备各记各的），刷新/跳页后保持；
  首次绘制前内联脚本先行应用主题，切换时不闪白
- **数据导入/导出**：导出**强制加密**的 JSON 备份（**只含本人数据**，解密后格式兼容
  [9router](https://github.com/) 的 `providerConnections`，口令加密防止备份文件泄露）；
  导入支持本系统加密备份（自动索要口令）、明文 9router 备份及 auto-checkin-master 的
  `auths/*.json`。可选「覆盖导入」先清空自己的账号再导入。详见下文。

## 技术栈

- 后端：**FastAPI** + SQLite（标准库 `sqlite3`，WAL 模式，零 ORM）
- 前端：Jinja2 模板 + 原生 JS（无构建步骤）
- 签到客户端：从 auto-checkin-master 的 `checkin.py` 移植（urllib，逻辑一致）
- 反代客户端：`httpx[http2]`（HTTP/2，直连），进程内实现，无额外运行时
- 部署：Docker Compose，数据全部落在挂载卷

## 目录结构

```
web-checkin/
├── app/
│   ├── config.py              # 环境变量配置
│   ├── runtime_settings.py    # 面板可改的全局运行期设置（存 meta 表；env 只是首次默认值）
│   ├── db/                    # SQLite 数据层：core（连接/迁移/凭据编解码）+ 按领域分表模块
│   │                          #   对外仍是 `from app import db`；改表结构只加 update.sql 账本块
│   ├── update.sql             # 数据库结构变更账本（-- VERSION:x.y.z 分块，改表只加块）
│   ├── main.py                # FastAPI 装配
│   ├── core/                  # 密码哈希/会话/SECRET_KEY
│   ├── platforms/              # ★ 平台插件包：加平台 = 写一个目录（spec.py 清单 + client/oauth/proxy/credit 钩子）
│   ├── _registry.py        # PlatformSpec 契约 + 加载器（启动自检别名冲突/钩子可导入）
│   ├── base.py             # BaseClient/http_request 共享基建
│   ├── workbuddy/          # 每平台一目录：spec.py（label/别名/鉴权流/静态模型表）+ client.py + oauth.py + proxy.py
│   ├── ...                 # workbuddy_intl/ trae/ qoder/ zcode/ raccoon/ autoclaw/ autoclaw_intl/ zen/
│   └── oauth_common.py     # OAuth 流程共享骨架（flow 抢占/重授权解析）
├── clients/               # 跨平台共享：credit_parse（额度解析基建）/ custom_provider / jwt_util
│   │   ├── credit_parse.py    # 额度响应解析（全部平台统一结构）
│   │   ├── workbuddy_intl.py  # WorkBuddy 国际版（workbuddy.ai）协议：授权/刷新/额度/模型/每日活跃
│   │   ├── wb_webagent.py     # 国际版每日活跃的网页会话驱动（ACP over streamable HTTP）
│   │   ├── trae_device.py     # Trae 设备指纹确定性派生
│   │   ├── custom_provider.py # 自定义提供商：baseUrl 归一、模型清单、one-api 风格余额
│   │   ├── raccoon.py         # 商汤小浣熊：JWT、桌面登录积分签到、积分/权益、模型目录
│   │   ├── autoclaw.py        # AutoClaw 国内版/国际版：客户端指纹签名、签到、钱包、续期
│   │   ├── qoder/             # Qoder cosy 签名协议（cosy/transport/fingerprint/oauth/region + baseprompt.json）
│   │   └── zcode/             # ZCode 协议（constants/fingerprint/identity/oauth/billing + zcode_system.json）
│   ├── routers/               # auth/tree/accounts/providers/platforms(meta)/checkin/quota/apikey/proxy 路由（平台 OAuth 路由已迁入 platforms/<key>/）
│   └── services/
│       ├── checkin_service.py # 签到执行
│       ├── quota_service.py   # 额度刷新与汇总
│       ├── scheduler.py       # cron 调度线程 + token 保活巡检（含禁用账号）
│       └── proxy/             # OpenAI 兼容反代（http/catalog/pool/openai_compat + service/dispatch/delivery/accounting 分层）
│                              #   service=入口模型编排，dispatch=单账号执行，delivery=记账/投递，accounting=输出量估算
├── desktop/                   # 桌面安装包：Tauri(Rust) + Vue3/TS + 内置 Python/Node
│   ├── src-tauri/            # Rust 窗口/进程生命周期/打包配置
│   ├── ui/                   # Vue3 + TypeScript 启动页（Vite）
│   └── backend.spec          # PyInstaller 冻结后端
├── templates/                 # 登录/仪表盘/额度/反代/日志/设置
├── static/                    # style.css / app-*.js（按职责拆分，dashboard 按顺序加载）/ entries.js / usage.js
├── data/                      # SQLite 数据库 + SECRET_KEY（挂载卷）
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 快速开始（Docker Compose）

```bash
cd web-checkin
docker compose up -d --build
```

浏览器打开 `http://<主机>:8765`：

1. 首次访问显示「创建管理员账号」，设置用户名密码
2. 管理员在「设置 → 用户管理」添加普通账号（系统不开放自主注册）
3. 进入「账号管理」→「＋ 添加账号」
4. 选择所属分组、填备注名，点击 **WorkBuddy 授权添加** / **WorkBuddy 国际版 授权添加** /
   **Trae 授权添加**（按钮文案与配色跟随所选分组所属平台）
5. 在弹出的新窗口完成平台登录；授权成功后账号自动落入所选分组
6. 点「▶ 全部签到」立即签到，或在「设置」里调整每日自动签到时间（每人独立）

### 构建失败排查（apt 报 `Temporary failure resolving`）

构建期 apt 解析 `deb.debian.org` 失败，通常是构建沙箱拿到的解析器不可达（典型：宿主机用 systemd-resolved 的 `127.0.0.53` stub，被原样带进构建沙箱后就成了死地址）。已做的兜底：

- **构建期**：compose 里 `build.network: host`，构建直接用宿主机的网络与解析器；
- **apt / curl**：自带 5 次重试，网络抖动不会一次就失败。

仍失败时按顺序排查：

```bash
getent hosts deb.debian.org        # 1) 宿主机自己解析不了 → 修宿主机 resolv.conf（VPN 改写过 DNS 路径时常见）
cat /etc/docker/daemon.json        # 2) 有不可达的 "dns" → 改成该网络实际可用的解析器
sudo systemctl restart docker      #    改完重启 Docker 再构建
```

国内网络 Debian 官方源慢/不稳时，项目根目录建 `.env`（已 gitignore）写一行 `APT_MIRROR=mirrors.aliyun.com`，构建即换国内源。

### 运行期 DNS 异常（额度/签到齐报 `Temporary failure in name resolution`）

容器默认继承 Docker 的宿主解析设置，**不要**在 compose 里给容器强制指定固定 DNS——解析器跨地域不可达（例如海外服务器配国内 DNS）会让容器内所有域名解析整体失败，面板全部账号的额度查询/签到同时报 `[Errno -3]`。

只有确认容器内解析确实坏了（宿主机自己解析正常、容器内失败），才复制示例文件按地域选配：

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
# 海外服务器：1.1.1.1 / 8.8.8.8；国内服务器：223.5.5.5 / 119.29.29.29（示例文件里二选一）
docker compose up -d               # dns: 是容器创建参数，改完必须重建才生效
```

验证：

```bash
docker exec web-checkin cat /etc/resolv.conf    # 应显示你配的 nameserver
docker exec web-checkin python -c "import socket;print(socket.getaddrinfo('api.trae.cn',443)[0][4][0])"   # 应输出 IP
```

### 环境变量（docker-compose.yml）

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 定时任务时区 |
| `CHECKIN_SCHEDULE` | `0 7,14,18 * * *` | 每日签到 cron（分 时 日 月 周），小时字段可用逗号列多个时间点，**每个时间点各执行一次**。**未在网页设置过的用户**的默认值；每个用户可在「设置」页独立修改 |
| `CHECKIN_SCHEDULE_OFFSET` | `-30` | 随机偏移分钟数：负数提前、正数延后、0 不随机（每个时间点各自提前 0~30 分钟随机触发）。同样只是未设置用户的默认值 |
| `SESSION_TTL_HOURS` | `168` | 登录会话有效期（小时） |
| `SECRET_KEY` | 自动生成 | 建议显式设置；自动生成时持久化在 `data/` |
| `DB_PATH` | `/app/data/checkin.db` | SQLite 路径 |
| `PROXY_ENABLED` | `true` | 是否启用 `/v1` 反代接口 |
| `PROXY_REQUIRE_KEY` | `true` | 是否强制校验 sk- API Key（本机调试可设 `false`，但请求仍需带 Key 以确定账号归属） |
| `PROXY_DEFAULT_PLATFORM` | `workbuddy` | 模型名未带平台前缀时的默认平台（`workbuddy`/`workbuddy-intl`/`trae`/`qoder`/`zcode`） |
| `PROXY_TIMEOUT` | `120` | 反代上游短请求超时（秒） |
| `PROXY_STREAM_IDLE_TIMEOUT` | `180` | 流式请求的**空闲读超时**（秒）：不限制整条流的时长，只限制两个数据块之间的等待；上游返回 200 后静默（网关黑洞/内容过滤挂起）时按此中断，避免请求永久挂起。`0` 表示不限制 |
| `UPSTREAM_USER_AGENT` | `undici` | 所有出站 HTTP 的兜底 User-Agent（平台客户端显式设置的 UA 优先）。AutoClaw 国际版的阿里云边缘会拦截 `python-httpx`/`Python-urllib` 默认 UA 并回 405，**不要**删掉或改成库默认值 |
| `PROXY_QODER_CONTEXT_LENGTH` | `200000` | Qoder 上游未下发 `context_config.token_count` 时的兜底上下文窗口（token）；动态拉取优先用上游真实值 |
| `PROXY_ZCODE_CONTEXT_LENGTH` | `200000` | ZCode 上游不单独下发上下文窗口时的兜底值（token），按旗舰模型 GLM-5.3 公开窗口公告 |
| `ZCODE_ACTIVATION_REPORT` | `true` | 领取活动套餐前是否上报激活事件（`app_launch`/`app_daily_active`），疑似活动投放的当日资格信号 |
| `WBINTL_DAILY_WEB` | `true` | 国际版「每日活跃」是否走**网页端云 agent 会话**（只有真跑完会话才计入官方活跃奖励）的**首次默认值**，日常在面板改。关掉后退化为只发一条桌面身分对话——拿不到活跃积分，仅在沙箱链路不可用时使用 |
| `WBINTL_WEB_TURN_TIMEOUT` | `120` | 国际版网页会话单轮等待上限（秒）的**首次默认值**，日常在面板改。接上沙箱后等 agent 把话说完，轮询到 `completed` 即提前结束 |
| `WBINTL_DAILY_MODEL` | `deepseek-v4.1-flash` | 国际版**每日活跃（签到）**模型的**首次默认值**。日常请在「设置 → WorkBuddy 国际版（全局设置）」里改（立即生效、无需重启）；本环境变量只在该面板项未被覆盖时生效。默认是上游免费档（`credits x0.00`），不消耗积分，也是账号额度耗尽时唯一还能调通的档位——**别换成收费模型** |
| `ZCODE_NODE_PATH` | `node` | 验证码求解所用 Node 可执行文件 |
| `ZCODE_CHROMIUM_PATH` | 自动探测 | Chrome/Edge/Chromium 路径（求解器用；Docker 内为 `/usr/bin/chromium`） |
| `ZCODE_CAPTCHA_TIMEOUT` | `90` | 单次验证码求解超时（秒） |
| `ZCODE_CAPTCHA_POOL_MIN` / `_MAX` | `1` / `2` | 验证码预解池的目标库存 / 上限 |
| `TOKEN_KEEPALIVE_HOURS` | `6` | Token 保活巡检的最大间隔（小时）：遍历**全部账号（含禁用）**，accessToken 临期（按平台窗口，多数 24h、AutoClaw 5 分钟）或到了强制轮换间隔（AutoClaw 每小时）才用 refreshToken 换新并落库；`0` 关闭巡检 |
| `TOKEN_KEEPALIVE_TICK_MINUTES` | `10` | 保活线程唤醒间隔（分钟）。巡检对健康账号零网络请求；实际间隔取 `min(TOKEN_KEEPALIVE_HOURS, 本值)`，只会更频繁，用于覆盖 AutoClaw 5 分钟临期窗口与每小时轮换 |
| `LOG_RETENTION_DAYS` | `1` | 日志保留天数默认值：超过保留期的签到日志与反代调用日志由后台每 30 分钟自动清理。仅是**未在网页设置过的用户**的默认值，每个用户可在「设置 → 日志清理」独立修改；`0` 永不清理 |
| `COOKIE_SECURE` | `auto` | 会话 Cookie 是否带 `Secure`（只经 HTTPS 发送）。`auto`＝仅当请求是 HTTPS 时加（识别 `X-Forwarded-Proto`）；反代终止 TLS 时建议显式设 `1`；本机明文 HTTP 直连保持 `auto`/`0` |
| `HSTS_ENABLED` | `false` | 是否给 HTTPS 响应加 `Strict-Transport-Security`。**仅在全站 HTTPS 时开启**，否则浏览器会把 `http://` 访问也强制升级 |
| `HTTPS_REDIRECT` | `false` | 是否把明文 HTTP 请求 308 跳转到 HTTPS。反代已做跳转时无需开启 |
| `TLS_CERTFILE` / `TLS_KEYFILE` | （空） | **uvicorn 直接起 HTTPS**（不依赖反代）：成对设置证书/私钥路径后由 `python run.py` 启动即为 `https://`；只配一个会提示并按明文启动。生产推荐仍是前置反代做 TLS 终止 |
| `HOST` / `PORT` | `127.0.0.1` / `8765` | 仅 `run.py` 启动方式读取的监听地址/端口 |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | uvicorn 信任的反代来源 IP（反代与 uvicorn 不同机时设为反代内网 IP）。**只有来自这些 IP 的 `X-Forwarded-Proto` 才会把请求标记为 HTTPS**，是备份传输链路判定的信任根 |
| `BACKUP_REQUIRE_TLS` | `false` | 导入/导出是否**强制安全链路**。默认关：反代/CDN 终止 TLS 的部署里容器内自证不了，误拒会挡住正常用户；设 `1` 后仅接受 HTTPS 或**回环直连**（`127.0.0.0/8`/`::1`），其余明文请求 400 拒绝。**把 8765 公网明文直暴露时建议开启** |
| `BACKUP_TRUSTED_PLAINTEXT_HOSTS` | `127.0.0.0/8,::1` | `BACKUP_REQUIRE_TLS=1` 时额外放行的**对端 IP 网段**（逗号分隔 CIDR，如内网网段）。按 TCP 对端地址判定，**不受客户端伪造的 `X-Forwarded-Proto` 影响** |

> 🔒 **部署安全**：``8765`` 是管理面（登录后可读全部账号凭证）。生产/公网部署请务必：
> 1. 前置 Caddy/Nginx 做 **TLS 终止**，把 ``8765`` 收到 ``127.0.0.1``（compose 里写
>    ``"127.0.0.1:8765:8765"``），并开启 ``COOKIE_SECURE=1`` / ``HSTS_ENABLED=1``；
> 2. ``18080``（Trae 回调，明文 HTTP 且无鉴权）**不要**发布到公网；远程部署改用页面上的
>    「手动提交回调」，或仅 ``127.0.0.1:18080:18080``；
> 3. 反代若与 uvicorn 不同机，两者之间也应是内网可信链路；
> 4. **数据导入/导出默认不强制链路**（`BACKUP_REQUIRE_TLS` 默认关）：反代/CDN 终止 TLS 的
>    部署里容器内只看得到明文 + 非回环对端，强制检查会把浏览器明明是 https 的用户误拒。
>    若把 8765 公网**明文直暴露**，请设 `BACKUP_REQUIRE_TLS=1`：非 HTTPS 且非本机直连的
>    请求直接 400，伪造 `X-Forwarded-Proto` 也不能绕过——备份含全部账号凭证，明文传输
>    等同于凭证外泄。

### 数据持久化

- `./data` → `/app/data`：数据库 + SECRET_KEY（**必须挂载**，否则重建容器后用户/账号丢失）
- `./auths` → `/app/auths`：兼容 auto-checkin-master 凭证目录（预留）
- `./logs` → `/app/logs`：运行日志

## 桌面安装包（Windows / macOS / Linux）

不想装 Docker/Node/Python 时，可以直接用桌面安装包：

- **技术栈**：Tauri（Rust 窗口/进程）+ Vue3 + TypeScript 启动页 + 内置 Python 3.12
  后端 + 随包 Node 22（插件运行时/验证码求解器）；业务与 Docker 版是同一套 FastAPI
  应用与页面。
- **获取**：GitHub Actions 的 `desktop-installers` 工作流手动触发，下载
  `desktop-windows-x64` / `desktop-macos-arm64` / `desktop-macos-x64` /
  `desktop-linux-x64` artifact；推送 `v*` 标签会自动发布到 GitHub Release。
- **产物**：Windows NSIS `.exe`（当前用户安装，无需管理员）、macOS `.dmg`
  （Apple Silicon / Intel）、Linux `.AppImage` + `.deb`。
- **数据位置**：安装目录只读，数据库/密钥/插件都在用户数据目录（菜单「应用 →
  打开数据目录」）；升级/卸载不删数据。管理面优先 `127.0.0.1:8765`，被占用会顺延并
  记录在 `DATA_DIR/desktop.json`，反代 Base URL 为 `http://127.0.0.1:<port>/v1`。
- **未签名说明**：社区构建没有代码签名/公证；Windows 可能提示 SmartScreen，macOS
  首次需右键打开。正式分发时再配证书即可（见文档）。
- **Docker 不受影响**：`Dockerfile` / `docker-compose.yml` 不引用桌面文件，服务器
  部署继续按上面的 Docker 方式。

完整构建、签名、排查与维护说明见
[docs/desktop.md](docs/desktop.md)。

## 本地开发（不用 Docker）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8765 --reload
```

## 平台接入说明（与 auto-checkin-master 一致）

> 本节记录各平台上游链路细节。若要**接入一个新平台 / 安装第三方插件**（压缩包、GitHub），
> 插件包结构与 PlatformSpec 编写规范见 [docs/plugins.md](docs/plugins.md)。

- **WorkBuddy（国内版）**：`POST copilot.tencent.com/v2/plugin/auth/state` 发起 → 浏览器腾讯 SSO 登录 → 服务端轮询 `/v2/plugin/auth/token`；签到 `POST www.codebuddy.cn/v2/billing/meter/daily-checkin`（Bearer 鉴权）；刷新 `/v2/plugin/auth/token/refresh`（refreshToken 放 body）
- **WorkBuddy（国际版）**：上游是 **`www.workbuddy.ai`**（与国内版完全独立，凭证不通用）。以下链路整体参考开源项目 [workbuddy2api-hub](https://github.com/ardeyouxipianyi/workbuddy2api-hub)（详见 `后续维护参考.md` 第 5b 节）：
  - **授权**：`POST www.workbuddy.ai/v2/plugin/auth/state?platform=CLI` → 浏览器打开 workbuddy.ai 登录页 → 服务端轮询 `GET /v2/plugin/auth/token?state=`（`code 11217` = 仍在等待）；登录后另取 `GET /v2/plugin/login/account?state=` 补昵称
  - **刷新**：`POST /v2/plugin/auth/token/refresh`，refreshToken 走 **`X-Refresh-Token` 头**（不在 body）、`X-Auth-Refresh-Source: plugin`，响应可能多包一层 `data.data`；过期时间取新 token 的 JWT `exp`
  - **额度**：`POST /v2/billing/meter/get-user-resource`（body 与国内版同构：`ProductCode=p_tcaca` / `Status=[0,3]` + 到期区间），响应 `data.Response.Data.Accounts[]`。国际版**没有**企业接口、免费/付费包拆分与签到状态接口
  - **模型清单**：`GET /v2/enterprises/personal/models`（同一路径，模型挂在 `data.agents[].models` 下）。⚠️ 这个端点**面向 CLI、比桌面端窄**：实测只回 18 条，其中 5 条是桌面端档位别名（`default-model`/`fast-model`/`balanced-model`/`primary-model`/`deep-model`，不是可依赖的模型身份），而 `deepseek-v4.1-flash` / `gpt-6-astra` / `grok-4.7` / `kimi-k2.8-preview` 等**根本不在里面**。因此清单按参考实现的做法合成：**静态表打底 + live 元数据逐字段覆盖 + live 独有的新模型追加**（别名与补全通道/区域变体剔除），既不漏模型，上游上新也不用发版
  - ⚠️ **上游强制要求首条消息是 system**：缺了直接 `HTTP 400 code 11-128 first message is not system prompt`（实测 `deepseek-v4.1-flash` / `hy3` 等一致）。反代会在首条非 system 时自动补一条中性提示（`You are a helpful assistant.`），客户端不带 system 也能用；国内版无此要求，行为未改
  - ⚠️ **新账号要先激活试用**：刚注册的 workbuddy.ai 账号在激活试用前，对话接口回 `429 code 14017 The trial version is not yet activated`，**额度接口也取不到权益包**。激活只发生在官方侧（官方客户端/网页端完成登录与开通），三方接口没有对应端点——本系统如实提示「试用版尚未激活：请先用官方客户端或网页端登录该账号一次」，不会把「查不到」当成「剩余 0」
  - ⚠️ **上游报错不会被当成 0 额度**：网关 500、错误信封等一律按失败上报（带 HTTP 状态码/业务码与可读原因）；只有「上游确实回了空权益包」才是正常的 0
  - **身份头**：除 Bearer 外需 `X-User-Id` / `X-Domain: www.workbuddy.ai` / `X-CodeBuddy-Request: 1` / `Accept-Language: en-US`，以及按 uid **稳定派生**的设备指纹 `X-Machine-ID` / `X-Session-ID`（`md5("machine:<uid>")[:36]` / `md5("session:<uid>")[:36]`，同一账号不漂移、不同账号不关联）；对话走 CLI 身分（`CLI/2.117.2 CodeBuddy/2.117.2` + `X-Product: SaaS`），计费/刷新走桌面身分（`WorkBuddy/5.5.2`）
  - **「签到」= 每日活跃对话**（国际版无签到接口）：桌面身分轻量对话（`/v2/chat/completions`，模型默认 `deepseek-v4.1-flash`，免费档，可用 `WBINTL_DAILY_MODEL` 改）**不单独计数**；真正计数的是网页端云 agent 会话——`POST /console/as/conversations/` 建会话 → `GET .../{id}/session` 取沙箱 `link`/`token`/`sessionId` → **接上沙箱**（ACP over streamable HTTP：`GET <link>` 取 `Acp-Connection-Id`，再 `POST <link>` 发 `initialize` → `session/load` → `session/prompt`）→ 轮询 `GET .../{id}` 到 `status=completed`。只建会话不接沙箱会永远停在 CREATING 且不计活跃（见 `clients/wb_webagent.py`）。跑完写当天闸门（凭证里的 `lastDailyActivity`），当天后续调度跳过，失败不写、下次巡检重试
- **Trae**：Trae 授权页会校验 `auth_callback_url`，**必须**使用官方回调 `http://127.0.0.1:18080/authorize`（自定义回调地址会让授权页报「网络错误」）。应用内嵌了与 `login.py` 一致的 18080 回调服务：用户登录成功 → 平台跳转本机 18080 → 服务端捕获参数并用 `ExchangeToken` 换 accessToken → 前端轮询完成添加。**Docker 部署必须映射 `18080:18080`**，且用户浏览器要能访问宿主机的 18080（本机/局域网部署默认满足）
- 签到 `POST api.trae.cn/trae/api/v2/ug/checkin_credits/claim`（Cloud-IDE-JWT + `x-device-id` 设备去重，服务端限流 9074 自动重试 3 次）
- **Qoder**（qoder.com.cn 国内版）：OAuth 设备授权（PKCE，`challenge_method=S256`）→ 服务端轮询 `openapi.qoder.com.cn/api/v1/deviceToken/poll` 拿 device token → `/api/v1/userinfo` 补 uid/name，也支持直接粘贴 PAT（`POST /algo/api/v3/user/jobToken` 交换）。签到走 `GET /sash/api/v1/me/campaigns` → `POST .../campaigns/{id}/claim`（仅需 device token + `cosy-clienttype: 10`，无需签名），每日 100 Credits。**额度**走普通 Bearer `GET openapi.qoder.com.cn/api/v2/quota/usage`（+ `/api/v2/user/plan`）；**模型清单/反代**走 **cosy 签名协议**（RSA+AES 会话密钥，`Authorization: Bearer COSY.<payload>.<md5sig>`，自定义 base64 编码），设备指纹按 uid 稳定派生。反代为**强制流式 SSE 信封**（`{body, statusCodeValue}`），请求体基于 `clients/qoder/baseprompt.json` 模板（含 Qoder 系统提示与工具定义）动态填充
  - ⚠️ **两条鉴权链路务必区分**（实测 2026-09）：`openapi.qoder.com.cn` 下的 userinfo / plan / quota 与签到 `/sash/*` 只认**普通 `Authorization: Bearer <deviceToken>`**；`gateway.qoder.com.cn/algo` 下的模型清单 / 聊天 / jobToken 必须用 **cosy 签名**。给前者加 cosy 签名会 `401 TOKEN_INVALID`，给后者用普通 Bearer 会 `403 Signature invalid`
  - **令牌续期**（实测 2026-09-30 更新）：device token（`dt-`）约 30 天过期，可用 `POST openapi.qoder.com.cn/api/v1/deviceToken/refresh`（body `{"refresh_token":"drt-..."}`，普通 JSON、无需签名）换取新 dt/drt（二者同时轮换，响应含 `expires_at`）。签到/额度遇 401 会自动用 refreshToken 换新并重试一次；临期（<24h）也会在签到前主动续期，续期失败才提示重新授权。早期文档所称「无刷新端点、有效期至 9999 年」已不成立（`drt-` 提交 jobToken 交换仍会 `personal token is invalid`，那不是续期通道）
- **ZCode**（zcode.z.ai / z.ai 国际站，Coding Plan）：CLI 服务端中介 OAuth（`POST zcode.z.ai/api/v1/oauth/cli/init` → 浏览器打开 `authorize_url` 登录 → 服务端轮询 `GET .../oauth/cli/poll/{flow_id}`），登录同时用 OAuth 凭证兑换 BigModel/Z.AI API Key（额度用尽时的回退通道）。**额度**走 `GET zcode.z.ai/api/v1/zcode-plan/billing/balance`（Bearer 业务 JWT，`data.balances[]`）；**活动福利领取**走 `GET .../billing/preview`（免验证码）→ `POST .../billing/claim`（**必须带阿里云无痕验证参数**）；**反代**走 Anthropic Messages 协议 `POST zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages`，本服务翻译为 OpenAI 兼容
  - ⚠️ **Plan 凭证不可续期**：`zcodejwttoken`（Plan 通道与 billing 的 Bearer）只能由 OAuth 登录下发，没有 refresh grant，**失效只能重新授权**（与其它平台不同）。注意 `POST api.z.ai/api/auth/z/login` 换出的是**另一种业务 token**（仅供兑换 API Key），不是 Plan 凭证，别拿它当续期。本平台不做主动续期，过期由调用侧 401 暴露
  - ⚠️ **「签到」= 发现并领取活动套餐**（ZCode 无签到接口）：ZCode 的福利是上游**不定时投放**的活动套餐，领取需阿里云无痕验证。本系统把「签到」实现为「`billing/preview` 拉可领计划 → 自动过码 → 逐个 `billing/claim` → 汇报入账」；`1003 已领取` 视为幂等成功。手动「全部签到」/ 定时调度 / 页面「立即领取全部」（`POST /api/zcode/claim/auto`）三处都会**真正领取**。领取成功后自动刷新额度（反代冷却只由真实调用失败产生，不因入账提前解除）
  - ⚠️ **验证码（阿里云无痕）需真浏览器**：服务端用 `captcha_node/solver.js`（puppeteer-core + 系统 Chrome/Edge/Chromium）自动求解，Docker 镜像**已内置 Node + Chromium**；本机部署需 `captcha_node` 下 `npm install` 且装有 Chrome/Edge。**缺依赖时自动降级**为「只发现、页面过码领取」，平台功能不会不可用。⚠️ 领取请求必须同时带 `X-Aliyun-Captcha-Verify-Region`（缺该头即使 verifyParam 有效也 3007）
  - ⚠️ **反代 Plan 通道复用同一验证码池**：反代每次请求从池里取一枚（只读、不阻塞）；池空时 Plan 通道请求提示重新过码，或自动降级到该账号的 API Key 回退通道（无需干预）
  - ⚠️ **版本门槛**：上游疑似按客户端版本门槛投放活动套餐，钉旧版会让 `billing/preview` 恒空。`app/clients/zcode/constants.py` 的 `CLIENT_APP_VERSION` 是唯一真相源，发现 preview 恒空先核对它是否落后于官方现行版
- **自定义提供商**（任意 OpenAI 兼容上游）：「添加提供商」只需**名称 + baseUrl**（填到域名或 `/v1` 一级均可，系统自动归一：请求 `{base}/chat/completions` 与 `{base}/models`）。鉴权固定 `Authorization: Bearer <apiKey>`，Key 不过期、无刷新
  - **账号 = API Key**：每个 Key 在提供商平台根下是一个账号，粘贴保存时先请求 `{base}/models` 校验连通性；账号可启停/参与反代/加入聚合路由，提供商可编辑（改 baseUrl 会同步刷新其全部账号凭证）与删除（级联删分组与账号）
  - **图标自动获取**：创建/修改 baseUrl 后自动从上游站点抓 favicon（`{root}/favicon.ico` → 首页 `<link rel=icon>` 声明 → `apple-touch-icon.png`，按魔数识别 png/ico/svg/webp/gif），树/额度卡/模型目录直接显示；抓取失败显示通用图标，且图标接口被访问时后台限频懒重试（自愈），编辑弹窗可手动「重新获取」
  - **模型清单**：动态 `GET {base}/models`（1h 缓存 / 5min 负缓存），失败回退提供商上手填的静态模型表；`/v1/models` 以 `<路由前缀>/<模型>` 暴露
  - **额度**：自动尝试 one-api/new-api 风格 `GET {base}/dashboard/billing/subscription`（`hard_limit_usd`）+ `GET {base}/dashboard/billing/usage`（`total_usage`，美分）；任一端点不支持则额度显示「—」，不影响反代与调度
  - **签到/续期**：无此概念——签到调度与 token 保活自动跳过该平台
- **商汤小浣熊**（xiaohuanxiong.com，参考 [Agent2API](https://github.com/aimod-cc/Agent2API) `providers/raccoon`）：额度 `GET /api/web/points/v1/balance`（`available_points` + 四个钱包字段）；**签到 = 桌面端登录积分链路**——`GET /api/web/office/v3/setting_info`（按天幂等发放）→ `GET /api/web/points/v1/bills` 核对今日入账（按**北京时间**自然日）。**续期** `POST {auth}/refresh`（body `{"refresh_token": ...}`）；模型清单 `GET {llmBase}/model_catalog`；反代 `POST {llmBase}/chat/completions`（Bearer，body 原样透传）
  - **网页登录**：`GET {main}/code/authorize?login_source=desktop&appname=办公小浣熊客户端&state=…&desktop_callback=loopback&redirect=http://127.0.0.1:18080/auth/callback` → 登录后跳回 loopback 回调（带 `code`/`state`）→ 服务端校验 state 后 `POST {auth}/login_with_authorization_code` 换 token。本机部署由内置 18080 回调服务自动完成；服务器部署收不到用户本机回调，前端提供「粘贴回调链接」入口
- **AutoClaw**（智谱 autoglm，国内版 / 国际版，参考 [Agent2API](https://github.com/aimod-cc/Agent2API) `providers/autoclaw`）：两地是**两套域名**（国内 `autoglm-acceleration-api.zhipuai.cn` / 国际 `autoglm-api.autoglm.ai`），在系统里是两个并列平台根。所有 userapi 请求带客户端指纹头 `X-Auth-Sign = MD5("{appId}&{ts}&{appKey}")`（秒级时间戳）；**签到** `POST /autoclaw-proxy/proxy/autoclaw-task-complete` body `{"task_id":"daily_signin"}`（`already_completed` = 今天已签）；**额度** `GET /agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw`（v2 失败回退 v1 `wallet-instances`）；**续期** `POST /userapi/v1/refresh`，`400002` 时降级 `/userapi/v1/agent-refresh`；签到后会额外打一次 `POST /userapi/v1/user-info` 触发官方「登录活跃」活动福利（幂等、失败不影响签到结论）。**模型名**：`auto`（`zai_auto` 自动选型）、`glm-5.3`（`zaicoding_` Coding Plan 通道）、`glm-5.3-flash`（`zai_` 通道）；`glm-5.3` 的免费额度用完时上游回 403 `code 810000`，这不是登录失效——改用 `glm-5.3-flash` / `auto` 即可。**令牌寿命**：accessToken 恰好 24h（JWT `iat→exp`），refreshToken 约 30 天；本仓库对 AutoClaw 用 5 分钟临期窗口 + 每小时主动轮换一次 refreshToken（与官方客户端语义一致），不要套用其它平台的 24h 窗口，否则每条路径都会各刷一次、并发轮换互相作废
  - **国际版 OAuth**：`POST /userapi/overseasv1/oauth-captcha-config` 取阿里云验证码配置 →
  浏览器内加载阿里云 SDK 完成**滑块/人机验证**（官方强制风控，服务端无痕求解不可靠）→
  `.../{zai|google}-oauth-url` 取授权页 → 登录后回
  `http://127.0.0.1:18080/auth/callback-google`（Google，本机部署由内置回调服务自动接住；
  服务器部署把地址栏链接粘贴回来）→ 服务端 `.../{zai|google}-oauth-login` 换 token。
  默认使用 **Google**；Zai 端点实测常被上游边缘风控拦成 HTTP 405，可改用 Google 或粘贴凭证。
  ⚠️ 若直连国际站返回 405，请给服务设置 `HTTPS_PROXY`（走代理后实测 200）
  - **国内版**：`oauth-captcha-config` 返回 `enabled:false`（上游没有 OAuth），登录走
  手机验证码 `POST /userapi/v1/agent-send-code` → `POST /userapi/v1/agent-login/`
  （`platform:"web"`；验证码字段必须是 JSON 数字），也支持粘贴凭证
  - **反代**：`POST {userapi}/autoclaw-proxy/proxy/autoclaw/chat/completions`。认证头是 **`X-Authorization`**（不是 `Authorization`），`X-Request-Model` 填完整路由 ID（如 `zaicoding_glm-5.3`），body.model 填裸模型名。⚠️ 上游有两道闸：`max_tokens` 取 30~8192 的小正整数会被 406 拒收（网关已归一到 10000）；system 首句必须**以 `You are a personal assistant running inside OpenClaw.` 开头并带 `## Tooling` 段**，网关会自动前置身份前缀并改写外来 harness 身份句
- Token 有效期一般 1~2 周~2 个月；refreshToken 失效后需在网页上重新授权。**短信登录平台（Loomy / AutoClaw 国内版）不同**：额度标「登录已失效」的账号行会出现钥匙图标，点它进入「重新登录」，默认用手机号 + 验证码，也可切到「Cookie / 凭证」粘贴 session；恢复的是原账号，名称/分组不变，无需重复添加。「添加账号」撞上同一 uid 时也会引导恢复已有账号而不是报错。Loomy 账号页显示的「有效期」只是登录时按 14 天估的展示值，过了日期**不代表真失效**（以请求实际返回为准）。ZCode 见上：JWT 可自动续期；自定义提供商的 API Key 不过期，无需续期

## API 一览（均需登录，Cookie 会话；数据按用户隔离）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/login` `/logout` `/setup` | 用户体系（首个注册用户自动成为管理员；`/register` 仅未初始化时可用） |
| GET/POST | `/api/users` `PATCH/DELETE /api/users/{id}` | 用户管理（**仅管理员**） |
| GET | `/api/tree` | 平台→分组→账号树（仅本人数据） |
| POST/PATCH/DELETE | `/api/tree/group[/{id}]` | 分组增改删（移动/重命名） |
| PATCH/DELETE | `/api/tree/account/{id}` | 账号重命名/启停/移动/删除 |
| POST | `/api/accounts` | OAuth 完成后落库 |
| POST | `/api/accounts/{id}/reauth` | **重新授权**：新凭证覆盖已有账号（保留分组/备注名/启用状态），清空失效快照并后台刷新+签到 |
| GET | `/api/accounts/{id}/reauth-check` | 重新授权可用性校验（真实请求一次额度接口） |
| POST | `/api/oauth/workbuddy/start` `/poll` | 设备授权流程（`start` 可带 `account_id` 走重新授权） |
| POST/GET | `/api/oauth/trae/start` `/poll` | 回调流程（回调由内嵌 127.0.0.1:18080 服务接收） |
| POST/GET | `/api/oauth/qoder/start` `/poll` | Qoder 设备授权流程（PKCE，服务端轮询 `deviceToken/poll`） |
| POST | `/api/oauth/qoder/pat` | 用 PAT（个人访问令牌）添加 Qoder 账号 |
| POST/GET | `/api/oauth/zcode/start` `/poll` | ZCode CLI 服务端中介授权流程（登录同时兑换 API Key） |
| GET | `/api/zcode/claim/preview` | 拉取 ZCode 账号可领活动套餐（免验证码）+ 验证码配置（并 best-effort 上报激活事件） |
| POST | `/api/zcode/claim` | 手动提交领取（需 `verify_param`，由浏览器过码产生）；成功后刷新额度，不提前解除反代冷却 |
| POST | `/api/zcode/claim/auto` | **服务端自动过码并领取该账号全部可领套餐**（页面「立即领取全部」；与签到同一逻辑） |
| GET/POST | `/api/zcode/captcha` | 反代 Plan 通道的验证码缓存状态 / 回填验证参数 |
| GET | `/api/zcode/captcha/config` | 阿里云验证码 SDK 初始化参数（sceneId/region/prefix） |
| GET | `/api/zcode/captcha/solver` | 自动过码求解器状态（是否就绪 / 缺什么 / 池内 token 数） |
| GET | `/api/zcode/accounts/{id}/credential` | ZCode 凭证状态（Plan JWT 是否可解析到期 / 是否失效 / 是否有 API Key 回退） |
| POST | `/api/checkin/run` `/api/checkin/run/{id}` | 全部/单账号签到 |
| GET/DELETE | `/api/logs` | 日志查询/清空 |
| GET/POST | `/api/settings` | **当前用户**的签到 cron / 随机偏移 / 日志保留期设置 |
| GET/POST | `/api/settings/wbintl` | **全局**（仅管理员）：WorkBuddy 国际版运行参数（每日活跃模型 / 网页通道 / 等待上限），存 meta 表、改完立即生效 |
| POST | `/api/settings/wbintl/reset` | **全局**（仅管理员）：三项一起恢复默认（回到环境变量/内置默认值） |
| GET/POST | `/api/settings/cooldown` | **全局**（仅管理员）：反代「冷却消除」——每平台三选一（关闭 / 无差别消除 / 有余额消除；POST 传 `{modes: {平台id: 模式}}`，未提交的平台即为关闭），平台账号**全部冷却**时按模式解冷却，立即生效 |

| GET | `/api/quota` | 本人全部账号额度缓存 + 汇总（`?refresh=1` 触发后台刷新） |
| POST | `/api/quota/refresh` `/api/quota/refresh/{id}` | 刷新全部 / 单账号额度 |
| POST | `/api/quota/refresh-missing` | 只补齐「无额度快照」的账号（导入后免防抖立即刷新） |
| GET | `/api/quota/status` | 额度刷新进度 |
| GET/POST | `/api/apikeys` | 反代 API Key 列表/创建（仅本人 Key；创建时 `key` 可选，留空自动生成） |
| PATCH/DELETE | `/api/apikeys/{id}` | Key 启停/改名/删除 |
| GET/DELETE | `/api/proxy/logs` | 反代调用日志查询/清空 |
| GET | `/api/proxy/status` | 反代模型目录（`?refresh_models=1` 强制刷新动态模型，WorkBuddy/Trae/Qoder/ZCode/OpenCode Zen） |
| POST | `/api/backup/export` | 导出**加密** JSON 备份（仅本人数据，需 `password` 加密口令；兼容 9router 格式） |
| POST | `/api/backup/import` | 导入 JSON 备份（写入本人名下；加密文件需附 `password`，明文文件无需） |

> 跨用户的资源 id（账号/分组/Key/流程）一律返回 404（不暴露存在性）。

### 反代接口（`/v1/*`，API Key 鉴权，无需 Cookie）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI Chat Completions（支持 `stream`） |
| POST | `/v1/responses` | OpenAI Responses API（Codex CLI 等；⇄ chat 双向转换，支持 `stream`） |
| POST | `/v1/messages` | Anthropic Messages API（`x-api-key` / Bearer 鉴权；⇄ chat 双向转换，支持 `stream`） |
| POST | `/v1/embeddings` | OpenAI Embeddings（向量模型；**仅自定义提供商**支持，非流式透传） |
| POST | `/v1/images/generations` | 生图入口（OpenAI images 形态） |
| GET | `/v1/models` | 模型列表（`平台/模型` 格式） |
| GET | `/v1/health` | 健康检查 |

> **Key 与账号的归属**：每个 API Key 只能调度**创建它的用户**名下的账号；不带 Key 的请求
> 无法确定账号归属，返回 401（`PROXY_REQUIRE_KEY=false` 仅跳过 Key 有效性校验，仍建议带 Key）。

### 模型列表（`/v1/models`）

模型名统一为 `平台/模型`（如 `trae/glm-5.2`、`workbuddy-intl/gpt-6-astra`、`qoder/auto`、`zcode/GLM-5.3`、`opencode-zen/mimo-v2.6-flash-free`）。
**WorkBuddy（国内版/国际版）、Trae、Qoder、ZCode、AutoClaw、OpenCode Zen 支持动态拉取**上游可用模型，失败时回退内置默认表：

| 平台 | 动态来源 | 说明 |
|---|---|---|
| WorkBuddy | `GET copilot.tencent.com/v2/enterprises/personal/models` | Bearer 鉴权 + IDE 头，返回含 `supportsImages` / `maxInputTokens` 等能力字段 |
| WorkBuddy 国际版 | `GET www.workbuddy.ai/v2/enterprises/personal/models` | 同一路径，模型挂在 `data.agents[].models` 下；区域独占模型（`gpt-*` / `gemini-*` / `grok-*`）只在国际版可用 |
| Trae | `POST trae-api-cn.mchost.guru/api/ide/v1/get_detail_param` | 解析 `config_info_list[].config_name` |
| Qoder | `GET gateway.qoder.com.cn/algo/api/v2/model/list?Encode=1` | cosy 签名鉴权，取 `assistant` 类目 `enable=true`，透传 `context_config.token_count` 为窗口 |
| ZCode | 由账号额度快照（`billing/balance` 的 `show_name`）推导 | 上游**无独立模型目录接口**，模型由套餐余额窗口决定；名称大小写敏感（`GLM-5.3`），小写别名由 `MODEL_NAME_MAP` 归一 |
| OpenCode Zen | `GET opencode.ai/zen/v1/models` | **无需账号**，实时拉取上游全部模型后只保留 `*-free`（免费层仅放行这些）；无 `context_length` 字段，按 `PROXY_ZEN_CONTEXT_LENGTH`（默认 128K 保守值）公告窗口 |
| AutoClaw | `GET {userapi}/autoclaw-proxy/proxy/autoclaw-model-config` | 签名头 + Bearer；条目可裸字符串或对象，`routeId` 即 `X-Request-Model`，`creditConsumptionLevel` 原样透传（低/中/高）；缓存 5 分钟，失败回上次成功结果或静态表 |

> **OpenCode Zen 是无账号平台**：不走账号池（`pool.VIRTUAL_ACCOUNTS` 虚拟账号）、
> 不出现在账号树/签到/额度/备份，调用时自行注入免费层指纹（`opencode/latest/<ver>/cli`
> UA、`ses_` 规范会话双头、强制流式、`tools` 核心工具官方真定义），缺一即 403
> `FreeTierError`。推理走 `opencode.ai/inference`，模型清单仍走 `opencode.ai/zen`。
> 校验口径与收紧风险见 `后续维护参考.md` 第 6 节。

**缓存策略**（对齐 trae2api）：

- **成功缓存 1h**：命中期内直接返回，不重复请求上游
- **失败负缓存 5min**：拉取失败后 5 分钟内不再重试，立即回退默认表
- **回退兜底**：无可用账号、账号登录失效或上游报错时回退默认表，接口始终可用
- 账号从反代账号池中按健康度选取，**依次尝试最多 3 个候选账号**（池内可能有登录失效账号）

模型名为上游 ID **透传**，因此静态表未列出的模型同样可以直接调用。WorkBuddy 侧还做了两项
规范化：剔除图片生成等非对话模型（`text-to-image` tag），并去掉客户端思考变体后缀
（`kimi-k3-1` → `kimi-k3`，后端只按基础 ID 路由）。

每个模型都带 `context_length`（上下文窗口 token 数），下游客户端按此窗口使用：
WorkBuddy 透传上游 `maxInputTokens`；Trae **透传上游 `get_detail_param` 下发的
`context_window_tokens`**（官方模型 dev 窗口多为 200000、custom_model_1M 系为
1000000），上游未给时回退 `PROXY_TRAE_CONTEXT_LENGTH`（默认 200000）；
ZCode 上游不单独下发窗口，按 `PROXY_ZCODE_CONTEXT_LENGTH`（默认 200000，GLM-5.3 公开窗口）公告。

**消耗倍率**：WorkBuddy / Trae / Qoder 的模型清单里带倍率，`/v1/models` 对拉到倍率的模型额外
下发 `rate` 字段（数值，越小越省，`0` 表示不扣积分）。各平台上游字段名与格式完全不同，
由各平台解析层统一成 `rate`：

| 平台 | 上游字段 | 格式与说明 |
|---|---|---|
| WorkBuddy | `credits` | 字符串，形如 `"x0.79 credits"`。前缀 `x` 与后缀 ` credits` 都可能缺失（实测有 `"x0.79"`），故用正则 `x\s*([\d.]+)` 抽取数字。`x0.00` = 不扣积分；`auto` 等浮动计价模型无此字段 |
| Trae | `display_contact_config.consumption_rate.data.rate` | **嵌套 JSON 字符串**（需二次 `json.loads`），实测 0.01～1.83。`custom_model_*` 自建模型与部分 subagent 无此块。同一 JSON 内另有 `discount` 块（会员折扣），实测其 `is_discount_matched=false` 即折扣未生效，故只取基准 `consumption_rate`，不叠加折扣 |
| Qoder | `price_factor` | 数值，实测 0.0～1.4；`0` 为免费档（如 Qwen3.8-Flash）。同响应还带 `original_price_factor` / `is_free` / 错峰折扣 `promotion`，当前未展示 |

> ⚠️ 倍率是**各平台自定的相对基准值，只在同平台内可比，不可跨平台比价**（WorkBuddy 的
> `default` 为 x2.20，而 Qoder 最贵的 Kimi-K3 才 1.4，差异来自各家内部定价基准不同）。
> OpenCode Zen 是免费层，上游不下发倍率；拉取失败回退静态兜底表时同样没有倍率
> （上游未下发），故 `rate` 须按**可选字段**处理。

**Trae MAX（长上下文）模式** 默认开启（`PROXY_TRAE_MAX_MODE=all`）：请求会附带
`is_max_mode` / `chat_model_mode` / `custom_model` 参数，让上游按长上下文路径处理，
并把 `prompt_max_tokens` / `context_window_size` 声明为完整上下文（默认
936000 / 1000000，见 `PROXY_TRAE_MAX_PROMPT_TOKENS` / `PROXY_TRAE_MAX_WINDOW`）。
三个取值：`all`（默认，一律开）、`auto`（仅当估算上下文超过 dev 窗口
×`PROXY_TRAE_MAX_MODE_RATIO` 时才开，省积分）、`off`（关闭，退回 dev 窗口）。

> ✅ **与思考强度无关**：`reasoning_effort`（思考强度）等推理参数不会影响 MAX，
> 各档位（none/low/medium/high）都照常开最大上下文。请求体里已有的
> `chat_model_mode` / `is_max_mode` 也不会导致跳过——只有客户端**显式
> `is_max_mode=0`** 才是关闭 MAX，其余情况一律补齐 MAX 参数与窗口声明。

> ⚠️ **上下文大小取决于这里声明的窗口，不是上游下发的 `dev` 值**。上游
> `get_detail_param` 实测几乎只下发 `context_window_tokens.dev`（官方模型
> 200000），而 MAX 参数下单请求 900K tokens 仍正常返回（1.1M 才报 4026
> 上下文超限）。此前沿用 dev 值声明，等于把反代上下文压回 200K——这是
> 「反代上下文比桌面端小」的根因。`/v1/models` 的 `context_length` 同样按
> MAX 窗口上报，否则下游客户端会按 200K 提前截断。
>
> ⚠️ 不要改用 `model_name=<模型>__max` 后缀：实测该写法被上游以 4023
> 「model is unknown」拒绝；`is_max_mode` 参数写法才被接受。

「API 反代」页顶部有 **可用模型** 卡片，按 WorkBuddy / WorkBuddy 国际版 / Trae / Qoder / ZCode 分区展示，标注来源：

| 标识 | 含义 |
|---|---|
| `实时拉取` | 成功从账号动态获取，显示更新时间 |
| `拉取失败` | 拉取失败已回退默认表，并显示失败原因 |
| `默认列表` | 尚未拉取，点「刷新模型」即可获取 |

模型名右侧以灰色小字标注消耗倍率 `(x0.79)`，与模型 id 的正文色区分，便于挑便宜档位；
上游未下发倍率的模型只显示名称。点击任一模型名即可复制（复制的是模型 id，不含倍率）。
点「刷新模型」强制重新拉取动态平台。

卡片头部有 **ID / 名称** 切换（在「刷新模型」左侧）：

- **ID**（默认）：显示实际调用时要填的模型 ID（等宽字体），如 `qoder/qmodel_38max`
- **名称**：显示上游下发的显示名称（正文字体、主色，与 ID 视觉上区分），如 `Qwen3.8-Max`

切换只影响**展示**，复制始终复制 ID——名称不能直接填给客户端。无显示名或名称为占位符
（Trae 的 `sagitta`/`aquila` 下发 `-`）的模型在名称模式下仍显示 ID，避免出现空 chip 或
无法辨认的 `-`。各平台名称覆盖率不同：WorkBuddy 29/29、Qoder 14/14、Trae 27/43
（`custom_model_*` 自建模型与部分 subagent 上游没给名字）、OpenCode Zen 0/10
（上游清单只有 `id`/`object`/`created`/`owned_by`，没有名称字段），后两者在名称模式下
基本等同于 ID 模式。悬停任一 chip 可看到另一种写法（`ID：...` 或 `名称：...`）便于对照。
该偏好存在浏览器 `localStorage`，刷新或切换页面后保持。

> ⚠️ 模型列表与账号额度相互独立：即使额度已用尽，仍能拉到该账号的模型清单；
> 实际调用时才由上游按额度返回 `14018 额度已用尽`（WorkBuddy）、`4008`（Trae）。

## OpenAI 兼容反代

把已授权账号反代为标准 OpenAI API。入口：**侧栏 → API 反代**。

### 快速接入

1. 在「API 反代」页点「新建 Key」，复制形如 `sk-...` 的 Key
2. Base URL 填 `http://<主机>:8765/v1`，API Key 填上一步的 Key
3. 模型名格式为 `平台/模型`：
   - `workbuddy/glm-5.2`、`workbuddy/glm-5.3`、`workbuddy/deepseek-v4-pro` 等
   - `trae/DeepSeek-V4-Pro`、`trae/glm-5.2` 等（Trae 模型名透传，未列出的也可尝试）
   - `zcode/GLM-5.3`、`zcode/GLM-5-Turbo` 等（ZCode 走 Anthropic 上游，Plan 通道需先在「账号管理」页完成一次人机验证；无缓存时自动降级到该账号的 API Key 回退通道）
   - `codebuddy/*`、`cbcn/*` 为 WorkBuddy（国内版）别名；`workbuddy-intl/*`、`wbintl/*`、
     `codebuddy-ai/*` 为国际版别名；不带前缀时用 `PROXY_DEFAULT_PLATFORM`

```bash
curl http://localhost:8765/v1/chat/completions \
  -H "Authorization: Bearer sk-你的Key" \
  -H "Content-Type: application/json" \
  -d '{"model":"workbuddy/glm-5.2","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

### 多格式入站（Responses / Messages / Embeddings）

同一账号池与调度，四种客户端协议（对齐 my-ai-api 的 inbound 形态）：

| 入站格式 | 端点 | 说明 |
|---|---|---|
| OpenAI Chat | `/v1/chat/completions` | 原生形态，上游直通 |
| OpenAI Responses | `/v1/responses` | `instructions`/`input`/`function_call` 项 ⇄ chat 消息；`reasoning.effort` → `reasoning_effort`；流式按 `response.*` 事件序列回放（`output_item.added` → `output_text.delta` → `response.completed`）。`previous_response_id` 忽略（网关无状态，历史由客户端拼进 `input`） |
| Anthropic Messages | `/v1/messages` | `system`/`tool_use`/`tool_result`/图片块 ⇄ chat；`thinking.budget_tokens` → `reasoning_effort`；流式按 `content_block_*` 事件回放，流中错误帧转 `event: error` |
| OpenAI Embeddings | `/v1/embeddings` | **向量模型透传**（仅自定义提供商）：请求体原样转发 `{base}/embeddings`、只改写 `model`，响应原样返回并把 `model` 改回客户端请求名；复用账号轮转/冷却，非流式 |

Responses / Messages 的转换是**双向**的：工具调用（tool_use ↔ function_call）、
思考文本（reasoning_content ↔ thinking / reasoning item）、usage 计数都对齐；
聚合路由（入口模型）在两种格式下同样可用，流中成员失败的续写对客户端不可见。

```bash
# Anthropic Messages（如 Claude 生态工具）
curl http://localhost:8765/v1/messages \
  -H "x-api-key: sk-你的Key" -H "Content-Type: application/json" \
  -d '{"model":"myrelay/gpt-x","max_tokens":256,"messages":[{"role":"user","content":"你好"}]}'

# 向量模型（自定义提供商下）
curl http://localhost:8765/v1/embeddings \
  -H "Authorization: Bearer sk-你的Key" -H "Content-Type: application/json" \
  -d '{"model":"myrelay/text-embedding-x","input":"你好"}'
```

### 调度与容错

- 仅 **启用** 且账号设置中勾选「参与 API 反代」的账号加入调度（账号管理 → 编辑账号可切换）
- **账号级「优先使用该账号」**：账号设置里勾选后，该平台的反代**优先只用勾选的账号**；勾选的账号
  对**当前模型**全部不可用（停用 / 不反代 / 该模型真实失败后冷却中 / 凭证失效）才轮转其它账号，
  恢复后自动切回。多个勾选账号之间按剩余额度/闲置时间/成功率评分轮转。
  **额度快照不参与分层**（0 / 查不到都仍先试，只有真实调用失败才冷却）。
  没有账号勾选时与历史行为完全一致。勾选账号可用时会改绑已有会话粘性
- 多账号轮转：请求失败自动换号重试（直到该模型下没有可用账号），并按剩余额度/闲置时间加权选号
- **Trae 双积分透明消耗**：Trae 账号的「通用积分」与「Work 积分」分属两个上游通道（SOLO `llm_utils_chat` 消耗通用、`create_agent_task` 消耗 Work）。调度时按额度快照决定**通道偏好**：有通用积分先走 SOLO，通用耗尽或 SOLO 冷却时同账号自动切换到 Work 通道，**work 积分与通用积分一样被反代透明消耗**（对外模型名/用法不变）。冷却按 `(账号, 通道, 模型)` 独立，一侧/一个模型失败不拖累另一侧/其它模型。额度快照只用于通道偏好与评分，**不触发冷却**。界面按模型明细显示「部分模型冷却」，说明其它模型仍在服务
- 冷却状态机（**模型级，只有真实调用失败才触发**）：`401/403` → 账号登录失效（需重新授权；ZCode 的 403 若为验证码挑战则降级为限流冷却，不误杀账号；Qoder 的 403 若为当日计费上限 `code 110 Billing daily count exceeded` 同样降级为额度冷却，凭证其实有效）；**账号侧失败**（Trae `1005/4008`、WorkBuddy `14018`、Qoder `110`/`112` 额度不足、ZCode `1005` 额度用尽，以及 `4011`/`429` 限流与上游 5xx）→ **失败当下即冷却该模型 30s**；连续失败 30s→60s→2min→4min 递增（成功即清零），收敛「上游按日/按模型限额」的账号。冷却中重复失败会被**跳过**（不重置时长）。**请求侧错误**：404 冷 60s，其它累计 3 次冷 10min，同样落在模型级条目。额度快照不触发冷却；登录失效/账号级风控仍按账号级处理。**冷却解除只有三条出路**：① 自然到期（后台只清理过期条目，不刷新额度、不回溯冻结）；② 页面「手动恢复」；③ **平台全部冷却时的自动解冷却**（需管理员在「设置 → 反代冷却消除」为该平台选无差别消除或有余额消除；登录失效与账号级风控账号不在清除范围）——调用成功、签到、额度刷新、领奖入账都不会把冷却中的模型重置回可用
- 上游用 **HTTP 200 + 流内错误**（Trae SOLO `event: error`、WorkBuddy SSE 错误帧）下发业务错误的场景已覆盖：未输出内容前抛错换号并冷却**该模型**；已输出内容后透传错误事件并记为失败日志
- 会话粘性：同一 `X-Session-ID` 的请求优先复用同一账号（提升上游缓存命中）

### 聚合路由（入口模型）

入口：**侧栏 → 聚合路由**。把多个「平台/模型」聚合成**一个对外模型名**，客户端只填这个名字，
由本系统按所选**路由方式**决定先试谁、失败后回退其余成员。

- **入口模型**：对外模型名不能含 `/`（含 `/` 会被当作平台前缀直连），也不能与平台别名同名。
  支持说明、启用/停用、拖拽排序（入口模型之间、成员之间都可拖）。入口模型本身就是顶部那条
  泳道：点泳道即选中该入口模型进行编辑。
- **添加成员**：配置区按 6:4 左右分栏——左侧是成员编辑，右侧是「可拖拽的模型配置」。
  把右侧任意 `平台/模型` 标签拖到左侧成员列表（插到某行前/后），或拖到上方泳道即可加入。
  每个成员可单独调整**权重**与启用状态，并展示该成员的实测统计。
- **路由方式（routing_mode，详情面板下拉，默认顺序）**：
  - `顺序（ordered）`——严格按成员配置顺序从上到下尝试：第一个成员不行（全部账号
    失败）才换下一个，纯故障转移；**权重不影响顺序**。
  - `粘性（sticky）`——同一会话固定先用同一个成员（加权一致性哈希，权重越大越容易
    命中，命中上游 prompt cache）；该成员失败后仍回退到其余成员。

  两种方式都保留「成员失败就继续试下一个」的语义，只改变**先试谁**。v1.0.9 曾提供的
  「最小首字节 / 最大输出速度」已下线（性能数据不再参与路由）；库里的旧值在 v1.0.10
  迁移中回落为顺序。成员「权重」只在粘性模式生效。
- **回退（failover）**：一个成员失败就换下一个；不设总尝试预算、也不设单成员
  账号上限——失败账号/模型立刻进冷却，`pick` 试完该平台当前可用账号后自然选不出号，
  真实上游尝试天然有界。上游返回「请求级错误」（参数/模型名类 4xx）时成员内不再
  换号，但**跳过该成员继续下一个**——换个平台/模型可能就好了；全部成员失败才把
  最后一个错误透传给客户端，也不计入成员健康度。**流式中途失败不断开客户端**：
  已输出的正文拼进上下文（追加一条 assistant 消息）交给下一个成员「接着写」，
  客户端看到的是一条连续的 SSE 流；全部成员失败时发一帧 OpenAI 风格错误事件 +
  `[DONE]` 收尾。账号级风控（unusual activity）只让该账号进 2h 冷却，不在请求内
  放大成平台级禁令；同请求仍会尝试其它账号/成员。
- **平台熔断**：路由前按平台检查账号池。若该平台下所有参与反代的账号都不可用
  （登录失效、账号级风控/冷却；成员自己的模型在真实失败冷却中），该平台成员在
  排序前/尝试前跳过，不再逐个模型空跑；管理页成员行显示「熔断中」。**额度快照与
  并发满载不参与熔断判定**（满载是暂态，轮到后仍会硬尝试）。全部成员都被熔断时
  返回 `503 no_healthy_account`，请求不会发往上游。无账号的平台不按熔断处理（仍走
  原有的「无可用账号」结果）；有账号但全部停用 / 未参与反代同样视为熔断。
- **成员统计（entry_member_stats，v1.0.9，仅供展示）**：每次成员尝试记录
  `attempts/success/failure`，成功时记录**首字节耗时**与**输出速度**（EWMA，样本数
  独立累计）、最近一次样本与最近错误。流式请求的首字节 = 发起到第一个上游 chunk；
  非流式没有首字节概念，用完整响应耗时（同量纲可比）。输出速度取 usage 的
  completion/output tokens ÷ **首字节之后**的生成时长，上游不报 usage 时按输出文本量
  估算（流式与非流式同一口径）。**超时/挂起按负速度样本记账**：等待了这么久却输出
  0 token，会把速度 EWMA 拉低并记一个最差首字节；客户端主动断开不计入成员成败。
  统计内存优先、写穿 DB 且同一成员最多每 3 秒落一次；管理页成员行**只展示
  `首字节 / 输出速度`**（可用性成功率、暂无样本、不可用等状态不再展示），
  不再提供「重置统计」按钮（`POST /api/entries/{eid}/stats/reset` 接口仍保留）。
  直连 `平台/模型` 的请求不写入该表。这些数据不参与路由决策。
- **测活**：成员区标题右侧的波形图标按钮（`title` / `aria-label` 为「并发测活」）
  会对该入口下**全部成员（含已停用）并发**发一条最小非流式
  请求（`Reply with OK`，`max_tokens=64`），几秒内返回每个成员的结果：`可用 · 耗时` /
  `不可用` / `超时` / `无可用账号`。每个成员行另有独立的「测活」按钮，只对该成员
  发一条请求，**不消耗其它成员的额度**，结果只更新该行。两者都是手动触发，会消耗
  少量上游额度；同一入口的批量测活与单成员测活互斥（单成员之间可并行），重复点击
  会提示稍候。结果只用于当前页面展示，不写入统计、不影响路由顺序。
- **粘性 key**：优先取客户端会话头（`X-Session-ID` / `X-Conversation-ID` / `session-id`），
  没有时用「system prompt + 第一条 user 消息」的文本指纹——这一段在整个会话生命周期内不变，
  同一会话后续轮次已改动内容也不会让粘性漂移。
- **思考强度覆盖**：每个入口模型可单独配置，「模式」决定是否忽略客户端在请求里传的强度：
  - `不覆盖（跟随请求）`——默认，请求里有什么就透传什么，一个字节都不动；
  - `强制覆盖（忽略请求）`——无论客户端传了什么，一律用配置的档位；
  - `仅补齐（请求没传时才用）`——保留客户端的显式选择，只在完全没传时补上配置值。

  档位为 `none / minimal / low / medium / high / xhigh / max`，其中 `none` 是**删除强度字段**
  （等价关闭思考）。覆盖时会把客户端三种常见写法一并清掉——`reasoning_effort`、
  `reasoning.effort`（Responses 风格）、`thinking.budget_tokens`（Anthropic 风格）——统一写回
  `reasoning_effort`，避免同一请求里出现互相矛盾的强度声明。该配置**只作用于入口模型**，
  直连 `平台/模型` 的请求不受影响；泳道头会显示 `high` / `无思考` 这样的徽章标明当前生效档位。
- **实时流向**：页面顶部为每个入口模型**常驻一条泳道**，**同一入口模型的并发请求合并成一条**：
  卡片宽度够时泳道**两列并排**（不够自动回落单列），泳道内部三段（客户端 · 入口模型 · 成员分支）
  从左到右铺开，两段虚线吃掉剩余宽度，所以宽屏下连线自动变长、右侧不留空白。
  **一条请求显示为一颗点**：蓝点从客户端沿连线走到它实际命中的那条成员分支，
  响应回来时**同一颗点原路从右往左退回**——成功是绿圆点、失败是红方块，方向与成败都一眼可辨；
  请求中途回退到下一个成员时，点从分叉口继续往下走，而不是重头再来。
  成员胶囊上的小数字是各成员累计的 `进行中 / 成功 / 失败` 次数（`命中` / `回退` / `停用` 以小徽章标出）。
  右侧药丸给出耗时与「每分钟完成数」，最右状态徽章显示 `处理中 ×N` / `完成 ×N` / `失败 ×N`。
  空闲时连线退回静态虚线，泳道常驻不消失；**点泳道即等于选中该入口模型**的配置。
  直连 `平台/模型` 按「平台/模型」聚合——同一个直连模型的并发也只占**一张**临时卡片
  （客户端 → 直连模型 → 账号），处理完淡出并移除。SSE 通道
  `GET /api/entries/flow/stream`，按用户隔离。
- **模型清单同源**：页面底部的可拖拽清单与「API 反代 → 可用模型」共用同一份目录快照，
  同样标注 `实时拉取` / `内置列表` / `拉取失败`（附原因）/ `默认列表`，并提供与反代页一致的
  **ID / 名称** 显示切换（共用同一份本地偏好）：ID 是调用时实际填写的模型名，
  名称是上游官方显示名（缺失或占位为 `-` 时回退 ID）。拖拽与复制始终使用真实 ID。
  拖拽时鼠标靠近窗口上下边缘会自动滚动页面；移动端按住约 0.2 秒即可拖动（触摸屏不触发
  原生 drag 事件，页面另走 Pointer Events 一套逻辑）。
- **调用日志**：入口模型调用会在「API 反代 → 最近调用」的模型列标注本次路由来源
  （`粘性` / `粘性回退` / `熔断跳过`；历史日志里的 `最快首字` / `最快输出` 等标注仍可正常显示），
  并在其后显示实际承接的上游模型名（`→ trae/DeepSeek-V4-Pro`）。

```bash
# 入口模型与直连模型共用同一个端点，只差 model 字段
curl http://localhost:8765/v1/chat/completions \
  -H "Authorization: Bearer sk-你的Key" \
  -H "Content-Type: application/json" \
  -d '{"model":"my-router","messages":[{"role":"user","content":"你好"}]}'
```

### 平台实现要点

- **WorkBuddy**：上游 `copilot.tencent.com/v2/chat/completions`（国际版为 `www.workbuddy.ai/v2/chat/completions`）本身是 OpenAI 兼容格式。强制流式（上游拒绝非流式）；自动中性化 agent 类 system prompt 以规避内容过滤；非流式请求由本地聚合。两个区域走同一个模块，按账号平台切换 URL 与身份头（国际版额外带 `X-User-Id` / `X-Domain` / 设备指纹 `X-Machine-ID`、`X-Session-ID` 与 `Accept-Language: en-US`）。
- **Trae SOLO**：上游 `trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat` 为自定义 SOLO 协议，服务端做请求改写与 SSE 事件（`output`/`token_usage`/`done`/`error`）到 OpenAI 的转换。请求携带完整客户端指纹头，设备 ID 按账号 uid 确定性派生（跨重启稳定）。模型表走同主机的 `/api/ide/v1/get_detail_param` 动态拉取（见上）。
- **Trae Work**（Work 积分通道）：上游 `api5-normal.mchost.guru/api/agent/v3/create_agent_task` 为 Trae Work 任务原生协议，消耗 **work_credits**。请求体只接受单条用户输入（本地把对话拍平为文本），下行事件 `plan_item`/`output`/`token_usage`/`done`/`error` 转换为 OpenAI 格式（`output` 为累计式文本，本地做增量去重）。使用 Work 专属 AppID/版本与设备指纹头。**对下游透明**：普通模型请求在通用积分耗尽时自动走此通道（内部替换为 Work 默认模型），响应仍回显请求的模型名。
- **额度查询**同样遵循上述指纹要求：Trae 额度接口（`api.trae.cn/trae/api/v2/pay/ide_user_ent_usage`）对新签发 JWT 会校验设备指纹，缺少完整指纹头会 401。
- **自定义提供商 / 小浣熊 / AutoClaw**：上游本身就是 OpenAI `chat/completions` 协议，走同一个通用透传模块 `services/proxy/openai_compat.py`（HTTP/2 直连、SSE 透传、非流式本地聚合）。差异只在端点与头：自定义提供商 `Bearer`（baseUrl 冗余存于账号凭证）、小浣熊 Bearer、AutoClaw `X-Authorization` + `X-Request-Model`（路由 ID）。AutoClaw 出站前还会把 `max_tokens` 小值归一到 10000、给 system 补 OpenClaw 身份前缀并改写外来身份句（见上「平台接入说明」）。**所有出站请求默认 `User-Agent: undici`**（`UPSTREAM_USER_AGENT` 可覆盖；平台模块自己设置的 UA 优先）：AutoClaw 国际版的阿里云边缘会拦截 `python-httpx`/`Python-urllib` 默认 UA 并回 405 `punish-loc: keepper`。

> 反代为本地进程内实现，凭证只在本机内存/数据库中流转；请勿将 8765 端口直接暴露到公网。

## 数据导入 / 导出

入口：**设置 → 数据导入 / 导出**（所有登录用户可用）。
**导出只包含当前登录用户自己的账号与分组**；导入写入当前用户名下，覆盖导入也只清空
自己的账号/分组，不影响其它用户。

> 🔐 **导出强制加密**：备份含全部账号 accessToken/refreshToken，导出时必须设置一个
> **只有你知道的口令**，服务端用 `PBKDF2-HMAC-SHA256`（600k 迭代）派生密钥、
> `AES-256-GCM` 加密后下载。导入时识别到加密文件会自动要求输入该口令。
> **口令不保存在任何地方，忘记后备份无法恢复。**
>
> 导入/导出前还有两道门槛（与加密互相独立）：
> 1. **二次核对登录密码**（step-up）：每次操作都要重新提交登录密码，服务端校验通过才执行
>    （错 5 次锁 15 分钟）。**口令默认就取这次输入的登录密码**，也可取消勾选改用自定义口令；
> 2. **强制安全链路**（可选加固，默认关）：设 `BACKUP_REQUIRE_TLS=1` 后仅允许 HTTPS 或本机
>    回环直连（见环境变量表）。登录密码、解密口令都不允许经明文 HTTP 传输——口令一旦在
>    链路上被截获，备份即等于明文。

### 导出

下载 `checkin-backup-<时间>.wcenc.json`，为加密信封（口令加密）。**口令默认＝本次输入的
登录密码**（页面上「使用登录密码作为口令」默认勾选）；改为自定义口令时至少 6 位、输两次。
两种口令都不落库、不回显，只用于本次加密。结构如下：

```jsonc
{
  "format": "wc-checkin-encrypted-backup",  // 加密信封标识（导入时据此索要口令）
  "version": 1,
  "cipher": "AES-256-GCM",
  "kdf": "PBKDF2-HMAC-SHA256",
  "iterations": 600000,
  "salt": "...",        // 每次导出随机
  "nonce": "...",       // 每次导出随机
  "ciphertext": "..."   // 加密后的原始备份 JSON（下述结构，base64）
}
```

解密后的**原始备份**顶层结构对齐 9router 备份：

```jsonc
{
  "settings": { ... },            // 9router 兼容占位
  "providerConnections": [        // 每个账号一条，9router 可直接识别
    {
      "provider": "codebuddy-cn", // workbuddy → codebuddy-cn；trae → trae
      "authType": "oauth",
      "name": "主号",
      "isActive": true,
      "accessToken": "...",
      "refreshToken": "...",
      "expiresAt": "2026-10-27T02:06:37.537Z", // ISO-8601（9router 格式）
      // 本系统扩展字段（9router 等会忽略）
      "wcPlatform": "workbuddy",
      "wcGroupPath": ["公司", "研发"],
      "wcUseFirst": true          // 账号级「优先使用该账号」，往返保留
    }
  ],
  "wcCheckin": {                  // 本系统无损还原所需（分组树/设置/签到结果）
    "version": 1, "groups": [...], "accounts": [...]
  }
}
```

- **平台映射**：WorkBuddy（国内版）↔ `codebuddy-cn`，WorkBuddy（国际版）↔ `codebuddy-ai`，
  Trae ↔ `trae`；`expiresAt` 统一为 ISO-8601。
- 分组树、启停状态、签到时间等 9router 无对应概念的字段放在 `wcCheckin` 与 `wc*` 扩展字段里。
- `wcCheckin.settings.schedule / scheduleOffset` 为该用户自己的签到设置。
- 加密口令至少 6 位；同一口令两次导出因随机 salt/nonce 而密文不同。

### 导入

支持三种来源，可一次选择多个文件：

1. **本系统备份（加密）**：识别到 `format=wc-checkin-encrypted-backup` 即弹出「输入解密口令」，
   解密后按 `wcCheckin` 段完整还原分组树、账号、启停状态与签到 cron 设置。
   **口令错误或文件被篡改会直接报错**（AEAD 完整性校验），且不会清空任何已有数据。
2. **9router 备份**（明文 `providerConnections` 数组）：导入 `codebuddy-cn`（WorkBuddy 国内版）、
   `codebuddy-ai` / `workbuddy-ai`（WorkBuddy 国际版）、
   `trae`（Trae）的 OAuth 连接；其它 provider（codex、gemini-cli、commandcode 等）与
   `authType=apikey` 会跳过并在结果中说明原因。明文文件无需口令。
3. **裸凭证**（明文 `auths/*.json` 单条或数组）：按字段自动识别平台（`userId`/`deviceId` → Trae，
   `uid`/`domain` → WorkBuddy，其中 `domain` 含 `workbuddy.ai` / `codebuddy.ai` 或 `realm=intl`
   判为**国际版**），也可用文件名（含 `trae` / `workbuddy` / `workbuddy-ai` / `intl`）辅助判断。无需口令。

导入选项：

- **合并导入**（默认）：追加账号，在本用户名下按 `(平台, UID)` 去重，已有账号跳过。
- **覆盖导入**：先清空**自己名下**的全部账号与分组，再导入（前端二次确认，后端要求 `confirm=true`）。

导入结果会展示成功数量、新建分组数，以及每一条跳过/失败的原因。

```bash
# 命令行示例（需登录 Cookie；每个请求都要带 login_password = 登录密码做二次核对，
# 且只允许 HTTPS 或本机 http://127.0.0.1 直连，否则 400）
# 导出：口令默认＝登录密码（use_login_password 可省略，默认 true）
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"login_password":"your-login-password"}' \
  -o backup.wcenc.json https://localhost:8765/api/backup/export

# 导出：自定义口令（至少 6 位；口令同样经加密链路传输，勿走明文 HTTP）
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"login_password":"your-login-password","use_login_password":false,"password":"your-strong-passphrase"}' \
  -o backup.wcenc.json https://localhost:8765/api/backup/export

# 导入加密备份：use_login_password=true 时口令＝登录密码，无需另传 password
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"login_password":"your-login-password","files":[{"name":"backup.wcenc.json","content":'"$(python -c 'import json;print(json.dumps(open("backup.wcenc.json",encoding="utf-8").read()))')"'}]}' \
  https://localhost:8765/api/backup/import

# 导入：自定义口令导出的备份
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"login_password":"your-login-password","use_login_password":false,"password":"your-strong-passphrase","files":[...]}' \
  https://localhost:8765/api/backup/import

# 导入明文 9router / 裸凭证：无需 password，但仍需 login_password
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"login_password":"your-login-password","files":[{"name":"9router.json","content":'"$(python -c 'import json,sys;print(json.dumps(open("9router.json",encoding="utf-8").read()))')"'}]}' \
  https://localhost:8765/api/backup/import
```

## WebDAV 双向同步（本地 ↔ 远程）

入口：**设置 → 数据与备份 → WebDAV 数据同步**（所有登录用户可用，只同步本人数据）。

适合「本地和远程各部署一套、希望账号增删自动保持一致」的场景。与导入/导出的区别是
**双向、增量、自动**：后台每 5 分钟（可改，最小 1 分钟）检查一次，也可点「立即同步」。

### 安全模型（三层，缺一不可）

| 层 | 做什么 | 防的是什么 |
|---|---|---|
| 传输层 | 强制 `https`（仅本机回环可用 `http`）；`follow_redirects=False`；TLS 证书默认校验（自签可填 CA 文件） | 中间人截获 Basic 认证口令；302 降级到明文；伪造 WebDAV 服务器 |
| 端到端 | 同步文件**上传前**用「同步口令」→ PBKDF2(600k) → `AES-256-GCM` 加密 | WebDAV 服务端本身、其备份/日志、链路中间人——都只能看到密文 |
| 落盘 | WebDAV 密码与同步口令经 `SECRET_KEY` → HKDF → AES-GCM 加密后存库 | 库文件被单独复制走（备份、快照、误提交）时直接拿到钥匙 |

因此**两台机器必须使用同一个同步口令**。口令不一致时会明确报「口令不匹配」并中止，
不会覆盖任何一边的数据。口令不会被回显（接口只回 `has_passphrase` 布尔值）。

### 同步范围与合并规则

同步对象：**账号**（含凭证）、**分组树**、**自定义提供商**。不含签到日志、反代日志、
用量统计、API Key、用户账号——这些是各部署本地的运行数据。

两端各自生成的数据库 id 必然不同，所以用**自然键**对齐：

- 账号 → `平台|uid`；无 uid 时（自定义提供商的 Key 账号）用 `平台|key:<密钥哈希>`
- 分组 → `平台|<父路径>/<名称>`
- 自定义提供商 → `slug`（路由前缀，每用户唯一）

合并以「上次成功同步的快照」为共同祖先做**三方合并**：

- 两端改的是**不同字段** → 都保住（字段级合并，不是整条覆盖）
- 改同一字段 → 本地优先（确定性，下一轮收敛后不再抖动）
- **凭证冲突 → 取 `expiresAt` 更晚的一方**。refreshToken 轮换是单向的，
  用旧 token 覆盖新 token 会让账号永久失效，所以这里不能按时间戳简单取新
- 删除 → **墓碑**（`deleted_at`）传播；「删除 vs 修改」冲突时**保留活记录**
  （删数据不可逆，宁可复活也不静默丢掉刚做的修改）
- 首次同步（远端无文件）→ 以本地为种子，**绝不删任何东西**
- 墓碑保留 90 天后清理，避免同步文件无限增长

### 删除按意图判定（智能同步）

旧版用「单轮待删 ≥5 条且占本地 ≥50% 就中止、等人工确认」的阈值保护。它分不清
「用户真删了 20 条」和「库被清空」——前者被误拦，后者点一次确认照样把事故传播出去。
现在改为**看删除意图**，不再需要任何人工确认：

| 情况 | 判定 | 动作 |
| --- | --- | --- |
| 本机 UI / 批量清理 / 覆盖导入删的 | 有意图（`db.sync_delete_journal` 有记录） | 墓碑直接传播，另一端同步删除 |
| 本地整库为空、无意图 | 重装 / 误清库 | **从远端拉回全部记录自愈**，绝不传播清空 |
| 远端文件缺记录且无墓碑 | 远端文件被回退 / 覆盖 | **把本地记录推回远端修复**，绝不删本地 |
| 本地非空、无意图的缺失 | 升级过渡等罕见情况 | 维持删除传播，但先存快照 |

含删除的轮次会把「删除前的整份状态」存进 `sync_state.meta.prev`，设置页据此出现
**「撤销上次删除」**按钮（`POST /api/sync/restore-snapshot`），一键把本地与远端
一起回滚到删除前；之后新加的内容不受影响。

删除意图日志与墓碑同寿命（90 天）自动清理，记录复活（重新添加 / 同步拉回 /
撤销快照）时立即作废。

### API

```bash
# 保存配置（口令留空 = 保持原值；口令不会回显）
curl -b cookies.txt -H 'Content-Type: application/json' -d '{
  "url":"https://dav.example.com/remote.php/dav/files/me/",
  "username":"me","password":"webdav-password",
  "directory":"ai-checkin","filename":"wc-checkin-sync.json",
  "passphrase":"shared-sync-passphrase","enabled":true,"interval_minutes":5
}' https://localhost:8765/api/sync/settings

# 测试连通性（可用未保存的表单值；不会写远端）
curl -b cookies.txt -X POST -H 'Content-Type: application/json' -d '{}' \
  https://localhost:8765/api/sync/test

# 立即同步一次（删除按意图自动判定，无需额外参数）
curl -b cookies.txt -X POST -H 'Content-Type: application/json' -d '{}' \
  https://localhost:8765/api/sync/run

# 撤销上一轮含删除的同步（回滚本地与远端到删除前快照）
curl -b cookies.txt -X POST -H 'Content-Type: application/json' \
  -d '{"confirm":true}' https://localhost:8765/api/sync/restore-snapshot

# 状态（含 last_error / records / last_ok_at / has_snapshot）
curl -b cookies.txt https://localhost:8765/api/sync/status
```

> ⚠️ 两套部署必须登录**同名用户**（同步文件里记的是用户名，不是随机 user_id）。
> 用户名不一致会中止并提示，避免把两个账号的数据混在一起。
> 不同用户想共用一个 WebDAV 目录时，给每个用户配**不同的子目录或文件名**。

## 后续维护参考

> ⚡ **主维护参考只有两个仓库**（上游改接口 / 加风控 / 换模型时，先看这两个）：
>
> 1. **[magpie-community/plugins](https://github.com/magpie-community/plugins)** —— 50+ 个平台的 OpenCode 插件式反代合集，社区活跃、跟进官方变化非常及时，覆盖本项目全部平台（`packages/zcode` / `trae` / `workbuddy` / `qoder` / `zen-free` / `raccoon` / `autoclaw`，另有 `kimi-desktop` / `kimi-work` / `kiro` / `cursor` / `minimax` / `grok` 等）。本项目近年几个关键修复都直接取自它：
>
> - **ZCode Start Plan「着装」风控**（领取活动套餐后对话通道被 405/3012 拦）：解法照抄 `packages/zcode` 的 `dress()` / `startHeaders()` / `prompt.mjs`——三段缓存 system 块、`<system-reminder>` 日期前置 turn、`metadata.user_id` 放设备号 JSON、Start Plan 专用头集；
> - **Qoder 错误语义**：quota/request 业务码集合、10605 队列等待重发、403+业务码不算登录失效（#98）；
> - **Trae 签到 9074 根因**：/cloudide 刷出的 JWT 不带设备，需走 DeviceProof 设备绑定刷新；签到 Electron 指纹；
> - **WorkBuddy 刷新形态**：refreshToken 走 `X-Refresh-Token` 头。
>
> 2. **[aimod-cc/Agent2API](https://github.com/aimod-cc/Agent2API)** —— **商汤小浣熊 / AutoClaw（国内 + 国际）两个平台的直接移植来源**，其桌面端 Rust 服务端（`desktop-tauri/src-tauri/server/src/server/core/providers/`）对这两家给出完整实现与逐条实测注释（业务码表、OAuth 轮询语义、system 白名单等）。改这两个平台前先读对应 `providers/<平台>/` 目录。
>
> **遇到「上游接口改版 / 风控收紧 / 新活动 / 凭证失效 / 模型上新」，先去这两个仓库看最新实现再动手**，不要凭记忆硬改。老牌三方仓库（zcode2api、trae2api、qoder2api 等）更新滞后或已停更，**仅作对应单个平台的补充与协议考古**。逐平台对齐审计、Agent2API 目录映射与本仓库尚未移植的差距清单见 [后续维护参考.md](后续维护参考.md)（第 9 节）。

<details>
<summary>各单平台补充参考（非主维护对象，仅对应平台出问题时查阅）</summary>

| 参考项目 | 用途 |
|---|---|
| [9router](https://github.com/decolua/9router) | WorkBuddy 反代参考 |
| [workbuddy2api-hub（wb-proxy）](https://github.com/ardeyouxipianyi/workbuddy2api-hub) | WorkBuddy 国际版（workbuddy.ai）全链路参考：双区域配置、`X-Refresh-Token` 刷新、每日活跃网页会话（ACP）驱动、区域独占模型 |
| [trae2api](https://github.com/JeffHu0912/trae2api) | Trae 反代参考 |
| [CodeRelay-tools](https://github.com/Senguk520/CodeRelay-tools) | WorkBuddy 动态模型清单 + 图片接口参考 |
| [WorkDaddy](https://github.com/babygoton/WorkDaddy) | WorkBuddy 额度可视化参考 |
| [TraeWorkAssistant](https://github.com/smart-open/TraeWorkAssistant) | Trae 额度查询参考 |
| [auto-checkin](https://github.com/iicookies/auto-checkin) | WorkBuddy / Trae 签到参考（本仓库前身） |
| [qoder2api](https://github.com/Zhengyuuuui/qoder2api) | Qoder 签到 / 额度 / 反代 / OAuth（cosy 签名协议、SSE 信封、`baseprompt.json`）参考 |
| [opencode2api](https://github.com/jasonxu1145/opencode2api) | OpenCode Zen 匿名免费层口径参考（2026-10-14 收紧版） |
| [zcode2api](https://github.com/dengyie/zcode2api) | ZCode 全链路参考（CLI OAuth、业务 JWT 兑换、billing 额度/领取、阿里云无痕验证、Anthropic↔OpenAI 翻译、每账号桌面指纹） |
| [zcode-switch](https://github.com/pjpv/zcode-switch) | ZCode 凭证/额度/领取实证参考（`credentials.json` 形状、`billing/balance` 解析、无痕验证浏览器实现、JWT `exp` 判定） |

</details>

常见坑位速查：模型名必须为 `平台/模型` 格式；反代 Base URL 用动态 `{{ request.base_url }}v1`（勿硬编码端口）；路由需兼容 `/v1` 前缀变体；`proxy_logs` / `checkin_logs` 只存元数据不存请求体，日志按各用户保留期自动清理（默认 1 天，「设置 → 日志清理」可改，`0` 永不清理），另有每用户每类日志最多 500 条的兜底上限；反代调用日志落库即记账号名（`proxy_logs.account_name`），「最近调用」账号列显示 `平台 + 账号名`。
