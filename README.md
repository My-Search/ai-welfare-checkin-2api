# Web Auto Checkin — WorkBuddy / Trae / Qoder 自动签到平台

参考 [auto-checkin](https://github.com/iicookies/auto-checkin) 移植的 **Web 多账号版**：在网页上完成
WorkBuddy（腾讯 CodeBuddy 国内版）、Trae（字节 Trae Work 国内版）和 Qoder（阿里 Qoder）的 OAuth 授权添加、
树状分组管理、手动/定时自动签到。

> ⚠️ 第三方逆向接口，与官方无关，可能违反服务条款，接口随时可能失效。请自行评估风险。

## 功能

- **首次访问建号**：系统无用户时，访问任意页面自动进入「创建管理员账号」页；之后由管理员在
  「设置 → 用户管理」添加普通账号
- **多用户数据隔离**：账号/分组/签到日志/签到时间/反代 Key/反代日志均按用户隔离，
  任何用户（含管理员）只能看到和操作自己的数据；管理员仅额外拥有「用户管理」权限
- **OAuth 添加账号**：
  - WorkBuddy：设备授权流程（服务端轮询腾讯 SSO 授权状态）
  - Trae：浏览器回调流程（trae.cn 登录后跳转回本服务，自动 ExchangeToken）
  - Qoder：PKCE 设备码流程（qoder.com 授权页登录后，服务端轮询取回 `dt-` token）
- **树状管理**：平台根（WorkBuddy / Trae / Qoder）→ 任意层级分组 → 账号
  - 分组/账号均可**命名标记**、重命名、拖拽移动（限制：不能跨平台）
  - 账号可启用/停用、单账号签到、删除
- **签到执行**：手动单号/全部签到；内置每日定时调度（cron，默认每天 09:05，随机偏移
  默认提前 30 分钟内随机），**每个用户可在「设置」页配置自己的签到时间**
- **token 自动维护**：临期前 24h 自动刷新并持久化；**禁用账号也定时保活**（后台巡检默认
  每 6 小时，临期才发请求），重新启用时登录状态仍然有效；refreshToken 被平台拒绝的账号
  标记「登录已失效，请重新授权」，重新授权后自动恢复保活
- **额度可视化**：账号树内联「剩余 + 到期分布条」，独立「额度」页汇总总积分/通用·Work 拆分/分片明细。
  WorkBuddy 与 Trae 的额度包按剩余量与到期紧迫度分色展示（越淡越紧迫），悬浮显示来源/金额/到期时间。
  Qoder 为单一额度（无通用/Work 拆分），按 `userQuota.remaining/total` + `nextResetAt` 展示。
- **OpenAI 兼容反代**：把已授权账号反代为标准 `/v1/chat/completions` + `/v1/models`，支持流式与非流式，
  可直接接入 Cline / Cursor / Continue 等工具；sk- API Key 鉴权 + 多账号轮转/冷却。
  **每个 Key 只能调度创建者自己的账号**。详见下文。
- **日志**：每次签到记录状态与积分，支持按平台筛选、清空；反代页另有调用日志
- **数据导入/导出**：一键导出 JSON 备份（**只含本人数据**，格式兼容
  [9router](https://github.com/) 的 `providerConnections`）；导入支持本系统备份、9router 备份
  及 auto-checkin-master 的 `auths/*.json`。可选「覆盖导入」先清空自己的账号再导入。详见下文。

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
│   ├── db.py                  # SQLite 访问函数 + 版本账本迁移（init_db 执行 update.sql）
│   ├── update.sql             # 数据库结构变更账本（-- VERSION:x.y.z 分块，改表只加块）
│   ├── main.py                # FastAPI 装配
│   ├── core/                  # 密码哈希/会话/SECRET_KEY
│   ├── clients/               # WorkBuddy/Trae/Qoder 客户端（签到/刷新/额度/设备指纹/PKCE）
│   │   ├── credit_parse.py    # 额度响应解析（WorkBuddy / Trae / Qoder 统一结构）
│   │   └── trae_device.py     # Trae 设备指纹确定性派生
│   ├── routers/               # auth/tree/accounts/oauth/checkin/quota/apikey/proxy 路由
│   └── services/
│       ├── checkin_service.py # 签到执行
│       ├── quota_service.py   # 额度刷新与汇总
│       ├── scheduler.py       # cron 调度线程 + token 保活巡检（含禁用账号）
│       └── proxy/             # OpenAI 兼容反代（http/catalog/pool/codebuddy/trae_solo/trae_work/qoder_chat）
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
2. 管理员在「设置 → 用户管理」添加普通账号（系统不开放自主注册）
3. 进入「账号管理」→「＋ 添加账号」
4. 选择所属分组、填备注名，点击 **WorkBuddy 授权添加** / **Trae 授权添加** / **Qoder 授权添加**
5. 在弹出的新窗口完成平台登录；授权成功后账号自动落入所选分组
6. 点「▶ 全部签到」立即签到，或在「设置」里调整每日自动签到时间（每人独立）

### 环境变量（docker-compose.yml）

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 定时任务时区 |
| `CHECKIN_SCHEDULE` | `05 9 * * *` | 每日签到 cron（分 时 日 月 周）。**未在网页设置过的用户**的默认值；每个用户可在「设置」页独立修改 |
| `CHECKIN_SCHEDULE_OFFSET` | `-30` | 随机偏移分钟数：负数提前、正数延后、0 不随机（默认提前 30 分钟内随机）。同样只是未设置用户的默认值 |
| `SESSION_TTL_HOURS` | `168` | 登录会话有效期（小时） |
| `SECRET_KEY` | 自动生成 | 建议显式设置；自动生成时持久化在 `data/` |
| `DB_PATH` | `/app/data/checkin.db` | SQLite 路径 |
| `PROXY_ENABLED` | `true` | 是否启用 `/v1` 反代接口 |
| `PROXY_REQUIRE_KEY` | `true` | 是否强制校验 sk- API Key（本机调试可设 `false`，但请求仍需带 Key 以确定账号归属） |
| `PROXY_DEFAULT_PLATFORM` | `workbuddy` | 模型名未带平台前缀时的默认平台（`workbuddy`/`trae`/`qoder`） |
| `PROXY_TIMEOUT` | `120` | 反代上游短请求超时（秒） |
| `PROXY_STREAM_IDLE_TIMEOUT` | `180` | 流式请求的**空闲读超时**（秒）：不限制整条流的时长，只限制两个数据块之间的等待；上游返回 200 后静默（网关黑洞/内容过滤挂起）时按此中断，避免请求永久挂起。`0` 表示不限制 |
| `TOKEN_KEEPALIVE_HOURS` | `6` | Token 保活巡检间隔（小时）：遍历**全部账号（含禁用）**，accessToken 临期（24h 内）才用 refreshToken 换新并落库；`0` 关闭巡检 |
| `LOG_RETENTION_DAYS` | `1` | 日志保留天数默认值：超过保留期的签到日志与反代调用日志由后台每 30 分钟自动清理。仅是**未在网页设置过的用户**的默认值，每个用户可在「设置 → 日志清理」独立修改；`0` 永不清理 |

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
- **Qoder**：标准 OAuth PKCE 设备码流程，**不需要回调端口**（与 Trae 的 18080 不同，Docker 无需额外映射）。
  `POST /api/oauth/qoder/start` 本地生成 verifier/challenge/nonce → 浏览器打开
  `qoder.com/device/selectAccounts?challenge=…&challenge_method=S256&nonce=…` 登录并选账号 →
  服务端轮询 `openapi.qoder.sh/api/v1/deviceToken/poll?nonce=&verifier=`（**404 表示「用户尚未授权」，继续轮询，不是错误**）→
  200 返回 `{token: dt-…, refresh_token: drt-…, user_id, expires_at}`。
  verifier 是兑换凭证的一部分，只存服务端，授权 URL 上只出现 challenge。
  - **没有「每日签到」动作**：定时任务退化为**保活**——`GET /api/v2/quota/usage` 查额度，临期才用
    `drt-` 调 `/api/v1/deviceToken/refresh`（PAT 兑换出的 `jrt-` 走 `/api/v1/jobToken/refresh`）。日志里显示「保活正常」。
  - accessToken（`dt-`）约 30 天有效。域名走国际版 `*.qoder.sh`（国内版对应 `*.com.cn`）。
- Token 有效期一般 1~2 周~2 个月；refreshToken 失效后需在网页上重新授权添加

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
| POST/GET | `/api/oauth/qoder/start` `/poll` | PKCE 设备码流程（`start` 可带 `account_id` 走重新授权） |
| POST | `/api/checkin/run` `/api/checkin/run/{id}` | 全部/单账号签到 |
| GET/DELETE | `/api/logs` | 日志查询/清空 |
| GET/POST | `/api/settings` | **当前用户**的签到 cron / 随机偏移 / 日志保留期设置 |
| GET | `/api/quota` | 本人全部账号额度缓存 + 汇总（`?refresh=1` 触发后台刷新） |
| POST | `/api/quota/refresh` `/api/quota/refresh/{id}` | 刷新全部 / 单账号额度 |
| POST | `/api/quota/refresh-missing` | 只补齐「无额度快照」的账号（导入后免防抖立即刷新） |
| GET | `/api/quota/status` | 额度刷新进度 |
| GET/POST | `/api/apikeys` | 反代 API Key 列表/创建（仅本人 Key；创建时 `key` 可选，留空自动生成） |
| PATCH/DELETE | `/api/apikeys/{id}` | Key 启停/改名/删除 |
| GET/DELETE | `/api/proxy/logs` | 反代调用日志查询/清空 |
| GET | `/api/proxy/status` | 反代模型目录（`?refresh_models=1` 强制刷新动态模型，仅 WorkBuddy/Trae） |
| GET | `/api/backup/export` | 导出 JSON 备份（仅本人数据，兼容 9router 格式） |
| POST | `/api/backup/import` | 导入 JSON 备份（写入本人名下） |

> 跨用户的资源 id（账号/分组/Key/流程）一律返回 404（不暴露存在性）。

### 反代接口（`/v1/*`，API Key 鉴权，无需 Cookie）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | OpenAI Chat Completions（支持 `stream`） |
| GET | `/v1/models` | 模型列表（`平台/模型` 格式） |
| GET | `/v1/health` | 健康检查 |

> **Key 与账号的归属**：每个 API Key 只能调度**创建它的用户**名下的账号；不带 Key 的请求
> 无法确定账号归属，返回 401（`PROXY_REQUIRE_KEY=false` 仅跳过 Key 有效性校验，仍建议带 Key）。

### 模型列表（`/v1/models`）

模型名统一为 `平台/模型`（如 `trae/glm-5.2`、`qoder/auto`）。**WorkBuddy 与 Trae 支持动态拉取**
账号真实可用模型，失败时回退内置默认表；**Qoder 的清单接口在另一代协议上，暂未接**，用内置表：

| 平台 | 动态来源 | 说明 |
|---|---|---|
| WorkBuddy | `GET copilot.tencent.com/v2/enterprises/personal/models` | Bearer 鉴权 + IDE 头，返回含 `supportsImages` / `maxInputTokens` 等能力字段 |
| Trae | `POST trae-api-cn.mchost.guru/api/ide/v1/get_detail_param` | 解析 `config_info_list[].config_name` |
| Qoder | 无（内置表） | 清单接口在老一代 COSY 协议上（`api3.qoder.sh/api/v2/model/list`），与本通道（纯 Bearer）不同代，未接；模型名透传 |

> ⚠️ **两点诚实声明**：
> ① 内置表是**抄来的**，来源链 `qodercli --list-models` → `qoder-proxy` 的 `clean/models.js`
> （其文件头自述手抄）→ 本仓库，我们**没有一手校验过任何一个模型名**，可能整体过期。
> ② 模型清单接口**存在**（`GET https://api3.qoder.sh/api/v2/model/list`，从本机 Qoder 客户端
> 日志实测到 200），但它挂在**老一代 COSY 签名协议**上（需机器指纹 + RSA/MD5 签名链），和
> 本通道的新一代纯 `Bearer dt-`（`api2-v2.qoder.sh`）不是一套，所以暂未接。
> 缓解：模型名是**透传**的（不校验白名单），上游改名或上新模型，不改表也能直接调用。
> 端点、鉴权代价与误判复盘见 `后续维护参考.md` 第 6 节。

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
Qoder 透传上游 `max_input_tokens`，未给窗口时按 1M 开放。

**Trae MAX（长上下文）模式** 默认开启（`PROXY_TRAE_MAX_MODE=all`）：对上游声明
支持 `max_mode` 的模型，请求会附带 `is_max_mode` / `chat_model_mode` /
`custom_model` 参数，让上游按长上下文路径处理（上游日志实测声明
`prompt_max_tokens=936000`）。三个取值：`all`（默认，支持即开）、
`auto`（仅当估算上下文超过 dev 窗口 ×`PROXY_TRAE_MAX_MODE_RATIO` 时才开，省积分）、
`off`（关闭，退回 dev 模式）。模型是否支持以模型目录里上游下发的 `max_mode`
或窗口含 `max` 键为准——对不支持的模型强加该参数会被上游以 4023/4001 拒绝。

「API 反代」页顶部有 **可用模型** 卡片，按 WorkBuddy / Trae / Qoder 分区展示，标注来源：

| 标识 | 含义 |
|---|---|
| `实时拉取` | 成功从账号动态获取，显示更新时间 |
| `拉取失败` | 拉取失败已回退默认表，并显示失败原因 |
| `默认列表` | 尚未拉取，点「刷新模型」即可获取 |
| `内置列表` | 该平台未接动态清单（Qoder：接口在 COSY 代协议上），恒用内置表；模型名透传，未列出的同样可调用 |

点击任一模型名即可复制。点「刷新模型」强制重新拉取动态平台。

> ⚠️ 模型列表与账号额度相互独立：即使额度已用尽，仍能拉到该账号的模型清单；
> 实际调用时才由上游按额度返回 `14018 额度已用尽`（WorkBuddy）、`4008`（Trae）
> 或流内的 `You have exceeded the quota` 文案（Qoder）。

## OpenAI 兼容反代

把已授权账号反代为标准 OpenAI API。入口：**侧栏 → API 反代**。

### 快速接入

1. 在「API 反代」页点「新建 Key」，复制形如 `sk-...` 的 Key
2. Base URL 填 `http://<主机>:8765/v1`，API Key 填上一步的 Key
3. 模型名格式为 `平台/模型`：
   - `workbuddy/glm-5.2`、`workbuddy/glm-5.3`、`workbuddy/deepseek-v4-pro` 等
   - `trae/DeepSeek-V4-Pro`、`trae/glm-5.2` 等（Trae 模型名透传，未列出的也可尝试）
   - `qoder/auto`、`qoder/ultimate`、`qoder/qwen3.8-max`、`qoder/glm-5.3` 等
     （Qoder 未接动态清单，模型名一样透传，未列出的也可尝试；`qoder-cn/*` 为别名）
   - `codebuddy/*`、`cbcn/*` 为 WorkBuddy 别名；不带前缀时用 `PROXY_DEFAULT_PLATFORM`

```bash
curl http://localhost:8765/v1/chat/completions \
  -H "Authorization: Bearer sk-你的Key" \
  -H "Content-Type: application/json" \
  -d '{"model":"workbuddy/glm-5.2","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

### 调度与容错

- 仅 **启用** 且账号设置中勾选「参与 API 反代」的账号加入调度（账号管理 → 编辑账号可切换）
- 多账号轮转：请求失败自动换号重试（最多 6 次尝试），并按剩余额度/闲置时间加权选号
- **Trae 双积分透明消耗**：Trae 账号的「通用积分」与「Work 积分」分属两个上游通道（SOLO `llm_utils_chat` 消耗通用、`create_agent_task` 消耗 Work）。调度时按额度快照自动选通道：有通用积分先走 SOLO，通用耗尽或 SOLO 冷却时同账号自动切换到 Work 通道，**work 积分与通用积分一样被反代透明消耗**（对外模型名/用法不变）。冷却按 (账号, 通道) 独立，一侧失败不拖累另一侧
- 冷却状态机：`401/403` → 账号登录失效（需重新授权）；`1005/4008`（Trae）、`14018`（WorkBuddy）→ 权益/额度不足（快照仍有余额 1min 快速重试 / 已用尽 6h）；`4011`/`429` → 限流 60s；连续错误 → 冷却 10min。Qoder 不回业务码，按 HTTP 状态 + 额度类文案（`quota … exceed` / `isQuotaExceeded` / `insufficient`）判定
- 上游用 **HTTP 200 + 流内错误**（Trae SOLO `event: error`、WorkBuddy SSE 错误帧）下发业务错误的场景已覆盖：未输出内容前抛错换号并冷却；已输出内容后透传错误事件并记为失败日志
- 会话粘性：同一 `X-Session-ID` 的请求优先复用同一账号（提升上游缓存命中）

### 平台实现要点

- **WorkBuddy**：上游 `copilot.tencent.com/v2/chat/completions` 本身是 OpenAI 兼容格式。强制流式（上游拒绝非流式）；自动中性化 agent 类 system prompt 以规避腾讯内容过滤；非流式请求由本地聚合。
- **Trae SOLO**：上游 `trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat` 为自定义 SOLO 协议，服务端做请求改写与 SSE 事件（`output`/`token_usage`/`done`/`error`）到 OpenAI 的转换。请求携带完整客户端指纹头，设备 ID 按账号 uid 确定性派生（跨重启稳定）。模型表走同主机的 `/api/ide/v1/get_detail_param` 动态拉取（见上）。
- **Trae Work**（Work 积分通道）：上游 `api5-normal.mchost.guru/api/agent/v3/create_agent_task` 为 Trae Work 任务原生协议，消耗 **work_credits**。请求体只接受单条用户输入（本地把对话拍平为文本），下行事件 `plan_item`/`output`/`token_usage`/`done`/`error` 转换为 OpenAI 格式（`output` 为累计式文本，本地做增量去重）。使用 Work 专属 AppID/版本与设备指纹头。**对下游透明**：普通模型请求在通用积分耗尽时自动走此通道（内部替换为 Work 默认模型），响应仍回显请求的模型名。
- **额度查询**同样遵循上述指纹要求：Trae 额度接口（`api.trae.cn/trae/api/v2/pay/ide_user_ent_usage`）对新签发 JWT 会校验设备指纹，缺少完整指纹头会 401。
- **Qoder**：上游 `api2-v2.qoder.sh/model/v1/chat/completions` **本身就是 OpenAI 兼容接口**，`Bearer <dt->` 直鉴、下行是标准 `chat.completion.chunk`，所以通道是三条里最薄的——只做请求补全（强制流式 + `stream_options.include_usage` + 注入上游必需的 `metadata.context`：`request_id`/`session_id`/`task_id`/`client_type`）、响应清洗（补 `id`/`object`/`created`，把 `raw_usage` 归一为 `usage`，删空 `tool_calls`，兜底 `[DONE]`）与错误分流；`tools`/`temperature`/`max_tokens`/`reasoning_effort` 原样透传，非流式请求由本地聚合。**未实现老版协议**（`api3.qoder.sh` + COSY 签名 + 自定义 base64 + RSA/AES 会话）：与新版等价但更重。额度接口为 `openapi.qoder.sh/api/v2/quota/usage`，返回 `userQuota.remaining/total` + `isQuotaExceeded`，只有单额度、无 Work 通道概念（调度上仅 `solo` 一条通道）。

> 反代为本地进程内实现，凭证只在本机内存/数据库中流转；请勿将 8765 端口直接暴露到公网。

## 数据导入 / 导出

入口：**设置 → 数据导入 / 导出**（所有登录用户可用）。
**导出只包含当前登录用户自己的账号与分组**；导入写入当前用户名下，覆盖导入也只清空
自己的账号/分组，不影响其它用户。备份文件包含账号凭证，请妥善保管。

### 导出

下载 `checkin-backup-<时间>.json`，顶层结构对齐 9router 备份：

```jsonc
{
  "settings": { ... },            // 9router 兼容占位
  "providerConnections": [        // 每个账号一条，9router 可直接识别
    {
      "provider": "codebuddy-cn", // workbuddy → codebuddy-cn；trae → trae；qoder → qoder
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

- **平台映射**：WorkBuddy ↔ `codebuddy-cn`，Trae ↔ `trae`，Qoder ↔ `qoder`（`qoder-cn` 亦可）；`expiresAt` 统一为 ISO-8601。
  Qoder 的展示名/邮箱落在 `providerSpecificData.displayName/email`。
- 分组树、启停状态、签到时间等 9router 无对应概念的字段放在 `wcCheckin` 与 `wc*` 扩展字段里。
- `wcCheckin.settings.schedule / scheduleOffset` 为该用户自己的签到设置。

### 导入

支持三种来源，可一次选择多个文件：

1. **本系统备份**（含 `wcCheckin` 段）：完整还原分组树、账号、启停状态与签到 cron 设置。
2. **9router 备份**（`providerConnections` 数组）：导入 `codebuddy-cn`（WorkBuddy）、
   `trae`（Trae）与 `qoder` / `qoder-cn`（Qoder）的 OAuth 连接；其它 provider（codex、gemini-cli、commandcode 等）与
   `authType=apikey` 会跳过并在结果中说明原因。
3. **裸凭证**（`auths/*.json` 单条或数组）：按字段自动识别平台（`dt-` 前缀 / `email` → Qoder），也可用文件名
   （含 `trae` / `workbuddy` / `qoder`）辅助判断。

导入选项：

- **合并导入**（默认）：追加账号，在本用户名下按 `(平台, UID)` 去重，已有账号跳过。
- **覆盖导入**：先清空**自己名下**的全部账号与分组，再导入（前端二次确认，后端要求 `confirm=true`）。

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
| [CodeRelay-tools](https://github.com/Senguk520/CodeRelay-tools) | WorkBuddy 动态模型清单 + 图片接口参考 |
| [WorkDaddy](https://github.com/babygoton/WorkDaddy) | WorkBuddy 额度可视化参考 |
| [TraeWorkAssistant](https://github.com/smart-open/TraeWorkAssistant) | Trae 额度查询参考 |
| [auto-checkin](https://github.com/iicookies/auto-checkin) | WorkBuddy / Trae 签到参考 |
| [QoderGateway](https://github.com/bzym2/QoderGateway) | Qoder 反代参考（新版协议、PKCE 设备码、token 刷新与额度接口，见其 `docs/qoder-protocol-research.md`；其 `src/qoder2api/auth.py` 是 COSY 老一代签名的可用实现，接 `api3.qoder.sh` 的模型清单接口时要用它） |
| [qoder-proxy](https://github.com/avaritiachaos/qoder-proxy) | Qoder 模型清单参考（其架构为本机 CLI 子进程，不适用于本项目的多账号服务端池化，仅取模型表；表本身是从 `qodercli --list-models` 手抄，未经一手校验） |

常见坑位速查：模型名必须为 `平台/模型` 格式；反代 Base URL 用动态 `{{ request.base_url }}v1`（勿硬编码端口）；路由需兼容 `/v1` 前缀变体；`proxy_logs` / `checkin_logs` 只存元数据不存请求体，日志按各用户保留期自动清理（默认 1 天，「设置 → 日志清理」可改，`0` 永不清理），另有每用户每类日志最多 500 条的兜底上限；反代调用日志落库即记账号名（`proxy_logs.account_name`），「最近调用」账号列显示 `平台 + 账号名`。
