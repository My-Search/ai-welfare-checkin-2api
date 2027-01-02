<script setup lang="ts">
/** 聚合路由：右侧配置抽屉（入口模型自动保存、路由/成员/思考强度、规则同步、成员测活与拖拽、模型库）。
 *  DOM 结构 / 类名与旧版 static/entries.js 的 renderDetail / memberRow / rulesRow / effortRow / routingRow 对齐。 */
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import TipIcon from "@/components/common/TipIcon.vue";
import { usePlatformStore } from "@/stores/platform";
import { useProxyStore } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import {
  EFFORT_LABELS, EFFORT_LEVELS, MEMBER_MODES, MEMBER_MODE_NOTE, MEMBER_ONE_TEST_TIP, MEMBER_TEST_TIP,
  ROUTING_MODES, ROUTING_NOTES, effortNote,
  type Entry, type EntryMember, type MemberTestResult, type SourceGroup, } from "@/utils/entryFlow";
import { fmtDateTime, fmtRate } from "@/utils/format";
import EntriesPalette from "./EntriesPalette.vue";
import { entryDrag } from "./entriesDrag";

const props = defineProps<{
  open: boolean;
  entry: Entry | null;
  sources: SourceGroup[];
  reload: () => Promise<void>;
}>();
const emit = defineEmits<{
  (e: "close"): void;
  (e: "updated", entry: Entry): void;
  (e: "deleted"): void;
  (e: "reload-sources"): void;
  (e: "toggle-chip", payload: { platform: string; ref: string; member: EntryMember | null; act: "add" | "remove" }): void;
}>();

const ui = useUiStore();
const platformStore = usePlatformStore();
const proxy = useProxyStore();

const bodyEl = ref<HTMLElement | null>(null);
const nameDraft = ref("");
const descDraft = ref("");
const ruleDraft = ref<string | null>(null);
const effortMode = ref("off");
const effortLevel = ref("");
const ruleSaving = ref(false);
const testingAll = ref(false);
const testingOne = reactive(new Set<string>());
const tests = reactive<Record<string, MemberTestResult | null>>({});
const draggingMember = ref("");
const memDrop = reactive({ id: "", after: false });
const listDrop = ref(false);
const addPlatform = ref("");
const addModel = ref("");

const autosave = reactive({ state: "", text: "" });
let savedFade = 0;
let detailSeq = 0;
let detailApplied = 0;
let nameTimer = 0;

const ruleMode = computed(() => (props.entry?.member_mode || "manual") === "rule");
const routingMode = computed(() => props.entry?.routing_mode || (props.entry?.sticky ? "sticky" : "ordered"));
const routingTip = computed(() => ROUTING_NOTES[routingMode.value] || "");
const nameTip = computed(() => `客户端把 model 填成「${props.entry?.name || ""}」即可路由到这里；填 平台/模型 则直连该平台。`);
const ruleText = computed(() => (ruleDraft.value !== null ? ruleDraft.value : (props.entry?.member_rules || "")));
const ruleLast = computed(() => {
  const e = props.entry;
  if (!e) return "";
  return e.last_synced_at
    ? `上次同步 ${fmtDateTime(e.last_synced_at)}${e.last_sync_summary ? ` · ${e.last_sync_summary}` : ""}`
    : "尚未同步";
});
const RULE_NOTE = "每行一条；平台/模型两侧支持 * 通配（如 workbuddy/*、*/glm-*）；" +
  "不写 / 时按关键字匹配平台名或模型名（如 kimi 命中所有 kimi 模型，" +
  "workbuddy 命中该平台全部模型）；# 开头为注释。" +
  "规则是成员的唯一来源：保存并同步会加入命中的模型、移除不再命中的成员；" +
  "规则为空会清空全部成员。" +
  "成员顺序按「账号管理」里拖拽保存的平台顺序排列，同平台按规则行序与模型清单顺序。" +
  "目录拉取失败只影响新增，不会留下不符合规则的成员。";
const EFFORT_MODE_TIP = "不覆盖：请求里的 reasoning_effort 原样透传。" +
  "强制覆盖：一律用下面的档位，忽略请求传的强度。" +
  "仅补齐：请求没传才用下面的档位，显式指定的保留。";
const effortNoteText = computed(() => effortNote(effortMode.value, effortLevel.value));

const effortModeOptions = [
  { value: "off", label: "不覆盖（跟随请求）" },
  { value: "force", label: "强制覆盖（忽略请求）" },
  { value: "fill", label: "仅补齐（请求没传时才用）" },
];
const effortLevelOptions = computed(() => [
  { value: "", label: "未配置" },
  ...EFFORT_LEVELS.map((v) => ({ value: v as string, label: EFFORT_LABELS[v] || v })),
]);

/* ---------- 标记自动保存状态 ---------- */
function setAutosave(state: string, msg = ""): void {
  window.clearTimeout(savedFade);
  autosave.state = state;
  autosave.text = state === "saving" ? "保存中…"
    : state === "dirty" ? "待保存…"
    : state === "err" ? (msg || "保存失败")
    : state === "saved" ? "已自动保存"
    : "";
  if (state === "saved") {
    savedFade = window.setTimeout(() => {
      if (autosave.state === "saved") { autosave.text = ""; autosave.state = ""; }
    }, 1600);
  }
}

async function submitDetail(patch: Record<string, unknown>): Promise<void> {
  const e = props.entry;
  if (!e) return;
  const seq = ++detailSeq;
  setAutosave("saving");
  try {
    const res = await http.patch<{ entry: Entry }>(`/api/entries/${e.id}`, patch);
    if (seq >= detailApplied) {
      detailApplied = seq;
      emit("updated", res.entry);
    }
    if (props.entry?.id === e.id && seq === detailSeq) setAutosave("saved");
  } catch (err) {
    if (props.entry?.id === e.id && seq === detailSeq) setAutosave("err", (err as Error).message);
    throw err;
  }
}

/* ---------- 入口切换时重置草稿 ---------- */
function resetForEntry(): void {
  const e = props.entry;
  nameDraft.value = e?.name || "";
  descDraft.value = e?.description || "";
  ruleDraft.value = null;
  effortMode.value = e?.effort_mode || "off";
  effortLevel.value = e?.reasoning_effort || "";
  ruleSaving.value = false;
  testingAll.value = false;
  testingOne.clear();
  for (const k of Object.keys(tests)) delete tests[k];
  window.clearTimeout(savedFade);
  window.clearTimeout(nameTimer);
  autosave.state = "";
  autosave.text = "";
  detailSeq = 0;
  detailApplied = 0;
  draggingMember.value = "";
  memDrop.id = "";
  memDrop.after = false;
  listDrop.value = false;
  addPlatform.value = props.sources.find((g) => (g.models || []).length)?.platform || "";
  addModel.value = "";
}

watch(() => props.entry?.id, resetForEntry, { immediate: true });
watch(() => props.open, (v) => {
  if (v) {
    setAutosave("");
    void nextTick(() => { if (bodyEl.value) bodyEl.value.scrollTop = 0; });
  }
});
watch(() => props.sources, () => {
  if (!props.sources.some((g) => g.platform === addPlatform.value)) {
    addPlatform.value = props.sources.find((g) => (g.models || []).length)?.platform || "";
  }
}, { deep: false });

onBeforeUnmount(() => { window.clearTimeout(savedFade); window.clearTimeout(nameTimer); });

/* ---------- 名称 / 说明 自动保存 ---------- */
function onNameInput(ev: Event): void {
  nameDraft.value = (ev.target as HTMLInputElement).value;
  setAutosave("dirty");
  window.clearTimeout(nameTimer);
  nameTimer = window.setTimeout(() => { void commitName(); }, 600);
}
async function commitName(): Promise<void> {
  window.clearTimeout(nameTimer);
  const e = props.entry;
  if (!e) return;
  const value = nameDraft.value.trim();
  if (value === (e.name || "")) return;
  try {
    await submitDetail({ name: value });
    nameDraft.value = value;
  } catch {
    nameDraft.value = e.name || "";
  }
}
function onNameEnter(): void {
  void commitName();
  (document.activeElement as HTMLElement | null)?.blur();
}

function onDescInput(ev: Event): void {
  descDraft.value = (ev.target as HTMLInputElement).value;
  setAutosave("dirty");
  window.clearTimeout(nameTimer);
  nameTimer = window.setTimeout(() => { void commitDesc(); }, 600);
}
async function commitDesc(): Promise<void> {
  window.clearTimeout(nameTimer);
  const e = props.entry;
  if (!e) return;
  const value = descDraft.value.trim();
  if (value === (e.description || "")) return;
  try { await submitDetail({ description: value }); descDraft.value = value; } catch { /* 已显示失败 */ }
}
function onDescEnter(): void {
  void commitDesc();
  (document.activeElement as HTMLElement | null)?.blur();
}

function onEnabledChange(ev: Event): void {
  const e = props.entry;
  const el = ev.target as HTMLInputElement;
  if (!e) return;
  submitDetail({ enabled: el.checked }).catch(() => { el.checked = Boolean(e.enabled); });
}

/* ---------- 路由方式 / 成员方式 / 思考强度 ---------- */
function onRoutingChange(ev: Event): void {
  const e = props.entry;
  if (!e) return;
  const mode = (ev.target as HTMLSelectElement).value;
  submitDetail({ routing_mode: mode }).catch(() => {
    (ev.target as HTMLSelectElement).value = e.routing_mode || "ordered";
  });
}

function onMemberModeChange(ev: Event): void {
  const e = props.entry;
  const sel = ev.target as HTMLSelectElement;
  if (!e) return;
  const next = sel.value;
  if (next === "rule" && !(e.member_rules || "").trim() && ruleDraft.value === null && e.members.length) {
    ruleDraft.value = e.members.map((m) => `${m.platform}/${m.model}`).join("\n");
  }
  submitDetail({ member_mode: next }).catch(() => { sel.value = e.member_mode || "manual"; });
}

function onEffortModeChange(ev: Event): void {
  const sel = ev.target as HTMLSelectElement;
  effortMode.value = sel.value;
  if (sel.value !== "off" && !effortLevel.value) effortLevel.value = "medium";
  void commitEffort();
}
function onEffortLevelChange(ev: Event): void {
  effortLevel.value = (ev.target as HTMLSelectElement).value;
  void commitEffort();
}
async function commitEffort(): Promise<void> {
  const e = props.entry;
  if (!e) return;
  const patch = { effort_mode: effortMode.value, reasoning_effort: effortLevel.value };
  if (patch.effort_mode === (e.effort_mode || "off") && patch.reasoning_effort === (e.reasoning_effort || "")) return;
  try { await submitDetail(patch); } catch { /* 已显示失败 */ }
}

/* ---------- 规则草稿 / 保存并同步 ---------- */
function onRuleInput(ev: Event): void {
  ruleDraft.value = (ev.target as HTMLTextAreaElement).value;
  setAutosave("dirty");
}

async function saveRulesAndSync(): Promise<void> {
  const e = props.entry;
  if (!e || ruleSaving.value) return;
  const text = ruleText.value;
  const hasRule = text.split("\n").some((line) => line.trim() && !line.trim().startsWith("#"));
  if (!hasRule) {
    const ok = await ui.confirm({
      message: "规则为空：保存并同步会移除该入口的全部成员。继续？",
      confirmText: "继续",
      danger: true,
    });
    if (!ok) return;
  }
  ruleSaving.value = true;
  try {
    const res = await http.patch<{ entry: Entry }>(`/api/entries/${e.id}`, { member_rules: text });
    emit("updated", res.entry);
    const synced = await http.post<{ entry: Entry; sync?: { summary?: string; added?: number; removed?: number } }>(`/api/entries/${e.id}/sync`, { refresh: true });
    emit("updated", synced.entry);
    ruleDraft.value = null;
    const s = synced.sync || {};
    ui.toast(s.summary || "同步完成", (s.added || s.removed) ? "ok" : "");
    await props.reload();
  } catch (err) {
    ui.toast((err as Error).message, "err");
  } finally {
    ruleSaving.value = false;
  }
}

/* ---------- 删除入口 ---------- */
async function deleteEntry(): Promise<void> {
  const e = props.entry;
  if (!e) return;
  const ok = await ui.confirm({ message: `确定删除入口模型「${e.name}」？使用该模型名的调用将立即失效。`, danger: true, confirmText: "删除" });
  if (!ok) return;
  try {
    await http.del(`/api/entries/${e.id}`);
    emit("deleted");
    ui.toast("已删除", "ok");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

/* ---------- 成员展示辅助 ---------- */
function sourcePlatformLabel(platform: string): string {
  if (platform.startsWith("custom:")) {
    const g = props.sources.find((x) => x.platform === platform);
    return (g && g.label) || platformStore.label(platform) || platform;
  }
  return platformStore.label(platform) || platform;
}

function testInfo(m: EntryMember): { cls: string; text: string; title: string } | null {
  const r = tests[m.id] !== undefined ? tests[m.id] : (m.test || null);
  if (!r) return null;
  const ms = r.latency_ms != null
    ? (r.latency_ms >= 1000 ? `${(r.latency_ms / 1000).toFixed(1)}s` : `${Math.round(r.latency_ms)}ms`) : "";
  if (r.ok) return { cls: "ok", text: `可用${ms ? " · " + ms : ""}`, title: `测试可用${r.account ? " · " + r.account : ""}` };
  if (r.status === "circuit_open" || r.status === "no_account") return { cls: "warn", text: "无可用账号", title: r.error || "" };
  if (r.status === "timeout") return { cls: "warn", text: "超时", title: r.error || "" };
  return { cls: "fail", text: `不可用${ms ? " · " + ms : ""}`, title: r.error || "" };
}

function availInfo(m: EntryMember): { text: string; title: string } | null {
  const a = m.availability || {};
  if (a.state !== "circuit_open") return null;
  return { text: "熔断中", title: a.reason || "该平台下此模型没有可用账号，路由会跳过该成员" };
}

function statItems(m: EntryMember): Array<{ text: string; title: string }> {
  const s = m.stats || {};
  const parts: Array<{ text: string; title: string }> = [];
  const fmtMs = (ms: number) => (ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`);
  if (props.entry?.routing_mode === "health") {
    const samples = Number(s.recent_samples || 0);
    const untried = samples <= 0;
    // 未试过的成员统一显示「成功率 100% / 0ms / 0 tok/s」并按同一组值参与
    // 健康值排序，避免新成员永远排最后；已试过但全失败的成员没有有效首字节
    // / 速度样本，也按 0 展示，保证每一行结构一致。
    const hasTtfb = (Number(s.recent_ttfb_samples || 0) > 0);
    const hasSpeed = (Number(s.recent_speed_samples || 0) > 0);
    const rate = untried ? 1 : Number(s.recent_success_rate || 0);
    const ttfb = untried || !hasTtfb ? 0 : Number(s.recent_ttfb_ms || 0);
    const speed = untried || !hasSpeed ? 0 : Number(s.recent_speed_tps || 0);
    parts.push({
      text: `成功率 ${(rate * 100).toFixed(0)}%`,
      title: untried
        ? "暂无请求样本：按 100% 成功率参与健康值排序，优先采样"
        : `最近 ${samples} 次请求成功 ${s.recent_success || 0} 次`,
    });
    parts.push({
      text: fmtMs(ttfb),
      title: untried
        ? "暂无请求样本：首字节按 0ms 参与排序"
        : (hasTtfb ? "最近样本平均首字节耗时" : "最近样本没有成功的首字节记录，按 0ms 参与排序"),
    });
    parts.push({
      text: `${speed.toFixed(1)} tok/s`,
      title: untried
        ? "暂无请求样本：输出速度按 0 tok/s 参与排序"
        : (hasSpeed ? "最近样本平均输出速度" : "最近样本没有有效的速度记录，按 0 tok/s 参与排序"),
    });
    return parts;
  }
  const hasTtfb = (s.ttfb_samples || 0) > 0;
  const hasSpeed = (s.speed_samples || 0) > 0;
  if (hasTtfb) {
    parts.push({ text: fmtMs(s.ttfb_ms || 0), title: `平均首字节耗时（最近 ${Math.round(s.last_ttfb_ms || 0)}ms）` });
  }
  if (hasSpeed) {
    parts.push({
      text: `${Number(s.speed_tps || 0).toFixed(1)} tok/s`,
      title: `平均输出速度（最近 ${Number(s.last_speed_tps || 0).toFixed(1)} tok/s）`,
    });
  }
  return parts;
}

/* ---------- 测活 ---------- */
async function testMembers(): Promise<void> {
  const e = props.entry;
  if (!e || testingAll.value) return;
  testingAll.value = true;
  try {
    const res = await http.post<{ results?: Array<MemberTestResult & { member_id: string }>; total?: number; available?: number }>(`/api/entries/${e.id}/test`, {});
    const byId = new Map((res.results || []).map((r) => [r.member_id, r]));
    for (const m of props.entry?.members || []) tests[m.id] = byId.get(m.id) || null;
    const total = res.total != null ? res.total : e.members.length;
    ui.toast(`测活完成：${res.available || 0}/${total} 可用`, res.available ? "ok" : "err");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  } finally {
    testingAll.value = false;
  }
}

async function testMember(m: EntryMember): Promise<void> {
  const e = props.entry;
  if (!e || testingOne.has(m.id)) return;
  testingOne.add(m.id);
  try {
    const res = await http.post<{ result?: MemberTestResult | null }>(`/api/entries/${e.id}/members/${m.id}/test`, {});
    const r = res.result || null;
    tests[m.id] = r;
    if (!r) { ui.toast("测活没有返回结果", "err"); return; }
    const ms = r.latency_ms != null
      ? (r.latency_ms >= 1000 ? `${(r.latency_ms / 1000).toFixed(1)}s` : `${Math.round(r.latency_ms)}ms`) : "";
    if (r.ok) ui.toast(`测活通过：${m.label} 可用${ms ? " · " + ms : ""}`, "ok");
    else if (r.status === "circuit_open" || r.status === "no_account") ui.toast(`测活未通过：${m.label} 无可用账号`, "err");
    else if (r.status === "timeout") ui.toast(`测活超时：${m.label}`, "err");
    else ui.toast(`测活未通过：${m.label} 不可用${ms ? " · " + ms : ""}`, "err");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  } finally {
    testingOne.delete(m.id);
  }
}

/* ---------- 成员增删改 / 排序 ---------- */
async function reorderIds(ids: string[]): Promise<void> {
  const e = props.entry;
  if (!e) return;
  try {
    await http.post(`/api/entries/${e.id}/members/reorder`, { ids });
    await props.reload();
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

function moveMember(index: number, delta: number): void {
  const e = props.entry;
  if (!e || ruleMode.value) return;
  const ids = e.members.map((m) => m.id);
  const to = index + delta;
  if (to < 0 || to >= ids.length) return;
  const [x] = ids.splice(index, 1);
  ids.splice(to, 0, x);
  void reorderIds(ids);
}

async function reorderMember(fromId: string, toId: string, after: boolean): Promise<void> {
  const e = props.entry;
  if (!e || !fromId || fromId === toId) return;
  if (ruleMode.value) { ui.toast("规则方式下成员顺序由同步维护", "warn"); return; }
  const ids = e.members.map((m) => m.id).filter((x) => x !== fromId);
  let at = ids.indexOf(toId);
  if (at < 0) at = ids.length - 1;
  ids.splice(after ? at + 1 : at, 0, fromId);
  await reorderIds(ids);
}

async function addMemberRefs(entryId: string, refs: string[], opts: { before?: string; after?: boolean } = {}): Promise<void> {
  const cur = props.entry;
  if (cur && cur.id === entryId && ruleMode.value) {
    ui.toast("规则方式下成员由同步自动维护；如需手动添加请先切换到手动方式", "warn");
    return;
  }
  try {
    const res = await http.post<{ added?: string[]; skipped?: string[] }>(`/api/entries/${entryId}/members`, {
      members: refs.map((ref) => ({ ref })),
    });
    if (res.added && res.added.length) ui.toast(`已加入 ${res.added.join("、")}`, "ok");
    if (res.skipped && res.skipped.length) ui.toast(`已存在，跳过 ${res.skipped.join("、")}`, "warn");
    await props.reload();
    if (opts.before || opts.after) {
      const entry = props.entry;
      const added = entry && res.added ? entry.members.find((m) => res.added!.includes(m.label)) : undefined;
      if (added) await reorderMember(added.id, opts.before || "", !!opts.after);
    }
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function removeMember(m: EntryMember): Promise<void> {
  const e = props.entry;
  if (!e) return;
  try {
    await http.del(`/api/entries/${e.id}/members/${m.id}`);
    ui.toast("已移除成员", "ok");
    await props.reload();
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

function onMemberEnabledChange(m: EntryMember, ev: Event): void {
  const e = props.entry;
  const el = ev.target as HTMLInputElement;
  if (!e) return;
  http.patch(`/api/entries/${e.id}/members/${m.id}`, { enabled: el.checked })
    .then(() => props.reload())
    .catch((err) => { el.checked = !el.checked; ui.toast((err as Error).message, "err"); });
}

function onWeightChange(m: EntryMember, ev: Event): void {
  const e = props.entry;
  const inp = ev.target as HTMLInputElement;
  if (!e) return;
  const w = Math.max(1, Math.min(1000, parseInt(inp.value, 10) || 1));
  inp.value = String(w);
  http.patch(`/api/entries/${e.id}/members/${m.id}`, { weight: w })
    .then(() => props.reload())
    .catch((err) => ui.toast((err as Error).message, "err"));
}

/* ---------- 成员列表拖拽（排序 / 模型库拖入 / 规则拖入） ---------- */
function onMemberDragStart(ev: DragEvent, m: EntryMember): void {
  if (ruleMode.value) return;
  draggingMember.value = m.id;
  entryDrag.memberId = m.id;
  if (ev.dataTransfer) {
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", `member:${m.id}`);
  }
}
function onMemberDragEnd(): void {
  draggingMember.value = "";
  entryDrag.memberId = "";
  memDrop.id = "";
  memDrop.after = false;
}
function onMemberDragOver(ev: DragEvent, m: EntryMember): void {
  if (ruleMode.value || !ev.dataTransfer || !ev.dataTransfer.types.includes("text/plain")) return;
  ev.preventDefault();
  const rect = (ev.currentTarget as HTMLElement).getBoundingClientRect();
  const after = ev.clientY > rect.top + rect.height / 2;
  memDrop.id = m.id;
  memDrop.after = after;
}
function onMemberDragLeave(m: EntryMember): void {
  if (memDrop.id === m.id) { memDrop.id = ""; memDrop.after = false; }
}
async function onMemberDrop(ev: DragEvent, m: EntryMember): Promise<void> {
  ev.preventDefault();
  ev.stopPropagation();
  listDrop.value = false;
  const after = memDrop.id === m.id ? memDrop.after : false;
  memDrop.id = "";
  memDrop.after = false;
  if (ruleMode.value) return;
  const e = props.entry;
  if (!e) return;
  const ref = ev.dataTransfer?.getData("text/plain") || "";
  if (ref.startsWith("member:")) {
    const from = entryDrag.memberId || ref.slice(7);
    entryDrag.memberId = "";
    draggingMember.value = "";
    if (from && from !== m.id) await reorderMember(from, m.id, after);
    return;
  }
  if (ref && !ref.startsWith("entry:")) await addMemberRefs(e.id, [ref], { before: m.id, after });
}

function onListDragOver(ev: DragEvent): void {
  if (ruleMode.value || !ev.dataTransfer || !ev.dataTransfer.types.includes("text/plain")) return;
  ev.preventDefault();
  ev.dataTransfer.dropEffect = entryDrag.memberId ? "move" : "copy";
  listDrop.value = true;
}
function onListDragLeave(ev: DragEvent): void {
  const list = ev.currentTarget as HTMLElement;
  if (ev.relatedTarget && list.contains(ev.relatedTarget as Node)) return;
  listDrop.value = false;
}
async function onListDrop(ev: DragEvent): Promise<void> {
  ev.preventDefault();
  listDrop.value = false;
  if (ruleMode.value) return;
  const target = ev.target as HTMLElement;
  if (target.closest("[data-member]")) return;
  const e = props.entry;
  if (!e) return;
  const ref = ev.dataTransfer?.getData("text/plain") || "";
  if (ref.startsWith("member:") && entryDrag.memberId) {
    const from = entryDrag.memberId;
    entryDrag.memberId = "";
    draggingMember.value = "";
    const ids = e.members.map((m) => m.id).filter((x) => x !== from);
    ids.push(from);
    await reorderIds(ids);
    return;
  }
  if (ref && !ref.startsWith("entry:") && !ref.startsWith("member:")) await addMemberRefs(e.id, [ref]);
}

/* ---------- 移动端：两级下拉添加成员 ---------- */
const addGroups = computed(() => props.sources.filter((g) => (g.models || []).length));
const effectiveAddPlatform = computed(() => {
  const gs = addGroups.value;
  return addPlatform.value && gs.some((g) => g.platform === addPlatform.value) ? addPlatform.value : (gs[0]?.platform || "");
});
const addModelOptions = computed<Array<{ value: string; label: string; disabled: boolean }>>(() => {
  const e = props.entry;
  const group = addGroups.value.find((g) => g.platform === effectiveAddPlatform.value);
  const models = (group && group.models) || [];
  if (!models.length) return [{ value: "", label: "该平台暂无模型", disabled: true }];
  const prefixOf = (platform: string): string => {
    const g = props.sources.find((x) => x.platform === platform);
    const first = g && g.models && g.models[0] && String(g.models[0].id || "");
    if (first && first.includes("/")) return first.slice(0, first.lastIndexOf("/") + 1);
    return `${platform}/`;
  };
  const exist = new Set((e ? e.members : []).map((m) => prefixOf(m.platform) + m.model));
  return models.map((m) => {
    const ml = proxy.modelLabel({ id: m.id, name: m.name });
    const modelText = ml.text;
    const rate = fmtRate(m.rate);
    const added = exist.has(m.id);
    return {
      value: m.id,
      label: `${added ? "已添加 · " : ""}${modelText}${rate ? ` (${rate})` : ""}`,
      disabled: added,
    };
  });
});

watch(addModelOptions, (opts) => {
  const cur = opts.find((o) => o.value === addModel.value);
  if (cur && !cur.disabled) return;
  const firstFree = opts.find((o) => !o.disabled && o.value);
  addModel.value = firstFree ? firstFree.value : "";
}, { immediate: true });

function onAddPlatformChange(ev: Event): void {
  addPlatform.value = (ev.target as HTMLSelectElement).value;
  addModel.value = "";
}

async function addFromPicker(): Promise<void> {
  const e = props.entry;
  if (!e) { ui.toast("请先选择一个入口模型", "err"); return; }
  if (!addModel.value) { ui.toast("该平台没有可添加的模型", "warn"); return; }
  await addMemberRefs(e.id, [addModel.value]);
}
</script>

<template>
  <div class="rt-drawer-mask" :class="{ open }" @click="emit('close')"></div>
  <aside class="rt-drawer" :class="{ open }" :aria-hidden="open ? 'false' : 'true'" role="dialog" aria-modal="true" aria-label="入口模型配置">
    <div class="rt-drawer-head">
      <div class="rt-drawer-heading">
        <span class="rt-drawer-kicker"><AppIcon name="gateway" /> 入口模型配置</span>
        <h3>{{ entry ? (entry.name || "入口模型") : "—" }}</h3>
      </div>
      <div class="rt-drawer-head-actions">
        <span class="autosave-state" :data-state="autosave.state" aria-live="polite">{{ autosave.text }}</span>
        <button type="button" class="rt-drawer-close" title="关闭（Esc）" aria-label="关闭配置" @click="emit('close')"><AppIcon name="close" /></button>
      </div>
    </div>

    <div ref="bodyEl" class="rt-drawer-body">
      <div v-if="!entry" class="entry-detail">
        <div class="muted">点击聚合路由视图中的任意路由，在这里查看与编辑配置</div>
      </div>
      <template v-else>
        <div class="entry-detail">
          <div class="detail-head">
            <div class="detail-title">
              <span class="detail-label">入口模型</span>
              <input
                class="input input-inline"
                maxlength="64"
                :value="nameDraft"
                @input="onNameInput"
                @blur="commitName"
                @keydown.enter.prevent="onNameEnter"
              >
              <TipIcon :text="nameTip" />
            </div>
            <div class="detail-actions">
              <span class="toggle-group">
                <label class="switch">
                  <input type="checkbox" :checked="entry.enabled" @change="onEnabledChange">
                  <span class="switch-track" aria-hidden="true"></span>
                  <span class="switch-text">启用</span>
                </label>
                <TipIcon text="停用后该入口模型不再参与路由，使用该模型名的调用会直接失败。" />
              </span>
              <button class="btn btn-danger-ghost btn-sm" type="button" @click="deleteEntry">删除</button>
            </div>
          </div>
          <input
            class="input entry-desc"
            maxlength="200"
            placeholder="说明（可选）"
            :value="descDraft"
            @input="onDescInput"
            @blur="commitDesc"
            @keydown.enter.prevent="onDescEnter"
          >

          <div class="routing-row">
            <span class="routing-label"><AppIcon name="gateway" /> 路由方式<TipIcon text="顺序：从第一个成员开始依次尝试，某个成员全部账号失败才换下一个；权重不影响顺序。粘性：同一会话固定先用同一成员，权重越大越容易命中；失败后仍会回退到其余成员。健康值：按最近 30 次请求样本排序，成功率优先，其次首字节耗时越短、输出 tps 越高越优先。未试过的成员按 100% / 0ms / 0 tok/s 优先采样；成功率未满 100% 且 5 分钟未再尝试的成员会优先复检一次。" /></span>
            <select class="input input-select" :value="routingMode" @change="onRoutingChange">
              <option v-for="(label, v) in ROUTING_MODES" :key="v" :value="v">{{ label }}</option>
            </select>
            <TipIcon :text="routingTip" cls="routing-tip" />
          </div>

          <div class="routing-row member-mode-row">
            <span class="routing-label"><AppIcon name="list" /> 成员方式<TipIcon :text="MEMBER_MODE_NOTE" /></span>
            <select class="input input-select" :value="entry.member_mode || 'manual'" @change="onMemberModeChange">
              <option v-for="(label, v) in MEMBER_MODES" :key="v" :value="v">{{ label }}</option>
            </select>
          </div>

          <div class="effort-row">
            <span class="effort-label"><AppIcon name="zap" /> 思考强度<TipIcon :text="EFFORT_MODE_TIP" /></span>
            <select class="input input-select" :value="effortMode" @change="onEffortModeChange">
              <option v-for="o in effortModeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
            <select class="input input-select" :value="effortLevel" :disabled="effortMode === 'off'" @change="onEffortLevelChange">
              <option v-for="o in effortLevelOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
            <TipIcon :text="effortNoteText" cls="effort-tip" />
          </div>

          <div class="member-head">
            <span>成员</span>
            <span class="muted rt-add-hint">{{ ruleMode ? "规则同步自动维护成员与顺序" : "用 ↑↓ 调整顺序" }}</span>
            <button
              type="button"
              class="btn btn-ghost btn-sm member-test-btn"
              :class="{ 'is-testing': testingAll }"
              :disabled="testingAll"
              :title="testingAll ? '正在并发测活…' : MEMBER_TEST_TIP"
              :aria-label="testingAll ? '正在并发测活' : MEMBER_TEST_TIP"
              :aria-busy="testingAll ? 'true' : 'false'"
              @click="testMembers"
            >
              <span v-if="testingAll" class="spinner spinner-sm" aria-hidden="true"></span>
              <AppIcon v-else name="pulse" />
            </button>
          </div>

          <div v-if="ruleMode" class="rule-row">
            <div class="rule-head">
              <span class="routing-label"><AppIcon name="sparkle" /> 匹配规则<TipIcon :text="RULE_NOTE" /></span>
              <span class="rule-meta muted" :title="ruleLast">{{ ruleLast }}</span>
            </div>
            <textarea
              class="input entry-rule-text"
              rows="5"
              spellcheck="false"
              placeholder="workbuddy/*&#10;*/glm-*&#10;kimi"
              :value="ruleText"
              @input="onRuleInput"
            ></textarea>
            <div class="rule-actions">
              <span class="muted">规则自动维护成员；要手动增删 / 排序请先切回「手动」。</span>
              <button type="button" class="btn btn-primary btn-sm" :disabled="ruleSaving" @click="saveRulesAndSync">
                <span v-if="ruleSaving" class="spinner spinner-sm" aria-hidden="true"></span>
                <template v-else><AppIcon name="refresh" /> 保存并同步</template>
              </button>
            </div>
          </div>

          <div v-else class="rt-add-mobile">
            <template v-if="addGroups.length">
              <div class="rt-add-row">
                <select class="input input-select" aria-label="选择平台" :value="effectiveAddPlatform" @change="onAddPlatformChange">
                  <option v-for="g in addGroups" :key="g.platform" :value="g.platform">{{ g.label }}（{{ g.models.length }}）</option>
                </select>
                <button type="button" class="btn btn-ghost btn-sm rt-add-refresh" title="重新拉取上游模型" aria-label="重新拉取上游模型" @click="emit('reload-sources')">
                  <AppIcon name="refresh" />
                </button>
              </div>
              <div class="rt-add-row">
                <select v-model="addModel" class="input input-select" aria-label="选择模型">
                  <option v-for="o in addModelOptions" :key="o.value" :value="o.value" :disabled="o.disabled">{{ o.label }}</option>
                </select>
                <button type="button" class="btn btn-primary btn-sm" @click="addFromPicker"><AppIcon name="plus" /> 添加</button>
              </div>
            </template>
            <template v-else>
              <span class="muted">模型清单还没加载出来，点「刷新」后再试。</span>
              <button type="button" class="btn btn-ghost btn-sm" @click="emit('reload-sources')"><AppIcon name="refresh" /> 刷新</button>
            </template>
          </div>

          <div
            id="member-list"
            class="member-list"
            :class="{ 'drop-into': listDrop }"
            @dragover="onListDragOver"
            @dragleave="onListDragLeave"
            @drop="onListDrop"
          >
            <div v-if="!entry.members.length" class="rt-idle muted">
              {{ ruleMode ? "规则还没有同步出成员：填写规则后点「保存并同步」。" : "还没有成员：从下方模型库拖入，或在上方下拉里选择添加。" }}
            </div>
            <div
              v-for="(m, i) in entry.members"
              :key="m.id"
              class="member-row"
              :class="[
                m.enabled ? '' : 'off',
                {
                  dragging: draggingMember === m.id,
                  'drop-before': memDrop.id === m.id && !memDrop.after,
                  'drop-after': memDrop.id === m.id && memDrop.after,
                },
              ]"
              :data-member="m.id"
              draggable="false"
              @dragover="onMemberDragOver($event, m)"
              @dragleave="onMemberDragLeave(m)"
              @drop="onMemberDrop($event, m)"
            >
              <div class="member-top">
                <span class="member-main">
                  <span
                    v-if="!ruleMode"
                    class="member-grip"
                    draggable="true"
                    title="按住拖动调整模型顺序"
                    aria-label="拖动调整模型顺序"
                    @dragstart.stop="onMemberDragStart($event, m)"
                    @dragend.stop="onMemberDragEnd"
                  ><AppIcon name="list" /></span>
                  <span class="member-index">{{ i + 1 }}</span>
                  <span v-if="!ruleMode" class="member-move">
                    <button type="button" class="icon-btn" title="上移" :disabled="i === 0" @click="moveMember(i, -1)"><AppIcon name="chevron-down" cls="flip" /></button>
                    <button type="button" class="icon-btn" title="下移" :disabled="i === entry.members.length - 1" @click="moveMember(i, 1)"><AppIcon name="chevron-down" /></button>
                  </span>
                  <PlatformIcon :platform="m.platform" cls="" />
                  <span class="tag" :class="m.platform">{{ sourcePlatformLabel(m.platform) }}</span>
                  <code class="member-model">{{ m.model }}</code>
                  <span v-if="ruleMode" class="member-rule" title="成员由规则同步维护；顺序按平台排序">规则</span>
                </span>
                <span class="member-ops">
                  <span class="member-weight" title="粘性模式下的命中权重：数值越大，同一会话越容易被分配到该成员；顺序模式按配置顺序，不受权重影响。默认 1。">
                    权重 <input class="input input-mini" type="number" min="1" max="1000" :value="m.weight" @change="onWeightChange(m, $event)">
                  </span>
                  <label class="switch" title="停用后该成员不参与路由，请求按顺序跳过它">
                    <input type="checkbox" :checked="m.enabled" @change="onMemberEnabledChange(m, $event)">
                    <span class="switch-track" aria-hidden="true"></span>
                    <span class="switch-text">启用</span>
                  </label>
                  <button v-if="!ruleMode" type="button" class="icon-btn danger" title="移除成员" @click="removeMember(m)"><AppIcon name="trash" /></button>
                </span>
              </div>
              <div class="member-sub">
                <button
                  type="button"
                  class="btn btn-ghost btn-sm member-one-test"
                  draggable="false"
                  :disabled="testingOne.has(m.id)"
                  :title="testingOne.has(m.id) ? '正在单独测活…' : MEMBER_ONE_TEST_TIP"
                  :aria-label="testingOne.has(m.id) ? '正在单独测活' : MEMBER_ONE_TEST_TIP"
                  :aria-busy="testingOne.has(m.id) ? 'true' : 'false'"
                  @click.stop="testMember(m)"
                >
                  <span v-if="testingOne.has(m.id)" class="spinner spinner-sm" aria-hidden="true"></span>
                  <template v-else><AppIcon name="pulse" /><span>测活</span></template>
                </button>
                <span v-if="testInfo(m)" class="member-test" :class="testInfo(m)?.cls" :title="testInfo(m)?.title">{{ testInfo(m)?.text }}</span>
                <span v-if="availInfo(m)" class="member-availability" :title="availInfo(m)?.title">{{ availInfo(m)?.text }}</span>
                <span v-if="statItems(m).length" class="member-stats">
                  <span v-for="s in statItems(m)" :key="s.title" class="member-stat" :title="s.title">{{ s.text }}</span>
                </span>
              </div>
            </div>
          </div>
        </div>

        <EntriesPalette
          :sources="sources"
          :entry="entry"
          @toggle="(p) => emit('toggle-chip', p)"
          @reload-sources="emit('reload-sources')"
        />
      </template>
    </div>
  </aside>
</template>