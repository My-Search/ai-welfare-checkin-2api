<script setup lang="ts">
import { onMounted, reactive } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { useUiStore } from "@/stores/ui";
import { fmtTime } from "@/utils/format";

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

interface PluginAutoRes {
  autoupdate?: { magpie?: boolean };
  overridden?: { magpie?: boolean };
  interval_hours?: number;
}

interface AutoReport {
  checked_at?: number;
  items?: Array<{ action?: string; [k: string]: unknown }>;
  warnings?: unknown[];
  results?: Array<{ ok?: boolean }>;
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
const au = reactive({
  magpie: true,
  status: "",
  reportText: "",
  saving: false,
  checking: false,
});

function applyAuto(res: PluginAutoRes): void {
  au.magpie = res.autoupdate?.magpie !== false;
  const overridden = res.overridden || {};
  const state = [au.magpie ? "Magpie 自动更新" : "Magpie 已关闭"];
  const interval = Number(res.interval_hours ?? 6);
  const timer = interval <= 0 ? "后台检查已关闭（环境变量）" : `每 ${interval} 小时检查`;
  au.status = state.join(" · ") + ` · ${timer}` + (!overridden.magpie ? "（Magpie仍用默认开启）" : "");
}

function renderReport(report?: AutoReport | null): void {
  if (!report || !report.checked_at) { au.reportText = ""; return; }
  const items = report.items || [];
  const parts = [`最近检查 ${fmtTime(report.checked_at)}`];
  if (!items.length) parts.push("（无已安装插件）");
  else {
    const counts = { updated: 0, failed: 0, skip: 0 };
    for (const item of items) {
      if (item.action === "updated") counts.updated++;
      else if (item.action === "failed") counts.failed++;
      else counts.skip++;
    }
    parts.push(`更新 ${counts.updated} · 失败 ${counts.failed} · 跳过 ${counts.skip}`);
  }
  const warnings = (report.warnings || []).length;
  if (warnings) parts.push(`目录告警 ${warnings} 条`);
  au.reportText = parts.join(" · ");
}

async function loadAuto(): Promise<void> {
  try {
    applyAuto(await http.get<PluginAutoRes>("/api/settings/plugins"));
  } catch { /* 静默 */ }
  try {
    const res = await http.get<{ report?: AutoReport }>("/api/settings/plugins/report");
    renderReport(res.report);
  } catch { /* 静默 */ }
}

async function saveAuto(): Promise<void> {
  au.saving = true;
  try {
    applyAuto(await http.post<PluginAutoRes>("/api/settings/plugins", { magpie: au.magpie }));
    ui.toast("插件自动更新设置已保存", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    au.saving = false;
  }
}

async function resetAuto(): Promise<void> {
  const ok = await ui.confirm({ message: "把 Magpie 插件的自动更新恢复为默认开启？", confirmText: "恢复默认" });
  if (!ok) return;
  try {
    applyAuto(await http.post<PluginAutoRes>("/api/settings/plugins/reset", {}));
    ui.toast("已恢复默认：Magpie 插件自动更新", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function checkNow(): Promise<void> {
  au.checking = true;
  try {
    const res = await http.post<{ report: AutoReport }>("/api/settings/plugins/check", {});
    renderReport(res.report);
    const counts = (res.report.results || []).filter((r) => r.ok).length;
    ui.toast(`检查完成：更新 ${counts} 个插件`, counts ? "ok" : "");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    au.checking = false;
  }
}

onMounted(() => {
  void loadWb();
  void loadCd();
  void loadAuto();
});
</script>

<template>
  <div class="card settings-card">
    <h3><AppIcon name="server" /> WorkBuddy 国际版（全局设置）</h3>
    <p class="muted">
      仅管理员可改，改完<strong>立即生效、无需重启</strong>。这些值影响<strong>所有用户</strong>：
      后台「每日活跃」用哪个模型、是否走网页端云会话。<br>
      ⚠️ 每日活跃模型应保持<strong>免费档</strong>（上游标 <code>x0.00</code>）——账号额度耗尽后
      只有免费档还能调通，换成收费模型会让没额度的账号连每日活跃都跑不动。<br>
      留空并保存 = 该值回到默认；也可以直接点「恢复默认值」把三项一起复位。
    </p>
    <div class="settings-row">
      <label class="field-label" for="wbintl-daily-model">每日活跃模型</label>
      <input id="wbintl-daily-model" v-model="wb.daily_model" class="input" list="wbintl-model-list" maxlength="64" autocomplete="off" style="max-width:260px">
    </div>
    <datalist id="wbintl-model-list">
      <option v-for="m in wb.models" :key="m.id" :value="m.id">{{ wbModelLabel(m) }}</option>
    </datalist>
    <div class="settings-row">
      <label class="checkbox-inline muted" title="关掉后只发一条桌面身分对话，不会计入官方每日活跃奖励">
        <input v-model="wb.daily_web" type="checkbox"> 每日活跃走网页端云会话（只有真跑完才计入官方活跃奖励）
      </label>
    </div>
    <div class="settings-row">
      <label class="field-label" for="wbintl-web-timeout">网页会话等待上限（秒）</label>
      <input id="wbintl-web-timeout" v-model="wb.web_turn_timeout" class="input" type="number" min="10" max="600" style="max-width:120px">
    </div>
    <div class="settings-row">
      <button class="btn btn-primary" type="button" :disabled="wb.saving" @click="saveWb"><AppIcon name="check-circle" /> 保存国际版设置</button>
      <button class="btn btn-ghost" type="button" @click="resetWb"><AppIcon name="refresh" /> 恢复默认值</button>
      <span class="muted">{{ wb.status }}</span>
    </div>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="refresh" /> 反代冷却消除（全局设置）</h3>
    <p class="muted">
      每个平台独立选择一种模式（改完<strong>立即生效、无需重启</strong>）。触发条件相同：
      该平台下<strong>参与反代的账号全部进入冷却</strong>时，按所选模式处理——<br>
      · <strong>关闭</strong>：不动冷却，保持既有行为；<br>
      · <strong>无差别消除</strong>：把该平台所有账号<strong>全部解冷却</strong>、恢复可用。
      ⚠️ 这解决的是「上游把整个平台的账号一起限额/风控，导致反代长时间全平台不可用」，
      代价是<strong>上游真故障时会「冷却→清除→再冷却」反复重试</strong>；<br>
      · <strong>有余额消除</strong>：只解<strong>额度快照仍有余额</strong>的账号；
      额度确认为 0、或<strong>查不到额度</strong>的账号保持冷却，不会被放出来反复空打上游。<br>
      登录失效（凭证过期）的账号在任何模式下都不会被清冷却——那是凭证问题，清了也不可用，请重新授权。<br>
      默认全部关闭（保持既有行为）。
    </p>
    <div class="settings-row" style="flex-wrap:wrap;gap:14px">
      <div class="cooldown-mode-group">
        <label v-for="c in cd.choices" :key="c.id" class="cooldown-mode">
          <span class="cooldown-mode-name">{{ c.label }}</span>
          <select v-model="cd.modes[c.id]" class="input cooldown-mode-select">
            <option v-for="(text, value) in cd.labels" :key="value" :value="value">{{ text }}</option>
          </select>
        </label>
      </div>
    </div>
    <div class="settings-row">
      <button class="btn btn-primary" type="button" :disabled="cd.saving" @click="saveCd"><AppIcon name="check-circle" /> 保存冷却消除设置</button>
      <span class="muted">{{ cd.status }}</span>
    </div>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="refresh" /> 插件自动更新（全局设置）</h3>
    <p class="muted">
      Magpie 插件<strong>默认自动更新</strong>，可关闭。后台在启动约 1 分钟后首检，
      之后按固定间隔检查（默认 6 小时）：只更新已安装且目录里
      检测到新版本的 <strong>Magpie</strong> 插件（含 GitHub 来源的三方包）；
      本仓库平台随应用升级，不参与市场自动更新。<br>
      更新失败或目录抓取异常时，下轮检查间隔自动缩短（30 分钟起退避），恢复正常后回到默认周期；
      已停用的插件更新后仍保持停用，账号数据不受影响。
    </p>
    <div class="settings-row" style="flex-wrap:wrap;gap:18px">
      <label class="checkbox-inline">
        <input v-model="au.magpie" type="checkbox"> Magpie 插件自动更新
      </label>
    </div>
    <div class="settings-row">
      <button class="btn btn-primary" type="button" :disabled="au.saving" @click="saveAuto"><AppIcon name="check-circle" /> 保存自动更新设置</button>
      <button class="btn btn-ghost" type="button" :disabled="au.checking" @click="checkNow"><AppIcon name="refresh" /> 立即检查更新</button>
      <button class="btn btn-ghost" type="button" @click="resetAuto"><AppIcon name="refresh" /> 恢复默认（全开）</button>
      <span class="muted">{{ au.status }}</span>
    </div>
    <div class="settings-row">
      <span class="muted">{{ au.reportText }}</span>
    </div>
  </div>
</template>