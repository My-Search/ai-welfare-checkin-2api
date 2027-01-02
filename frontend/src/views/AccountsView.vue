<script setup lang="ts">
/** 账号管理页：额度总览 + 账号树 + 弹窗。DOM 结构与旧版 templates/dashboard.html /
 *  static/app-tree.js / static/app-data.js 对齐，直接复用 static/style.css 的既有样式。 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";

import { ApiError, http } from "@/api/http";
import type { Account, AccountSetupInfo, TreeNode } from "@/api/types";
import AddAccountModal from "@/components/accounts/AddAccountModal.vue";
import OfficeAceTrialModal from "@/components/accounts/OfficeAceTrialModal.vue";
import ReauthModal from "@/components/accounts/ReauthModal.vue";
import TreeBranch from "@/components/accounts/TreeBranch.vue";
import ZcodeClaimModal from "@/components/accounts/ZcodeClaimModal.vue";
import { treeDrag, type TreeActionPayload } from "@/components/accounts/treeDrag";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { usePlatformStore } from "@/stores/platform";
import { useProxyStore } from "@/stores/proxy";
import { useUiStore } from "@/stores/ui";
import { ZCODE_UNIT_HINT } from "@/utils/credits";
import { fmtCredits, fmtDateTime } from "@/utils/format";

interface QuotaSummary {
  total?: number;
  general?: number;
  work?: number;
  by_platform?: Record<string, number>;
  custom?: Record<string, { label?: string; credits?: number }>;
  earliest_expire?: number | null;
  zcode_tokens?: number;
  expired_count?: number;
  unlimited_count?: number;
}

const platforms = usePlatformStore();
const proxyStore = useProxyStore();
const ui = useUiStore();

const sleep = (ms: number): Promise<void> => new Promise((r) => window.setTimeout(r, ms));

const tree = ref<TreeNode[]>([]);
const treeLoading = ref(true);
const summary = ref<QuotaSummary | null>(null);
const summaryError = ref("");
const quotaRefreshing = ref(false);
/** 正在查询额度的账号 id 集合（驱动行内「查询中…」与行内转圈） */
const refreshingIds = reactive(new Set<string>());
let alive = true;

/* ---------- 数据加载 ---------- */
async function loadTree(): Promise<void> {
  try {
    const res = await http.get<{ platforms: TreeNode[] }>("/api/tree");
    if (!alive) return;
    tree.value = res.platforms || [];
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    treeLoading.value = false;
  }
}

async function loadQuota(): Promise<{ accounts?: any[] } | null> {
  try {
    const res = await http.get<{ accounts?: any[]; summary?: QuotaSummary }>("/api/quota");
    if (!alive) return null;
    summary.value = res.summary || null;
    summaryError.value = "";
    return res;
  } catch (e) {
    summaryError.value = (e as Error).message;
    return null;
  }
}

async function reload(): Promise<void> {
  await loadTree();
  void loadQuota();
}

function allAccountIds(): string[] {
  const ids: string[] = [];
  const walk = (node: TreeNode): void => {
    if (node.type === "account") { ids.push(String(node.id)); return; }
    ((node.children as TreeNode[]) || []).forEach(walk);
  };
  tree.value.forEach(walk);
  return ids;
}

function setAllRefreshing(on: boolean): void {
  const ids = allAccountIds();
  if (on) ids.forEach((id) => refreshingIds.add(id));
  else ids.forEach((id) => refreshingIds.delete(id));
}

/* ---------- 单账号额度刷新 ---------- */
async function refreshQuota(id: string): Promise<void> {
  if (refreshingIds.has(id)) return;
  refreshingIds.add(id);
  try {
    await http.post(`/api/quota/refresh/${id}`, {});
    void pollQuotaOne(id);
  } catch (e) {
    refreshingIds.delete(id);
    ui.toast((e as Error).message, "err");
  }
}

async function pollQuotaOne(id: string): Promise<void> {
  const deadline = Date.now() + 60000;
  try {
    while (Date.now() < deadline && alive) {
      await sleep(2500);
      try {
        const res = await http.get<{ refreshing?: string[] }>("/api/quota/status");
        if ((res.refreshing || []).includes(id)) continue;
        await reload();
        return;
      } catch { /* 忽略轮询失败 */ }
    }
    await reload();
  } finally {
    refreshingIds.delete(id);
  }
}

/* ---------- 全量额度刷新（进入页面自动拉取 + 手动刷新） ---------- */
const _FRESH_MS = 120_000;
let allPolling = false;
let pollStarved = false;

async function pollAllUntilDone(): Promise<void> {
  if (allPolling) return;
  allPolling = true;
  const deadline = Date.now() + 180000;
  try {
    while (Date.now() < deadline && alive) {
      await sleep(3000);
      try {
        const st = await http.get<{ refreshing?: string[] }>("/api/quota/status");
        await loadQuota();
        if (!(st.refreshing || []).length) {
          await loadTree();
          return;
        }
      } catch { /* 网络抖动忽略 */ }
    }
    await loadQuota();
    await loadTree();
  } finally {
    allPolling = false;
    quotaRefreshing.value = false;
    setAllRefreshing(false);
  }
}

async function autoPull(): Promise<void> {
  if (pollStarved) return;
  pollStarved = true;
  const q = await loadQuota();
  const accounts: any[] = q?.accounts || [];
  const tsList = accounts.filter((a) => a.quota_updated_at).map((a) => a.quota_updated_at as number);
  const newest = tsList.length ? Math.max(...tsList) : 0;
  const now = Date.now() / 1000;
  const hasMissing = accounts.length > 0 && tsList.length !== accounts.length;
  if (!hasMissing && now - newest <= _FRESH_MS / 1000) return;
  quotaRefreshing.value = true;
  setAllRefreshing(true);
  try {
    await http.post("/api/quota/refresh", {});
  } catch { /* 继续轮询等待 */ }
  void pollAllUntilDone();
}

/* ---------- 页面顶部：全部签到 ---------- */
const runningAll = ref(false);
const runAllLabel = ref("全部签到");

async function runAllCheckin(): Promise<void> {
  if (runningAll.value) return;
  runningAll.value = true;
  runAllLabel.value = "签到中…";
  const started = Date.now();
  const timer = window.setInterval(async () => {
    try {
      const p = await http.get<{ running?: boolean; total?: number; done?: number }>("/api/checkin/progress");
      if (p && p.running && p.total) {
        const sec = Math.max(0, Math.floor((Date.now() - started) / 1000));
        const mm = Math.floor(sec / 60);
        const ss = String(sec % 60).padStart(2, "0");
        runAllLabel.value = `签到中… ${p.done}/${p.total}（${mm}:${ss}）`;
      }
    } catch { /* 忽略轮询失败 */ }
  }, 2000);
  try {
    const res = await http.post<{ results?: Array<{ ok?: boolean }> }>("/api/checkin/run", {});
    const results = res.results || [];
    const okCount = results.filter((r) => r.ok).length;
    ui.toast(`签到完成：${okCount}/${results.length} 成功`, okCount === results.length ? "ok" : "");
    void reload();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    window.clearInterval(timer);
    runningAll.value = false;
    runAllLabel.value = "全部签到";
  }
}

/* ---------- 添加账号 ---------- */
const addOpen = ref(false);

interface AccountStatusPayload {
  checking?: boolean;
  preparing?: boolean;
  quota_refreshing?: boolean;
  last_status?: string;
  ok?: boolean;
  last_checkin_at?: number;
}

const SETUP_POLL_MS = 1000;
const SETUP_TIMEOUT_MS = 180000;
const activeSetupIds = new Set<string>();

/** 同时刷新账号树与额度总览，保证 await 之后界面拿到的是同一轮最新数据。 */
async function reloadAccountsAndQuota(): Promise<void> {
  await Promise.all([loadTree(), loadQuota()]);
}

/** 新账号生效后强制刷新对应平台的模型目录（供 API 反代页与聚合路由共用）。 */
async function refreshPlatformModels(platform: string): Promise<void> {
  try {
    await proxyStore.loadStatus(true, platform);
  } catch (e) {
    if (alive) ui.toast(`模型列表刷新失败：${(e as Error).message}`, "err");
  }
}

function announceAccountReady(info: AccountSetupInfo, st: AccountStatusPayload): void {
  if (!info.hasCheckin) {
    ui.toast("账号添加成功，额度刷新完成", "ok");
    return;
  }
  if (st.ok) ui.toast("账号添加成功，首次签到与额度刷新完成", "ok");
  else ui.toast("账号已添加，首次签到未成功（额度已刷新，可稍后手动签到）", "");
}

/**
 * 添加账号后等待后端完成首次签到与额度刷新（preparing/checking/quota_refreshing
 * 任一为真都继续等），完成后刷新账号树、额度总览与对应平台模型列表。
 */
async function waitForAccountReady(info: AccountSetupInfo): Promise<void> {
  if (activeSetupIds.has(info.id)) return;
  activeSetupIds.add(info.id);
  const deadline = Date.now() + SETUP_TIMEOUT_MS;
  try {
    while (Date.now() < deadline && alive) {
      let st: AccountStatusPayload;
      try {
        st = await http.get<AccountStatusPayload>(`/api/accounts/${encodeURIComponent(info.id)}/status`);
      } catch (e) {
        // 账号在等待期间被删除：直接结束；其它网络错误稍后重试
        if (e instanceof ApiError && e.status === 404) return;
        await sleep(SETUP_POLL_MS);
        continue;
      }
      if (!alive) return;
      if (st.preparing || st.checking || st.quota_refreshing) {
        await sleep(SETUP_POLL_MS);
        continue;
      }
      await reloadAccountsAndQuota();
      void refreshPlatformModels(info.platform);
      announceAccountReady(info, st);
      return;
    }
    if (alive) {
      ui.toast(info.hasCheckin
        ? "账号已添加，签到和刷新仍在进行，可稍后手动刷新查看"
        : "账号已添加，额度刷新仍在进行，可稍后手动刷新查看", "warn");
    }
  } finally {
    activeSetupIds.delete(info.id);
  }
}

function onAccountSaved(info: AccountSetupInfo): void {
  ui.toast("账号已添加，正在进行签到和刷新…", "ok");
  void (async () => {
    // 先让新账号以 preparing 状态出现在列表里，再等首次签到/额度刷新结束
    await reloadAccountsAndQuota();
    await waitForAccountReady(info);
  })();
}

/** 页面刷新/重新进入时接管仍在初始化中的账号，避免残留「未签到 / 未查询」状态。 */
function collectPreparingAccounts(nodes: TreeNode[]): AccountSetupInfo[] {
  const out: AccountSetupInfo[] = [];
  const walk = (node: TreeNode): void => {
    if (node.type === "account") {
      const a = node as Account;
      if (a.preparing && a.id) {
        const pf = String(a.platform || "");
        out.push({
          id: String(a.id),
          platform: pf,
          hasCheckin: !platforms.isCustom(pf) && platforms.meta(pf)?.hasCheckin !== false,
        });
      }
      return;
    }
    ((node.children as TreeNode[]) || []).forEach(walk);
  };
  nodes.forEach(walk);
  return out;
}

/* ---------- 重新授权 ---------- */
const reauthOpen = ref(false);
const reauthAccountId = ref("");
function openReauth(id: string): void {
  reauthAccountId.value = id;
  reauthOpen.value = true;
}

/* ---------- 平台活动 / 体验套餐弹窗 ---------- */
const zcodeClaimOpen = ref(false);
const zcodeClaimAccountId = ref("");
const officeaceTrialOpen = ref(false);
const officeaceTrialAccountId = ref("");

/* ---------- 账号 / 分组设置弹窗（对应旧版 RenameModal） ---------- */
const edit = reactive({
  open: false,
  type: "account" as "account" | "group",
  id: "",
  platform: "",
  name: "",
  target_id: "",
  proxy_enabled: true,
  use_first: false,
  max_concurrency: "",
  maxConcurrencyDefault: 0,
  quotaExpired: false,
  reauthText: "登录已失效，请重新登录",
  isSmsPlatform: false,
});

interface Option { value: string; label: string }

function findNode(id: string): { node: TreeNode | null; platform: string; parentId: string } {
  let found: TreeNode | null = null;
  let platform = "";
  let parentId = "";
  const walk = (node: TreeNode, pf: string, parent: string): void => {
    const cur = node.type === "platform" ? String(node.platform) : pf;
    if (String(node.id) === id) {
      found = node;
      platform = cur;
      parentId = parent;
    }
    const childParent = node.type === "platform" ? `root:${node.platform}` : String(node.id);
    ((node.children as TreeNode[]) || []).forEach((c) => walk(c, cur, childParent));
  };
  tree.value.forEach((p) => walk(p, String(p.platform), `root:${p.platform}`));
  return { node: found, platform, parentId };
}

const editTargets = computed<Option[]>(() => {
  if (!edit.open) return [];
  const out: Option[] = [{ value: `root:${edit.platform}`, label: `${platforms.label(edit.platform)} 根目录` }];
  const walk = (nodes: TreeNode[], depth: number): void => {
    for (const n of nodes || []) {
      if (n.type !== "group" || String(n.id) === edit.id) continue;
      out.push({ value: String(n.id), label: `${"　".repeat(depth)}${n.name || ""}` });
      walk((n.children as TreeNode[]) || [], depth + 1);
    }
  };
  const root = tree.value.find((p) => p.platform === edit.platform);
  walk((root?.children as TreeNode[]) || [], 0);
  return out;
});

const editConcurrencyPlaceholder = computed(() =>
  edit.maxConcurrencyDefault > 0 ? `留空 = 跟随平台默认（${edit.maxConcurrencyDefault}）` : "留空 = 跟随平台默认（不限）",
);
const editConcurrencyHint = computed(() =>
  edit.maxConcurrencyDefault > 0
    ? `平台插件默认 ${edit.maxConcurrencyDefault} 路；填 0 表示该账号不限并发。`
    : "该平台插件未声明默认上限（默认不限）；填 0 或不填都表示不限。",
);

function openEdit(id: string, type: string): void {
  const { node, platform, parentId } = findNode(id);
  if (!node) { ui.toast("目标不存在，请刷新页面", "err"); return; }
  const isAccount = type === "account" || node.type === "account";
  edit.type = isAccount ? "account" : "group";
  edit.id = id;
  edit.platform = platform;
  edit.name = String(node.name || "");
  edit.target_id = isAccount ? String((node as any).group_id || `root:${platform}`) : parentId;
  edit.maxConcurrencyDefault = 0;
  if (isAccount) {
    const a = node as unknown as Account;
    edit.proxy_enabled = a.proxy_enabled !== false;
    edit.use_first = !!a.use_first;
    edit.max_concurrency = a.max_concurrency === null || a.max_concurrency === undefined ? "" : String(a.max_concurrency);
    edit.maxConcurrencyDefault = Number(a.max_concurrency_default || 0);
    edit.quotaExpired = !!a.quota?.expired;
    edit.reauthText = a.quota?.error || "登录已失效，请重新登录";
    edit.isSmsPlatform = !!platforms.smsFlowOf(platform);
  } else {
    edit.quotaExpired = false;
  }
  edit.open = true;
}

async function saveEdit(): Promise<void> {
  const name = edit.name.trim();
  if (!name) { ui.toast("名称不能为空", "err"); return; }
  try {
    if (edit.type === "account") {
      // <input type="number"> 的 v-model 会把输入值自动转成 number，统一按字符串处理再校验
      const rawMc = String(edit.max_concurrency ?? "").trim();
      let maxConcurrency: number | null = null;
      if (rawMc !== "") {
        const n = Number(rawMc);
        if (!Number.isInteger(n) || n < 0 || n > 64) {
          ui.toast("并发上限需为 0..64 的整数（留空 = 跟随平台默认）", "err");
          return;
        }
        maxConcurrency = n;
      }
      await http.patch(`/api/tree/account/${edit.id}`, {
        name,
        group_id: edit.target_id,
        proxy_enabled: edit.proxy_enabled,
        max_concurrency: maxConcurrency,
        use_first: edit.proxy_enabled && edit.use_first,
      });
    } else {
      await http.patch(`/api/tree/group/${edit.id}`, { name, parent_id: edit.target_id });
    }
    ui.toast("已保存", "ok");
    edit.open = false;
    await reload();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

function reauthFromEdit(): void {
  const id = edit.id;
  edit.open = false;
  openReauth(id);
}

/* ---------- 分组操作 ---------- */
const groupModal = reactive({ open: false, parent_id: "", name: "" });
function openAddGroup(parentId: string): void {
  groupModal.open = true;
  groupModal.parent_id = parentId;
  groupModal.name = "";
}
async function saveGroup(): Promise<void> {
  const name = groupModal.name.trim();
  if (!name) return;
  try {
    await http.post("/api/tree/group", { name, parent_id: groupModal.parent_id });
    ui.toast("分组已创建", "ok");
    groupModal.open = false;
    await reload();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ---------- 提供商弹窗 ---------- */
const provider = reactive({
  open: false, id: "", name: "", baseUrl: "", slug: "", staticModels: "", initialKeys: "", iconBust: 0,
});
const providerSaving = ref(false);

function openCreateProvider(): void {
  provider.open = true;
  provider.id = "";
  provider.name = "";
  provider.baseUrl = "";
  provider.slug = "";
  provider.staticModels = "";
  provider.initialKeys = "";
  provider.iconBust = 0;
}

async function openEditProvider(platformKey: string): Promise<void> {
  const pid = platformKey.split(":")[1] || "";
  try {
    const res = await http.get<{ providers: Array<{ id: string; name?: string; baseUrl?: string; slug?: string; staticModels?: string[] }> }>("/api/providers");
    const p = (res.providers || []).find((x) => x.id === pid);
    if (!p) { ui.toast("提供商不存在", "err"); return; }
    provider.open = true;
    provider.id = p.id;
    provider.name = p.name || "";
    provider.baseUrl = p.baseUrl || "";
    provider.slug = p.slug || "";
    provider.staticModels = (p.staticModels || []).join("\n");
    provider.initialKeys = "";
    provider.iconBust = Date.now();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function saveProvider(): Promise<void> {
  const name = provider.name.trim();
  const baseUrl = provider.baseUrl.trim();
  const slug = provider.slug.trim();
  if (!name) { ui.toast("请填写提供商名称", "err"); return; }
  if (!baseUrl) { ui.toast("请填写 baseUrl", "err"); return; }
  providerSaving.value = true;
  try {
    if (provider.id) {
      await http.patch(`/api/providers/${provider.id}`, { name, baseUrl, slug: slug || undefined, staticModels: provider.staticModels });
      ui.toast("提供商已更新", "ok");
    } else {
      const res = await http.post<{ accounts?: { created?: number; failed?: Array<{ key?: string }> } }>("/api/providers", {
        name, baseUrl, slug: slug || undefined, staticModels: provider.staticModels, initialKeys: provider.initialKeys,
      });
      const acc = res.accounts || { created: 0, failed: [] };
      if (acc.created && !(acc.failed || []).length) ui.toast(`提供商已创建，并添加 ${acc.created} 个账号`, "ok");
      else if (acc.created && (acc.failed || []).length) ui.toast(`提供商已创建：${acc.created} 个账号添加成功，${(acc.failed || []).length} 个 Key 校验失败已跳过（${(acc.failed || []).map((f) => f.key).join("、")}）`, "warn");
      else if ((acc.failed || []).length) ui.toast(`提供商已创建，但 ${(acc.failed || []).length} 个 Key 校验失败未添加`, "warn");
      else ui.toast("提供商已创建，可在其根目录下添加 API Key 账号", "ok");
    }
    provider.open = false;
    await platforms.forceRefresh();
    await reload();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    providerSaving.value = false;
  }
}

async function refreshProviderIcon(): Promise<void> {
  if (!provider.id) return;
  try {
    const res = await http.post<{ ok?: boolean }>(`/api/providers/${provider.id}/refresh-icon`, {});
    if (res.ok) {
      provider.iconBust = Date.now();
      ui.toast("图标已更新", "ok");
    } else {
      ui.toast("上游没有可识别的图标（favicon）", "err");
    }
    await platforms.forceRefresh();
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ---------- 动作分发 ---------- */
async function onAction(p: TreeActionPayload): Promise<void> {
  const id = p.id || "";
  switch (p.op) {
    case "reload":
      await reload();
      return;
    case "edit":
      openEdit(id, p.type || "account");
      return;
    case "add-group":
      openAddGroup(id);
      return;
    case "delete-group": {
      const ok = await ui.confirm({ message: "删除该分组？子分组与账号将移动到上一级。", danger: true, confirmText: "删除" });
      if (!ok) return;
      try {
        await http.del(`/api/tree/group/${id}`);
        ui.toast("已删除", "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "edit-provider":
      await openEditProvider(String(p.platform || ""));
      return;
    case "delete-provider": {
      const platform = String(p.platform || "");
      const ok = await ui.confirm({
        message: `确定删除提供商「${platforms.label(platform)}」？其分组与账号（含凭证、签到记录）将一并删除。`,
        danger: true, confirmText: "删除",
      });
      if (!ok) return;
      try {
        await http.del(`/api/providers/${platform.split(":")[1]}`);
        ui.toast("提供商已删除", "ok");
        await platforms.forceRefresh();
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "refresh-quota":
      await refreshQuota(id);
      return;
    case "reset-proxy": {
      try {
        const res = await http.post<{ changed?: boolean }>(`/api/proxy/reset/${id}`, {});
        ui.toast(res.changed ? "已恢复为正常状态" : "该账号当前已是正常状态", "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "claim": {
      try {
        const res = await http.post<{ ok?: boolean; status?: string }>(`/api/accounts/${id}/claim`, {});
        ui.toast(res.status || (res.ok ? "领取成功" : "没有可领取的福利"), res.ok ? "ok" : "");
        void loadQuota();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "zcode-claim":
      zcodeClaimAccountId.value = id;
      zcodeClaimOpen.value = true;
      return;
    case "officeace-trial":
      officeaceTrialAccountId.value = id;
      officeaceTrialOpen.value = true;
      return;
    case "reauth":
      openReauth(id);
      return;
    case "reset-device": {
      const ok = await ui.confirm({ message: "将为该 Trae 账号生成新的独立设备号，并立即重试签到，确定继续吗？", confirmText: "重置" });
      if (!ok) return;
      try {
        const res = await http.post<{ device_id?: string }>(`/api/accounts/${id}/reset-device`, { retry_checkin: true });
        ui.toast(`设备号已重置为 ${res.device_id}，正在重试签到…`, "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "toggle-enable": {
      try {
        await http.patch(`/api/tree/account/${id}`, { enabled: p.enabled !== false });
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "delete-account": {
      const ok = await ui.confirm({ message: "确定删除该账号？凭证与签到记录将一并删除。", danger: true, confirmText: "删除" });
      if (!ok) return;
      try {
        await http.del(`/api/tree/account/${id}`);
        ui.toast("已删除", "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "reorder-platform": {
      const from = p.from || "";
      const to = p.to || "";
      if (!from || !to || from === to) return;
      const ids = tree.value.map((x) => String(x.platform)).filter((x) => x !== from);
      let at = ids.indexOf(to);
      if (at < 0) at = ids.length - 1;
      ids.splice(p.after ? at + 1 : at, 0, from);
      try {
        await http.post("/api/tree/platforms/reorder", { ids });
        ui.toast("平台顺序已更新", "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
    case "drag-move": {
      try {
        if (p.dragType === "account") {
          await http.patch(`/api/tree/account/${id}`, { group_id: p.targetId });
        } else {
          await http.patch(`/api/tree/group/${id}`, { parent_id: p.targetId });
        }
        ui.toast("已移动", "ok");
        await reload();
      } catch (e) { ui.toast((e as Error).message, "err"); }
      return;
    }
  }
}

/* ---------- 额度总览的图标口径（与旧版 Quota.renderSummary 对齐） ---------- */
const fixedStatCards = computed(() => platforms.fixed.filter((p) => p.hasCheckin !== false));

function statUseGlyph(key: string): boolean {
  const m = platforms.meta(key);
  return !!m?.glyph && !platforms.logo(key);
}

function statLogo(key: string): string {
  return platforms.logo(key);
}

function hideImg(ev: Event): void {
  (ev.target as HTMLImageElement).style.display = "none";
}

const warnText = computed(() => {
  const s = summary.value;
  if (!s) return "";
  const warn: string[] = [];
  if (s.expired_count) warn.push(`${s.expired_count} 个账号登录失效`);
  if (s.unlimited_count) warn.push(`${s.unlimited_count} 个企业账号不限量`);
  return warn.join(" · ");
});

onMounted(async () => {
  await platforms.ensure();
  await loadTree();
  // 若上次添加后页面被刷新/切走，重新接管仍在首次签到与刷新中的账号
  collectPreparingAccounts(tree.value).forEach((acc) => { void waitForAccountReady(acc); });
  await autoPull();
});

onBeforeUnmount(() => {
  alive = false;
  treeDrag.active = false;
});
</script>

<template>
  <div class="page-head">
    <h2>账号管理</h2>
    <div class="page-actions">
      <button class="btn btn-ghost" type="button" :disabled="runningAll" @click="runAllCheckin">
        <AppIcon name="play" /> <span>{{ runAllLabel }}</span>
      </button>
      <button class="btn btn-ghost" type="button" @click="openCreateProvider"><AppIcon name="folder-plus" /> 添加提供商</button>
      <button class="btn btn-primary" type="button" @click="addOpen = true"><AppIcon name="plus" /> 添加账号</button>
    </div>
  </div>

  <!-- 额度总览（自动查询，无需手动触发） -->
  <div id="quota-summary" class="quota-summary" :class="{ 'is-refreshing': quotaRefreshing }">
    <template v-if="summaryError">
      <div class="quota-stat stat-total">
        <div class="stat-bg"><AppIcon name="stat-points" /></div>
        <div class="quota-stat-label">可用总积分</div>
        <div class="quota-stat-value quota-stat-value-sm">{{ summaryError }}</div>
      </div>
    </template>
    <template v-else-if="!summary">
      <div class="quota-stat">
        <div class="quota-stat-label"><AppIcon name="coins" /> 可用总积分</div>
        <div class="quota-stat-value">加载中…</div>
      </div>
    </template>
    <template v-else>
      <div class="quota-stat stat-total">
        <div class="stat-bg"><AppIcon name="stat-points" /></div>
        <div class="quota-stat-label"><AppIcon name="coins" /> 可用总积分</div>
        <div class="quota-stat-value">{{ fmtCredits(summary.total) }}</div>
      </div>
      <template v-for="p in fixedStatCards" :key="p.key">
        <div class="quota-stat" :class="`stat-${p.key}`">
          <div class="stat-bg">
            <AppIcon v-if="statUseGlyph(p.key)" :name="p.glyph || 'stat-points'" />
            <img v-else-if="statLogo(p.key)" :src="statLogo(p.key)" alt="">
            <AppIcon v-else name="stat-points" />
          </div>
          <div class="quota-stat-label">
            <AppIcon v-if="statUseGlyph(p.key)" :name="p.glyph || 'coins'" />
            <img v-else-if="statLogo(p.key)" class="stat-logo" :src="statLogo(p.key)" alt="">
            <AppIcon v-else name="coins" />
            {{ p.label }}
          </div>
          <div class="quota-stat-value">{{ fmtCredits(summary.by_platform?.[p.key] ?? 0) }}</div>
          <div v-if="p.extra?.quotaSplit && (summary.general || summary.work)" class="quota-stat-sub">通用 {{ fmtCredits(summary.general) }} · Work {{ fmtCredits(summary.work) }}</div>
          <div v-if="p.extra?.quotaTokenSub && summary.zcode_tokens !== undefined" class="quota-stat-sub" :title="ZCODE_UNIT_HINT">token：{{ fmtCredits(summary.zcode_tokens) }}</div>
        </div>
      </template>
      <div v-for="(c, pid) in summary.custom || {}" :key="String(pid)" class="quota-stat stat-custom">
        <div class="stat-bg"><img :src="`/api/providers/${encodeURIComponent(String(pid))}/icon`" alt="" @error="hideImg"></div>
        <div class="quota-stat-label"><img class="stat-logo" :src="`/api/providers/${encodeURIComponent(String(pid))}/icon`" alt="" @error="hideImg"> {{ c.label || pid }}</div>
        <div class="quota-stat-value">{{ fmtCredits(c.credits) }}</div>
      </div>
      <div class="quota-stat stat-expire">
        <div class="stat-bg"><AppIcon name="stat-expire" /></div>
        <div class="quota-stat-label"><AppIcon name="stat-expire" /> 最近到期</div>
        <div class="quota-stat-value quota-stat-value-sm">{{ fmtDateTime(summary.earliest_expire) }}</div>
        <div v-if="warnText" class="quota-stat-sub warn">{{ warnText }}</div>
      </div>
    </template>
  </div>

  <div id="tree-card" class="card">
    <div class="tree-hint muted">拖动平台行调整顺序：越靠上越靠前；拖动期间子项自动收起，松手恢复。</div>
    <div id="tree" class="tree" :class="{ 'platform-dragging': treeDrag.type === 'platform' }">
      <template v-if="treeLoading && !tree.length">加载中…</template>
      <div v-else-if="!tree.length" class="empty-tree">
        <AppIcon name="box" cls="empty-tree-icon" />
        <p>还没有账号，点击右上角「添加账号」开始</p>
      </div>
      <template v-else>
        <TreeBranch
          v-for="p in tree"
          :key="String(p.id || p.platform)"
          :node="p"
          :refreshing-ids="refreshingIds"
          @action="onAction"
        />
      </template>
    </div>
  </div>

  <!-- 添加账号 -->
  <AddAccountModal v-model:open="addOpen" :platforms="tree" @saved="onAccountSaved" />

  <!-- 重新授权 -->
  <ReauthModal v-model:open="reauthOpen" :account-id="reauthAccountId" :tree="tree" @saved="reload" />

  <!-- ZCode 活动套餐领取（浏览器过码 / 自动领取） -->
  <ZcodeClaimModal v-model:open="zcodeClaimOpen" :account-id="zcodeClaimAccountId" @claimed="reload" />

  <!-- OfficeAce 零元体验套餐（只读预览 + 显式确认开通） -->
  <OfficeAceTrialModal v-model:open="officeaceTrialOpen" :account-id="officeaceTrialAccountId" @done="reload" />

  <!-- 账号 / 分组设置（对齐旧版 #modal-rename） -->
  <AppModal v-model:open="edit.open" :title="edit.type === 'account' ? '账号设置' : '分组设置'" size="sm">
    <div v-if="edit.type === 'account' && edit.quotaExpired" class="reauth-entry">
      <div class="reauth-entry-text">
        <AppIcon name="x-circle" cls="reauth-entry-icon" />
        <span>该账号<span>{{ edit.reauthText }}</span></span>
      </div>
      <button class="btn btn-primary btn-sm" type="button" @click="reauthFromEdit">
        <AppIcon name="key" /> {{ edit.isSmsPlatform ? "重新登录" : "重新授权" }}
      </button>
    </div>
    <label class="field-label">名称</label>
    <input v-model="edit.name" class="input" maxlength="64">
    <label class="field-label">移动到</label>
    <select v-model="edit.target_id" class="input">
      <option v-for="g in editTargets" :key="g.value" :value="g.value">{{ g.label }}</option>
    </select>
    <template v-if="edit.type === 'account'">
      <label class="field-label">
        <span class="checkbox-inline"><input v-model="edit.proxy_enabled" type="checkbox"> 参与 API 反代</span>
      </label>
      <label class="field-label">
        <span class="checkbox-inline"><input v-model="edit.use_first" type="checkbox" :disabled="!edit.proxy_enabled"> 优先使用该账号</span>
        <span class="field-hint-inline">勾选后本平台优先只用该账号；它不可用（冷却 / 停用 / 额度用尽）时才轮到其它账号。多个账号勾选时按额度与闲置时间轮转。</span>
      </label>
      <label class="field-label">
        单账号并发上限
        <input v-model="edit.max_concurrency" class="input" type="number" min="0" max="64" step="1" :placeholder="editConcurrencyPlaceholder">
        <span class="field-hint-inline">{{ editConcurrencyHint }}</span>
      </label>
    </template>
    <button class="btn btn-primary" style="margin-top: 14px; width: 100%" type="button" @click="saveEdit">保存</button>
  </AppModal>

  <!-- 新建分组 -->
  <AppModal v-model:open="groupModal.open" title="新建分组" size="sm">
    <label class="field-label">分组名称</label>
    <input v-model="groupModal.name" class="input" maxlength="64" placeholder="新分组名称：" @keydown.enter="saveGroup">
    <div class="add-actions">
      <button class="btn btn-primary" type="button" @click="saveGroup">创建</button>
      <button class="btn btn-ghost" type="button" @click="groupModal.open = false">取消</button>
    </div>
  </AppModal>

  <!-- 自定义提供商弹窗（新建/编辑） -->
  <AppModal v-model:open="provider.open" :title="provider.id ? '编辑自定义提供商' : '添加自定义提供商'">
    <label class="field-label">提供商名称</label>
    <input v-model="provider.name" class="input" placeholder="例如：MyRelay / 公司中转">
    <label class="field-label">Base URL（填到域名或 /v1 一级均可，系统请求 {base}/chat/completions 与 {base}/models）</label>
    <input v-model="provider.baseUrl" class="input" placeholder="例如：https://api.example.com 或 https://api.example.com/v1">
    <label class="field-label">路由前缀（选填）</label>
    <input v-model="provider.slug" class="input" placeholder="例如：myrelay">
    <div class="muted" style="font-size: 12px; margin: 4px 0 8px">
      {{ provider.id ? `当前前缀：${provider.slug}（修改后客户端需改用新前缀）` : "选填：客户端用「前缀/模型」指定该提供商的模型（如 myrelay/gpt-x），留空按名称自动生成" }}
    </div>
    <div v-if="provider.id" class="add-vendor-row">
      <label class="field-label">图标（自动从上游站点抓取）</label>
      <img :src="`/api/providers/${provider.id}/icon?v=${provider.iconBust}`" class="stat-logo" alt="" style="width: 28px; height: 28px; border-radius: 6px; vertical-align: middle" @error="hideImg">
      <button class="btn btn-ghost btn-sm" style="margin-left: 8px" type="button" @click="refreshProviderIcon"><AppIcon name="refresh" /> 重新获取</button>
    </div>
    <label class="field-label">静态模型表（选填，每行一个；模型清单拉取失败时兜底）</label>
    <textarea v-model="provider.staticModels" class="input" rows="4" placeholder="gpt-4o&#10;deepseek-v4-pro"></textarea>
    <template v-if="!provider.id">
      <label class="field-label">初始 API Key（选填，每行一个；创建时一并添加为该提供商的账号）</label>
      <textarea v-model="provider.initialKeys" class="input" rows="4" placeholder="sk-xxxxxxxx&#10;sk-yyyyyyyy"></textarea>
      <div class="muted" style="font-size: 12px; margin: 4px 0 0">保存时会并发请求 {base}/models 测活，失败的 Key 自动跳过并在结果里提示</div>
    </template>
    <div class="add-actions">
      <button class="btn btn-primary" type="button" :disabled="providerSaving" @click="saveProvider"><AppIcon name="check" /> 保存</button>
      <button class="btn btn-ghost" type="button" @click="provider.open = false">取消</button>
    </div>
  </AppModal>
</template>