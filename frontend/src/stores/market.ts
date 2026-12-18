/** 插件中心 / 插件市场 / Magpie 运行时。 */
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

export interface RuntimeState {
  running?: boolean;
  available?: boolean;
  bin?: string;
  port?: number | string;
  plugins?: number;
  providers?: number;
  error?: string;
  errors?: string[];
}

export interface AuthPrompt {
  key?: string;
  type?: string;
  message?: string;
  label?: string;
  placeholder?: string;
  options?: Array<{ value?: string; label?: string; hint?: string }>;
}

export interface AuthMethod {
  index: number;
  label: string;
  type: string;
  prompts?: AuthPrompt[];
  keyless?: boolean;
  keyAsked?: boolean;
  /** 宿主按官方 keyPrompt 规则算好的「是否还要单独的 Key 框」。 */
  needsKey?: boolean;
  customAuthorize?: boolean;
  /** 插件自己写的说明。 */
  instructions?: string;
  /** 要读运行 Magpie 那台机器上的本机客户端。 */
  localOnly?: boolean;
  file?: { field?: string; accept?: string; maxBytes?: number } | null;
  import?: boolean;
}

export interface AuthOption {
  key: string;
  on?: boolean;
  label?: string;
  description?: string;
  labels?: Record<string, string>;
  descriptions?: Record<string, string>;
}

export interface MagpieProvider {
  id: string;
  name: string;
  platform?: string;
  accounts?: number;
  npm?: string;
  models?: unknown[];
  capabilities?: string[];
  auth?: {
    configured?: boolean;
    current?: { accountId?: string } | null;
    methods?: AuthMethod[];
    options?: AuthOption[];
  };
}

export const useMarketStore = defineStore("market", () => {
  const entries = ref<MarketEntry[]>([]);
  const runtimes = ref<Record<string, RuntimeState>>({});
  const warnings = ref<string[]>([]);
  const providers = ref<MagpieProvider[]>([]);
  const entriesLoading = ref(false);
  const entriesError = ref("");
  const providersLoading = ref(false);
  const providersError = ref("");

  async function load(force = false): Promise<void> {
    entriesLoading.value = true;
    entriesError.value = "";
    try {
      const res = await http.get<{
        entries?: MarketEntry[];
        runtimes?: Record<string, RuntimeState>;
        warnings?: string[];
      }>(`/api/plugin-market/entries?refresh=${force ? 1 : 0}`);
      entries.value = res.entries || [];
      runtimes.value = res.runtimes || runtimes.value;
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

  async function toggleEnabled(id: string, enabled: boolean): Promise<void> {
    await http.post("/api/plugin-market/enable", { id, enabled });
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

  /* ---------- Magpie 运行时 ---------- */
  async function loadProviders(): Promise<void> {
    if (providersLoading.value) return;
    providersLoading.value = true;
    providersError.value = "";
    try {
      const res = await http.get<{ runtime?: RuntimeState; providers?: MagpieProvider[]; error?: string }>("/api/plugin-market/magpie/providers");
      providers.value = res.providers || [];
      runtimes.value = { ...runtimes.value, magpie: res.runtime || {} };
      providersError.value = res.error || "";
    } catch (e) {
      providersError.value = (e as Error).message;
      throw e;
    } finally {
      providersLoading.value = false;
    }
  }

  async function runtimeAction(kind: "start" | "reload" | "stop"): Promise<void> {
    await http.post(`/api/plugin-market/magpie/${kind}`, {});
    await loadProviders();
  }

  async function connectMagpie(): Promise<{ provider?: { name?: string }; providers?: string[] }> {
    const res = await http.post<{ provider?: { name?: string }; providers?: string[] }>("/api/plugin-market/magpie/connect", {});
    await usePlatformStore().forceRefresh();
    return res;
  }

  async function providerModels(id: string): Promise<unknown> {
    return http.get(`/api/plugin-market/magpie/models/${encodeURIComponent(id)}`);
  }

  async function providerCall(id: string, kind: "usage" | "checkin"): Promise<unknown> {
    const res = await http.post<{ result?: unknown }>(`/api/plugin-market/magpie/${kind}`, { provider: id });
    return res.result ?? res;
  }

  async function setProviderOption(providerId: string, key: string, value: boolean): Promise<void> {
    const res = await http.post<{ declared?: Array<{ key: string; on?: boolean }> }>(
      `/api/plugin-market/magpie/providers/${encodeURIComponent(providerId)}/options`,
      { options: { [key]: value } },
    );
    const provider = providers.value.find((p) => p.id === providerId);
    if (provider) {
      const echoed = new Map((res?.declared || []).map((o) => [o.key, o]));
      for (const option of provider.auth?.options || []) {
        const current = echoed.get(option.key);
        if (current) option.on = current.on === true;
      }
    }
  }

  async function importCurrent(platform: string): Promise<{ created?: boolean; uid?: string }> {
    return http.post(`/api/magpie/platforms/${encodeURIComponent(platform)}/import-current`, {});
  }

  return {
    entries, runtimes, warnings, providers, entriesLoading, entriesError, providersLoading, providersError,
    load, find, refreshAfterChange, install, uninstall, toggleEnabled, cleanupPreview, cleanupRun,
    installZip, installGithub, loadProviders, runtimeAction, connectMagpie, providerModels, providerCall,
    setProviderOption, importCurrent,
  };
});