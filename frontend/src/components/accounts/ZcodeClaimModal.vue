<script setup lang="ts">
/** ZCode 活动套餐领取弹窗（旧版 static/app-accounts.js ZcodeClaim 的 Vue 移植）。
 *
 * 流程：
 *   1. GET /api/zcode/claim/preview 拉取可领套餐、验证码配置与 claim 门禁；
 *   2. 服务端自动过码就绪时提供「立即领取全部」；
 *   3. 逐条手动领取：无校验期直接提交；有校验时加载阿里云无痕验证 SDK，
 *      拿到 verify_param 后提交并顺手缓存给 Plan 通道反代复用。
 */
import { nextTick, onBeforeUnmount, ref, watch } from "vue";

import { http } from "@/api/http";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useUiStore } from "@/stores/ui";
import { fmtCredits, fmtDateTime } from "@/utils/format";

interface ZcodeGrant {
  name?: string;
  units?: number | string;
  period?: string;
}

interface ZcodePlan {
  plan_id: string;
  name?: string;
  description?: string;
  grants?: ZcodeGrant[];
}

interface ZcodeCaptchaConfig {
  sceneId?: string;
  prefix?: string;
  region?: string;
  [k: string]: unknown;
}

interface ZcodePreview {
  plans?: ZcodePlan[];
  captcha?: ZcodeCaptchaConfig;
  claim_guard?: boolean | null;
  auto_captcha?: boolean;
}

interface ZcodeClaimResult {
  ok?: boolean;
  ends_at?: number;
  [k: string]: unknown;
}

interface ZcodeAutoResult {
  ok?: boolean;
  status?: string;
  claimed?: string[];
  failed?: string[];
}

interface AliyunCaptchaInstance {
  startTracelessVerification?: () => void;
  destroyCaptcha?: () => void;
}

type InitAliyunCaptcha = (options: Record<string, unknown>) => void;

declare global {
  interface Window {
    AliyunCaptchaConfig?: { region?: string; prefix?: string };
    initAliyunCaptcha?: InitAliyunCaptcha;
  }
}

const ZCODE_CAPTCHA_SDK = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
const PERIOD_LABELS: Record<string, string> = {
  daily: "每日",
  weekly: "每周",
  monthly: "每月",
  once: "一次性",
  one_time: "一次性",
};

let sdkPromise: Promise<void> | null = null;

function loadAliyunSdk(): Promise<void> {
  if (typeof window.initAliyunCaptcha === "function") return Promise.resolve();
  if (!sdkPromise) {
    sdkPromise = new Promise<void>((resolve, reject) => {
      const script = document.createElement("script");
      script.src = ZCODE_CAPTCHA_SDK;
      script.onload = () => {
        if (typeof window.initAliyunCaptcha === "function") resolve();
        else {
          sdkPromise = null;
          script.remove();
          reject(new Error("验证码组件不可用"));
        }
      };
      script.onerror = () => {
        sdkPromise = null;
        script.remove();
        reject(new Error("SDK 加载失败（检查网络/浏览器拦截）"));
      };
      document.head.appendChild(script);
    });
  }
  return sdkPromise;
}

const props = defineProps<{ open: boolean; accountId: string }>();
const emit = defineEmits<{
  (e: "update:open", v: boolean): void;
  (e: "claimed"): void;
}>();

const ui = useUiStore();

const loading = ref(false);
const plans = ref<ZcodePlan[]>([]);
const captchaCfg = ref<ZcodeCaptchaConfig>({});
const noGuard = ref(false);
const guardState = ref<boolean | null | undefined>(undefined);
const autoCaptcha = ref(false);

const hintText = ref("");
const hintCls = ref<"" | "ok" | "failed">("");
const statusText = ref("");
const showCaptchaButton = ref(false);
const pendingPlan = ref("");
const autoBusy = ref(false);

let loadSeq = 0;
let captchaSeq = 0;
let captchaInstance: AliyunCaptchaInstance | null = null;
let captchaFallbackTimer: number | null = null;
let submittedCaptchaSeq = 0;

function setHint(text: string, cls: "" | "ok" | "failed" = ""): void {
  hintText.value = text;
  hintCls.value = cls;
}

function periodLabel(period?: string): string {
  return PERIOD_LABELS[period || ""] || "一次性";
}

function grantText(grant: ZcodeGrant): string {
  return `${grant.name || "额度"} ${fmtCredits(grant.units)} · ${periodLabel(grant.period)}`;
}

function clearCaptchaTimer(): void {
  if (captchaFallbackTimer !== null) {
    window.clearTimeout(captchaFallbackTimer);
    captchaFallbackTimer = null;
  }
}

function destroyCaptcha(): void {
  clearCaptchaTimer();
  const instance = captchaInstance;
  captchaInstance = null;
  try {
    instance?.destroyCaptcha?.();
  } catch { /* 旧实例销毁失败不影响下一次验证 */ }
}

function resetCaptchaFlow(): void {
  captchaSeq += 1;
  destroyCaptcha();
  pendingPlan.value = "";
  showCaptchaButton.value = false;
  statusText.value = "";
}

function resetAll(): void {
  loadSeq += 1;
  resetCaptchaFlow();
  loading.value = false;
  plans.value = [];
  captchaCfg.value = {};
  noGuard.value = false;
  guardState.value = undefined;
  autoCaptcha.value = false;
  autoBusy.value = false;
  hintText.value = "";
  hintCls.value = "";
}

function planHint(): string {
  if (!plans.value.length) {
    return "当前没有可领取的活动套餐。ZCode 活动不定时投放，点「全部签到」也会自动发现并领取。";
  }
  if (autoCaptcha.value) {
    return `发现 ${plans.value.length} 个可领套餐。服务端自动领取已就绪，可直接点「立即领取全部」；也可逐条手动领取。`;
  }
  if (noGuard.value) {
    return `发现 ${plans.value.length} 个可领套餐，当前上游无需人机验证，可直接点击领取：`;
  }
  if (guardState.value === true) {
    return `发现 ${plans.value.length} 个可领套餐。上游已开启领取安全校验（默认仅官方客户端可直接通过），可先尝试浏览器人机验证逐条领取；若失败请到 ZCode App 内领取。`;
  }
  if (guardState.value === null) {
    return `发现 ${plans.value.length} 个可领套餐，但领取校验配置读取失败；可稍后重新打开重试，若持续失败请到 ZCode App 内领取。`;
  }
  return `发现 ${plans.value.length} 个可领套餐，点击领取（需完成一次人机验证）：`;
}

async function loadPreview(options: { keepHint?: string; keepCls?: "" | "ok" | "failed" } = {}): Promise<void> {
  const seq = ++loadSeq;
  loading.value = true;
  if (!options.keepHint) setHint("正在拉取可领套餐…");
  try {
    const res = await http.get<ZcodePreview>(
      `/api/zcode/claim/preview?account_id=${encodeURIComponent(props.accountId)}`,
    );
    if (seq !== loadSeq || !props.open) return;
    plans.value = Array.isArray(res.plans) ? res.plans : [];
    captchaCfg.value = res.captcha || {};
    autoCaptcha.value = !!res.auto_captcha;
    guardState.value = res.claim_guard;
    // claim 门禁三态：false = 上游无校验，前端跳过过码直接领；true/null 需过码。
    noGuard.value = res.claim_guard === false;
    if (options.keepHint) setHint(options.keepHint, options.keepCls || "");
    else setHint(planHint());
  } catch (e) {
    if (seq !== loadSeq || !props.open) return;
    plans.value = [];
    autoCaptcha.value = false;
    setHint(`拉取可领套餐失败：${(e as Error).message}`, "failed");
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

async function claimAuto(): Promise<void> {
  if (autoBusy.value || loading.value || pendingPlan.value) return;
  resetCaptchaFlow();
  autoBusy.value = true;
  statusText.value = "服务端正在自动过码并领取，可能需要十几秒…";
  try {
    const res = await http.post<ZcodeAutoResult>("/api/zcode/claim/auto", {
      account_id: props.accountId,
    });
    if (!props.open) return;
    const claimed = Array.isArray(res.claimed) ? res.claimed : [];
    const failed = Array.isArray(res.failed) ? res.failed : [];
    statusText.value = "";
    if (claimed.length) {
      const text = `已领取 ${claimed.length} 个套餐${failed.length ? `，${failed.length} 个失败` : ""}`;
      ui.toast(`ZCode 领取成功 ${claimed.length} 个`, "ok");
      emit("claimed");
      await loadPreview({ keepHint: text, keepCls: "ok" });
      return;
    }
    const message = res.status || (failed.length ? `自动领取失败：${failed.join("；")}` : "没有新入账的套餐");
    setHint(message, res.ok ? "" : "failed");
    if (!res.ok) ui.toast(message, "err");
  } catch (e) {
    if (!props.open) return;
    statusText.value = "";
    setHint(`自动领取失败：${(e as Error).message}。可改用逐条手动领取。`, "failed");
  } finally {
    autoBusy.value = false;
  }
}

async function submitDirect(planId: string): Promise<void> {
  statusText.value = "正在提交领取…（当前无需人机验证）";
  await submitClaim(planId, {});
}

async function submitClaim(
  planId: string,
  extra: { verify_param?: string; region?: string },
): Promise<void> {
  statusText.value = extra.verify_param ? "正在提交领取…" : statusText.value;
  try {
    if (extra.verify_param) {
      // 同时存入服务端缓存：Plan 通道反代请求复用同一枚验证参数（失败可忽略）。
      void http.post("/api/zcode/captcha", {
        verify_param: extra.verify_param,
        region: extra.region || "",
      }).catch(() => {});
    }
    const res = await http.post<ZcodeClaimResult>("/api/zcode/claim", {
      account_id: props.accountId,
      plan_id: planId,
      ...extra,
    });
    if (!props.open) return;
    statusText.value = "";
    resetCaptchaFlow();
    const when = res.ends_at ? `，有效期至 ${fmtDateTime(res.ends_at)}` : "";
    const text = `领取成功${when}`;
    ui.toast("ZCode 套餐领取成功", "ok");
    emit("claimed");
    await loadPreview({ keepHint: text, keepCls: "ok" });
  } catch (e) {
    if (!props.open) return;
    statusText.value = "";
    resetCaptchaFlow();
    setHint(`领取失败：${(e as Error).message}`, "failed");
  }
}

async function beginClaim(planId: string): Promise<void> {
  if (loading.value || autoBusy.value || pendingPlan.value) return;
  pendingPlan.value = planId;
  statusText.value = "";

  // 无校验期（门禁 false）：不带验签头直接提交，无需过码。
  if (noGuard.value) {
    await submitDirect(planId);
    return;
  }

  const cfg = captchaCfg.value || {};
  if (!cfg.sceneId) {
    resetCaptchaFlow();
    setHint("未获取到验证码配置，请稍后重试。", "failed");
    return;
  }

  const seq = ++captchaSeq;
  destroyCaptcha();
  showCaptchaButton.value = false;
  statusText.value = "正在准备人机验证…";
  setHint(planHint());
  try {
    // AliyunCaptchaConfig 必须在 SDK 脚本首次执行前设置，避免沿用默认区域。
    window.AliyunCaptchaConfig = { region: cfg.region, prefix: cfg.prefix };
    await loadAliyunSdk();
  } catch (e) {
    if (seq !== captchaSeq || !props.open) return;
    resetCaptchaFlow();
    setHint(`验证码组件加载失败：${(e as Error).message}。可稍后重试。`, "failed");
    return;
  }
  if (seq !== captchaSeq || !props.open) return;

  await nextTick();
  // 弹窗可能在 SDK 加载期间被关闭。
  if (seq !== captchaSeq || !props.open) return;
  if (!document.getElementById("zcode-captcha-holder")) {
    resetCaptchaFlow();
    setHint("验证码容器未就绪，请关闭弹窗后重试。", "failed");
    return;
  }

  statusText.value = "正在自动完成无痕验证…（若长时间无反应，请点击下方按钮）";
  const submitParam = (param: unknown): void => {
    if (seq !== captchaSeq || !props.open || submittedCaptchaSeq === seq) return;
    const token = typeof param === "string" ? param : (param as { captchaVerifyParam?: string } | null)?.captchaVerifyParam;
    if (!token || !String(token).trim()) {
      if (seq !== captchaSeq) return;
      showCaptchaButton.value = true;
      statusText.value = "";
      setHint("未获取到人机验证结果，请点击下方按钮重试。", "failed");
      return;
    }
    submittedCaptchaSeq = seq;
    clearCaptchaTimer();
    void submitClaim(pendingPlan.value, {
      verify_param: String(token).trim(),
      region: cfg.region || "",
    });
  };

  try {
    window.initAliyunCaptcha?.({
      SceneId: cfg.sceneId,
      mode: "popup",
      language: "zh-CN",
      showErrorTip: false,
      element: "#zcode-captcha-holder",
      button: "#zcode-captcha-btn",
      getInstance: (instance: AliyunCaptchaInstance) => {
        if (seq !== captchaSeq || !props.open) return;
        captchaInstance = instance || null;
        if (instance && typeof instance.startTracelessVerification === "function") {
          try {
            instance.startTracelessVerification();
          } catch {
            showCaptchaButton.value = true;
            statusText.value = "";
            setHint("自动无痕验证启动失败，请点击下方按钮手动完成验证。", "failed");
            return;
          }
          // 自动无痕验证没有回调时给出可点击入口，避免卡在「准备验证」状态。
          if (submittedCaptchaSeq !== seq) {
            clearCaptchaTimer();
            captchaFallbackTimer = window.setTimeout(() => {
              if (seq !== captchaSeq || !props.open || submittedCaptchaSeq === seq) return;
              showCaptchaButton.value = true;
              statusText.value = "";
              setHint("自动无痕验证未完成，请点击下方按钮手动完成验证。", "failed");
            }, 2500);
          }
        } else {
          showCaptchaButton.value = true;
        }
      },
      success: submitParam,
      fail: () => {
        if (seq !== captchaSeq || !props.open) return;
        clearCaptchaTimer();
        showCaptchaButton.value = true;
        statusText.value = "";
        setHint("无痕验证未通过，请点击下方按钮手动完成验证。", "failed");
      },
      onError: () => {
        if (seq !== captchaSeq || !props.open) return;
        clearCaptchaTimer();
        showCaptchaButton.value = true;
        statusText.value = "";
        setHint("验证码组件异常，请点击下方按钮重试。", "failed");
      },
    });
  } catch (e) {
    if (seq !== captchaSeq || !props.open) return;
    resetCaptchaFlow();
    setHint(`验证码初始化失败：${(e as Error).message || String(e)}`, "failed");
  }
}

function onModalOpen(open: boolean): void {
  emit("update:open", open);
}

watch(
  () => [props.open, props.accountId] as const,
  ([open]) => {
    if (open) {
      resetAll();
      void loadPreview();
    } else {
      resetAll();
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  loadSeq += 1;
  resetCaptchaFlow();
});
</script>

<template>
  <AppModal :open="open" title="ZCode 活动套餐领取" size="sm" @update:open="onModalOpen">
    <div class="oauth-hint" :class="hintCls">{{ hintText }}</div>

    <div v-if="plans.length" class="zcode-claim-plans">
      <div v-if="autoCaptcha" class="zcode-claim-bulk">
        <button
          class="btn btn-primary btn-sm w-full"
          type="button"
          :disabled="autoBusy || loading || !!pendingPlan"
          @click="claimAuto"
        >
          <AppIcon name="gift" /> {{ autoBusy ? "领取中…" : "立即领取全部" }}
        </button>
      </div>
      <div v-for="plan in plans" :key="plan.plan_id" class="zcode-plan">
        <div class="zcode-plan-head">
          <span class="zcode-plan-name">{{ plan.name || plan.plan_id }}</span>
          <button
            class="btn btn-primary btn-sm"
            type="button"
            :disabled="loading || autoBusy || !!pendingPlan"
            @click="beginClaim(plan.plan_id)"
          >
            {{ pendingPlan === plan.plan_id ? "领取中…" : "领取" }}
          </button>
        </div>
        <div v-if="plan.description" class="zcode-plan-desc">{{ plan.description }}</div>
        <div v-if="plan.grants?.length" class="zcode-plan-grants">
          <span v-for="(grant, idx) in plan.grants" :key="idx" class="zcode-grant">
            {{ grantText(grant) }}
          </span>
        </div>
      </div>
    </div>

    <div id="zcode-captcha-holder"></div>
    <button
      id="zcode-captcha-btn"
      v-show="showCaptchaButton"
      class="btn btn-primary"
      type="button"
    >
      <AppIcon name="check-shield" /> 开始人机验证
    </button>

    <div v-if="statusText" class="oauth-status" style="margin-top: 10px">
      <span class="spinner spinner-sm"></span> <span>{{ statusText }}</span>
    </div>
  </AppModal>
</template>