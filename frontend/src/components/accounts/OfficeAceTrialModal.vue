<script setup lang="ts">
/** OfficeAce 免费体验套餐弹窗（旧版 static/app-auth.js OfficeAceTrial 的 Vue 移植）。
 *
 * 只读预览与开通分开：只有官方返回 inactive 且 canActivate 时才展示协议确认与
 * 开通按钮；开通必须用户勾选确认，后端仍会复核零价、身份、订单与不续费状态。
 */
import { computed, ref, watch } from "vue";

import { http } from "@/api/http";
import AppModal from "@/components/common/AppModal.vue";
import { useUiStore } from "@/stores/ui";

interface TrialAgreement {
  url?: string;
  title?: string;
  statement?: string;
  version?: string;
  [k: string]: unknown;
}

interface TrialPreview {
  status?: string;
  message?: string;
  canActivate?: boolean;
  autoRenew?: boolean;
  agreements?: TrialAgreement[];
}

interface TrialActivateResult {
  status?: string;
  message?: string;
  autoRenew?: boolean;
}

const props = defineProps<{ open: boolean; accountId: string }>();
const emit = defineEmits<{
  (e: "update:open", v: boolean): void;
  (e: "done"): void;
}>();

const ui = useUiStore();

const loading = ref(false);
const message = ref("");
const canActivate = ref(false);
const agreements = ref<TrialAgreement[]>([]);
const consent = ref(false);
const activating = ref(false);
const locked = ref(false);
const buttonLabel = ref("开通免费套餐");
const statusText = ref("");
const errorText = ref("");
let loadSeq = 0;

const agreementLinks = computed(() =>
  agreements.value.filter((row) => row && /^https?:\/\//i.test(String(row.url || ""))),
);

const messageCls = computed<"" | "failed">(() => (errorText.value ? "failed" : ""));

function reset(): void {
  loadSeq += 1;
  loading.value = false;
  message.value = "";
  canActivate.value = false;
  agreements.value = [];
  consent.value = false;
  activating.value = false;
  locked.value = false;
  buttonLabel.value = "开通免费套餐";
  statusText.value = "";
  errorText.value = "";
}

async function loadPreview(): Promise<void> {
  const seq = ++loadSeq;
  loading.value = true;
  message.value = "";
  errorText.value = "";
  statusText.value = "";
  canActivate.value = false;
  agreements.value = [];
  consent.value = false;
  locked.value = false;
  buttonLabel.value = "开通免费套餐";
  try {
    const res = await http.get<TrialPreview>(
      `/api/officeace/accounts/${encodeURIComponent(props.accountId)}/subscription`,
    );
    if (seq !== loadSeq || !props.open) return;
    if (!res || !res.status) {
      errorText.value = "套餐状态未知";
      message.value = "套餐状态未知，请稍后重新查询";
      ui.toast("套餐状态未知", "err");
      return;
    }
    message.value = res.message || "";
    canActivate.value = res.status === "inactive" && !!res.canActivate;
    agreements.value = Array.isArray(res.agreements) ? res.agreements : [];
    if (!canActivate.value) {
      ui.toast(res.message || "当前不能开通", res.status === "active" ? "ok" : "");
    }
  } catch (e) {
    if (seq !== loadSeq || !props.open) return;
    errorText.value = (e as Error).message || "查询套餐失败";
    message.value = `查询套餐失败：${errorText.value}`;
    ui.toast(errorText.value, "err");
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

async function activate(): Promise<void> {
  if (!consent.value || !canActivate.value || activating.value || locked.value) return;
  activating.value = true;
  errorText.value = "";
  statusText.value = "正在校验零元套餐并提交订单…";
  buttonLabel.value = "开通中…";
  try {
    const res = await http.post<TrialActivateResult>(
      `/api/officeace/accounts/${encodeURIComponent(props.accountId)}/subscription`,
      {
        confirm_agreements: true,
        agreements: agreements.value
          .filter((row) => row && row.statement && row.version)
          .map((row) => ({ statement: row.statement, version: row.version })),
      },
    );
    if (!props.open) return;
    statusText.value = res.message || "";
    if (res.status === "activated" || res.status === "already_active") {
      ui.toast(res.message || "套餐已开通", "ok");
      emit("done");
      emit("update:open", false);
      return;
    }
    ui.toast(res.message || "开通结果待确认", res.status === "pending" ? "" : "err");
    locked.value = true;
    buttonLabel.value = res.status === "pending" ? "已提交，请稍后查询" : "已处理";
  } catch (e) {
    if (!props.open) return;
    const text = (e as Error).message || "开通失败";
    statusText.value = text;
    errorText.value = text;
    ui.toast(text, "err");
    buttonLabel.value = "重试";
  } finally {
    activating.value = false;
  }
}

watch(
  () => [props.open, props.accountId] as const,
  ([open]) => {
    if (open) {
      reset();
      void loadPreview();
    } else {
      reset();
    }
  },
  { immediate: true },
);
</script>

<template>
  <AppModal :open="open" title="免费体验套餐 · OfficeAce 果办" size="sm" @update:open="(v: boolean) => emit('update:open', v)">
    <div class="oauth-hint" :class="messageCls">
      <span v-if="loading"><span class="spinner spinner-sm"></span> 正在查询套餐状态…</span>
      <template v-else>{{ message || "尚未获取到套餐状态" }}</template>
    </div>

    <ul v-if="agreementLinks.length" class="trial-agreement-list">
      <li v-for="(row, idx) in agreementLinks" :key="idx">
        <a :href="row.url" target="_blank" rel="noreferrer">{{ row.title || row.statement || "服务声明" }}</a>
      </li>
    </ul>

    <label v-if="canActivate" class="trial-consent">
      <input v-model="consent" type="checkbox" :disabled="activating || locked" />
      <span>我已阅读并同意服务声明，仅授权开通 <b>0 元个人体验套餐</b>，不自动续费。</span>
    </label>

    <div v-if="statusText" class="trial-status">{{ statusText }}</div>

    <div class="oauth-manual-actions" style="gap: 8px">
      <button
        v-if="!canActivate && !loading"
        class="btn btn-ghost btn-sm"
        type="button"
        @click="loadPreview"
      >
        重新查询
      </button>
      <button class="btn btn-ghost btn-sm" type="button" @click="emit('update:open', false)">取消</button>
      <button
        v-if="canActivate"
        class="btn btn-primary btn-sm"
        type="button"
        :disabled="!consent || activating || locked"
        @click="activate"
      >
        {{ buttonLabel }}
      </button>
    </div>
  </AppModal>
</template>