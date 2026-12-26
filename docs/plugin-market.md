# 插件市场与插件中心

插件市场把本仓库平台包与外部 Python 平台插件统一成一份目录；插件中心是管理员的
可视化入口（侧栏「插件中心」，路由 `/plugins-view`）。所有插件都是进程内
`native-python` 平台：**安装 = 写入平台启用清单，卸载 = 从启用清单移除**
（外部插件同时删除安装目录）。系统不提供外部 JS 插件运行时。

## 入口与页面

插件中心只对管理员可见，分两个页签：

- **插件市场**：展示全部可用平台插件（内置平台包 `app/platforms/<key>/` 与已安装的
  外部插件 `data/plugins/<key>/`），支持按名称/描述搜索、查看详情、安装 / 卸载；
  有账号占用的插件默认拒绝卸载，可确认强制卸载（级联删除该平台全部账号数据）。
- **已安装**：只看当前已启用平台，支持卸载与「清理无账号插件」（预览后执行，
  virtual 平台如 `opencode-zen` 无账号也豁免）。

本地 zip 与 GitHub 仓库安装属于外部 Python 插件安装（详见 [plugins.md](plugins.md)）。

## 目录源与安装状态

- 目录层只读取平台元数据与已安装清单，不执行平台客户端代码；内置平台与外部插件的
  `spec.py` 仍会在注册表加载时导入（外部插件安装即管理员显式引入任意 Python 代码），
  因此安装入口仅限管理员。来源只有 `native`（标签「本仓库」）。
- `sources.native_entries()` 遍历 `available_platforms()`：内置平台包 + 扫描
  `DATA_DIR/plugins/<key>/spec.py` 得到的外部插件。
- 每条 `MarketEntry` 的 `installed` / `enabled` 来自 `data/installed_platforms.json`；
  外部插件额外标记 `external: true`。`public()` 会隐藏内部 `source_ref`。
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
├── plugins/<key>/             # 外部 Python 插件目录（spec.py / client.py / ...）
└── checkin.db                 # 账号数据（卸载默认保留）
```

- **启用清单**：写入原子替换；读取有缓存并按文件变化失效；读失败抛明确错误，
  不当作空清单覆盖；损坏文件挪为 `installed_platforms.json.corrupt-<时间>` 留底。
- **卸载守卫**：统计**全部用户**在该插件名下平台的账号数；有账号默认拒绝，
  `force=true` 级联删除这些平台上全部用户的账号、签到日志与分组；随后同步摘除
  聚合路由中指向被卸载平台的成员（手动与规则方式都覆盖）。
- **清理无账号插件**：`cleanup_unused(dry_run)` 只把无账号且非 virtual 的已安装
  插件列为候选；执行时逐个走同一条卸载路径，单个失败不影响其余条目。
- **外部插件**：卸载时同时删除 `data/plugins/<key>/` 目录；重复安装同 key =
  升级覆盖，账号数据保留。安装期有路径穿越、体积上限（zip 20MB / 解压 100MB /
  4000 条目）与试导入校验。私有 GitHub 仓库依赖环境变量 `GITHUB_TOKEN`，
  令牌只会发送到 GitHub 自家域名。