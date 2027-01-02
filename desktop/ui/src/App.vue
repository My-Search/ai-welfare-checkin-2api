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
    <div class="glow glow-a"></div>
    <div class="glow glow-b"></div>
    <section class="card" :class="{ error: phase === 'error' }">
      <span class="logo" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 2.5 4.5 5.5v5.2c0 4.9 3.2 8.6 7.5 10.8 4.3-2.2 7.5-5.9 7.5-10.8V5.5L12 2.5z"/>
          <path d="m8.7 11.8 2.4 2.4 4.4-4.4"/>
        </svg>
      </span>
      <span class="kicker">{{ phase === "error" ? "LOCAL SERVICE" : "STARTING WORKSPACE" }}</span>
      <h1>{{ phase === "error" ? "本地服务未能启动" : "AI福利自动签到" }}</h1>
      <p v-if="phase === 'starting'" class="desc">正在启动本地服务，首次启动可能需要几秒…</p>
      <template v-else>
        <p class="desc">请查看日志定位原因；修复后可重试启动。</p>
        <pre class="detail">{{ error || "未知错误" }}</pre>
        <div class="actions">
          <button class="primary" type="button" @click="retry">重试启动</button>
          <button class="secondary" type="button" @click="openLogDir">打开日志目录</button>
        </div>
      </template>
      <div v-if="phase === 'starting'" class="progress" aria-hidden="true"><span></span></div>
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
  background: #080d16;
  color: #eef4fc;
  font: 14px/1.6 "Inter", -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
}
#app {
  height: 100%;
}
</style>

<style scoped>
.wrap {
  position: relative;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  background:
    radial-gradient(760px 420px at 82% -8%, rgba(62, 112, 245, 0.22), transparent 65%),
    radial-gradient(640px 360px at 4% 108%, rgba(34, 211, 238, 0.09), transparent 65%),
    #080d16;
}
.glow {
  position: absolute;
  border-radius: 50%;
  pointer-events: none;
  filter: blur(10px);
}
.glow-a {
  width: 420px;
  height: 420px;
  left: -140px;
  top: -160px;
  background: radial-gradient(circle, rgba(79, 131, 255, 0.32), transparent 68%);
}
.glow-b {
  width: 380px;
  height: 380px;
  right: -120px;
  bottom: -150px;
  background: radial-gradient(circle, rgba(31, 182, 214, 0.18), transparent 68%);
}
.card {
  position: relative;
  z-index: 1;
  width: min(560px, calc(100vw - 48px));
  padding: 34px 36px 28px;
  text-align: center;
  border-radius: 22px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: rgba(16, 24, 38, 0.84);
  box-shadow: 0 28px 80px rgba(0, 0, 0, 0.55), inset 0 1px 0 rgba(255, 255, 255, 0.06);
  backdrop-filter: blur(20px);
  transform: translateY(-4%);
}
.logo {
  width: 50px;
  height: 50px;
  margin: 0 auto 16px;
  border-radius: 15px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  background: linear-gradient(135deg, #4f83ff 0%, #2f62e7 55%, #1fb6d6 130%);
  box-shadow: 0 12px 30px rgba(55, 106, 244, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.25);
}
.logo svg { width: 27px; height: 27px; }
.kicker {
  display: block;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.16em;
  color: #7da7ff;
  margin-bottom: 7px;
}
h1 {
  font-size: 21px;
  font-weight: 700;
  letter-spacing: -0.02em;
  margin: 0 0 7px;
}
.card.error h1 { color: #ff8585; }
.desc {
  color: #8b99af;
  font-size: 12.5px;
  margin: 0 0 14px;
}
.progress {
  width: 180px;
  height: 4px;
  margin: 18px auto 0;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  overflow: hidden;
}
.progress span {
  display: block;
  width: 42%;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, #5c8fff, #35c5df);
  animation: slide 1.3s ease-in-out infinite;
}
@keyframes slide {
  0% { transform: translateX(-115%); }
  100% { transform: translateX(360%); }
}
.detail {
  white-space: pre-wrap;
  text-align: left;
  margin: 14px 0;
  padding: 12px 14px;
  border: 1px solid rgba(255, 255, 255, 0.09);
  border-radius: 10px;
  background: #0a101b;
  color: #c9d3e4;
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
  min-height: 36px;
  padding: 8px 17px;
  border-radius: 10px;
  font-size: 13px;
  font-weight: 550;
  cursor: pointer;
  transition: transform 0.14s ease, filter 0.14s ease;
}
button:active { transform: translateY(1px); }
.primary {
  border: 1px solid rgba(255, 255, 255, 0.14);
  background: linear-gradient(135deg, #5588ff, #3a69ea);
  color: #fff;
  box-shadow: 0 8px 20px rgba(53, 103, 242, 0.3);
}
.secondary {
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(255, 255, 255, 0.04);
  color: #c9d3e4;
}
.tip {
  margin: 18px 0 0;
  padding-top: 13px;
  border-top: 1px solid rgba(255, 255, 255, 0.07);
  color: #73829a;
  font-size: 11.5px;
}
.path {
  margin: 8px 0 0;
  font-size: 11px;
  color: #56647b;
  word-break: break-all;
}
</style>
