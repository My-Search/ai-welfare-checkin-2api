<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";

import { ApiError, downloadBlob, http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useUiStore } from "@/stores/ui";
import { fmtDateTime } from "@/utils/format";

const BACKUP_ENC_FORMAT = "wc-checkin-encrypted-backup";

interface SyncState {
  url?: string;
  username?: string;
  directory?: string;
  filename?: string;
  interval_minutes?: number;
  ca_bundle?: string;
  auth_type?: string;
  enabled?: boolean;
  allow_insecure_tls?: boolean;
  allow_plain_http?: boolean;
  has_password?: boolean;
  has_passphrase?: boolean;
  configured?: boolean;
  records?: number;
  last_ok_at?: number;
  last_run_at?: number;
  last_error?: string;
  has_snapshot?: boolean;
}

interface ImportResult {
  imported?: number;
  groups_created?: number;
  settings_applied?: boolean;
  skipped?: Array<{ name?: string; provider?: string; reason?: string }>;
  errors?: Array<{ name?: string; error?: string }>;
}

interface OrphanPreview {
  count: number;
  platforms: Array<{ platform: string; count: number; names: string[] }>;
}

const ui = useUiStore();

/* ================= WebDAV 同步 ================= */
const sync = reactive({
  url: "",
  username: "",
  password: "",
  directory: "",
  filename: "",
  auth_type: "basic",
  interval_minutes: 5 as number | string,
  ca_bundle: "",
  enabled: false,
  allow_insecure_tls: false,
  allow_plain_http: false,
  passphrase: "",
});

const syncState = ref<SyncState | null>(null);
const syncNotice = ref<{ text: string; error: boolean } | null>(null);
const syncBusy = reactive({ save: false, test: false, run: false, undo: false });

const pwdPlaceholder = computed(() =>
  syncState.value?.has_password ? "密码已设置（留空 = 保持不变）" : "密码（留空 = 不使用认证）",
);
const passPlaceholder = computed(() =>
  syncState.value?.has_passphrase ? "同步口令已设置（留空 = 保持不变）" : "同步口令（至少 8 位，两台机器必须相同）",
);

function applySync(res: SyncState): void {
  syncState.value = res;
  sync.url = res.url || "";
  sync.username = res.username || "";
  sync.directory = res.directory || "";
  sync.filename = res.filename || "wc-checkin-sync.json";
  sync.interval_minutes = res.interval_minutes || 5;
  sync.ca_bundle = res.ca_bundle || "";
  sync.auth_type = res.auth_type || "basic";
  sync.enabled = !!res.enabled;
  sync.allow_insecure_tls = !!res.allow_insecure_tls;
  sync.allow_plain_http = !!res.allow_plain_http;
  sync.password = "";
  sync.passphrase = "";
}

// 操作结果摘要（如「✓ 同步完成：新增…」）短暂保留，避免被紧随其后的状态刷新冲掉
let syncSummary = "";
let syncSummaryAt = 0;

function showSyncSummary(text: string): void {
  syncSummary = text;
  syncSummaryAt = Date.now();
  renderSyncStatus(syncState.value || {}, text);
}

function freshSummary(): string {
  return syncSummary && Date.now() - syncSummaryAt < 60_000 ? syncSummary : "";
}

function renderSyncStatus(res: SyncState, extra: string): void {
  if (!extra && res.configured === undefined) { syncNotice.value = null; return; }
  const lines: string[] = [];
  if (extra) lines.push(extra);
  if (!res.configured) {
    lines.push("尚未配置：填写地址、账号与同步口令后点「保存」。");
  } else {
    const parts: string[] = [];
    parts.push(res.enabled ? "自动同步已启用" : "自动同步已关闭");
    parts.push(`间隔 ${res.interval_minutes} 分钟`);
    if (res.records) parts.push(`已跟踪 ${res.records} 条记录`);
    if (res.last_ok_at) parts.push(`上次成功 ${fmtDateTime(res.last_ok_at)}`);
    else if (res.last_run_at) parts.push(`上次运行 ${fmtDateTime(res.last_run_at)}`);
    lines.push(parts.join(" · "));
    if (res.last_error) lines.push(`⚠️ 上次错误：${res.last_error}`);
    if (res.configured && !res.has_passphrase) lines.push("⚠️ 尚未设置同步口令——没有它无法加密同步文件。");
  }
  const isError = !!res.last_error || extra.startsWith("⚠️");
  syncNotice.value = { text: lines.join("\n"), error: isError };
}

function syncPayload(): Record<string, unknown> {
  const body: Record<string, unknown> = {
    url: sync.url.trim(),
    username: sync.username.trim(),
    directory: sync.directory.trim(),
    filename: sync.filename.trim(),
    auth_type: sync.auth_type || "basic",
    interval_minutes: parseInt(String(sync.interval_minutes), 10) || 5,
    ca_bundle: sync.ca_bundle.trim(),
    enabled: sync.enabled,
    allow_plain_http: sync.allow_plain_http,
    allow_insecure_tls: sync.allow_insecure_tls,
  };
  if (sync.password.trim()) body.password = sync.password.trim();
  if (sync.passphrase.trim()) body.passphrase = sync.passphrase.trim();
  return body;
}

async function loadSync(): Promise<void> {
  try {
    applySync(await http.get<SyncState>("/api/sync/settings"));
    syncSummary = "";
    syncSummaryAt = 0;
    renderSyncStatus(syncState.value || {}, "");
  } catch { /* 静默 */ }
}

/** 仅刷新状态（不动表单输入，也不覆盖操作摘要）。 */
async function refreshSyncState(): Promise<void> {
  try {
    syncState.value = await http.get<SyncState>("/api/sync/status");
  } catch { /* 静默 */ }
}

async function pollSync(): Promise<void> {
  if (syncBusy.save || syncBusy.test || syncBusy.run || syncBusy.undo) return;
  try {
    const res = await http.get<SyncState>("/api/sync/status");
    syncState.value = res;
    // 摘要有效期内保留摘要，其余情况按最新状态重绘（后台自动同步结果无需刷新页面即可看到）
    renderSyncStatus(res, freshSummary());
  } catch { /* 静默 */ }
}

let syncPollTimer: number | undefined;

async function saveSync(): Promise<void> {
  syncBusy.save = true;
  try {
    applySync(await http.post<SyncState>("/api/sync/settings", syncPayload()));
    syncSummary = "";
    renderSyncStatus(syncState.value || {}, "");
    ui.toast("同步设置已保存", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    syncBusy.save = false;
  }
}

async function testSync(): Promise<void> {
  syncBusy.test = true;
  try {
    const res = await http.post<{ tls?: boolean; file_exists?: boolean; passphrase_ok?: boolean; warning?: string }>("/api/sync/test", syncPayload());
    const bits = [`✓ 连接成功（${res.tls ? "TLS 加密链路" : "明文链路"}）`];
    bits.push(res.file_exists ? "远端已有同步文件" : "远端尚无同步文件（首次同步将创建）");
    if (res.passphrase_ok === false) bits.push("⚠️ " + (res.warning || "同步口令与远端文件不匹配"));
    showSyncSummary(bits.join(" · "));
    ui.toast("WebDAV 连接正常", "ok");
  } catch (e) {
    syncSummary = "";
    renderSyncStatus(syncState.value || {}, "⚠️ " + (e as Error).message);
    ui.toast((e as Error).message, "err");
  } finally {
    syncBusy.test = false;
  }
}

async function runSync(): Promise<void> {
  syncBusy.run = true;
  try {
    const res = await http.post<{
      stats?: Record<string, number>;
      applied?: Record<string, number>;
      deleted?: number;
      records?: number;
    }>("/api/sync/run", {});
    const s = res.stats || {};
    const a = res.applied || {};
    const parts: string[] = [];
    if (a.accounts_created) parts.push(`新增 ${a.accounts_created} 个账号`);
    if (a.accounts_updated) parts.push(`更新 ${a.accounts_updated} 个账号`);
    if (a.accounts_deleted) parts.push(`删除 ${a.accounts_deleted} 个账号`);
    if (a.groups_created) parts.push(`新增 ${a.groups_created} 个分组`);
    if (a.providers_created) parts.push(`新增 ${a.providers_created} 个提供商`);
    if (s.restored_local) parts.push(`从远端恢复 ${s.restored_local} 条`);
    if (s.healed_remote) parts.push(`修复远端 ${s.healed_remote} 条`);
    if (s.deleted_remote || s.deleted_local) parts.push(`传播删除 ${res.deleted ?? (s.deleted_remote + s.deleted_local)} 条`);
    const msg = parts.length ? parts.join("，") : "两边数据已一致，无需改动";
    ui.toast("同步完成", "ok");
    // 先刷新状态（不覆盖摘要），再把本轮同步明细展示出来
    await refreshSyncState();
    showSyncSummary(`✓ 同步完成：${msg}（共 ${res.records} 条记录）`);
  } catch (e) {
    syncSummary = "";
    renderSyncStatus(syncState.value || {}, "⚠️ " + (e as Error).message);
    ui.toast((e as Error).message, "err");
  } finally {
    syncBusy.run = false;
  }
}

async function restoreSnapshot(): Promise<void> {
  const ok = await ui.confirm({
    message: "撤销上一轮含删除的同步？\n\n本地与远端将回滚到删除前的快照，之后新增的内容不受影响。",
    confirmText: "撤销",
  });
  if (!ok) return;
  syncBusy.undo = true;
  try {
    const res = await http.post<{ keys?: unknown[]; applied?: { accounts_created?: number } }>("/api/sync/restore-snapshot", { confirm: true });
    const n = (res.keys || []).length || res.applied?.accounts_created || 0;
    ui.toast("已撤销上一轮删除", "ok");
    await refreshSyncState();
    showSyncSummary(`✓ 已回滚到删除前快照（本轮涉及 ${n} 条删除）`);
  } catch (e) {
    syncSummary = "";
    renderSyncStatus(syncState.value || {}, "⚠️ " + (e as Error).message);
    ui.toast((e as Error).message, "err");
  } finally {
    syncBusy.undo = false;
  }
}

async function resetSync(): Promise<void> {
  const ok = await ui.confirm({
    message: "清除本机的 WebDAV 同步配置与同步水位？\n\n远端文件不会被删除（另一台机器可能还在使用）。",
    danger: true,
    confirmText: "清除",
  });
  if (!ok) return;
  try {
    await http.post("/api/sync/reset", { confirm: true });
    ui.toast("已清除同步配置", "ok");
    await loadSync();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ================= 导入 / 导出 ================= */
const transportOk = ref(true);
const replaceImport = ref(false);
const fileInput = ref<HTMLInputElement | null>(null);
const selectedFiles = ref<File[]>([]);
const fileTexts = ref<string[]>([]);

const pendingReplaceMask = computed(() =>
  replaceImport.value ? "（勾选覆盖导入，将先清空本人账号与分组）" : "",
);

type BackupResult =
  | { kind: "info" | "error"; text: string }
  | { kind: "import"; res: ImportResult }
  | { kind: "orphans"; removed: number; platforms: Array<{ platform: string; count: number; names: string[] }> };
const backupResult = ref<BackupResult | null>(null);
const importRes = computed<ImportResult | null>(() =>
  backupResult.value?.kind === "import" ? backupResult.value.res : null);
const cleaning = ref(false);

/* 导出弹窗 */
const exportOpen = ref(false);
const exportError = ref("");
const exportBusy = ref(false);
const exportForm = reactive({ loginPwd: "", useLogin: true, pwd: "", pwd2: "" });

function openExport(): void {
  exportError.value = "";
  exportForm.loginPwd = "";
  exportForm.pwd = "";
  exportForm.pwd2 = "";
  exportForm.useLogin = true;
  exportOpen.value = true;
}

async function confirmExport(): Promise<void> {
  exportError.value = "";
  const f = exportForm;
  if (!f.loginPwd) { exportError.value = "请输入登录密码"; return; }
  if (!f.useLogin) {
    if (f.pwd.length < 6) { exportError.value = "加密口令至少 6 位"; return; }
    if (f.pwd !== f.pwd2) { exportError.value = "两次输入的口令不一致"; return; }
  }
  exportBusy.value = true;
  try {
    const body: Record<string, unknown> = { login_password: f.loginPwd, use_login_password: f.useLogin };
    if (!f.useLogin) body.password = f.pwd;
    const resp = await http.raw("/api/backup/export", { method: "POST", body });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({})) as { detail?: string };
      throw new ApiError(data.detail || `导出失败(${resp.status})`, resp.status);
    }
    const blob = await resp.blob();
    const cd = resp.headers.get("Content-Disposition") || "";
    const m = /filename="?([^"]+)"?/.exec(cd);
    downloadBlob(blob, m ? m[1] : `checkin-backup-${Date.now()}.wcenc.json`);
    exportOpen.value = false;
    ui.toast(f.useLogin
      ? "已导出加密备份（口令＝登录密码，重置登录密码后该备份将无法导入）"
      : "已导出加密备份（请牢记自定义口令）", "ok");
  } catch (e) {
    exportError.value = (e as Error).message;
  } finally {
    exportBusy.value = false;
  }
}

/* 导入弹窗 */
const importOpen = ref(false);
const importError = ref("");
const importBusy = ref(false);
const importEncrypted = ref(false);
const importForm = reactive({ loginPwd: "", useLogin: true, pwd: "" });

const importHint = computed(() => importEncrypted.value
  ? "所选备份是加密文件，请输入导出时设置的口令。"
  : "所选文件为明文备份，无需解密口令，仅需确认登录密码。");

function resetPicked(): void {
  if (fileInput.value) fileInput.value.value = "";
  selectedFiles.value = [];
  fileTexts.value = [];
  importForm.pwd = "";
  importEncrypted.value = false;
}

function pickFile(): void {
  fileInput.value?.click();
}

async function onFiles(ev: Event): Promise<void> {
  const input = ev.target as HTMLInputElement;
  const files = Array.from(input.files || []);
  if (!files.length) { resetPicked(); return; }
  const names = files.map((f) => f.name).join("、");
  if (replaceImport.value) {
    const ok = await ui.confirm({
      message: `⚠️ 覆盖导入将先清空你名下的全部账号与分组，然后导入：\n${names}\n\n确定继续？`,
      danger: true,
      confirmText: "继续",
    });
    if (!ok) { resetPicked(); return; }
  } else {
    const ok = await ui.confirm({ message: `确定导入以下文件？\n${names}`, confirmText: "继续" });
    if (!ok) { resetPicked(); return; }
  }
  try {
    fileTexts.value = await Promise.all(files.map((f) => f.text()));
  } catch (e) {
    ui.toast("读取文件失败：" + (e as Error).message, "err");
    resetPicked();
    return;
  }
  selectedFiles.value = files;
  importEncrypted.value = fileTexts.value.some((t) => {
    try { const o = JSON.parse(t) as { format?: string } | null; return o?.format === BACKUP_ENC_FORMAT; } catch { return false; }
  });
  importError.value = "";
  importForm.loginPwd = "";
  importForm.useLogin = true;
  importForm.pwd = "";
  importOpen.value = true;
}

function closeImport(): void {
  importOpen.value = false;
  resetPicked();
}

function showImportResult(res: ImportResult): void {
  backupResult.value = { kind: "import", res };
  if (res.imported) ui.toast(`导入完成：${res.imported} 个账号`, "ok");
  else ui.toast("未导入任何账号", "err");
}

async function confirmImport(): Promise<void> {
  importError.value = "";
  if (!importForm.loginPwd) { importError.value = "请输入登录密码"; return; }
  const useLogin = importEncrypted.value ? importForm.useLogin : true;
  if (importEncrypted.value && !useLogin && !importForm.pwd) {
    importError.value = "请输入解密口令";
    return;
  }
  importBusy.value = true;
  try {
    const files = selectedFiles.value.map((f, i) => ({ name: f.name, content: fileTexts.value[i] }));
    const res = await http.post<ImportResult>("/api/backup/import", {
      files,
      mode: replaceImport.value ? "replace" : "merge",
      confirm: replaceImport.value,
      login_password: importForm.loginPwd,
      use_login_password: useLogin,
      password: useLogin ? "" : importForm.pwd,
    });
    closeImport();
    showImportResult(res);
  } catch (e) {
    const msg = (e as Error).message || "导入失败";
    const inModal = importEncrypted.value
      ? /口令|解密|密码|明文|HTTPS/.test(msg)
      : /密码|明文|HTTPS/.test(msg);
    if (inModal) {
      importError.value = msg;
    } else {
      backupResult.value = { kind: "error", text: msg };
      closeImport();
    }
  } finally {
    importBusy.value = false;
  }
}

async function cleanOrphans(): Promise<void> {
  let preview: OrphanPreview;
  try {
    preview = await http.get<OrphanPreview>("/api/backup/orphans");
  } catch (e) {
    backupResult.value = { kind: "error", text: (e as Error).message };
    return;
  }
  if (!preview.count) {
    backupResult.value = { kind: "info", text: "没有孤儿账号，无需清理。" };
    ui.toast("没有孤儿账号", "ok");
    return;
  }
  const detail = preview.platforms.map((p) => `· ${p.platform}：${p.count} 个`).join("\n");
  const names = preview.platforms.flatMap((p) => p.names).slice(0, 10).join("、");
  const ok = await ui.confirm({
    message: `⚠️ 将删除 ${preview.count} 个孤儿账号（所属平台已不受支持，不在账号管理树里）：\n\n${detail}\n${names}${preview.count > 10 ? " 等" : ""}\n\n这些账号的凭证与签到记录会一并删除，操作不可恢复。确定继续？`,
    danger: true,
    confirmText: "清理",
  });
  if (!ok) return;
  cleaning.value = true;
  try {
    const res = await http.post<{ removed: number; platforms: OrphanPreview["platforms"] }>("/api/backup/orphans/cleanup", { confirm: true });
    if (!res.removed) backupResult.value = { kind: "info", text: "没有孤儿账号，无需清理。" };
    else backupResult.value = { kind: "orphans", removed: res.removed, platforms: res.platforms || [] };
    ui.toast(`已清理 ${res.removed} 个孤儿账号`, "ok");
  } catch (e) {
    backupResult.value = { kind: "error", text: (e as Error).message };
  } finally {
    cleaning.value = false;
  }
}

onMounted(async () => {
  try {
    const res = await http.get<{ backup_transport_ok?: boolean }>("/api/settings");
    transportOk.value = res.backup_transport_ok !== false;
  } catch { /* 保持默认可点 */ }
  await loadSync();
  syncPollTimer = window.setInterval(() => { void pollSync(); }, 20_000);
});

onUnmounted(() => {
  if (syncPollTimer !== undefined) window.clearInterval(syncPollTimer);
});

defineExpose({ load: loadSync });
</script>

<template>
  <div class="card settings-card">
    <h3><AppIcon name="refresh" /> WebDAV 数据同步</h3>
    <p class="settings-desc">
      在两套部署（如本地 + 远程服务器）之间<strong>双向同步账号、分组与自定义提供商</strong>：一处新增或删除，另一处也会同步过去。后台默认每 <strong>5 分钟</strong>自动检查一次，也可随时点「立即同步」。
    </p>
    <details class="settings-help">
      <summary>安全与校验说明</summary>
      <div class="settings-help-body">
        <p><strong>安全</strong>：WebDAV 地址强制 <code>https</code>（仅本机回环可用 http）、不跟随重定向（防止凭证被 302 带到明文地址）、校验 TLS 证书；同步文件在<strong>上传前用「同步口令」做 AES-256-GCM 端到端加密</strong>，WebDAV 服务端与链路上的中间人只能看到密文。WebDAV 密码与同步口令在本地库里也是加密存储的。</p>
        <p><strong>两台机器必须使用同一个同步口令</strong>，否则解密失败、同步中止（不会覆盖任何数据）。</p>
      </div>
    </details>

    <div class="settings-form">
      <label class="settings-check">
        <input v-model="sync.enabled" type="checkbox">
        <span class="settings-check-text">
          <span>启用自动同步</span>
          <span class="settings-check-hint">关闭后后台不再自动同步，「立即同步」仍可手动执行</span>
        </span>
      </label>

      <div class="settings-field is-wide">
        <label for="sync-url">WebDAV 地址（含目录）</label>
        <input id="sync-url" v-model="sync.url" class="input" autocomplete="off" placeholder="https://dav.example.com/remote.php/dav/files/me/">
      </div>

      <div class="settings-grid">
        <div class="settings-field">
          <label for="sync-username">用户名</label>
          <input id="sync-username" v-model="sync.username" class="input" autocomplete="off" placeholder="WebDAV 用户名">
        </div>
        <div class="settings-field">
          <label for="sync-password">密码</label>
          <input id="sync-password" v-model="sync.password" class="input" type="password" autocomplete="new-password" :placeholder="pwdPlaceholder">
        </div>
        <div class="settings-field">
          <label for="sync-directory">子目录（可选）</label>
          <input id="sync-directory" v-model="sync.directory" class="input" autocomplete="off" placeholder="如 ai-checkin">
        </div>
      </div>

      <div class="settings-grid">
        <div class="settings-field">
          <label for="sync-filename">同步文件名</label>
          <input id="sync-filename" v-model="sync.filename" class="input" autocomplete="off" placeholder="wc-checkin-sync.json">
        </div>
        <div class="settings-field">
          <label for="sync-auth-type">认证方式</label>
          <select id="sync-auth-type" v-model="sync.auth_type" class="input">
            <option value="basic">Basic 认证</option>
            <option value="digest">Digest 认证</option>
          </select>
        </div>
        <div class="settings-field">
          <label for="sync-interval">同步间隔（分钟）</label>
          <input id="sync-interval" v-model="sync.interval_minutes" class="input" type="number" min="1" max="1440" step="1">
        </div>
      </div>

      <div class="settings-field is-medium">
        <label for="sync-passphrase">同步口令（两台机器必须相同，至少 8 位）</label>
        <input id="sync-passphrase" v-model="sync.passphrase" class="input" type="password" autocomplete="new-password" :placeholder="passPlaceholder">
        <p class="settings-hint">这是同步文件的<strong>端到端加密密钥</strong>，不会上传到 WebDAV。丢失或与另一台不一致时，同步会报「口令不匹配」并中止——不会破坏任何一边的数据。</p>
      </div>
    </div>

    <details class="settings-help">
      <summary>高级选项（自签证书 / 明文 http）</summary>
      <div class="settings-help-body">
        <div class="settings-form" style="margin-top:0">
          <div class="settings-field is-medium">
            <label for="sync-ca-bundle">CA 证书路径（自签证书时填服务器证书 / CA 文件，推荐）</label>
            <input id="sync-ca-bundle" v-model="sync.ca_bundle" class="input" autocomplete="off" placeholder="例如 /app/data/my-ca.pem（留空 = 用系统根证书）">
          </div>
          <label class="settings-check">
            <input v-model="sync.allow_insecure_tls" type="checkbox">
            <span class="settings-check-text">
              <span>跳过 TLS 证书校验</span>
              <span class="settings-check-hint">不推荐：可被中间人冒充 WebDAV 服务器</span>
            </span>
          </label>
          <label class="settings-check">
            <input v-model="sync.allow_plain_http" type="checkbox">
            <span class="settings-check-text">
              <span>允许远程明文 http</span>
              <span class="settings-check-hint">不推荐：WebDAV 口令会以明文过网</span>
            </span>
          </label>
        </div>
      </div>
    </details>

    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="syncBusy.save" @click="saveSync">
        <AppIcon name="check-circle" /> {{ syncBusy.save ? "保存中…" : "保存" }}
      </button>
      <button class="btn btn-ghost" type="button" :disabled="syncBusy.test" @click="testSync"><AppIcon name="server" /> {{ syncBusy.test ? "测试中…" : "测试连接" }}</button>
      <button class="btn btn-ghost" type="button" :disabled="syncBusy.run" @click="runSync"><AppIcon name="refresh" /> {{ syncBusy.run ? "同步中…" : "立即同步" }}</button>
      <button v-if="syncState?.has_snapshot" class="btn btn-ghost" type="button" :disabled="syncBusy.undo" @click="restoreSnapshot"><AppIcon name="history" /> 撤销上次删除</button>
      <button class="btn btn-danger-ghost push-right" type="button" @click="resetSync"><AppIcon name="trash" /> 清除同步配置</button>
    </div>
    <div v-if="syncNotice" :class="syncNotice.error ? 'notice notice-error' : 'settings-note'" style="white-space:pre-line">{{ syncNotice.text }}</div>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="database" /> 数据导入 / 导出</h3>
    <p class="settings-desc">
      导出<strong>加密 JSON 备份</strong>，或导入本系统加密备份、明文 <strong>9router</strong> 备份与 auto-checkin-master 凭证；<strong>仅包含当前登录用户自己的数据</strong>。
    </p>
    <details class="settings-help">
      <summary>格式与安全说明</summary>
      <div class="settings-help-body">
        <p>导出格式兼容 9router 备份的 <code>providerConnections</code>，整体经 AES-256-GCM 加密，需口令才能导入；导入还支持 auto-checkin-master 的 <code>auths/*.json</code> 凭证。</p>
        <p>备份含账号凭证，导出时请设置一个<strong>只有你知道的口令</strong>并妥善保管——口令丢失后备份无法恢复。导入 / 导出会<strong>再次核对登录密码</strong>，且只允许经 <strong>HTTPS</strong> 或本机直连进行。</p>
      </div>
    </details>
    <div v-if="!transportOk" class="notice notice-error" style="margin-top:12px">
      <AppIcon name="x-circle" cls="notice-icon" />
      <span>
        当前是<strong>明文 HTTP</strong>链路（非本机访问），为防凭证外泄已停用导入/导出。
        请改用 <strong>HTTPS</strong> 访问本页（或在服务端配置 TLS 后重试）。
      </span>
    </div>
    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="!transportOk" @click="openExport"><AppIcon name="download" /> 导出我的数据（加密）</button>
      <button class="btn btn-ghost" type="button" :disabled="!transportOk" @click="pickFile"><AppIcon name="upload" /> 选择文件导入</button>
      <input ref="fileInput" type="file" accept=".json,application/json" multiple hidden @change="onFiles">
    </div>
    <label class="settings-check settings-check-line" title="先清空自己名下的全部账号与分组再导入">
      <input v-model="replaceImport" type="checkbox">
      <span class="settings-check-text">
        <span>覆盖导入</span>
        <span class="settings-check-hint">先清空自己名下的全部账号与分组再导入；建议先导出备份</span>
      </span>
    </label>
    <div class="settings-actions" style="margin-top:16px">
      <button class="btn btn-danger-ghost" type="button" :disabled="cleaning" @click="cleanOrphans"><AppIcon name="trash" /> 清理孤儿账号</button>
    </div>
    <p class="settings-note">
      孤儿账号 = 所属平台已不受支持、因此不会出现在「账号管理」树下的账号（含历史遗留脏数据）。
      清理会连同其签到记录一并删除，操作不可恢复。
    </p>

    <div v-if="backupResult" class="backup-result">
      <template v-if="backupResult.kind === 'info'">
        <div class="notice notice-info"><AppIcon name="check-circle" cls="notice-icon" /><span>{{ backupResult.text }}</span></div>
      </template>
      <template v-else-if="backupResult.kind === 'error'">
        <div class="notice notice-error"><AppIcon name="x-circle" cls="notice-icon" /><span>{{ backupResult.text }}</span></div>
      </template>
      <template v-else-if="backupResult.kind === 'orphans'">
        <div class="notice notice-info">
          <AppIcon name="check-circle" cls="notice-icon" />
          <span>已清理 <strong>{{ backupResult.removed }}</strong> 个孤儿账号</span>
        </div>
        <div class="backup-skipped-title">清理明细（按平台）：</div>
        <ul class="backup-skipped">
          <li v-for="p in backupResult.platforms" :key="p.platform">
            <span class="backup-skip-name">{{ p.platform }}</span>
            <span class="tag">{{ p.count }} 个</span>
            <span class="muted">{{ p.names.slice(0, 5).join("、") }}{{ p.names.length > 5 ? " 等" : "" }}</span>
          </li>
        </ul>
      </template>
      <template v-else-if="importRes">
        <div class="notice notice-info">
          <AppIcon name="check-circle" cls="notice-icon" />
          <span>
            成功导入 <strong>{{ importRes.imported || 0 }}</strong> 个账号<template v-if="importRes.groups_created">，新建 <strong>{{ importRes.groups_created }}</strong> 个分组</template><template v-if="importRes.settings_applied">，已同步签到时间设置</template>
          </span>
        </div>
        <template v-if="(importRes.skipped || []).length">
          <div class="backup-skipped-title">跳过 {{ (importRes.skipped || []).length }} 项：</div>
          <ul class="backup-skipped">
            <li v-for="(s, i) in importRes.skipped" :key="i">
              <span class="backup-skip-name">{{ s.name }}</span>
              <span class="tag">{{ s.provider }}</span>
              <span class="muted">{{ s.reason }}</span>
            </li>
          </ul>
        </template>
        <template v-if="(importRes.errors || []).length">
          <div class="backup-skipped-title">{{ (importRes.errors || []).length }} 个文件解析失败：</div>
          <ul class="backup-skipped">
            <li v-for="(s, i) in importRes.errors" :key="i">
              <span class="backup-skip-name">{{ s.name || "(未命名)" }}</span>
              <span class="muted">{{ s.error }}</span>
            </li>
          </ul>
        </template>
        <div v-if="!importRes.imported && !(importRes.skipped || []).length && !(importRes.errors || []).length" class="muted" style="margin-top:8px">
          文件中没有可导入的账号。
        </div>
      </template>
    </div>
  </div>

  <AppModal v-model:open="exportOpen" title="导出我的数据" size="sm">
    <div v-if="exportError" class="notice notice-error">{{ exportError }}</div>
    <p class="muted" style="margin-top:0">
      备份含全部账号凭证，将用口令加密（AES-256-GCM）。口令<strong>不会保存</strong>在任何地方，
      导入时需要同一个口令，<strong>忘记将无法恢复</strong>。
    </p>
    <label class="field-label">登录密码（用于确认身份）</label>
    <input v-model="exportForm.loginPwd" class="input" type="password" autocomplete="current-password" placeholder="请输入当前账号的登录密码" @keydown.enter="confirmExport">
    <label class="checkbox-inline" style="margin-top:10px">
      <input v-model="exportForm.useLogin" type="checkbox"> 加密口令沿用登录密码
    </label>
    <div v-show="!exportForm.useLogin">
      <label class="field-label">加密口令（至少 6 位）</label>
      <input v-model="exportForm.pwd" class="input" type="password" autocomplete="new-password" placeholder="请输入加密口令" @keydown.enter="confirmExport">
      <label class="field-label">确认口令</label>
      <input v-model="exportForm.pwd2" class="input" type="password" autocomplete="new-password" placeholder="请再次输入" @keydown.enter="confirmExport">
    </div>
    <p class="muted" style="font-size:12.5px;margin-bottom:0">
      沿用登录密码省事，但若之后<strong>重置了登录密码</strong>，此前导出的备份将无法解开；
      想让备份长期可用，建议改用独立口令。
    </p>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" :disabled="exportBusy" @click="confirmExport">
      <AppIcon name="download" /> {{ exportBusy ? "导出中…" : "加密并下载" }}
    </button>
  </AppModal>

  <AppModal :open="importOpen" :title="importEncrypted ? '输入解密口令' : '确认导入'" size="sm" @update:open="(v: boolean) => { if (!v) closeImport(); }">
    <div v-if="importError" class="notice notice-error">{{ importError }}</div>
    <p class="muted" style="margin-top:0">{{ importHint }}</p>
    <p v-if="pendingReplaceMask" class="muted" style="font-size:12.5px;margin-top:0">{{ pendingReplaceMask }}</p>
    <label class="field-label">登录密码（用于确认身份）</label>
    <input v-model="importForm.loginPwd" class="input" type="password" autocomplete="current-password" placeholder="请输入当前账号的登录密码" @keydown.enter="confirmImport">
    <div v-if="importEncrypted">
      <label class="checkbox-inline" style="margin-top:10px">
        <input v-model="importForm.useLogin" type="checkbox"> 备份口令就是登录密码
      </label>
      <div v-show="!importForm.useLogin">
        <label class="field-label">解密口令</label>
        <input v-model="importForm.pwd" class="input" type="password" autocomplete="off" placeholder="请输入解密口令" @keydown.enter="confirmImport">
      </div>
    </div>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" :disabled="importBusy" @click="confirmImport">
      <AppIcon name="upload" /> {{ importBusy ? "导入中…" : (importEncrypted ? "解密并导入" : "确认导入") }}
    </button>
  </AppModal>
</template>
