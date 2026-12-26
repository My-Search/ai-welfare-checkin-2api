<script setup lang="ts">
/** 聚合路由页：实时流向视图（入口泳道 + 直连临时卡片）+ 右侧配置抽屉 + 新建入口模型弹窗。
 *  页面骨架 / 类名与旧版 templates/entries.html 对齐，逻辑对齐 static/entries.js。 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import DirectFlowCard from "@/components/entries/DirectFlowCard.vue";
import EntryDrawer from "@/components/entries/EntryDrawer.vue";
import EntryLane from "@/components/entries/EntryLane.vue";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";
import type { Entry, EntryMember, Flow, SourceGroup } from "@/utils/entryFlow";

const ui = useUiStore();
const platformStore = usePlatformStore();

const entries = ref<Entry[]>([]);
const sources = ref<SourceGroup[]>([]);
const loading = ref(true);
const liveConnected = ref(false);
const selectedId = ref("");
const drawerOpen = ref(false);

const selectedEntry = computed<Entry | null>(() => entries.value.find((e) => e.id === selectedId.value) || null);

/* ============================================================ 数据加载 */
let sourcesLoaded = false;

async function load(forceSources = false): Promise<void> {
  try {
    const res = await http.get<{ entries?: Entry[]; sources?: SourceGroup[] }>(`/api/entries${forceSources ? "?refresh=1" : ""}`);
    entries.value = res.entries || [];
    if (!sourcesLoaded || forceSources) {
      sources.value = res.sources || [];
      sourcesLoaded = true;
    }
    if (selectedId.value && !entries.value.some((e) => e.id === selectedId.value)) {
      selectedId.value = "";
      closeDrawer();
    }
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    loading.value = false;
  }
}

async function reloadSources(): Promise<void> {
  const hasData = sources.value.length > 0;
  if (hasData) ui.toast("正在拉取上游模型…");
  try {
    await load(true);
    ui.toast("模型清单已刷新", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ============================================================ 右侧抽屉 */
function openDrawer(): void {
  drawerOpen.value = true;
  document.body.classList.add("rt-drawer-open");
}

function closeDrawer(): void {
  drawerOpen.value = false;
  selectedId.value = "";
  document.body.classList.remove("rt-drawer-open");
}

function select(id: string): void {
  if (!id) return;
  selectedId.value = id;
  openDrawer();
  refreshAvailabilitySoon(id);
}

function onKeydown(ev: KeyboardEvent): void {
  if (ev.key !== "Escape") return;
  if (createOpen.value) return;
  if (drawerOpen.value) {
    ev.preventDefault();
    closeDrawer();
  }
}

function updateEntry(entry: Entry): void {
  const i = entries.value.findIndex((e) => e.id === entry.id);
  if (i >= 0) entries.value.splice(i, 1, entry);
}

function onDeleted(): void {
  closeDrawer();
  void load();
}

/* ============================================================ 成员统计 / 可用性低频刷新 */
const statsAt = new Map<string, number>();
const statsTimers = new Map<string, number>();
const availAt = new Map<string, number>();
const availTimers = new Map<string, number>();

function refreshStatsSoon(entryId: string): void {
  if (!entryId) return;
  const now = Date.now();
  const wait = Math.max(0, 1200 - (now - (statsAt.get(entryId) || 0)));
  const prev = statsTimers.get(entryId);
  if (prev) window.clearTimeout(prev);
  const timer = window.setTimeout(async () => {
    statsAt.set(entryId, Date.now());
    try {
      const res = await http.get<{ stats?: Record<string, any>; availability?: Record<string, any> }>(`/api/entries/${entryId}/stats`);
      const entry = entries.value.find((x) => x.id === entryId);
      if (!entry) return;
      for (const m of entry.members) {
        if (res.stats && res.stats[m.id]) m.stats = res.stats[m.id];
        if (res.availability && res.availability[m.platform]) m.availability = res.availability[m.platform];
      }
    } catch { /* 统计刷新失败不影响页面 */ }
  }, wait);
  statsTimers.set(entryId, timer);
}

function refreshAvailabilitySoon(entryId: string): void {
  if (!entryId) return;
  const now = Date.now();
  if (now - (availAt.get(entryId) || 0) < 10000) return;
  const prev = availTimers.get(entryId);
  if (prev) window.clearTimeout(prev);
  const timer = window.setTimeout(async () => {
    availAt.set(entryId, Date.now());
    try {
      const res = await http.get<{ availability?: Record<string, any> }>(`/api/entries/${entryId}/stats`);
      const entry = entries.value.find((x) => x.id === entryId);
      if (!entry) return;
      for (const m of entry.members) {
        if (res.availability && res.availability[m.platform]) m.availability = res.availability[m.platform];
      }
    } catch { /* 状态刷新失败不影响页面 */ }
  }, 1000);
  availTimers.set(entryId, timer);
}

/* ============================================================ 实时流向（SSE） */
const laneFlows = reactive<Record<string, Flow[]>>({});
const laneRecs = new Map<string, { flows: Map<string, Flow> }>();

/** 与后端 flow._ACTIVE_MAX_AGE 同口径：running flow 超过该时长视为被遗弃，前端自清兜底。 */
const STALE_FLOW_SECONDS = 900;

function pruneRec(rec: { flows: Map<string, Flow> }): boolean {
  const now = Date.now() / 1000;
  let changed = false;
  for (const [fid, f] of [...rec.flows.entries()]) {
    if (f.state === "running" && now - (f.started || now) > STALE_FLOW_SECONDS) {
      rec.flows.delete(fid);
      changed = true;
    }
  }
  return changed;
}

function pruneStaleFlows(): void {
  for (const [eid, rec] of laneRecs.entries()) {
    if (pruneRec(rec)) syncLane(eid);
  }
  for (const [key, rec] of [...cardRecs.entries()]) {
    if (!pruneRec(rec)) continue;
    if (!rec.flows.size) dropDirect(key);
    else syncCard(rec);
  }
}

function syncLane(id: string): void {
  const rec = laneRecs.get(id);
  if (rec) laneFlows[id] = [...rec.flows.values()];
}

function upsertLaneFlow(f: Flow): void {
  const id = String(f.entry_id || "");
  if (!id) return;
  let rec = laneRecs.get(id);
  if (!rec) { rec = { flows: new Map() }; laneRecs.set(id, rec); }
  rec.flows.set(f.id, f);
  if (f.state === "done" || f.state === "failed") {
    refreshStatsSoon(id);
    window.setTimeout(() => {
      const r = laneRecs.get(id);
      if (r && r.flows.get(f.id) === f) {
        r.flows.delete(f.id);
        syncLane(id);
      }
    }, 3200);
  }
  syncLane(id);
}

interface DirectCard { key: string; flows: Flow[]; leaving: boolean }
interface CardRec { key: string; flows: Map<string, Flow>; card: DirectCard }
const cards = reactive<DirectCard[]>([]);
const cardRecs = new Map<string, CardRec>();

function syncCard(rec: CardRec): void {
  rec.card.flows = [...rec.flows.values()];
}

function trimDirect(): void {
  if (cardRecs.size <= 4) return;
  for (const [key, rec] of [...cardRecs.entries()]) {
    if (cardRecs.size <= 4) break;
    if (![...rec.flows.values()].some((f) => f.state === "running")) dropDirect(key);
  }
}

function dropDirect(key: string): void {
  const rec = cardRecs.get(key);
  if (!rec) return;
  cardRecs.delete(key);
  const card = rec.card;
  card.leaving = true;
  window.setTimeout(() => {
    const i = cards.indexOf(card);
    if (i >= 0) cards.splice(i, 1);
  }, 420);
}

function upsertDirect(f: Flow): void {
  const key = `${f.platform || ""}/${f.member_model || f.model || ""}`;
  let rec = cardRecs.get(key);
  if (!rec) {
    const card = reactive<DirectCard>({ key, flows: [], leaving: false });
    rec = { key, flows: new Map(), card };
    cardRecs.set(key, rec);
    cards.push(card);
    trimDirect();
  }
  rec.flows.set(f.id, f);
  if (f.state === "done" || f.state === "failed") {
    const r = rec;
    window.setTimeout(() => {
      if (r.flows.get(f.id) === f) r.flows.delete(f.id);
      if (!r.flows.size) dropDirect(key);
      else syncCard(r);
    }, 2600);
  }
  syncCard(rec);
}

function removeFlow(id: string): void {
  for (const [eid, rec] of laneRecs.entries()) {
    if (rec.flows.delete(id)) syncLane(eid);
  }
  for (const [key, rec] of [...cardRecs.entries()]) {
    if (rec.flows.delete(id)) {
      if (!rec.flows.size) dropDirect(key);
      else syncCard(rec);
    }
  }
}

/** 断线重连后的 snapshot 是权威状态：不在快照里的旧 flow 必须剔除，
 *  否则后端已回收/已收尾的幽灵 flow 会一直留在页面里虚增「并发」。 */
function applySnapshot(flows: Flow[]): void {
  const now = Date.now() / 1000;
  const valid = flows.filter(
    (f) => !(f.state === "running" && now - (f.started || now) > STALE_FLOW_SECONDS),
  );
  const ids = new Set(valid.map((f) => f.id));
  for (const [eid, rec] of laneRecs.entries()) {
    let changed = false;
    for (const fid of [...rec.flows.keys()]) {
      if (!ids.has(fid)) { rec.flows.delete(fid); changed = true; }
    }
    if (changed) syncLane(eid);
  }
  for (const [key, rec] of [...cardRecs.entries()]) {
    for (const fid of [...rec.flows.keys()]) {
      if (!ids.has(fid)) rec.flows.delete(fid);
    }
    if (!rec.flows.size) dropDirect(key);
    else syncCard(rec);
  }
  valid.forEach(routeFlow);
}

function routeFlow(f: Flow): void {
  if (!f || !f.id) return;
  if (f.mode === "entry" && f.entry_id) upsertLaneFlow(f);
  else upsertDirect(f);
}

let es: EventSource | null = null;

function connectFlow(): void {
  if (es) return;
  es = new EventSource("/api/entries/flow/stream");
  es.onopen = () => { liveConnected.value = true; };
  es.onerror = () => { liveConnected.value = false; };
  es.addEventListener("snapshot", (ev) => {
    try {
      const data = JSON.parse((ev as MessageEvent).data) as { flows?: Flow[] };
      applySnapshot(data.flows || []);
    } catch { /* 忽略坏帧 */ }
  });
  es.addEventListener("flow", (ev) => {
    try {
      pruneStaleFlows();
      routeFlow(JSON.parse((ev as MessageEvent).data) as Flow);
    } catch { /* 忽略坏帧 */ }
  });
  es.addEventListener("remove", (ev) => {
    try { removeFlow(String((JSON.parse((ev as MessageEvent).data) as { id?: string }).id || "")); } catch { /* 忽略坏帧 */ }
  });
}

/* ============================================================ 入口 / 成员操作 */
async function reorderEntry(fromId: string, toId: string, after: boolean): Promise<void> {
  if (!fromId || fromId === toId) return;
  const ids = entries.value.map((e) => e.id).filter((x) => x !== fromId);
  let at = ids.indexOf(toId);
  if (at < 0) at = ids.length - 1;
  ids.splice(after ? at + 1 : at, 0, fromId);
  try {
    await http.post("/api/entries/reorder", { ids });
    await load();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function addMembers(eid: string, refs: string[], opts: { before?: string; after?: boolean } = {}): Promise<void> {
  const cur = entries.value.find((e) => e.id === eid);
  if (cur && (cur.member_mode || "manual") === "rule") {
    ui.toast("规则方式下成员由同步自动维护；如需手动添加请先切换到手动方式", "warn");
    return;
  }
  try {
    const res = await http.post<{ added?: string[]; skipped?: string[] }>(`/api/entries/${eid}/members`, {
      members: refs.map((ref) => ({ ref })),
    });
    if (res.added && res.added.length) ui.toast(`已加入 ${res.added.join("、")}`, "ok");
    if (res.skipped && res.skipped.length) ui.toast(`已存在，跳过 ${res.skipped.join("、")}`, "warn");
    await load();
    if ((opts.before || opts.after) && res.added && res.added.length) {
      const entry = entries.value.find((e) => e.id === eid);
      const added = entry?.members.find((m) => res.added!.includes(m.label));
      if (entry && added) await reorderMember(entry, added.id, opts.before || "", !!opts.after);
    }
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function reorderMember(e: Entry, fromId: string, toId: string, after: boolean): Promise<void> {
  if (fromId === toId) return;
  const ids = e.members.map((m) => m.id).filter((x) => x !== fromId);
  let at = ids.indexOf(toId);
  if (at < 0) at = ids.length - 1;
  ids.splice(after ? at + 1 : at, 0, fromId);
  try {
    await http.post(`/api/entries/${e.id}/members/reorder`, { ids });
    await load();
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function onLaneAddMember(entryId: string, refId: string): Promise<void> {
  await addMembers(entryId, [refId]);
}

async function onToggleChip(p: { platform: string; ref: string; member: EntryMember | null; act: "add" | "remove" }): Promise<void> {
  const e = selectedEntry.value;
  if (!e) return;
  if ((e.member_mode || "manual") === "rule") {
    const verb = p.act === "remove" ? "移除" : "添加";
    const ok = await ui.confirm({
      message: `「${e.name}」当前为规则方式，成员由规则自动同步。\n\n手动${verb}成员会切换为「手动」方式（之后规则不再自动同步成员），是否继续？`,
      confirmText: "继续",
    });
    if (!ok) return;
    try {
      const res = await http.patch<{ entry: Entry }>(`/api/entries/${e.id}`, { member_mode: "manual" });
      updateEntry(res.entry);
    } catch (err) {
      ui.toast((err as Error).message, "err");
      return;
    }
  }
  if (p.act === "remove") {
    const cur = entries.value.find((x) => x.id === e.id);
    const member = p.member || cur?.members.find((m) => m.id === p.member?.id);
    if (!member) return;
    try {
      await http.del(`/api/entries/${e.id}/members/${member.id}`);
      ui.toast(`已移除 ${member.model}`, "ok");
      await load();
    } catch (err) {
      ui.toast((err as Error).message, "err");
    }
    return;
  }
  await addMembers(e.id, [p.ref]);
}

/* ============================================================ 新建入口模型 */
const createOpen = ref(false);
const createForm = reactive({ name: "", description: "", routing_mode: "ordered" });

function openCreate(): void {
  createForm.name = "";
  createForm.description = "";
  createForm.routing_mode = "ordered";
  createOpen.value = true;
}

async function saveCreate(): Promise<void> {
  const name = createForm.name.trim();
  if (!name) { ui.toast("请填写对外模型名", "err"); return; }
  try {
    const res = await http.post<{ entry: Entry }>("/api/entries", {
      name,
      description: createForm.description.trim(),
      routing_mode: createForm.routing_mode,
    });
    selectedId.value = res.entry.id;
    createOpen.value = false;
    ui.toast("入口模型已创建", "ok");
    await load();
    openDrawer();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ============================================================ 生命周期 */
onMounted(() => {
  document.addEventListener("keydown", onKeydown);
  void platformStore.ensure();
  void load();
  connectFlow();
});

onBeforeUnmount(() => {
  document.removeEventListener("keydown", onKeydown);
  es?.close();
  es = null;
  for (const t of statsTimers.values()) window.clearTimeout(t);
  for (const t of availTimers.values()) window.clearTimeout(t);
  document.body.classList.remove("rt-drawer-open");
});
</script>

<template>
  <div class="page-head">
    <h2 class="rt-page-title">聚合路由<span class="rt-livedot" :class="{ on: liveConnected }" title="实时连接状态"></span></h2>
    <div class="page-actions">
      <button class="btn btn-ghost" type="button" @click="load()"><AppIcon name="refresh" /> 刷新</button>
      <button class="btn btn-primary" type="button" @click="openCreate"><AppIcon name="plus" /> 新建入口模型</button>
    </div>
  </div>

  <div class="card rt-card rt-flowcard">
    <div class="rt-head">
      <h3><AppIcon name="zap" /> 聚合路由视图</h3>
      <span class="rt-count">{{ entries.length ? `${entries.length} 个入口模型` : "" }}</span>
      <span class="rt-config-hint muted"><AppIcon name="pencil" /> 点击任意路由，在右侧面板配置</span>
      <div class="rt-legend">
        <span><i class="req"></i>请求 →</span>
        <span><i class="ok"></i>响应成功 ←</span>
        <span><i class="err"></i>响应失败 ←</span>
      </div>
    </div>
    <div id="rt-stage" class="rt-stage">
      <div id="rt-lanes" class="rt-lanes">
        <div v-if="loading && !entries.length" class="rt-idle muted">加载中…</div>
        <div v-else-if="!entries.length" class="rt-idle muted">还没有入口模型。点右上角「新建入口模型」，点击任意泳道即可在右侧面板配置成员与路由方式。</div>
        <EntryLane
          v-for="e in entries"
          :key="e.id"
          :entry="e"
          :flows="laneFlows[e.id] || []"
          :selected="e.id === selectedId"
          @select="select"
          @reorder-entry="reorderEntry"
          @add-member="onLaneAddMember"
        />
      </div>
      <div id="rt-transient" class="rt-transient">
        <DirectFlowCard
          v-for="c in cards"
          :key="c.key"
          :card-key="c.key"
          :flows="c.flows"
          :leaving="c.leaving"
        />
      </div>
    </div>
  </div>

  <!-- 右侧配置抽屉 -->
  <EntryDrawer
    :open="drawerOpen"
    :entry="selectedEntry"
    :sources="sources"
    :reload="load"
    @close="closeDrawer"
    @updated="updateEntry"
    @deleted="onDeleted"
    @reload-sources="reloadSources"
    @toggle-chip="onToggleChip"
  />

  <!-- 新建入口模型弹窗 -->
  <AppModal v-model:open="createOpen" title="新建入口模型" size="sm">
    <label class="field-label">对外模型名</label>
    <input v-model="createForm.name" class="input" maxlength="64" placeholder="例如：gpt-4o / my-best-model" @keydown.enter="saveCreate">
    <div class="user-modal-hint">客户端在 <code>model</code> 字段填这个名字即可。不能含 <code>/</code>（含 <code>/</code> 会被当作平台前缀直连）。</div>
    <label class="field-label" style="margin-top: 12px">说明（可选）</label>
    <input v-model="createForm.description" class="input" maxlength="200" placeholder="例如：主力模型，先 WorkBuddy 后 Trae">
    <label class="field-label" style="margin-top: 12px">路由方式</label>
    <select v-model="createForm.routing_mode" class="input input-select" style="width: 100%">
      <option value="ordered">顺序（从第一个成员开始，失败换下一个）</option>
      <option value="sticky">粘性（同一会话固定成员，权重越大越易命中）</option>
    </select>
    <div class="user-modal-hint">顺序：严格按成员顺序从上到下尝试，某个成员全部账号失败才换下一个（权重不影响顺序）。粘性：同一会话固定先用同一个成员（加权一致性哈希，命中上游 prompt cache），失败仍会回退。两种方式失败后都会继续尝试其余成员。</div>
    <button class="btn btn-primary" style="margin-top: 14px; width: 100%" type="button" @click="saveCreate">创建</button>
  </AppModal>
</template>