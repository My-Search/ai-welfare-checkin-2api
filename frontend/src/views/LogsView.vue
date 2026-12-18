<script setup lang="ts">
import { onMounted, ref } from "vue";

import { http, qs } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";
import { fmtTime } from "@/utils/format";

interface LogRow {
  created_at: number;
  account_name?: string;
  platform: string;
  ok?: boolean | number;
  status?: string;
  credits?: string | number;
}

interface ProviderRow {
  platform: string;
  name: string;
}

const FIXED_PLATFORMS: Array<{ key: string; label: string }> = [
  { key: "workbuddy", label: "WorkBuddy" },
  { key: "workbuddy-intl", label: "WorkBuddy 国际版" },
  { key: "trae", label: "Trae" },
  { key: "qoder", label: "Qoder" },
  { key: "zcode", label: "ZCode" },
  { key: "raccoon", label: "商汤小浣熊" },
  { key: "autoclaw", label: "AutoClaw 国内版" },
  { key: "autoclaw-intl", label: "AutoClaw 国际版" },
];

const ui = useUiStore();
const platforms = usePlatformStore();

const platform = ref("");
const customProviders = ref<ProviderRow[]>([]);
const logs = ref<LogRow[]>([]);
const loading = ref(false);
const loaded = ref(false);

async function syncProviders(): Promise<void> {
  try {
    const res = await http.get<{ providers: ProviderRow[] }>("/api/providers");
    customProviders.value = res.providers || [];
  } catch { /* 非致命：自定义提供商加载失败不影响日志 */ }
}

async function load(): Promise<void> {
  loading.value = true;
  try {
    const res = await http.get<{ logs: LogRow[] }>(`/api/logs${qs({ limit: 300, platform: platform.value })}`);
    logs.value = res.logs || [];
    loaded.value = true;
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    loading.value = false;
  }
}

async function clear(): Promise<void> {
  const ok = await ui.confirm({ message: "确定清空全部日志？", danger: true, confirmText: "清空" });
  if (!ok) return;
  try {
    await http.del("/api/logs");
    ui.toast("已清空", "ok");
    await load();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

onMounted(async () => {
  await Promise.all([platforms.ensure(), syncProviders()]);
  await load();
});
</script>

<template>
  <div class="page-head">
    <h2>签到日志</h2>
    <div class="page-actions">
      <select v-model="platform" class="input input-inline" aria-label="按平台筛选" @change="load()">
        <option value="">全部平台</option>
        <option v-for="p in FIXED_PLATFORMS" :key="p.key" :value="p.key">{{ p.label }}</option>
        <option v-for="p in customProviders" :key="p.platform" :value="p.platform">{{ p.name }}</option>
      </select>
      <button class="btn btn-ghost" type="button" :disabled="loading" @click="load()">
        <AppIcon name="refresh" /> 刷新
      </button>
      <button class="btn btn-danger-ghost" type="button" @click="clear()"><AppIcon name="trash" /> 清空日志</button>
    </div>
  </div>

  <div class="card">
    <div class="table-wrapper">
      <table class="table" id="log-table">
        <thead>
          <tr><th>时间</th><th>账号</th><th>平台</th><th>状态</th><th>积分</th></tr>
        </thead>
        <tbody>
          <tr v-if="!loaded">
            <td colspan="5" class="empty">加载中…</td>
          </tr>
          <tr v-else-if="!logs.length">
            <td colspan="5" class="empty">暂无日志</td>
          </tr>
          <template v-else>
            <tr v-for="(l, i) in logs" :key="i">
              <td class="muted">{{ fmtTime(l.created_at) }}</td>
              <td>{{ l.account_name || "（已删除）" }}</td>
              <td><span class="tag" :class="l.platform">{{ platforms.label(l.platform) || l.platform }}</span></td>
              <td><span class="tag" :class="l.ok ? 'ok' : 'fail'">{{ l.status }}</span></td>
              <td class="muted">{{ l.credits || "—" }}</td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </div>
</template>