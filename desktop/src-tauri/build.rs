fn main() {
    // 显式生成应用命令的 ACL 权限（allow-<命令名>），供能力文件按需放行。
    // 远端页面（本地后端 127.0.0.1）只能通过 remote 能力调用安装命令。
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(
            tauri_build::AppManifest::new().commands(&[
                "backend_status",
                "restart_backend",
                "open_log_dir",
                "open_data_dir",
                "desktop_install_update",
            ]),
        ),
    )
    .expect("failed to run tauri-build");
}
