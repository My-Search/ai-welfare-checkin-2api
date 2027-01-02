<script setup lang="ts">
import { onMounted, ref } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import { useUiStore } from "@/stores/ui";
import { fmtDateTime } from "@/utils/format";

interface ScheduleSlot {
  target: number;
  shift?: number;
  done?: boolean;
}

interface SettingsResponse {
  schedule?: string;
  offset?: number;
  log_retention_days?: number;
  next_run?: number | null;
  has_accounts?: boolean;
  pending?: boolean;
  today_slots?: ScheduleSlot[];
  tomorrow_first?: number | null;
  tomorrow_shift?: number | null;
  backup_transport_ok?: boolean;
}

const ui = useUiStore();

const schedule = ref("");
const offset = ref<string | number>("");
const retention = ref<string | number>("");
const preview = ref("");
const savingSchedule = ref(false);
const savingRetention = ref(false);

function fmtShift(shift?: number | null): string {
  if (!shift) return "";
  return `随机${shift < 0 ? "提前" : "延后"} ${Math.abs(shift)} 分钟`;
}

function fmtHM(ts: number): string {
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}`;
}

function renderPreview(res: SettingsResponse | null): void {
  if (!res || !res.next_run) { preview.value = ""; return; }
  if (!res.has_accounts) { preview.value = "暂无账号，到达时间也不会触发签到"; return; }
  const next = fmtDateTime(res.next_run);
  if (res.pending) { preview.value = `今日计划时间（${next}）已到，即将自动执行`; return; }
  const slots = Array.isArray(res.today_slots) ? res.today_slots : [];
  let text: string;
  if (slots.length > 1) {
    const parts = slots.map((s) => {
      const sh = fmtShift(s.shift);
      return `${fmtHM(s.target)}${sh ? `（${sh}）` : ""}${s.done ? "✓" : ""}`;
    });
    text = `今日时间点：${parts.join(" / ")} · 下次自动签到：${next}`;
  } else {
    text = `下次自动签到：${next}`;
    const sh = slots.length === 1 ? fmtShift(slots[0].shift) : "";
    if (sh) text += `（${sh}）`;
  }
  if (res.tomorrow_first) {
    const sh = fmtShift(res.tomorrow_shift);
    text += ` · 明日首次约 ${fmtDateTime(res.tomorrow_first)}${sh ? `（${sh}）` : ""}`;
  }
  preview.value = text;
}

async function load(): Promise<void> {
  try {
    const res = await http.get<SettingsResponse>("/api/settings");
    schedule.value = res.schedule || "";
    offset.value = res.offset ?? 0;
    retention.value = res.log_retention_days ?? 1;
    renderPreview(res);
  } catch { /* 加载失败保持空表单 */ }
}

async function save(): Promise<void> {
  savingSchedule.value = true;
  try {
    const raw = String(offset.value).trim();
    const res = await http.post<SettingsResponse>("/api/settings", {
      schedule: schedule.value.trim(),
      offset: raw === "" ? 0 : raw,
    });
    ui.toast("已保存，下次将按新时间执行", "ok");
    renderPreview(res);
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    savingSchedule.value = false;
  }
}

async function saveRetention(): Promise<void> {
  savingRetention.value = true;
  const raw = String(retention.value).trim();
  try {
    await http.post("/api/settings", { log_retention_days: raw });
    ui.toast(raw === "0" ? "已保存：日志不再自动清理" : `已保存：日志将保留 ${raw || 1} 天`, "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    savingRetention.value = false;
  }
}

onMounted(load);

defineExpose({ load });
</script>

<template>
  <div class="card settings-card">
    <h3><AppIcon name="clock" /> 每日自动签到时间</h3>
    <p class="muted">
      使用 cron 表达式（分 时 日 月 周），容器时区默认 Asia/Shanghai。<strong>每个用户独立配置</strong>，仅对本人账号生效。<br>
      「时」字段可用逗号列多个时间点，<strong>每个时间点各自动签到一次</strong>（默认 7:00 / 14:00 / 18:00 三次），
      如 <code>30 7,14,18 * * *</code> = 每天 7:30、14:30、18:30。
    </p>
    <div class="settings-row">
      <input v-model="schedule" class="input" placeholder="0 7,14,18 * * *" style="max-width:240px" aria-label="签到 cron 表达式">
    </div>
    <div class="preset-row">
      <span class="muted">快速选择：</span>
      <button class="btn btn-ghost btn-sm" type="button" @click="schedule = '0 7,14,18 * * *'">每天 7:00 / 14:00 / 18:00</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="schedule = '0 7 * * *'">每天 07:00</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="schedule = '0 9 * * *'">每天 09:00</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="schedule = '0 7,14,18 * * 1-5'">工作日 三次</button>
    </div>

    <h3 style="margin-top:18px"><AppIcon name="refresh" /> 随机偏移</h3>
    <p class="muted">
      在上述每个时间点基础上随机浮动，避免每天固定时刻触发。负数为提前、正数为延后，单位分钟；
      填 0 或留空后保存表示不随机（未保存过的用户默认提前 30 分钟内随机）。<br>
      多时间点表达式中<strong>每个时间点各自独立随机</strong>，如 <code>-20</code> 表示各时间点分别提前 0~20 分钟。
      <strong>每个时间点的当天随机结果固定</strong>（按日期与时点生成，重启不会改变当天已定时刻）。
    </p>
    <div class="settings-row">
      <input v-model="offset" class="input" type="number" step="1" placeholder="0" style="max-width:160px" aria-label="随机偏移分钟">
      <span class="muted" style="align-self:center">分钟，如 -20 = 每个时间点各自提前 0~20 分钟随机</span>
    </div>
    <div class="preset-row">
      <span class="muted">快速选择：</span>
      <button class="btn btn-ghost btn-sm" type="button" @click="offset = 0">不随机</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="offset = -20">提前 20 分钟内</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="offset = -30">提前 30 分钟内</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="offset = 30">延后 30 分钟内</button>
    </div>

    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="savingSchedule" @click="save">
        <AppIcon name="check-circle" /> {{ savingSchedule ? "保存中…" : "保存" }}
      </button>
    </div>
    <p v-if="preview" class="settings-note">{{ preview }}</p>
  </div>

  <div class="card settings-card">
    <h3><AppIcon name="trash" /> 日志清理</h3>
    <p class="muted">
      自动清理超过保留期的<strong>签到日志</strong>与<strong>反代调用日志</strong>，后台每 30 分钟检查一次。
      <strong>每个用户独立配置</strong>，仅清理本人日志；填 0 表示永不清理（仍受每类日志最多保留 500 条的限制）。
    </p>
    <div class="settings-row">
      <input v-model="retention" class="input" type="number" min="0" step="1" placeholder="1" style="max-width:160px" aria-label="日志保留天数">
      <span class="muted" style="align-self:center">天，超期日志将被自动删除</span>
    </div>
    <div class="preset-row">
      <span class="muted">快速选择：</span>
      <button class="btn btn-ghost btn-sm" type="button" @click="retention = 1">保留 1 天</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="retention = 7">保留 7 天</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="retention = 30">保留 30 天</button>
      <button class="btn btn-ghost btn-sm" type="button" @click="retention = 0">永不清理</button>
    </div>
    <div class="settings-actions">
      <button class="btn btn-primary" type="button" :disabled="savingRetention" @click="saveRetention">
        <AppIcon name="check-circle" /> {{ savingRetention ? "保存中…" : "保存" }}
      </button>
    </div>
  </div>
</template>