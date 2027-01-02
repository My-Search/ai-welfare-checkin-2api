#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Tauri 桌面壳：只负责窗口、托盘菜单与 Python 后端的进程生命周期。
//! Windows/Linux 不创建窗口菜单栏（避免顶部多出一栏「应用 / 编辑」），
//! 所有操作收进系统托盘菜单；macOS 保留系统菜单栏以维持标准编辑快捷键。
//!
//! 应用本身仍是同一套 FastAPI + 静态页面；服务器部署（Docker/compose）不经过
//! 本文件。启动顺序：
//! 1. 建窗口加载本地 `index.html` 启动页；
//! 2. 选回环空闲端口，拉起随包的 PyInstaller 后端（stdin/stdout 管道）；
//! 3. 等 `/login` 可访问后导航到 `http://127.0.0.1:<port>/`；
//! 4. 关闭窗口默认隐藏到系统托盘，保持本地反代服务运行；托盘菜单「退出」或
//!    显式退出时才关 stdin，让 uvicorn 正常 shutdown，超时才杀进程树。
//!
//! 外部链接（OAuth 登录页）一律交给系统浏览器；`window.open("about:blank")`
//! 占位窗会在真正导航时打开系统浏览器并关闭占位窗，避免站内 WebView 卡在
//! 第三方登录页。

use std::{
    env,
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU16, AtomicU64, Ordering},
        Mutex,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use serde::Serialize;
#[cfg(target_os = "macos")]
use tauri::menu::{PredefinedMenuItem, SubmenuBuilder};
use tauri::{
    menu::{MenuBuilder, MenuItemBuilder},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    webview::{NewWindowResponse, WebviewWindowBuilder},
    AppHandle, Manager, RunEvent, State, Url, WebviewUrl, WebviewWindow, WindowEvent,
};

const APP_TITLE: &str = "AI福利自动签到";
const READY_TIMEOUT: Duration = Duration::from_secs(120);
const STOP_TIMEOUT: Duration = Duration::from_secs(5);
static AUTH_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Default)]
struct BackendStatus {
    ready: bool,
    error: String,
    url: String,
}

struct DesktopState {
    data_dir: PathBuf,
    log_dir: PathBuf,
    log: Mutex<Option<File>>,
    backend: Mutex<Option<Child>>,
    status: Mutex<BackendStatus>,
    loading_url: Mutex<Option<Url>>,
    backend_path: PathBuf,
    node: String,
    port: AtomicU16,
    generation: AtomicU64,
    starting: AtomicBool,
}

#[derive(Serialize, Clone)]
struct StatusView {
    ready: bool,
    error: String,
    url: String,
    data_dir: String,
}

#[tauri::command]
fn backend_status(state: State<'_, DesktopState>) -> StatusView {
    let status = state.status.lock().unwrap_or_else(|e| e.into_inner());
    StatusView {
        ready: status.ready,
        error: status.error.clone(),
        url: status.url.clone(),
        data_dir: state.data_dir.to_string_lossy().into_owned(),
    }
}

#[tauri::command]
fn restart_backend(app: AppHandle) {
    launch(app);
}

#[tauri::command]
fn open_log_dir(state: State<'_, DesktopState>) {
    let _ = open::that(&state.log_dir);
}

#[tauri::command]
fn open_data_dir(state: State<'_, DesktopState>) {
    let _ = open::that(&state.data_dir);
}

fn allowed_installer(path: &Path) -> bool {
    let ext = path
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if cfg!(windows) {
        ext == "exe"
    } else if cfg!(target_os = "macos") {
        ext == "dmg"
    } else {
        ext == "deb" || ext == "appimage"
    }
}

#[cfg(windows)]
fn launch_installer(path: &Path) -> Result<(), String> {
    // /S 静默更新，/R 安装完成后重启应用（与桌面版 NSIS currentUser 安装包匹配）。
    Command::new(path)
        .args(["/S", "/R"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("无法启动安装程序：{e}"))
}

#[cfg(target_os = "macos")]
fn launch_installer(path: &Path) -> Result<(), String> {
    Command::new("open")
        .arg(path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|e| format!("无法打开安装镜像：{e}"))
}

#[cfg(all(unix, not(target_os = "macos")))]
fn launch_installer(path: &Path) -> Result<(), String> {
    let ext = path
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if ext == "appimage" {
        use std::os::unix::fs::PermissionsExt;
        let mut perms = fs::metadata(path)
            .map_err(|e| format!("无法读取安装包权限：{e}"))?
            .permissions();
        perms.set_mode(perms.mode() | 0o111);
        fs::set_permissions(path, perms)
            .map_err(|e| format!("无法设置 AppImage 可执行权限：{e}"))?;
        Command::new(path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map(|_| ())
            .map_err(|e| format!("无法启动新版 AppImage：{e}"))
    } else {
        Command::new("xdg-open")
            .arg(path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map(|_| ())
            .map_err(|e| format!("无法打开安装包：{e}"))
    }
}

/// 启动已下载并校验过的桌面版安装包：只接受 DATA_DIR/updates 下的受控文件。
/// 先停本地后端释放可执行文件，再拉起安装器；命令返回后延迟退出应用，让
/// 前端能收到 IPC 结果，旧进程退出后安装器接管文件替换与重启。
#[tauri::command]
fn desktop_install_update(app: AppHandle, path: String) -> Result<(), String> {
    let state = app.state::<DesktopState>();
    let updates = fs::canonicalize(state.data_dir.join("updates"))
        .map_err(|_| "更新目录不存在，请重新下载安装包".to_string())?;
    let candidate = fs::canonicalize(PathBuf::from(path.trim()))
        .map_err(|_| "安装包文件不存在，请重新下载".to_string())?;
    if !candidate.starts_with(&updates) {
        return Err("安装包路径不在受控更新目录内".to_string());
    }
    if !candidate.is_file() {
        return Err("安装包不是有效文件".to_string());
    }
    if !allowed_installer(&candidate) {
        return Err("当前平台不支持该安装包格式".to_string());
    }
    stop_backend(&state);
    if let Err(err) = launch_installer(&candidate) {
        // 安装器未能启动时恢复本地服务，避免界面停留在后端已停状态。
        launch(app.clone());
        return Err(err);
    }
    write_log(&state, &format!("installer launched: {}", candidate.display()));
    let handle = app.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_millis(600));
        handle.exit(0);
    });
    Ok(())
}

/// 注入到 WebView 的轻量桥接：页面从内置加载页导航到本地 HTTP 后端后，
/// 仍可通过该桥调用桌面壳的安装命令（能力文件需放行 127.0.0.1 远程来源）。
fn desktop_bridge_script() -> String {
    format!(
        r#"(function () {{
  if (window.__AWC_DESKTOP__) return;
  var attached = false;
  function attach() {{
    if (attached) return;
    var internals = window.__TAURI_INTERNALS__;
    if (!internals || typeof internals.invoke !== "function") return;
    attached = true;
    window.__AWC_DESKTOP__ = {{
      version: "{version}",
      platform: "{os}",
      arch: "{arch}",
      installUpdate: function (path) {{
        return window.__TAURI_INTERNALS__.invoke("desktop_install_update", {{ path: String(path || "") }});
      }}
    }};
  }}
  attach();
  if (!attached) {{
    var timer = setInterval(function () {{
      attach();
      if (attached) clearInterval(timer);
    }}, 50);
    setTimeout(function () {{ clearInterval(timer); }}, 15000);
  }}
}})();"#,
        version = env!("CARGO_PKG_VERSION"),
        os = std::env::consts::OS,
        arch = std::env::consts::ARCH,
    )
}

fn timestamp() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("{secs}")
}

fn write_log(state: &DesktopState, text: &str) {
    let mut guard = state.log.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(file) = guard.as_mut() {
        let _ = writeln!(file, "[{}] {}", timestamp(), text);
        let _ = file.flush();
    }
    eprintln!("[desktop] {text}");
}

fn write_log_bytes(state: &DesktopState, bytes: &[u8]) {
    let mut guard = state.log.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(file) = guard.as_mut() {
        let _ = file.write_all(bytes);
        let _ = file.flush();
    }
}

fn open_log(log_dir: &Path) -> Option<File> {
    if fs::create_dir_all(log_dir).is_err() {
        return None;
    }
    let path = log_dir.join("desktop.log");
    if let Ok(meta) = fs::metadata(&path) {
        if meta.len() > 5 * 1024 * 1024 {
            let rotated = log_dir.join("desktop.log.1");
            let _ = fs::remove_file(&rotated);
            let _ = fs::rename(&path, rotated);
        }
    }
    OpenOptions::new().create(true).append(true).open(path).ok()
}

fn free_port() -> Result<u16, String> {
    let listener =
        TcpListener::bind("127.0.0.1:0").map_err(|e| format!("无法分配本地端口：{e}"))?;
    let port = listener
        .local_addr()
        .map_err(|e| format!("无法读取本地端口：{e}"))?
        .port();
    drop(listener);
    Ok(port)
}

fn port_available(port: u16) -> bool {
    TcpListener::bind(("127.0.0.1", port)).is_ok()
}

/// 管理面端口尽量固定（默认 8765），否则外部反代客户端每次启动都要改地址。
/// 首次选中的端口写进 `DATA_DIR/desktop.json`，之后优先复用；被占用再顺延。
fn choose_app_port(data_dir: &Path) -> u16 {
    let settings = data_dir.join("desktop.json");
    let saved = fs::read_to_string(&settings)
        .ok()
        .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())
        .and_then(|json| json.get("port").and_then(|value| value.as_u64()))
        .and_then(|port| u16::try_from(port).ok());
    if let Some(port) = saved {
        if port >= 1024 && port_available(port) {
            return port;
        }
    }
    for port in 8765..=8864 {
        if port_available(port) {
            let _ = fs::write(
                &settings,
                serde_json::json!({ "port": port }).to_string()
                    + "
",
            );
            return port;
        }
    }
    free_port().unwrap_or(8765)
}

fn bundled_node(resource_dir: &Path) -> Option<PathBuf> {
    let path = if cfg!(windows) {
        resource_dir.join("node").join("node.exe")
    } else {
        resource_dir.join("node").join("bin").join("node")
    };
    path.is_file().then_some(path)
}

fn system_node() -> Option<String> {
    Command::new("node")
        .arg("--version")
        .output()
        .ok()
        .filter(|out| out.status.success())
        .map(|_| "node".to_string())
}

/// 打包后资源在 `$RESOURCE/backend|node`；`tauri dev` 时回退到仓库的
/// `desktop/resources` 与 `desktop/vendor`（避免开发时必须先完整打包）。
fn runtime_paths(app: &AppHandle) -> (PathBuf, Option<PathBuf>) {
    let resource_dir = app.path().resource_dir().ok();
    let backend_exe = if cfg!(windows) {
        "awc-backend.exe"
    } else {
        "awc-backend"
    };
    if let Some(dir) = resource_dir.as_ref() {
        let backend = dir.join("backend").join(backend_exe);
        if backend.is_file() {
            return (backend, bundled_node(dir));
        }
    }
    let desktop = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let backend = desktop
        .join("resources")
        .join("awc-backend")
        .join(backend_exe);
    let node = desktop.join("vendor").join("node").join(if cfg!(windows) {
        "node.exe"
    } else {
        "bin/node"
    });
    (backend, node.is_file().then_some(node))
}

fn http_ready(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = match TcpStream::connect_timeout(&addr, Duration::from_millis(700)) {
        Ok(stream) => stream,
        Err(_) => return false,
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(700)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(700)));
    let request = b"GET /login HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n";
    if stream.write_all(request).is_err() {
        return false;
    }
    let mut buf = [0u8; 128];
    let read = match stream.read(&mut buf) {
        Ok(read) => read,
        Err(_) => return false,
    };
    let head = String::from_utf8_lossy(&buf[..read]);
    head.split_whitespace()
        .nth(1)
        .and_then(|code| code.parse::<u16>().ok())
        .map(|code| code < 500)
        .unwrap_or(false)
}

fn stop_backend(state: &DesktopState) {
    state.generation.fetch_add(1, Ordering::SeqCst);
    let mut guard = state.backend.lock().unwrap_or_else(|e| e.into_inner());
    let Some(mut child) = guard.take() else {
        return;
    };
    drop(child.stdin.take()); // stdin EOF → 后端 uvicorn 正常 shutdown
    let deadline = Instant::now() + STOP_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(100));
            }
            _ => break,
        }
    }
    #[cfg(windows)]
    {
        let pid = child.id().to_string();
        let _ = Command::new("taskkill")
            .args(["/PID", &pid, "/T", "/F"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = child.kill();
    }
    let _ = child.wait();
}

fn spawn_pipe_logger<R: Read + Send + 'static>(app: AppHandle, mut reader: R) {
    thread::spawn(move || {
        let mut buf = [0u8; 8192];
        loop {
            match reader.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    let state = app.state::<DesktopState>();
                    write_log_bytes(&state, &buf[..n]);
                }
                Err(_) => break,
            }
        }
    });
}

fn start_backend(app: &AppHandle) -> Result<String, String> {
    let state = app.state::<DesktopState>();
    stop_backend(&state);
    let port = choose_app_port(&state.data_dir);
    state.port.store(port, Ordering::SeqCst);
    if !state.backend_path.is_file() {
        return Err(format!(
            "后端可执行文件缺失：{}",
            state.backend_path.display()
        ));
    }

    let mut cmd = Command::new(&state.backend_path);
    cmd.env("AWC_DESKTOP", "1")
        .env("AWC_DESKTOP_VERSION", env!("CARGO_PKG_VERSION"))
        .env("DATA_DIR", &state.data_dir)
        .env("AUTHS_DIR", state.data_dir.join("auths"))
        .env("LOG_DIR", &state.log_dir)
        .env("HOST", "127.0.0.1")
        .env("PORT", port.to_string())
        .env("TRAE_CALLBACK_HOST", "127.0.0.1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONUNBUFFERED", "1")
        .current_dir(&state.data_dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if !state.node.is_empty() {
        cmd.env("ZCODE_NODE_PATH", &state.node);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    write_log(
        &state,
        &format!(
            "backend: {}  node: {}  data: {}  port: {}",
            state.backend_path.display(),
            if state.node.is_empty() {
                "(none)"
            } else {
                &state.node
            },
            state.data_dir.display(),
            port
        ),
    );

    let mut child = cmd.spawn().map_err(|e| format!("无法启动后端：{e}"))?;
    if let Some(stdout) = child.stdout.take() {
        spawn_pipe_logger(app.clone(), stdout);
    }
    if let Some(stderr) = child.stderr.take() {
        spawn_pipe_logger(app.clone(), stderr);
    }
    *state.backend.lock().unwrap_or_else(|e| e.into_inner()) = Some(child);

    let deadline = Instant::now() + READY_TIMEOUT;
    while Instant::now() < deadline {
        {
            let mut guard = state.backend.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(child) = guard.as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    return Err(format!("后端启动即退出（code={:?}）", status.code()));
                }
            }
        }
        if http_ready(port) {
            let url = format!("http://127.0.0.1:{port}/");
            write_log(&state, &format!("backend ready: {url}"));
            return Ok(url);
        }
        thread::sleep(Duration::from_millis(400));
    }
    stop_backend(&state);
    Err(format!(
        "后端在 {} 秒内未就绪，请打开日志目录查看 desktop.log / desktop-backend.log",
        READY_TIMEOUT.as_secs()
    ))
}

fn navigate(app: &AppHandle, url: &str) {
    if let Some(window) = app.get_webview_window("main") {
        match Url::parse(url) {
            Ok(parsed) => match window.navigate(parsed) {
                Ok(()) => {
                    let state = app.state::<DesktopState>();
                    write_log(&state, &format!("navigate: {url}"));
                }
                Err(err) => {
                    let state = app.state::<DesktopState>();
                    write_log(&state, &format!("navigate failed: {err}"));
                }
            },
            Err(err) => {
                let state = app.state::<DesktopState>();
                write_log(&state, &format!("invalid app url {url}: {err}"));
            }
        }
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn navigate_loading(app: &AppHandle) {
    let state = app.state::<DesktopState>();
    let url = state
        .loading_url
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if let (Some(window), Some(url)) = (app.get_webview_window("main"), url) {
        let _ = window.navigate(url);
    }
}

fn launch(app: AppHandle) {
    {
        let state = app.state::<DesktopState>();
        if state.starting.swap(true, Ordering::SeqCst) {
            return;
        }
        {
            let mut status = state.status.lock().unwrap_or_else(|e| e.into_inner());
            *status = BackendStatus::default();
        }
    }
    navigate_loading(&app);
    thread::spawn(move || {
        let result = start_backend(&app);
        let state = app.state::<DesktopState>();
        match result {
            Ok(url) => {
                {
                    let mut status = state.status.lock().unwrap_or_else(|e| e.into_inner());
                    status.ready = true;
                    status.url = url.clone();
                }
                state.starting.store(false, Ordering::SeqCst);
                navigate(&app, &url);
                let generation = state.generation.load(Ordering::SeqCst);
                spawn_exit_monitor(app.clone(), generation);
            }
            Err(error) => {
                {
                    let mut status = state.status.lock().unwrap_or_else(|e| e.into_inner());
                    status.error = error.clone();
                }
                state.starting.store(false, Ordering::SeqCst);
                write_log(&state, &format!("backend failed: {error}"));
                navigate_loading(&app);
            }
        }
    });
}

fn spawn_exit_monitor(app: AppHandle, generation: u64) {
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(2));
        let state = app.state::<DesktopState>();
        if state.generation.load(Ordering::SeqCst) != generation {
            return;
        }
        let exited = {
            let mut guard = state.backend.lock().unwrap_or_else(|e| e.into_inner());
            match guard.as_mut() {
                Some(child) => child.try_wait().ok().flatten(),
                None => None,
            }
        };
        if let Some(status) = exited {
            write_log(
                &state,
                &format!("backend exited unexpectedly: code={:?}", status.code()),
            );
            {
                let mut current = state.status.lock().unwrap_or_else(|e| e.into_inner());
                current.ready = false;
                current.error = format!("后端进程意外退出（code={:?}）", status.code());
            }
            let _ = state
                .backend
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .take();
            navigate_loading(&app);
            return;
        }
    });
}

fn is_internal(url: &Url, backend_port: u16) -> bool {
    match url.scheme() {
        "tauri" | "asset" => true,
        "http" | "https" => {
            let host = url.host_str().unwrap_or("");
            if host == "tauri.localhost" {
                return true;
            }
            if host != "127.0.0.1" && host != "localhost" {
                return false;
            }
            match url.port() {
                Some(port) => port == backend_port || (backend_port == 0 && port >= 1024),
                None => backend_port == 0,
            }
        }
        _ => false,
    }
}

fn open_external(url: &Url) {
    if matches!(url.scheme(), "http" | "https") {
        let _ = open::that_detached(url.as_str());
    }
}

fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn build_window(app: &AppHandle) -> tauri::Result<WebviewWindow> {
    let nav_app = app.clone();
    let new_app = app.clone();
    WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
        .title(APP_TITLE)
        .inner_size(1280.0, 860.0)
        .min_inner_size(1000.0, 640.0)
        .visible(true)
        // 必须关闭 Tauri 自带的文件拖放处理器，否则 Windows WebView2 会把
        // HTML5 drag/drop 事件全部拦截，聚合路由里的模型/成员拖拽排序会失效。
        .disable_drag_drop_handler()
        .initialization_script(desktop_bridge_script())
        .on_navigation(move |url| {
            let port = nav_app.state::<DesktopState>().port.load(Ordering::SeqCst);
            if is_internal(&url, port) {
                true
            } else {
                open_external(&url);
                false
            }
        })
        .on_new_window(move |url, features| {
            let port = new_app.state::<DesktopState>().port.load(Ordering::SeqCst);
            if is_internal(&url, port) {
                return NewWindowResponse::Deny;
            }
            if url.scheme() == "about" {
                // 前端会先 window.open("about:blank") 占位，随后把 location 指到
                // 授权页；占位窗真正导航时改开系统浏览器并收回占位窗。
                let label = format!("auth-{}", AUTH_SEQ.fetch_add(1, Ordering::SeqCst));
                let child_app = new_app.clone();
                let child_label = label.clone();
                let built = WebviewWindowBuilder::new(
                    &new_app,
                    &label,
                    WebviewUrl::External("about:blank".parse().unwrap()),
                )
                .window_features(features)
                .visible(false)
                .on_navigation(move |target| {
                    if target.scheme() == "about"
                        || is_internal(
                            &target,
                            child_app
                                .state::<DesktopState>()
                                .port
                                .load(Ordering::SeqCst),
                        )
                    {
                        true
                    } else {
                        open_external(&target);
                        if let Some(window) = child_app.get_webview_window(&child_label) {
                            let _ = window.close();
                        }
                        false
                    }
                })
                .build();
                return match built {
                    Ok(window) => NewWindowResponse::Create { window },
                    Err(_) => NewWindowResponse::Deny,
                };
            }
            open_external(&url);
            NewWindowResponse::Deny
        })
        .build()
}

fn register_menu_events(app: &AppHandle) {
    app.on_menu_event(|app, event| match event.id().as_ref() {
        "show_main" => show_main_window(app),
        "open_app" => {
            let state = app.state::<DesktopState>();
            let url = state
                .status
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .url
                .clone();
            if !url.is_empty() {
                if let Ok(parsed) = Url::parse(&url) {
                    open_external(&parsed);
                }
            }
        }
        "open_data" => {
            let state = app.state::<DesktopState>();
            let _ = open::that(&state.data_dir);
        }
        "open_logs" => {
            let state = app.state::<DesktopState>();
            let _ = open::that(&state.log_dir);
        }
        "restart" => launch(app.clone()),
        "quit" => app.exit(0),
        _ => {}
    });
}

#[cfg(target_os = "macos")]
fn build_menu(app: &AppHandle) -> tauri::Result<()> {
    let open_data = MenuItemBuilder::with_id("open_data", "打开数据目录").build(app)?;
    let open_logs = MenuItemBuilder::with_id("open_logs", "打开日志目录").build(app)?;
    let open_app = MenuItemBuilder::with_id("open_app", "在浏览器中打开本地页面").build(app)?;
    let restart = MenuItemBuilder::with_id("restart", "重启本地服务").build(app)?;
    let quit = MenuItemBuilder::with_id("quit", "退出").build(app)?;
    let app_menu = SubmenuBuilder::new(app, "应用")
        .item(&open_app)
        .item(&open_data)
        .item(&open_logs)
        .separator()
        .item(&restart)
        .separator()
        .item(&quit)
        .build()?;

    let undo = PredefinedMenuItem::undo(app, Some("撤销"))?;
    let redo = PredefinedMenuItem::redo(app, Some("重做"))?;
    let cut = PredefinedMenuItem::cut(app, Some("剪切"))?;
    let copy = PredefinedMenuItem::copy(app, Some("复制"))?;
    let paste = PredefinedMenuItem::paste(app, Some("粘贴"))?;
    let select_all = PredefinedMenuItem::select_all(app, Some("全选"))?;
    let edit_menu = SubmenuBuilder::new(app, "编辑")
        .item(&undo)
        .item(&redo)
        .separator()
        .item(&cut)
        .item(&copy)
        .item(&paste)
        .item(&select_all)
        .build()?;

    let menu = MenuBuilder::new(app)
        .item(&app_menu)
        .item(&edit_menu)
        .build()?;
    app.set_menu(menu)?;
    Ok(())
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let show = MenuItemBuilder::with_id("show_main", "显示主界面").build(app)?;
    let open_app = MenuItemBuilder::with_id("open_app", "在浏览器中打开本地页面").build(app)?;
    let open_data = MenuItemBuilder::with_id("open_data", "打开数据目录").build(app)?;
    let open_logs = MenuItemBuilder::with_id("open_logs", "打开日志目录").build(app)?;
    let restart = MenuItemBuilder::with_id("restart", "重启本地服务").build(app)?;
    let quit = MenuItemBuilder::with_id("quit", "退出").build(app)?;
    let menu = MenuBuilder::new(app)
        .item(&show)
        .separator()
        .item(&open_app)
        .item(&open_data)
        .item(&open_logs)
        .separator()
        .item(&restart)
        .separator()
        .item(&quit)
        .build()?;

    let mut builder = TrayIconBuilder::with_id("main-tray")
        .menu(&menu)
        .tooltip(APP_TITLE)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main_window(app);
        }))
        .invoke_handler(tauri::generate_handler![
            backend_status,
            restart_backend,
            open_log_dir,
            open_data_dir,
            desktop_install_update
        ])
        .setup(|app| {
            // AWC_DATA_DIR：便携/测试用覆盖；默认仍是各平台用户数据目录
            let data_dir = env::var_os("AWC_DATA_DIR")
                .map(PathBuf::from)
                .or_else(|| app.path().app_data_dir().ok())
                .unwrap_or_else(|| PathBuf::from("."));
            let log_dir = data_dir.join("logs");
            let _ = fs::create_dir_all(&log_dir);
            let (backend_path, bundled) = runtime_paths(app.handle());
            let node = bundled
                .map(|path| path.to_string_lossy().into_owned())
                .or_else(system_node)
                .unwrap_or_default();
            let log = open_log(&log_dir);
            app.manage(DesktopState {
                data_dir,
                log_dir,
                log: Mutex::new(log),
                backend: Mutex::new(None),
                status: Mutex::new(BackendStatus::default()),
                loading_url: Mutex::new(None),
                backend_path,
                node,
                port: AtomicU16::new(0),
                generation: AtomicU64::new(0),
                starting: AtomicBool::new(false),
            });
            {
                let state = app.state::<DesktopState>();
                write_log(
                    &state,
                    &format!(
                        "desktop start v{} ({}/{})",
                        env!("CARGO_PKG_VERSION"),
                        std::env::consts::OS,
                        std::env::consts::ARCH
                    ),
                );
            }

            let window = build_window(app.handle())?;
            let loading_url = window
                .url()
                .unwrap_or_else(|_| Url::parse("tauri://localhost/index.html").unwrap());
            *app.state::<DesktopState>()
                .loading_url
                .lock()
                .unwrap_or_else(|e| e.into_inner()) = Some(loading_url);
            register_menu_events(app.handle());
            #[cfg(target_os = "macos")]
            {
                if let Err(err) = build_menu(app.handle()) {
                    let state = app.state::<DesktopState>();
                    write_log(&state, &format!("menu failed: {err}"));
                }
            }
            if let Err(err) = build_tray(app.handle()) {
                let state = app.state::<DesktopState>();
                write_log(&state, &format!("tray failed: {err}"));
            }

            let close_app = app.handle().clone();
            window.on_window_event(move |event| {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    // 托盘可用时，关闭按钮 = 隐藏到托盘，本地后端与反代继续服务；
                    // 没有托盘（极简 Linux 桌面等）时回退到直接退出，避免窗口消失后找不回。
                    if close_app.tray_by_id("main-tray").is_some() {
                        api.prevent_close();
                        if let Some(window) = close_app.get_webview_window("main") {
                            let _ = window.hide();
                        }
                        let state = close_app.state::<DesktopState>();
                        write_log(&state, "window hidden to tray");
                    } else {
                        let state = close_app.state::<DesktopState>();
                        stop_backend(&state);
                        close_app.exit(0);
                    }
                }
            });

            launch(app.handle().clone());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build Tauri application")
        .run(|app, event| match event {
            RunEvent::Exit => {
                let state = app.state::<DesktopState>();
                stop_backend(&state);
            }
            #[cfg(target_os = "macos")]
            RunEvent::Reopen { .. } => show_main_window(app),
            _ => {}
        });
}
