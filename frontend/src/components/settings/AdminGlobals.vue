<script setup lang="ts">
import { onMounted, reactive } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { useUiStore } from "@/stores/ui";

interface WbModel { id: string; name?: string; rate?: number }
interface WbIntlRes {
  daily_model?: string;
  daily_web?: boolean;
  web_turn_timeout?: number | string | null;
  models?: WbModel[];
  overridden?: { daily_model?: boolean; daily_web?: boolean; web_turn_timeout?: boolean };
}

interface CooldownRes {
  choices?: Array<{ id: string; label: string }>;
  modes?: Record<string, string>;
  mode_labels?: Record<string, string>;
}

interface AutoUpdateItem {
  id?: string;
  title?: string;
  from?: string;
  to?: string;
  error?: string;
}
interface AutoUpdateLast {
  at?: number;
  ok?: boolean;
  error?: string;
  updated?: AutoUpdateItem[];
  failed?: AutoUpdateItem[];
}
interface AutoUpdateRes {
  enabled?: boolean;
  intervalHours?: number;
  last?: AutoUpdateLast;
  ok?: boolean;
}

const ui = useUiStore();

/* ---------- WorkBuddy 国际版 ---------- */
const wb = reactive({
  daily_model: "",
  daily_web: false,
  web_turn_timeout: "" as string | number,
  models: [] as WbModel[],
  status: "",
  saving: false,
});

function applyWb(res: WbIntlRes): void {
  if (!res) return;
  wb.daily_model = res.daily_model || "";
  wb.daily_web = !!res.daily_web;
  wb.web_turn_timeout = res.web_turn_timeout ?? "";
  wb.models = res.models || [];
  const ov = res.overridden || {};
  const fromDefault: string[] = [];
  if (!ov.daily_model) fromDefault.push("每日活跃模型");
  if (!ov.daily_web) fromDefault.push("网页通道开关");
  if (!ov.web_turn_timeout) fromDefault.push("等待上限");
  wb.status = fromDefault.length ? `未覆盖项仍用环境变量/内置默认：${fromDefault.join("、")}` : "三项均由面板设置";
}

function wbModelLabel(m: WbModel): string {
  const rate = typeof m.rate === "number" ? `x${m.rate.toFixed(2)}` : "";
  const tag = m.rate === 0 ? "免费档" : rate;
  return [m.name ? `${m.id}（${m.name}）` : m.id, tag].filter(Boolean).join(" · ");
}

async function loadWb(): Promise<void> {
  try { applyWb(await http.get<WbIntlRes>("/api/settings/wbintl")); } catch { /* 静默 */ }
}

async function saveWb(): Promise<void> {
  wb.saving = true;
  try {
    applyWb(await http.post<WbIntlRes>("/api/settings/wbintl", {
      wbintl_daily_model: wb.daily_model.trim(),
      wbintl_daily_web: wb.daily_web,
      wbintl_web_turn_timeout: String(wb.web_turn_timeout).trim(),
    }));
    ui.toast("国际版设置已保存并立即生效", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    wb.saving = false;
  }
}

async function resetWb(): Promise<void> {
  const ok = await ui.confirm({ message: "把国际版三项设置全部恢复为默认值？", confirmText: "恢复默认" });
  if (!ok) return;
  try {
    applyWb(await http.post<WbIntlRes>("/api/settings/wbintl/reset", {}));
    ui.toast("已恢复默认值", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

/* ---------- 反代冷却消除 ---------- */
const cd = reactive({
  choices: [] as Array<{ id: string; label: string }>,
  modes: {} as Record<string, string>,
  labels: { off: "关闭", any: "无差别消除", balance: "有余额消除" } as Record<string, string>,
  status: "",
  saving: false,
});

function applyCd(res: CooldownRes): void {
  cd.choices = res.choices || [];
  cd.modes = res.modes || {};
  cd.labels = res.mode_labels || cd.labels;
  const on = Object.values(cd.modes).filter((m) => m && m !== "off");
  cd.status = on.length ? `已对 ${on.length} 个平台启用自动解冷却` : "当前全部平台关闭（保持既有行为）";
}

async function loadCd(): Promise<void> {
  try {
    const res = await http.get<CooldownRes>("/api/settings/cooldown");
    cd.modes = {};
    for (const c of res.choices || []) cd.modes[c.id] = res.modes?.[c.id] || "off";
    cd.choices = res.choices || [];
    cd.labels = res.mode_labels || cd.labels;
    const on = Object.values(cd.modes).filter((m) => m && m !== "off");
    cd.status = on.length ? `已对 ${on.length} 个平台启用自动解冷却` : "当前全部平台关闭（保持既有行为）";
  } catch { /* 静默 */ }
}

async function saveCd(): Promise<void> {
  cd.saving = true;
  try {
    applyCd(await http.post<CooldownRes>("/api/settings/cooldown", { modes: { ...cd.modes } }));
    ui.toast("冷却消除设置已保存并立即生效", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    cd.saving = false;
  }
}

/* ---------- 插件自动更新 ---------- */
const autoUpd = reactive({
  enabled: true,
  intervalHours: 6,
  last: {} as AutoUpdateLast,
  saving: false,
});

function applyAutoUpd(res: AutoUpdateRes): void {
  if (!res) return;
  autoUpd.enabled = res.enabled !== false;
  autoUpd.intervalHours = Number(res.intervalHours || 6);
  autoUpd.last = res.last || {};
}

async function loadAutoUpd(): Promise<void> {
  try { applyAutoUpd(await http.get<AutoUpdateRes>("/api/plugin-market/auto-update")); } catch { /* 静默 */ }
}

async function saveAutoUpd(): Promise<void> {
  autoUpd.saving = true;
  try {
    applyAutoUpd(await http.post<AutoUpdateRes>("/api/plugin-market/auto-update", { enabled: autoUpd.enabled }));
    ui.toast(autoUpd.enabled ? "已开启插件自动更新" : "已关闭插件自动更新", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    autoUpd.saving = false;
  }
}

function autoUpdStatus(): string {
  const last = autoUpd.last || {};
  const at = Number(last.at || 0);
  if (!at) return "尚未执行过自动检查";
  const when = new Date(at * 1000).toLocaleString();
  if (last.error) return `上次自动检查（${when}）失败：${last.error}`;
  const updated = last.updated || [];
  const failed = last.failed || [];
  const parts: string[] = [];
  if (updated.length) {
    parts.push(`已自动更新 ${updated.map((u) => `${u.title || u.id} ${u.from ? `v${u.from} ` : ""}→ v${u.to || "?"}`).join("、")}`);
  }
  if (failed.length) {
    parts.push(`${failed.length} 个更新失败：${failed.map((f) => `${f.title || f.id}（${f.error || "未知错误"}）`).join("、")}`);
  }
  if (!parts.length) parts.push("未发现可更新插件");
  return `上次自动检查（${when}）：${parts.join("；")}`;
}

onMounted(() => {
  void loadWb();
  void loadCd();
  void loadAutoUpd();
});
</script>

<template>
  <div class="card settings-card">
    <h3><AppIcon name="refresh" /> 插件自动更新</h3>
    <p class="settings-desc">
      <strong>默认开启</strong>：后台每 {{ autoUpd.intervalHours }} 小时检查一次插件独立发行版（GitHub Releases），发现新版本自动升级并立即生效，无需在插件中心手动更新。
    </p>
    <details class="settings-help">
      <summary>覆盖范围说明</summary>
      <div class="settings-help-body">
        <p>关闭后不再自动检查与更新，仍可在插件中心手动「检查更新」并逐个更新。</p>
        <p>仅覆盖走插件发行索引的内置平台包；外部插件（zip / GitHub 安装）仍需手动「从来源更新」。</p>
      </div>
    </details>
    <div class="settings-form">
      <label class="settings-check">
        <input v-model="autoUpd.enabled" type="checkbox">
        <span class="settings-check-text">自动检查并更新插件</span>
      </label>
    </div>
    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="autoUpd.saving" @click="saveAutoUpd">
        <AppIcon name="check-circle" /> {{ autoUpd.saving ? "保存中…" : "保存" }}
      </button>
    </div>
    <p class="settings-note">{{ autoUpdStatus() }}</p>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="server" /> WorkBuddy 国际版</h3>
    <p class="settings-desc">
      影响<strong>所有用户</strong>：后台「每日活跃」用哪个模型、是否走网页端云会话。保存后立即生效，无需重启。
    </p>
    <div class="settings-callout settings-callout-warn">
      <AppIcon name="help" />
      <div>每日活跃模型应保持<strong>免费档</strong>（上游标 <code>x0.00</code>）——账号额度耗尽后，只有免费档还能调通，换成收费模型会让没额度的账号连每日活跃都跑不动。</div>
    </div>
    <div class="settings-form">
      <div class="settings-field is-medium">
        <label for="wbintl-daily-model">每日活跃模型</label>
        <input id="wbintl-daily-model" v-model="wb.daily_model" class="input" list="wbintl-model-list" maxlength="64" autocomplete="off">
        <p class="settings-hint">留空保存 = 回到默认；也可以点「恢复默认值」把三项一起复位。</p>
      </div>
      <datalist id="wbintl-model-list">
        <option v-for="m in wb.models" :key="m.id" :value="m.id">{{ wbModelLabel(m) }}</option>
      </datalist>
      <label class="settings-check">
        <input v-model="wb.daily_web" type="checkbox">
        <span class="settings-check-text">
          <span>每日活跃走网页端云会话</span>
          <span class="settings-check-hint">关掉后只发一条桌面身份对话，不会计入官方每日活跃奖励</span>
        </span>
      </label>
      <div class="settings-field is-short">
        <label for="wbintl-web-timeout">网页会话等待上限（秒）</label>
        <input id="wbintl-web-timeout" v-model="wb.web_turn_timeout" class="input" type="number" min="10" max="600">
      </div>
    </div>
    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="wb.saving" @click="saveWb">
        <AppIcon name="check-circle" /> {{ wb.saving ? "保存中…" : "保存" }}
      </button>
      <button class="btn btn-ghost" type="button" @click="resetWb"><AppIcon name="refresh" /> 恢复默认值</button>
    </div>
    <p class="settings-note">{{ wb.status }}</p>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="refresh" /> 反代冷却消除</h3>
    <p class="settings-desc">
      每个平台独立选择一种模式：该平台下<strong>参与反代的账号全部进入冷却</strong>时触发，保存后立即生效、无需重启。
    </p>
    <details class="settings-help">
      <summary>各模式说明</summary>
      <div class="settings-help-body">
        <ul>
          <li><strong>关闭</strong>：不动冷却，保持既有行为。</li>
          <li><strong>无差别消除</strong>：把该平台所有账号全部解冷却、恢复可用。适合上游把整个平台账号一起限额/风控的场景；上游真故障时会「冷却→清除→再冷却」反复重试。</li>
          <li><strong>有余额消除</strong>：只解额度快照仍有余额的账号；额度确认为 0 或查不到额度的账号保持冷却，不会反复空打上游。</li>
        </ul>
        <p>登录失效（凭证过期）的账号在任何模式下都不会被清冷却，请重新授权。</p>
      </div>
    </details>
    <div class="settings-form">
      <div class="settings-field">
        <span class="settings-field-label">平台冷却处理模式</span>
        <div class="cooldown-mode-group">
          <label v-for="c in cd.choices" :key="c.id" class="cooldown-mode">
            <span class="cooldown-mode-name">{{ c.label }}</span>
            <select v-model="cd.modes[c.id]" class="input cooldown-mode-select" :aria-label="`${c.label}冷却处理模式`">
              <option v-for="(text, value) in cd.labels" :key="value" :value="value">{{ text }}</option>
            </select>
          </label>
        </div>
      </div>
    </div>
    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="cd.saving" @click="saveCd">
        <AppIcon name="check-circle" /> {{ cd.saving ? "保存中…" : "保存" }}
      </button>
    </div>
    <p class="settings-note">{{ cd.status }}</p>
  </div>
</template>
