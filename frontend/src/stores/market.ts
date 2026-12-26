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
  icon?: string;
  repository?: string;
  providers?: string[];
  capabilityLabels?: string[];
  permissionLabels?: string[];
  meta?: Record<string, any>;
}

export const useMarketStore = defineStore("market", () => {
  const entries = ref<MarketEntry[]>([]);
  const warnings = ref<string[]>([]);
  const entriesLoading = ref(false);
  const entriesError = ref("");

  async function load(force = false): Promise<void> {
    entriesLoading.value = true;
    entriesError.value = "";
    try {
      const res = await http.get<{
        entries?: MarketEntry[];
        warnings?: string[];
      }>(`/api/plugin-market/entries?refresh=${force ? 1 : 0}`);
      entries.value = res.entries || [];
      warnings.value = res.warnings || [];
    } catch (e) {
      entriesError.value = (e as Error).message;
      throw e;
    } finally {
      entriesLoading.value = false;
    }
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
    entries, warnings, entriesLoading, entriesError,
    load, find, refreshAfterChange, install, uninstall,
    cleanupPreview, cleanupRun, installZip, installGithub,
  };
});