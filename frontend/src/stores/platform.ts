/** 平台清单（manifest）：/api/platforms/meta 是唯一来源。 */
import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { http } from "@/api/http";
import type { PlatformMeta } from "@/api/types";

const staticVer = () => window.__BOOT__?.staticVer || {};

function isCustomKey(key: string): boolean {
  return String(key || "").startsWith("custom:");
}

export const usePlatformStore = defineStore("platform", () => {
  const list = ref<PlatformMeta[]>([]);
  const loaded = ref(false);
  let inflight: Promise<void> | null = null;

  const byKey = computed(() => new Map(list.value.map((p) => [p.key, p])));

  const fixed = computed(() => list.value.filter((p) => !isCustomKey(p.key)));

  /** 添加账号下拉：固定平台树根/添加顺序 */
  const orderKeys = computed(() =>
    fixed.value.filter((p) => p.addable).sort((a, b) => (a.order || 100) - (b.order || 100)).map((p) => p.key),
  );

  /** 无 OAuth 入口（短信登录/粘贴），凭证框常驻 */
  const manualPlatforms = computed(() =>
    fixed.value.filter((p) => p.auth?.type === "sms" || p.auth?.type === "paste-only").map((p) => p.key),
  );

  /** OAuth + 「粘贴凭证」兜底切换 */
  const oauthPasteFallback = computed(() =>
    fixed.value.filter((p) => p.auth?.type === "url-poll" && p.paste).map((p) => p.key),
  );

  /** 账号行展示 token 掩码的平台 */
  const tokenInfoPlatforms = computed(() =>
    fixed.value.filter((p) => p.credentialDisplay === "mask_token").map((p) => p.key),
  );

  const customPlatforms = computed(() => list.value.filter((p) => isCustomKey(p.key)));

  function isCustom(platform: string): boolean {
    return isCustomKey(platform);
  }

  function meta(key: string): PlatformMeta | null {
    return byKey.value.get(key) || null;
  }

  function smsFlowOf(platform: string): Record<string, any> | null {
    return meta(platform)?.auth?.sms || null;
  }

  /** 同时支持「手机验证码」与「粘贴 Cookie / 凭证」的平台：需要方式切换。 */
  function hasBothLoginFlows(platform: string): boolean {
    return !!smsFlowOf(platform) && manualPlatforms.value.includes(platform) && !!meta(platform)?.paste;
  }

  function label(platform: string): string {
    if (!platform) return "";
    const m = meta(platform);
    if (m) return m.label || platform;
    return platform;
  }

  /** 平台的备注名前缀（「添加账号」输入框默认值 / 前缀替换用） */
  function namePrefix(platform: string): string {
    const m = meta(platform);
    if (!m) return label(platform) || platform || "";
    if (isCustomKey(platform)) return m.namePrefix || m.label;
    return m.extra?.pluginProvider || m.namePrefix || m.label;
  }

  function withVersion(path: string, key: string): string {
    const ver = staticVer()[key];
    return ver ? `${path}?v=${ver}` : path;
  }

  function logo(key: string): string {
    const m = meta(key);
    return m?.logo ? withVersion(`/static/logos/${m.logo}`, key) : "";
  }

  function glyph(key: string): string {
    return meta(key)?.glyph || "";
  }

  function statLogo(key: string): string {
    const file = meta(key)?.extra?.statLogo;
    if (!file) return "";
    return withVersion(`/static/logos/${file}`, String(file).replace(/\.[^.]+$/, ""));
  }

  async function refresh(): Promise<void> {
    if (!inflight) {
      inflight = http
        .get<{ platforms: PlatformMeta[] }>("/api/platforms/meta")
        .then((res) => {
          list.value = res.platforms || [];
          loaded.value = true;
        })
        .finally(() => { inflight = null; });
    }
    return inflight;
  }

  async function ensure(): Promise<void> {
    if (loaded.value) return;
    try {
      await refresh();
    } catch (e) {
      console.warn("[platforms] 清单加载失败", e);
    }
  }

  /** 强制重取：插件市场安装/启停/卸载后立即生效。 */
  async function forceRefresh(): Promise<void> {
    loaded.value = false;
    await refresh().catch((e) => console.warn("[platforms] 清单刷新失败", e));
  }

  return {
    list, loaded, byKey, fixed, orderKeys, manualPlatforms, oauthPasteFallback, tokenInfoPlatforms, customPlatforms,
    isCustom, meta, smsFlowOf, hasBothLoginFlows, label, namePrefix, logo, glyph, statLogo, ensure, refresh, forceRefresh,
  };
});

/* 平台独立工具：供组件模板直接调用 */
export function assetIconSrc(value: unknown): string {
  const raw = String(value || "").trim();
  if (!raw) return "";
  if (/^(https?:\/\/|data:image\/|\/api\/|\/static\/)/i.test(raw)) return raw;
  if (/^[A-Za-z0-9._-]+\.(svg|png|webp|jpe?g|gif)$/i.test(raw)) return `/static/logos/${raw}`;
  return "";
}

export function isMonoIcon(src: string): boolean {
  return String(src || "").includes("/static/plugin-icons/mono/");
}