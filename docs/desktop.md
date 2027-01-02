# 桌面安装包（Tauri + Vue3 + TypeScript）

本仓库除了 Docker/Compose 部署，还能产出 **Windows / macOS / Linux** 三平台桌面
安装包。桌面版与服务器版共用同一套业务代码：

```
Tauri（Rust）窗口与进程生命周期
  ├─ Vue3 + TypeScript 启动页（Vite 构建，只在启动/失败时显示）
  ├─ 随包 Python 3.12 冻结后端（PyInstaller，FastAPI + 现有全部业务）
  │    └─ 静态页面/模板/captcha_node 等资源都在冻结包内
  └─ 随包 Node 22 运行时（验证码求解器）
```

**Docker 部署完全不变**：`Dockerfile` / `docker-compose.yml` 没有引用 `desktop/`
任何文件；桌面链是纯新增。`.dockerignore` 已排除桌面构建产物，服务器构建上下文
与缓存行为不受影响。

> 为什么业务页面不重写成 Vue：现有管理面是 FastAPI 渲染 + Jinja 模板，桌面窗口
> 直接加载本机后端页面，才能保证 Docker 与桌面行为一致、不维护两套 UI。Vue3+TS
> 负责的是 Tauri 的本地启动页/错误页（轮询后端状态、重试、打开日志）。

---

## 1. 目录结构

```
desktop/
├── backend_main.py       # 桌面后端入口（数据目录/端口/stdio 优雅退出）
├── backend.spec          # PyInstaller onedir 配置（资源/hidden imports）
├── smoke_backend.py      # 冻结后端冒烟（启动/建库/静态资源/退出）
├── prepare_vendor.py     # CI 把官方 Node 可执行文件复制进安装包
├── build/icon.svg        # 应用图标源（与页面 favicon 同一 brand-logo 路径）
├── build/icon.png        # 由 icon.svg 生成，tauri icon 再生成各平台图标
├── ui/                   # Vue3 + TypeScript 启动页（Vite）
├── tauri-ui/             # Vite 构建产物（git 忽略，Tauri frontendDist）
└── src-tauri/
    ├── Cargo.toml
    ├── tauri.conf.json   # 窗口/打包/资源映射/NSIS/DMG/AppImage/deb
    ├── entitlements.mac.plist
    ├── capabilities/     # Tauri 权限（主窗口 core:default）
    ├── icons/            # tauri icon 生成
    └── src/main.rs       # Rust：单实例、启动后端、托盘、外链、优雅退出
```

构建产物（全部 git 忽略）：

- `desktop/resources/awc-backend/`：PyInstaller 冻结后端（onedir）
- `desktop/vendor/node/`：随包 Node
- `desktop/tauri-ui/`：Vue 构建结果
- `desktop/src-tauri/target/`：Rust 编译与安装包
- `build/pyinstaller/`：PyInstaller 工作目录

---

## 2. 运行时行为

### 2.1 启动链路

1. Tauri 建主窗口，先显示 Vue 启动页（`tauri-ui/index.html`）。
2. Rust 选端口并启动 `resources/backend/awc-backend`，把数据目录、端口和随包
   Node 路径通过环境变量注入：
   - `AWC_DESKTOP=1`
   - `AWC_DESKTOP_VERSION`（桌面壳 `Cargo.toml` 版本，用于面板检查桌面更新）
   - `DATA_DIR` / `AUTHS_DIR` / `LOG_DIR`
   - `PORT`
   - `ZCODE_NODE_PATH`
3. 轮询 `GET /login`，就绪后导航到 `http://127.0.0.1:<port>/`；失败则启动页显示
   错误、日志入口与「重试启动」。
4. 关闭窗口默认隐藏到系统托盘，本地后端与反代服务继续运行；从托盘菜单
   「退出」或菜单退出时，Rust 关闭后端 stdin，`backend_main.py` 读到 EOF 后让
   uvicorn 正常 shutdown（停调度线程、落库）；5 秒未退出才杀进程树。

### 2.2 端口

- 管理面优先 **8765**（与 Docker 默认一致），被占用则顺延到 8766–8864，并把选中
  端口写进 `DATA_DIR/desktop.json`；之后启动优先复用，外部反代客户端地址稳定。
- Windows/Linux 不创建窗口菜单栏（顶部不会出现「应用 / 编辑」一栏），托盘菜单提供
  「在浏览器中打开本地页面 / 打开数据目录 / 打开日志目录 / 重启本地服务 / 退出」；
  macOS 保留系统菜单栏用于标准编辑快捷键。反代 Base URL 即 `http://127.0.0.1:<port>/v1`。

### 2.3 数据目录

Tauri 的 `app_data_dir()`（标识符 `com.zhuangjie.aic-checkin`）：

| 平台 | 默认数据目录 |
|---|---|
| Windows | `%APPDATA%\com.zhuangjie.aic-checkin` |
| macOS | `~/Library/Application Support/com.zhuangjie.aic-checkin` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/com.zhuangjie.aic-checkin` |

里面有 `checkin.db`、`secret.key`、`plugins/`、`logs/`、
`desktop.json`（管理面端口）等。安装/升级/卸载**不会删除**这个目录；备份就备份
整个目录。菜单「打开数据目录」可直接定位。

便携/测试可用环境变量 `AWC_DATA_DIR` 覆盖数据目录（不写注册表/不碰默认用户
目录），例如：

```bash
AWC_DATA_DIR=/tmp/awc-data ./AI福利自动签到
```

日志：

- `logs/desktop.log`：Rust 启动记录、后端 stdout/stderr、端口与错误。
- `logs/desktop-backend.log`：仅当冻结后端拿不到 stdio（例如手工双击运行）时的
  兜底日志。

### 2.4 外部链接与 OAuth

- 主窗口只允许停留在本机后端地址；其它 `http(s)` 导航交给系统默认浏览器。
- 前端 `window.open("about:blank")` 的授权占位窗会被 Tauri 接管：真正导航到
  第三方授权页时打开系统浏览器并回收占位窗，不会把主窗口带离应用。
- 浏览器回调仍由本机后端接收（如 Trae 的 `127.0.0.1:18080`）；若服务商限制
  桌面/WebView 登录，可继续用页面上的「粘贴回调链接」兜底。

### 2.5 面板内检查与更新

桌面安装包随服务端主体 `v*` Release 一起发布，作为附件挂在同一个 Release 下
（不再单独创建 `desktop-v*` Release）。安装包文件名固定为
`AI-Welfare-Checkin-<桌面版本>-<平台>.<后缀>`，面板「设置 → 版本与更新」从
附件名读取当前最新桌面版本，再与桌面壳里的 `AWC_DESKTOP_VERSION` 比较；同时
兼容历史独立的 `desktop-v*` Release，便于旧版过渡。点击「下载安装包」后后端把
当前平台安装包下载到 `DATA_DIR/updates/` 并做大小与 SHA-256 校验（支持进度、
取消与断点重下覆盖）；完成后点击「安装并重启」，桌面壳校验安装包路径只位于受控
更新目录内，随后停止本地后端、启动安装器并退出应用（Windows 静默安装 `/S /R`
后自动重启；macOS 打开 dmg；Linux 打开 deb 或运行新版 AppImage）。数据目录与
账号配置不受影响。

> 版本过渡：1.2.0 及更早版本的更新检查只认 `desktop-v*` 标签；1.2.1（v1.10.8）
> 的更新检查会受历史 v1.10.6 附件影响而误判最新版；1.2.2 / 1.2.3 的桌面壳能力文件漏放行
> `desktop_install_update` 命令，点「安装并重启」会报 `Command desktop_install_update not
> allowed by ACL`。这些旧版本都需手动安装一次 1.2.4+ 安装包（从主体 Release 附件下载），
> 从 1.2.4 起即可在面板内直接检查并更新后续版本。
> 主体 Release 只认版本号最高的一个带桌面安装包的 Release，历史 `v1.10.6` 中按系统版本命名的旧桌面附件不会参与桌面更新比较。

桌面壳命令通过 `build.rs` 的 `AppManifest` 生成 `allow-*` ACL 权限：本地启动页能力放行
`backend_status` / `restart_backend` / `open_log_dir` / `open_data_dir`，本机后端页面
（`127.0.0.1` / `localhost` 远端来源）单独由 `remote-update` 能力只放行
`desktop_install_update`。新增桌面命令时必须同步注册到 `build.rs` 与对应能力文件。

### 2.6 平台插件与验证码

- 平台插件（本仓库平台包与外部 Python 插件）在冻结后端进程内运行，不依赖随包 Node。
- 外部插件安装在用户数据目录的 `plugins/<key>/`，由插件中心本地 zip / GitHub 安装与管理，
  规则与服务器版一致。
- 阿里云无痕验证码求解器（`captcha_node`）已打进冻结后端，但**浏览器本体不打包**：
  使用系统 Chrome / Edge / Chromium；找不到时自动降级为「只发现、页面过码领取」，
  不影响其它功能。Linux 桌面建议安装 `chromium` 或 Chrome。

---

## 3. 本地构建

> PyInstaller 不能跨平台交叉编译：Windows 包在 Windows 构建，macOS 包在 macOS
> 构建，Linux 包在 Linux 构建。下面的命令在对应平台上执行。

### 3.1 前置

- Python **3.12（64 位）** + `pip`
- Node **22.24.0**（与 CI 一致；`node --version` 确认）
- Rust stable（`rustup` 安装；当前 CI 用 stable）
- 平台工具链：
  - Windows：MSVC Build Tools；WebView2 Runtime（Win10/11 一般自带，安装包内含
    bootstrapper）
  - macOS：Xcode Command Line Tools（x64 构建需在 Intel runner 或装 x86_64 target）
  - Linux：`libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev patchelf
    libarchive-tools libgtk-3-dev`

### 3.2 构建步骤

```bash
# 1) Python 依赖 + 冻结后端
python -m pip install -r requirements.txt "pyinstaller>=6.10,<7"
python desktop/prepare_vendor.py            # 把 PATH 里的 node 复制进 vendor/
(cd captcha_node && npm ci --omit=dev --no-audit --no-fund)
python -m PyInstaller --clean --noconfirm desktop/backend.spec \
  --distpath desktop/resources --workpath build/pyinstaller

# 2) 冻结包冒烟（起服务、建库、取静态资源、优雅退出）
python desktop/smoke_backend.py

# 3) 桌面依赖 + Vue 类型检查
cd desktop
npm ci
npm run icons
npm run ui:typecheck

# 4) 打当前平台安装包（tauri build 会自动先执行 ui:build）
npm run build:win          # Windows → NSIS .exe
npm run build:linux        # Linux   → AppImage + deb
npm run build:mac:arm64    # macOS Apple Silicon → .dmg
npm run build:mac:x64      # macOS Intel → .dmg
```

产物在：

```
desktop/src-tauri/target/release/bundle/nsis/*.exe
desktop/src-tauri/target/release/bundle/appimage/*.AppImage
desktop/src-tauri/target/release/bundle/deb/*.deb
desktop/src-tauri/target/<triple>/release/bundle/dmg/*.dmg
```

> 只有 `npm run ui:build` 而没打安装包时，`desktop/tauri-ui/` 可以直接用浏览器
> 打开检查样式；它不参与业务页面。

### 3.3 版本号

一次发版要同步三处（Tauri 要求一致）：

- `desktop/package.json` 的 `version`
- `desktop/src-tauri/Cargo.toml` 的 `version`
- `desktop/src-tauri/tauri.conf.json` 的 `version`

改完 `cd desktop && npm install --package-lock-only && cargo check`（后者会更新
`Cargo.lock`）。安装包文件名由 Tauri 生成，不含版本号的固定前缀。

---

## 4. GitHub Actions

工作流：`.github/workflows/desktop.yml`

- **触发**：Actions 页面手动 `Run workflow`（只构建、不上传），或推送主体版本
  标签 `v*`（随主体 Release 一起发桌面安装包）；普通提交不构建。
- **矩阵**：
  | Job | Runner | 产物 |
  |---|---|---|
  | `windows-x64` | `windows-latest` | NSIS `.exe` |
  | `macos-arm64` | `macos-15` | `.dmg`（Apple Silicon；macOS 14 runner 已于 2026-11 退役） |
  | `macos-x64` | `macos-15-intel` | `.dmg`（Intel，该 runner 可用至 2027-08） |
  | `linux-x64` | `ubuntu-22.04` | `.AppImage` + `.deb` |
- 每个 Job 都先跑：PyInstaller 冻结 → `smoke_backend.py` → Vue 类型检查 →
  Tauri 打包 → 上传 artifact（保留 14 天）。
- 推送 `v*` 标签时，`release.yml` 先构建镜像并创建主体 Release；`desktop.yml`
  的发布 job 等待该 Release 出现后，把 5 个平台安装包按桌面版本重命名并上传到
  同一个 Release（先删除该 Release 上旧的 `AI-Welfare-Checkin-*` 附件，再覆盖上传）。
  Latest 仍由主体 Release 占据，不再有独立桌面版 Release。
- 构建使用 `Swatinem/rust-cache` 缓存 `desktop/src-tauri/target`，显著缩短后续
  构建时间。

手动构建完成后在 Actions 运行页底部下载 `desktop-<平台>` artifact。

---

## 5. 签名与分发

当前是**社区未签名构建**：

- **Windows**：NSIS 安装包未做 Authenticode 签名，首次运行可能出现 SmartScreen
  「Windows 已保护你的电脑」；点「更多信息 → 仍要运行」。安装为当前用户，不需要
  管理员权限。
- **macOS**：Tauri 用 `signingIdentity: "-"` 做 **ad-hoc 签名**（Apple Silicon
  上必须），但没有 Developer ID、没有公证。首次打开若被 Gatekeeper 拦截：
  右键 App → 打开；或 `xattr -dr com.apple.quarantine "/Applications/AI福利自动签到.app"`。
- **Linux**：AppImage 直接 `chmod +x` 运行；deb 用系统包管理器安装。AppImage 仍
  依赖系统的 WebKitGTK 4.1 运行库（多数桌面发行版已带；缺失时装
  `libwebkit2gtk-4.1-0`）。

要正式分发时再加签名（不改代码结构）：

- macOS：配置 Apple Developer ID 证书与公证（Tauri 的环境变量/`signingIdentity`），
  把 `signingIdentity` 从 `"-"` 换成证书名。
- Windows：配置代码签名证书（Tauri `certificateThumbprint` / 签名命令）。
- 签名后仍建议保留未签名构建作为「自用」通道。

---

## 6. 与 Docker 部署的关系

| | Docker / Compose | 桌面安装包 |
|---|---|---|
| 启动 | `uvicorn app.main:app` | 冻结后端 `awc-backend`（同一 `app.main:app`） |
| Python | 镜像内 3.12 | 随包 3.12 |
| Node | 镜像内 Node 20 | 随包 Node 22 |
| 数据 | `./data` 挂载卷 | 用户数据目录（见 2.3） |
| 端口 | 8765 / 18080 映射 | 回环 8765（可顺延）+ 18080 回调 |
| 前端 | Jinja + `static/app-*.js` | 同一套页面，由本机后端提供 |
| 升级 | 面板一键更新容器镜像 | 面板下载安装包并一键安装重启，数据目录保留 |

`Dockerfile`、`docker-compose.yml`、`.dockerignore` 里的镜像构建步骤没有为桌面
改动；桌面新增文件全部在 `desktop/` 与 `.github/workflows/desktop.yml`。

---

## 7. 排查

| 现象 | 处理 |
|---|---|
| 启动页一直转圈 | 托盘菜单「打开日志目录」看 `desktop.log`；确认安装包 `resources/backend/awc-backend` 存在；端口冲突会顺延，不会卡住 |
| 「后端启动即退出」 | 多为冻结包缺资源。看 `desktop.log` 末尾；本地重新跑 `smoke_backend.py` 复现 |
| 页面打不开但进程在 | 托盘菜单「在浏览器中打开本地页面」；看 `desktop.json` 的端口是否被别的程序占用 |
| Windows 提示缺少 WebView2 | 安装包已带 bootstrapper（需联网）；也可手动装 Evergreen WebView2 Runtime |
| macOS 提示「已损坏 / 无法验证」 | 未签名/未公证，右键打开或 `xattr -dr com.apple.quarantine` |
| Linux 启动报 WebKit 相关错误 | 安装 `libwebkit2gtk-4.1-0`（AppImage）或直接装 deb 让依赖自动处理 |
| 界面首屏慢 / `awc-backend` CPU 高 | 确认安装包后端是 64 位（32 位加载 CA 证书会慢两个数量级）；本地检查磁盘与安全软件是否拦截 |
| 验证码一直不可用 | 装 Chrome/Edge/Chromium；Linux 桌面可装 `chromium`，或用页面过码领取 |
| OAuth 弹窗没反应 | 外部链接走系统浏览器；若服务商拦截，使用「粘贴回调链接」 |
| 想换数据目录 | 桌面版目前固定用平台数据目录；迁移时把整个目录复制到新机器对应位置（先退出应用） |

---

## 8. 后续维护清单

- 升级 Python 依赖：`requirements.txt` 变更后重新构建；`backend.spec` 若新增数据
  文件要同步加 `datas`。
- 升级 Node：同步 `.github/workflows/desktop.yml` 的 `node-version` 与文档；
  `prepare_vendor.py` 会自动取该版本。
- 升级 Tauri/CLI/Vue/Vite：`desktop/package.json` 与 `Cargo.toml` 同步更新，
  跑 `npm run ui:typecheck` + 三平台构建。
- 改图标：先改 `desktop/build/icon.svg`（与页面 `frontend/index.html` / `templates/base.html`
  的 favicon 保持同一 brand-logo 路径），再生成 `desktop/build/icon.png`
  （如 `convert -background none -density 384 desktop/build/icon.svg -resize 1024x1024 PNG32:desktop/build/icon.png`），
  最后 `cd desktop && npm run icons` 生成 `src-tauri/icons/`；`tests/test_desktop_packaging.py`
  会校验页面 favicon 与图标源路径一致。
- 改安装器行为：`desktop/src-tauri/tauri.conf.json` 的 `bundle.windows.nsis` /
  `bundle.macOS` / `bundle.linux`；改完至少验证对应平台安装/卸载/数据保留。
- 发版：同步主体版本 `app/version.py`、桌面三处版本号 → 打 `vX.Y.Z` 标签 →
  `release.yml` 建主体 Release、`desktop-installers` 出 5 个平台安装包并上传到同一
  Release 附件（文件名里的版本号来自桌面版本号）。