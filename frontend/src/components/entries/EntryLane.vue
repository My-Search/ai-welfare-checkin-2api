<script setup lang="ts">
/** 聚合路由泳道卡：DOM 结构 / 类名与旧版 static/entries.js 的 renderLanes/paintLane 逐项对齐，
 *  请求点由 laneTokens 沿真实几何路径驱动。 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import { paintRail, paintTokens, releaseLaneTokens } from "@/composables/laneTokens";
import { aggregate, effortNote, ROUTING_MODES, ROUTING_NOTES, rateOf, stateLabel, type Entry, type Flow } from "@/utils/entryFlow";
import { clearEntryDrag, entryDrag } from "./entriesDrag";

const props = defineProps<{ entry: Entry; flows: Flow[]; selected: boolean }>();
const emit = defineEmits<{
  (e: "select", id: string): void;
  (e: "reorder-entry", fromId: string, toId: string, after: boolean): void;
  (e: "add-member", entryId: string, ref: string): void;
}>();

const el = ref<HTMLElement | null>(null);
const stacked = ref(false);
const dragging = ref(false);
const dropCls = ref<"" | "drop-into" | "drop-before" | "drop-after">("");

const cfgByKey = computed(() => new Map(props.entry.members.map((m, i) => [`${m.platform}/${m.model}`, { ...m, pos: i + 1 }])));

const agg = computed(() => {
  const a = aggregate(props.flows, props.entry.members.map((m) => ({ platform: m.platform, model: m.model, enabled: m.enabled })));
  a.members.forEach((m) => {
    const cfg = cfgByKey.value.get(`${m.platform}/${m.model}`);
    m.enabled = !cfg || cfg.enabled !== false;
    m.circuitOpen = Boolean(cfg && (cfg.availability || {}).state === "circuit_open");
    if (cfg) m.index = cfg.pos;
  });
  return a;
});

const tags = computed<Array<{ cls: string; title: string; text: string }>>(() => {
  const e = props.entry;
  const out: Array<{ cls: string; title: string; text: string }> = [];
  const mode = e.routing_mode || (e.sticky ? "sticky" : "ordered");
  if (mode !== "ordered") {
    out.push({ cls: `badge badge-routing badge-routing-${mode}`, title: ROUTING_NOTES[mode] || "", text: ROUTING_MODES[mode] || mode });
  }
  if (e.effort_mode && e.effort_mode !== "off" && e.reasoning_effort) {
    out.push({
      cls: "badge badge-effort",
      title: effortNote(e.effort_mode, e.reasoning_effort),
      text: e.reasoning_effort === "none" ? "无思考" : e.reasoning_effort,
    });
  }
  if (!e.enabled) out.push({ cls: "badge badge-off", title: "该入口模型已停用", text: "已停用" });
  return out;
});

const pills = computed<string[]>(() => {
  const a = agg.value;
  const out: string[] = [];
  if (a.running && a.oldest >= 1) out.push(`${a.oldest.toFixed(a.oldest < 10 ? 1 : 0)}s`);
  const doneAt = props.flows.filter((f) => f.state === "done").map((f) => f.ended || 0);
  const rate = rateOf(doneAt);
  if (rate) out.push(`${rate}/分`);
  return out;
});

const stateText = computed(() => stateLabel(agg.value, props.selected));
const srcText = computed(() => (agg.value.clients.length ? agg.value.clients.slice(0, 2).join(" / ") : "等待请求"));
const srcSub = computed(() => {
  const c = agg.value.clients;
  if (c.length) return c.length > 2 ? `${c.length} 个客户端` : "客户端";
  return props.entry.description || "暂无请求";
});
const entrySub = computed(() =>
  agg.value.running ? `入口模型 · ${agg.value.running} 并发` : `入口模型 · ${props.entry.members.length} 个成员`);

const branches = computed(() => {
  const rank = (m: { running: number; ok: number; failed: number }): number => (m.running ? 0 : m.ok ? 1 : m.failed ? 2 : 3);
  return agg.value.members.slice().sort((a, b) => rank(a) - rank(b)).map((m) => {
    const key = `${m.platform}/${m.model}`;
    const counts: Array<{ cls: string; n: number }> = [];
    if (m.running) counts.push({ cls: "run", n: m.running });
    if (m.ok) counts.push({ cls: "ok", n: m.ok });
    if (m.failed) counts.push({ cls: "err", n: m.failed });
    const mTags: Array<{ cls: string; text: string }> = [];
    if (m.circuitOpen) mTags.push({ cls: "circuit", text: "熔断中" });
    else if (m.overloaded) mTags.push({ cls: "overload", text: "并发满" });
    else if (m.sticky) mTags.push({ cls: "sticky", text: "首选" });
    else if (m.fallback) mTags.push({ cls: "fallback", text: "回退" });
    if (m.enabled === false) mTags.push({ cls: "off", text: "停用" });
    const linkState = m.running ? "running" : m.ok ? "done" : m.failed ? "failed" : "idle";
    return {
      key, platform: m.platform, model: m.model || "直连", index: m.index,
      state: m.state || "", linkState, enabled: m.enabled !== false, counts, tags: mTags,
      title: `${key}${m.enabled === false ? " · 已停用" : ""}`,
    };
  });
});

/* ---------- 绘制 / 动画 ---------- */
async function repaint(): Promise<void> {
  await nextTick();
  const lane = el.value;
  if (!lane) return;
  paintRail(lane);
  stacked.value = lane.classList.contains("stacked");
  paintTokens(lane, props.flows);
}
function onResize(): void { void repaint(); }

watch(() => props.flows, () => { void repaint(); });
watch(() => props.entry.members.map((m) => `${m.id}:${m.enabled}:${m.availability?.state || ""}`).join(","), () => { void repaint(); });
watch(() => props.selected, () => { void repaint(); });

onMounted(() => {
  void repaint();
  window.addEventListener("resize", onResize);
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", onResize);
  releaseLaneTokens(el.value);
});

/* ---------- 交互：点击打开配置 / 拖拽排序 / 拖入模型加成员 ---------- */
function onKeydown(ev: KeyboardEvent): void {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  ev.preventDefault();
  emit("select", props.entry.id);
}

function laneAfter(ev: DragEvent): boolean {
  const lanes = [...document.querySelectorAll<HTMLElement>("#rt-lanes .rt-lane")];
  const a = lanes[0];
  const b = lanes[1];
  const sideBySide = Boolean(a && b && Math.abs(a.getBoundingClientRect().top - b.getBoundingClientRect().top) < 2);
  const wrap = document.getElementById("rt-lanes");
  if (wrap) wrap.classList.toggle("side-by-side", sideBySide);
  const rect = el.value!.getBoundingClientRect();
  return sideBySide
    ? ev.clientX > rect.left + rect.width / 2
    : ev.clientY > rect.top + rect.height / 2;
}

function onDragStart(ev: DragEvent): void {
  entryDrag.entryId = props.entry.id;
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", `entry:${props.entry.id}`);
  }
  dragging.value = true;
}

function onDragEnd(): void {
  dragging.value = false;
  dropCls.value = "";
  if (entryDrag.entryId === props.entry.id) clearEntryDrag();
}

function onDragOver(ev: DragEvent): void {
  if (!ev.dataTransfer || !ev.dataTransfer.types.includes("text/plain")) return;
  ev.preventDefault();
  if (entryDrag.entryId) {
    ev.dataTransfer.dropEffect = "move";
    const after = laneAfter(ev);
    dropCls.value = after ? "drop-after" : "drop-before";
  } else {
    ev.dataTransfer.dropEffect = "copy";
    dropCls.value = "drop-into";
  }
}

function onDragLeave(): void {
  dropCls.value = "";
}

function onDrop(ev: DragEvent): void {
  ev.preventDefault();
  const wasAfter = dropCls.value === "drop-after";
  dropCls.value = "";
  if (entryDrag.entryId) {
    const from = entryDrag.entryId;
    clearEntryDrag();
    if (from !== props.entry.id) emit("reorder-entry", from, props.entry.id, wasAfter);
    return;
  }
  const ref = ev.dataTransfer?.getData("text/plain") || "";
  if (ref && !ref.startsWith("entry:") && !ref.startsWith("member:")) emit("add-member", props.entry.id, ref);
}
</script>

<template>
  <div
    ref="el"
    class="rt-lane"
    :class="[{ active: selected, off: !entry.enabled, stacked, dragging }, dropCls]"
    :data-entry="entry.id"
    :data-state="agg.state"
    draggable="true"
    tabindex="0"
    role="button"
    :aria-label="`入口模型 ${entry.name}，点击在右侧面板配置`"
    @click="emit('select', entry.id)"
    @keydown="onKeydown"
    @dragstart="onDragStart"
    @dragend="onDragEnd"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <div class="rt-lane-top">
      <span class="rt-lane-grip" title="拖动排序">≡</span>
      <span class="rt-lane-name">{{ entry.name }}</span>
      <span class="rt-lane-tags">
        <span v-for="t in tags" :key="t.cls" :class="t.cls" :title="t.title">{{ t.text }}</span>
      </span>
      <span class="rt-lane-pills">
        <span v-for="p in pills" :key="p" class="rt-pill">{{ p }}</span>
      </span>
      <span class="rt-lane-state" :class="{ selected: selected && agg.state === 'idle' }">{{ stateText }}</span>
      <span class="rt-lane-cfg" aria-hidden="true"><AppIcon name="cog" /><span>配置</span></span>
    </div>
    <div class="rt-lane-body">
      <div class="rt-node rt-node-src">
        <b class="rt-src-name"><span class="rt-node-icon"><AppIcon name="desktop" /></span><span class="rt-src-text">{{ srcText }}</span></b>
        <small class="rt-src-sub">{{ srcSub }}</small>
      </div>
      <div class="rt-link rt-link-1" :data-key="`0|${agg.state}`" :data-state="agg.state"><i class="rt-arrow"></i></div>
      <div class="rt-node rt-node-entry">
        <b class="rt-entry-name"><span class="rt-node-icon"><AppIcon name="gateway" /></span><span class="rt-entry-text">{{ entry.name }}</span></b>
        <small class="rt-entry-sub">{{ entrySub }}</small>
      </div>
      <div class="rt-link rt-link-2" :data-key="`0|${agg.state}`" :data-state="agg.state"><i class="rt-arrow"></i></div>
      <div class="rt-fan">
        <ol class="rt-branches">
          <li v-if="!branches.length" class="rt-lane-empty">还没有成员，点击此泳道在右侧配置添加</li>
          <li
            v-for="m in branches"
            :key="m.key"
            class="rt-branch"
            :data-key="m.key"
            :data-state="m.state"
          >
            <span class="rt-branch-link" :data-key="`0|${m.linkState}`" :data-state="m.linkState"><i class="rt-arrow"></i></span>
            <span class="rt-lane-mem" :data-state="m.state" :class="{ off: !m.enabled }" :title="m.title">
              <span class="rt-lane-mem-idx">{{ m.index }}</span>
              <span class="rt-mem-icon"><PlatformIcon :platform="m.platform" cls="" /></span>
              <code>{{ m.model }}</code>
              <span class="rt-mem-counts">
                <span v-for="c in m.counts" :key="c.cls" class="rt-mem-count" :class="c.cls">{{ c.n }}</span>
              </span>
              <span class="rt-mem-tags">
                <i v-for="t in m.tags" :key="t.cls" class="rt-mem-tag" :class="t.cls">{{ t.text }}</i>
              </span>
            </span>
          </li>
        </ol>
      </div>
      <div class="rt-tokens"><i class="rt-rail" hidden></i></div>
    </div>
  </div>
</template>