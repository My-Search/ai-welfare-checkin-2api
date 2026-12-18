<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { useUiStore } from "@/stores/ui";
import { renderMarkdown } from "@/utils/markdown";

interface ChangelogEntry {
  tag: string;
  version: string;
  name: string;
  notes: string;
  url: string;
  publishedAt: string;
}

interface CheckResult {
  current: string;
  latest: string;
  latestTag: string;
  updateAvailable: boolean;
  releaseName: string;
  releaseUrl: string;
  publishedAt: string;
  notes: string;
  changelog: ChangelogEntry[];
  mode: "container" | "local";
  canUpdate: boolean;
  reason: string;
}

interface UpdateStatus {
  state: "idle" | "running" | "done" | "failed";
  phase: string;
  target: string;
  target_version: string;
  error: string;
  started_at: number;
  updated_at: number;
  before_version: string;
  current: string;
}

interface CurrentInfo {
  version: string;
  mode: "container" | "local";
  can_update: boolean;
  reason: string;
}

const ui = useUiStore();

const current = ref<CurrentInfo | null>(null);
const updateState = ref<UpdateStatus | null>(null);
const result = ref<CheckResult | null>(null);
const checking = ref(false);
const applying = ref(false);
const acking = ref(false);
const checkError = ref("");
const polling = ref(false);
const connLost = ref(false);
const busyError = ref("");
const expanded = ref<Record<string, boolean>>({});

let pollTimer: number | undefined;
let reloadTimer: number | undefined;

const versionLabel = computed(() => (current.value?.version ? `v${current.value.version}` : "—"));
const modeLabel = computed(() => (current.value?.mode === "container" ? "Docker 容器部署" : "本机源码运行"));
const otherBusy = computed(() => checking.value || applying.value);
const progressText = computed(() => {
  if (connLost.value) return "服务重启中，等待新版本接管…";
  return updateState.value?.phase || "正在更新…";
});

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function fmtReleaseDate(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hour12: false,
  });
}

function stopPolling(): void {
  if (pollTimer !== undefined) {
    window.clearInterval(pollTimer);
    pollTimer = undefined;
  }
  polling.value = false;
  connLost.value = false;
}

async function refreshStatus(): Promise<UpdateStatus | null> {
  try {
    const st = await http.get<UpdateStatus>("/api/update/status");
    updateState.value = st;
    return st;
  } catch {
    return null;
  }
}

async function pollOnce(): Promise<void> {
  try {
    const st = await http.get<UpdateStatus>("/api/update/status");
    connLost.value = false;
    updateState.value = st;
    if (st.state === "done") {
      stopPolling();
      ui.toast("更新完成，页面即将刷新", "ok");
      reloadTimer = window.setTimeout(() => window.location.reload(), 900);
    } else if (st.state === "failed") {
      stopPolling();
      ui.toast("更新失败，请查看错误信息", "err");
    }
  } catch {
    // 容器重建期间旧进程已退出、新进程尚未就绪：请求失败属于预期，继续等
    connLost.value = true;
  }
}

function startPolling(): void {
  if (polling.value) return;
  polling.value = true;
  connLost.value = false;
  void pollOnce();
  pollTimer = window.setInterval(() => { void pollOnce(); }, 1500);
}

async function check(force = false): Promise<void> {
  if (checking.value || applying.value) return;
  checking.value = true;
  checkError.value = "";
  try {
    const res = await http.post<CheckResult>("/api/update/check", { force });
    result.value = res;
    const init: Record<string, boolean> = {};
    res.changelog.forEach((e, i) => { init[e.version] = i === 0; });
    expanded.value = init;
  } catch (e) {
    checkError.value = errorText(e);
  } finally {
    checking.value = false;
  }
}

async function applyUpdate(): Promise<void> {
  const res = result.value;
  if (!res || !res.updateAvailable || applying.value) return;
  const ok = await ui.confirm({
    title: `更新到 v${res.latest}`,
    message: `将拉取新版镜像、固定 compose 版本并重建容器，更新期间服务会中断数秒（数据卷不受影响）。${res.changelog.length ? `\n\n本次更新包含：\n${res.changelog.map((e) => `· v${e.version} ${e.name && e.name !== e.tag ? e.name : ""}`).join("\n")}` : ""}`,
    confirmText: "开始更新",
  });
  if (!ok) return;
  applying.value = true;
  busyError.value = "";
  try {
    await http.post("/api/update/apply", {});
    updateState.value = { ...(updateState.value || {} as UpdateStatus), state: "running", phase: "准备更新 …" };
    startPolling();
  } catch (e) {
    busyError.value = errorText(e);
    ui.toast(busyError.value, "err");
  } finally {
    applying.value = false;
  }
}

async function ack(): Promise<void> {
  if (acking.value) return;
  acking.value = true;
  try {
    await http.post("/api/update/ack", {});
    await refreshStatus();
  } catch (e) {
    ui.toast(errorText(e), "err");
  } finally {
    acking.value = false;
  }
}

function retryCheck(): void {
  void ack().then(() => check(true));
}

onMounted(async () => {
  const [st, cur] = await Promise.all([
    http.get<UpdateStatus>("/api/update/status").catch(() => null),
    http.get<CurrentInfo>("/api/update/current").catch(() => null),
  ]);
  if (st) updateState.value = st;
  if (cur) current.value = cur;
  if (updateState.value?.state === "running") startPolling();
});

onUnmounted(() => {
  stopPolling();
  if (reloadTimer !== undefined) window.clearTimeout(reloadTimer);
});
</script>

<template>
  <div class="card settings-card upd-card">
    <h3><AppIcon name="download" /> 版本与更新</h3>

    <div class="upd-version-row">
      <div class="upd-version-main">
        <span class="upd-version-label">当前版本</span>
        <span class="upd-version-value">{{ versionLabel }}</span>
        <span class="upd-mode-tag" :class="{ 'is-container': current?.mode === 'container' }">{{ modeLabel }}</span>
      </div>
      <button class="btn btn-primary btn-sm" type="button" :disabled="otherBusy || polling" @click="check()">
        <AppIcon name="refresh" :class="{ 'v-spin': checking }" />
        {{ checking ? "检查中…" : "检查更新" }}
      </button>
    </div>

    <div v-if="checkError" class="notice notice-error" role="alert">
      <AppIcon name="x-circle" class="notice-icon" />
      <div>{{ checkError }}</div>
    </div>
    <div v-if="busyError && !polling" class="notice notice-error" role="alert">
      <AppIcon name="x-circle" class="notice-icon" />
      <div>{{ busyError }}</div>
    </div>

    <!-- 正在更新 / 容器重启中 -->
    <div v-if="polling" class="upd-progress" role="status" aria-live="polite">
      <div class="upd-progress-head">
        <AppIcon name="refresh" class="v-spin" />
        <strong>{{ connLost ? "服务重启中…" : "正在更新" }}<template v-if="updateState?.target"> · {{ updateState?.target }}</template></strong>
      </div>
      <div class="upd-progress-phase">{{ progressText }}</div>
      <div class="upd-progress-hint muted">
        更新过程会依次拉取镜像、固定 compose 版本并重建单容器；重建期间页面暂时连不上服务属于正常现象，完成后会自动刷新。
      </div>
    </div>

    <!-- 上次更新结果 -->
    <template v-else>
      <div v-if="updateState?.state === 'done'" class="upd-result upd-result-ok" role="status">
        <div class="upd-result-main">
          <strong>✓ 更新完成</strong>
          <span class="muted">
            <template v-if="updateState.before_version && updateState.before_version !== updateState.current">
              v{{ updateState.before_version }} → v{{ updateState.current }}
            </template>
            <template v-else>当前运行 v{{ updateState.current }}</template>
          </span>
        </div>
        <button class="btn btn-ghost btn-sm" type="button" :disabled="acking" @click="ack()">知道了</button>
      </div>

      <div v-if="updateState?.state === 'failed'" class="upd-result upd-result-err" role="alert">
        <div class="upd-result-main">
          <strong>更新失败<template v-if="updateState.target">（目标 {{ updateState.target }}）</template></strong>
          <span class="upd-result-err-text">{{ updateState.error || "未知错误，请查看容器日志" }}</span>
        </div>
        <div class="upd-result-actions">
          <button class="btn btn-ghost btn-sm" type="button" :disabled="acking" @click="ack()">知道了</button>
          <button class="btn btn-primary btn-sm" type="button" :disabled="otherBusy" @click="retryCheck()">重新检查</button>
        </div>
      </div>
    </template>

    <!-- 检查结果：已是最新 -->
    <div v-if="result && !result.updateAvailable && !polling" class="notice notice-info upd-latest">
      <AppIcon name="check-circle" class="notice-icon" />
      <div>
        当前已是最新版本 <strong>v{{ result.latest }}</strong>
        <template v-if="result.publishedAt">（发布于 {{ fmtReleaseDate(result.publishedAt) }}）</template>。
        <a v-if="result.releaseUrl" :href="result.releaseUrl" target="_blank" rel="noopener noreferrer">查看 Release 说明</a>
      </div>
    </div>

    <!-- 检查结果：有新版本 -->
    <div v-if="result && result.updateAvailable && !polling" class="upd-found">
      <div class="upd-found-head">
        <div>
          <div class="upd-found-title">
            发现新版本 <span class="upd-tag">v{{ result.latest }}</span>
            <span class="muted upd-found-cur">当前 v{{ result.current }}</span>
          </div>
          <div class="muted upd-found-meta">
            <template v-if="result.releaseName && result.releaseName !== result.latestTag">{{ result.releaseName }} · </template>
            <template v-if="result.publishedAt">发布于 {{ fmtReleaseDate(result.publishedAt) }} · </template>
            <a v-if="result.releaseUrl" :href="result.releaseUrl" target="_blank" rel="noopener noreferrer">在 GitHub 查看</a>
          </div>
        </div>
        <button
          class="btn btn-primary upd-apply-btn"
          type="button"
          :disabled="!result.canUpdate || applying"
          @click="applyUpdate()"
        >
          <AppIcon name="download" /> {{ applying ? "正在启动…" : `一键更新到 v${result.latest}` }}
        </button>
      </div>

      <div v-if="!result.canUpdate" class="notice notice-warn upd-block-reason">
        <AppIcon name="x-circle" class="notice-icon" />
        <div>{{ result.reason || "当前环境不支持面板内一键更新" }}</div>
      </div>

      <div class="upd-changelog">
        <div class="upd-changelog-title">更新了啥<template v-if="result.changelog.length > 1">（共 {{ result.changelog.length }} 个版本）</template></div>
        <div v-for="entry in result.changelog" :key="entry.version" class="upd-entry">
          <button
            class="upd-entry-head"
            type="button"
            :aria-expanded="!!expanded[entry.version]"
            @click="expanded[entry.version] = !expanded[entry.version]"
          >
            <span class="upd-entry-ver">v{{ entry.version }}</span>
            <span class="upd-entry-name">{{ entry.name && entry.name !== entry.tag ? entry.name : `版本 ${entry.version}` }}</span>
            <span class="upd-entry-date muted">{{ fmtReleaseDate(entry.publishedAt) }}</span>
            <AppIcon name="chevron-down" class="upd-entry-chevron" :class="{ flipped: !!expanded[entry.version] }" />
          </button>
          <div v-show="expanded[entry.version]" class="upd-entry-body">
            <div v-if="entry.notes" class="upd-md" v-html="renderMarkdown(entry.notes)"></div>
            <div v-else class="muted">该版本未填写更新说明。</div>
            <div v-if="entry.url" class="upd-entry-link">
              <a :href="entry.url" target="_blank" rel="noopener noreferrer">在 GitHub 查看该版本</a>
            </div>
          </div>
        </div>
      </div>
    </div>

    <p class="muted upd-foot">
      更新机制参考 ZJPanel：容器部署下，面板会拉取新版镜像并在 compose 中把镜像固定到
      <code>vX.Y.Z</code> 版本标签（保留 <code>docker-compose.yml.bak</code> 以便回滚），再用一次性容器重建服务；
      数据卷保持不变。本机源码运行不支持一键更新，可对照上面的更新内容手动 <code>git pull</code> 并重启。
    </p>
  </div>
</template>

<style scoped>
.upd-card { display: flex; flex-direction: column; gap: 12px; }
.upd-card h3 { margin: 0; }
.upd-version-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.upd-version-main { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.upd-version-label { color: var(--muted); font-size: 13px; }
.upd-version-value { font-size: 22px; font-weight: 700; color: var(--text); letter-spacing: .3px; }
.upd-mode-tag { font-size: 12px; padding: 2px 8px; border-radius: 999px; background: var(--surface-2); color: var(--muted); border: 1px solid var(--border); }
.upd-mode-tag.is-container { color: var(--primary); border-color: var(--border-accent); background: var(--tint-blue-bg); }

.upd-progress { border: 1px solid var(--border-accent); background: var(--tint-blue-bg); border-radius: 12px; padding: 14px 16px; display: flex; flex-direction: column; gap: 6px; }
.upd-progress-head { display: flex; align-items: center; gap: 8px; color: var(--primary); font-size: 14px; }
.upd-progress-phase { font-size: 13.5px; color: var(--text); }
.upd-progress-hint { font-size: 12.5px; }

.upd-result { border-radius: 12px; padding: 12px 14px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.upd-result-ok { border: 1px solid var(--border-ok); background: var(--tint-green-bg, rgba(46, 160, 98, .14)); }
.upd-result-err { border: 1px solid var(--border-red); background: var(--tint-red-bg); }
.upd-result-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.upd-result-ok strong { color: var(--ok, #3fb97a); }
.upd-result-err strong { color: var(--err); }
.upd-result-err-text { font-size: 13px; color: var(--text-2); word-break: break-word; }
.upd-result-actions { display: flex; gap: 8px; }

.upd-latest { margin-bottom: 0; }
.upd-latest a, .upd-found-meta a, .upd-entry-link a { color: var(--primary); }

.upd-found { border: 1px solid var(--border-2); border-radius: 12px; padding: 14px 16px; background: var(--surface-3); display: flex; flex-direction: column; gap: 12px; }
.upd-found-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.upd-found-title { font-size: 15.5px; font-weight: 700; color: var(--text); display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.upd-tag { font-size: 12.5px; font-weight: 700; color: var(--primary); background: var(--tint-blue-bg); border: 1px solid var(--border-accent); border-radius: 999px; padding: 1px 9px; }
.upd-found-cur { font-weight: 400; }
.upd-found-meta { font-size: 12.5px; margin-top: 4px; }
.upd-apply-btn { white-space: nowrap; }
.upd-block-reason { margin-bottom: 0; }

.upd-changelog { display: flex; flex-direction: column; gap: 8px; }
.upd-changelog-title { font-size: 13px; font-weight: 700; color: var(--text-2); }
.upd-entry { border: 1px solid var(--border); border-radius: 10px; background: var(--surface-4); overflow: hidden; }
.upd-entry-head { width: 100%; display: flex; align-items: center; gap: 8px; padding: 10px 12px; background: transparent; border: 0; color: var(--text); cursor: pointer; text-align: left; font-size: 13.5px; }
.upd-entry-head:hover { background: var(--hover); }
.upd-entry-ver { font-weight: 700; color: var(--primary); }
.upd-entry-name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.upd-entry-date { font-size: 12px; white-space: nowrap; }
.upd-entry-chevron { width: 14px; height: 14px; color: var(--muted); flex-shrink: 0; transition: transform .15s ease; }
.upd-entry-chevron.flipped { transform: rotate(180deg); }
.upd-entry-body { padding: 4px 14px 12px; border-top: 1px solid var(--border); }
.upd-entry-link { margin-top: 8px; font-size: 12.5px; }

.upd-md { font-size: 13px; line-height: 1.75; color: var(--text-2); word-break: break-word; }
.upd-md :deep(p) { margin: 6px 0; }
.upd-md :deep(ul), .upd-md :deep(ol) { margin: 6px 0; padding-left: 20px; }
.upd-md :deep(li) { margin: 2px 0; }
.upd-md :deep(code) { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; font-size: 12px; }
.upd-md :deep(a) { color: var(--primary); }
.upd-md :deep(.md-h) { color: var(--text); font-weight: 700; margin: 10px 0 4px; }
.upd-md :deep(.md-h1) { font-size: 15px; }
.upd-md :deep(.md-h2) { font-size: 14px; }
.upd-md :deep(.md-h3), .upd-md :deep(.md-h4) { font-size: 13.5px; }

.upd-foot { margin: 2px 0 0; font-size: 12.5px; }
.upd-foot code { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; font-size: 12px; }
</style>