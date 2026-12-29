# 插件市场与插件中心

插件市场把本仓库平台包与外部 Python 平台插件统一成一份目录；插件中心是管理员的
可视化入口（侧栏「插件中心」，路由 `/plugins-view`）。所有插件都是进程内
`native-python` 平台：**安装 = 写入平台启用清单，卸载 = 从启用清单移除**
（外部插件同时删除安装目录）。系统不提供外部 JS 插件运行时。

## 入口与页面

插件中心只对管理员可见，分两个页签：

- **插件市场**：展示全部可用平台插件（内置平台包 `app/platforms/<pkg>/`、已安装的
  外部插件 `data/plugins/<key>/`，以及插件发行索引里尚未安装的外部发行插件），
  支持按名称/描述搜索、查看详情、安装 / 卸载；发行索引里的未安装外部插件可直接点
  「安装」下载发行 zip 到数据目录并启用（发行包元数据来自发行说明的 plugin-meta）；
  有账号占用的插件默认拒绝卸载，可确认强制卸载（级联删除该平台全部账号数据）。
  每个插件显示独立版本号；打开页面后台检查一次插件独立发行版更新，「检查更新」可手动刷新，
  有更新的已安装插件显示「可更新 x.y.z」与「更新」按钮（内置平台包装为覆盖包，外部
  GitHub/zip 直链来源按记录地址重新拉取，有发行版的走发行 zip）；覆盖包生效中的
  插件显示「已独立更新」，详情里可「还原主体随附版本」。
- **已安装**：只看当前已启用平台，支持卸载、检查更新/一键更新与「清理无账号插件」
  （预览后执行，virtual 平台如 `opencode-zen` 无账号也豁免）。

本地 zip 与 GitHub 仓库安装属于外部 Python 插件安装（详见 [plugins.md](plugins.md)）。

## 目录源与安装状态

- 目录层只读取平台元数据与已安装清单，不执行平台客户端代码；内置平台与外部插件的
  `spec.py` 仍会在注册表加载时导入（外部插件安装即管理员显式引入任意 Python 代码），
  因此安装入口仅限管理员。来源只有 `native`（标签「本仓库」）。
- `sources.native_entries()` 遍历 `available_platforms()`：内置平台包 + 扫描
  `DATA_DIR/plugins/<key>/spec.py` 得到的外部插件；再合并 `releases.cached_latest()`
  里尚未安装的外部发行包（标题/描述/能力来自发行说明里的 `plugin-meta` 元数据，
  缺失时回退为包名），因此看到「检查更新」或打开页面后台检查后，未安装的新插件也会
  出现在市场并可直接安装。
- 每条 `MarketEntry` 的 `installed` / `enabled` 来自 `data/installed_platforms.json`；
  外部插件额外标记 `external: true`。`public()` 会隐藏内部 `source_ref`，并暴露：
  `version`（当前生效的代码版本 = `spec.version`）、`installedVersion`、
  `latestVersion`（最近一次检查到的插件发行版版本）、`updateAvailable`（已安装且发行版更新）、
  `package`（内置包目录名）、`overlaid` / `bundledVersion`（覆盖包生效标志与主体随附版本）、
  `origin`（外部插件安装来源记录）。
- 「更新检查」只读 `plugin_market/releases.py` 的内存缓存（不阻塞页面）；缓存来自
  GitHub Releases 列表里 `plugin-<pkg>-v<version>` 标签的最新版本，`check-updates`
  才真正联网（TTL 默认 600 秒，`PLUGIN_RELEASES_URL` / `PLUGIN_UPDATE_CHECK_TTL` 可配）；
  失败不抛 500，错误放在载荷 `updates.error` 并保留上一次成功缓存。
- 图标由 `plugin_market/icons.py` 解析：`static/logos/` 下的文件名或图标名映射为
  `/static/logos/<name>`，未知图标回退空串（前端画通用字形）。
- 本仓库平台没有独立可停用的运行时：启用即写入启用清单，停用请走卸载（带账号守卫）。
  安装 / 重新启用统一走 `plugin_market.service`：写启用清单、挂载平台自有路由，并
  后台同步所有用户的规则聚合路由入口；外部插件安装失败时首次安装会回收目录。

## API

需要管理员登录（除 `/api/platforms/meta` 等普通用户接口外）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/plugin-market/entries` | 插件目录；支持 `q`、`source`、`refresh` |
| POST | `/api/plugin-market/refresh` | 重新读取目录 |
| POST | `/api/plugin-market/install` | 安装，body `{id, version?}` |
| POST | `/api/plugin-market/uninstall` | 卸载，body `{id, force?}` |
| POST | `/api/plugin-market/enable` | 启用/停用，body `{id, enabled}`（原生平台停用会被拒绝） |
| POST | `/api/plugin-market/cleanup-unused` | 清理无账号插件，body `{dryRun?}` |
| POST | `/api/plugin-market/check-updates` | 检查插件独立发行版更新，body `{force?}`（默认 `true`）；返回带 `updates{checkedAt,error,count}` 的目录 |
| GET | `/api/plugin-market/auto-update` | 自动插件更新设置（默认开启）：`{enabled, intervalHours, last}`，`last` 为最近一轮自动检查/更新结果 |
| POST | `/api/plugin-market/auto-update` | 开启/关闭自动插件更新，body `{enabled}`（布尔） |
| POST | `/api/plugin-market/update` | 升级单个已安装插件到发行版最新版 / 按来源重新拉取，body `{id}`；返回 `{ok,updated,version,previousVersion}` |
| POST | `/api/plugin-market/revert` | 移除内置平台包的独立更新覆盖包、还原主体随附版本，body `{id}` |

平台中心接口（`app/routers/platforms_router.py`）：

- `GET /api/platforms/center`：插件中心数据（平台清单、启用状态、账号计数等）
- `POST /api/platforms/center/install-zip`：上传 zip 安装外部 Python 插件
- `POST /api/platforms/center/install-github`：按 GitHub 仓库 / 子目录 / zip 直链安装
- `POST /api/platforms/center/{key}/install`、`POST /api/platforms/center/{key}/uninstall`
- `GET /api/platforms/meta`：前端渲染用的平台元数据

## 数据与卸载规则

```
data/
├── installed_platforms.json   # 全局平台启用清单（原子写、缓存失效、损坏留档）
├── plugin_sources.json        # 外部插件安装来源（zip 文件名 / GitHub 地址或 zip 直链）
├── plugins/<key>/             # 外部 Python 插件目录（spec.py / client.py / ...）
├── plugin_packages/<pkg>/     # 内置平台插件的独立更新覆盖包（同 app/platforms/<pkg>/ 布局）
│   ├── state.json             #  覆盖包版本/来源/安装时间索引
│   └── _superseded/           #  已被主体新版本追平/被还原的旧覆盖包留档
└── checkin.db                 # 账号数据（卸载默认保留）
```

- **启用清单**：写入原子替换；读取有缓存并按文件变化失效；读失败抛明确错误，
  不当作空清单覆盖；损坏文件挪为 `installed_platforms.json.corrupt-<时间>` 留底。
- **卸载守卫**：统计**全部用户**在该插件名下平台的账号数；有账号默认拒绝，
  `force=true` 级联删除这些平台上全部用户的账号、签到日志与分组；随后同步摘除
  聚合路由中指向被卸载平台的成员（手动与规则方式都覆盖）。
- **清理无账号插件**：`cleanup_unused(dry_run)` 只把无账号且非 virtual 的已安装
  插件列为候选；执行时逐个走同一条卸载路径，单个失败不影响其余条目。
- **外部插件**：卸载时同时删除 `data/plugins/<key>/` 目录与来源记录；重复安装同 key =
  升级覆盖，账号数据保留。安装期有路径穿越、体积上限（zip 20MB / 解压 100MB /
  4000 条目）、试导入校验与 `version` 必填校验。私有 GitHub 仓库依赖环境变量 `GITHUB_TOKEN`，
  令牌只会发送到 GitHub 自家域名。
- **独立更新覆盖包**：`plugin_packages/<pkg>/` 由插件中心一键升级（或后台自动更新）写入，版本严格高于
  主体随附版本才生效，按同名 `app.platforms.<pkg>` 导入（钩子/路由热更新）；主体发版追平
  后自动退场到 `_superseded/`；`revert` 立即还原；zip 需顶层目录 = 包名、只含一个
  `spec.py`、key 集合与内置包一致、下载 sha256 与发行资产摘要一致（若 GitHub 提供）。
- **自动更新**（`app/services/plugin_auto_update.py`）：后台线程每 60 秒 tick，开关开启
  （默认，`runtime_settings.auto_plugin_update_enabled`，存 meta 键 `auto_plugin_update`）
  且距上次检查满 `PLUGIN_AUTO_UPDATE_INTERVAL_HOURS`（默认 6 小时）时执行一轮：调
  `service.check_updates(force=True)` → 对「已安装 + 可更新」的插件逐个调
  `service.update_plugin`；结果（时间 / `updated` / `failed` / `error`）写入 meta
  `plugin_auto_update_last`，设置页「系统全局 → 插件自动更新」展示并可关闭。检查失败只
  记录不抛出，下一轮到间隔后重试；单个插件更新失败不影响其余。覆盖内置平台包与
  发行索引里有 `plugin-<key>-v*` 版本的外部插件（含本地 zip 安装的）。