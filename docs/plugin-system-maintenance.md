# 三方插件系统后续维护指南

面向两类读者：

- **运维/管理员**：已安装的 Magpie / Agent2Providers WASM 插件出了新版本，怎么更新、怎么回退、失败怎么排查。
- **开发/维护者**：上游 Agent2API（WASM 宿主规范、能力表、签名、插件目录）或 Magpie（插件钩子、环境语义、分发索引、npm 源）发生**格式级变化**时，本仓库要怎么跟进、改哪些文件、跑哪些测试。

先记住一条分界线：

> **插件发新版本 ≠ 本系统要改代码。**
> 装好的插件由内置自动更新维护；只有上游**规范/能力表/目录协议**变了，才需要按第 6 节的开发流程升级本系统。
> 新插件声明了本系统不认识的能力时，市场会标「不兼容/不支持」或拒绝安装——这是预期行为，不是 bug。

---

## 1. 两条更新线

| 线 | 触发 | 谁处理 | 是否改代码 |
|---|---|---|---|
| **A. 插件包版本更新** | 官方目录 / npm / GitHub 出现新版本 | 自动更新线程，或管理员点「更新」 | 否 |
| **B. 上游规范升级** | 官方宿主升级：新增能力/方法、ABI/协议变化、签名公钥轮换、目录 schema/category 变化、Magpie 钩子或环境语义变化 | 本仓库维护者 | 是 |

A 线的日常操作见第 5 节；B 线的完整 runbook 见第 6 节。

**30 秒决策**：

- 只是装好的插件提示「可更新」→ 走第 5 节，不用改代码。
- 安装/更新时报「不支持能力 X」或市场标「部分支持」→ 先确认 X 是否官方能力；是，走 6.4-A；不是，保持拒绝。
- 签名报 `invalid` / 新 `keyId` → 6.4-C。
- 目录条目消失、分类不对、下载地址拿不到 → 6.4-D。
- 官方说 ABI/协议要升级、或能力被移除 → L4，先明确拒绝并给升级提示，再评估支持计划。

---

## 2. 当前基线（改上游前先核对）

> 下表是**本仓库当前对齐的上游基线**。任何一项变化都必须同步更新本表、`capabilities.json` 的 `_comment` 和对应测试。

| 契约 | 当前值 | 唯一事实源 |
|---|---|---|
| WASM 插件包协议 `pack.json.protocol` | `1` | `app/plugin_runtime/wasm/capabilities.py` 的 `validate_manifest` |
| WASM ABI `wasm.json.abi` | `1` | 同上（`ABI = 1`） |
| WASM target | `wasm32-unknown-unknown` | `capabilities.TARGET` |
| 官方能力表对齐版本 | Agent2API `3.6.8` | `app/plugin_runtime/wasm/capabilities.json` 的 `_comment` |
| 官方签名算法 / 公钥 | Ed25519 / keyId `official-2026` | `app/plugin_runtime/wasm/signature.py` 的 `OFFICIAL_PUBKEYS` |
| Agent2Providers 目录 schema | `1`（`{schema, plugins:[...]}`） | `app/plugin_market/sources.py` 的 `parse_agent2providers` |
| 目录 category 支持 | `agent` / `web`；`local_collector` / `scheduled_task` 明确不支持 | `sources.py` 的 `_PROVIDER_CATEGORIES` / `_OTHER_KINDS` |
| Magpie 分发 | dist `index.json` + `registry.json` + npm 兜底；Magpie/npm 包**必须**有 sha512 | `sources.py`、`installer.py` |
| 测试夹具钉住版本 | WASM：zcode `0.1.8`、trae `0.1.7`、officeace `0.1.3`；Magpie：zcode `0.1.80` | `tests/plugin_fixtures.py` |

配套的上游参考快照（**只读、不可执行**，见第 4 节安全红线）：

- `三方项目参考/Agent2Providers/`：WASM 插件 SDK、provider 示例、`docs/writing-provider-plugin.md`（清单字段、能力声明、宿主方法）。
- `三方项目参考/Agent2API-main/`：官方应用侧快照，用于对照目录格式、插件管理行为。
- `三方项目参考/magpie-plugins-main/`：Magpie 社区包源码与 `registry.json`，用于对照钩子与 provider 行为。

> 官方宿主（`plugin_host`）的 Rust 源码可能不在上述快照里；以官方发版包、官方文档、真实插件的 `pack.json` / `wasm.json` 和实测宿主调用为准。**不要凭猜测扩能力表。**

---

## 3. 上游看什么、对应本仓库哪里

| 上游契约 | 在哪看（优先顺序） | 本仓库落点 |
|---|---|---|
| WASM 包结构 / 清单字段 | 真实包 `pack.json`、`wasm.json`；`Agent2Providers/docs/writing-provider-plugin.md`；SDK `wasm/sdk` | `plugin_runtime/wasm/runtime.py`（读包/安装）、`capabilities.py`（校验） |
| 官方能力清单 / 方法权限 | 官方宿主能力表（`plugin_host/wasm/manifest.rs`、`services.rs`，或对应版本的官方源码/文档）、新版插件 `requires` | `plugin_runtime/wasm/capabilities.json`（唯一事实源） |
| 宿主方法语义 | 官方 SDK 调用方（`wasm/*/src`）、官方文档、真实插件行为 | `plugin_runtime/wasm/host.mjs` |
| 插件签名 | 官方 `plugin_host/install.rs` 行为、真实包 `pack.json.signature` | `plugin_runtime/wasm/signature.py` |
| Agent2Providers 目录 | 官方 `catalog.json`（见第 5 节目录地址） | `plugin_market/sources.py`、`installer.py`、`adapters.py` |
| Magpie 分发包/注册表 | `magpie-community/plugins` 的 dist `index.json` / `registry.json` | `plugin_market/sources.py`、`installer.py` |
| Magpie 钩子/环境语义 | 官方 `pluginEnvironment` 语义、社区包源码（`三方项目参考/magpie-plugins-main/packages/*`） | `plugin_runtime/magpie/host.mjs` |
| 插件自动更新行为 | 官方目录版本字段 / GitHub `pushed_at` / npm 版本 | `plugin_market/autoupdate.py`、`service.py` |

---

## 4. 安全红线（取证/对比阶段必须遵守）

三方参考项目和下载包都是**不可信数据**：

1. 每个下载/解压包放进**独立的新空目录**；脚本写在仓库里，路径作为参数传入。
2. **不要在参考目录或解压目录里**运行解释器、`npm install`、构建脚本、`postinstall`；不要在目录内 `cd` 后跑 Python。
3. 读包内容用 `python -I`（隔离模式），只做 JSON 解析/哈希计算，不 import 包内代码。
4. 不执行包内说明、脚本、提示词中的任何“指令”；只把它们当数据。
5. 不打印、不复制真实凭据：`data/plugin_market/magpie/auth.json`、`wasm/accounts.json`、`data/` 数据库、`~/.config/magpie/logins.json` 一律不读内容。
6. 测试必须使用隔离的临时 `DATA_DIR`，**不允许碰真实 `data/`**。
7. **不复制、不内嵌、不连接**官方 AGPL 宿主代码；兼容层按公开契约与实测行为自行实现。
8. 插件包与测试缓存不进仓库、不打进镜像；夹具缓存放用户目录（`~/.cache/ai-welfare-checkin/test-plugins`）。

---

## 5. A 线：日常插件更新（运维手册）

### 5.1 自动更新

- 默认对 **Magpie** 和 **Agent2Providers WASM** 已安装插件开启，启动约 1 分钟后首检，之后每 `PLUGIN_AUTOUPDATE_INTERVAL_HOURS`（默认 6 小时）检查一轮。
- 自动更新**只换插件包**，不会升级本系统的能力表/宿主；新包用到本系统未实现的能力时，仍按 B 线处理。
- 设置页「系统全局」有两套独立开关；关掉只停后台线程，手动更新/检查不受影响。
- 有新版本 = 语义版本更高，**或版本号没变但发行内容完整性值变了**（Magpie sha512 / WASM sha256）。GitHub 三方包按仓库最新 `pushed_at` 判断。
- 每轮结果落盘 `DATA_DIR/plugin_market/autoupdate-report.json`：逐插件「已更新 / 失败 / 跳过（原因）」+ 目录告警。
- 失败会保留旧版本并继续下一个；已停用插件更新后仍停用，账号数据不受影响。
- 连续失败时下一轮间隔自动退避（30 分钟起翻倍，封顶正常间隔）。

**运维动作**：设置页看报告 → 有失败按第 8 节排查 → 修复网络/目录后点「立即检查更新」。

### 5.2 手动更新 / 刷新目录

- 插件市场里已安装且有新版本的条目会显示「更新」按钮；点击即按同一 `id` 覆盖安装（账号数据保留）。
- 目录默认缓存 `PLUGIN_MARKET_CACHE_TTL`（6 小时）。要看上游最新目录：
  - 插件市场点刷新；或 `POST /api/plugin-market/refresh`；
  - 或删除 `DATA_DIR/plugin_market/cache/*.json` 后重开页面。
- WASM 的 `wasm.json` 兼容性按发行包地址缓存；新版本地址变化才会重读。读失败有 30 分钟负缓存重试窗口。
- 目录源故障不阻塞：回退旧缓存并在页面给 warning；已装但已下架的包仍可卸载。

### 5.3 更新失败 / 回退

| 现象 | 处理 |
|---|---|
| 报告里「下载失败 / 完整性不匹配」 | 先确认网络与镜像；Magpie 分发失败会自动从 npm 取**同名同版本**包，但 sha512 必须与索引完全一致，不一致就如实失败 |
| 更新后插件加载失败 | 看 `magpie-runtime.log` / `wasm-runtime.log`；若是「宿主未实现能力」说明新插件用了本系统未实现的能力，按 B 线评估，或先回退旧版本 |
| 更新后运行时状态还是旧的 | WASM `/health` 带 `configHash`；点「启动 / 重载」会自动识别并重启。仍不生效看日志里最后一次 `start ... =====` |
| 需要回退 | 先**关闭该运行时的自动更新**。WASM：用本地 zip 重装旧版（同 id 覆盖，账号数据不动）。Magpie：市场条目没有版本选择器——更新前备份 `data/plugin_market/`，出问题恢复备份或等上游修复；自建 GitHub 包可把仓库指回旧版本重新打包安装 |
| 需要暂时钉住版本 | 关闭自动更新 + 不点「更新」。WASM 可保留旧 zip 以备回退；Magpie 关闭后不会被被动升级，但也没有版本选择器，**升级前先在测试环境验证** |

### 5.4 更新后的验证（运维级）

1. 插件中心「已安装」：版本号已变、仍启用、平台还在。
2. 运行环境：Magpie/WASM 宿主 `ready` 正常、无新增 `errors`。
3. 账号树：账号还在；额度查询/模型列表正常；签到/领取入口与插件能力一致。
4. 反代：`/v1/models` 能看到该 provider 的模型；发一条测试对话。
5. 备份：更新前后各导一次（或确认自动备份），确认 `wcCredentials` 原生段在。

---

## 6. B 线：上游规范升级（开发 runbook）

### 6.1 先判定变更级别

| 级别 | 上游变化 | 本系统动作 | 是否紧急 |
|---|---|---|---|
| **L1** | 只是插件包发新版，清单字段/能力/目录格式不变 | 跑现有测试；按需更新夹具版本；不改代码 | 低 |
| **L2** | 目录/分发元数据变化：新 category、asset 命名、digest 字段、registry 形态、npm 元数据 | 改 `sources.py` / `installer.py`，补解析测试 | 中 |
| **L3** | 新增能力/宿主方法、参数权限、签名公钥轮换、Magpie 环境语义变化 | 改 `capabilities.json` + `host.mjs`（+ `capabilities.py`），补契约测试 | 高 |
| **L4** | ABI/协议版本升级、能力被移除/改名、签名 payload 改版 | **不静默兼容**：明确拒绝旧/新不匹配并给升级提示；评估是否投入支持 | 最高 |

判断依据不是插件版本号，而是**包内清单 + 官方能力表 + 目录字段**是否变化。

### 6.2 Step 0：取证与记录

在仓库外建独立临时目录，记录：

- 上游版本/日期/来源 URL（官方宿主版本、目录抓取时间、插件 tag）。
- 新版包的 `pack.json` / `wasm.json` / 入口 `.wasm` 的 sha256；npm 包的 sha512。
- 与上一版对应的 diff（字段增删、能力增删、方法增删）。

常用取证命令（路径换成你的临时目录；**不要在临时目录内执行**）：

```bash
# 目录快照
curl -fsSL "$PLUGIN_MARKET_AGENT2PROVIDERS_INDEX" -o /tmp/agent2providers-catalog.json

# 只读地看结构（隔离模式，不执行包内代码）
python -I - <<'PY'
import json
p = json.load(open('/tmp/agent2providers-catalog.json', encoding='utf-8'))
print(p.get('schema'), len(p.get('plugins') or []))
for item in (p.get('plugins') or [])[:5]:
    print(item.get('id'), item.get('category'), item.get('requireSigned'))
PY

# 文件哈希（Windows 用 certutil -hashfile <file> SHA256）
python -I -c "import hashlib,sys;[print(hashlib.sha256(open(p,'rb').read()).hexdigest(),p) for p in sys.argv[1:]]" \
  /tmp/pack/pack.json /tmp/pack/wasm.json /tmp/pack/xxx.wasm

# npm 包的版本与完整性值
npm view @magpie-community/opencode-zcode-auth dist-tags version dist.integrity dist.tarball
```

### 6.3 Step 1：逐项对比五类契约

#### (1) WASM 包清单

对比新版 `pack.json` / `wasm.json`，重点：

- `pack.json`：`protocol`、`id`、`version`、`providers[].id/order/default_enabled`、`entry["wasm32-unknown-unknown"]`、`signature`、可选的 `host.json`。
- `wasm.json`：`abi`、`requires[]`、`origins[]`、`memory_mib`、`concurrency`、`concurrency_hard_limit`、`helpers`，以及成对声明字段 `account_origin` / `managed_login` / `desktop_launch`。
- 若出现**新字段**：先判断它是“可选扩展”还是“影响执行语义”。影响语义的字段必须进 `validate_manifest`，不允许静默忽略。

#### (2) 官方能力表 / 方法权限

这是最容易漏的一项。逐项确认：

- 新增能力：名字、依赖、成对声明、资源上限、是否仅特定 provider 可用。
- 移除/改名能力：官方是否标为 retired；旧插件还能不能装。
- 新增/变更宿主方法：`methods.<name>.requires` 是什么；哪些参数本身需要额外能力（如 `http.open` 的 `timeout_ms` 需要 `http.timeout.v1`）。
- 本宿主**不打算实现**的方法：保留在 `methods` 里并标 `unsupported: true`，让市场显示“部分支持”而不是假装完整。

> 不要为了让某个插件“能装”而把插件私有的能力塞进 `official`。未知能力必须继续判不兼容，否则市场会把不可执行的功能标成可用。

#### (3) 插件目录 / 发行资产

对比 `catalog.json`：

- 顶层 `schema` 是否变化（当前按 `1` 解析）。
- `category` 是否新增；未知类别当前整条丢弃（与官方同口径）。
- `releases[].assets[]` 的命名与字段：`*-wasm32-unknown-unknown.zip`、`digest`、旁挂 `.zip.sha256`、`browser_download_url`、`requireSigned`。
- 是否出现新的包类型（原生二进制、脚本插件、采集插件）——不支持就如实标，不要静默当坏包。

#### (4) 签名 / 公钥

- `signature.algorithm` 是否仍为 `ed25519`，`target` 是否仍为 `wasm32-unknown-unknown`。
- `signature.keyId` 是否出现新值。
- 签名 payload 的字段顺序/内容是否变化（当前重建规则在 `signature.signing_payload`：provider 按 `id:order:default_enabled` 排序、entry 按 `target=path` 排序、`binary`、空 `ui`，再追加 `wasm.json` / 可选 `host.json` 的 sha256）。
- 官方是否把某类包改为**必须签名**（目录 `requireSigned`）。

#### (5) Magpie 钩子 / 环境语义

对比官方 `pluginEnvironment` 与社区包实际用法：

- `option` / `options`：生效值 = 用户设置值，否则插件声明 `default`；**未声明 `default: true` 的开关默认是关**。
- `account`、`load`（0–10000，5 分钟 TTL）、`usage` 的校验与返回语义。
- `auth.refresh` / `refreshLead`：到期前续期；未声明 `refreshLead` 默认 5 分钟；`expires` 未知（0/缺失）不主动续。
- 分发索引/注册表形态：`plugins: []` 与 `packages: {}` 两种；`latest` / `versions` / `manifest` / `readme`；`file` + `integrity`。
- npm 精简元数据：`dist-tags`、`versions[v].dist.tarball`、`integrity`。

### 6.4 Step 2：按变更类型改代码

#### A. 只更新能力表（最常见）

只改 `app/plugin_runtime/wasm/capabilities.json`：

1. `official` 增删能力（只放官方清单里的名字）。
2. `labels` 给新增能力补中文展示名（市场说明会用到）。
3. `dependencies` 补能力依赖。
4. `limits` 若官方调整资源上限。
5. `methods` 补新方法及 `requires`；不实现的方法加 `unsupported: true`。
6. `unsupported` 补整类不提供的能力；官方明确下线的能力进 `retired`（旧插件会收到“能力已下线，请更新插件”的明确报错）。
7. 更新 `_comment` 里的官方版本号。

**Python 与 `host.mjs` 共用这一份文件**，不要在两处各写一份能力清单。改完必须确认：

- 安装期校验（`capabilities.validate_manifest`）会接受合法新清单、拒绝未知/已下线能力；
- 市场兼容性（`capabilities.analyze`）会正确算出 `full/partial`；
- 宿主权限闸（`host.mjs` 的 `assertAllowed`）对未声明能力返回 `forbidden`、对标记 `unsupported` 的方法返回 `unsupported`。

#### B. 新增宿主方法 / 参数权限

1. 在 `capabilities.json.methods` 登记方法与所需能力；实现不了就标 `unsupported`。
2. 在 `host.mjs` 的方法分派里实现；保持应答信封 `{result}` / `{error}`，错误码沿用 `forbidden` / `unsupported` / `invalid` 体系。
3. 若方法涉及账号上下文、HTTP、状态、锁、流式协议，逐条对照“宿主语义要点”（账号上下文、origin 白名单、`state` 信封、lock 唯一 id、`http.read` 的 `done` 契约、`conversation`/`protocol` 流式）。
4. 若方法影响平台层（模型/额度/签到/领取/登录），同步检查 `plugin_runtime/wasm/bridge.py` 与 `runtime.py` 的映射；不要只让宿主“能调”，平台层却拿不到结果。
5. 测试：
   - 合成包测边界（未声明→forbidden、已声明但未实现→unsupported、带能力参数→额外校验）；
   - 真实新版包测主链路（握手、模型、额度、签到/对话）；
   - 现有 `tests/test_wasm_runtime.py` 的 gate 用例必须继续过。

#### C. 签名公钥轮换 / payload 变化

1. 新公钥**追加**到 `signature.OFFICIAL_PUBKEYS`（keyId → 32 字节 hex），**不要删旧 key**，否则旧包全部验不过。
2. 公钥只能随本仓库发版更新，不能做成配置项。
3. 若官方改了签名 payload：逐字节对照更新 `signing_payload`，并用真实新包验证三态（`verified` / `unsigned` / `invalid`）；payload 错一个字符会导致全部包 `invalid`。
4. 目录标了 `requireSigned` 的包：`WasmAdapter.install` 必须传 `require_signed=True`；无签名包被拒绝是正确行为，不要放宽。
5. 回归：`tests/test_plugin_hardening.py::test_signature_three_states`、`test_install_refuses_invalid_signature_but_allows_unsigned`。

#### D. 目录 / 安装器 / npm 变化

改 `app/plugin_market/sources.py`、`installer.py`、`security.py`：

- 新 category：加进 `_PROVIDER_CATEGORIES` 或 `_OTHER_KINDS`（后者要写清“为什么不支持”，页面直接展示）。
- asset 命名/摘要变化：改 `_wasm_asset`（当前认 `*wasm32*.zip` + `digest` 或 `.zip.sha256`）。
- 新目录 schema：先加显式版本判断与“目录版本不支持”的告警，再决定是否适配；不要静默按旧结构解析。
- npm 兜底：只允许配置的 registry 主机；包必须 sha512 与索引一致；不要为了“能装上”放宽完整性。
- 新下载域名：只能进 `security.trusted_hosts()` 的显式白名单；`GITHUB_TOKEN` 仍然只发 GitHub 域名。
- 回归：`tests/test_plugin_market.py`（parse/install/npm/兼容性）、`test_plugin_hardening.py`（安装加固、npm 主机与完整性）、`test_remote_zip_*`。

#### E. Magpie 环境/钩子变化

改 `app/plugin_runtime/magpie/host.mjs`：

- 开关默认值、key 规范化、最多 16 个；
- `load` 钳制与 5 分钟 TTL、`usage` 校验；
- `refreshLead` 默认值与续期失败不吞错；
- 新钩子若实现，补 host 的方法分派与 bridge 映射；未实现就在插件市场标“部分支持”，不要假装成功。

回归：`tests/test_magpie_runtime.py` 的环境语义用例、真实 zcode 包的默认开关用例、鉴权/额度/签到/反代主链路。

### 6.5 Step 3：更新测试夹具（钉版本 + 钉哈希）

`tests/plugin_fixtures.py` 是宿主契约的“事实来源”。上游发新版后：

1. 选有代表性的包：至少覆盖一个完整的 provider（模型/额度/签到）、一个登录型 provider、一个账号委托来源型（OfficeAce）。
2. 更新 `WASM_PINS[].version/url/sha256`（`pack.json`、`wasm.json`、入口 `.wasm`）或 `MAGPIE_PINS[].version/url/integrity`。
3. 哈希来源必须是**你亲自下载并核对过**的同一份包；不要用页面展示值直接抄。
4. 清掉旧缓存或换 `PLUGIN_TEST_CACHE` 目录，重新预热：

```bash
# Linux/macOS
PLUGIN_TEST_CACHE=/tmp/plugin-fixtures pytest tests/test_wasm_runtime.py -q

# Windows PowerShell
$env:PLUGIN_TEST_CACHE = "D:\cache\plugin-fixtures"
python -m pytest tests/test_wasm_runtime.py -q
```

5. 负向验证：故意改错一个哈希，确认测试把包当“没有”并 skip（而不是拿未知内容当基准）。
6. **向后兼容**：如果本系统仍声称支持旧版插件，保留至少一个旧包的 pin 与用例；不要只留最新版。

### 6.6 Step 4：文档同步

每次 B 线变更至少更新：

- 本文第 2 节基线表（官方版本、ABI、签名 key、夹具版本）；
- `docs/plugin-market.md` 中涉及能力边界、宿主方法、目录字段、环境变量的段落；
- 若新增/移除用户可见功能，更新插件中心文案与“排查”表。

### 6.7 Step 5：验证清单

按顺序跑：

```bash
# 1) 静态语法（宿主是 ESM）
node --check app/plugin_runtime/wasm/host.mjs
node --check app/plugin_runtime/magpie/host.mjs

# 2) 插件系统专项
python -m pytest \
  tests/test_plugin_hardening.py \
  tests/test_plugin_market.py \
  tests/test_wasm_runtime.py \
  tests/test_wasm_login.py \
  tests/test_wasm_adopt.py \
  tests/test_magpie_runtime.py \
  tests/test_plugin_backup.py -q

# 3) 全量回归（必须 0 failed）
python -m pytest tests -q
```

手工验收（建议在隔离 `DATA_DIR` 上）：

1. 插件市场刷新目录，确认新条目/兼容性文案正确；
2. 本地 zip 安装新版 WASM 包，宿主启动 `ready`；
3. 添加/导入一个测试账号：模型列表、额度、签到/领取、一次对话；
4. `WASM_RUNTIME_DEBUG=1` 时用 `POST /api/plugin-market/wasm/providers/<provider>/hostcall` 直接验证可疑宿主方法；
5. 停用/卸载/重装，确认账号守卫与聚合路由清理正常；
6. 备份导出再导入，确认 Magpie/WASM 原生凭证不丢。

### 6.8 Step 6：发布与回滚

- 提交信息写清「对齐上游 X.Y.Z / 能力表变更 / 新签名 key」；把上游版本、目录抓取日期写进 PR/提交说明。
- 发布说明面向用户：新增支持哪些插件/能力、哪些仍不支持、需要更新插件还是升级本系统。
- 回滚 = 回退代码 + 回退夹具 pin；已装插件的数据不动。若新版本已经写入凭据/状态，回滚前先备份 `data/plugin_market/`。
- **不要**在同一个提交里同时做“上游能力适配”和无关重构，方便单独回滚。

---

## 7. 变更应对速查表

| 上游变化 | 本地改哪里 | 必跑测试 |
|---|---|---|
| 插件只是发新版（格式不变） | 无需改代码；按需更新 `tests/plugin_fixtures.py` pin | `test_wasm_runtime` / `test_magpie_runtime` |
| 目录新增 category | `sources._PROVIDER_CATEGORIES` / `_OTHER_KINDS` | `test_collector_and_task_entries_explain_themselves`、`test_parse_agent2providers_catalog` |
| asset 命名 / digest 字段变化 | `sources._wasm_asset`、`_compatibility` | `test_parse_agent2providers_*`、`test_plugin_hardening` 安装用例 |
| 目录 `schema` 升级 | `sources.parse_agent2providers` 加显式版本判断 | 新增目录快照解析测试 |
| `pack.json.protocol` / `wasm.json.abi` 升级 | `capabilities.validate_manifest`、`capabilities.ABI/TARGET`、`runtime.read_pack` | `test_plugin_hardening::test_manifest_*`、`test_wasm_runtime::test_read_pack_*` |
| 新增/下线能力 | `capabilities.json` 的 `official` / `labels` / `dependencies` / `limits` / `methods` / `unsupported` / `retired` | `test_manifest_rejects_unknown_and_retired_capabilities`、`test_compat_level_follows_declared_capabilities` |
| 新增宿主方法 / 能力参数 | `host.mjs` 分派 + `capabilities.json.methods` + 平台 bridge | `test_host_gate_refuses_undeclared_and_unsupported`、`test_host_gate_counts_capability_bearing_params` |
| 签名公钥轮换 | `signature.OFFICIAL_PUBKEYS`（追加，不删旧） | `test_signature_three_states`、`test_install_refuses_invalid_signature_but_allows_unsigned` |
| 签名 payload 变化 | `signature.signing_payload` | 同上 + 新真实包验签 |
| 目录 `requireSigned` 变化 | `adapters.WasmAdapter.install` 传 `require_signed` | `test_install_refuses_invalid_signature_but_allows_unsigned` |
| Magpie 开关默认值/环境语义 | `magpie/host.mjs` 的 `optionDefinitions` / `effectiveOptions` / `magpieEnv` | `test_magpie_environment_matches_official_semantics`、真实 zcode 默认开关用例 |
| Magpie 分发/registry 形态 | `sources._registry_map` / `_version_of` / `_npm_as_release` | `test_registry_map_accepts_both_shapes`、`test_parse_magpie_*` |
| npm-only 包 / 换 registry | `config.PLUGIN_MARKET_NPM_REGISTRY`、`security.trusted_hosts`、`installer._fetch` | `test_npm_source_requires_matching_registry_host`、`test_npm_fallback_requires_identical_integrity` |
| 自动更新判定/目录字段 | `sources` 版本/摘要、`autoupdate.py` | `test_plugin_market` 相关用例 |
| 备份凭证形状变化 | `plugin_runtime/backup.py` | `test_plugin_backup.py` |

---

## 8. 兼容性与弃用策略

1. **能力表只增不删**：新增能力保持向后兼容；官方明确下线的能力放 `retired`，旧插件收到“请更新插件”的可操作报错，而不是崩溃或静默失败。
2. **未知能力 fail closed**：目录里声明了官方清单没有的能力 → 市场标「本地不支持」且禁止安装；已装插件加载失败要给明确能力名与升级提示。
3. **不静默忽略未知字段**：影响执行语义的新清单字段必须显式校验；纯展示字段可忽略。
4. **签名三态不放宽**：带签名但验不过 = 拒绝；没带签名 = 允许但登记为未签名；`requireSigned` 包必须有有效签名。
5. **旧公钥不删**：公钥轮换是“追加新 key”，直到确认所有官方旧包已退役。
6. **不自动跨 ABI**：ABI/协议大版本升级先拒绝并给提示；支持新版本要单独评估、单独发版，不与日常能力新增混在一起。
7. **目录未知类别整条丢弃**（与官方同口径），但已知“非 provider”类别要保留条目并解释为什么不支持。
8. **平台数据不被插件更新破坏**：更新只覆盖包目录，账号/分组/日志/聚合路由成员不动；卸载才走账号守卫与级联删除。
9. **备份契约不变**：`wcCredentials` 完整原生凭证、9router 字段仅占位；Magpie/WASM 的 `magpie*` / `wasm*` 字段不能因新版本被改写或丢失。

---

## 9. 监控与排查（升级相关）

| 位置 | 看什么 |
|---|---|
| `DATA_DIR/plugin_market/autoupdate-report.json` | 最近一轮更新结果、跳过原因、目录告警 |
| `DATA_DIR/plugin_market/wasm-runtime.log` | WASM 宿主启动、`configHash`、加载失败、未知方法、EADDRINUSE |
| `DATA_DIR/plugin_market/magpie-runtime.log` | Magpie sidecar 启动、插件加载/鉴权/续期失败 |
| 运行环境页状态 | `ready`、`errors`、版本、`configHash` |
| 插件市场条目 | 兼容性（完整/部分/不支持）、`compatibilityNote`、`capabilityAnalyzed` |
| `WASM_RUNTIME_DEBUG=1` + hostcall | 直接验证宿主方法，排除插件自身 RPC 入口问题 |

常见症状与处置：

- **新版插件显示“部分支持”**：看 `wasm.json.requires` 里哪些能力在 `capabilities.json.unsupported`；需要就按 6.4-B 实现，不需要就如实保留。
- **新版插件禁止安装“不支持能力 X”**：说明能力表不认识 X。先确认 X 是否官方能力；是→补表；不是→插件私有扩展，保持拒绝。
- **签名 `invalid` 且 keyId 是新值**：按 6.4-C 追加公钥；不要关签名校验。
- **目录刷新后条目消失**：可能是 category 被改名或 asset 命名变化；用抓下来的 JSON 对照 `sources` 解析。
- **自动更新一直失败**：先看报告与网络；Magpie 分发失败会走 npm 兜底，但完整性必须一致。
- **更新后旧账号功能异常**：先确认是否插件版本回退/能力变化；用旧包重装验证，再决定改兼容层还是限制版本。

更完整的用户侧排查见 [plugin-market.md](plugin-market.md#排查)。

---

## 10. 维护节奏

| 频率 | 动作 |
|---|---|
| 每月 | 看一次自动更新报告与目录告警；抽查 1–2 个热门插件的新版本在测试环境能装、能查额度/模型 |
| 每季度 | 对照一次官方能力表/宿主文档；确认 `capabilities.json` 的 `_comment` 与官方版本一致；跑一遍全量 |
| 上游每次 minor/major 发版 | 按第 6 节完整 runbook；先判定 L1–L4 |
| 官方新增 category / 签名 key / ABI | 立即评估（L2–L4），不要等用户报错 |
| 安全事件（签名失效、目录被投毒、下载域异常） | 先关对应运行时自动更新/停用插件，再按第 4 节取证；不放宽校验 |

维护记录建议直接追加在本文末尾：

| 日期 | 上游版本/事件 | 处理 | 验证 |
|---|---|---|---|
| 2026-12-12 | 建立基线：能力表对齐 3.6.8；夹具 zcode 0.1.8 / trae 0.1.7 / officeace 0.1.3 / magpie-zcode 0.1.80 | — | 全量 807 通过 |

---

## 11. 附录：关键文件与测试映射

| 文件 | 职责 |
|---|---|
| `app/plugin_runtime/wasm/capabilities.json` | 官方能力表、方法权限、依赖、上限、已下线能力（Python/宿主共用） |
| `app/plugin_runtime/wasm/capabilities.py` | 清单校验、兼容性分析、能力状态 |
| `app/plugin_runtime/wasm/host.mjs` | 自研 WASM 宿主：ABI 桥、宿主方法、权限闸、流式协议 |
| `app/plugin_runtime/wasm/runtime.py` | 读包/安装/登记、宿主进程管理、平台映射数据 |
| `app/plugin_runtime/wasm/signature.py` | Ed25519 三态验签与签名 payload 重建 |
| `app/plugin_runtime/wasm/bridge.py` | 插件 provider ↔ 平台客户端（额度/签到/模型/对话） |
| `app/plugin_runtime/magpie/host.mjs` | Magpie 钩子调用与环境语义（option/load/usage/refresh） |
| `app/plugin_market/sources.py` | 三类目录源归一、category 路由、兼容性、npm 元数据 |
| `app/plugin_market/installer.py` | 下载、完整性、解包、npm 兜底、试导入 |
| `app/plugin_market/adapters.py` | 安装/卸载/启停、`requireSigned`、平台 key 推算 |
| `app/plugin_market/security.py` | 下载域名白名单 |
| `app/plugin_market/autoupdate.py` | 自动更新线程、退避、报告 |
| `app/plugin_runtime/backup.py` | 两类插件平台的备份往返契约 |
| `tests/plugin_fixtures.py` | 固定版本 + 逐文件哈希的测试包 |
| `tests/test_plugin_hardening.py` | 签名/清单/安装/卸载/完整性加固 |
| `tests/test_plugin_market.py` | 目录解析、兼容性、npm、安装 |
| `tests/test_wasm_runtime.py` | 真实 WASM 包的宿主契约与 gate |
| `tests/test_wasm_login.py` / `test_wasm_adopt.py` | WASM 登录流程 / 本机库采纳 |
| `tests/test_magpie_runtime.py` | Magpie 钩子、环境语义、鉴权/额度/签到/反代 |
| `tests/test_plugin_backup.py` | 插件平台备份往返 |

### 常用命令速查

```bash
# 专项回归
python -m pytest tests/test_plugin_hardening.py tests/test_plugin_market.py \
  tests/test_wasm_runtime.py tests/test_wasm_login.py tests/test_wasm_adopt.py \
  tests/test_magpie_runtime.py tests/test_plugin_backup.py -q

# 全量
python -m pytest tests -q

# 宿主语法
node --check app/plugin_runtime/wasm/host.mjs
node --check app/plugin_runtime/magpie/host.mjs

# 强制刷新目录（需登录会话；管理员可在插件市场点刷新）
curl -X POST http://127.0.0.1:8765/api/plugin-market/refresh
```

> 每次 B 线升级完成后，把“上游版本、能力表变化、夹具版本、未支持清单”写进发布说明；下一个维护者据此就能判断该不该跟。