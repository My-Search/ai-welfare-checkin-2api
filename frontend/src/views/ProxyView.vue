<script setup lang="ts">
import { onMounted, ref } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import ApiKeysTab from "@/components/proxy/ApiKeysTab.vue";
import ModelsTab from "@/components/proxy/ModelsTab.vue";
import ProxyLogsTab from "@/components/proxy/ProxyLogsTab.vue";
import { useProxyStore } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import { copyText } from "@/utils/format";

type ProxyTab = "guide" | "keys" | "models" | "logs";
const TABS: ProxyTab[] = ["guide", "keys", "models", "logs"];
const TAB_KEY = "proxy-tab";

const proxy = useProxyStore();
const ui = useUiStore();

const current = ref<ProxyTab>("guide");
const refreshing = ref(false);
const logsTab = ref<InstanceType<typeof ProxyLogsTab> | null>(null);

function switchTab(tab: ProxyTab): void {
  current.value = tab;
  try { localStorage.setItem(TAB_KEY, tab); } catch { /* 忽略 */ }
  try { history.replaceState(null, "", `#${tab}`); } catch { /* 忽略 */ }
}

function initTab(): void {
  try {
    const hash = (location.hash || "").replace(/^#/, "") as ProxyTab;
    const saved = TABS.includes(hash) ? hash : ((localStorage.getItem(TAB_KEY) as ProxyTab) || "guide");
    current.value = TABS.includes(saved) ? saved : "guide";
  } catch { current.value = "guide"; }
}

const baseUrl = `${location.origin}/v1`;

async function copyBase(): Promise<void> {
  const ok = await copyText(baseUrl);
  ui.toast(ok ? "已复制 Base URL" : "复制失败", ok ? "ok" : "err");
}

async function refresh(): Promise<void> {
  refreshing.value = true;
  try {
    await Promise.allSettled([
      proxy.loadApiKeys(),
      logsTab.value?.loadLogs() ?? Promise.resolve(),
      proxy.loadStatus(false),
    ]);
  } finally {
    refreshing.value = false;
  }
}

onMounted(() => {
  initTab();
  // 预取数据：顶部刷新与测试台都依赖
  Promise.allSettled([proxy.loadApiKeys(), proxy.loadStatus(false)]);
});
</script>

<template>
  <div class="page-head">
    <h2>API 反代</h2>
    <div class="page-actions">
      <button class="btn btn-primary" type="button" @click="proxy.openPlayground()"><AppIcon name="sparkle" /> 在线测试台</button>
      <button class="btn btn-ghost" type="button" :disabled="refreshing" @click="refresh"><AppIcon name="refresh" /> 刷新</button>
    </div>
  </div>

  <div class="settings-tabs-bar proxy-tabs-bar" role="tablist" aria-label="API 反代分区">
    <button class="settings-tab-btn" :class="{ active: current === 'guide' }" type="button" role="tab" :aria-selected="current === 'guide'" @click="switchTab('guide')">
      <AppIcon name="zap" /> 接入说明
    </button>
    <button class="settings-tab-btn" :class="{ active: current === 'keys' }" type="button" role="tab" :aria-selected="current === 'keys'" @click="switchTab('keys')">
      <AppIcon name="key" /> API Key
    </button>
    <button class="settings-tab-btn" :class="{ active: current === 'models' }" type="button" role="tab" :aria-selected="current === 'models'" @click="switchTab('models')">
      <AppIcon name="sparkle" /> 可用模型
    </button>
    <button class="settings-tab-btn" :class="{ active: current === 'logs' }" type="button" role="tab" :aria-selected="current === 'logs'" @click="switchTab('logs')">
      <AppIcon name="list" /> 最近调用
    </button>
  </div>

  <div v-show="current === 'guide'" class="settings-tab-pane proxy-tab-pane" :class="{ active: current === 'guide' }">
    <div class="card settings-card">
      <h3><AppIcon name="zap" /> 接入说明</h3>
      <p class="muted">
        将本系统账号反代为 <strong>OpenAI 兼容 API</strong>，可直接接入 Cline / Cursor / Continue 等工具。
        模型名格式为 <code>平台/模型</code>，例如 <code>workbuddy/glm-5.2</code>、<code>workbuddy-intl/gpt-6-astra</code>、<code>trae/DeepSeek-V4-Pro</code>、<code>qoder/auto</code>、<code>zcode/GLM-5.3</code>、<code>raccoon/raccoon-8c4485</code>、<code>autoclaw/glm-5.3</code>、<code>autoclaw-intl/glm-5.3</code>、<code>opencode-zen/mimo-v2.6-flash-free</code>、<code>&lt;自定义前缀&gt;/&lt;模型&gt;</code>。
      </p>
      <div class="proxy-endpoint">
        <div class="proxy-endpoint-row">
          <span class="proxy-endpoint-label">Base URL</span>
          <code>{{ baseUrl }}</code>
          <button class="btn btn-ghost btn-sm" type="button" @click="copyBase"><AppIcon name="copy" /> 复制</button>
        </div>
        <pre class="proxy-curl">curl <span class="hl">{{ baseUrl }}/chat/completions</span> \
  -H "Authorization: Bearer &lt;你的 API Key&gt;" \
  -H "Content-Type: application/json" \
  -d '{"model":"workbuddy/glm-5.2","messages":[{"role":"user","content":"你好"}],"stream":true}'</pre>
      </div>
    </div>
  </div>

  <div v-show="current === 'keys'" class="settings-tab-pane proxy-tab-pane" :class="{ active: current === 'keys' }">
    <ApiKeysTab v-if="current === 'keys'" />
  </div>

  <div v-show="current === 'models'" class="settings-tab-pane proxy-tab-pane" :class="{ active: current === 'models' }">
    <ModelsTab v-if="current === 'models'" />
  </div>

  <div v-show="current === 'logs'" class="settings-tab-pane proxy-tab-pane" :class="{ active: current === 'logs' }">
    <ProxyLogsTab v-if="current === 'logs'" ref="logsTab" />
  </div>
</template>