import { invoke } from "@tauri-apps/api/core";

/** Rust 侧 DesktopState 的状态投影（见 src-tauri/src/main.rs）。 */
export interface BackendStatus {
  ready: boolean;
  error: string;
  url: string;
  data_dir: string;
}

export function backendStatus(): Promise<BackendStatus> {
  return invoke<BackendStatus>("backend_status");
}

export function restartBackend(): Promise<void> {
  return invoke<void>("restart_backend");
}

export function openLogDir(): Promise<void> {
  return invoke<void>("open_log_dir");
}