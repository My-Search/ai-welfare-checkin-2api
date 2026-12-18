<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";

import { http, qs } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import { usePlatformStore } from "@/stores/platform";
import { fmtNum, fmtTokens, usageDayLabel } from "@/utils/format";

interface UsageModel {
  model: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
}

interface UsageAccount {
  account_id: string;
  account_name?: string;
  platform: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  models?: UsageModel[];
}

interface UsagePlatform {
  platform: string;
  requests: number;
  prompt_tokens?: number;
  completion_tokens: number;
  accounts?: UsageAccount[];
}

interface UsageDay {
  day: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
}

interface UsageSummary {
  total?: { requests?: number; prompt_tokens?: number; completion_tokens?: number };
  days?: UsageDay[];
  platforms?: UsagePlatform[];
}

const platforms = usePlatformStore();

const summary = ref<UsageSummary | null>(null);
const platformFilter = ref("");
const accountFilter = ref("");
const error = ref("");
const loading = ref(false);

const groups = computed(() => summary.value?.platforms || []);
const days = computed(() => summary.value?.days || []);
const total = computed(() => summary.value?.total || {});
const trendMax = computed(() => Math.max(...days.value.map((d) => d.prompt_tokens + d.completion_tokens), 1));

/** 平台下拉选项：按数据中出现的平台去重（保持与旧版一致）。 */
const platformOptions = computed(() => [...new Set(groups.value.map((p) => p.platform))]);

/** 账号下拉：跟随平台筛选变化。 */
const accountOptions = computed(() => {
  const cur = platformFilter.value;
  const accs = cur
    ? (groups.value.find((p) => p.platform === cur)?.accounts || [])
    : groups.value.flatMap((p) => p.accounts || []);
  return accs;
});

function onPlatformChange(): void {
  accountFilter.value = "";
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    summary.value = await http.get<UsageSummary>(
      `/api/usage/summary${qs({ platform: platformFilter.value, account_id: accountFilter.value })}`,
    );
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    loading.value = false;
  }
}

// 平台 / 账号任一筛选变化都重新拉取（只选平台时账号会被重置为全部，合并成一次请求）
watch([platformFilter, accountFilter], () => { void load(); });

onMounted(async () => {
  await platforms.ensure();
  await load();
});

function pct(v: number): string {
  return `${Math.round((v / trendMax.value) * 100)}%`;
}
</script>

<template>
  <div class="page-head">
    <h2>模型用量</h2>
    <div class="page-actions">
      <select v-model="platformFilter" class="input input-inline" aria-label="按平台筛选" @change="onPlatformChange">
        <option value="">全部平台</option>
        <option v-for="k in platformOptions" :key="k" :value="k">{{ platforms.label(k) }}</option>
      </select>
      <select v-model="accountFilter" class="input input-inline" aria-label="按账号筛选">
        <option value="">全部账号</option>
        <option v-for="a in accountOptions" :key="a.account_id" :value="a.account_id">
          {{ a.account_name || a.account_id }}（{{ platforms.label(a.platform) }}）
        </option>
      </select>
      <button class="btn btn-ghost" type="button" :disabled="loading" @click="load()">
        <AppIcon name="refresh" /> 刷新
      </button>
    </div>
  </div>
  <p class="muted" style="margin-top:-6px">
    统计口径：反代成功调用按「平台 → 账号 → 模型」日聚合；入口模型调用按实际命中的成员模型计。
    数据默认保留 <strong>7 天</strong>，过期自动清理。
  </p>

  <div class="usage-overview">
    <div class="quota-stat stat-total">
      <div class="quota-stat-label"><AppIcon name="pulse" /> 请求次数</div>
      <div class="quota-stat-value">{{ summary ? fmtNum(total.requests || 0) : "—" }}</div>
    </div>
    <div class="quota-stat stat-total">
      <div class="quota-stat-label"><AppIcon name="coins" /> 输入 tokens</div>
      <div class="quota-stat-value">{{ summary ? fmtTokens(total.prompt_tokens || 0) : "—" }}</div>
    </div>
    <div class="quota-stat stat-total">
      <div class="quota-stat-label"><AppIcon name="zap" /> 输出 tokens</div>
      <div class="quota-stat-value">{{ summary ? fmtTokens(total.completion_tokens || 0) : "—" }}</div>
    </div>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="gauge" /> 近 7 天趋势</h3>
    <div class="usage-trend">
      <div v-if="!summary" class="muted">加载中…</div>
      <div v-else-if="!days.length" class="muted">近 7 天暂无调用记录（统计从本次部署后开始累计）。</div>
      <template v-else>
        <div v-for="d in days" :key="d.day" class="usage-trend-row">
          <span class="usage-trend-day">{{ usageDayLabel(d.day) }}</span>
          <span
            class="usage-trend-bar"
            :title="`输入 ${fmtNum(d.prompt_tokens)} · 输出 ${fmtNum(d.completion_tokens)} tokens`"
          >
            <span class="usage-trend-seg prompt" :style="{ width: pct(d.prompt_tokens) }"></span>
            <span class="usage-trend-seg completion" :style="{ width: pct(d.completion_tokens) }"></span>
          </span>
          <span class="usage-trend-val">
            {{ fmtTokens(d.prompt_tokens + d.completion_tokens) }} tok · {{ fmtNum(d.requests) }} 次
          </span>
        </div>
      </template>
    </div>
  </div>

  <div v-if="error" class="card settings-card"><div class="muted">{{ error }}</div></div>
  <div v-else-if="summary && !groups.length" class="card settings-card">
    <div class="muted">暂无用量数据：反代成功调用后这里会按账号统计各模型消耗。</div>
  </div>
  <template v-else>
    <div v-for="p in groups" :key="p.platform" class="card settings-card">
      <div class="users-head">
        <h3>
          <PlatformIcon :platform="p.platform" /> {{ platforms.label(p.platform) }}
          <span class="muted model-meta">{{ fmtNum(p.requests) }} 次 · 输出 {{ fmtTokens(p.completion_tokens) }} tok</span>
        </h3>
      </div>

      <div v-for="a in p.accounts || []" :key="a.account_id" class="usage-account">
        <div class="usage-account-head">
          {{ a.account_name || a.account_id || "（已删除账号）" }}
          <span class="muted model-meta">
            {{ fmtNum(a.requests) }} 次 · 输入 {{ fmtTokens(a.prompt_tokens) }} · 输出 {{ fmtTokens(a.completion_tokens) }} tok
          </span>
        </div>
        <div class="table-wrapper">
          <table class="table">
            <thead><tr><th>模型</th><th>请求数</th><th>输入 tokens</th><th>输出 tokens</th></tr></thead>
            <tbody>
              <template v-if="(a.models || []).length">
                <tr v-for="m in a.models" :key="m.model">
                  <td><code>{{ m.model }}</code></td>
                  <td>{{ fmtNum(m.requests) }}</td>
                  <td>{{ fmtTokens(m.prompt_tokens) }}</td>
                  <td><strong>{{ fmtTokens(m.completion_tokens) }}</strong></td>
                </tr>
              </template>
              <tr v-else><td colspan="4" class="empty">无明细</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </template>
</template>