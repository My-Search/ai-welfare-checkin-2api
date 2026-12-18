/** Magpie 插件平台鉴权流程：添加账号与重新授权共用的状态机。
 *
 *  对应旧版 static/app-accounts.js 的 loadMagpieMethods / startMagpieAuth /
 *  submitMagpieCode / loadMagpieContext / startMagpie —— Vue 迁移时这部分
 *  没有搬过来，导致「添加账号」对插件平台只显示一句提示。 */
import { computed, onScopeDispose, reactive } from "vue";

import { http } from "@/api/http";

export interface MagpieSelectOption {
  label?: string;
  value?: string;
  hint?: string;
}

export interface MagpiePrompt {
  key?: string;
  type?: string;
  message?: string;
  label?: string;
  placeholder?: string;
  options?: MagpieSelectOption[];
}

export interface MagpieMethod {
  index?: number;
  type?: string;
  label?: string;
  prompts?: MagpiePrompt[];
  keyless?: boolean;
  /** 官方 keyAsked：api 方式自带 authorize 且含 password prompt，prompt 即密钥输入。 */
  keyAsked?: boolean;
  /** 插件为该 method 实现了自定义 authorize（不是普通 API Key）。 */
  customAuthorize?: boolean;
}

export interface MagpieAuthOptions {
  /** 鉴权请求或轮询成功后拿到凭证，由页面负责入库（添加 / 覆盖）。 */
  onCredentials: (uid: string, credentials: Record<string, unknown>) => Promise<void> | void;
}

const FLOW_TTL_MS = 15 * 60 * 1000;
const POLL_INTERVAL_MS = 2500;

function methodLabel(m: MagpieMethod): string {
  return m.label || (String(m.type || "").toLowerCase() === "api" ? "API Key" : "OAuth 登录");
}

function secretPrompt(p: MagpiePrompt): boolean {
  return /key|jwt|token|secret|password|cookie/i.test(`${p.key || ""} ${p.message || ""}`);
}

/** 服务器/容器里插件授权失败的说明（如 DevEco 要求本机接受协议）补一句可操作的提示。 */
function friendlyError(message: string): string {
  const msg = String(message || "鉴权失败");
  if (/product agreements|accept its product agreements/i.test(msg)) {
    return `${msg}\n提示：这是插件本机的前置检查（读取 $XDG_STATE_HOME/deveco/product-agreement.json 或 DevEco Studio 缓存）。服务器/容器上可改选「Paste a JWT token (headless / remote)」直接粘贴 JWT，或把本机已同意协议的记录放到运行时 HOME/XDG_STATE_HOME 对应目录后再用浏览器授权。`;
  }
  return msg;
}

export function useMagpieAuth(options: MagpieAuthOptions) {
  const st = reactive({
    platform: "",
    accountId: "",
    methods: [] as MagpieMethod[],
    methodIndex: 0,
    prompts: {} as Record<string, string>,
    key: "",
    configured: false,
    loading: false,
    loaded: false,
    loadError: "",
    error: "",
    busy: false,
    flowId: "",
    flowStarted: false,
    flowUrl: "",
    status: "",
    needsCode: false,
    manualCallback: false,
    codeLabel: "短信验证码",
    codePlaceholder: "输入收到的短信验证码",
    code: "",
    submittingCode: false,
  });

  let token: { done: boolean } = { done: true };
  let popup: Window | null = null;

  const currentMethod = computed<MagpieMethod | null>(() => {
    const list = st.methods;
    return list.find((m) => Number(m.index) === Number(st.methodIndex)) || list[0] || null;
  });
  const isApi = computed(() => String(currentMethod.value?.type || "").toLowerCase() === "api");
  const needsKey = computed(
    () => isApi.value && !currentMethod.value?.keyless && !currentMethod.value?.keyAsked,
  );
  const hasPrompts = computed(() => (currentMethod.value?.prompts || []).length > 0);
  const startText = computed(() => {
    if (!isApi.value) return "打开授权页并继续";
    return needsKey.value ? "鉴权并继续" : "保存凭证并继续";
  });
  const submitCodeText = computed(() => (st.manualCallback ? "提交回调地址" : "提交验证码 / 回调"));

  function closePopup(): void {
    try { if (popup && !popup.closed) popup.close(); } catch { /* 忽略 */ }
    popup = null;
  }

  function resetFlow(): void {
    token.done = true;
    token = { done: true };
    closePopup();
    st.flowId = "";
    st.flowStarted = false;
    st.flowUrl = "";
    st.status = "";
    st.needsCode = false;
    st.manualCallback = false;
    st.code = "";
    st.submittingCode = false;
  }

  function reset(): void {
    resetFlow();
    st.platform = "";
    st.accountId = "";
    st.methods = [];
    st.methodIndex = 0;
    st.prompts = {};
    st.key = "";
    st.configured = false;
    st.loading = false;
    st.loaded = false;
    st.loadError = "";
    st.error = "";
    st.busy = false;
  }

  function stop(): void {
    token.done = true;
    closePopup();
    st.busy = false;
    st.submittingCode = false;
  }

  function initPrompts(): void {
    const values: Record<string, string> = {};
    (currentMethod.value?.prompts || []).forEach((p, i) => {
      const key = p.key || `p${i}`;
      if (String(p.type || "").toLowerCase() === "select") {
        const first = (p.options || [])[0];
        values[key] = String(first?.value ?? first?.label ?? "");
      } else {
        values[key] = "";
      }
    });
    st.prompts = values;
  }

  function applyMethods(methods: MagpieMethod[]): void {
    st.methods = methods;
    st.methodIndex = Number(methods[0]?.index ?? 0);
    initPrompts();
  }

  function setMethod(index: number | string): void {
    resetFlow();
    st.error = "";
    st.methodIndex = Number(index);
    initPrompts();
  }

  /** 添加账号：读取该 Magpie 平台声明的鉴权方式。 */
  async function loadPlatform(platform: string): Promise<void> {
    if (!platform) return;
    if (st.platform === platform && (st.loading || st.loaded)) return;
    reset();
    st.platform = platform;
    st.loading = true;
    try {
      const info = await http.get<{ methods?: MagpieMethod[]; provider?: { auth?: { configured?: boolean } } }>(
        `/api/magpie/platforms/${encodeURIComponent(platform)}`,
      );
      if (st.platform !== platform) return;
      st.configured = !!info.provider?.auth?.configured;
      const methods = Array.isArray(info.methods) ? info.methods : [];
      if (!methods.length) {
        st.loadError = "该插件没有声明鉴权方式，无法添加账号";
        return;
      }
      applyMethods(methods);
      st.loaded = true;
    } catch (e) {
      if (st.platform === platform) st.loadError = (e as Error).message;
    } finally {
      if (st.platform === platform) st.loading = false;
    }
  }

  /** 重新授权：读取已有账号的 provider / 槽位与鉴权方式。 */
  async function loadContext(accountId: string, platform: string): Promise<void> {
    if (!accountId || !platform) return;
    if (st.platform === platform && st.accountId === accountId && (st.loading || st.loaded)) return;
    reset();
    st.platform = platform;
    st.accountId = accountId;
    st.loading = true;
    try {
      const ctx = await http.get<{ accountId?: string; methods?: MagpieMethod[]; configured?: boolean }>(
        `/api/magpie/accounts/${encodeURIComponent(accountId)}/context`,
      );
      if (st.platform !== platform || st.accountId !== accountId) return;
      st.accountId = String(ctx.accountId || "");
      st.configured = !!ctx.configured;
      const methods = Array.isArray(ctx.methods) ? ctx.methods : [];
      if (!methods.length) {
        st.loadError = "该插件没有声明鉴权方式";
        return;
      }
      applyMethods(methods);
      st.loaded = true;
    } catch (e) {
      if (st.platform === platform) st.loadError = (e as Error).message;
    } finally {
      if (st.platform === platform) st.loading = false;
    }
  }

  async function start(): Promise<void> {
    if (st.busy) return;
    const method = currentMethod.value;
    st.error = "";
    if (!st.platform || !method) { st.error = "鉴权方式尚未加载"; return; }

    const isApiMethod = String(method.type || "").toLowerCase() === "api";
    const inputs: Record<string, string> = {};
    (method.prompts || []).forEach((p, i) => {
      const key = p.key || `p${i}`;
      inputs[key] = String(st.prompts[key] ?? "").trim();
    });
    let apiKey = "";
    if (isApiMethod && needsKey.value) {
      apiKey = st.key.trim();
      if (!apiKey) { st.error = "请填写 API Key"; return; }
    }

    resetFlow();
    const current = token;
    st.busy = true;
    st.status = isApiMethod ? "正在校验并登记凭证…" : "正在获取授权地址…";
    try {
      const res = await http.post<Record<string, any>>(
        `/api/magpie/platforms/${encodeURIComponent(st.platform)}/auth`,
        {
          index: Number(method.index ?? st.methodIndex),
          inputs,
          key: apiKey,
          account_id: st.accountId || "",
        },
      );
      if (!res.oauth) {
        st.status = isApiMethod ? "鉴权通过，正在保存…" : "授权完成，正在保存…";
        await options.onCredentials(String(res.credentials?.magpieUid || res.uid || ""), res.credentials || {});
        return;
      }
      const flowId = String(res.flowId || "");
      if (!flowId) throw new Error("插件没有返回 OAuth flow");
      current.done = false;
      st.flowId = flowId;
      st.flowStarted = true;
      st.flowUrl = String(res.url || "");
      st.status = String(res.instructions || "请在打开的授权页完成登录，完成后会自动继续…");
      const isCode = String(res.method || "").toLowerCase() === "code" || !!res.acceptsCode;
      const ports = Array.isArray(res.loopbackPorts) ? res.loopbackPorts : [];
      const manual = !isCode && (!!res.manualCallback || ports.length > 0);
      st.manualCallback = manual;
      st.needsCode = isCode || manual;
      if (isCode) {
        const isLink = /回调|链接|callback|url/i.test(st.status);
        st.codeLabel = isLink ? "授权回调链接 / Code" : "短信验证码";
        st.codePlaceholder = isLink ? "粘贴回调地址或授权码" : "输入收到的短信验证码";
        st.code = "";
      } else if (manual) {
        st.codeLabel = "服务器部署：粘贴浏览器回调地址";
        st.codePlaceholder = `浏览器地址栏里 127.0.0.1:${ports[0] || "端口"}/callback?... 的完整地址`;
        st.code = "";
        st.status = `${st.status}\n若浏览器在另一台电脑打不开 127.0.0.1 页面：复制浏览器地址栏中的完整地址粘贴到下方并提交，由服务器本机重放给插件完成登录。`;
      }
      if (st.flowUrl) window.open(st.flowUrl, "_blank", "noopener");
      const deadline = Date.now() + FLOW_TTL_MS;
      while (Date.now() < deadline) {
        await new Promise((r) => window.setTimeout(r, POLL_INTERVAL_MS));
        if (current.done) return;
        let data: Record<string, any>;
        try {
          data = await http.get<Record<string, any>>(`/api/magpie/flows/${encodeURIComponent(flowId)}`);
        } catch {
          continue;
        }
        if (current.done) return;
        if (data.status === "done") {
          current.done = true;
          st.status = "授权完成，正在保存…";
          await options.onCredentials(String(data.uid || ""), data.credentials || {});
          return;
        }
        if (data.status === "failed") {
          current.done = true;
          st.error = `授权失败：${data.error || "未知错误"}`;
          return;
        }
      }
      current.done = true;
      st.error = "授权超时，请重试";
    } catch (e) {
      current.done = true;
      st.error = friendlyError((e as Error).message);
    } finally {
      if (token === current) st.busy = false;
    }
  }

  async function submitCode(): Promise<void> {
    const flowId = st.flowId;
    const current = token;
    if (!flowId || current.done) { st.error = "请先点击上方按钮获取授权信息"; return; }
    const code = st.code.trim();
    if (!code) { st.error = "请填写验证码或回调链接"; return; }
    st.error = "";
    st.submittingCode = true;
    st.status = "正在提交…";
    try {
      const res = await http.post<Record<string, any>>(
        `/api/magpie/flows/${encodeURIComponent(flowId)}/code`,
        { code },
      );
      if (res.status === "failed") {
        current.done = true;
        st.error = `授权失败：${res.error || "验证码错误或已过期"}`;
      } else if (res.status === "done") {
        current.done = true;
        st.status = "授权完成，正在保存…";
        await options.onCredentials(String(res.credentials?.magpieUid || res.uid || ""), res.credentials || {});
      } else if (res.nextUrl) {
        st.error = "";
        st.flowUrl = String(res.nextUrl);
        st.status = String(res.hint || "还需继续授权，请打开下一步授权页，完成后回填新的完整回调地址。");
        st.code = "";
        window.open(st.flowUrl, "_blank", "noopener");
      } else if (res.error) {
        st.error = String(res.error);
        st.status = "回调地址未完成登录，请核对后重新粘贴。";
      } else {
        st.error = "";
        st.status = String(res.hint || "已提交，等待授权完成…");
      }
    } catch (e) {
      st.error = `提交失败：${(e as Error).message}`;
    } finally {
      st.submittingCode = false;
    }
  }

  /** 把插件市场里已经鉴权好的凭证直接落成账号。 */
  async function importCurrent(groupId: string, name: string): Promise<{ created?: boolean; uid?: string } | null> {
    st.busy = true;
    st.error = "";
    try {
      return await http.post<{ created?: boolean; uid?: string }>(
        `/api/magpie/platforms/${encodeURIComponent(st.platform)}/import-current`,
        { name: String(name || "").trim(), group_id: groupId },
      );
    } catch (e) {
      st.error = `创建账号失败：${(e as Error).message}`;
      return null;
    } finally {
      st.busy = false;
    }
  }

  onScopeDispose(stop);

  return {
    st,
    currentMethod,
    isApi,
    needsKey,
    hasPrompts,
    startText,
    submitCodeText,
    methodLabel,
    secretPrompt,
    loadPlatform,
    loadContext,
    setMethod,
    start,
    submitCode,
    importCurrent,
    reset,
    stop,
  };
}