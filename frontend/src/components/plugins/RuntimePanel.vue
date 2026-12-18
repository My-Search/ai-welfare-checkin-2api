<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";

import AppIcon from "@/components/common/AppIcon.vue";
import AppModal from "@/components/common/AppModal.vue";
import { useMarketStore } from "@/stores/market";
import type { AuthMethod, MagpieProvider } from "@/stores/market";
import { useUiStore } from "@/stores/ui";

const emit = defineEmits<{ (e: "count", text: string, tone: string): void; (e: "connected"): void }>();

const market = useMarketStore();
const ui = useUiStore();

const rt = computed(() => market.runtimes.magpie || {});
const outputs = reactive<Record<string, string>>({});

function showOutput(id: string, data: unknown): void {
  outputs[id] = JSON.stringify(data, null, 2).slice(0, 20000);
}

async function loadProviders(): Promise<void> {
  try {
    await market.loadProviders();
    emit("count", rt.value.running ? "运行中" : "未启动", rt.value.running ? "ok" : "warn");
  } catch { /* 错误在面板内展示 */ }
}

async function runtime(kind: "start" | "reload" | "stop"): Promise<void> {
  try {
    if (kind === "reload") ui.toast("正在重载运行时…");
    await market.runtimeAction(kind);
    emit("count", rt.value.running ? "运行中" : "未启动", rt.value.running ? "ok" : "warn");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function connect(): Promise<void> {
  try {
    ui.toast("正在接入 Magpie 网关…");
    const res = await market.connectMagpie();
    ui.toast(`已接入自定义提供商 ${res.provider?.name || "Magpie Runtime"}（${res.providers?.join("、") || "无 provider"}）`, "ok");
    emit("connected");
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function providerModels(id: string): Promise<void> {
  try { showOutput(id, await market.providerModels(id)); } catch (e) { ui.toast((e as Error).message, "err"); }
}

async function providerCall(id: string, kind: "usage" | "checkin"): Promise<void> {
  try {
    ui.toast(kind === "usage" ? "正在查询额度…" : "正在签到…");
    showOutput(id, await market.providerCall(id, kind));
  } catch (e) {
    ui.toast((e as Error).message, "err");
  }
}

async function importAccount(p: MagpieProvider): Promise<void> {
  if (!p.platform) { ui.toast("该 provider 还没有映射平台，请先在插件市场启用对应插件", "err"); return; }
  try {
    ui.toast("正在用已授权凭证创建账号…");
    const res = await market.importCurrent(p.platform);
    ui.toast(res.created ? `账号已创建：${res.uid}` : "已更新该账号的凭证", "ok");
  } catch (e) {
    ui.toast(`创建账号失败：${(e as Error).message}`, "err");
  }
}

async function toggleOption(p: MagpieProvider, key: string, value: boolean): Promise<void> {
  try {
    await market.setProviderOption(p.id, key, value);
    ui.toast(`${key} 已${value ? "开启" : "关闭"}`, "ok");
  } catch (e) {
    ui.toast(`保存开关失败：${(e as Error).message}`, "err");
  }
}

/* ---------- 鉴权弹窗 ---------- */
const authOpen = ref(false);
const authProvider = ref<MagpieProvider | null>(null);
const authError = ref("");
const authMethodIndex = ref(0);
const authInputs = ref<Record<string, string>>({});
const authKey = ref("");
const authInstructions = ref("浏览器完成登录后，本页会自动轮询结果。");
const authUrl = ref("");
const authFlowText = ref("");
const authCode = ref("");
const authNeedsCode = ref(false);
const authManualCallback = ref(false);
const authCodeLabel = ref("验证码 / 回调链接");
const authCodePlaceholder = ref("短信验证码，或授权后回调地址");
const authFlowId = ref("");
let authTimer: number | null = null;

const authMethods = computed<AuthMethod[]>(() => authProvider.value?.auth?.methods || []);
const currentMethod = computed<AuthMethod | null>(() =>
  authMethods.value.find((m) => m.index === authMethodIndex.value) || authMethods.value[0] || null);
/** 官方规则：api 方式只有既非 keyless 也非 keyAsked（宿主给 needsKey）时才要单独的 API Key。 */
const needsApiKey = computed(() => {
  const m = currentMethod.value;
  if (!m) return false;
  if (typeof m.needsKey === "boolean") return m.needsKey;
  return m.type === "api" && !m.keyless && !m.keyAsked;
});
/** 插件声明的说明 + 本机客户端限制。 */
const methodNotes = computed(() => {
  const m = currentMethod.value;
  if (!m) return "";
  const notes: string[] = [];
  if (m.instructions) notes.push(String(m.instructions));
  if (m.localOnly) {
    notes.push("这种方式读取的是运行 Magpie 那台机器上的本机客户端与回调端口，不是打开面板的这台电脑。服务器/容器部署请改用「粘贴 Token / 导入凭据」方式。");
  }
  return notes.join("\n");
});

function resetCodeState(): void {
  authNeedsCode.value = false;
  authManualCallback.value = false;
  authCodeLabel.value = "验证码 / 回调链接";
  authCodePlaceholder.value = "短信验证码，或授权后回调地址";
  authCode.value = "";
}

function initAuthInputs(): void {
  const values: Record<string, string> = {};
  (currentMethod.value?.prompts || []).forEach((p, i) => {
    const key = p.key || `value${i}`;
    if (String(p.type || "").toLowerCase() === "select") {
      const first = (p.options || [])[0];
      values[key] = String((first as any)?.value ?? (first as any)?.label ?? "");
    } else {
      values[key] = "";
    }
  });
  authInputs.value = values;
}

watch(authMethodIndex, () => {
  authError.value = "";
  authFlowText.value = "";
  authUrl.value = "";
  resetCodeState();
  initAuthInputs();
});

function friendlyAuthError(message: string): string {
  const msg = String(message || "");
  if (/product agreements|accept its product agreements/i.test(msg)) {
    return `${msg}\n提示：这是插件本机的前置检查（读取 $XDG_STATE_HOME/deveco/product-agreement.json 或 DevEco Studio 缓存）。服务器/容器上可改选「Paste a JWT token (headless / remote)」直接粘贴 JWT，或把本机已同意协议的记录放到运行时 HOME/XDG_STATE_HOME 对应目录后再用浏览器授权。`;
  }
  return msg;
}

function authLabel(p: MagpieProvider): string {
  return p.auth?.configured ? `已鉴权${p.auth.current?.accountId ? " · " + p.auth.current.accountId : ""}` : "未鉴权";
}

function stopPolling(): void {
  if (authTimer !== null) { window.clearInterval(authTimer); authTimer = null; }
  authFlowId.value = "";
}

function openAuth(p: MagpieProvider): void {
  authProvider.value = p;
  authError.value = "";
  authInputs.value = {};
  authKey.value = "";
  resetCodeState();
  authFlowText.value = "";
  authUrl.value = "";
  authInstructions.value = "浏览器完成登录后，本页会自动轮询结果。";
  authMethodIndex.value = authMethods.value[0]?.index ?? 0;
  initAuthInputs();
  authOpen.value = true;
}

function closeAuth(): void {
  stopPolling();
  authOpen.value = false;
}

async function importAfterAuth(p: MagpieProvider | null): Promise<void> {
  if (!p?.platform) return;
  try {
    const res = await market.importCurrent(p.platform);
    ui.toast(res.created ? `已自动创建账号：${res.uid}` : "已更新该账号的凭证", "ok");
  } catch (e) {
    ui.toast(`鉴权已保存，但自动建账号失败：${(e as Error).message}`, "err");
  }
}

function pollAuthFlow(providerId: string, flowId: string): void {
  stopPolling();
  authFlowId.value = flowId;
  const tick = async (): Promise<void> => {
    try {
      const res = await fetchPoll(flowId);
      authFlowText.value = `状态：${res.status}${res.error ? " · " + res.error : ""}`;
      if (res.status === "success") {
        stopPolling();
        ui.toast("OAuth 登录成功", "ok");
        const p = market.providers.find((x) => x.id === providerId) || { id: providerId } as MagpieProvider;
        await importAfterAuth(p);
        await loadProviders();
        window.setTimeout(closeAuth, 800);
      } else if (res.status === "failed") {
        stopPolling();
        authError.value = res.error || "OAuth 未完成";
      }
    } catch (e) {
      authFlowText.value = `轮询失败：${(e as Error).message}`;
    }
  };
  void tick();
  authTimer = window.setInterval(tick, 2200);
}

async function fetchPoll(flowId: string): Promise<{ status: string; error?: string }> {
  const { http } = await import("@/api/http");
  return http.get(`/api/plugin-market/magpie/oauth/${encodeURIComponent(flowId)}`);
}

async function submitAuth(): Promise<void> {
  const p = authProvider.value;
  const method = currentMethod.value;
  if (!p || !method) return;
  authError.value = "";
  const inputs: Record<string, string> = { ...authInputs.value };
  for (const k of Object.keys(inputs)) inputs[k] = String(inputs[k] ?? "").trim();
  const apiKey = authKey.value.trim();
  if (needsApiKey.value && !apiKey) { authError.value = "请填写 API Key"; return; }
  try {
    const { http } = await import("@/api/http");
    const res = await http.post<{
      flowId?: string; url?: string; instructions?: string; method?: string;
      acceptsCode?: boolean; manualCallback?: boolean; loopbackPorts?: string[];
    }>(
      "/api/plugin-market/magpie/auth/method",
      { provider: p.id, index: method.index, inputs, key: apiKey },
    );
    if (method.type === "api") {
      ui.toast("鉴权已保存", "ok");
      await importAfterAuth(p);
      closeAuth();
      await loadProviders();
      return;
    }
    const isCode = String(res.method || "").toLowerCase() === "code" || !!res.acceptsCode;
    const ports = Array.isArray(res.loopbackPorts) ? res.loopbackPorts : [];
    const manual = !isCode && (!!res.manualCallback || ports.length > 0);
    authUrl.value = res.url || "";
    authInstructions.value = res.instructions || authInstructions.value;
    resetCodeState();
    authManualCallback.value = manual;
    authNeedsCode.value = isCode || manual;
    if (isCode) {
      authCodeLabel.value = "验证码 / 回调链接";
      authCodePlaceholder.value = "短信验证码，或授权后回调地址";
    } else if (manual) {
      authCodeLabel.value = "服务器部署：粘贴浏览器回调地址";
      authCodePlaceholder.value = `浏览器地址栏里 127.0.0.1:${ports[0] || "端口"}/callback?... 的完整地址`;
      authInstructions.value = `${authInstructions.value}\n若浏览器打不开 127.0.0.1 页面：复制浏览器地址栏完整地址粘贴到下方提交，由服务器本机重放给插件完成登录。`;
    }
    if (authUrl.value) window.open(authUrl.value, "_blank", "noopener");
    if (res.flowId) pollAuthFlow(p.id, res.flowId);
  } catch (e) {
    authError.value = friendlyAuthError((e as Error).message);
  }
}

async function submitAuthCode(): Promise<void> {
  const code = authCode.value.trim();
  if (!authFlowId.value) return;
  if (!code) { authError.value = authManualCallback.value ? "请粘贴浏览器最终停留的完整回调地址" : "请填写验证码或回调链接"; return; }
  try {
    const { http } = await import("@/api/http");
    const res = await http.post<{ status: string; error?: string; hint?: string; nextUrl?: string }>(
      `/api/plugin-market/magpie/oauth/${encodeURIComponent(authFlowId.value)}/code`,
      { code },
    );
    authError.value = "";
    if (res.status === "success") {
      stopPolling();
      ui.toast("登录成功", "ok");
      await importAfterAuth(authProvider.value);
      await loadProviders();
      window.setTimeout(closeAuth, 800);
    } else if (res.status === "failed") {
      authError.value = res.error || "授权未完成";
    } else if (res.nextUrl) {
      authUrl.value = res.nextUrl;
      authFlowText.value = res.hint || "还需继续授权，请打开下一步授权页并回填新的回调地址。";
      authCode.value = "";
      window.open(res.nextUrl, "_blank", "noopener");
    } else if (res.error) {
      authError.value = res.error;
    } else {
      authFlowText.value = res.hint || "已提交，等待授权完成…";
    }
  } catch (e) {
    authError.value = (e as Error).message;
  }
}

onMounted(loadProviders);
onBeforeUnmount(stopPolling);
</script>

<template>
  <section class="card settings-card" id="magpie-runtime-card">
    <div class="market-head">
      <div class="market-head-text">
        <h3><AppIcon name="server" /> Magpie 运行时</h3>
        <p class="muted">本地 sidecar 加载已启用的 Magpie provider 包，并暴露 OpenAI 兼容网关；
          「接入反代」会把网关登记成一个自定义提供商，模型与对话走既有编排。</p>
      </div>
      <div class="market-toolbar">
        <button class="btn btn-ghost btn-sm" type="button" @click="runtime('start')"><AppIcon name="play" /> 启动</button>
        <button class="btn btn-ghost btn-sm" type="button" @click="runtime('reload')"><AppIcon name="refresh" /> 重载</button>
        <button class="btn btn-ghost btn-sm" type="button" @click="runtime('stop')"><AppIcon name="pause" /> 停止</button>
        <button class="btn btn-primary btn-sm" type="button" @click="connect"><AppIcon name="zap" /> 接入反代</button>
      </div>
    </div>
    <div class="runtime-panel">
      <div class="runtime-line">
        <span class="tag" :class="rt.running ? 'ok' : 'warn'">{{ rt.running ? "运行中" : "未启动" }}</span>
        <span v-if="rt.available" class="tag">{{ rt.bin || "" }}</span>
        <span v-else class="tag err">未找到 Node/Bun</span>
        <span class="muted">端口 {{ rt.port || "—" }}</span>
        <span class="muted">插件 {{ rt.plugins ?? 0 }} · provider {{ rt.providers ?? 0 }}</span>
        <span v-if="rt.error" class="err-text">{{ rt.error }}</span>
        <span v-if="(rt.errors || []).length" class="err-text" :title="(rt.errors || []).join('\n')">{{ (rt.errors || [])[0] }}</span>
      </div>
      <div class="runtime-hint muted">
        安装 Magpie provider 包后，每个 provider 会以
        <code>magpie-&lt;provider&gt;</code> 平台出现在账号树与「添加账号」；「鉴权」成功会自动
        创建/更新该 provider 的账号（也可点「建账号」用已有授权补建）。「接入反代」是
        可选的整栈入口，另建 <code>magpie-runtime</code> 自定义提供商。
      </div>
    </div>

    <div class="provider-list">
      <div v-if="market.providersError" class="notice notice-error">运行时不可用：{{ market.providersError }}</div>
      <div v-else-if="market.providersLoading" class="muted market-loading">同步运行时…</div>
      <div v-else-if="!market.providers.length" class="empty-market muted">
        还没有已启用的 Magpie provider。先在上面的市场里安装 <code>@magpie-community/opencode-*-auth</code> 包并启用。
      </div>
      <template v-else>
        <div v-for="p in market.providers" :key="p.id" class="provider-row">
          <div class="provider-main">
            <div class="provider-name">
              <AppIcon name="sparkle" cls="platform-icon" />{{ p.name }}
              <span class="tag">{{ p.id }}</span>
              <span class="tag" :class="p.auth?.configured ? 'ok' : 'warn'">{{ authLabel(p) }}</span>
              <span v-if="p.platform" class="tag" :class="Number(p.accounts || 0) > 0 ? 'ok' : 'warn'">{{ Number(p.accounts || 0) }} 账号</span>
            </div>
            <div class="provider-meta">
              <span v-for="c in p.capabilities || []" :key="c" class="chip">{{ c }}</span>
              <span class="muted">静态模型 {{ (p.models || []).length }} 个 · {{ p.npm || "未声明 npm" }}</span>
            </div>
            <div v-if="(p.auth?.options || []).length" class="provider-options">
              <label v-for="o in p.auth?.options || []" :key="o.key" class="provider-switch" :title="o.descriptions?.zh || o.description || ''">
                <input type="checkbox" :checked="o.on === true" @change="toggleOption(p, o.key, ($event.target as HTMLInputElement).checked)">
                <span>{{ o.labels?.zh || o.label || o.key }}</span>
              </label>
            </div>
          </div>
          <div class="provider-actions">
            <button class="btn btn-ghost btn-sm" type="button" @click="openAuth(p)"><AppIcon name="key" /> 鉴权</button>
            <button v-if="p.auth?.configured && p.platform" class="btn btn-primary btn-sm" type="button" @click="importAccount(p)"><AppIcon name="user-plus" /> 建账号</button>
            <button class="btn btn-ghost btn-sm" type="button" @click="providerModels(p.id)"><AppIcon name="list" /> 模型</button>
            <button class="btn btn-ghost btn-sm" type="button" @click="providerCall(p.id, 'usage')"><AppIcon name="gauge" /> 用量</button>
            <button class="btn btn-ghost btn-sm" type="button" @click="providerCall(p.id, 'checkin')"><AppIcon name="coins" /> 签到</button>
          </div>
          <pre v-if="outputs[p.id]" class="provider-output">{{ outputs[p.id] }}</pre>
        </div>
      </template>
    </div>
  </section>

  <AppModal :open="authOpen" :title="`${authProvider?.name || ''} · 鉴权`" @update:open="(v: boolean) => { if (!v) closeAuth(); }">
    <div v-if="authError" class="notice notice-error" style="white-space: pre-line">{{ authError }}</div>
    <label class="field-label">鉴权方式</label>
    <select v-model.number="authMethodIndex" class="input">
      <option v-for="m in authMethods" :key="m.index" :value="m.index">{{ m.label }}（{{ m.type }}）</option>
    </select>
    <div class="auth-prompts">
      <template v-if="!currentMethod">
        <div class="notice notice-error">该 provider 没有可用的鉴权方式。</div>
      </template>
      <template v-else>
        <p v-if="methodNotes" class="muted" style="white-space: pre-line">{{ methodNotes }}</p>
        <template v-for="(pr, i) in currentMethod.prompts || []" :key="i">
          <label class="field-label" style="margin-top:10px">{{ pr.message || pr.label || pr.key }}</label>
          <select v-if="pr.type === 'select'" v-model="authInputs[pr.key || 'value']" class="input">
            <option v-for="o in pr.options || []" :key="o.value ?? ''" :value="o.value ?? ''">{{ o.label ?? o.value ?? "" }}</option>
          </select>
          <textarea
            v-else-if="(currentMethod.import || currentMethod.file?.field === pr.key) && pr.key === 'key'"
            v-model="authInputs[pr.key || 'value']"
            class="input"
            rows="4"
            :placeholder="pr.placeholder || '粘贴导出的 JSON / JWT.json 内容'"
          ></textarea>
          <input v-else v-model="authInputs[pr.key || 'value']" class="input" :placeholder="pr.placeholder || pr.message || pr.key">
        </template>
        <template v-if="needsApiKey">
          <label class="field-label">API Key / Token</label>
          <input v-model="authKey" class="input" type="password" autocomplete="off" spellcheck="false" placeholder="粘贴该 provider 的 API Key">
          <p class="muted" style="font-size:12px;margin:6px 0 0">
            只保存在本机运行时（<code>data/plugin_market/magpie/auth.json</code>），不会回显完整值。
          </p>
        </template>
        <template v-else-if="currentMethod.type === 'api'">
          <p class="muted" style="font-size:12px;margin:6px 0 0">
            该方式由插件直接校验上方凭证，无需再填 API Key。
          </p>
        </template>
        <template v-else>
          <div class="auth-oauth">
            <p class="muted" style="white-space: pre-line">{{ authInstructions }}</p>
            <a v-if="authUrl" class="btn btn-ghost btn-sm" target="_blank" rel="noopener" :href="authUrl">打开登录页</a>
            <div v-if="authNeedsCode" style="margin-top:10px">
              <label class="field-label">{{ authCodeLabel }}</label>
              <input v-model="authCode" class="input" autocomplete="one-time-code" spellcheck="false" :placeholder="authCodePlaceholder">
              <button class="btn btn-ghost btn-sm" style="margin-top:8px" type="button" @click="submitAuthCode"><AppIcon name="check-circle" /> {{ authManualCallback ? "提交回调地址" : "提交" }}</button>
            </div>
            <div class="auth-flow muted">{{ authFlowText }}</div>
          </div>
        </template>
      </template>
    </div>
    <button class="btn btn-primary" style="margin-top:14px;width:100%" type="button" @click="submitAuth"><AppIcon name="check-circle" /> 保存 / 开始</button>
  </AppModal>
</template>