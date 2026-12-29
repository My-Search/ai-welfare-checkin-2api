<script setup lang="ts">
/** 添加账号弹窗：单「所属分组」下拉决定平台（与旧版 #modal-add 一致），
 *  底部主按钮文案与配色跟随所选分组的平台；DOM 与类名对齐旧版模板。 */
import { computed, reactive, ref, watch } from "vue";

import { http } from "@/api/http";
import type { AccountSetupInfo, TreeNode } from "@/api/types";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import LocalCallbackHelper from "@/components/accounts/LocalCallbackHelper.vue";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";

const props = defineProps<{ open: boolean; platforms: TreeNode[]; presetPlatform?: string }>();
const emit = defineEmits<{
  (e: "update:open", v: boolean): void;
  (e: "saved", info: AccountSetupInfo): void;
}>();

const platforms = usePlatformStore();
const ui = useUiStore();

const groupId = ref("");
const name = ref("");
const busy = ref(false);
const error = ref("");
const showOauth = ref(false);

/* 粘贴凭证 */
const pasteText = ref("");
const pasteOpen = ref(false);
/* 短信 */
const smsMethod = ref<"sms" | "cred">("sms");
const smsPhone = ref("");
const smsCode = ref("");
const smsBusy = ref(false);
const smsSession = ref("");
/* OAuth */
const oauth = reactive({
  started: false,
  url: "",
  hint: "",
  flowId: "",
  status: "",
  manual: false,
  postOnly: false,
  manualUrl: "",
  manualBusy: false,
});
let pollTimer: number | null = null;
let popup: Window | null = null;

/* ---------- 分组下拉：平台根 + 各级分组（对齐旧版文案） ---------- */
const groupOptions = computed<Array<{ value: string; label: string }>>(() => {
  const out: Array<{ value: string; label: string }> = [];
  const roots = props.platforms.filter((p) => p.type === "platform");
  roots.forEach((p) => {
    out.push({ value: `root:${p.platform}`, label: `${p.name || platforms.label(String(p.platform))} 根目录` });
  });
  const walk = (node: TreeNode, prefix: string, pf?: string): void => {
    const plat = node.type === "platform" ? String(node.platform) : pf;
    if (node.type !== "group") return;
    out.push({ value: String(node.id), label: `${prefix}${node.name}（${platforms.label(plat || "")}）` });
    ((node.children as TreeNode[]) || []).forEach((c) => walk(c, `${prefix}　`, plat));
  };
  props.platforms.forEach((p) => ((p.children as TreeNode[]) || []).forEach((c) => walk(c, "", String(p.platform))));
  return out;
});

/** 所选分组的所属平台：`root:xxx` 只截掉 root: 前缀（自定义提供商键含第二个冒号） */
const platform = computed(() => {
  const g = groupId.value;
  if (!g) return "";
  if (g.startsWith("root:")) return g.slice("root:".length);
  let owner = "";
  const walk = (node: TreeNode, pf: string): void => {
    const cur = node.type === "platform" ? String(node.platform) : pf;
    if (String(node.id) === g) owner = cur;
    ((node.children as TreeNode[]) || []).forEach((c) => walk(c, cur));
  };
  props.platforms.forEach((p) => walk(p, String(p.platform)));
  return owner;
});

const meta = computed(() => platforms.meta(platform.value));
const isCustom = computed(() => platforms.isCustom(platform.value));
const pasteMeta = computed<Record<string, any>>(() => (typeof meta.value?.paste === "object" && meta.value?.paste ? meta.value.paste : {}));
const auth = computed<Record<string, any>>(() => meta.value?.auth || {});
const callbackPaste = computed<Record<string, any>>(() => auth.value.callbackPaste || {});
const postOnlyCallback = computed(() => !!callbackPaste.value.postOnly);
const localHelperCallback = computed(() => {
  const cb = callbackPaste.value;
  if (!cb.endpoint || !cb.localPort || !cb.localPath) return false;
  // 本机部署且 18080 由应用自己的回调服务占用时直接自动完成，无需再运行助手
  const localOrigin = ["localhost", "127.0.0.1", "[::1]"].includes(window.location.hostname);
  if (localOrigin && Number(cb.localPort) === 18080 && !cb.postOnly) return false;
  return true;
});
const needsLocalHelper = computed(() => postOnlyCallback.value || localHelperCallback.value);
const smsFlow = computed<Record<string, any> | null>(() => platforms.smsFlowOf(platform.value));
const oauthCapable = computed(() => {
  const t = auth.value.type;
  return (t === "device-poll" || t === "url-poll") && !!auth.value.start && !!auth.value.poll;
});
const manualOnly = computed(() => platforms.manualPlatforms.includes(platform.value) && !isCustom.value);
const both = computed(() => platforms.hasBothLoginFlows(platform.value));
const oauthPasteFallback = computed(() => platforms.oauthPasteFallback.includes(platform.value));
const brandClass = computed(() => {
  const p = platform.value;
  if (!p) return "";
  return p === "autoclaw-intl" ? "btn-autoclaw" : `btn-${p}`;
});

type FlowKind = "custom" | "sms" | "cred" | "oauth" | "manual";
const flowKind = computed<FlowKind>(() => {
  const p = platform.value;
  if (!p) return "cred";
  if (isCustom.value) return "custom";
  if (smsFlow.value) return smsMethod.value === "sms" ? "sms" : "cred";
  if (manualOnly.value) return "manual";
  if (oauthCapable.value) return "oauth";
  return "cred";
});

/* 备注名跟随所选平台预填前缀（WorkBuddy- / Trae-） */
function syncNamePrefix(p: string): void {
  const cur = name.value.trim();
  const newPrefix = `${platforms.namePrefix(p)}-`;
  if (!cur) { name.value = newPrefix; return; }
  const known = platforms.list
    .map((m) => platforms.namePrefix(m.key))
    .sort((a, b) => b.length - a.length)
    .find((l) => cur.startsWith(`${l}-`));
  if (known) name.value = newPrefix + cur.slice(known.length + 1);
}

function resetAll(): void {
  const preset = props.presetPlatform;
  const roots = props.platforms.filter((p) => p.type === "platform");
  const hit = preset ? roots.find((p) => p.platform === preset) : null;
  const first = hit || roots[0];
  groupId.value = first ? `root:${first.platform}` : "";
  name.value = first ? `${platforms.namePrefix(String(first.platform))}-` : "";
  error.value = "";
  pasteText.value = "";
  pasteOpen.value = false;
  showOauth.value = false;
  smsMethod.value = smsFlow.value ? "sms" : "cred";
  smsPhone.value = "";
  smsCode.value = "";
  smsSession.value = "";
  stopPoll();
  closePopup();
  oauth.started = false;
  oauth.url = "";
  oauth.hint = "";
  oauth.flowId = "";
  oauth.status = "";
  oauth.manual = false;
  oauth.postOnly = false;
  oauth.manualUrl = "";
  oauth.manualBusy = false;
}

watch(() => props.open, (v) => { if (v) resetAll(); });
watch(platform, (p) => {
  if (!p) return;
  syncNamePrefix(p);
  smsMethod.value = smsFlow.value ? "sms" : "cred";
  pasteOpen.value = false;
  showOauth.value = false;
  stopPoll();
  closePopup();
  oauth.started = false;
});

function closePopup(): void {
  try { if (popup && !popup.closed) popup.close(); } catch { /* 忽略 */ }
  popup = null;
}

function close(): void {
  stopPoll();
  closePopup();
  emit("update:open", false);
}

function stopPoll(): void {
  if (pollTimer !== null) { window.clearTimeout(pollTimer); pollTimer = null; }
}

/* ---------- 凭证解析 ---------- */
function parseCreds(text: string): Record<string, unknown> {
  const raw = text.trim();
  if (!raw) throw new Error("请先粘贴凭证");
  if (raw.startsWith("{")) {
    const obj = JSON.parse(raw) as Record<string, unknown>;
    return isCustom.value ? pickCustomKey(obj) : obj;
  }
  const out: Record<string, string> = {};
  for (const line of raw.split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z][\w-]*)\s*[:=]\s*(.+?)\s*$/);
    if (m) out[m[1]] = m[2].replace(/^["']|["']$/g, "");
  }
  if (isCustom.value) return pickCustomKey(out);
  const field = meta.value?.tokenField || "accessToken";
  if (!Object.keys(out).length) {
    if (field === "cookie") return { cookie: raw };
    return { [field]: raw };
  }
  if (field === "cookie") {
    const keys = Object.keys(out);
    const single = keys.length === 1 && /^(cookie|Cookie|cookies)$/.test(keys[0]);
    if (!single) return { cookie: raw };
  }
  const pick = (...keys: string[]): string => {
    for (const k of keys) {
      const v = out[k];
      if (typeof v === "string" && v.trim()) return v.trim();
    }
    return "";
  };
  const res: Record<string, unknown> = {};
  if (field === "cookie") {
    res.cookie = pick("cookie", "Cookie", "cookies") || raw;
  } else {
    const tok = pick(field, "accessToken", "access_token", "token", "apiKey", "api_key", "key");
    if (!tok) throw new Error(`缺少 ${field}`);
    res[field] = tok;
    if (field === "accessToken") {
      const rt = pick("refreshToken", "refresh_token");
      if (rt) res.refreshToken = rt;
    }
  }
  const device = pick("deviceId", "device_id");
  if (device) res.deviceId = device;
  const exp = pick("expiresAt", "expires_at");
  if (exp && isFinite(Number(exp))) {
    const n = Number(exp);
    res.expiresAt = n > 1e11 ? n / 1000 : n;
  }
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
  const out: Record<string, unknown> = { apiKey: key };
  const base = src.baseUrl ?? src.base_url ?? src.api_base ?? src.apiBase;
  if (typeof base === "string" && base.trim()) out.baseUrl = base.trim();
  return out;
}

/* ---------- 保存 ---------- */
function buildName(uid: string): string {
  const shortPrefix = `${platforms.namePrefix(platform.value)}-`;
  const typed = name.value.trim();
  const isPlaceholder = !typed || typed === shortPrefix;
  if (!uid) return isPlaceholder ? platforms.label(platform.value) : typed;
  if (!isPlaceholder) return typed;
  const full = shortPrefix + uid;
  if (full.length <= 64) return full;
  const head = shortPrefix.replace(/-$/, "").slice(0, Math.max(0, 64 - uid.length - 1));
  return head ? `${head}-${uid}` : uid.slice(0, 64);
}

async function saveAccount(uid: string, credentials: Record<string, unknown>, nameTyped?: string): Promise<void> {
  const target = groupId.value || `root:${platform.value}`;
  const res = await http.post<{ id: string }>("/api/accounts", {
    platform: platform.value,
    name: nameTyped || buildName(uid),
    uid,
    group_id: target,
    credentials,
  });
  // 后端已登记 preparing 并后台执行首次签到 + 额度刷新；父组件负责显示
  // 「正在进行签到和刷新…」并在完成后刷新账号列表、额度与模型列表。
  emit("saved", {
    id: res.id,
    platform: platform.value,
    hasCheckin: !isCustom.value && meta.value?.hasCheckin !== false,
  });
  close();
}

/* ---------- 粘贴凭证提交 ---------- */
async function submitPaste(): Promise<void> {
  error.value = "";
  busy.value = true;
  try {
    let creds = parseCreds(pasteText.value);
    const check = pasteMeta.value.check;
    if (check && !isCustom.value) {
      const field = pasteMeta.value.tokenField || meta.value?.tokenField || "accessToken";
      const res = await http.post<{ credentials?: Record<string, unknown>; uid?: string }>(check, {
        platform: platform.value,
        credentials: creds,
        [field]: (creds as any)[field] || pasteText.value.trim(),
      });
      if (res?.credentials && Object.keys(res.credentials).length) creds = res.credentials;
      await saveAccount(String(res?.uid || ""), creds);
      return;
    }
    if (isCustom.value) {
      const pid = platform.value.split(":")[1] || "";
      const checkRes = await http.post<{ ok?: boolean; error?: string }>(`/api/providers/${pid}/check-key`, { apiKey: creds.apiKey });
      if (!checkRes.ok) { error.value = `Key 校验失败：${checkRes.error || "未知错误"}`; return; }
    }
    await saveAccount("", creds);
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    busy.value = false;
  }
}

/* ---------- 短信登录 ---------- */
async function sendSms(): Promise<void> {
  error.value = "";
  const flow = smsFlow.value;
  if (!flow?.send) { error.value = "该平台不支持验证码登录"; return; }
  const phone = smsPhone.value.trim();
  if (!/^1[3-9]\d{9}$/.test(phone)) { error.value = "请填写 11 位中国大陆手机号"; return; }
  smsBusy.value = true;
  try {
    const res = await http.post<{ device_id?: string; msgid?: string; msg_id?: string }>(flow.send, { phone });
    smsSession.value = res.device_id || res.msgid || res.msg_id || "";
    ui.toast("验证码已发送", "ok");
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    smsBusy.value = false;
  }
}

async function loginSms(): Promise<void> {
  error.value = "";
  const flow = smsFlow.value;
  if (!flow?.login) { error.value = "该平台不支持验证码登录"; return; }
  const phone = smsPhone.value.trim();
  const code = smsCode.value.trim();
  if (!phone || !code) { error.value = "请填写手机号与验证码"; return; }
  smsBusy.value = true;
  try {
    const body: Record<string, unknown> = { phone, code };
    if (smsSession.value) body[flow.session_body || "device_id"] = smsSession.value;
    const res = await http.post<{ uid?: string; credentials: Record<string, unknown> }>(flow.login, body);
    await saveAccount(String(res.uid || ""), res.credentials);
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    smsBusy.value = false;
  }
}

/* ---------- OAuth ---------- */
async function startOAuth(): Promise<void> {
  error.value = "";
  if (!oauthCapable.value) { error.value = "该平台不支持 OAuth 授权"; return; }
  // 需要本机回调助手时不预先打开空白页：等用户运行助手后再点「打开授权页面」
  if (!needsLocalHelper.value) popup = window.open("about:blank", "_blank");
  busy.value = true;
  try {
    const res = await http.post<Record<string, unknown>>(auth.value.start, {
      account_id: "",
      vendor: auth.value.vendor?.default || "",
      captcha_param: "",
    });
    const urlField = auth.value.urlField || "auth_url";
    const authUrl = String(res[urlField] || "");
    const flowId = String(res.flow_id || "");
    if (!flowId) throw new Error("未获取到授权流程 ID");
    oauth.started = true;
    showOauth.value = true;
    oauth.url = authUrl;
    oauth.flowId = flowId;
    oauth.manual = !!auth.value.manual && !!auth.value.callbackPaste?.endpoint;
    oauth.postOnly = oauth.manual && !!auth.value.callbackPaste?.postOnly;
    oauth.status = needsLocalHelper.value
      ? "请先复制并运行本地回调助手，再点击「打开授权页面」完成登录…"
      : oauth.manual
        ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
        : "等待你在授权页面完成登录…";
    oauth.hint = auth.value.hint || "";
    if (res.user_code) oauth.hint = `确认页面显示验证码：${String(res.user_code)}`;
    if (!needsLocalHelper.value) {
      if (popup && authUrl) {
        try { popup.location.replace(authUrl); } catch { window.open(authUrl, "_blank"); }
      } else if (authUrl) {
        window.open(authUrl, "_blank");
      }
    }
    pollOAuth(1);
  } catch (e) {
    closePopup();
    error.value = (e as Error).message;
  } finally {
    busy.value = false;
  }
}

function pollOAuth(fails: number): void {
  stopPoll();
  if (!oauth.flowId || !auth.value.poll) return;
  const interval = Number(auth.value.interval) || 3000;
  const tick = async (): Promise<void> => {
    let retry = 0;
    try {
      const res = await http.get<{ status?: string; uid?: string; user_id?: string; credentials?: Record<string, unknown>; error?: string; retry_after_ms?: number }>(
        `${auth.value.poll}?flow_id=${encodeURIComponent(oauth.flowId)}`,
      );
      fails = 0;
      if (res.status === "done") {
        stopPoll();
        oauth.status = "授权成功，正在保存账号…";
        await saveAccount(String(res.uid || res.user_id || ""), res.credentials || {});
        return;
      }
      if (res.status === "failed") {
        stopPoll();
        error.value = `添加失败：${res.error || "未知错误"}`;
        return;
      }
      if (res.status === "expired") {
        stopPoll();
        error.value = "授权已超时，请关闭后重试。";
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
  error.value = "";
  const endpoint = auth.value.callbackPaste?.endpoint;
  const url = oauth.manualUrl.trim();
  if (!endpoint) { error.value = "该平台不支持回调粘贴"; return; }
  if (!url) { error.value = "请先粘贴回调链接"; return; }
  stopPoll();
  oauth.manualBusy = true;
  try {
    const res = await http.post<{ status?: string; uid?: string; screen_name?: string; user_id?: string; credentials?: Record<string, unknown>; error?: string }>(
      endpoint,
      { flow_id: oauth.flowId, url },
    );
    if (res.status === "done") {
      await saveAccount(String(res.uid || res.screen_name || res.user_id || ""), res.credentials || {});
    } else if (res.status === "pending") {
      oauth.status = "已收到链接，等待门户返回结果…";
      pollOAuth(1);
    } else {
      error.value = `添加失败：${res.error || "未知错误"}`;
    }
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    oauth.manualBusy = false;
  }
}

async function pasteFromClipboard(): Promise<void> {
  try {
    const text = await navigator.clipboard.readText();
    if (!text || !text.trim()) { ui.toast("剪贴板是空的", "err"); return; }
    oauth.manualUrl = text.trim();
  } catch {
    ui.toast("浏览器不允许读取剪贴板，请手动粘贴链接", "err");
  }
}

async function copyLink(): Promise<void> {
  try {
    await navigator.clipboard.writeText(oauth.url);
    ui.toast("已复制授权链接", "ok");
  } catch {
    ui.toast("复制失败，请手动复制", "err");
  }
}

function openManual(): void {
  pasteOpen.value = true;
  showOauth.value = false;
}
</script>

<template>
  <AppModal :open="open" title="添加账号" @update:open="(v: boolean) => { if (!v) close(); }">
    <div v-if="error" class="notice notice-error">{{ error }}</div>

    <!-- 第一步：选分组 + 备注名 + 按平台展示鉴权入口 -->
    <div v-show="!oauth.started">
      <label class="field-label">所属分组</label>
      <select v-model="groupId" class="input">
        <option v-for="g in groupOptions" :key="g.value" :value="g.value">{{ g.label }}</option>
      </select>
      <label class="field-label">账号备注名（添加后可修改，仅留前缀则自动补账号 ID）</label>
      <input v-model="name" class="input" maxlength="64" placeholder="例如：WorkBuddy-主号 / Trae-测试号 / Qoder-主号">

      <div class="add-actions">
        <button
          v-if="oauthCapable && !manualOnly && !isCustom"
          class="btn"
          :class="brandClass"
          type="button"
          :disabled="busy"
          @click="startOAuth"
        ><AppIcon name="plus" /> <span>{{ platforms.label(platform) }} 授权添加</span></button>
        <button
          v-if="oauthPasteFallback"
          class="btn btn-ghost btn-sm"
          type="button"
          @click="pasteOpen ? (pasteOpen = false) : openManual()"
        >或粘贴凭证添加</button>
      </div>

      <!-- 两种登录方式：默认手机验证码，可切换为粘贴 Cookie / 凭证 -->
      <div v-if="smsFlow && both" class="login-method-switch">
        <button type="button" class="login-method" :class="{ 'is-active': smsMethod === 'sms' }" @click="smsMethod = 'sms'">手机验证码</button>
        <button type="button" class="login-method" :class="{ 'is-active': smsMethod === 'cred' }" @click="smsMethod = 'cred'">Cookie / 凭证</button>
      </div>

      <!-- 无 OAuth 平台（自定义提供商 / 小浣熊 / AutoClaw）或粘贴兜底：粘贴凭证添加 -->
      <div v-if="flowKind === 'custom' || flowKind === 'manual' || (flowKind === 'cred' && !smsFlow) || (pasteOpen && !smsFlow)" class="oauth-manual">
        <div class="oauth-manual-tip">
          <template v-if="isCustom">直接粘贴该提供商的 API Key（Bearer 鉴权），保存时会先请求 <code>{baseUrl}/models</code> 校验连通性。</template>
          <template v-else>{{ pasteMeta.tip || "粘贴该平台的登录凭证（Cookie 或 accessToken）。" }}</template>
        </div>
        <textarea v-model="pasteText" class="input oauth-manual-input" :rows="isCustom ? 4 : 6" :placeholder="pasteMeta.placeholder || (isCustom ? 'sk-...（API Key）或 apiKey=...' : 'Cookie 或 accessToken=...')"></textarea>
        <div class="oauth-manual-actions">
          <button class="btn btn-primary btn-sm" type="button" :disabled="busy" @click="submitPaste"><AppIcon name="key" /> 保存凭证并添加</button>
        </div>
      </div>

      <!-- 手机验证码登录平台 -->
      <div v-if="flowKind === 'sms'" class="oauth-manual">
        <div class="oauth-manual-tip">
          该平台上游没有 OAuth，默认用<b>手机号 + 短信验证码</b>登录；也可切到「Cookie / 凭证」直接粘贴客户端凭证。
        </div>
        <input v-model="smsPhone" class="input" inputmode="numeric" placeholder="11 位中国大陆手机号">
        <div class="oauth-manual-actions">
          <button class="btn btn-ghost btn-sm" type="button" :disabled="smsBusy" @click="sendSms"><AppIcon name="key" /> 发送验证码</button>
        </div>
        <input v-model="smsCode" class="input" inputmode="numeric" placeholder="6 位短信验证码">
        <div class="oauth-manual-actions">
          <button class="btn btn-primary btn-sm" type="button" :disabled="smsBusy" @click="loginSms"><AppIcon name="check-circle" /> 登录并添加</button>
        </div>
      </div>

      <!-- 短信平台切到 Cookie / 凭证（非短信）粘贴 -->
      <div v-if="smsFlow && smsMethod === 'cred' && flowKind === 'cred'" class="oauth-manual">
        <div class="oauth-manual-tip">{{ pasteMeta.tip || "粘贴该平台的登录凭证（Cookie 或 accessToken）。" }}</div>
        <textarea v-model="pasteText" class="input oauth-manual-input" rows="5" :placeholder="pasteMeta.placeholder || 'Cookie 或 accessToken=...'"></textarea>
        <div class="oauth-manual-actions">
          <button class="btn btn-primary btn-sm" type="button" :disabled="busy" @click="submitPaste"><AppIcon name="key" /> 保存凭证并添加</button>
        </div>
      </div>
    </div>

    <!-- 第二步：OAuth 授权进行中 -->
    <div v-show="showOauth">
      <div v-if="oauth.hint" class="oauth-hint" v-html="oauth.hint"></div>
      <div class="oauth-link-row">
        <a class="oauth-link" :href="oauth.url" target="_blank" rel="noopener">打开授权页面</a>
        <button class="btn btn-ghost btn-sm" type="button" @click="copyLink"><AppIcon name="copy" /> 复制链接</button>
      </div>
      <div v-if="oauth.manual" class="oauth-manual">
        <LocalCallbackHelper v-if="needsLocalHelper" :callback-paste="callbackPaste" :flow-id="oauth.flowId" />
        <template v-if="!oauth.postOnly">
          <div class="oauth-manual-tip" v-html="callbackPaste.tip || '若无法运行本机回调助手，也可以复制浏览器地址栏里的<em>完整回调链接</em>粘贴到下面并提交。'"></div>
          <textarea v-model="oauth.manualUrl" class="input oauth-manual-input" rows="2" :placeholder="callbackPaste.placeholder || '粘贴浏览器地址栏里的完整回调链接'"></textarea>
          <div class="oauth-manual-actions">
            <button class="btn btn-ghost btn-sm" type="button" @click="pasteFromClipboard">从剪贴板粘贴</button>
            <button class="btn btn-primary btn-sm" type="button" :disabled="oauth.manualBusy" @click="submitManualCallback"><AppIcon name="key" /> 提交回调完成添加</button>
          </div>
        </template>
      </div>
      <div class="oauth-status">
        <span class="spinner"></span> <span>{{ oauth.status || "等待你在授权页面完成登录…" }}</span>
      </div>
    </div>
  </AppModal>
</template>