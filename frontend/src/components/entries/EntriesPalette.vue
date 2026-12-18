<script setup lang="ts">
/** 右侧抽屉下半部「模型库」：搜索、来源徽章、模型标签（复制 / 测试 / ＋－加入成员）。 */
import { computed, ref } from "vue";

import PlatformIcon from "@/components/common/PlatformIcon.vue";
import SegToggle from "@/components/common/SegToggle.vue";
import AppIcon from "@/components/common/AppIcon.vue";
import { useProxyStore } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import type { Entry, EntryMember, SourceGroup } from "@/utils/entryFlow";
import { copyText, fmtRate, fmtTime } from "@/utils/format";
import { entryDrag } from "./entriesDrag";

const props = defineProps<{ sources: SourceGroup[]; entry: Entry | null }>();
const emit = defineEmits<{
  (e: "toggle", payload: { platform: string; ref: string; member: EntryMember | null; act: "add" | "remove" }): void;
  (e: "reload-sources"): void;
}>();

const proxy = useProxyStore();
const ui = useUiStore();
const kw = ref("");

function ruleMode(e: Entry | null): boolean {
  return !!e && (e.member_mode || "manual") === "rule";
}

function sourceMeta(g: SourceGroup): { badgeCls: string; badgeText: string; meta: string } {
  if (g.source === "dynamic") {
    return { badgeCls: "tag ok", badgeText: "实时拉取", meta: g.fetched_at ? `更新于 ${fmtTime(g.fetched_at)}` : "" };
  }
  if (g.source === "builtin") {
    return { badgeCls: "tag", badgeText: "内置列表", meta: "未接入动态清单，模型名透传" };
  }
  if (g.source === "static") {
    return { badgeCls: "tag fail", badgeText: "拉取失败", meta: `已回退默认列表${g.error ? " · " + g.error : ""}` };
  }
  return { badgeCls: "tag", badgeText: "默认列表", meta: "点「刷新模型」获取真实可用模型" };
}

const groups = computed(() => {
  const q = kw.value.trim().toLowerCase();
  const list = q
    ? props.sources
      .map((g) => ({
        ...g,
        models: (g.models || []).filter((m) => `${g.label || ""} ${m.id || ""} ${m.name || ""}`.toLowerCase().includes(q)),
      }))
      .filter((g) => g.models.length > 0)
    : props.sources;
  return list;
});
const shownCount = computed(() => groups.value.reduce((n, g) => n + (g.models || []).length, 0));
const countText = computed(() => (kw.value.trim() ? `匹配 ${shownCount.value} 个` : `共 ${shownCount.value} 个`));

const modelOptions = computed(() => [
  { value: "id", label: "ID", title: "显示调用时实际填写的模型 ID" },
  { value: "name", label: "名称", title: "显示上游的模型名称（无名称的模型仍显示 ID）" },
]);

const hintText = computed(() => {
  const e = props.entry;
  if (ruleMode(e)) {
    return "规则方式：成员由上方规则自动同步；悬停标签点 ＋/－ 增删成员时会先确认并切换为手动方式。" +
      "也可以点标签复制模型 ID 写进规则。清单与「API 反代」页同源，并按账号管理里拖拽保存的平台顺序排列。";
  }
  return "手动方式：把下方模型标签拖到上方成员列表，或悬停标签点 ＋ 添加到列表末尾；已添加的置灰，悬停点 － 可移除。" +
    "清单与「API 反代」页同源，并按账号管理里拖拽保存的平台顺序排列。";
});

function modelLabel(m: { id: string; name?: string }): { text: string; isName: boolean } {
  return proxy.modelLabel({ id: m.id, name: m.name });
}

function memberForChip(e: Entry | null, refId: string, platform: string): EntryMember | null {
  if (!e) return null;
  const slash = String(refId).indexOf("/");
  const model = slash >= 0 ? String(refId).slice(slash + 1) : String(refId);
  return e.members.find((mb) => mb.label === refId || (mb.platform === platform && mb.model === model)) || null;
}

function chipInfo(m: { id: string; name?: string; rate?: number | null }, g: SourceGroup) {
  const refId = m.id;
  const rate = fmtRate(m.rate);
  const { text, isName } = modelLabel(m);
  const alt = isName ? `ID：${refId}` : (m.name && m.name !== m.id ? `名称：${m.name}` : "");
  const cur = props.entry;
  const member = memberForChip(cur, refId, g.platform);
  const added = Boolean(member);
  const rule = ruleMode(cur);
  const title = [
    alt,
    rate ? `消耗倍率 ${rate}` : "",
    added ? (rule ? "已在路由列表中，悬停可移除（将切换为手动方式）" : "已在路由列表中，悬停可移除")
      : (rule ? "悬停可添加到路由列表末尾（将切换为手动方式）" : "悬停可添加到路由列表末尾"),
    "点击复制模型 ID",
  ].filter(Boolean).join(" · ");
  const toggleTitle = added
    ? (rule ? "从路由列表移除（将切换为手动方式）" : "从路由列表移除")
    : (rule ? "添加到路由列表末尾（将切换为手动方式）" : "添加到路由列表末尾");
  return { refId, text, isName, rate, added, member, title, toggleTitle };
}

async function copyId(refId: string): Promise<void> {
  const ok = await copyText(refId);
  ui.toast(ok ? `已复制 ${refId}` : "复制失败", ok ? "ok" : "err");
}

function onChipDragStart(ev: DragEvent, refId: string): void {
  entryDrag.ref = refId;
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = "copy";
    ev.dataTransfer.setData("text/plain", refId);
  }
}

function onChipDragEnd(): void {
  entryDrag.ref = "";
}

function onToggle(info: ReturnType<typeof chipInfo>, g: SourceGroup): void {
  if (!props.entry) return;
  emit("toggle", { platform: g.platform, ref: info.refId, member: info.member, act: info.added ? "remove" : "add" });
}
</script>

<template>
  <div class="rt-drawer-palette">
    <div class="rt-drawer-sec-head">
      <h4><AppIcon name="sparkle" /> 模型库</h4>
      <span class="muted">{{ countText }}</span>
      <div class="rt-drawer-palette-tools">
        <SegToggle
          :model-value="proxy.modelMode"
          :options="modelOptions"
          aria-label="模型显示方式"
          @update:model-value="(v: string | number) => proxy.setModelMode(v === 'name' ? 'name' : 'id')"
        />
        <button type="button" class="btn btn-ghost btn-sm" @click="emit('reload-sources')">
          <AppIcon name="refresh" /> 刷新模型
        </button>
      </div>
    </div>
    <p class="muted rt-palette-hint">{{ hintText }}</p>
    <div class="rt-palette-search">
      <input v-model="kw" class="input" placeholder="搜索平台或模型…" autocomplete="off">
    </div>
    <div class="model-palette">
      <div v-if="!sources.length" class="muted">暂无模型信息。</div>
      <div v-else-if="!groups.length" class="muted" style="padding: 6px 0">未找到匹配「{{ kw.trim().toLowerCase() }}」的模型。</div>
      <template v-else>
        <div v-for="g in groups" :key="g.platform" class="palette-group">
          <div class="palette-head">
            <PlatformIcon :platform="g.platform" cls="" />
            <span class="palette-name">{{ g.label }}</span>
            <span :class="sourceMeta(g).badgeCls">{{ sourceMeta(g).badgeText }}</span>
            <span class="muted">{{ g.models.length }} 个</span>
            <span v-if="sourceMeta(g).meta" class="muted" :title="sourceMeta(g).meta">{{ sourceMeta(g).meta }}</span>
          </div>
          <div class="palette-chips">
            <span
              v-for="m in g.models"
              :key="m.id"
              class="model-chip palette-chip"
              :class="{ 'is-name': chipInfo(m, g).isName, 'is-added': chipInfo(m, g).added }"
              draggable="true"
              :data-ref="chipInfo(m, g).refId"
              :data-platform="g.platform"
              :data-model-full="m.id"
              :title="chipInfo(m, g).title"
              @dragstart="onChipDragStart($event, chipInfo(m, g).refId)"
              @dragend="onChipDragEnd"
              @click="copyId(chipInfo(m, g).refId)"
            >
              <span class="model-chip-label">{{ chipInfo(m, g).text }}<template v-if="chipInfo(m, g).rate"> <span class="model-rate">({{ chipInfo(m, g).rate }})</span></template></span>
              <span class="model-chip-actions">
                <button type="button" class="icon-btn chip-act" title="复制模型 ID" aria-label="复制模型 ID" draggable="false" @click.stop="copyId(chipInfo(m, g).refId)"><AppIcon name="copy" /></button>
                <button type="button" class="icon-btn chip-act" title="在测试台测试该模型" aria-label="在测试台测试该模型" draggable="false" @click.stop="proxy.openPlayground(m.id)"><AppIcon name="play" /></button>
                <button
                  v-if="entry"
                  type="button"
                  class="icon-btn chip-act chip-act-toggle"
                  :class="{ danger: chipInfo(m, g).added }"
                  :title="chipInfo(m, g).toggleTitle"
                  :aria-label="chipInfo(m, g).toggleTitle"
                  draggable="false"
                  @click.stop="onToggle(chipInfo(m, g), g)"
                ><AppIcon :name="chipInfo(m, g).added ? 'minus' : 'plus'" /></button>
              </span>
            </span>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>