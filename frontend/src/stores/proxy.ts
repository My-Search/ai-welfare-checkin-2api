/** API 反代相关共享状态：API Key 列表、模型目录、在线测试台开关。 */
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { http } from "@/api/http";

export interface ApiKeyRow {
  id: string;
  name: string;
  key: string;
  enabled: boolean | number;
  request_count?: number;
  last_used_at?: number | null;
  [k: string]: any;
}

export interface CatalogModel {
  id: string;
  name?: string;
  rate?: number | null;
  [k: string]: any;
}

export interface CatalogGroup {
  platform: string;
  label: string;
  source?: "dynamic" | "builtin" | "static" | string;
  fetched_at?: number | null;
  error?: string;
  models: CatalogModel[];
  [k: string]: any;
}

export interface ProxyStatus {
  catalog?: CatalogGroup[];
  [k: string]: any;
}

export type ModelMode = "id" | "name";
const MODEL_MODE_KEY = "proxy-model-mode";

export interface ModelLabel {
  text: string;
  isName: boolean;
}

export const useProxyStore = defineStore("proxy", () => {
  const apiKeys = ref<ApiKeyRow[]>([]);
  const apiKeysLoaded = ref(false);
  const catalog = ref<CatalogGroup[]>([]);
  const catalogLoaded = ref(false);
  const catalogError = ref("");
  const status = ref<ProxyStatus | null>(null);
  const modelMode = ref<ModelMode>((() => {
    try { return localStorage.getItem(MODEL_MODE_KEY) === "name" ? "name" : "id"; } catch { return "id"; }
  })());

  const enabledKeys = computed(() => apiKeys.value.filter((k) => !!k.enabled));

  function setModelMode(mode: ModelMode): void {
    if (mode !== "id" && mode !== "name") return;
    modelMode.value = mode;
    try { localStorage.setItem(MODEL_MODE_KEY, mode); } catch { /* 忽略 */ }
  }

  /** 该模型在「名称」模式下展示的文本：优先上游 name，缺失/占位（"-"）回退 ID。 */
  function modelLabel(m: CatalogModel): ModelLabel {
    const fallback: ModelLabel = { text: m.id, isName: false };
    if (modelMode.value !== "name") return fallback;
    const name = String(m.name || "").trim();
    if (!name || name === "-") return fallback;
    return { text: name, isName: true };
  }

  async function loadApiKeys(): Promise<void> {
    const res = await http.get<{ keys: ApiKeyRow[] }>("/api/apikeys");
    apiKeys.value = res.keys || [];
    apiKeysLoaded.value = true;
  }

  async function loadStatus(force = false, platform = ""): Promise<void> {
    const params = new URLSearchParams();
    if (force) params.set("refresh_models", "1");
    if (platform) params.set("platform", platform);
    const query = params.toString();
    try {
      const res = await http.get<ProxyStatus>(`/api/proxy/status${query ? `?${query}` : ""}`);
      status.value = res;
      catalog.value = res.catalog || [];
      catalogLoaded.value = true;
      catalogError.value = "";
    } catch (e) {
      catalogError.value = (e as Error).message;
      throw e;
    }
  }

  /* ---------- 在线测试台（全局弹窗） ---------- */
  const playgroundOpen = ref(false);
  const playgroundModel = ref<string>("");

  function openPlayground(modelFull?: string): void {
    playgroundModel.value = modelFull || "";
    playgroundOpen.value = true;
  }

  function closePlayground(): void {
    playgroundOpen.value = false;
  }

  return {
    apiKeys, apiKeysLoaded, enabledKeys, catalog, catalogLoaded, catalogError, status, modelMode,
    setModelMode, modelLabel, loadApiKeys, loadStatus, playgroundOpen, playgroundModel, openPlayground, closePlayground,
  };
});