<script setup lang="ts">
/** 添加账号弹窗：单「所属分组」下拉决定平台（与旧版 #modal-add 一致），
 *  底部主按钮文案与配色跟随所选分组的平台；DOM 与类名对齐旧版模板。 */
import { computed, reactive, ref, watch } from "vue";

import { http } from "@/api/http";
import type { TreeNode } from "@/api/types";
import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useMagpieAuth } from "@/composables/useMagpieAuth";
import { usePlatformStore } from "@/stores/platform";
import { useUiStore } from "@/stores/ui";

const props = defineProps<{ open: boolean; platforms: TreeNode[]; presetPlatform?: string }>();
const emit = defineEmits<{ (e: "update:open", v: boolean): void; (e: "saved"): void }>();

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
  manualUrl: "",
  manualBusy: false,
});
let pollTimer: number | null = null;
let popup: Window | null = null;

/* Magpie 插件平台鉴权（与旧版 #add-magpie 流程一致） */
const {
  st: mg,
  currentMethod: mgMethod,
  isApi: mgIsApi,
  needsKey: mgNeedsKey,
  canPickFile: mgCanPickFile,
  startText: mgStartText,
  submitCodeText: mgSubmitCodeText,
  methodLabel: mgMethodLabel,
  secretPrompt: mgSecretPrompt,
  loadPlatform: mgLoad,
  setMethod: mgSetMethod,
  readFile: mgReadFile,
  start: mgStart,
  submitCode: mgSubmitCode,
  importCurrent: mgImportCurrent,
  reset: mgReset,
} = useMagpieAuth({
  onCredentials: async (uid, credentials) => { await saveAccount(uid, credentials); },
});
const magpieHint = computed(() => String(meta.value?.auth?.hint || "该平台由 Magpie 插件提供，鉴权方式由插件声明。"));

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
const smsFlow = computed<Record<string, any> | null>(() => platforms.smsFlowOf(platform.value));
const isMagpie = computed(() => auth.value.type === "magpie");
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

type FlowKind = "custom" | "sms" | "cred" | "oauth" | "manual" | "magpie";
const flowKind = computed<FlowKind>(() => {
  const p = platform.value;
  if (!p) return "cred";
  if (isMagpie.value) return "magpie";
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
  oauth.manualUrl = "";
  oauth.manualBusy = false;
  mgReset();
  if (isMagpie.value) void mgLoad(platform.value);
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
  if (isMagpie.value) void mgLoad(p);
  else mgReset();
});

async function importMagpieCurrent(): Promise<void> {
  const target = groupId.value || `root:${platform.value}`;
  const res = await mgImportCurrent(target, name.value);
  if (!res) return;
  ui.toast(res.created ? `账号已创建：${res.uid || ""}` : "已更新该账号的凭证", "ok");
  emit("saved");
  close();
}

async function copyMagpieLink(): Promise<void> {
  try {
    await navigator.clipboard.writeText(mg.flowUrl);
    ui.toast("已复制授权链接", "ok");
  } catch {
    ui.toast("复制失败，请手动复制", "err");
  }
}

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
  ui.toast("账号已添加，正在后台执行首次签到", "ok");
  emit("saved");
  close();
  void res;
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
  popup = window.open("about:blank", "_blank");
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
    oauth.status = oauth.manual
      ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
      : "等待你在授权页面完成登录…";
    oauth.hint = auth.value.hint || "";
    if (res.user_code) oauth.hint = `确认页面显示验证码：${String(res.user_code)}`;
    if (popup && authUrl) {
      try { popup.location.replace(authUrl); } catch { window.open(authUrl, "_blank"); }
    } else if (authUrl) {
      window.open(authUrl, "_blank");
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
          v-if="oauthCapable && !manualOnly && !isCustom && !isMagpie"
          class="btn"
          :class="brandClass"
          type="button"
          :disabled="busy"
          @click="startOAuth"
        ><AppIcon name="plus" /> <span>{{ platforms.label(platform) }} 授权添加</span></button>
        <button
          v-if="oauthPasteFallback && !isMagpie"
          class="btn btn-ghost btn-sm"
          type="button"
          @click="pasteOpen ? (pasteOpen = false) : openManual()"
        >或粘贴凭证添加</button>
      </div>

      <!-- 第三方插件平台（Magpie）：鉴权方式由插件声明 -->
      <div v-if="isMagpie" class="oauth-manual">
        <div class="oauth-manual-tip">{{ magpieHint }}</div>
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
            这种方式读取的是<strong>运行 Magpie 那台机器</strong>上的本机客户端与回调端口，不是打开面板的这台电脑。远程/容器部署请改用插件提供的「粘贴 Token / 导入凭据」方式，或把本机客户端的凭据文件拷到服务器上导入。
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
              <AppIcon name="key" /> {{ mgIsApi ? (mgNeedsKey ? '鉴权并添加' : mgStartText) : '打开授权页并添加' }}
            </button>
            <button
              v-if="mg.configured"
              class="btn btn-ghost btn-sm"
              type="button"
              :disabled="mg.busy"
              @click="importMagpieCurrent"
            >用插件市场已授权凭证建账号</button>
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
        <div class="oauth-manual-tip">
          没有自动添加？当应用部署在服务器上时，Trae 会把浏览器先重定向到你<em>本机</em>的
          <code>127.0.0.1:18080</code>，服务器收不到回调。请复制浏览器地址栏中
          <code>127.0.0.1:18080/authorize?...</code> 的<em>完整链接</em>粘贴到下面并提交。
        </div>
        <textarea v-model="oauth.manualUrl" class="input oauth-manual-input" rows="2" placeholder="http://127.0.0.1:18080/authorize?isRedirect=true&scope=solo&data=...&refreshToken=..."></textarea>
        <div class="oauth-manual-actions">
          <button class="btn btn-ghost btn-sm" type="button" @click="pasteFromClipboard">从剪贴板粘贴</button>
          <button class="btn btn-primary btn-sm" type="button" :disabled="oauth.manualBusy" @click="submitManualCallback"><AppIcon name="key" /> 提交回调完成添加</button>
        </div>
      </div>
      <div class="oauth-status">
        <span class="spinner"></span> <span>{{ oauth.status || "等待你在授权页面完成登录…" }}</span>
      </div>
    </div>
  </AppModal>
</template>