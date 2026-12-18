<script setup lang="ts">
/** 重新授权弹窗（登录失效账号）：用新凭证覆盖已有账号，不新建账号。
 *  支持 OAuth（含回调粘贴兜底）、手机验证码、粘贴凭证三类通道；类名与旧版 #modal-reauth 对齐。 */
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";

import { http } from "@/api/http";
import type { Account, TreeNode } from "@/api/types";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import PlatformIcon from "@/components/common/PlatformIcon.vue";
import { useMagpieAuth } from "@/composables/useMagpieAuth";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";

const props = defineProps<{ open: boolean; accountId: string; tree: TreeNode[] }>();
const emit = defineEmits<{ (e: "update:open", v: boolean): void; (e: "saved"): void }>();

const platforms = usePlatformStore();
const ui = useUiStore();

const account = ref<Account | null>(null);
const method = ref<"sms" | "cred">("sms");
const phone = ref("");
const phoneHint = ref("用添加该账号时的手机号接收验证码；换号登录会覆盖成新的手机号。");
const code = ref("");
const smsSession = ref("");
const smsBusy = ref(false);
const credText = ref("");
const credBusy = ref(false);
const busy = ref(false);
const started = ref(false);
const authUrl = ref("");
const flowId = ref("");
const manual = ref(false);
const manualUrl = ref("");
const manualBusy = ref(false);
let pollTimer: number | null = null;
let popup: Window | null = null;

/* Magpie 插件平台重新鉴权（与旧版 #reauth-magpie 流程一致） */
const {
  st: mg,
  currentMethod: mgMethod,
  isApi: mgIsApi,
  needsKey: mgNeedsKey,
  canPickFile: mgCanPickFile,
  submitCodeText: mgSubmitCodeText,
  methodLabel: mgMethodLabel,
  secretPrompt: mgSecretPrompt,
  loadContext: mgLoadContext,
  setMethod: mgSetMethod,
  readFile: mgReadFile,
  start: mgStart,
  submitCode: mgSubmitCode,
  reset: mgReset,
} = useMagpieAuth({
  onCredentials: async (uid, credentials) => { await apply(uid, credentials); },
});

const status = reactive({ visible: false, cls: "oauth-status", text: "" });

const platform = computed(() => (account.value?.platform as string) || "");
const meta = computed(() => platforms.meta(platform.value));
const auth = computed<Record<string, any>>(() => meta.value?.auth || {});
const smsFlow = computed<Record<string, any> | null>(() => platforms.smsFlowOf(platform.value));
const isCustom = computed(() => platforms.isCustom(platform.value));
const manualPlatform = computed(() => !!meta.value?.paste || platforms.manualPlatforms.includes(platform.value) || isCustom.value);
const both = computed(() => platforms.hasBothLoginFlows(platform.value));
const oauthCapable = computed(() => {
  const t = auth.value.type;
  return (t === "device-poll" || t === "url-poll") && !!auth.value.start && !!auth.value.poll;
});
const isMagpie = computed(() => auth.value.type === "magpie");
const title = computed(() => (smsFlow.value ? "重新登录" : "重新授权"));
const pasteMeta = computed<Record<string, any>>(() => (typeof meta.value?.paste === "object" && meta.value?.paste ? meta.value.paste : {}));

/** 当前展示的面板：magpie / sms / cred / oauth */
const kind = computed<"magpie" | "sms" | "cred" | "oauth">(() => {
  if (isMagpie.value) return "magpie";
  if (smsFlow.value && method.value === "sms") return "sms";
  if (smsFlow.value && method.value === "cred") return "cred";
  if (manualPlatform.value) return "cred";
  if (oauthCapable.value) return "oauth";
  return "cred";
});

const tip = computed(() => {
  const p = platform.value;
  if (isMagpie.value) return "插件平台请使用插件声明的鉴权方式重新鉴权，完成后会用新凭据覆盖该账号。";
  if (smsFlow.value && method.value === "sms") {
    return both.value
      ? "用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号；登录后<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。也可切到「Cookie / 凭证」粘贴新的 session。"
      : "用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号（与「添加账号」同一条通道）；登录后<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。";
  }
  if (smsFlow.value && method.value === "cred") {
    return "请粘贴新的 <b>Cookie / session 凭证</b>覆盖该账号（保存时先校验可用性），<b>不会新建账号</b>，原名称、分组与启用状态均保留。";
  }
  if (manualPlatform.value) {
    return isCustom.value
      ? "请粘贴新的 API Key 覆盖该账号（保存时会先校验连通性），<b>不会新建账号</b>，原分组、备注名与启用状态均保留。"
      : "该平台没有 OAuth：请粘贴新的凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。";
  }
  const generic = `将打开 ${platforms.label(p)} 授权页重新登录，完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。`;
  return auth.value.reauthHint || generic;
});

function findAccount(id: string): Account | null {
  let found: Account | null = null;
  const walk = (n: TreeNode): void => {
    if (n.type === "account" && String(n.id) === id) found = n as unknown as Account;
    ((n.children as TreeNode[]) || []).forEach(walk);
  };
  props.tree.forEach(walk);
  return found;
}

function stopPoll(): void {
  if (pollTimer !== null) { window.clearTimeout(pollTimer); pollTimer = null; }
}

function close(): void {
  stopPoll();
  try { if (popup && !popup.closed) popup.close(); } catch { /* 忽略 */ }
  popup = null;
  status.visible = false;
  emit("update:open", false);
}

function setStatus(text: string, cls = "oauth-status"): void {
  status.visible = true;
  status.cls = cls;
  status.text = text;
}

function fail(msg: string): void {
  setStatus(msg, "oauth-status failed");
}

function reset(): void {
  stopPoll();
  try { if (popup && !popup.closed) popup.close(); } catch { /* 忽略 */ }
  popup = null;
  account.value = findAccount(props.accountId);
  method.value = "sms";
  phone.value = "";
  code.value = "";
  smsSession.value = "";
  credText.value = "";
  started.value = false;
  authUrl.value = "";
  flowId.value = "";
  manual.value = false;
  manualUrl.value = "";
  busy.value = false;
  smsBusy.value = false;
  credBusy.value = false;
  manualBusy.value = false;
  status.visible = false;
  mgReset();
  const a = account.value;
  if (a) {
    const m = String(a.name || "").match(/1[3-9]\d{9}/);
    if (m) phone.value = m[0];
    const tail = String((a as any).phone_tail || "").trim();
    phoneHint.value = tail
      ? `该账号上次登录手机号：${tail}；换号登录会把凭证覆盖成新的手机号。`
      : "用添加该账号时的手机号接收验证码；换号登录会覆盖成新的手机号。";
    if (isMagpie.value) void mgLoadContext(String(a.id || props.accountId), platform.value);
  }
}

async function copyMagpieLink(): Promise<void> {
  try {
    await navigator.clipboard.writeText(mg.flowUrl);
    ui.toast("已复制授权链接", "ok");
  } catch {
    ui.toast("复制失败，请手动复制", "err");
  }
}

watch(() => props.open, (v) => {
  if (v) reset();
  else stopPoll();
});

/* ---------- 凭证解析与校验 ---------- */
function parseCreds(text: string): Record<string, unknown> {
  const raw = text.trim();
  if (!raw) throw new Error("请先粘贴凭证");
  if (raw.startsWith("{")) {
    const obj = JSON.parse(raw) as Record<string, unknown>;
    return isCustom.value ? pickCustomKey(obj) : obj;
  }
  const field = meta.value?.tokenField || "accessToken";
  const out: Record<string, string> = {};
  for (const line of raw.split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z][\w-]*)\s*[:=]\s*(.+?)\s*$/);
    if (m) out[m[1]] = m[2].replace(/^["']|["']$/g, "");
  }
  if (isCustom.value) return pickCustomKey(out);
  if (!Object.keys(out).length) {
    return field === "cookie" ? { cookie: raw } : { [field]: raw };
  }
  const pick = (...keys: string[]): string => {
    for (const k of keys) {
      const v = out[k];
      if (typeof v === "string" && v.trim()) return v.trim();
    }
    return "";
  };
  if (field === "cookie") return { cookie: pick("cookie", "Cookie", "cookies") || raw };
  if (!raw.includes("=") && !raw.includes(":")) return { [field]: raw };
  const res: Record<string, unknown> = {};
  const tok = pick(field, "accessToken", "access_token", "token", "apiKey", "api_key", "key");
  if (!tok) throw new Error(`缺少 ${field}`);
  res[field] = tok;
  if (field === "accessToken") {
    const rt = pick("refreshToken", "refresh_token");
    if (rt) res.refreshToken = rt;
  }
  const device = pick("deviceId", "device_id");
  if (device) res.deviceId = device;
  return res;
}

function pickCustomKey(src: Record<string, unknown>): Record<string, unknown> {
  const keys = ["apiKey", "api_key", "key", "token", "accessToken", "access_token"];
  let key = "";
  for (const k of keys) {
    const v = src[k];
    if (typeof v === "string" && v.trim()) { key = v.trim(); break; }
  }
  if (!key) throw new Error("缺少 API Key");
  return { apiKey: key };
}

async function verifyPasted(text: string, creds: Record<string, unknown>): Promise<Record<string, unknown> | null> {
  const pm = pasteMeta.value;
  const check = pm.check;
  if (!check) return creds;
  const field = pm.tokenField || meta.value?.tokenField || "accessToken";
  try {
    const res = await http.post<{ credentials?: Record<string, unknown>; uid?: string }>(check, {
      platform: platform.value,
      credentials: creds,
      [field]: (creds as any)[field] || text.trim(),
    });
    return res?.credentials && Object.keys(res.credentials).length ? res.credentials : creds;
  } catch (e) {
    fail(`凭证校验失败：${(e as Error).message}`);
    return null;
  }
}

/* ---------- 覆盖凭证并校验 ---------- */
async function apply(uid: string, credentials: Record<string, unknown>): Promise<void> {
  const a = account.value;
  if (!a) { ui.toast("账号不存在，无法恢复", "err"); return; }
  const aid = String(a.id || props.accountId);
  setStatus("正在更新授权信息…");
  try {
    await http.post(`/api/accounts/${aid}/reauth`, { uid: uid || "", credentials });
  } catch (e) {
    fail(`保存授权失败：${(e as Error).message}`);
    return;
  }
  setStatus("正在校验新授权是否可用…");
  try {
    const chk = await http.post<{ expired?: boolean; error?: string }>(`/api/accounts/${aid}/reauth-check`, {});
    if (chk.expired) {
      fail(chk.error || "新授权校验未通过，仍提示登录失效，请重新授权");
      return;
    }
  } catch {
    ui.toast("授权已更新，但可用性校验未完成，可稍后手动刷新额度", "err");
  }
  setStatus("已恢复该账号：名称、分组、备注与启用状态均保持原样", "oauth-status done");
  ui.toast("重新授权成功", "ok");
  emit("saved");
  close();
}

/* ---------- OAuth ---------- */
async function startOAuth(): Promise<void> {
  if (!oauthCapable.value || busy.value) return;
  const a = account.value;
  if (!a) return;
  popup = window.open("about:blank", "_blank");
  busy.value = true;
  setStatus("正在获取授权地址…");
  try {
    const res = await http.post<Record<string, unknown>>(auth.value.start, {
      account_id: String(a.id || props.accountId),
      vendor: auth.value.vendor?.default || "",
      captcha_param: "",
    });
    const urlField = auth.value.urlField || "auth_url";
    authUrl.value = String(res[urlField] || "");
    flowId.value = String(res.flow_id || "");
    if (!flowId.value) throw new Error("未获取到授权流程 ID");
    started.value = true;
    manual.value = !!auth.value.manual && !!auth.value.callbackPaste?.endpoint;
    setStatus(manual.value
      ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
      : "等待你在授权页面完成登录…");
    if (popup && authUrl.value) {
      try { popup.location.replace(authUrl.value); } catch { window.open(authUrl.value, "_blank"); }
    } else if (authUrl.value) {
      window.open(authUrl.value, "_blank");
    }
    pollOAuth(1);
  } catch (e) {
    try { popup?.close(); } catch { /* 忽略 */ }
    fail(`重新授权失败：${(e as Error).message}`);
  } finally {
    busy.value = false;
  }
}

function pollOAuth(fails: number): void {
  stopPoll();
  if (!flowId.value || !auth.value.poll) return;
  const interval = Number(auth.value.interval) || 3000;
  const tick = async (): Promise<void> => {
    let retry = 0;
    try {
      const res = await http.get<{ status?: string; uid?: string; user_id?: string; credentials?: Record<string, unknown>; error?: string; retry_after_ms?: number }>(
        `${auth.value.poll}?flow_id=${encodeURIComponent(flowId.value)}`,
      );
      fails = 0;
      if (res.status === "done") {
        stopPoll();
        await apply(String(res.uid || res.user_id || ""), res.credentials || {});
        return;
      }
      if (res.status === "failed") {
        stopPoll();
        fail(`重新授权失败：${res.error || "未知错误"}`);
        return;
      }
      if (res.status === "expired") {
        stopPoll();
        fail("授权已超时，请关闭后重试。");
        return;
      }
      retry = Number(res.retry_after_ms) || 0;
    } catch {
      fails += 1;
    }
    const delay = retry > 0 ? retry : (fails ? Math.min(interval * Math.pow(2, fails - 1), 15000) : interval);
    pollTimer = window.setTimeout(tick, delay);
  };
  pollTimer = window.setTimeout(tick, interval);
}

async function submitManualCallback(): Promise<void> {
  const endpoint = auth.value.callbackPaste?.endpoint;
  const url = manualUrl.value.trim();
  if (!endpoint) { fail("该平台不支持回调粘贴"); return; }
  if (!url) { ui.toast("请先粘贴回调链接", "err"); return; }
  stopPoll();
  manualBusy.value = true;
  try {
    const res = await http.post<{ status?: string; uid?: string; screen_name?: string; user_id?: string; credentials?: Record<string, unknown>; error?: string }>(
      endpoint,
      { flow_id: flowId.value, url },
    );
    if (res.status === "done") {
      ui.toast("回调已接收，正在更新授权…", "ok");
      await apply(String(res.uid || res.screen_name || res.user_id || ""), res.credentials || {});
    } else if (res.status === "pending") {
      ui.toast("已收到链接，等待门户返回结果…", "ok");
      setStatus("已收到链接，等待门户返回结果…");
      pollOAuth(1);
    } else {
      fail(`重新授权失败：${res.error || "未知错误"}`);
    }
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    manualBusy.value = false;
  }
}

/* ---------- 短信 / 粘贴凭证 ---------- */
async function sendSms(): Promise<void> {
  const flow = smsFlow.value;
  if (!flow?.send) { ui.toast("该平台不支持验证码登录", "err"); return; }
  const p = phone.value.trim();
  if (!/^1[3-9]\d{9}$/.test(p)) { ui.toast("请填写 11 位中国大陆手机号", "err"); return; }
  smsBusy.value = true;
  try {
    const res = await http.post<{ device_id?: string; msgid?: string; msg_id?: string }>(flow.send, { phone: p });
    smsSession.value = res.device_id || res.msgid || res.msg_id || "";
    ui.toast("验证码已发送", "ok");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    smsBusy.value = false;
  }
}

async function loginSms(): Promise<void> {
  const flow = smsFlow.value;
  const a = account.value;
  if (!flow?.login || !a) { ui.toast("该平台不支持验证码登录", "err"); return; }
  const p = phone.value.trim();
  const c = code.value.trim();
  if (!p || !c) { ui.toast("请填写手机号与验证码", "err"); return; }
  smsBusy.value = true;
  try {
    const body: Record<string, unknown> = { phone: p, code: c };
    if (smsSession.value) body[flow.session_body || "device_id"] = smsSession.value;
    const res = await http.post<{ uid?: string; credentials: Record<string, unknown> }>(flow.login, body);
    const newUid = String(res.uid || "").trim();
    const oldUid = String(a.uid || "").trim();
    if (newUid && oldUid && newUid !== oldUid) {
      const ok = await ui.confirm({
        message: `这次登录的手机号对应另一个账号（uid ${newUid}），与当前账号（uid ${oldUid}）不一致。覆盖后该账号原有凭证会被替换；如果这是两个不同的号，请到「添加账号」新建。确定继续覆盖？`,
        confirmText: "继续覆盖",
        danger: true,
      });
      if (!ok) return;
    }
    ui.toast("登录成功，正在更新授权…", "ok");
    await apply(newUid, res.credentials || {});
  } catch (e) {
    ui.toast((e as Error).message, "err");
  } finally {
    smsBusy.value = false;
  }
}

async function submitCred(): Promise<void> {
  const text = credText.value.trim();
  if (!text) { ui.toast("请先粘贴凭证", "err"); return; }
  credBusy.value = true;
  try {
    const creds = parseCreds(text);
    if (isCustom.value) {
      const pid = platform.value.split(":")[1] || "";
      const chk = await http.post<{ ok?: boolean; error?: string }>(`/api/providers/${pid}/check-key`, { apiKey: creds.apiKey });
      if (!chk.ok) { fail(`Key 校验失败：${chk.error || "未知错误"}`); return; }
      await apply("", creds);
      return;
    }
    const verified = await verifyPasted(text, creds);
    if (verified) await apply("", verified);
  } catch (e) {
    fail((e as Error).message);
  } finally {
    credBusy.value = false;
  }
}

async function copyLink(): Promise<void> {
  try {
    await navigator.clipboard.writeText(authUrl.value);
    ui.toast("已复制", "ok");
  } catch {
    ui.toast("复制失败，请手动复制", "err");
  }
}

onBeforeUnmount(stopPoll);
</script>

<template>
  <AppModal :open="open" :title="title" size="sm" @update:open="(v: boolean) => { if (!v) close(); }">
    <div class="reauth-account">
      <template v-if="account">
        <PlatformIcon :platform="platform" cls="" />
        <span class="reauth-account-name">{{ account.name }}</span>
        <span v-if="account.uid" class="muted">{{ account.uid }}</span>
      </template>
    </div>
    <div class="oauth-hint" v-html="tip"></div>

    <!-- 插件平台（Magpie）：鉴权方式由插件声明 -->
    <template v-if="kind === 'magpie'">
      <div class="oauth-manual">
        <div v-if="mg.loadError" class="notice notice-error">{{ mg.loadError }}</div>
        <div v-else-if="mg.loading" class="oauth-status">
          <span class="spinner"></span><span>正在读取插件鉴权方式…</span>
        </div>
        <template v-else-if="mg.methods.length">
          <label class="field-label">鉴权方式</label>
          <select
            class="input"
            :value="mg.methodIndex"
            :disabled="mg.busy"
            @change="mgSetMethod(($event.target as HTMLSelectElement).value)"
          >
            <option v-for="m in mg.methods" :key="Number(m.index)" :value="Number(m.index)">{{ mgMethodLabel(m) }}</option>
          </select>

          <div v-if="mgMethod?.instructions" class="oauth-manual-tip" style="white-space: pre-line">{{ mgMethod.instructions }}</div>
          <div v-if="mgMethod?.localOnly" class="notice" style="border-color: var(--warn, #d97706); white-space: pre-line">
            这种方式读取的是<strong>运行 Magpie 那台机器</strong>上的本机客户端与回调端口，不是打开面板的这台电脑。远程/容器部署请改用插件提供的「粘贴 Token / 导入凭据」方式。
          </div>

          <template v-for="(p, i) in (mgMethod?.prompts || [])" :key="p.key || i">
            <label class="field-label">{{ p.message || p.label || p.key || "参数" }}</label>
            <select
              v-if="String(p.type || '').toLowerCase() === 'select'"
              v-model="mg.prompts[p.key || `p${i}`]"
              class="input"
              :disabled="mg.busy"
            >
              <option v-for="(o, oi) in (p.options || [])" :key="oi" :value="String(o.value ?? o.label ?? '')">
                {{ o.label ?? o.value }}<template v-if="o.hint">（{{ o.hint }}）</template>
              </option>
            </select>
            <textarea
              v-else-if="(mgMethod?.import || mgMethod?.file?.field === p.key) && p.key === 'key'"
              v-model="mg.prompts[p.key || `p${i}`]"
              class="input"
              rows="4"
              :placeholder="p.placeholder || '粘贴导出的 JSON / JWT.json 内容'"
              :disabled="mg.busy"
            ></textarea>
            <input
              v-else
              v-model="mg.prompts[p.key || `p${i}`]"
              class="input"
              :type="mgSecretPrompt(p) ? 'password' : 'text'"
              :placeholder="p.placeholder || ''"
              autocomplete="off"
              :disabled="mg.busy"
            >
          </template>

          <template v-if="mgCanPickFile">
            <label class="field-label">或选择凭据文件</label>
            <input
              class="input"
              type="file"
              :accept="mgMethod?.file?.accept || '.json,application/json'"
              :disabled="mg.busy"
              @change="mgReadFile(($event.target as HTMLInputElement).files?.[0])"
            >
          </template>

          <template v-if="mgNeedsKey">
            <label class="field-label">API Key</label>
            <input
              v-model="mg.key"
              class="input"
              type="password"
              autocomplete="off"
              :disabled="mg.busy"
              :placeholder="`粘贴 ${platforms.label(platform)} 的 API Key`"
            >
          </template>

          <div class="oauth-manual-actions">
            <button class="btn btn-primary btn-sm" type="button" :disabled="mg.busy || !mgMethod" @click="mgStart">
              <AppIcon name="key" /> {{ mgIsApi ? '鉴权并恢复该账号' : '打开授权页并恢复该账号' }}
            </button>
          </div>

          <div v-if="mg.error" class="notice notice-error" style="white-space: pre-line">{{ mg.error }}</div>

          <template v-if="mg.flowStarted">
            <div v-if="mg.flowUrl" class="oauth-link-row">
              <a class="oauth-link" :href="mg.flowUrl" target="_blank" rel="noopener">打开授权页面</a>
              <button class="btn btn-ghost btn-sm" type="button" @click="copyMagpieLink"><AppIcon name="copy" /> 复制链接</button>
            </div>
            <div v-if="mg.status" class="oauth-status" style="white-space: pre-line">
              <span v-if="mg.busy" class="spinner"></span><span>{{ mg.status }}</span>
            </div>
            <template v-if="mg.needsCode">
              <label class="field-label">{{ mg.codeLabel }}</label>
              <input v-model="mg.code" class="input" type="text" autocomplete="one-time-code" :placeholder="mg.codePlaceholder">
              <div class="oauth-manual-actions">
                <button class="btn btn-primary btn-sm" type="button" :disabled="mg.submittingCode" @click="mgSubmitCode">
                  {{ mgSubmitCodeText }}
                </button>
              </div>
            </template>
          </template>
        </template>
      </div>
    </template>

    <!-- OAuth 重新授权 -->
    <template v-else-if="kind === 'oauth'">
      <div v-if="!started" class="reauth-actions">
        <button class="btn btn-primary" type="button" :disabled="busy" @click="startOAuth">
          <AppIcon name="key" /> 开始重新授权
        </button>
      </div>
      <div v-if="started" class="oauth-link-row">
        <a class="oauth-link" :href="authUrl" target="_blank" rel="noopener">打开授权页面</a>
        <button class="btn btn-ghost btn-sm" type="button" @click="copyLink"><AppIcon name="copy" /> 复制链接</button>
      </div>
      <div v-if="started && manual" class="oauth-manual">
        <div class="oauth-manual-tip">
          没有自动完成？当应用部署在服务器上时，Trae 会把浏览器先重定向到你<em>本机</em>的
          <code>127.0.0.1:18080</code>，服务器收不到回调。请复制浏览器地址栏中
          <code>127.0.0.1:18080/authorize?...</code> 的<em>完整链接</em>粘贴到下面并提交。
        </div>
        <textarea v-model="manualUrl" class="input oauth-manual-input" rows="2" placeholder="http://127.0.0.1:18080/authorize?isRedirect=true&scope=solo&data=...&refreshToken=..."></textarea>
        <div class="oauth-manual-actions">
          <button class="btn btn-ghost btn-sm" type="button" :disabled="manualBusy" @click="submitManualCallback">提交回调完成授权</button>
        </div>
      </div>
    </template>

    <!-- 手机验证码 / Cookie·凭证 双通道 -->
    <template v-else>
      <div v-if="both" class="login-method-switch">
        <button type="button" class="login-method" :class="{ 'is-active': method === 'sms' }" @click="method = 'sms'">手机验证码</button>
        <button type="button" class="login-method" :class="{ 'is-active': method === 'cred' }" @click="method = 'cred'">Cookie / 凭证</button>
      </div>
      <template v-if="kind === 'sms'">
        <div class="oauth-manual">
          <div class="muted" style="font-size: 12px; margin: -2px 0 8px">{{ phoneHint }}</div>
          <input v-model="phone" class="input" inputmode="numeric" placeholder="11 位中国大陆手机号">
          <div class="oauth-manual-actions">
            <button class="btn btn-ghost btn-sm" type="button" :disabled="smsBusy" @click="sendSms"><AppIcon name="key" /> 发送验证码</button>
          </div>
          <input v-model="code" class="input" inputmode="numeric" placeholder="6 位短信验证码">
          <div class="oauth-manual-actions">
            <button class="btn btn-primary btn-sm" type="button" :disabled="smsBusy" @click="loginSms"><AppIcon name="check-circle" /> 登录并恢复该账号</button>
          </div>
        </div>
      </template>
      <template v-else>
        <div class="oauth-manual">
          <div class="oauth-manual-tip">{{ pasteMeta.tip || "粘贴该平台的新凭证（Cookie 或 accessToken），保存时会先校验可用性。" }}</div>
          <textarea v-model="credText" class="input oauth-manual-input" rows="6" :placeholder="pasteMeta.placeholder || 'Cookie 或 accessToken=...'"></textarea>
          <div class="oauth-manual-actions">
            <button class="btn btn-primary btn-sm" type="button" :disabled="credBusy" @click="submitCred"><AppIcon name="key" /> 更新凭证</button>
          </div>
        </div>
      </template>
    </template>

    <div v-if="status.visible" class="oauth-status" :class="status.cls.replace('oauth-status', '').trim()">
      <span v-if="!status.cls.includes('done') && !status.cls.includes('failed')" class="spinner"></span>
      <span>{{ status.text }}</span>
    </div>
  </AppModal>
</template>