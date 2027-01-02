# Web Auto Checkin — AI 福利签到与 API 反代平台

参考 [auto-checkin](https://github.com/iicookies/auto-checkin) 移植的 **Web 多账号版**：在网页上统一管理各平台账号，支持树状分组、手动/定时签到、活动福利领取、额度可视化与 OpenAI 兼容 API 反代。

> ⚠️ 第三方逆向接口，与官方无关，可能违反服务条款，接口随时可能失效，请自行评估风险。
>
> 📚 上游协议与风控排查记录见 [后续维护参考.md](后续维护参考.md)。

## 功能概览

- **多用户**：首次访问自动创建管理员，管理员在「设置 → 用户管理」添加普通账号；账号、分组、日志、反代 Key 严格按用户隔离，管理员也只能看到自己的数据
- **平台插件化**：每个平台是 `app/platforms/<key>/` 下的一个包（`spec.py` 声明标签/别名/鉴权流/凭证字段，client / oauth / proxy / credit 钩子同包）；新增平台 = 写一个目录并注册
- **插件中心**：管理员可见的插件市场与已安装列表，管理本仓库平台包与外部 Python 平台插件（安装 / 卸载 / 清理无账号插件 / 检查更新 / 一键升级 / 还原内置版本），支持上传 zip 或填 GitHub 仓库地址安装外部插件；平台插件有独立 semver，可脱离软件主体单独发版更新（见 [docs/plugins.md](docs/plugins.md)、[docs/plugin-market.md](docs/plugin-market.md)）
- **账号管理**：平台根 → 任意层级分组 → 账号，可命名标记、拖拽移动（不能跨平台）、启停、重新授权；停用仅表示不参与 API 反代，签到/续期/额度刷新照常执行
- **签到与调度**：手动单号/全部签到，内置 cron 定时调度（默认每天 7:00 / 14:00 / 18:00 各提前 0~30 分钟随机触发），每个用户可在「设置」页配置自己的时间
  - 具体签到动作由插件定义（如每日活跃、活动福利领取等）；不支持签到/续期的插件，调度自动跳过
- **token 自动维护**：按平台临期窗口自动刷新并持久化，停用账号也定时保活；凭证并发刷新走「同账号互斥 + 比较-再写」；仅当 refreshToken 被明确拒绝且 accessToken 已过期才标记登录失效
- **额度可视化**：账号树内联剩余额度与到期分布条，「额度」页汇总总积分与分片明细
- **OpenAI 兼容反代**：`/v1/chat/completions`、`/v1/models`，另支持 Responses、Anthropic Messages、Embeddings、Images；多账号轮转、模型级冷却、会话粘性；可把多个 `平台/模型` 聚合成一个入口模型（顺序 / 粘性 / 健康值三种路由方式）
- **数据备份**：导出强制加密（PBKDF2 + AES-256-GCM）的 JSON，兼容 9router 格式；导入支持本系统加密备份、9router 备份、`auths/*.json` 裸凭证
- **WebDAV 双向同步**：本地与远程两套部署自动增量同步账号、分组树、自定义提供商（三方合并、删除墓碑、意图判定防误删）
- **主题**：默认深色，可切浅色，偏好存浏览器本地

## 技术栈

- 后端：**FastAPI** + SQLite（标准库 `sqlite3`，WAL 模式，零 ORM）
- 前端：**Vue 3 + TypeScript + Vite**（`frontend/`，工程化组件；构建产物由 FastAPI 托管在 `/app-assets`，页面路由返回同一份 SPA 入口）
- 反代客户端：`httpx[http2]`，进程内实现
- 部署：**单容器** Docker Compose（镜像内多阶段构建前端）或 Tauri 桌面安装包（Windows / macOS / Linux）

## 快速开始

### Docker Compose

```bash
docker compose up -d --build
```

浏览器打开 `http://<主机>:8765`：

1. 首次访问设置管理员账号密码
2. 管理员在「设置 → 用户管理」添加普通账号（不开放自主注册）
3. 进入「账号管理」→「＋ 添加账号」，选择分组与平台完成授权
4. 点「▶ 全部签到」，或在「设置」里调整自动签到时间

> 构建期 apt 解析失败：compose 已启用 `build.network: host` 并自带重试；国内网络可在 `.env` 写 `APT_MIRROR=mirrors.aliyun.com`、`NPM_REGISTRY=https://registry.npmmirror.com`。容器内 DNS 异常时参考 `docker-compose.override.yml.example`。
>
> 镜像为**单容器多阶段构建**：`node:20` 阶段执行 `npm ci && npm run build` 产出 `frontend/dist`，运行时镜像再把产物复制到 `/app/frontend/dist`，由 FastAPI 直接托管（`/app-assets/*` + 页面路由）。不需要单独的 nginx / 前端容器。

#### 面板内版本更新（参考 ZJPanel 的做法）

管理员在「设置 → 关于系统」里可以：

1. **检查更新**：读取 GitHub 最新 Release，展示当前版本、最新版本与「更新了啥」（当前版本到最新版本之间每个 Release 的分类更新说明；多个版本可逐个展开）。
2. **一键更新**（仅 Docker Compose 部署可用）：拉取 `ghcr.io/my-search/ai-welfare-checkin-2api:vX.Y.Z` → 把本目录 `docker-compose.yml` 里的 `image:` 原地固定到该版本（保留 `docker-compose.yml.bak` 以便回滚）→ 用一次性 helper 容器执行 `docker compose up -d --no-build --remove-orphans` 重建服务。更新期间页面短暂断连属正常，新版本启动后会自动收敛状态并刷新页面；数据卷（`./data`）不受影响。

前提条件（`docker-compose.yml` 已默认配好，仍是**单容器**运行）：

- 挂载 `/var/run/docker.sock:/var/run/docker.sock`（镜像内只带了 docker CLI + compose 插件，不运行 dockerd；不额外启动常驻容器）
- 挂载部署目录 `.:/deploy`，并设置 `UPDATE_COMPOSE_FILE=/deploy/docker-compose.yml` 与 `UPDATE_CONTAINER_NAME=web-checkin`

> ⚠️ 挂载 docker.sock 等价于把宿主机 Docker 控制权交给本容器（更新接口仅管理员可调用）。不需要面板内更新时，可删掉 compose 里这两处挂载与 `UPDATE_*` 环境变量。
>
> 本机源码运行（非容器）只支持查看更新内容，不支持一键更新：请 `git pull` 并重启后端，或执行 `bash scripts/update.sh [vX.Y.Z]` 在宿主机侧等价更新。
>
> 宿主机探测不到部署目录时，在 compose 里显式设置 `UPDATE_HOST_DEPLOY_DIR=/宿主机/部署目录`。

#### 发布新版本

1. 修改 `app/version.py` 的 `DEFAULT_VERSION`（例如 `1.7.0`）；
2. 提交并打注记标签：`git tag -a v1.7.0 -m "v1.7.0：一句话版本概述" && git push origin v1.7.0`；
3. GitHub Actions 的 `Release` 工作流会校验 tag 与 `DEFAULT_VERSION` 一致 → 构建并推送 `linux/amd64` + `linux/arm64` 镜像到 GHCR（`:v1.7.0` 与 `:latest`）→ 用 `scripts/release-notes.sh` 按 Conventional Commits 生成分类 Release 说明并创建 GitHub Release。面板的「更新了啥」展示的就是这些说明。

#### 插件独立发版（与软件主体发版隔离）

平台插件（内置 `app/platforms/<pkg>/` 或独立外部插件 `ext_plugins/<pkg>/`）有独立版本号（`spec.py` 里每个 `PlatformSpec` 的 `version`，完整 semver），
改插件不必发软件主体，软件主体发版也不必动插件版本；新增平台可做成 `ext_plugins/<pkg>/` 独立插件包，不进入主体注册表：

1. 修改对应包 `spec.py` 里所有 `PlatformSpec` 的 `version`（同一包内必须一致，例如 `1.0.0` → `1.0.1`）；
2. 本地可先校验/试打包：`python scripts/plugin_release.py check plugin-<pkg>-v1.0.1`、`python scripts/plugin_release.py pack plugin-<pkg>-v1.0.1 --out dist`；
3. 提交并打注记标签：`git tag -a plugin-<pkg>-v1.0.1 -m "一句话插件更新说明" && git push origin plugin-<pkg>-v1.0.1`；
4. GitHub Actions 的 `Plugin Release` 工作流校验标签与 spec 版本一致 → 把对应包目录打成 `plugin-<pkg>-<version>.zip` → 创建 **prerelease**（不会干扰软件主体的 `/releases/latest` 版本检查）。

已部署实例在插件中心点「检查更新」即可发现并一键升级：内置包更新落到数据卷 `data/plugin_packages/<pkg>/`，
版本高于软件主体随附版本即生效（无需重建镜像/重启）；外部插件更新解压覆盖到 `data/plugins/<key>/`；
软件主体之后发版追平或超过内置覆盖包版本时覆盖包自动退场。自动更新同样覆盖内置包与发行索引里的外部插件。
没有发行版的外部插件：GitHub / zip 直链安装的记录来源，可在详情里「从来源更新」；本地上传 zip 的需重新上传覆盖。

### 本地开发

后端（热重载）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8765 --reload
```

前端（Vue 3 + TS + Vite，源码在 `frontend/`，开发服务器把 `/api`、`/v1`、`/static` 代理到 `127.0.0.1:8765`）：

```bash
cd frontend
npm install
npm run dev        # 开发：http://localhost:5173
npm run build      # 类型检查（vue-tsc）+ 生产构建 → frontend/dist
```

后端在 `frontend/dist/index.html` 存在时直接托管 SPA；缺失时页面会给出构建提示（`npm run build` 或重新 `docker compose up -d --build`）。

### 桌面安装包

Tauri + Vue3 + 内置 Python 3.12 / Node 22，与 Docker 版是同一套后端与页面；由 GitHub Actions 的 `desktop-installers` 工作流产出 `.exe` / `.dmg` / `.AppImage`，推送 `v*` 标签自动发布。数据存放在用户数据目录，升级/卸载不删除。详见 [docs/desktop.md](docs/desktop.md)。

## 环境变量

完整列表见 `docker-compose.yml`，以下为核心项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 定时任务时区 |
| `CHECKIN_SCHEDULE` | `0 7,14,18 * * *` | 默认签到 cron；用户在「设置」页独立覆盖 |
| `CHECKIN_SCHEDULE_OFFSET` | `-30` | 签到随机偏移分钟数（每个时间点提前 0~30 分钟） |
| `SESSION_TTL_HOURS` | `168` | 登录会话有效期（小时） |
| `SECRET_KEY` | 自动生成 | 建议显式设置；自动生成时持久化在 `data/` |
| `DB_PATH` | `/app/data/checkin.db` | SQLite 路径 |
| `PROXY_ENABLED` | `true` | 是否启用 `/v1` 反代接口 |
| `PROXY_REQUIRE_KEY` | `true` | 是否校验 sk- API Key（请求仍需带 Key 以确定账号归属） |
| `PROXY_DEFAULT_PLATFORM` | 见 `app/config.py` | 模型名未带平台前缀时使用的默认平台 |
| `PROXY_TIMEOUT` | `120` | 反代上游短请求超时（秒） |
| `PROXY_STREAM_IDLE_TIMEOUT` | `180` | 流式请求空闲读超时（秒），`0` 不限制 |
| `UPSTREAM_USER_AGENT` | `undici` | 出站 HTTP 兜底 UA，勿改为库默认值（部分平台会拦截 405） |
| 每日活跃参数 | 见 compose | 每日活跃任务参数，仅作首次默认值，面板设置优先 |
| `CHECKIN_WORKERS` | `4` | 批量签到并发数（部分插件的账号仍串行；设 `1` 退回完全串行） |
| `TOKEN_KEEPALIVE_HOURS` | `6` | token 保活巡检最大间隔（小时），`0` 关闭 |
| `LOG_RETENTION_DAYS` | `1` | 日志保留天数默认值，`0` 永不清理 |
| `UPDATE_IMAGE_REPO` | `ghcr.io/my-search/ai-welfare-checkin-2api` | 面板一键更新拉取的镜像仓库 |
| `UPDATE_COMPOSE_FILE` / `UPDATE_CONTAINER_NAME` | `/deploy/docker-compose.yml` / `web-checkin` | 容器内 compose 文件路径与自身容器名 |
| `UPDATE_HOST_DEPLOY_DIR` | 自动探测 | 宿主机部署目录（可选兜底） |
| `UPDATE_URL` / `UPDATE_GITHUB_TOKEN` | 见 `app/config.py` | 更新检查接口（GitHub Release）与可选限流令牌 |
| `COOKIE_SECURE` / `HSTS_ENABLED` / `HTTPS_REDIRECT` | `auto` / `false` / `false` | HTTPS 相关，全站 HTTPS 时再开 |
| `TLS_CERTFILE` / `TLS_KEYFILE` | 空 | uvicorn 直接起 HTTPS（生产推荐前置反代） |
| `BACKUP_REQUIRE_TLS` | `false` | 导入/导出是否强制 HTTPS 或回环直连 |

### 数据持久化

- `./data` → `/app/data`：数据库 + SECRET_KEY（**必须挂载**）
- `./auths` → `/app/auths`：兼容 auto-checkin-master 凭证目录（预留）
- `./logs` → `/app/logs`：运行日志

## 目录结构

```
app/
├── config.py / runtime_settings.py  # 环境变量 + 面板可改的全局设置（存 meta 表）
├── db/ + update.sql                 # SQLite 数据层与结构变更账本
├── main.py                          # FastAPI 装配
├── core/                            # 密码哈希 / 会话 / SECRET_KEY
├── platforms/<key>/                 # 每平台一个包：spec.py + client/oauth/proxy/credit 钩子
├── clients/                         # 跨平台协议实现（插件使用的客户端协议）
├── routers/                         # auth/tree/accounts/checkin/quota/apikey/proxy 路由
└── services/                        # checkin / quota / scheduler / proxy 反代分层
frontend/                            # Vue 3 + TS + Vite 前端工程（src/views、src/components、src/stores…）
static/                              # 样式（style.css）、平台 logo等静态资源
data/  Dockerfile  docker-compose.yml  requirements.txt
```

## API 反代

入口：侧栏 → **API 反代**，创建 `sk-` 开头的 Key 后：

- Base URL：`http://<主机>:8765/v1`
- 模型名：`平台/模型`（平台为已启用平台标识，如 `trae/<model>`），或聚合路由的入口模型名
- 未带前缀时使用 `PROXY_DEFAULT_PLATFORM`

| 端点 | 说明 |
|---|---|
| `POST /v1/chat/completions` | OpenAI Chat Completions（支持 `stream`） |
| `POST /v1/responses` | OpenAI Responses API（双向转换） |
| `POST /v1/messages` | Anthropic Messages API（双向转换） |
| `POST /v1/embeddings` | 向量模型（仅自定义提供商） |
| `POST /v1/images/generations` | 生图入口 |
| `GET /v1/models` | 模型列表 |
| `GET /v1/health` | 健康检查 |

```bash
curl http://localhost:8765/v1/chat/completions \
  -H "Authorization: Bearer sk-你的Key" \
  -H "Content-Type: application/json" \
  -d '{"model":"trae/<model>","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

调度要点：

- 仅「启用」且勾选「参与 API 反代」的账号参与调度；支持账号级「优先使用该账号」
- 失败自动换号重试，冷却键为 `(账号, 通道, 模型)`，只有真实调用失败才触发（30s→60s→2min→4min，成功清零）；额度快照只参与评分，不触发冷却
- 冷却解除只有三条出路：自然到期、页面「手动恢复」、管理员在「设置 → 反代冷却消除」开启的平台级自动解冷却
- 同一 `X-Session-ID` 优先复用同一账号（会话粘性）
- 聚合路由：把多个 `平台/模型` 聚合成一个入口模型（不能含 `/`），路由方式支持 `顺序` / `粘性` / `健康值`（按最近 30 次请求样本：成功率 → 首字节耗时 → 输出 tps 排序），成员失败自动回退；账号某模型失败仅冷却该账号的该模型，成员对应模型无可用账号时跳过，平台全部不可用时熔断跳过

## 数据备份与同步

- **导出**：强制加密 JSON（AES-256-GCM + PBKDF2 600k），仅含本人数据；默认以本次输入的登录密码为口令，也可自定义口令（至少 6 位），口令不落库
- **导入**：支持本系统加密备份、9router 明文备份、`auths/*.json` 裸凭证；支持合并导入（按 `平台 + UID` 去重）与覆盖导入
- **WebDAV 同步**：上传前用同步口令端到端加密，本地与远程双向增量同步账号、分组树、自定义提供商；凭证冲突取 `expiresAt` 更晚者，删除按墓碑传播且支持「撤销上次删除」

## 安全提示

- `8765` 是管理面（登录后可读取全部账号凭证）：公网部署请前置 Caddy/Nginx 做 TLS 终止并收回到 `127.0.0.1`，开启 `COOKIE_SECURE=1` / `HSTS_ENABLED=1`
- `18080`（部分插件的 OAuth 回调，明文且无鉴权）不要发布到公网；远程部署用页面上的「手动提交回调」
- 若将 8765 公网明文直暴露，请设 `BACKUP_REQUIRE_TLS=1`

## 文档索引

- [后续维护参考.md](后续维护参考.md)：各平台上游协议细节、排查与后续维护参考
- [docs/plugins.md](docs/plugins.md)：平台插件包结构与 PlatformSpec 规范
- [docs/plugin-market.md](docs/plugin-market.md)：插件市场与插件中心（平台包与外部 Python 插件）
- [docs/desktop.md](docs/desktop.md)：桌面安装包构建、签名与排查