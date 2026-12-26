/** 插件中心 / 插件市场（本仓库平台包与外部 Python 插件）。 */
import { defineStore } from "pinia";
import { ref } from "vue";

import { http } from "@/api/http";
import { usePlatformStore } from "@/stores/platform";

export interface MarketEntry {
  id: string;
  name: string;
  title?: string;
  description?: string;
  version?: string;
  source: string;
  runtime?: string;
  publisher?: string;
  publisherLabel?: string;
  compatibility?: string;
  compatibilityLabel?: string;
  compatibilityNote?: string;
  installable?: boolean;
  installed?: boolean;
  external?: boolean;
  enabled?: boolean;
  updateAvailable?: boolean;
  installedVersion?: string;
  latestVersion?: string;
  package?: string;
  overlaid?: boolean;
  bundledVersion?: string;
  origin?: {
    kind?: "github" | "url" | "zip" | string;
    url?: string;
    filename?: string;
    version?: string;
    installedAt?: string;
  } | null;
  icon?: string;
  repository?: string;
  providers?: string[];
  capabilityLabels?: string[];
  permissionLabels?: string[];
  meta?: Record<string, any>;
}

interface CatalogPayload {
  entries?: MarketEntry[];
  warnings?: string[];
  updates?: { checkedAt?: number; error?: string; count?: number };
}

export const useMarketStore = defineStore("market", () => {
  const entries = ref<MarketEntry[]>([]);
  const warnings = ref<string[]>([]);
  const entriesLoading = ref(false);
  const entriesError = ref("");
  const updatesCheckedAt = ref(0);
  const updatesError = ref("");

  function applyPayload(res: CatalogPayload): void {
    entries.value = res.entries || [];
    warnings.value = res.warnings || [];
    if (res.updates) {
      updatesCheckedAt.value = Number(res.updates.checkedAt || 0);
      if (res.updates.error !== undefined) updatesError.value = res.updates.error || "";
    }
  }

  async function load(force = false): Promise<void> {
    entriesLoading.value = true;
    entriesError.value = "";
    try {
      const res = await http.get<CatalogPayload>(`/api/plugin-market/entries?refresh=${force ? 1 : 0}`);
      applyPayload(res);
    } catch (e) {
      entriesError.value = (e as Error).message;
      throw e;
    } finally {
      entriesLoading.value = false;
    }
  }

  /** 检查插件独立发行版更新（联网 GitHub Releases；失败在 updates.error 返回） */
  async function checkUpdates(force = true): Promise<{ count: number; error: string }> {
    const res = await http.post<CatalogPayload>("/api/plugin-market/check-updates", { force });
    applyPayload(res);
    const count = Number(res.updates?.count || 0);
    const error = res.updates?.error || "";
    updatesError.value = error;
    return { count, error };
  }

  function find(id: string): MarketEntry | undefined {
    return entries.value.find((e) => e.id === id);
  }

  /** 市场动作后热刷新：目录 + 平台清单 */
  async function refreshAfterChange(): Promise<void> {
    await load().catch(() => undefined);
    await usePlatformStore().forceRefresh();
  }

  async function install(id: string): Promise<void> {
    await http.post("/api/plugin-market/install", { id });
    await refreshAfterChange();
  }

  async function uninstall(id: string, force = false): Promise<void> {
    await http.post("/api/plugin-market/uninstall", { id, force });
    await refreshAfterChange();
  }

  /** 升级已安装插件到其独立发行版最新版 / 从外部来源重新拉取 */
  async function update(id: string): Promise<{
    ok?: boolean; updated?: boolean; version?: string; previousVersion?: string;
  }> {
    const res = await http.post<{
      ok?: boolean; updated?: boolean; version?: string; previousVersion?: string;
    }>("/api/plugin-market/update", { id });
    await refreshAfterChange();
    return res;
  }

  /** 移除独立更新覆盖包，还原为软件主体随附版本 */
  async function revert(id: string): Promise<void> {
    await http.post("/api/plugin-market/revert", { id });
    await refreshAfterChange();
  }

  async function cleanupPreview(): Promise<{ candidates?: Array<{ title?: string; runtime?: string; id?: string }>; kept?: number }> {
    return http.post("/api/plugin-market/cleanup-unused", { dryRun: true });
  }

  async function cleanupRun(): Promise<{ removed?: Array<{ title?: string }>; failed?: Array<{ title?: string }> }> {
    const res = await http.post<{ removed?: Array<{ title?: string }>; failed?: Array<{ title?: string }> }>("/api/plugin-market/cleanup-unused", {});
    if (res.removed?.length) await refreshAfterChange();
    return res;
  }

  async function installZip(file: File): Promise<string> {
    const form = new FormData();
    form.append("zip_file", file);
    const res = await http.upload<{ key: string }>("/api/platforms/center/install-zip", form);
    return res.key;
  }

  async function installGithub(url: string): Promise<string> {
    const res = await http.post<{ key: string }>("/api/platforms/center/install-github", { url });
    return res.key;
  }

  return {
    entries, warnings, entriesLoading, entriesError, updatesCheckedAt, updatesError,
    load, find, refreshAfterChange, install, uninstall, update, revert, checkUpdates,
    cleanupPreview, cleanupRun, installZip, installGithub,
  };
});