<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import SegToggle from "@/components/common/SegToggle.vue";
import { useProxyStore, type CatalogGroup, type CatalogModel } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import { copyText, fmtRate, fmtTime } from "@/utils/format";

const proxy = useProxyStore();
const ui = useUiStore();

const keyword = ref("");
const reloading = ref(false);

const modeOptions = [
  { value: "id", label: "ID", title: "显示调用时实际填写的模型 ID" },
  { value: "name", label: "名称", title: "显示上游的模型名称（无名称的模型仍显示 ID）" },
];

const filtered = computed<CatalogGroup[]>(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return proxy.catalog;
  return proxy.catalog
    .map((g) => ({
      ...g,
      models: (g.models || []).filter(
        (m) => m.id.toLowerCase().includes(kw) || (m.name && m.name.toLowerCase().includes(kw)),
      ),
    }))
    .filter((g) => g.models.length > 0);
});

function badgeOf(g: CatalogGroup): { text: string; cls: string } {
  if (g.source === "dynamic") return { text: "实时拉取", cls: "tag ok" };
  if (g.source === "builtin") return { text: "内置列表", cls: "tag" };
  if (g.source === "static") return { text: "拉取失败", cls: "tag fail" };
  return { text: "默认列表", cls: "tag" };
}

function metaOf(g: CatalogGroup): string {
  if (g.source === "dynamic") return g.fetched_at ? `更新于 ${fmtTime(g.fetched_at)}` : "";
  if (g.source === "builtin") return "该平台未接入动态模型清单，恒用内置表；模型名透传，未列出的同样可直接调用";
  if (g.source === "static") return `已回退默认列表${g.error ? " · " + g.error : ""}`;
  return "点击「刷新模型」获取该账号真实可用模型";
}

function chipTitle(m: CatalogModel): string {
  const { isName } = proxy.modelLabel(m);
  const rate = fmtRate(m.rate);
  const alt = isName ? `ID：${m.id}` : (m.name && m.name !== m.id ? `名称：${m.name}` : "");
  return [alt, rate ? `消耗倍率 ${rate}` : "", "点击复制模型 ID"].filter(Boolean).join(" · ");
}

async function copyModel(id: string): Promise<void> {
  const ok = await copyText(id);
  ui.toast(ok ? `已复制 ${id}` : "复制失败", ok ? "ok" : "err");
}

async function loadModels(force = false): Promise<void> {
  if (force) reloading.value = true;
  try {
    await proxy.loadStatus(force);
    if (force) {
      const bad = proxy.catalog.filter((g) => g.source === "static");
      const ok = proxy.catalog.filter((g) => g.source === "dynamic");
      if (bad.length) {
        ui.toast(`部分平台拉取失败：${bad.map((g) => `${g.label}（${g.error || "未知原因"}）`).join("；")}`, "err");
      } else if (ok.length) {
        ui.toast(`已刷新：${ok.map((g) => `${g.label} ${g.models.length} 个`).join("，")}`, "ok");
      }
    }
  } catch {
    if (force) ui.toast(proxy.catalogError || "刷新失败", "err");
  } finally {
    reloading.value = false;
  }
}

onMounted(async () => {
  try { await proxy.loadStatus(false); } catch { /* catalogError 已记录，模板展示 */ }
});
</script>

<template>
  <div class="card settings-card">
    <div class="users-head">
      <h3><AppIcon name="sparkle" /> 可用模型</h3>
      <div class="head-actions">
        <input
          v-model="keyword"
          class="input input-sm"
          type="search"
          name="proxy-model-filter"
          autocomplete="off"
          autocapitalize="off"
          autocorrect="off"
          spellcheck="false"
          aria-label="快速过滤模型"
          placeholder="快速过滤模型..."
          style="max-width:160px;height:28px;padding:2px 8px;font-size:12px"
        >
        <SegToggle :model-value="proxy.modelMode" :options="modeOptions" aria-label="模型显示方式" @update:model-value="proxy.setModelMode($event as 'id' | 'name')" />
        <button class="btn btn-ghost btn-sm" type="button" :disabled="reloading" @click="loadModels(true)">
          <AppIcon name="refresh" /> 刷新模型
        </button>
      </div>
    </div>
    <p class="muted">
      反代模型名格式为 <code>平台/模型</code>，可直接填入客户端。
      也可以使用「聚合路由」页配置的<strong>入口模型</strong>（如 <code>my-router</code>）：
      它把多个平台模型聚合成一个对外模型名，按顺序回退、可开启会话粘性。
      WorkBuddy / Trae / ZCode <strong>从账号实时拉取</strong>可用模型，拉取失败或尚未拉取时回退默认列表（ZCode 走 Anthropic 协议上游，Plan 通道需先在「账号管理」页完成一次人机验证，见下方说明）；
      OpenCode Zen <strong>无需添加账号</strong>（免费层按客户端指纹校验，由本系统代为注入），
      清单实时拉取上游 <code>*-free</code> 模型，失败回退默认表。
    </p>

    <div class="model-catalog">
      <div v-if="!proxy.catalogLoaded && !proxy.catalogError" class="muted"><span class="spinner spinner-sm"></span> 加载中…</div>
      <div v-else-if="proxy.catalogError && !proxy.catalog.length" class="muted">{{ proxy.catalogError }}</div>
      <div v-else-if="!proxy.catalog.length" class="muted">暂无模型信息。</div>
      <div v-else-if="!filtered.length" class="muted" style="padding:16px 0">未找到匹配「{{ keyword.trim().toLowerCase() }}」的模型。</div>
      <template v-else>
        <div v-for="g in filtered" :key="g.platform" class="model-group">
          <div class="model-group-head">
            <PlatformIcon :platform="g.platform" />
            <span class="model-group-name">{{ g.label }}</span>
            <span :class="badgeOf(g).cls">{{ badgeOf(g).text }}</span>
            <span class="muted model-count">{{ g.models.length }} 个</span>
            <span class="muted model-meta" :title="g.source === 'static' ? (g.error || '') : undefined">{{ metaOf(g) }}</span>
          </div>
          <div class="model-chips">
            <div
              v-for="m in g.models"
              :key="m.id"
              class="model-chip"
              :class="{ 'is-name': proxy.modelLabel(m).isName }"
              role="button"
              tabindex="0"
              :title="chipTitle(m)"
              @click="copyModel(m.id)"
              @keydown.enter.prevent="copyModel(m.id)"
              @keydown.space.prevent="copyModel(m.id)"
            >
              <span class="model-chip-label">
                {{ proxy.modelLabel(m).text }}
                <span v-if="fmtRate(m.rate)" class="model-rate">({{ fmtRate(m.rate) }})</span>
              </span>
              <span class="model-chip-actions" @click.stop>
                <button type="button" class="icon-btn chip-act" title="复制模型 ID" aria-label="复制模型 ID" @click="copyModel(m.id)">
                  <AppIcon name="copy" />
                </button>
                <button type="button" class="icon-btn chip-act" title="在测试台测试该模型" aria-label="在测试台测试该模型" @click="proxy.openPlayground(m.id)">
                  <AppIcon name="play" />
                </button>
              </span>
            </div>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>