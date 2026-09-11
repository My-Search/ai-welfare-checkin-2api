# Web Auto Checkin — WorkBuddy / Trae 自动签到平台

参考 [auto-checkin](https://github.com/iicookies/auto-checkin) 移植的 **Web 多账号版**：在网页上完成
WorkBuddy（腾讯 CodeBuddy 国内版）和 Trae（字节 Trae Work 国内版）的 OAuth 授权添加、
树状分组管理、手动/定时自动签到。

> ⚠️ 第三方逆向接口，与官方无关，可能违反服务条款，接口随时可能失效。请自行评估风险。

## 功能

- **首次访问建号**：系统无用户时，访问任意页面自动进入「创建管理员账号」页；之后可注册普通账号
- **OAuth 添加账号**：
  - WorkBuddy：设备授权流程（服务端轮询腾讯 SSO 授权状态）
  - Trae：浏览器回调流程（trae.cn 登录后跳转回本服务，自动 ExchangeToken）
- **树状管理**：平台根（WorkBuddy / Trae）→ 任意层级分组 → 账号
  - 分组/账号均可**命名标记**、重命名、拖拽移动（限制：不能跨平台）
  - 账号可启用/停用、单账号签到、删除
- **签到执行**：手动单号/全部签到；内置每日定时调度（cron，默认每天 09:05）
- **token 自动维护**：临期前 24h 自动刷新并持久化；失效账号明确标记「请重新登录」
- **额度可视化**：账号树内联「剩余 + 到期分布条」，独立「额度」页汇总总积分/通用·Work 拆分/分片明细。
  WorkBuddy 与 Trae 的额度包按剩余量与到期紧迫度分色展示（越淡越紧迫），悬浮显示来源/金额/到期时间。
- **OpenAI 兼容反代**：把已授权账号反代为标准 `/v1/chat/completions` + `/v1/models`，支持流式与非流式，
  可直接接入 Cline / Cursor / Continue 等工具；sk- API Key 鉴权 + 多账号轮转/冷却。详见下文。
- **日志**：每次签到记录状态与积分，支持按平台筛选、清空；反代页另有调用日志
- **数据导入/导出**（管理员）：一键导出 JSON 备份，格式兼容
  [9router](https://github.com/) 的 `providerConnections`；导入支持本系统备份、9router 备份
  及 auto-checkin-master 的 `auths/*.json`。可选「覆盖导入」先清空再导入。详见下文。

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
│   ├── db.py                  # SQLite 建表 + 访问函数（含额度/API Key/反代日志）
│   ├── main.py                # FastAPI 装配
│   ├── core/                  # 密码哈希/会话/SECRET_KEY
│   ├── clients/               # WorkBuddy/Trae 客户端（签到/刷新/额度/设备指纹）
│   │   ├── credit_parse.py    # 额度响应解析（WorkBuddy / Trae 统一结构）
│   │   └── trae_device.py     # Trae 设备指纹确定性派生
│   ├── routers/               # auth/tree/accounts/oauth/checkin/quota/apikey/proxy 路由
│   └── services/
│       ├── checkin_service.py # 签到执行
│       ├── quota_service.py   # 额度刷新与汇总
│       ├── scheduler.py       # cron 调度线程
│       └── proxy/             # OpenAI 兼容反代（http/catalog/pool/codebuddy/trae_solo）
├── templates/                 # 登录/仪表盘/额度/反代/日志/设置
├── static/                    # style.css / app.js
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
2. 进入「账号管理」→「＋ 添加账号」
3. 选择所属分组、填备注名，点击 **WorkBuddy 授权添加** 或 **Trae 授权添加**
4. 在弹出的新窗口完成平台登录；授权成功后账号自动落入所选分组
5. 点「▶ 全部签到」立即签到，或在「设置」里调整每日自动签到时间

### 环境变量（docker-compose.yml）

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 定时任务时区 |
| `CHECKIN_SCHEDULE` | `05 9 * * *` | 每日签到 cron（分 时 日 月 周），也可在网页设置里改 |
| `SESSION_TTL_HOURS` | `168` | 登录会话有效期（小时） |
| `SECRET_KEY` | 自动生成 | 建议显式设置；自动生成时持久化在 `data/` |
| `DB_PATH` | `/app/data/checkin.db` | SQLite 路径 |
| `PROXY_ENABLED` | `true` | 是否启用 `/v1` 反代接口 |
| `PROXY_REQUIRE_KEY` | `true` | 是否强制校验 sk- API Key（本机调试可设 `false`） |
| `PROXY_DEFAULT_PLATFORM` | `workbuddy` | 模型名未带平台前缀时的默认平台（`workbuddy`/`trae`） |
| `PROXY_TIMEOUT` | `120` | 反代上游短请求超时（秒） |

### 数据持久化

- `./data` → `/app/data`：数据库 + SECRET_KEY（**必须挂载**，否则重建容器后用户/账号丢失）
- `./auths` → `/app/auths`：兼容 auto-checkin-master 凭证目录（预留）
- `./logs` → `/app/logs`：运行日志

## 本地开发（不用 Docker）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8765 --reload
```

## 平台接入说明（与 auto-checkin-master 一致）

- **WorkBuddy**：`POST copilot.tencent.com/v2/plugin/auth/state` 发起 → 浏览器腾讯 SSO 登录 → 服务端轮询 `/v2/plugin/auth/token`；签到 `POST www.codebuddy.cn/v2/billing/meter/daily-checkin`（Bearer 鉴权）；刷新 `/v2/plugin/auth/token/refresh`
- **Trae**：Trae 授权页会校验 `auth_callback_url`，**必须**使用官方回调 `http://127.0.0.1:18080/authorize`（自定义回调地址会让授权页报「网络错误」）。应用内嵌了与 `login.py` 一致的 18080 回调服务：用户登录成功 → 平台跳转本机 18080 → 服务端捕获参数并用 `ExchangeToken` 换 accessToken → 前端轮询完成添加。**Docker 部署必须映射 `18080:18080`**，且用户浏览器要能访问宿主机的 18080（本机/局域网部署默认满足）
- 签到 `POST api.trae.cn/trae/api/v2/ug/checkin_credits/claim`（Cloud-IDE-JWT + `x-device-id` 设备去重，服务端限流 9074 自动重试 3 次）
- Token 有效期一般 1~2 周~2 个月；refreshToken 失效后需在网页上重新授权添加

## API 一览（均需登录，Cookie 会话）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/login` `/register` `/logout` | 用户体系（首个注册用户自动成为管理员） |
| GET | `/api/tree` | 平台→分组→账号树 |
| POST/PATCH/DELETE | `/api/tree/group[/{id}]` | 分组增改删（移动/重命名） |
| PATCH/DELETE | `/api/tree/account/{id}` | 账号重命名/启停/移动/删除 |
| POST | `/api/accounts` | OAuth 完成后落库 |
| POST | `/api/oauth/workbuddy/start` `/poll` | 设备授权流程 |
| POST/GET | `/api/oauth/trae/start` `/poll` | 回调流程（回调由内嵌 127.0.0.1:18080 服务接收） |
| POST | `/api/checkin/run` `/api/checkin/run/{id}` | 全部/单账号签到 |
| GET/DELETE | `/api/logs` | 日志查询/清空 |
| GET/POST | `/api/settings` | 签到 cron 设置 |
| GET | `/api/quota` | 全部账号额度缓存 + 汇总（`?refresh=1` 触发后台刷新） |
| POST | `/api/quota/refresh` `/api/quota/refresh/{id}` | 刷新全部 / 单账号额度 |
| GET | `/api/quota/status` | 额度刷新进度 |
| GET/POST | `/api/apikeys` | 反代 API Key 列表/创建 |
| PATCH/DELETE | `/api/apikeys/{id}` | Key 启停/改名/删除 |
| GET/DELETE | `/api/proxy/logs` | 反代调用日志查询/清空 |
| GET | `/api/proxy/status` | 反代账号池状态 + 模型列表 |
| GET | `/api/backup/export` | 导出 JSON 备份（仅管理员，兼容 9router 格式） |
| POST | `/api/backup/import` | 导入 JSON 备份（仅管理员） |

### 反代接口（`/v1/*`，API Key 鉴权，无需 Cookie）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI Chat Completions（支持 `stream`） |
| GET | `/v1/models` | 模型列表（`平台/模型` 格式） |
| GET | `/v1/health` | 健康检查 |

## OpenAI 兼容反代

把已授权账号反代为标准 OpenAI API。入口：**侧栏 → API 反代**。

### 快速接入

1. 在「API 反代」页点「新建 Key」，复制形如 `sk-...` 的 Key
2. Base URL 填 `http://<主机>:8765/v1`，API Key 填上一步的 Key
3. 模型名格式为 `平台/模型`：
   - `workbuddy/glm-5.2`、`workbuddy/glm-5.3`、`workbuddy/deepseek-v4-pro` 等
   - `trae/DeepSeek-V4-Pro`、`trae/glm-5.2` 等（Trae 模型名透传，未列出的也可尝试）
   - `codebuddy/*`、`cbcn/*` 为 WorkBuddy 别名；不带前缀时用 `PROXY_DEFAULT_PLATFORM`

```bash
curl http://localhost:8765/v1/chat/completions \
  -H "Authorization: Bearer sk-你的Key" \
  -H "Content-Type: application/json" \
  -d '{"model":"workbuddy/glm-5.2","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

### 调度与容错

- 仅 **启用** 且账号设置中勾选「参与 API 反代」的账号加入调度（账号管理 → 编辑账号可切换）
- 多账号轮转：请求失败自动换号重试（最多 3 个），并按剩余额度/闲置时间加权选号
- 冷却状态机：`401/403` → 账号登录失效（需重新授权）；`1005` → 权益不足冷却 12h；`429` → 限流 60s；连续错误 → 冷却 10min
- 会话粘性：同一 `X-Session-ID` 的请求优先复用同一账号（提升上游缓存命中）

### 平台实现要点

- **WorkBuddy**：上游 `copilot.tencent.com/v2/chat/completions` 本身是 OpenAI 兼容格式。强制流式（上游拒绝非流式）；自动中性化 agent 类 system prompt 以规避腾讯内容过滤；非流式请求由本地聚合。
- **Trae**：上游 `trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat` 为自定义 SOLO 协议，服务端做请求改写与 SSE 事件（`output`/`token_usage`/`done`/`error`）到 OpenAI 的转换。请求携带完整客户端指纹头，设备 ID 按账号 uid 确定性派生（跨重启稳定）。
- **额度查询**同样遵循上述指纹要求：Trae 额度接口（`api.trae.cn/trae/api/v2/pay/ide_user_ent_usage`）对新签发 JWT 会校验设备指纹，缺少完整指纹头会 401。

> 反代为本地进程内实现，凭证只在本机内存/数据库中流转；请勿将 8765 端口直接暴露到公网。

## 数据导入 / 导出

入口：**设置 → 数据导入 / 导出**（仅管理员可见，因备份文件包含账号凭证）。

### 导出

下载 `checkin-backup-<时间>.json`，顶层结构对齐 9router 备份：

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
      "wcGroupPath": ["公司", "研发"]
    }
  ],
  "wcCheckin": {                  // 本系统无损还原所需（分组树/设置/签到结果）
    "version": 1, "groups": [...], "accounts": [...]
  }
}
```

- **平台映射**：WorkBuddy ↔ `codebuddy-cn`，Trae ↔ `trae`；`expiresAt` 统一为 ISO-8601。
- 分组树、启停状态、签到时间等 9router 无对应概念的字段放在 `wcCheckin` 与 `wc*` 扩展字段里。

### 导入

支持三种来源，可一次选择多个文件：

1. **本系统备份**（含 `wcCheckin` 段）：完整还原分组树、账号、启停状态与签到 cron 设置。
2. **9router 备份**（`providerConnections` 数组）：导入 `codebuddy-cn`（WorkBuddy）与
   `trae` 的 OAuth 连接；其它 provider（codex、gemini-cli、commandcode 等）与
   `authType=apikey` 会跳过并在结果中说明原因。
3. **裸凭证**（`auths/*.json` 单条或数组）：按字段自动识别平台，也可用文件名
   （含 `trae` / `workbuddy`）辅助判断。

导入选项：

- **合并导入**（默认）：追加账号，按 `(平台, UID)` 去重，已有账号跳过。
- **覆盖导入**：先清空现有全部账号与分组，再导入（前端二次确认，后端要求 `confirm=true`）。

导入结果会展示成功数量、新建分组数，以及每一条跳过/失败的原因。

```bash
# 命令行示例（需登录 Cookie）
curl -b cookies.txt -o backup.json http://localhost:8765/api/backup/export
curl -b cookies.txt -H 'Content-Type: application/json' \
  -d '{"files":[{"name":"9router.json","content":'"$(python -c 'import json,sys;print(json.dumps(open("9router.json",encoding="utf-8").read()))')"'}]}' \
  http://localhost:8765/api/backup/import
```

## 后续维护参考

> 📌 本仓库参考了多个开源项目。**后续做功能维护时，先到对应上游项目确认最新实现与接口行为，再改动本仓库代码**，详见 [后续维护参考.md](后续维护参考.md)。

| 参考项目 | 用途 |
|---|---|
| [9router](https://github.com/decolua/9router) | WorkBuddy 反代参考 |
| [trae2api](https://github.com/JeffHu0912/trae2api) | Trae 反代参考 |
| [WorkDaddy](https://github.com/babygoton/WorkDaddy) | WorkBuddy 额度可视化参考 |
| [TraeWorkAssistant](https://github.com/smart-open/TraeWorkAssistant) | Trae 额度查询参考 |
| [auto-checkin](https://github.com/iicookies/auto-checkin) | WorkBuddy / Trae 签到参考 |

常见坑位速查：模型名必须为 `平台/模型` 格式；反代 Base URL 用动态 `{{ request.base_url }}v1`（勿硬编码端口）；路由需兼容 `/v1` 前缀变体；`proxy_logs` / `checkin_logs` 只存元数据不存请求体，日志自动保留最近 500 条。
