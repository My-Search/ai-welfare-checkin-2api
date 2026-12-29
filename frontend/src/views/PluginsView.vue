<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { assetIconSrc } from "@/stores/platform";
import { useMarketStore } from "@/stores/market";
import type { MarketEntry } from "@/stores/market";
import { useUiStore } from "@/stores/ui";
import { shortText } from "@/utils/format";

const market = useMarketStore();
const ui = useUiStore();

type TabKey = "market" | "installed";

const TAB_KEY = "plugins-tab";
const tabs: Array<{ key: TabKey; label: string; icon: string }> = [
  { key: "market", label: "插件市场", icon: "sparkle" },
  { key: "installed", label: "已安装", icon: "folder-plus" },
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
const shown = ref(40);

const entries = computed(() => market.entries);
const installedCount = computed(() => entries.value.filter((e) => e.installed).length);
const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  if (!q) return entries.value;
  return entries.value.filter((e) => [e.id, e.name, e.title || "", e.description || "", (e.providers || []).join(" ")]
    .join(" ").toLowerCase().includes(q));
});
const visibleEntries = computed(() => filtered.value.slice(0, shown.value));
const installedEntries = computed(() => entries.value.filter((e) => e.installed));
const updateCount = computed(() => entries.value.filter((e) => e.updateAvailable).length);

function originLabel(e: MarketEntry): string {
  if (!e.external) return e.overlaid ? "本仓库平台包（独立更新生效中）" : "本仓库平台包";
  const o = e.origin;
  if (!o) return "外部插件（未记录来源）";
  if (o.kind === "github" && o.url) return `GitHub：${o.url}`;
  if (o.kind === "url" && o.url) return `zip 直链：${o.url}`;
  if (o.kind === "zip") return `本地 zip${o.filename ? `：${o.filename}` : ""}`;
  if (o.kind === "release") return `插件发行包${o.filename ? `：${o.filename}` : ""}`;
  return "外部插件";
}

function canPullOrigin(e: MarketEntry): boolean {
  const kind = e.origin?.kind;
  return !!(e.installed && e.external && (kind === "github" || kind === "url") && e.origin?.url);
}

watch(query, () => { shown.value = 40; });

function runtimeLabel(runtime?: string): string {
  return runtime === "native-python" ? "Python 进程内" : runtime || "";
}

function iconSrc(e: MarketEntry): string {
  return assetIconSrc(e.icon);
}

function compatClass(e: MarketEntry): string {
  return e.compatibility === "full" ? "ok" : "warn";
}

/* ---------- 市场动作 ---------- */
async function refreshAll(force = false): Promise<void> {
  try { await market.load(force); } catch { /* 错误在面板内展示 */ }
}

async function checkUpdates(manual = true): Promise<void> {
  try {
    const res = await market.checkUpdates(true);
    if (!manual) return;
    if (res.error) {
      ui.toast(res.error, "err");
      return;
    }
    if (res.count > 0) ui.toast(`发现 ${res.count} 个可更新插件`);
    else ui.toast("所有插件已是最新版本", "ok");
  } catch (err) {
    if (manual) ui.toast((err as Error).message, "err");
  }
}

async function updatePlugin(e: MarketEntry): Promise<void> {
  try {
    ui.toast(`正在更新 ${e.title || e.name}…`);
    detailId.value = "";
    const res = await market.update(e.id);
    if (res.updated) {
      ui.toast(`已更新到 v${res.version || ""}`, "ok");
    } else if (e.external) {
      ui.toast(`已从来源重新拉取（v${res.version || e.version || ""}）`, "ok");
    } else {
      ui.toast(`已是最新版本（v${res.version || e.version || ""}）`, "ok");
    }
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function revertPlugin(e: MarketEntry): Promise<void> {
  const ok = await ui.confirm({
    message: `移除 ${e.title || e.name} 的独立更新包（v${e.version || "?"}），还原为软件主体随附的 v${e.bundledVersion || "内置"}？`,
    confirmText: "还原",
  });
  if (!ok) return;
  try {
    ui.toast("正在还原…");
    detailId.value = "";
    await market.revert(e.id);
    ui.toast("已还原为软件主体随附版本", "ok");
  } catch (err) {
    ui.toast((err as Error).message, "err");
  }
}

async function install(e: MarketEntry): Promise<void> {
  try {
    ui.toast(`正在安装 ${e.title || e.name}…`);
    detailId.value = "";
    // 平台插件安装后需要重载平台清单；整页刷新保证树/额度/添加入口全部同步
    await market.install(e.id);
    ui.toast("安装完成", "ok");
    window.setTimeout(() => location.reload(), 600);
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

onMounted(async () => {
  active.value = initialTab();
  await refreshAll(false);
  // 打开页面后台检查一次插件独立发行版更新（静默；手动检查失败才 toast）
  void checkUpdates(false);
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
  </div>

  <!-- 插件市场 -->
  <div v-show="active === 'market'" class="settings-tab-pane plugin-tab-pane active">
    <section class="card settings-card market-card">
      <div class="market-head">
        <div class="market-head-text">
          <h3><AppIcon name="sparkle" /> 插件市场</h3>
          <p class="muted">本仓库平台包与外部安装的 Python 平台插件。安装只写平台启用清单，代码在服务进程内加载；也可上传本地 zip 或填 GitHub 仓库地址安装外部 Python 插件。</p>
        </div>
        <div class="market-toolbar">
          <input v-model="query" class="input market-search" type="search" name="plugin-market-query" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="搜索名称 / provider / 描述">
          <button class="btn btn-ghost btn-sm" type="button" @click="checkUpdates(true)"><AppIcon name="download" /> 检查更新</button>
          <button class="btn btn-ghost btn-sm" type="button" @click="refreshAll(true)"><AppIcon name="refresh" /> 刷新目录</button>
        </div>
      </div>

      <div class="market-summary">
        <span class="market-count">共 {{ entries.length }} 个条目{{ filtered.length !== entries.length ? ` · 当前筛选 ${filtered.length}` : "" }} · 已安装 {{ installedCount }}<template v-if="updateCount"> · <strong>{{ updateCount }} 个可更新</strong></template></span>
        <span v-if="market.updatesError" class="tag warn" :title="market.updatesError">更新检查失败：{{ shortText(market.updatesError, 60) }}</span>
        <span v-else class="muted">来源：本仓库平台包 / 本地 zip / GitHub 外部插件 · 插件独立版本可与软件主体分别发版更新</span>
      </div>

      <div class="market-list">
        <div v-if="market.entriesLoading && !entries.length" class="muted market-loading">正在加载目录…</div>
        <div v-else-if="market.entriesError" class="notice notice-error">目录加载失败：{{ market.entriesError }}</div>
        <div v-else-if="!visibleEntries.length" class="empty-market muted">没有匹配的插件。可以换关键词搜索。</div>
        <template v-else>
          <div v-for="e in visibleEntries" :key="e.id" class="market-row" :class="{ installed: e.installed }">
            <div class="market-icon">
              <img v-if="iconSrc(e)" class="market-icon-img" :src="iconSrc(e)" alt="" loading="lazy">
              <AppIcon v-else :name="'folder'" cls="market-icon-glyph" />
            </div>
            <div class="market-main">
              <div class="market-name">
                <button class="link-btn" type="button" @click="openDetail(e.id)">{{ e.title || e.name }}</button>
                <span v-if="e.installed" class="tag ok">已安装</span>
                <span v-if="e.installed && e.updateAvailable" class="tag warn">可更新 {{ e.latestVersion }}</span>
                <span v-if="e.installed && e.overlaid" class="tag ok" :title="`独立更新包 v${e.version}（软件主体随附 v${e.bundledVersion || '?'}）`">已独立更新</span>
                <span v-if="e.external" class="tag">外部插件</span>
                <span class="tag">{{ e.publisherLabel || e.publisher }}</span>
                <span class="tag">{{ runtimeLabel(e.runtime) }}</span>
                <span class="tag" :class="compatClass(e)" :title="e.compatibilityNote || ''">{{ e.compatibilityLabel || e.compatibility }}</span>
                <span v-if="e.installed && e.enabled === false" class="tag warn">已停用</span>
              </div>
              <div class="market-desc">{{ shortText(e.description || "", 220) }}</div>
              <div class="market-meta">
                <span>v{{ e.version || "—" }}</span>
                <span v-if="(e.providers || []).length">provider：{{ (e.providers || []).join("、") }}</span>
                <span v-if="e.meta?.platformKeys?.length">平台：{{ e.meta.platformKeys.join("、") }}</span>
                <span class="market-caps"><span v-for="c in (e.capabilityLabels || []).slice(0, 6)" :key="c" class="chip">{{ c }}</span></span>
              </div>
              <div v-if="(e.permissionLabels || []).length" class="market-perms" :class="{ warn: (e.permissionLabels || []).some((p) => p !== '访问上游网络') }" :title="(e.permissionLabels || []).join('、')">
                <AppIcon :name="(e.permissionLabels || []).some((p) => p !== '访问上游网络') ? 'shield' : 'lock'" /> 权限：{{ (e.permissionLabels || []).join("、") }}
              </div>
            </div>
            <div class="market-actions">
              <button v-if="e.installed && e.updateAvailable" class="btn btn-primary btn-sm" type="button" @click="updatePlugin(e)"><AppIcon name="download" /> 更新</button>
              <button v-if="e.installed" class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
              <button v-else class="btn btn-primary btn-sm" type="button" @click="install(e)"><AppIcon name="plus" /> 安装</button>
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
          <p class="muted">已安装的本仓库平台包与外部 Python 插件。卸载会把平台从账号树/反代中移除（仍有账号时会拒绝）。</p>
        </div>
        <div class="market-toolbar">
          <button class="btn btn-ghost btn-sm" type="button" @click="checkUpdates(true)"><AppIcon name="download" /> 检查更新</button>
          <button class="btn btn-danger-ghost btn-sm" type="button" @click="cleanupUnused"><AppIcon name="trash" /> 清理无账号插件</button>
          <button class="btn btn-ghost btn-sm" type="button" @click="refreshAll(true)"><AppIcon name="refresh" /> 刷新目录</button>
        </div>
      </div>
      <div class="market-list">
        <div v-if="market.entriesLoading && !entries.length" class="muted market-loading">正在加载目录…</div>
        <div v-else-if="market.entriesError" class="notice notice-error">已安装列表加载失败：{{ market.entriesError }}</div>
        <div v-else-if="!installedEntries.length" class="empty-market muted">还没有已安装的插件。可以到「插件市场」安装。</div>
        <template v-else>
          <div v-for="e in installedEntries" :key="e.id" class="market-row installed">
            <div class="market-icon">
              <img v-if="iconSrc(e)" class="market-icon-img" :src="iconSrc(e)" alt="" loading="lazy">
              <AppIcon v-else :name="'folder'" cls="market-icon-glyph" />
            </div>
            <div class="market-main">
              <div class="market-name">
                <button class="link-btn" type="button" @click="openDetail(e.id)">{{ e.title || e.name }}</button>
                <span class="tag ok">已安装</span>
                <span v-if="e.updateAvailable" class="tag warn">可更新 {{ e.latestVersion }}</span>
                <span v-if="e.overlaid" class="tag ok" :title="`独立更新包 v${e.version}（软件主体随附 v${e.bundledVersion || '?'}）`">已独立更新</span>
                <span v-if="e.external" class="tag">外部插件</span>
                <span class="tag">{{ e.publisherLabel || e.publisher }}</span>
                <span class="tag">{{ runtimeLabel(e.runtime) }}</span>
                <span class="tag" :class="compatClass(e)">{{ e.compatibilityLabel || e.compatibility }}</span>
              </div>
              <div class="market-desc">{{ shortText(e.description || "", 220) }}</div>
              <div class="market-meta">
                <span>v{{ e.version || "—" }}</span>
                <span v-if="e.overlaid && e.bundledVersion">主体随附 v{{ e.bundledVersion }}</span>
              </div>
            </div>
            <div class="market-actions">
              <button v-if="e.updateAvailable" class="btn btn-primary btn-sm" type="button" @click="updatePlugin(e)"><AppIcon name="download" /> 更新</button>
              <button v-else-if="canPullOrigin(e)" class="btn btn-ghost btn-sm" type="button" @click="updatePlugin(e)"><AppIcon name="download" /> 从来源更新</button>
              <button class="btn btn-ghost btn-sm" type="button" @click="uninstall(e)"><AppIcon name="trash" /> 卸载</button>
            </div>
          </div>
        </template>
      </div>
    </section>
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
        <div><span class="muted">{{ detail.installed ? "当前版本" : "发行版本" }}</span><div>v{{ detail.version || "—" }}</div></div>
        <div><span class="muted">最新版本</span><div>{{ detail.latestVersion ? `v${detail.latestVersion}` : "—" }}</div></div>
        <div v-if="detail.overlaid"><span class="muted">主体随附版本</span><div>v{{ detail.bundledVersion || "—" }}</div></div>
        <div><span class="muted">兼容性</span><div>{{ detail.compatibilityLabel || detail.compatibility }}</div></div>
        <div><span class="muted">来源</span><div>{{ originLabel(detail) }}</div></div>
        <div><span class="muted">provider</span><div>{{ (detail.providers || []).join("、") || "—" }}</div></div>
        <div><span class="muted">已安装</span><div>{{ detail.installed ? (detail.installedVersion || "是") : "否" }}</div></div>
      </div>
      <div v-if="detail.overlaid" class="market-detail-note">
        当前生效的是独立更新覆盖包（v{{ detail.version }}），高于软件主体随附的 v{{ detail.bundledVersion || "?" }}；
        移除覆盖包可随时还原，软件主体发版追平/超过后覆盖包会自动退场。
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
      <div class="market-detail-footer">
        <template v-if="detail.installed">
          <button v-if="detail.updateAvailable || canPullOrigin(detail)" class="btn btn-primary" type="button" @click="updatePlugin(detail)">
            <AppIcon name="download" /> {{ detail.updateAvailable ? `更新到 v${detail.latestVersion}` : "从来源更新" }}
          </button>
          <button v-if="detail.overlaid" class="btn btn-ghost" type="button" @click="revertPlugin(detail)">还原主体随附版本</button>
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