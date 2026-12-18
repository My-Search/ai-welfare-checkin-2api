<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";

import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import RuntimePanel from "@/components/plugins/RuntimePanel.vue";
import { assetIconSrc, isMonoIcon } from "@/stores/platform";
import { useMarketStore } from "@/stores/market";
import type { MarketEntry } from "@/stores/market";
import { useUiStore } from "@/stores/ui";
import { shortText } from "@/utils/format";

const market = useMarketStore();
const ui = useUiStore();
const router = useRouter();

type TabKey = "market" | "installed" | "runtime";

const TAB_KEY = "plugins-tab";
const tabs: Array<{ key: TabKey; label: string; icon: string }> = [
  { key: "market", label: "插件市场", icon: "sparkle" },
  { key: "installed", label: "已安装", icon: "folder-plus" },
  { key: "runtime", label: "运行环境", icon: "server" },
];

function initialTab(): TabKey {
  const hash = (location.hash || "").replace(/^#/, "");
  if (tabs.some((t) => t.key === hash)) return hash as TabKey;
  let saved = "";
  try { saved = localStorage.getItem(TAB_KEY) || ""; } catch { /* 隐私模式 */ }
  return tabs.some((t) => t.key === saved) ? (saved as TabKey) : "market";
}

const active = ref<TabKey>("market");

function switchTab(key: TabKey): void {
  active.value = key;
  try { localStorage.setItem(TAB_KEY, key); } catch { /* 隐私模式 */ }
  try { history.replaceState(null, "", `#${key}`); } catch { /* 忽略 */ }
}

/* ---------- 筛选 / 列表 ---------- */
const query = ref("");
const source = ref("");
const shown = ref(40);

const entries = computed(() => market.entries);
const installedCount = computed(() => entries.value.filter((e) => e.installed).length);
const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  return entries.value.filter((e) => {
    if (source.value && e.source !== source.value) return false;
    if (!q) return true;
    return [e.id, e.name, e.title, e.description, (e.providers || []).join(" ")]
      .join(" ").toLowerCase().includes(q);
  });
});
const visibleEntries = computed(() => filtered.value.slice(0, shown.value));

watch([query, source], () => { shown.value = 40; });

function runtimeLabel(runtime?: string): string {
  return runtime === "native-python" ? "Python 进程内" : runtime === "magpie" ? "Magpie sidecar" : runtime || "";
}

function iconSrc(e: MarketEntry): string {
  return assetIconSrc(e.icon);
}

function mono(e: MarketEntry): boolean {
  return isMonoIcon(iconSrc(e));
}

function compatClass(e: MarketEntry): string {
  return e.compatibility === "full" ? "ok" : e.compatibility === "partial" ? "warn" : "muted";
}


const installedTabKey = "plugins-installed-tab";
type InstalledTab = "native-python" | "magpie";
function initialInstalledTab(): InstalledTab {
  try {
    const saved = localStorage.getItem(installedTabKey);
    return saved === "magpie" ? "magpie" : "native-python";
  } catch { return "native-python"; }
}
const installedTab = ref<InstalledTab>(initialInstalledTab());
function switchInstalledTab(t: InstalledTab): void {
  installedTab.value = t;
  try { localStorage.setItem(installedTabKey, t); } catch { /* 隐私模式 */ }
}
const installedEntries = computed(() => entries.value.filter((e) => e.installed));
const installedCounts = computed(() => {
  const counts: Record<InstalledTab, number> = { "native-python": 0, magpie: 0 };
  for (const e of installedEntries.value) {
    const rt = e.runtime as InstalledTab;
    if (rt in counts) counts[rt] += 1;
  }
  return counts;
});
const installedShown = computed(() => installedEntries.value.filter((e) => e.runtime === installedTab.value));

/* ---------- 市场动作 ---------- */
async function refreshAll(force = false): Promise<void> {
  try { await market.load(force); } catch { /* 错误在面板内展示 */ }
}

async function install(e: MarketEntry): Promise<void> {
  try {
    ui.toast(e.source === "native" ? "正在安装平台插件…" : `正在安装 ${e.title || e.name}…`);
    detailId.value = "";
    if (e.source === "native") {
      // 平台插件安装后需要重载平台清单；整页刷新保证树/额度/添加入口全部同步
      await market.install(e.id);
      ui.toast("安装完成", "ok");
      window.setTimeout(() => location.reload(), 600);
      return;
    }
    await market.install(e.id);
    ui.toast("安装完成", "ok");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function uninstall(e: MarketEntry): Promise<void> {
  const ok = await ui.confirm({
    message: `确定卸载 ${e.title || e.name}？它提供的平台会从账号树/反代中移除；若还有账号会拒绝，请先删除账号。`,
    danger: true,
    confirmText: "卸载",
  });
  if (!ok) return;
  try {
    await market.uninstall(e.id, false);
    ui.toast("已卸载", "ok");
  } catch (err) {
    const msg = (err as Error).message;
    if (msg.includes("账号")) {
      const force = await ui.confirm({
        message: `${msg}\n\n点「确定」将一并删除全部用户在这些平台下的账号（含签到记录），强制卸载。`,
        danger: true,
        confirmText: "强制卸载",
      });
      if (force) {
        try {
          await market.uninstall(e.id, true);
          ui.toast("已卸载", "ok");
          return;
        } catch (err2) {
          ui.toast((err2 as Error).message, "err");
          return;
        }
      }
    }
    ui.toast(msg, "err");
  }
}

async function toggleEnabled(e: MarketEntry): Promise<void> {
  const next = !e.enabled;
  try {
    await market.toggleEnabled(e.id, next);
    ui.toast(next ? "已启用" : "已停用", "ok");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function cleanupUnused(): Promise<void> {
  let preview: { candidates?: Array<{ title?: string; runtime?: string }>; kept?: number };
  try {
    preview = await market.cleanupPreview();
  } catch (err) {
    ui.toast((err as Error).message, "err");
    return;
  }
  const candidates = preview.candidates || [];
  if (!candidates.length) {
    ui.toast(`没有可清理的插件：${preview.kept || 0} 个已安装插件全部有账号在用。`, "ok");
    return;
  }
  const lines = candidates.map((c) => `· ${c.title}（${runtimeLabel(c.runtime)}）`);
  const ok = await ui.confirm({
    message: `以下 ${candidates.length} 个插件没有任何账号，将被卸载：\n\n${lines.join("\n")}\n\n账号数据不受影响（它们本来就没有账号）。继续吗？`,
    danger: true,
    confirmText: "清理",
  });
  if (!ok) return;
  try {
    ui.toast(`正在清理 ${candidates.length} 个插件…`);
    const result = await market.cleanupRun();
    const removed = result.removed || [];
    const failed = result.failed || [];
    if (removed.length) ui.toast(`已清理 ${removed.length} 个无账号插件`, "ok");
    if (failed.length) ui.toast(`${failed.length} 个清理失败：${failed.map((f) => f.title).join("、")}`, "err");
    if (!removed.length && !failed.length) ui.toast("没有需要清理的插件", "ok");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

/* ---------- 本地 zip / GitHub 安装 ---------- */
const zipInput = ref<HTMLInputElement | null>(null);
const githubOpen = ref(false);
const githubUrl = ref("");
const githubError = ref("");

function pickZip(): void { zipInput.value?.click(); }

async function onZip(ev: Event): Promise<void> {
  const input = ev.target as HTMLInputElement;
  const f = input.files?.[0];
  input.value = "";
  if (!f) return;
  if (f.size > 20 * 1024 * 1024) { ui.toast("压缩包超过 20MB 上限", "err"); return; }
  ui.toast("正在安装插件…");
  try {
    const key = await market.installZip(f);
    ui.toast(`插件 ${key} 已安装并启用`, "ok");
    window.setTimeout(() => location.reload(), 600);
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

function openGithub(): void {
  githubUrl.value = "";
  githubError.value = "";
  githubOpen.value = true;
}

async function submitGithub(): Promise<void> {
  githubError.value = "";
  const url = githubUrl.value.trim();
  if (!url) { githubError.value = "请填写 GitHub 仓库地址或 zip 直链"; return; }
  try {
    const key = await market.installGithub(url);
    githubOpen.value = false;
    ui.toast(`插件 ${key} 已安装并启用`, "ok");
    window.setTimeout(() => location.reload(), 600);
  } catch (e) {
    githubError.value = (e as Error).message;
  }
}

/* ---------- 详情 ---------- */
const detailId = ref("");
const detail = computed(() => entries.value.find((e) => e.id === detailId.value) || null);

function openDetail(id: string): void { detailId.value = id; }

function onRuntimeCount(text: string, tone: string): void {
  runtimeBadge.value = { text, tone };
}
const runtimeBadge = ref<{ text: string; tone: string }>({ text: "", tone: "" });

function onConnected(): void {
  router.push("/dashboard").catch(() => undefined);
}

onMounted(async () => {
  active.value = initialTab();
  await refreshAll(false);
  if (active.value === "runtime") {
    try { await market.loadProviders(); } catch { /* 面板内展示 */ }
  }
  if (market.runtimes.magpie) onRuntimeCount(market.runtimes.magpie.running ? "运行中" : "未启动", market.runtimes.magpie.running ? "ok" : "warn");
});

watch(active, (tab) => {
  if (tab === "runtime") market.loadProviders().catch(() => undefined);
});
</script>

<template>
  <div class="page-head">
    <h2>插件中心</h2>
    <div class="page-actions">
      <button class="btn btn-ghost" type="button" @click="pickZip"><AppIcon name="upload" /> 本地安装</button>
      <button class="btn btn-ghost" type="button" @click="openGithub"><AppIcon name="download" /> GitHub 安装</button>
      <button class="btn btn-ghost" type="button" @click="refreshAll(true)"><AppIcon name="refresh" /> 刷新</button>
      <input ref="zipInput" type="file" accept=".zip,application/zip" hidden @change="onZip">
    </div>
  </div>

  <div class="settings-tabs-bar plugin-tabs-bar" role="tablist" aria-label="插件中心分区">
    <button class="settings-tab-btn" :class="{ active: active === 'market' }" type="button" role="tab" :aria-selected="active === 'market'" @click="switchTab('market')">
      <AppIcon name="sparkle" /> 插件市场 <span class="plugin-tab-count">{{ entries.length || "" }}</span>
    </button>
    <button class="settings-tab-btn" :class="{ active: active === 'installed' }" type="button" role="tab" :aria-selected="active === 'installed'" @click="switchTab('installed')">
      <AppIcon name="folder-plus" /> 已安装 <span class="plugin-tab-count">{{ installedCount || "" }}</span>
    </button>
    <button class="settings-tab-btn" :class="{ active: active === 'runtime' }" type="button" role="tab" :aria-selected="active === 'runtime'" @click="switchTab('runtime')">
      <AppIcon name="server" /> 运行环境
      <span v-if="runtimeBadge.text" class="plugin-tab-count" :class="{ 'is-ok': runtimeBadge.tone === 'ok', 'is-warn': runtimeBadge.tone === 'warn' }">{{ runtimeBadge.text }}</span>
    </button>
  </div>

  <!-- 插件市场 -->
  <div v-show="active === 'market'" class="settings-tab-pane plugin-tab-pane active">
    <section class="card settings-card market-card">
      <div class="market-head">
        <div class="market-head-text">
          <h3><AppIcon name="sparkle" /> 插件市场</h3>
          <p class="muted">统一目录：本仓库平台、Magpie / OpenCode 社区插件与 GitHub 第三方包。
            安装只负责落盘，启用后才执行；插件运行在本机 sidecar，不在 Python 进程内。</p>
        </div>
        <div class="market-toolbar">
          <input v-model="query" class="input market-search" type="search" name="plugin-market-query" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="搜索名称 / provider / 描述">
          <select v-model="source" class="input market-source" aria-label="来源筛选">
            <option value="">全部来源</option>
            <option value="native">本仓库</option>
            <option value="magpie">Magpie</option>
            <option value="github">GitHub</option>
          </select>
          <button class="btn btn-ghost btn-sm" type="button" @click="refreshAll(true)"><AppIcon name="refresh" /> 刷新目录</button>
        </div>
      </div>

      <div class="market-summary">
        <span class="market-count">共 {{ entries.length }} 个条目{{ filtered.length !== entries.length ? ` · 当前筛选 ${filtered.length}` : "" }} · 已安装 {{ installedCount }}</span>
        <span v-for="(rt, key) in market.runtimes" :key="key" class="tag" :class="rt?.running ? 'ok' : 'warn'">{{ key === "magpie" ? "Magpie" : key }} {{ rt?.running ? "运行中" : "未启动" }}</span>
        <span class="muted">目录源：本仓库 / Magpie / GitHub</span>
      </div>
      <div v-if="market.warnings.length" class="market-warnings">
        <strong>目录部分源刷新失败（已回退缓存）</strong>
        <ul><li v-for="(w, i) in market.warnings.slice(0, 6)" :key="i">{{ w }}</li></ul>
      </div>

      <div class="market-list">
        <div v-if="market.entriesLoading && !entries.length" class="muted market-loading">正在加载目录…（首次抓取远程索引可能需要几秒）</div>
        <div v-else-if="market.entriesError" class="notice notice-error">目录加载失败：{{ market.entriesError }}</div>
        <div v-else-if="!visibleEntries.length" class="empty-market muted">没有匹配的插件。可以换关键词或来源筛选。</div>
        <template v-else>
          <div v-for="e in visibleEntries" :key="e.id" class="market-row" :class="{ installed: e.installed }">
            <div class="market-icon">
              <img v-if="iconSrc(e) && !mono(e)" class="market-icon-img" :src="iconSrc(e)" alt="" loading="lazy">
              <AppIcon v-else :name="e.runtime === 'native-python' ? 'folder' : 'sparkle'" cls="market-icon-glyph" />
            </div>
            <div class="market-main">
              <div class="market-name">
                <button class="link-btn" type="button" @click="openDetail(e.id)">{{ e.title || e.name }}</button>
                <span v-if="e.installed" class="tag ok">已安装{{ e.updateAvailable ? " · 可更新" : "" }}</span>
                <span class="tag">{{ e.publisherLabel || e.publisher }}</span>
                <span class="tag">{{ runtimeLabel(e.runtime) }}</span>
                <span class="tag" :class="compatClass(e)" :title="e.compatibilityNote || ''">{{ e.compatibilityLabel || e.compatibility }}</span>
                <span v-if="e.installed && e.enabled === false" class="tag warn">已停用</span>
              </div>
              <div class="market-desc">{{ shortText(e.description || "", 220) }}</div>
              <div class="market-meta">
                <span>{{ e.version || "—" }}</span>
                <span v-if="(e.providers || []).length">provider：{{ (e.providers || []).join("、") }}</span>
                <span v-if="e.meta?.platformKeys?.length">平台：{{ e.meta.platformKeys.join("、") }}</span>
                <span class="market-caps"><span v-for="c in (e.capabilityLabels || []).slice(0, 6)" :key="c" class="chip">{{ c }}</span></span>
              </div>
              <div v-if="(e.permissionLabels || []).length" class="market-perms" :class="{ warn: (e.permissionLabels || []).some((p) => p !== '访问上游网络') }" :title="(e.permissionLabels || []).join('、')">
                <AppIcon :name="(e.permissionLabels || []).some((p) => p !== '访问上游网络') ? 'shield' : 'lock'" /> 权限：{{ (e.permissionLabels || []).join("、") }}
              </div>
            </div>
            <div class="market-actions">
              <template v-if="e.source === 'native'">
                <button v-if="e.installed" class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
                <button v-else class="btn btn-primary btn-sm" type="button" @click="install(e)"><AppIcon name="plus" /> 安装</button>
              </template>
              <template v-else-if="e.compatibility === 'unsupported'">
                <button class="btn btn-ghost btn-sm" type="button" disabled :title="e.compatibilityNote">不支持</button>
              </template>
              <template v-else-if="!e.installable && !e.installed">
                <button class="btn btn-ghost btn-sm" type="button" disabled :title="e.compatibilityNote">不可安装</button>
              </template>
              <template v-else-if="!e.installed">
                <button class="btn btn-primary btn-sm" type="button" @click="install(e)"><AppIcon name="download" /> 安装</button>
              </template>
              <template v-else>
                <button v-if="e.updateAvailable && e.installable" class="btn btn-primary btn-sm" type="button" @click="install(e)"><AppIcon name="refresh" /> 更新</button>
                <button class="btn btn-ghost btn-sm" type="button" @click="toggleEnabled(e)">
                  <AppIcon :name="e.enabled ? 'pause' : 'play'" /> {{ e.enabled ? "停用" : "启用" }}
                </button>
                <button class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
              </template>
            </div>
          </div>
        </template>
      </div>
      <div class="market-more">
        <button v-if="filtered.length > shown" class="btn btn-ghost btn-sm" type="button" @click="shown += 60">
          显示更多（还剩 {{ filtered.length - shown }} 个）
        </button>
      </div>
    </section>
  </div>

  <!-- 已安装 -->
  <div v-show="active === 'installed'" class="settings-tab-pane plugin-tab-pane">
    <section class="card settings-card">
      <div class="market-head">
        <div class="market-head-text">
          <h3><AppIcon name="folder-plus" /> 已安装</h3>
          <p class="muted">按运行时来源查看已安装插件：本仓库平台、Magpie 社区包。
            启停、更新、卸载与账号同步统一走市场动作。</p>
        </div>
        <div class="market-toolbar">
          <button class="btn btn-danger-ghost btn-sm" type="button" @click="cleanupUnused"><AppIcon name="trash" /> 清理无账号插件</button>
          <button class="btn btn-ghost btn-sm" type="button" @click="refreshAll(true)"><AppIcon name="refresh" /> 刷新目录</button>
        </div>
      </div>
      <div class="sub-tabs installed-subtabs" role="tablist" aria-label="已安装插件来源">
        <button class="sub-tab-btn installed-subtab-btn" :class="{ active: installedTab === 'native-python' }" type="button" role="tab" :aria-selected="installedTab === 'native-python'" @click="switchInstalledTab('native-python')">
          <AppIcon name="folder-plus" /> 本仓库 <span class="plugin-tab-count">{{ installedCounts['native-python'] || "" }}</span>
        </button>
        <button class="sub-tab-btn installed-subtab-btn" :class="{ active: installedTab === 'magpie' }" type="button" role="tab" :aria-selected="installedTab === 'magpie'" @click="switchInstalledTab('magpie')">
          <AppIcon name="sparkle" /> Magpie <span class="plugin-tab-count">{{ installedCounts.magpie || "" }}</span>
        </button>
      </div>
      <div class="market-list">
        <div v-if="market.entriesLoading && !entries.length" class="muted market-loading">正在加载目录…</div>
        <div v-else-if="market.entriesError" class="notice notice-error">已安装列表加载失败：{{ market.entriesError }}</div>
        <div v-else-if="!installedShown.length" class="empty-market muted">该来源还没有已安装的插件。可以到「插件市场」安装。</div>
        <template v-else>
          <div v-for="e in installedShown" :key="e.id" class="market-row installed">
            <div class="market-icon">
              <img v-if="iconSrc(e) && !mono(e)" class="market-icon-img" :src="iconSrc(e)" alt="" loading="lazy">
              <AppIcon v-else :name="e.runtime === 'native-python' ? 'folder' : 'sparkle'" cls="market-icon-glyph" />
            </div>
            <div class="market-main">
              <div class="market-name">
                <button class="link-btn" type="button" @click="openDetail(e.id)">{{ e.title || e.name }}</button>
                <span class="tag ok">已安装{{ e.updateAvailable ? " · 可更新" : "" }}</span>
                <span class="tag">{{ e.publisherLabel || e.publisher }}</span>
                <span class="tag">{{ runtimeLabel(e.runtime) }}</span>
                <span class="tag" :class="compatClass(e)">{{ e.compatibilityLabel || e.compatibility }}</span>
                <span v-if="e.enabled === false" class="tag warn">已停用</span>
              </div>
              <div class="market-desc">{{ shortText(e.description || "", 220) }}</div>
              <div class="market-meta"><span>{{ e.version || "—" }}</span></div>
            </div>
            <div class="market-actions">
              <template v-if="e.source === 'native'">
                <button class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
              </template>
              <template v-else>
                <button v-if="e.updateAvailable && e.installable" class="btn btn-primary btn-sm" type="button" @click="install(e)"><AppIcon name="refresh" /> 更新</button>
                <button class="btn btn-ghost btn-sm" type="button" @click="toggleEnabled(e)">
                  <AppIcon :name="e.enabled ? 'pause' : 'play'" /> {{ e.enabled ? "停用" : "启用" }}
                </button>
                <button class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
              </template>
            </div>
          </div>
        </template>
      </div>
    </section>
  </div>

  <!-- 运行环境 -->
  <div v-if="active === 'runtime'" class="settings-tab-pane plugin-tab-pane active">
    <RuntimePanel @count="onRuntimeCount" @connected="onConnected" />
  </div>

  <!-- 插件详情 -->
  <AppModal :open="!!detail" :title="detail?.title || detail?.name || '插件详情'" @update:open="(v: boolean) => { if (!v) detailId = ''; }">
    <template v-if="detail">
      <div class="market-detail-head">
        <div><strong>{{ detail.name }}</strong><span class="muted"> · {{ detail.version || "—" }}</span></div>
        <div class="market-detail-tags">{{ detail.publisherLabel || detail.publisher }} · {{ runtimeLabel(detail.runtime) }}</div>
      </div>
      <p>{{ detail.description || "无描述" }}</p>
      <div class="market-detail-grid">
        <div><span class="muted">兼容性</span><div>{{ detail.compatibilityLabel || detail.compatibility }}</div></div>
        <div><span class="muted">来源</span><div>{{ detail.source }}</div></div>
        <div><span class="muted">provider</span><div>{{ (detail.providers || []).join("、") || "—" }}</div></div>
        <div><span class="muted">已安装版本</span><div>{{ detail.installedVersion || (detail.installed ? "是" : "否") }}</div></div>
      </div>
      <div class="market-detail-note">{{ detail.compatibilityNote || "" }}</div>
      <div class="market-detail-line">
        <span class="muted">能力</span>
        <span v-for="c in detail.capabilityLabels || []" :key="c" class="chip">{{ c }}</span>
        <span v-if="!(detail.capabilityLabels || []).length">—</span>
      </div>
      <div class="market-detail-line">
        <span class="muted">权限</span>
        <span v-for="c in detail.permissionLabels || []" :key="c" class="chip">{{ c }}</span>
        <span v-if="!(detail.permissionLabels || []).length">—</span>
      </div>
      <a v-if="detail.repository" class="link-btn" :href="detail.repository" target="_blank" rel="noopener"><AppIcon name="external" /> 仓库 / 主页</a>
      <pre v-if="detail.meta?.readme" class="market-readme">{{ detail.meta.readme }}</pre>
      <div class="market-detail-footer">
        <template v-if="detail.installed">
          <button class="btn btn-ghost" type="button" @click="detailId = ''">关闭</button>
        </template>
        <template v-else-if="detail.compatibility === 'unsupported' || !detail.installable">
          <span class="muted">当前不可本地安装</span>
          <button class="btn btn-ghost" type="button" @click="detailId = ''">关闭</button>
        </template>
        <template v-else>
          <button class="btn btn-primary" type="button" @click="install(detail)">安装</button>
        </template>
      </div>
    </template>
  </AppModal>

  <!-- GitHub 安装 -->
  <AppModal v-model:open="githubOpen" title="从 GitHub 安装插件" size="sm">
    <div v-if="githubError" class="notice notice-error">{{ githubError }}</div>
    <label class="field-label">GitHub 仓库地址或 zip 直链</label>
    <input v-model="githubUrl" class="input" placeholder="https://github.com/owner/repo" @keydown.enter="submitGithub">
    <p class="muted" style="font-size:12px;margin:8px 0 0">
      支持：仓库主页（默认分支）、<code>/tree/&lt;分支&gt;/&lt;子目录&gt;</code>（插件在仓库子目录时）、
      以及任意 <code>.zip</code> 直链（含 Releases 资产）。<br>
      私有仓库可在服务端配置环境变量 <code>GITHUB_TOKEN</code>。插件的 pip 依赖需预先装入运行环境。
    </p>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" @click="submitGithub"><AppIcon name="download" /> 安装</button>
  </AppModal>
</template>