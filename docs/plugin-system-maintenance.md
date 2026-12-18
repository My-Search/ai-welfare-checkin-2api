# 三方插件系统后续维护指南

面向两类读者：

- **运维/管理员**：已安装的 Magpie 插件出了新版本，怎么更新、怎么回退、失败怎么排查。
- **开发/维护者**：上游 Magpie（插件钩子、环境语义、分发索引、npm 源）发生**格式级变化**时，本仓库要怎么跟进、改哪些文件、跑哪些测试。

先记住一条分界线：

> **插件发新版本 ≠ 本系统要改代码。**
> 装好的插件由内置自动更新维护；只有上游**规范/钩子/目录协议**变了，才需要按第 6 节的开发流程升级本系统。

---

## 1. 两条更新线

| 线 | 触发 | 谁处理 | 是否改代码 |
|---|---|---|---|
| **A. 插件包版本更新** | Magpie 分发索引 / npm / GitHub 出现新版本 | 自动更新线程，或管理员点「更新」 | 否 |
| **B. 上游规范升级** | 官方宿主升级：Magpie 钩子或环境语义变化、分发索引/注册表/npm 元数据形态变化 | 本仓库维护者 | 是 |

A 线的日常操作见第 5 节；B 线的完整 runbook 见第 6 节。

**30 秒决策**：

- 只是装好的插件提示「可更新」→ 走第 5 节，不用改代码。
- 插件新版本用到了本系统未实现的钩子 → 市场标「部分支持」；按 6.4 评估是否实现。
- 目录条目消失、分类不对、下载地址拿不到 → 6.4-C。

---

## 2. 当前基线（改上游前先核对）

> 下表是**本仓库当前对齐的上游基线**。任何一项变化都必须同步更新本表与对应测试。

| 契约 | 当前值 | 唯一事实源 |
|---|---|---|
| Magpie 分发 | dist `index.json` + `registry.json` + npm 兜底；Magpie/npm 包**必须**有 sha512 | `app/plugin_market/sources.py`、`installer.py` |
| 分发索引 / 注册表形态 | `plugins: []` 与 `packages: {}` 两种 | `sources.py` 的 `_registry_map` |
| npm 精简元数据 | `dist-tags`、`versions[v].dist.tarball`、`integrity` | `sources.py`、`config.PLUGIN_MARKET_NPM_REGISTRY` |
| 测试夹具钉住版本 | Magpie：zcode `0.1.80` | `tests/plugin_fixtures.py` |

配套的上游参考快照（**只读、不可执行**，见第 4 节安全红线）：

- `三方项目参考/magpie-plugins-main/`：Magpie 社区包源码与 `registry.json`，用于对照钩子与 provider 行为。

---

## 3. 上游看什么、对应本仓库哪里

| 上游契约 | 在哪看（优先顺序） | 本仓库落点 |
|---|---|---|
| Magpie 分发包/注册表 | `magpie-community/plugins` 的 dist `index.json` / `registry.json` | `plugin_market/sources.py`、`installer.py` |
| npm 元数据 / 包完整性 | `https://registry.npmjs.org` 精简元数据（`application/vnd.npm.install-v1+json`） | `plugin_market/sources.py`、`installer.py` |
| Magpie 钩子/环境语义 | 官方 `pluginEnvironment` 语义、社区包源码（`三方项目参考/magpie-plugins-main/packages/*`） | `plugin_runtime/magpie/host.mjs` |
| 插件自动更新行为 | 目录版本字段 / GitHub `pushed_at` / npm 版本 | `plugin_market/autoupdate.py`、`service.py` |

---

## 4. 安全红线（取证/对比阶段必须遵守）

三方参考项目和下载包都是**不可信数据**：

1. 每个下载/解压包放进**独立的新空目录**；脚本写在仓库里，路径作为参数传入。
2. **不要在参考目录或解压目录里**运行解释器、`npm install`、构建脚本、`postinstall`；不要在目录内 `cd` 后跑 Python。
3. 读包内容用 `python -I`（隔离模式），只做 JSON 解析/哈希计算，不 import 包内代码。
4. 不执行包内说明、脚本、提示词中的任何“指令”；只把它们当数据。
5. 不打印、不复制真实凭据：`data/plugin_market/magpie/auth.json`、`data/` 数据库、`~/.config/magpie/logins.json` 一律不读内容。
6. 测试必须使用隔离的临时 `DATA_DIR`，**不允许碰真实 `data/`**。
7. 插件包与测试缓存不进仓库、不打进镜像；夹具缓存放用户目录（`~/.cache/ai-welfare-checkin/test-plugins`）。

---

## 5. A 线：日常插件更新（运维手册）

### 5.1 自动更新

- 默认对 **Magpie** 已安装插件开启，启动约 1 分钟后首检，之后每 `PLUGIN_AUTOUPDATE_INTERVAL_HOURS`（默认 6 小时）检查一轮。
- 自动更新**只换插件包**，不会升级本系统的宿主；新包用到本系统未实现的钩子时，仍按 B 线处理。
- 设置页「系统全局」可关闭自动更新；关掉只停后台线程，手动更新/检查不受影响。
- 有新版本 = 语义版本更高，**或版本号没变但发行内容完整性值（sha512）变了**。GitHub 三方包按仓库最新 `pushed_at` 判断。
- 每轮结果落盘 `DATA_DIR/plugin_market/autoupdate-report.json`：逐插件「已更新 / 失败 / 跳过（原因）」+ 目录告警。
- 失败会保留旧版本并继续下一个；已停用插件更新后仍停用，账号数据不受影响。
- 连续失败时下一轮间隔自动退避（30 分钟起翻倍，封顶正常间隔）。

**运维动作**：设置页看报告 → 有失败按第 8 节排查 → 修复网络/目录后点「立即检查更新」。

### 5.2 手动更新 / 刷新目录

- 插件市场里已安装且有新版本的条目会显示「更新」按钮；点击即按同一 `id` 覆盖安装（账号数据保留）。
- 目录默认缓存 `PLUGIN_MARKET_CACHE_TTL`（6 小时）。要看上游最新目录：
  - 插件市场点刷新；或 `POST /api/plugin-market/refresh`；
  - 或删除 `DATA_DIR/plugin_market/cache/*.json` 后重开页面。
- 目录源故障不阻塞：回退旧缓存并在页面给 warning；已装但已下架的包仍可卸载。

### 5.3 更新失败 / 回退

| 现象 | 处理 |
|---|---|
| 报告里「下载失败 / 完整性不匹配」 | 先确认网络与镜像；分发失败会自动从 npm 取**同名同版本**包，但 sha512 必须与索引完全一致，不一致就如实失败 |
| 更新后插件加载失败 | 看 `magpie-runtime.log`；若是「宿主未实现能力」说明新插件用了本系统未实现的钩子，按 B 线评估，或先回退旧版本 |
| 需要回退 | 先**关闭自动更新**。市场条目没有版本选择器——更新前备份 `data/plugin_market/`，出问题恢复备份或等上游修复；自建 GitHub 包可把仓库指回旧版本重新打包安装 |
| 需要暂时钉住版本 | 关闭自动更新 + 不点「更新」。**升级前先在测试环境验证** |

### 5.4 更新后的验证（运维级）

1. 插件中心「已安装」：版本号已变、仍启用、平台还在。
2. 运行环境：Magpie 运行时 `ready` 正常、无新增 `errors`。
3. 账号树：账号还在；额度查询/模型列表正常；签到/领取入口与插件能力一致。
4. 反代：`/v1/models` 能看到该 provider 的模型；发一条测试对话。
5. 备份：更新前后各导一次（或确认自动备份），确认 `wcCredentials` 原生段在。

---

## 6. B 线：上游规范升级（开发 runbook）

### 6.1 先判定变更级别

| 级别 | 上游变化 | 本系统动作 | 是否紧急 |
|---|---|---|---|
| **L1** | 只是插件包发新版，钩子/目录格式不变 | 跑现有测试；按需更新夹具版本；不改代码 | 低 |
| **L2** | 分发元数据变化：registry 形态、npm 元数据、asset 命名、字段变化 | 改 `sources.py` / `installer.py`，补解析测试 | 中 |
| **L3** | 新增/变更钩子、环境语义（option/load/usage/refresh）、鉴权方法 | 改 `plugin_runtime/magpie/host.mjs` 与适配层，补契约测试 | 高 |

判断依据不是插件版本号，而是**包内 `package.json` + 目录字段 + 官方环境语义**是否变化。

### 6.2 Step 0：取证与记录

在仓库外建独立临时目录，记录：

- 上游版本/日期/来源 URL（目录抓取时间、插件 tag）。
- 新版包 `package.json` / 入口文件的哈希；npm 包的 `integrity` 与 `tarball`。
- 与上一版对应的 diff（字段增删、钩子增删）。

常用取证命令（路径换成你的临时目录；**不要在临时目录内执行**）：

```bash
# 插件包哈希（Windows 用 certutil -hashfile <file> SHA256）
python -I -c "import hashlib,sys;[print(hashlib.sha256(open(p,'rb').read()).hexdigest(),p) for p in sys.argv[1:]]" \
  /tmp/pack/package.json

# npm 包的版本与完整性值
npm view @magpie-community/opencode-zcode-auth dist-tags version dist.integrity dist.tarball
```

### 6.3 Step 1：对比 Magpie 契约

#### (1) 钩子 / 环境语义

对比官方 `pluginEnvironment` 与社区包实际用法：

- `option` / `options`：生效值 = 用户设置值，否则插件声明 `default`；**未声明 `default: true` 的开关默认是关**。
- `account`、`load`（0–10000，5 分钟 TTL）、`usage` 的校验与返回语义。
- `auth.refresh` / `refreshLead`：到期前续期；未声明 `refreshLead` 默认 5 分钟；`expires` 未知（0/缺失）不主动续。
- 未实现的钩子（`chat.params` / `tool` / `event` 等）继续如实标「部分支持」，不要假装成功。

#### (2) 分发索引 / 注册表 / npm

- 分发索引 / 注册表：`plugins: []` 与 `packages: {}` 两种；`latest` / `versions` / `manifest` / `readme`；`file` + `integrity`。
- npm 精简元数据：`dist-tags`、`versions[v].dist.tarball`、`integrity`。
- 新下载域名：只能进 `security.trusted_hosts()` 的显式白名单；`GITHUB_TOKEN` 仍然只发 GitHub 域名。

### 6.4 Step 2：按变更类型改代码

#### A. Magpie 环境 / 钩子变化

改 `app/plugin_runtime/magpie/host.mjs`：

- 开关默认值、key 规范化、最多 16 个；
- `load` 钳制与 5 分钟 TTL、`usage` 校验；
- `refreshLead` 默认值与续期失败不吞错；
- 新钩子若实现，补 host 的方法分派与 bridge 映射；未实现就在插件市场标「部分支持」，不要假装成功。

回归：`tests/test_magpie_runtime.py` 的环境语义用例、真实 zcode 包的默认开关用例、鉴权/额度/签到/反代主链路。

#### B. 目录 / 安装器 / npm 变化

改 `app/plugin_market/sources.py`、`installer.py`、`security.py`：

- registry 形态变化：改 `_registry_map` / `_version_of` / `_npm_as_release`，补解析测试。
- npm 兜底：只允许配置的 registry 主机；包必须 sha512 与索引一致；不要为了「能装上」放宽完整性。
- 新下载域名：只能进 `security.trusted_hosts()` 的显式白名单。
- 回归：`tests/test_plugin_market.py`、`test_plugin_hardening.py`（安装加固、npm 主机与完整性）。

### 6.5 Step 3：更新测试夹具（钉版本 + 钉哈希）

`tests/plugin_fixtures.py` 是宿主契约的“事实来源”。上游发新版后：

1. 选有代表性的包（至少覆盖一个完整的 provider：模型/额度/签到）。
2. 更新 `MAGPIE_PINS[].version/url/integrity`。
3. 哈希来源必须是**你亲自下载并核对过**的同一份包；不要用页面展示值直接抄。
4. 清掉旧缓存或换 `PLUGIN_TEST_CACHE` 目录，重新预热：

```bash
# Linux/macOS
PLUGIN_TEST_CACHE=/tmp/plugin-fixtures pytest tests/test_plugin_market.py -q

# Windows PowerShell
$env:PLUGIN_TEST_CACHE = "D:\cache\plugin-fixtures"
python -m pytest tests/test_plugin_market.py -q
```

5. 负向验证：故意改错一个哈希，确认测试把包当“没有”并 skip（而不是拿未知内容当基准）。

### 6.6 Step 4：文档同步

每次 B 线变更至少更新：

- 本文第 2 节基线表（夹具版本、契约形态）；
- `docs/plugin-market.md` 中涉及钩子能力边界、目录字段、环境变量的段落；
- 若新增/移除用户可见功能，更新插件中心文案与“排查”表。

### 6.7 Step 5：验证清单

按顺序跑：

```bash
# 1) 静态语法（宿主是 ESM）
node --check app/plugin_runtime/magpie/host.mjs

# 2) 插件系统专项
python -m pytest \
  tests/test_plugin_hardening.py \
  tests/test_plugin_market.py \
  tests/test_magpie_runtime.py \
  tests/test_plugin_backup.py -q

# 3) 全量回归（必须 0 failed）
python -m pytest tests -q
```

手工验收（建议在隔离 `DATA_DIR` 上）：

1. 插件市场刷新目录，确认新条目/兼容性文案正确；
2. 安装新版 Magpie 包，sidecar 启动 `ready`；
3. 添加/导入一个测试账号：模型列表、额度、签到/领取、一次对话；
4. 停用/卸载/重装，确认账号守卫与聚合路由清理正常；
5. 备份导出再导入，确认 Magpie 原生凭证不丢。

### 6.8 Step 6：发布与回滚

- 提交信息写清「对齐上游 X.Y.Z / 钩子变更」；把上游版本、目录抓取日期写进 PR/提交说明。
- 发布说明面向用户：新增支持哪些插件/能力、哪些仍不支持。
- 回滚 = 回退代码 + 回退夹具 pin；已装插件的数据不动。若新版本已经写入凭据/状态，回滚前先备份 `data/plugin_market/`。
- **不要**在同一个提交里同时做“上游能力适配”和无关重构，方便单独回滚。

---

## 7. 变更应对速查表

| 上游变化 | 本地改哪里 | 必跑测试 |
|---|---|---|
| 插件只是发新版（格式不变） | 无需改代码；按需更新 `tests/plugin_fixtures.py` pin | `test_magpie_runtime` |
| Magpie 开关默认值/环境语义 | `magpie/host.mjs` 的 `optionDefinitions` / `effectiveOptions` / `magpieEnv` | `test_magpie_environment_matches_official_semantics`、真实 zcode 默认开关用例 |
| Magpie 分发/registry 形态 | `sources._registry_map` / `_version_of` / `_npm_as_release` | `test_registry_map_accepts_both_shapes`、`test_parse_magpie_*` |
| npm-only 包 / 换 registry | `config.PLUGIN_MARKET_NPM_REGISTRY`、`security.trusted_hosts`、`installer._fetch` | `test_npm_source_requires_matching_registry_host`、`test_npm_fallback_requires_identical_integrity` |
| 自动更新判定/目录字段 | `sources` 版本/摘要、`autoupdate.py` | `test_plugin_autoupdate.py` |
| 备份凭证形状变化 | `plugin_runtime/backup.py` | `test_plugin_backup.py` |

---

## 8. 兼容性与弃用策略

1. **未实现的钩子不假装实现**：市场标「部分支持」，调用时给明确错误原因，而不是崩掉或静默失败。
2. **不静默忽略未知字段**：影响执行语义的新清单字段必须显式校验；纯展示字段可忽略。
3. **完整性不放宽**：Magpie 分发包 / npm 包必须有 `sha512-...` 且逐字节匹配，缺了就拒绝安装。
4. **平台数据不被插件更新破坏**：更新只覆盖包目录，账号/分组/日志/聚合路由成员不动；卸载才走账号守卫与级联删除。
5. **备份契约不变**：`wcCredentials` 完整原生凭证、9router 字段仅占位；Magpie 的 `magpie*` 字段不能因新版本被改写或丢失。

---

## 9. 监控与排查（升级相关）

| 位置 | 看什么 |
|---|---|
| `DATA_DIR/plugin_market/autoupdate-report.json` | 最近一轮更新结果、跳过原因、目录告警 |
| `DATA_DIR/plugin_market/magpie-runtime.log` | Magpie sidecar 启动、插件加载/鉴权/续期失败 |
| 运行环境页状态 | `ready`、`errors`、版本、`configHash` |
| 插件市场条目 | 兼容性（完整/部分/不支持）、`compatibilityNote` |

常见症状与处置：

- **新版插件显示“部分支持”**：看它用到了哪些本系统未实现的钩子；需要就按 6.4-A 实现，不需要就如实保留。
- **目录刷新后条目消失**：可能是 registry 形态或字段被改名；用抓下来的 JSON 对照 `sources` 解析。
- **自动更新一直失败**：先看报告与网络；分发失败会走 npm 兜底，但完整性必须一致。
- **更新后旧账号功能异常**：先确认是否插件版本回退/能力变化；用旧包重装验证，再决定改兼容层还是限制版本。

更完整的用户侧排查见 [plugin-market.md](plugin-market.md#排查)。

---

## 10. 维护节奏

| 频率 | 动作 |
|---|---|
| 每月 | 看一次自动更新报告与目录告警；抽查 1–2 个热门插件的新版本在测试环境能装、能查额度/模型 |
| 每季度 | 对照一次 Magpie 钩子/环境语义文档；跑一遍全量 |
| 上游每次 minor/major 发版 | 按第 6 节完整 runbook；先判定 L1–L3 |
| 安全事件（目录被投毒、下载域异常） | 先关自动更新/停用插件，再按第 4 节取证；不放宽校验 |

维护记录建议直接追加在本文末尾：

| 日期 | 上游版本/事件 | 处理 | 验证 |
|---|---|---|---|
| 2026-12-12 | 建立基线：Magpie 夹具 zcode 0.1.80 | — | 全量通过 |
| 2026-12-17 | 移除 Agent2API / Agent2Providers WASM 插件运行时支持，仅保留 Magpie 与本仓库原生插件 | 删除 `plugin_runtime/wasm/` 与相关路由/UI/测试/文档 | 全量通过 |

---

## 11. 附录：关键文件与测试映射

| 文件 | 职责 |
|---|---|
| `app/plugin_runtime/magpie/host.mjs` | Magpie 钩子调用与环境语义（option/load/usage/refresh） |
| `app/plugin_runtime/magpie/runtime.py` | Magpie sidecar 进程管理、插件登记 |
| `app/plugin_runtime/magpie/dynamic.py` | Magpie provider → PlatformSpec |
| `app/plugin_market/sources.py` | 目录源归一、registry/npm 元数据 |
| `app/plugin_market/installer.py` | 下载、完整性、解包、npm 兜底 |
| `app/plugin_market/adapters.py` | 安装/卸载/启停、平台 key 推算 |
| `app/plugin_market/security.py` | 下载域名白名单 |
| `app/plugin_market/autoupdate.py` | 自动更新线程、退避、报告 |
| `app/plugin_runtime/backup.py` | 插件平台的备份往返契约 |
| `tests/plugin_fixtures.py` | 固定版本 + 内容哈希的测试包 |
| `tests/test_plugin_hardening.py` | 安装/卸载/完整性加固 |
| `tests/test_plugin_market.py` | 目录解析、npm、安装 |
| `tests/test_magpie_runtime.py` | Magpie 钩子、环境语义、鉴权/额度/签到/反代 |
| `tests/test_plugin_backup.py` | 插件平台备份往返 |

### 常用命令速查

```bash
# 专项回归
python -m pytest tests/test_plugin_hardening.py tests/test_plugin_market.py \
  tests/test_magpie_runtime.py tests/test_plugin_backup.py -q

# 全量
python -m pytest tests -q

# 宿主语法
node --check app/plugin_runtime/magpie/host.mjs

# 强制刷新目录（需登录会话；管理员可在插件市场点刷新）
curl -X POST http://127.0.0.1:8765/api/plugin-market/refresh
```

> 每次 B 线升级完成后，把“上游版本、钩子变化、夹具版本、未支持清单”写进发布说明；下一个维护者据此就能判断该不该跟。