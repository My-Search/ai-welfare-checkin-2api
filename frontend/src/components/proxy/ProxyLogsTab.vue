<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";
import { fmtTime, shortText } from "@/utils/format";

interface ProxyLogRow {
  created_at: number;
  key_name?: string;
  model?: string;
  member_model?: string;
  route_source?: string;
  platform?: string;
  account_name?: string;
  stream?: boolean;
  status?: string;
  completion_tokens?: number | null;
  error?: string;
}

const PAGE_SIZE = 20;

const platforms = usePlatformStore();
const ui = useUiStore();

const rows = ref<ProxyLogRow[]>([]);
const page = ref(1);
const total = ref(0);
const loaded = ref(false);
const error = ref("");

const totalPages = computed(() => Math.ceil(total.value / PAGE_SIZE) || 1);

interface PageCell {
  key: string;
  label: string;
  page?: number;
  current?: boolean;
  ellipsis?: boolean;
  disabled?: boolean;
}

const pageCells = computed<PageCell[]>(() => {
  const cur = page.value;
  const max = totalPages.value;
  if (max <= 1) return [];
  const cells: PageCell[] = [{ key: "prev", label: "‹ 上一页", page: cur - 1, disabled: cur <= 1 }];
  const range = 2;
  const start = Math.max(1, cur - range);
  const end = Math.min(max, cur + range);
  if (start > 1) {
    cells.push({ key: "p1", label: "1", page: 1 });
    if (start > 2) cells.push({ key: "e1", label: "…", ellipsis: true });
  }
  for (let i = start; i <= end; i++) cells.push({ key: `p${i}`, label: String(i), page: i, current: i === cur });
  if (end < max) {
    if (end < max - 1) cells.push({ key: "e2", label: "…", ellipsis: true });
    cells.push({ key: "plast", label: String(max), page: max });
  }
  cells.push({ key: "next", label: "下一页 ›", page: cur + 1, disabled: cur >= max });
  return cells;
});

const ROUTE_TAGS: Record<string, { text: string; cls: string; title: string }> = {
  sticky: { text: "粘性", cls: "tag", title: "粘性命中：本次会话固定使用该成员" },
  sticky_fallback: { text: "粘性回退", cls: "tag fail", title: "粘性回退：命中成员失败后由组内其他成员承接" },
  latency: { text: "最快首字", cls: "tag", title: "最小首字节：优先使用首字最快的成员" },
  latency_fallback: { text: "首字回退", cls: "tag fail", title: "最快首字成员失败后由其余成员承接" },
  speed: { text: "最快输出", cls: "tag", title: "最大输出速度：优先使用输出最快的成员" },
  speed_fallback: { text: "速度回退", cls: "tag fail", title: "最快输出成员失败后由其余成员承接" },
  circuit_open: { text: "熔断跳过", cls: "tag fail", title: "入口模型下所有平台账号均不可用，未向上游发送请求" },
};

function routeTag(l: ProxyLogRow): { text: string; cls: string; title: string } | null {
  return l.route_source ? ROUTE_TAGS[l.route_source] || null : null;
}

async function loadLogs(): Promise<void> {
  try {
    const res = await http.get<{ logs: ProxyLogRow[]; total: number; page: number; page_size: number }>(
      `/api/proxy/logs?page=${page.value}&page_size=${PAGE_SIZE}`,
    );
    rows.value = res.logs || [];
    total.value = res.total || 0;
    loaded.value = true;
    error.value = "";
  } catch (e) {
    error.value = (e as Error).message;
  }
}

function goPage(p: number): void {
  if (p < 1 || p > totalPages.value || p === page.value) return;
  page.value = p;
  void loadLogs();
}

async function clear(): Promise<void> {
  const ok = await ui.confirm({ message: "确定清空全部反代调用日志？", danger: true, confirmText: "清空" });
  if (!ok) return;
  try {
    await http.del("/api/proxy/logs");
    ui.toast("已清空", "ok");
    page.value = 1;
    await loadLogs();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

onMounted(async () => {
  await platforms.ensure();
  await loadLogs();
});

defineExpose({ loadLogs });
</script>

<template>
  <div class="card settings-card">
    <div class="users-head">
      <h3><AppIcon name="list" /> 最近调用</h3>
      <button class="btn btn-danger-ghost btn-sm" type="button" @click="clear"><AppIcon name="trash" /> 清空</button>
    </div>
    <div class="table-wrapper">
      <table class="table">
        <thead><tr><th>时间</th><th>Key</th><th>模型 / 路由</th><th>账号</th><th>模式</th><th>结果</th></tr></thead>
        <tbody>
          <tr v-if="error"><td colspan="6" class="empty">{{ error }}</td></tr>
          <tr v-else-if="!loaded"><td colspan="6" class="empty">加载中…</td></tr>
          <tr v-else-if="!rows.length"><td colspan="6" class="empty">暂无调用记录</td></tr>
          <template v-else>
            <tr v-for="(l, i) in rows" :key="i">
              <td class="muted">{{ fmtTime(l.created_at) }}</td>
              <td>{{ l.key_name || "—" }}</td>
              <td>
                {{ l.model || "—" }}
                <span v-if="routeTag(l)" :class="routeTag(l)!.cls" :title="routeTag(l)!.title">{{ routeTag(l)!.text }}</span>
                <span v-if="l.member_model && l.member_model !== l.model" class="muted proxy-account-name"> → {{ l.member_model }}</span>
              </td>
              <td>
                <template v-if="l.platform">
                  <span class="tag" :class="l.platform">{{ platforms.label(l.platform) || l.platform }}</span>
                  <span v-if="l.account_name" class="proxy-account-name muted">{{ l.account_name }}</span>
                </template>
                <template v-else>—</template>
              </td>
              <td>{{ l.stream ? "流式" : "非流式" }}</td>
              <td>
                <span v-if="l.status === 'ok'" class="tag ok">成功{{ l.completion_tokens != null ? ` · ${l.completion_tokens} tok` : "" }}</span>
                <span v-else class="tag fail tag-reason" :title="l.error || ''">失败{{ l.error ? ` · ${shortText(l.error)}` : "" }}</span>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
    <div v-if="pageCells.length" class="pagination-bar">
      <template v-for="c in pageCells" :key="c.key">
        <span v-if="c.ellipsis" class="pagi-ellipsis">{{ c.label }}</span>
        <button
          v-else
          class="btn btn-sm"
          :class="{ 'btn-primary': c.current }"
          type="button"
          :disabled="c.disabled"
          @click="goPage(c.page || 1)"
        >{{ c.label }}</button>
      </template>
    </div>
  </div>
</template>