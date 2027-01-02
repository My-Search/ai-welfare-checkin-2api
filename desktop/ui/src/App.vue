<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue";
import { backendStatus, openLogDir, restartBackend } from "./api";

type Phase = "starting" | "error";

const phase = ref<Phase>("starting");
const error = ref("");
const dataDir = ref("");
let timer: number | undefined;
let stopped = false;

function schedule(delay = 500): void {
  if (stopped) return;
  timer = window.setTimeout(poll, delay);
}

async function poll(): Promise<void> {
  if (stopped) return;
  try {
    const status = await backendStatus();
    dataDir.value = status.data_dir;
    if (status.ready && status.url) {
      stopped = true;
      // Rust 也会导航；这里再兜一层，确保加载页不会停在“已就绪”状态。
      window.location.href = status.url;
      return;
    }
    if (status.error) {
      phase.value = "error";
      error.value = status.error;
      return;
    }
    phase.value = "starting";
  } catch {
    // Tauri IPC 尚未注入完成：短暂重试，不把初始化竞态当成后端失败。
  }
  schedule();
}

async function retry(): Promise<void> {
  phase.value = "starting";
  error.value = "";
  stopped = false;
  if (timer) window.clearTimeout(timer);
  try {
    await restartBackend();
  } catch (e) {
    // 重启命令本身失败也要让轮询把真实错误显示出来
    error.value = e instanceof Error ? e.message : String(e);
  }
  schedule(800);
}

onMounted(() => {
  poll();
});

onUnmounted(() => {
  stopped = true;
  if (timer) window.clearTimeout(timer);
});
</script>

<template>
  <main class="wrap">
    <section class="card" :class="{ error: phase === 'error' }">
      <div v-if="phase === 'starting'" class="spinner" aria-hidden="true"></div>
      <h1>{{ phase === "error" ? "本地服务未能启动" : "AI福利自动签到" }}</h1>
      <p v-if="phase === 'starting'">正在启动本地服务，首次启动可能需要几秒…</p>
      <template v-else>
        <p>请查看日志定位原因；修复后可重试启动。</p>
        <pre class="detail">{{ error || "未知错误" }}</pre>
        <div class="actions">
          <button class="primary" type="button" @click="retry">重试启动</button>
          <button class="secondary" type="button" @click="openLogDir">打开日志目录</button>
        </div>
      </template>
      <p class="tip">关闭窗口后将最小化到系统托盘，本地反代服务继续运行</p>
      <p v-if="dataDir" class="path">数据目录：{{ dataDir }}</p>
    </section>
  </main>
</template>

<style>
:root {
  color-scheme: dark;
}
html,
body {
  height: 100%;
  margin: 0;
  background: #0e1116;
  color: #e6edf3;
  font: 14px/1.6 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
}
#app {
  height: 100%;
}
</style>

<style scoped>
.wrap {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
}
.card {
  width: min(620px, calc(100vw - 48px));
  text-align: center;
  transform: translateY(-4%);
}
.spinner {
  width: 44px;
  height: 44px;
  margin: 0 auto 18px;
  border-radius: 50%;
  border: 3px solid rgba(255, 255, 255, 0.14);
  border-top-color: #3b6ef6;
  animation: spin 0.9s linear infinite;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
h1 {
  font-size: 19px;
  font-weight: 600;
  margin: 0 0 8px;
}
.card.error h1 {
  color: #ff7b72;
}
p {
  color: #8b949e;
  margin: 6px 0;
}
.detail {
  white-space: pre-wrap;
  text-align: left;
  margin: 16px 0;
  padding: 12px 14px;
  border: 1px solid #30363d;
  border-radius: 8px;
  background: #0d1117;
  color: #c9d1d9;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  max-height: 220px;
  overflow: auto;
}
.actions {
  display: flex;
  gap: 10px;
  justify-content: center;
  margin-top: 16px;
}
button {
  padding: 8px 18px;
  border-radius: 8px;
  font-size: 14px;
  cursor: pointer;
}
.primary {
  border: 1px solid #3b6ef6;
  background: #3b6ef6;
  color: #fff;
}
.secondary {
  border: 1px solid #30363d;
  background: transparent;
  color: #c9d1d9;
}
.tip {
  margin-top: 14px;
  font-size: 12px;
  color: #8b949e;
}
.path {
  margin-top: 18px;
  font-size: 12px;
  color: #6e7681;
  word-break: break-all;
}
</style>