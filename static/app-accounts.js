/* AI福利自动签到系统 前端逻辑：添加账号 / 重新授权 / ZCode 活动领取。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- 添加账号弹窗 ---------- */
const AddModal = {
  flow: null, timer: null, groups: [], tree: null,
  smsDeviceId: "", smsMsgId: "",
  magpie: null,    // 当前 Magpie 插件平台声明的鉴权方法
  wasm: null,      // 当前 WASM 插件平台的登录方式与进行中的流程
  method: "sms",   // 登录方式：sms=手机验证码（默认）/ cred=粘贴 Cookie·凭证
  async open() {
    document.getElementById("modal-add").hidden = false;
    document.getElementById("add-step1").hidden = false;
    document.getElementById("add-step2").hidden = true;
    document.getElementById("add-name").value = "";
    // 加载分组选项
    const sel = document.getElementById("add-group");
    try {
      const data = await api("/api/tree");
      this.tree = data;
      for (const p of data.platforms || []) {
        if (isCustomPlatform(p.platform)) CUSTOM_LABELS[p.platform] = p.name;
      }
      // 平台根直接取树数据（自定义提供商根天然动态）；树拉取失败才退固定表
      const roots = (data.platforms || []).filter((p) => p.type === "platform");
      let html = roots.map((p) =>
        `<option value="root:${esc(p.platform)}">${esc(p.name)} 根目录</option>`).join("\n");
      const walk = (node, prefix) => {
        if (node.type !== "group") return;
        html += `<option value="${node.id}">${prefix}${esc(node.name)}（${esc(platformLabel(node.platform))}）</option>`;
        for (const c of node.children || []) walk(c, prefix + "　");
      };
      for (const p of data.platforms) for (const c of p.children || []) walk(c, "");
      sel.innerHTML = html;
    } catch (e) {
      sel.innerHTML = PLATFORM_ORDER.map((p) =>
        `<option value="root:${p}">${PLATFORM_LABEL[p]} 根</option>`).join("");
    }
    sel.onchange = () => this.syncOAuthButton();
    this.syncOAuthButton();
  },
  // 备注名跟随所选平台预填前缀（WorkBuddy- / Trae-）：
  // 未填或只留前缀时替换为新前缀；已带旧前缀的自定义后缀保留，纯自定义名不动
  syncNamePrefix(platform) {
    const input = document.getElementById("add-name");
    if (!input) return;
    const cur = input.value.trim();
    const newPrefix = `${platformNamePrefix(platform)}-`;
    if (!cur) { input.value = newPrefix; return; }
    // 长前缀优先匹配：「WorkBuddy-Intl-主号」不能被「WorkBuddy-」先截走
    const hit = [...Object.keys(PLATFORM_LABEL), ...Object.keys(CUSTOM_LABELS)]
      .map(platformNamePrefix)
      .sort((a, b) => b.length - a.length)
      .find((l) => cur.startsWith(`${l}-`));
    if (hit) input.value = newPrefix + cur.slice(hit.length + 1);
  },
  close() {
    document.getElementById("modal-add").hidden = true;
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    AuthFlow.stop();
    this.cancelWasmLogin();
    if (this.popup && !this.popup.closed) this.popup.close();
    this.popup = null;
    this.flow = null;
    this.smsDeviceId = "";
    this.smsMsgId = "";
    this.magpie = null;
    this.wasm = null;
  },
  groupName() {
    const v = document.getElementById("add-group").value;
    const n = document.getElementById("add-name").value.trim();
    return { group: v, name: n };
  },
  // 所选分组与目标平台不符时自动落到该平台根目录
  groupForPlatform(platform) {
    const { group } = this.groupName();
    if (!group || group === `root:${platform}`) return `root:${platform}`;
    // 在树里找该分组的所属平台
    let owner = null;
    const walk = (node, pf) => {
      const cur = node.type === "platform" ? node.platform : pf;
      if (node.id === group) owner = cur;
      (node.children || []).forEach((c) => walk(c, cur));
    };
    (this.tree?.platforms || []).forEach((p) => walk(p, p.platform));
    if (owner === platform) return group;
    toast(`所选分组属于 ${platformLabel(owner)}，已自动改存到 ${platformLabel(platform)} 根目录`);
    return `root:${platform}`;
  },
  // 根据所选分组解析所属平台（root:xxx 或树中分组节点）。
  // ⚠️ 自定义提供商的平台根是 root:custom:<id>（含第二个冒号），必须只截掉
  // "root:" 前缀——用 split(":")[1] 会得到 "custom"，isCustomPlatform 判定失败，
  // 添加弹窗就会既没有授权按钮也没有粘贴框。
  platformOfGroup() {
    const { group } = this.groupName();
    if (String(group).startsWith("root:")) return group.slice("root:".length);
    let owner = null;
    const walk = (node, pf) => {
      const cur = node.type === "platform" ? node.platform : pf;
      if (node.id === group) owner = cur;
      (node.children || []).forEach((c) => walk(c, cur));
    };
    (this.tree?.platforms || []).forEach((p) => walk(p, p.platform));
    return owner;
  },
  // 底部仅保留一个 OAuth 按钮，文案与配色跟随所选分组的平台
  syncOAuthButton() {
    const platform = this.platformOfGroup();
    const btn = document.getElementById("add-oauth-btn");
    const label = document.getElementById("add-oauth-label");
    if (!btn || !label) return;
    if (platform) this.syncNamePrefix(platform);
    const auth = platformMeta(platform)?.auth;
    const brand = platform === "autoclaw-intl" ? "btn-autoclaw" : `btn-${platform}`;
    for (const cls of [...btn.classList]) {
      if (cls.startsWith("btn-") && cls !== "btn-sm") btn.classList.remove(cls);
    }
    if (brand !== "btn-undefined" && platform) btn.classList.add(brand);
    label.textContent = `${platformLabel(platform)} 授权添加`;

    // OAuth 按钮 / 粘贴兜底 / 国际版登录方式 —— 全部由 manifest 驱动
    const oauthCapable = !!(auth && (auth.type === "device-poll"
                                     || auth.type === "url-poll"));
    const manualOnly = MANUAL_PLATFORMS.includes(platform);
    const isCustom = isCustomPlatform(platform);
    const smsFlow = smsFlowOf(platform);
    // 第三方插件平台（Magpie）：鉴权方式由插件声明，走独立面板
    const magpieFlow = !!(auth && auth.type === "magpie");
    // Agent2Providers WASM 插件平台：登录方式同样由插件声明（login_methods）
    const wasmFlow = !!(auth && auth.type === "wasm");
    const magpieBox = document.getElementById("add-magpie");
    if (magpieBox) magpieBox.hidden = !magpieFlow;
    const wasmBox = document.getElementById("add-wasm");
    if (wasmBox) wasmBox.hidden = !wasmFlow;
    if (!wasmFlow) {
      this.stopWasmPoll();
      this.wasm = null;
    }
    // 短信 + 粘贴都能用 → 给「手机验证码 / Cookie·凭证」切换，默认验证码
    const both = hasBothLoginFlows(platform);
    btn.hidden = manualOnly || isCustom || magpieFlow || wasmFlow || !oauthCapable;
    const pasteToggle = document.getElementById("add-paste-toggle");
    if (pasteToggle) {
      // 短信/纯粘贴平台靠「方式切换」或常驻凭证框，不再额外放「填写凭证」按钮；
      // 只有 OAuth + 粘贴兜底平台需要这个切换
      pasteToggle.hidden = !OAUTH_PASTE_FALLBACK.includes(platform);
      pasteToggle.textContent = "或粘贴凭证添加";
    }
    const vendorRow = document.getElementById("add-vendor-row");
    if (vendorRow) vendorRow.hidden = !auth?.vendor;
    const box = document.getElementById("add-manual");
    if (!box) return;
    box.hidden = true;
    const smsBox = document.getElementById("add-sms");
    if (smsBox) {
      smsBox.hidden = !smsFlow;
      this.smsDeviceId = "";
      this.smsMsgId = "";
      const phone = document.getElementById("add-sms-phone");
      const code = document.getElementById("add-sms-code");
      if (phone) phone.value = "";
      if (code) code.value = "";
      // 提示按平台生成：这段文案原先写死「AutoClaw 国内版」，Loomy 选到同一区块
      // 时标签会张冠李戴。
      const smsTip = document.getElementById("add-sms-tip");
      if (smsTip && smsFlow) {
        smsTip.innerHTML = `${esc(platformLabel(platform))}上游没有 OAuth，默认用`
          + "<b>手机号 + 短信验证码</b>登录。";
      }
    }
    const switchEl = document.getElementById("add-method-switch");
    if (switchEl) switchEl.hidden = !both;
    if (both) {
      this.setMethod("sms");
    } else if (smsFlow) {
      // 短信平台（即使没开粘贴兜底）默认且只走验证码
      this.method = "sms";
    } else if (magpieFlow) {
      // 插件鉴权面板：方法列表异步加载，未加载完不显示保存按钮
      this.method = "magpie";
      this.loadMagpieMethods(platform);
    } else if (wasmFlow) {
      // WASM 插件：登录方式由插件声明；下方凭据框常驻作兜底
      this.method = "wasm";
      box.hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      this.loadWasmMethods(platform);
    } else if (manualOnly || isCustom) {
      this.method = "cred";
      box.hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
    } else {
      this.method = "";
    }
  },
  /** 读取 Magpie provider 声明的鉴权方式（API Key / OAuth）并渲染下拉。 */
  async loadMagpieMethods(platform) {
    if (!platform) return;
    this.magpie = { platform, methods: [], accountId: "" };
    const sel = document.getElementById("add-magpie-method");
    const prompts = document.getElementById("add-magpie-prompts");
    const tip = document.getElementById("add-magpie-tip");
    const keyWrap = document.getElementById("add-magpie-key-wrap");
    const linkRow = document.getElementById("add-magpie-link-row");
    const status = document.getElementById("add-magpie-status");
    if (!sel) return;
    sel.innerHTML = `<option value="">加载中…</option>`;
    if (prompts) prompts.innerHTML = "";
    if (keyWrap) keyWrap.hidden = true;
    if (linkRow) linkRow.hidden = true;
    const importBtn = document.getElementById("add-magpie-import-btn");
    if (importBtn) importBtn.hidden = true;
    if (status) status.hidden = true;
    if (tip) {
      tip.innerHTML = platformMeta(platform)?.auth?.hint
        || "该平台由第三方插件提供，鉴权方式由插件声明。";
    }
    try {
      const info = await api(`/api/magpie/platforms/${encodeURIComponent(platform)}`);
      // 用户可能已切到别的分组：丢弃过期响应
      if (!this.magpie || this.magpie.platform !== platform) return;
      const methods = Array.isArray(info.methods) ? info.methods : [];
      this.magpie.methods = methods;
      const importBtn = document.getElementById("add-magpie-import-btn");
      if (importBtn) {
        importBtn.hidden = !(info.provider?.auth?.configured);
      }
      if (!methods.length) {
        sel.innerHTML = `<option value="">该插件没有声明鉴权方式</option>`;
        this.magpieStatus("插件没有 auth.methods，无法添加账号", true);
        return;
      }
      sel.innerHTML = methods.map((m, i) => {
        const label = m.label || (m.type === "api" ? "API Key" : "OAuth 登录");
        return `<option value="${Number(m.index ?? i)}">${esc(label)}</option>`;
      }).join("");
      this.magpieMethodChanged();
    } catch (e) {
      if (!this.magpie || this.magpie.platform !== platform) return;
      sel.innerHTML = `<option value="">无法读取插件鉴权方式</option>`;
      this.magpieStatus(e.message, true);
    }
  },
  magpieStatus(text, failed = false) {
    const box = document.getElementById("add-magpie-status");
    const el = document.getElementById("add-magpie-status-text");
    if (!box || !el) return;
    box.hidden = !text;
    box.className = "oauth-status" + (failed ? " failed" : "");
    el.textContent = text || "";
  },

  /* ---------- WASM 插件平台：按插件 login_methods 渲染登录方式 ---------- */
  async loadWasmMethods(platform) {
    if (!platform) return;
    this.stopWasmPoll();
    this.wasm = { platform, methods: [], index: 0, flow: "" };
    this.resetWasmFlow();
    const box = document.getElementById("add-wasm-methods");
    const tip = document.getElementById("add-wasm-tip");
    if (!box) return;
    box.innerHTML = `<span class="muted">正在读取插件登录方式…</span>`;
    if (tip) {
      tip.innerHTML = platformMeta(platform)?.auth?.hint
        || "该平台由 Agent2Providers WASM 插件提供。";
    }
    try {
      const res = await api(`/api/wasm/platforms/${encodeURIComponent(platform)}`);
      // 用户可能已切到别的分组：丢弃过期响应
      if (!this.wasm || this.wasm.platform !== platform) return;
      this.wasm.methods = Array.isArray(res.provider?.loginMethods)
        ? res.provider.loginMethods : [];
      if (!this.wasm.methods.length) {
        box.innerHTML = `<span class="muted">插件没有声明登录方式，请直接填写凭据。</span>`;
        this.applyWasmMethod();
        return;
      }
      this.selectWasmMethod(0);
    } catch (e) {
      if (!this.wasm || this.wasm.platform !== platform) return;
      box.innerHTML = `<span class="muted">读取插件登录方式失败：${esc(e.message)}</span>`;
      const startBtn = document.getElementById("add-wasm-start");
      if (startBtn) startBtn.hidden = true;
    }
  },
  renderWasmMethodButtons() {
    const box = document.getElementById("add-wasm-methods");
    const methods = this.wasm?.methods || [];
    if (!box) return;
    // 登录方式只是「选哪一个入口」，用 tab 样式；不要再和下方真正的
    // 「开始网页登录」动作按钮共用 btn-primary，两个蓝按钮会互相误导。
    box.innerHTML = methods.map((m, i) => {
      const kindTag = m.kind === "browser" ? "网页登录" : m.kind === "token" ? "凭据"
        : m.kind === "desktop" ? "本机" : m.kind === "sms" ? "短信" : m.kind || "";
      const active = i === (this.wasm.index || 0);
      return `<button type="button" class="wasm-method-tab ${active ? "is-active" : ""}"
        aria-pressed="${active ? "true" : "false"}"
        onclick="AddModal.selectWasmMethod(${i})">${esc(m.button || m.label || kindTag)}</button>`;
    }).join("");
  },
  selectWasmMethod(index) {
    if (!this.wasm) return;
    this.stopWasmPoll();
    this.resetWasmFlow();
    this.wasm.index = Number(index) || 0;
    this.renderWasmMethodButtons();
    this.applyWasmMethod();
  },
  /** 当前方法决定「主入口」：网页登录给按钮，凭据类复用下方文本框。 */
  applyWasmMethod() {
    const m = (this.wasm?.methods || [])[this.wasm?.index || 0] || {};
    const startBtn = document.getElementById("add-wasm-start");
    const tipEl = document.getElementById("add-manual-tip");
    const input = document.getElementById("add-manual-input");
    const browser = m.kind === "browser";
    if (startBtn) {
      startBtn.hidden = !browser;
      // 动作按钮明确表达「开始」，避免和上方登录方式 tab 的文案完全相同。
      const action = m.button || (m.kind === "browser" ? "网页登录" : "登录");
      startBtn.textContent = /^(开始|打开|使用|去)/.test(action)
        ? action : `开始${action}`;
      startBtn.disabled = false;
    }
    if (browser) {
      if (tipEl) {
        tipEl.innerHTML = m.hint
          ? `${esc(m.hint)}<br>也可以直接粘贴插件原生凭据 JSON（网页登录不可用时兜底）。`
          : "或直接粘贴插件原生凭据 JSON（网页登录不可用时兜底）。";
      }
      if (input) {
        input.placeholder = platformMeta(this.wasm.platform)?.paste?.placeholder || "";
      }
    } else if (m.kind === "token") {
      if (tipEl) tipEl.innerHTML = m.hint || `粘贴${esc(m.label || "登录凭据")}。`;
      if (input) input.placeholder = m.placeholder || "";
    } else {
      if (tipEl) {
        tipEl.innerHTML = m.kind === "desktop"
          ? "该登录方式需要读取本机客户端凭据，本系统不支持；请改用凭据粘贴。"
          : "插件声明的该登录方式当前不可用；请改用凭据粘贴。";
      }
    }
  },
  setWasmStatus(text, failed = false) {
    const box = document.getElementById("add-wasm-status");
    const el = document.getElementById("add-wasm-status-text");
    if (!box || !el) return;
    box.hidden = !text;
    box.className = "oauth-status" + (failed ? " failed" : "");
    el.textContent = text || "";
  },
  resetWasmFlow() {
    if (this.wasm) this.wasm.flow = "";
    for (const id of ["add-wasm-flow", "add-wasm-link-row", "add-wasm-callback-row",
                      "add-wasm-status"]) {
      const el = document.getElementById(id);
      if (el) el.hidden = true;
    }
    const input = document.getElementById("add-wasm-callback");
    if (input) input.value = "";
  },
  async startWasmLogin() {
    if (!this.wasm) return;
    const m = (this.wasm.methods || [])[this.wasm.index] || {};
    if (m.kind === "desktop") {
      toast("该登录方式需要读取本机客户端凭据，本系统不支持；请改用凭据粘贴。", "err");
      return;
    }
    this.stopWasmPoll();
    this.resetWasmFlow();
    const flowBox = document.getElementById("add-wasm-flow");
    if (flowBox) flowBox.hidden = false;
    const btn = document.getElementById("add-wasm-start");
    if (btn) btn.disabled = true;
    try {
      const res = await api(
        `/api/wasm/platforms/${encodeURIComponent(this.wasm.platform)}/login/start`,
        { method: "POST", body: { methodIndex: this.wasm.index } });
      this.wasm.flow = res.flow || "";
      const linkRow = document.getElementById("add-wasm-link-row");
      const link = document.getElementById("add-wasm-link");
      if (res.url) {
        if (linkRow) linkRow.hidden = false;
        if (link) link.href = res.url;
        // 官方授权页：新窗口打开；弹窗被拦截时用户仍可点链接
        window.open(res.url, "_blank", "noopener");
      }
      const hint = document.getElementById("add-wasm-flow-hint");
      if (hint) hint.innerHTML = res.instructions || "请在打开的官方页面完成登录…";
      this.setWasmStatus("等待你在官方页面完成登录…");
      // 插件可以把授权页放在顶层 url（zcode）或 interaction.browser.url（托管
      // 流程，如 trae）；后端已把两处归一。是否需要手动粘贴回调由插件声明的
      // callbackInput 决定，与有没有轮询间隔无关。
      const wantsCallback = (res.callbackInput || res.loginUi?.callbackInput) === "url";
      const callbackRow = document.getElementById("add-wasm-callback-row");
      if (callbackRow) callbackRow.hidden = !wantsCallback;
      if (wantsCallback) {
        this.setWasmStatus("完成授权后会自动回到本页；若浏览器停在回调地址，"
          + "请复制地址栏里的完整链接粘贴提交。");
      }
      this.beginWasmPoll(res.pollIntervalMs > 0 ? res.pollIntervalMs : 2000);
    } catch (e) {
      this.setWasmStatus(e.message, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  beginWasmPoll(intervalMs) {
    this.stopWasmPoll();
    if (!this.wasm) return;
    // 轮询是「一次往返可能超过间隔」的异步调用：加在途保护，避免两个 poll
    // 同时打到后端（托管流程的换码是一次性的，重复请求只会报 code_spent）。
    this.wasm.busy = false;
    const tick = async () => {
      if (!this.wasm || !this.wasm.flow || this.wasm.busy) return;
      const platform = this.wasm.platform;
      const flow = this.wasm.flow;
      this.wasm.busy = true;
      try {
        const res = await api(
          `/api/wasm/platforms/${encodeURIComponent(platform)}/login/poll`,
          { method: "POST", body: { flow } });
        if (!this.wasm || this.wasm.flow !== flow) return;
        if (res.state === "pending") {
          if (res.hint) this.setWasmStatus(res.hint);
          return;
        }
        this.stopWasmPoll();
        if (res.state === "done") { await this.finishWasmLogin(res); return; }
        this.setWasmStatus(res.message || "登录失败或被取消，请重新发起", true);
      } catch (e) {
        this.stopWasmPoll();
        this.setWasmStatus(e.message, true);
      } finally {
        if (this.wasm && this.wasm.flow === flow) this.wasm.busy = false;
      }
    };
    this.wasm.timer = setInterval(tick, Math.max(1000, Number(intervalMs) || 2000));
    tick();
  },
  stopWasmPoll() {
    if (this.wasm?.timer) {
      clearInterval(this.wasm.timer);
      this.wasm.timer = null;
    }
  },
  async finishWasmLogin(res) {
    const secret = res.secret;
    if (secret == null || (typeof secret === "object" && !Object.keys(secret).length)) {
      this.setWasmStatus(res.message || "登录完成但插件没有返回可用凭证", true);
      return;
    }
    const platform = this.wasm?.platform;
    if (!platform) return;
    const pub = res.public || {};
    const uid = pub.uid || "";
    const { name } = this.groupName();
    if (!this.flow || this.flow.platform !== platform) {
      this.flow = { platform, name, group: this.groupForPlatform(platform) };
    }
    this.setWasmStatus("登录成功，正在保存账号…");
    const credentials = { wasmSecret: secret, wasmLabel: pub.name || pub.nickname || "" };
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML = "网页登录已完成，正在保存账号…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, uid, credentials);
  },
  async submitWasmCallback() {
    if (!this.wasm?.flow) { toast("请先开始网页登录", "err"); return; }
    const input = document.getElementById("add-wasm-callback");
    const url = (input?.value || "").trim();
    if (!url) { toast("请粘贴回调地址或 Cookie", "err"); return; }
    try {
      const res = await api(
        `/api/wasm/platforms/${encodeURIComponent(this.wasm.platform)}/login/callback`,
        { method: "POST", body: { flow: this.wasm.flow, url } });
      if (res.state === "done") { await this.finishWasmLogin(res); return; }
      this.setWasmStatus(res.message || res.hint || "回调已提交，等待插件确认…");
    } catch (e) {
      this.setWasmStatus(e.message, true);
    }
  },
  async cancelWasmLogin() {
    const flow = this.wasm?.flow;
    this.stopWasmPoll();
    this.resetWasmFlow();
    if (!flow) return;
    const platform = this.wasm.platform;
    try {
      await api(`/api/wasm/platforms/${encodeURIComponent(platform)}/login/cancel`,
        { method: "POST", body: { flow } });
    } catch (e) { /* 取消失败不打扰用户 */ }
  },
  magpieMethodChanged() {
    const sel = document.getElementById("add-magpie-method");
    const prompts = document.getElementById("add-magpie-prompts");
    const keyWrap = document.getElementById("add-magpie-key-wrap");
    const btn = document.getElementById("add-magpie-btn");
    if (!sel || !prompts || !this.magpie) return;
    const index = Number(sel.value);
    const method = this.magpie.methods.find((m) => Number(m.index) === index);
    if (!method) { prompts.innerHTML = ""; if (keyWrap) keyWrap.hidden = true; return; }
    const isApi = String(method.type || "").toLowerCase() === "api";
    prompts.innerHTML = (method.prompts || []).map((p, i) => {
      const key = esc(p.key || `p${i}`);
      const label = esc(p.message || p.label || p.key || "参数");
      const hint = p.placeholder ? ` placeholder="${esc(p.placeholder)}"` : "";
      if (String(p.type || "").toLowerCase() === "select") {
        const opts = (p.options || []).map((o) => {
          const val = esc(o.value ?? o.label ?? "");
          const text = esc(o.label ?? o.value ?? "");
          const suffix = o.hint ? `（${esc(o.hint)}）` : "";
          return `<option value="${val}">${text}${suffix}</option>`;
        }).join("");
        return `<label class="field-label">${label}</label>
          <select class="input" data-magpie-key="${key}">${opts}</select>`;
      }
      const secret = /key|token|secret|password|cookie/i.test(`${p.key || ""} ${p.message || ""}`);
      return `<label class="field-label">${label}</label>
        <input class="input" data-magpie-key="${key}" type="${secret ? "password" : "text"}"
          autocomplete="off"${hint}>`;
    }).join("");
    if (keyWrap) keyWrap.hidden = !isApi;
    if (btn) btn.textContent = isApi ? "鉴权并添加" : "打开授权页并添加";
  },
  /** 用插件声明的鉴权方式添加账号：API 直接入库，OAuth 轮询 flow。 */
  async startMagpieAuth() {
    const platform = this.platformOfGroup();
    const state = this.magpie;
    if (!state || state.platform !== platform) { toast("鉴权方式尚未加载", "err"); return; }
    const sel = document.getElementById("add-magpie-method");
    const index = Number(sel?.value);
    const method = state.methods.find((m) => Number(m.index) === index);
    if (!method) { toast("请选择鉴权方式", "err"); return; }
    const inputs = {};
    document.querySelectorAll("#add-magpie-prompts [data-magpie-key]")
      .forEach((el) => { inputs[el.dataset.magpieKey] = el.value.trim(); });
    const isApi = String(method.type || "").toLowerCase() === "api";
    if (isApi) {
      const key = document.getElementById("add-magpie-key").value.trim();
      if (!key) { toast("请填写 API Key", "err"); return; }
      inputs.key = key;
    }
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    const btn = document.getElementById("add-magpie-btn");
    btn.disabled = true;
    this.magpieStatus(isApi ? "正在校验并登记凭证…" : "正在获取授权地址…");
    try {
      const res = await api(`/api/magpie/platforms/${encodeURIComponent(platform)}/auth`, {
        method: "POST",
        body: { index, inputs, account_id: state.accountId || "" },
      });
      if (!res.oauth) {
        toast("鉴权通过，正在保存账号…", "ok");
        this.magpieStatus("鉴权通过，正在保存账号…");
        await this.saveAccount(platform, res.credentials?.magpieUid || "", res.credentials);
        return;
      }
      const linkRow = document.getElementById("add-magpie-link-row");
      const link = document.getElementById("add-magpie-link");
      if (res.url) {
        if (link) link.href = res.url;
        if (linkRow) linkRow.hidden = false;
        window.open(res.url, "_blank", "noopener");
      }
      this.magpieStatus(res.instructions || "请在打开的授权页完成登录，完成后会自动继续…");
      const deadline = Date.now() + 15 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        let data;
        try {
          data = await api(`/api/magpie/flows/${encodeURIComponent(res.flowId)}`);
        } catch (e) { continue; }
        if (data.status === "done") {
          toast("授权完成，正在保存账号…", "ok");
          this.magpieStatus("授权完成，正在保存账号…");
          await this.saveAccount(platform, data.uid || "", data.credentials);
          return;
        }
        if (data.status === "failed") {
          this.magpieStatus(`授权失败：${data.error || "未知错误"}`, true);
          return;
        }
      }
      this.magpieStatus("授权超时，请重试", true);
    } catch (e) {
      this.magpieStatus(`鉴权失败：${e.message}`, true);
    } finally {
      btn.disabled = false;
    }
  },
  /** 插件市场里已鉴权过：复用现有凭证直接建账号，不用再走一遍浏览器登录。 */
  async importMagpieAccount() {
    const platform = this.platformOfGroup();
    if (!platform) return;
    const importBtn = document.getElementById("add-magpie-import-btn");
    if (importBtn) importBtn.disabled = true;
    this.flow = this.flow || {};
    this.flow.platform = platform;
    const { name } = this.groupName();
    const group = this.groupForPlatform(platform);
    try {
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(platform)}/import-current`,
        { method: "POST", body: { name, group_id: group } });
      toast(res.created ? `账号已创建：${res.uid}` : "已更新该账号的凭证", "ok");
      this.close();
      await Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.magpieStatus(`创建账号失败：${e.message}`, true);
    } finally {
      if (importBtn) importBtn.disabled = false;
    }
  },
  /** 切换登录方式：手机验证码（默认）/ 粘贴 Cookie·凭证（仅双通道平台可切）。 */
  setMethod(method) {
    const platform = this.platformOfGroup();
    if (!hasBothLoginFlows(platform)) return;
    const wantSms = method !== "cred";
    this.method = wantSms ? "sms" : "cred";
    const smsBox = document.getElementById("add-sms");
    const credBox = document.getElementById("add-manual");
    if (smsBox) smsBox.hidden = !wantSms;
    if (credBox) {
      credBox.hidden = wantSms;
      if (!wantSms) {
        document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
        document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
        document.getElementById("add-manual-input").focus();
      }
    }
    const sw = document.getElementById("add-method-switch");
    if (sw) {
      sw.querySelectorAll(".login-method").forEach((el) => {
        el.classList.toggle("is-active", el.dataset.method === (wantSms ? "sms" : "cred"));
      });
    }
  },
  togglePaste() {
    const box = document.getElementById("add-manual");
    if (!box) return;
    box.hidden = !box.hidden;
    const platform = this.platformOfGroup();
    if (!box.hidden) {
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      document.getElementById("add-oauth-btn").hidden = true;
    } else if (!MANUAL_PLATFORMS.includes(platform) && !isCustomPlatform(platform)) {
      document.getElementById("add-oauth-btn").hidden = false;
    }
  },
  async sendSmsCode() {
    const platform = this.platformOfGroup();
    const smsFlow = smsFlowOf(platform);
    if (!smsFlow?.send) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("add-sms-phone").value.trim();
    if (!/^1[3-9]\d{9}$/.test(phone)) { toast("请填写 11 位中国大陆手机号", "err"); return; }
    const btn = document.getElementById("add-sms-send");
    btn.disabled = true;
    try {
      const res = await api(smsFlow.send, {
        method: "POST", body: { phone },
      });
      this.smsDeviceId = res.device_id || "";
      this.smsMsgId = res.msgid || res.msg_id || "";
      toast("验证码已发送", "ok");
      document.getElementById("add-sms-code").focus();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async loginSms() {
    const platform = this.platformOfGroup();
    const smsFlow = smsFlowOf(platform);
    if (!smsFlow?.login) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("add-sms-phone").value.trim();
    const code = document.getElementById("add-sms-code").value.trim();
    if (!phone || !code) { toast("请填写手机号与验证码", "err"); return; }
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    const btn = document.getElementById("add-sms-login");
    btn.disabled = true;
    try {
      // 会话键由平台声明（autoclaw=device_id，loomy=msgid），没有就不带
      const body = { phone, code };
      const sessionVal = this.smsDeviceId || this.smsMsgId || "";
      if (sessionVal) body[smsFlow.session_body || "device_id"] = sessionVal;
      const res = await api(smsFlow.login, {
        method: "POST", body,
      });
      toast("登录成功，正在保存账号…", "ok");
      this.showStep2("登录成功，正在保存账号并执行首次签到…", false);
      document.getElementById("oauth-link").parentElement.hidden = true;
      document.getElementById("add-sms").hidden = true;
      await this.saveAccount(platform, res.uid || "", res.credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async startOAuth() {
    const platform = this.platformOfGroup();
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    if (MANUAL_PLATFORMS.includes(platform)) {
      document.getElementById("add-manual").hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      document.getElementById("add-manual-input").value = "";
      document.getElementById("add-manual-input").focus();
      return;
    }
    // 点击时先同步开窗，避免异步返回后被弹窗拦截。
    // 例外：需要交互滑块验证的平台（autoclaw-intl）——验证没通过前不该出现
    // 授权页窗口，开窗改到验证通过后（AuthFlow.start 内）。
    const needCaptcha = platformMeta(platform)?.auth?.captcha === "slider";
    const popup = needCaptcha ? null : openPlaceholderWindow();
    this.popup = popup;
    // AutoClaw 国际版要过风控验证码，初始化较慢：先把进度展示出来，
    // 避免用户以为按钮没反应
    const slow = !!platformMeta(platform)?.auth?.slowPrepare;
    if (slow) {
      this.showStep2("正在准备风控验证…", false);
      document.getElementById("oauth-link").parentElement.hidden = true;
    }
    const vendor = document.getElementById("add-autoclaw-vendor")?.value || "zai";
    try {
      await AuthFlow.start({
        platform,
        accountId: "",
        vendor,
        popup,
        onStarted: (info) => {
          this.flow.flow_id = info.flowId;
          // 滑块平台的开窗发生在 AuthFlow.start 内：同步回来，关弹窗时一并关掉
          this.popup = AuthFlow.ctx?.popup || this.popup;
          this.showStep2(info.hint, info.manual);
          document.getElementById("oauth-link").href = info.authUrl;
        },
        onGranted: (pf, uid, credentials) => this.saveAccount(pf, uid, credentials),
        onFailed: (msg) => this.failStatus(`添加失败：${msg}`),
        onCaptchaNeeded: () => {
          const el = document.getElementById("oauth-status-text");
          if (el) el.textContent = "请在弹出的滑块中完成验证…";
        },
        onCaptchaDone: () => {
          const el = document.getElementById("oauth-status-text");
          if (el) el.textContent = "验证通过，正在获取授权地址…";
        },
      });
    } catch (e) {
      // 滑块平台的开窗在 AuthFlow.start 内（ctx.popup）；这里关本地占位窗
      if (popup && !popup.closed) popup.close();
      if (!popup && this.popup && !this.popup.closed) this.popup.close();
      if (slow) this.failStatus(`发起登录失败：${e.message}`);
      else toast(e.message, "err");
    }
  },
  // 粘贴凭证添加（自定义提供商 / 小浣熊 / AutoClaw）：把文本解析成凭证对象后走同一保存链路
  async submitManual() {
    const platform = this.flow?.platform || this.platformOfGroup();
    // 用户可能没点「授权添加」就直接填凭证：这里补一份 flow（分组/备注名按当前选择）
    if (!this.flow || this.flow.platform !== platform) {
      const { name } = this.groupName();
      this.flow = { platform, name, group: this.groupForPlatform(platform) };
    }
    const text = document.getElementById("add-manual-input").value.trim();
    if (!text) { toast("请先粘贴凭证", "err"); return; }
    if (isWasmPlatform(platform)) {
      return this.submitWasmManual(platform, text);
    }
    let credentials;
    try {
      credentials = parseManualCreds(platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    }
    if (!credentials || !Object.keys(credentials).length) {
      toast("没有解析到有效凭证", "err");
      return;
    }
    // 平台声明了粘贴测活端点（paste.check）：先探一次上游再入库，
    // 把「凭证拼错 / 缺关键字段 / 已过期」挡在保存之前。
    const verified = await verifyPastedCreds(platform, text, credentials);
    if (!verified) return;
    credentials = verified;
    // 自定义提供商：入库前用 Key 实际请求一次 {base}/models，失败不出库
    if (isCustomPlatform(platform)) {
      const pid = platform.split(":")[1] || "";
      try {
        const check = await api(`/api/providers/${pid}/check-key`,
                                { method: "POST", body: { apiKey: credentials.apiKey } });
        if (!check.ok) { toast(`Key 校验失败：${check.error || "未知错误"}`, "err"); return; }
      } catch (e) { toast(`Key 校验失败：${e.message}`, "err"); return; }
    }
    // 切到 step2 显示保存/首次签到进度
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML =
      "凭证已提交，正在保存账号并执行首次签到…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    document.getElementById("oauth-manual").hidden = true;
    const smsBox = document.getElementById("add-sms");
    if (smsBox) smsBox.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, "", credentials);
  },
  /** WASM 插件平台专用：凭证是插件原生 secret，交插件校验后落成 wasmSecret。 */
  async submitWasmManual(platform, text) {
    const btn = document.getElementById("add-manual-btn");
    if (btn) btn.disabled = true;
    let credentials;
    try {
      credentials = await buildWasmCredentials(platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    } finally {
      if (btn) btn.disabled = false;
    }
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML =
      "凭证已提交，正在保存账号并触发首次同步…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, "", credentials);
  },
  showStep2(hint, showManual) {
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-link").parentElement.hidden = false;
    document.getElementById("oauth-hint").innerHTML = hint;
    const manual = document.getElementById("oauth-manual");
    if (manual) manual.hidden = !showManual;
    const platform = this.flow?.platform || "";
    const tip = document.getElementById("oauth-manual-tip");
    const input = document.getElementById("oauth-manual-input");
    if (tip && input && showManual) {
      const ui = CALLBACK_PASTE_UI[platform];
      if (ui) {
        tip.innerHTML = ui.tip;
        input.placeholder = ui.placeholder;
      }
    }
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    const manualKind = !!callbackPasteMeta(platform);
    document.getElementById("oauth-status-text").textContent = manualKind
      ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
      : "等待你在授权页面完成登录…";
    if (manualKind && input) {
      setTimeout(() => input.focus(), 60);
    }
  },
  copyLink() {
    navigator.clipboard.writeText(document.getElementById("oauth-link").href)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
  // 服务器部署兜底：Trae / 小浣熊 / AutoClaw 国际版都会把浏览器跳到「本机」
// 回调地址，线上部署时服务器收不到。用户把地址栏完整链接粘贴过来，
// 走和回调一样的换 token / 保存流程。
  async submitManualCallback() {
    const url = document.getElementById("oauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    const platform = this.flow?.platform || "trae";
    const invalid = validateCallbackUrl(platform, url);
    if (invalid) { this.failStatus(`添加失败：${invalid}`); return; }
    // 先停轮询，避免手动提交与轮询同时命中 done 导致重复建号
    AuthFlow.stop();
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    const btn = document.getElementById("oauth-manual-btn");
    btn.disabled = true;
    try {
      const endpoint = platformMeta(platform)?.auth?.callbackPaste?.endpoint;
      if (!endpoint) { this.failStatus("该平台不支持回调粘贴"); return; }
      const res = await api(endpoint, {
        method: "POST",
        body: { flow_id: this.flow.flow_id, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在保存账号…", "ok");
        await this.saveAccount(platform, res.uid || res.screen_name || res.user_id || "",
                               res.credentials);
      } else if (res.status === "pending") {
        // CodeArts 的 secret 链接要走门户 ticket 通道，结果稍后才回：
        // 续上原流程的轮询，done 时会走 onGranted 保存账号。
        toast("已收到链接，等待门户返回结果…", "ok");
        document.getElementById("oauth-status-text").textContent =
          "已收到链接，等待门户返回结果…";
        AuthFlow.resume(this.flow?.flow_id);
      } else {
        this.failStatus(`添加失败：${res.error || "未知错误"}`);
      }
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async pasteCallbackFromClipboard() {
    const input = document.getElementById("oauth-manual-input");
    try {
      const text = await navigator.clipboard.readText();
      if (!text || !text.trim()) { toast("剪贴板是空的", "err"); input.focus(); return; }
      input.value = text.trim();
      await this.submitManualCallback();
    } catch (e) {
      toast("浏览器不允许读取剪贴板，请手动粘贴链接", "err");
      input.focus();
    }
  },
  failStatus(msg) {
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status failed";
    document.getElementById("oauth-status-text").textContent = msg;
  },
  async saveAccount(platform, uid, credentials) {
    // 用发起授权时校正过的分组（flow.group），避免用户中途改下拉导致跨平台
    const group = this.flow?.group || `root:${platform}`;
    // 只填了平台前缀（或留空）→ 用「短前缀 + UID」自动补全；无 UID（手填凭证）用展示名
    const shortPrefix = `${platformNamePrefix(platform)}-`;
    const longPrefix = `${PLATFORM_LABEL[platform] || platform}-`;
    const typed = (this.flow?.name || "").trim();
    const isPlaceholder = !typed || typed === shortPrefix || typed === longPrefix;
    const name = isPlaceholder
      ? (uid ? shortPrefix + uid : platformLabel(platform))
      : typed;
    try {
      const res = await api("/api/accounts", {
        method: "POST",
        body: { platform, name, uid, group_id: group, credentials },
      });
      if (isCustomPlatform(platform)) {
        // 自定义提供商无签到概念：后端仅后台刷新额度，直接收尾
        toast("账号添加成功", "ok");
        document.getElementById("oauth-status-text").textContent = "账号已保存";
        setTimeout(() => { this.close(); Tree.load(); }, 600);
        return;
      }
      if (platformMeta(platform)?.hasCheckin === false) {
        // 三方插件/网关没有统一签到协议：别让用户空等「首次签到」
        toast("账号添加成功", "ok");
        document.getElementById("oauth-status-text").textContent = "账号已保存";
        setTimeout(() => { this.close(); Tree.load(); }, 600);
        return;
      }
      toast("账号添加成功，正在执行首次签到…", "ok");
      // 后端已自动触发首次签到；弹窗保持在「签到中」状态直到出结果
      this.pollFirstCheckin(res.id, platform, uid);
    } catch (e) {
      if (e.message.includes("已存在")) {
        // 「重新添加」撞上已有账号：不直接失败——用这次登录的凭证恢复它，
        // 保留添加时的名称/分组/备注/启用状态（Loomy 登录失效后最常见的路径）。
        await this.recoverExisting(platform, uid, credentials, e.message);
        return;
      }
      this.failStatus(`保存失败：${e.message}`);
    }
  },
  /** 添加时提示「已存在相同账号」：改为恢复该账号（不新建、不改名、不移组）。 */
  async recoverExisting(platform, uid, credentials, fallbackMsg) {
    let existed = findTreeAccount(platform, uid);
    if (!existed) {
      try {
        const data = await api("/api/tree");
        existed = findTreeAccount(platform, uid, data);
      } catch (e) { /* 拉树失败就用后端原文提示 */ }
    }
    if (!existed) { toast(fallbackMsg, "err"); this.close(); return; }
    const who = smsFlowOf(platform) ? "该手机号" : "这次登录的账号";
    const ok = confirm(
      `${who}对应已有账号「${existed.name}」，它可能已经登录失效。\n\n`
      + "是否用这次登录的结果直接恢复它？\n"
      + "恢复后名称、分组、备注与启用状态都保持添加时的样子，不会新建账号。");
    if (!ok) { this.close(); return; }
    this.close();
    await ReauthModal.open(existed.id);
    await ReauthModal.apply(platform, uid, credentials);
  },
  async pollFirstCheckin(accountId, platform, uid) {
    const word = "首次签到";
    const statusEl = document.getElementById("oauth-status");
    const statusText = document.getElementById("oauth-status-text");
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 4000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) {
          if (statusText) statusText.textContent = `${word}执行中…（限流会自动重试）`;
          continue;
        }
        if (statusText && res.last_status) {
          statusEl.className = "oauth-status " + (res.ok ? "done" : "failed");
          statusText.textContent = `${word}：${res.last_status}`;
        }
        toast(res.ok ? "账号添加成功，" + word + "完成"
                     : "账号已添加，" + word + "未成功（可稍后手动执行）",
              res.ok ? "ok" : "");
        this.close();
        Tree.load();
        return;
      } catch (e) { break; }
    }
    this.close();
    Tree.load();
  },
};

/* ---------- 重新授权弹窗（编辑账号时凭证失效） ---------- */
const ReauthModal = {
  account: null,
  smsSession: "",
  magpie: null,    // 当前 Magpie 账号的 provider/槽位/鉴权方法
  method: "sms",   // 登录方式：sms=手机验证码（默认）/ cred=粘贴 Cookie·session
  async open(accountId) {
    const a = await this.findAccount(accountId);
    if (!a) { toast("账号不存在", "err"); return; }
    this.account = a;

    // 标题与说明跟随平台
    document.getElementById("reauth-title").textContent = "重新授权";
    document.getElementById("reauth-account").innerHTML =
      `${platformIcon(a.platform)}
       <span class="reauth-account-name">${esc(a.name)}</span>
       ${a.uid ? `<span class="muted">${esc(a.uid)}</span>` : ""}`;
    const tip = document.getElementById("reauth-tip");
    const manualPlatform = MANUAL_PLATFORMS.includes(a.platform) || isCustomPlatform(a.platform);
    const meta = platformMeta(a.platform);
    // 第三方插件平台：鉴权方式由插件声明，复用市场运行时
    const magpieFlow = !!(meta?.auth && meta.auth.type === "magpie");
    const magpieBox = document.getElementById("reauth-magpie");
    if (magpieBox) magpieBox.hidden = !magpieFlow;
    const smsFlow = smsFlowOf(a.platform);
    // 验证码平台按钮/入口都叫「重新登录」，弹窗标题跟随，避免「授权」听起来像 OAuth
    if (smsFlow) document.getElementById("reauth-title").textContent = "重新登录";
    const genericReauth = `将打开 ${esc(platformLabel(a.platform))} 授权页重新登录，完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。`;
    tip.innerHTML = smsFlow
      ? `用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号（与「添加账号」同一条通道）；`
        + "登录后<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。"
      : (manualPlatform
        ? (isCustomPlatform(a.platform)
          ? "请粘贴新的 API Key 覆盖该账号（保存时会先校验连通性），<b>不会新建账号</b>，原分组、备注名与启用状态均保留。"
          : "该平台没有 OAuth：请粘贴新的凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。")
        : (meta?.auth?.reauthHint || genericReauth));
    tip.hidden = false;
    document.getElementById("reauth-link-row").hidden = true;
    document.getElementById("reauth-manual").hidden = true;
    // 验证码登录区块：与添加账号同一条通道（Loomy / AutoClaw 国内版）
    const smsBox = document.getElementById("reauth-sms");
    if (smsBox) {
      smsBox.hidden = !smsFlow;
      this.smsSession = "";
      const phoneEl = document.getElementById("reauth-sms-phone");
      const codeEl = document.getElementById("reauth-sms-code");
      // 账号名里带手机号（Loomy 默认命名 `Loomy-手机号`）时预填，省得手抄错
      if (phoneEl) phoneEl.value = phoneFromAccountName(a.name);
      if (codeEl) codeEl.value = "";
      // 账号名里没有完整手机号时，至少把上次登录的尾号告诉用户
      const hintEl = document.getElementById("reauth-sms-hint");
      if (hintEl) {
        const tail = String(a.phone_tail || "").trim();
        hintEl.textContent = tail
          ? `该账号上次登录手机号：${tail}；换号登录会把凭证覆盖成新的手机号。`
          : "用添加该账号时的手机号接收验证码；换号登录会覆盖成新的手机号。";
      }
    }
    // 登录方式：短信平台默认验证码，可切到「粘贴 Cookie / session」；
    // 纯粘贴平台只给凭证框。两者都保留，不再让人以为只能填 cookie。
    const both = hasBothLoginFlows(a.platform);
    const pasteOnly = manualPlatform && !smsFlow;
    const credBox = document.getElementById("reauth-cred");
    if (credBox) {
      credBox.hidden = !pasteOnly;
      document.getElementById("reauth-btn").hidden = manualPlatform || magpieFlow;
      const credInput = document.getElementById("reauth-cred-input");
      if (manualPlatform) {
        credInput.value = "";
        credInput.placeholder = manualPlaceholder(a.platform);
        document.getElementById("reauth-cred-tip").innerHTML = manualTip(a.platform);
      }
    }
    const switchEl = document.getElementById("reauth-method-switch");
    if (switchEl) switchEl.hidden = !both || magpieFlow;
    this.method = both ? "sms" : "";
    if (both) this.setMethod("sms");
    if (magpieFlow) {
      this.method = "magpie";
      this.loadMagpieContext(a.id, a.platform);
    }
    const vendorSel = document.getElementById("reauth-autoclaw-vendor");
    if (vendorSel) vendorSel.hidden = !platformMeta(a.platform)?.auth?.vendor;
    const status = document.getElementById("reauth-status");
    status.hidden = true;
    status.className = "oauth-status";

    document.getElementById("modal-reauth").hidden = false;
  },
  close() {
    AuthFlow.stop();
    if (this.popup && !this.popup.closed) this.popup.close();
    this.popup = null;
    this.smsSession = "";
    document.getElementById("modal-reauth").hidden = true;
    this.account = null;
    this.magpie = null;
  },
  /** 切换登录方式：手机验证码（默认）/ 粘贴 Cookie·session（仅双通道平台可切）。 */
  setMethod(method) {
    const a = this.account;
    if (!a) return;
    if (!hasBothLoginFlows(a.platform)) return;
    const wantSms = method !== "cred";
    this.method = wantSms ? "sms" : "cred";
    const smsBox = document.getElementById("reauth-sms");
    const credBox = document.getElementById("reauth-cred");
    if (smsBox) smsBox.hidden = !wantSms;
    if (credBox) {
      credBox.hidden = wantSms;
      if (!wantSms) {
        document.getElementById("reauth-cred-tip").innerHTML = manualTip(a.platform);
        const input = document.getElementById("reauth-cred-input");
        input.placeholder = manualPlaceholder(a.platform);
        input.focus();
      }
    }
    const sw = document.getElementById("reauth-method-switch");
    if (sw) {
      sw.querySelectorAll(".login-method").forEach((el) => {
        el.classList.toggle("is-active", el.dataset.method === (wantSms ? "sms" : "cred"));
      });
    }
    const tip = document.getElementById("reauth-tip");
    if (tip) {
      tip.innerHTML = wantSms
        ? "用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号；登录后"
          + "<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。"
          + "也可切到「Cookie / 凭证」粘贴新的 session。"
        : "请粘贴新的 <b>Cookie / session 凭证</b>覆盖该账号（保存时先校验可用性），"
          + "<b>不会新建账号</b>，原名称、分组与启用状态均保留。";
    }
  },
  /** 读取该 Magpie 账号的 provider/账号槽位与鉴权方式。 */
  async loadMagpieContext(accountId, platform) {
    this.magpie = { platform, accountId: "", methods: [] };
    const sel = document.getElementById("reauth-magpie-method");
    const prompts = document.getElementById("reauth-magpie-prompts");
    const keyWrap = document.getElementById("reauth-magpie-key-wrap");
    const linkRow = document.getElementById("reauth-magpie-link-row");
    const status = document.getElementById("reauth-status");
    if (!sel) return;
    sel.innerHTML = `<option value="">加载中…</option>`;
    if (prompts) prompts.innerHTML = "";
    if (keyWrap) keyWrap.hidden = true;
    if (linkRow) linkRow.hidden = true;
    if (status) status.hidden = true;
    try {
      const ctx = await api(`/api/magpie/accounts/${encodeURIComponent(accountId)}/context`);
      if (!this.magpie || this.magpie.platform !== platform) return;
      this.magpie.accountId = String(ctx.accountId || "");
      const methods = Array.isArray(ctx.methods) ? ctx.methods : [];
      this.magpie.methods = methods;
      if (!methods.length) {
        sel.innerHTML = `<option value="">该插件没有声明鉴权方式</option>`;
        return;
      }
      sel.innerHTML = methods.map((m, i) => {
        const label = m.label || (m.type === "api" ? "API Key" : "OAuth 登录");
        return `<option value="${Number(m.index ?? i)}">${esc(label)}</option>`;
      }).join("");
      this.magpieMethodChanged();
    } catch (e) {
      if (!this.magpie || this.magpie.platform !== platform) return;
      sel.innerHTML = `<option value="">无法读取插件鉴权方式</option>`;
      this.fail(`读取插件鉴权方式失败：${e.message}`);
    }
  },
  magpieMethodChanged() {
    const sel = document.getElementById("reauth-magpie-method");
    const prompts = document.getElementById("reauth-magpie-prompts");
    const keyWrap = document.getElementById("reauth-magpie-key-wrap");
    const btn = document.getElementById("reauth-magpie-btn");
    if (!sel || !prompts || !this.magpie) return;
    const index = Number(sel.value);
    const method = this.magpie.methods.find((m) => Number(m.index) === index);
    if (!method) { prompts.innerHTML = ""; if (keyWrap) keyWrap.hidden = true; return; }
    const isApi = String(method.type || "").toLowerCase() === "api";
    prompts.innerHTML = (method.prompts || []).map((p, i) => {
      const key = esc(p.key || `p${i}`);
      const label = esc(p.message || p.label || p.key || "参数");
      const hint = p.placeholder ? ` placeholder="${esc(p.placeholder)}"` : "";
      if (String(p.type || "").toLowerCase() === "select") {
        const opts = (p.options || []).map((o) => {
          const val = esc(o.value ?? o.label ?? "");
          const text = esc(o.label ?? o.value ?? "");
          const suffix = o.hint ? `（${esc(o.hint)}）` : "";
          return `<option value="${val}">${text}${suffix}</option>`;
        }).join("");
        return `<label class="field-label">${label}</label>
          <select class="input" data-magpie-key="${key}">${opts}</select>`;
      }
      const secret = /key|token|secret|password|cookie/i.test(`${p.key || ""} ${p.message || ""}`);
      return `<label class="field-label">${label}</label>
        <input class="input" data-magpie-key="${key}" type="${secret ? "password" : "text"}"
          autocomplete="off"${hint}>`;
    }).join("");
    if (keyWrap) keyWrap.hidden = !isApi;
    if (btn) btn.textContent = isApi ? "鉴权并恢复该账号" : "打开授权页并恢复";
  },
  /** 用插件声明的方式重新鉴权：覆盖当前账号，不新建。 */
  async startMagpie() {
    const a = this.account;
    const state = this.magpie;
    if (!a || !state || state.platform !== a.platform) {
      toast("鉴权方式尚未加载", "err"); return;
    }
    const sel = document.getElementById("reauth-magpie-method");
    const index = Number(sel?.value);
    const method = state.methods.find((m) => Number(m.index) === index);
    if (!method) { toast("请选择鉴权方式", "err"); return; }
    const inputs = {};
    document.querySelectorAll("#reauth-magpie-prompts [data-magpie-key]")
      .forEach((el) => { inputs[el.dataset.magpieKey] = el.value.trim(); });
    const isApi = String(method.type || "").toLowerCase() === "api";
    if (isApi) {
      const key = document.getElementById("reauth-magpie-key").value.trim();
      if (!key) { toast("请填写 API Key", "err"); return; }
      inputs.key = key;
    }
    const btn = document.getElementById("reauth-magpie-btn");
    btn.disabled = true;
    const statusEl = document.getElementById("reauth-status");
    const statusText = document.getElementById("reauth-status-text");
    statusEl.hidden = false;
    statusEl.className = "oauth-status";
    statusText.textContent = isApi ? "正在校验并登记凭证…" : "正在获取授权地址…";
    try {
      const res = await api(`/api/magpie/platforms/${encodeURIComponent(a.platform)}/auth`, {
        method: "POST",
        body: { index, inputs, account_id: state.accountId || "" },
      });
      if (!res.oauth) {
        toast("鉴权通过，正在覆盖该账号…", "ok");
        await this.apply(a.platform, res.credentials?.magpieUid || "", res.credentials);
        return;
      }
      const linkRow = document.getElementById("reauth-magpie-link-row");
      const link = document.getElementById("reauth-magpie-link");
      if (res.url) {
        if (link) link.href = res.url;
        if (linkRow) linkRow.hidden = false;
        window.open(res.url, "_blank", "noopener");
      }
      statusText.textContent = res.instructions || "请在打开的授权页完成登录，完成后会自动继续…";
      const deadline = Date.now() + 15 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        let data;
        try {
          data = await api(`/api/magpie/flows/${encodeURIComponent(res.flowId)}`);
        } catch (e) { continue; }
        if (data.status === "done") {
          toast("授权完成，正在覆盖该账号…", "ok");
          await this.apply(a.platform, data.uid || "", data.credentials);
          return;
        }
        if (data.status === "failed") {
          this.fail(`重新授权失败：${data.error || "未知错误"}`);
          return;
        }
      }
      this.fail("授权超时，请重试");
    } catch (e) {
      this.fail(`重新授权失败：${e.message}`);
    } finally {
      btn.disabled = false;
    }
  },
  async findAccount(accountId) {
    try {
      const data = await api("/api/tree");
      let found = null;
      const walk = (n) => { if (n.id === accountId) found = n; (n.children || []).forEach(walk); };
      (data.platforms || []).forEach(walk);
      return found;
    } catch (e) { return null; }
  },
  async start() {
    const a = this.account;
    if (!a) return;
    if (smsFlowOf(a.platform)) {
      // 验证码平台没有 OAuth：主按钮已隐藏，这里再兜一层（防旧页面/重复点击）
      document.getElementById("reauth-sms-phone")?.focus();
      toast("该平台用手机号 + 短信验证码登录，请在下方填写", "warn");
      return;
    }
    if (MANUAL_PLATFORMS.includes(a.platform)) {
      // 验证码平台优先聚焦手机号（「添加账号」也是这么引导的）
      const sms = smsFlowOf(a.platform);
      (sms ? document.getElementById("reauth-sms-phone")
        : document.getElementById("reauth-cred-input"))?.focus();
      return;
    }
    const slow = !!platformMeta(a.platform)?.auth?.slowPrepare;
    // 滑块平台（autoclaw-intl）验证没通过前不开任何窗口：开窗由 AuthFlow.start
    // 在拿到授权地址后做（ctx.popup 预置 null）
    const needCaptcha = platformMeta(a.platform)?.auth?.captcha === "slider";
    const popup = needCaptcha ? null : openPlaceholderWindow();
    this.popup = popup;
    if (slow) {
      const status = document.getElementById("reauth-status");
      status.hidden = false;
      status.className = "oauth-status";
      document.getElementById("reauth-status-text").textContent =
        "正在准备风控验证…";
      document.getElementById("reauth-link-row").hidden = true;
    }
    const btn = document.getElementById("reauth-btn");
    btn.disabled = true;
    try {
      await AuthFlow.start({
        platform: a.platform,
        accountId: a.id,
        vendor: document.getElementById("reauth-autoclaw-vendor")?.value || "zai",
        popup,
        onStarted: (info) => {
          this.flowId = info.flowId;
          // 滑块平台的开窗发生在 AuthFlow.start 内：同步回来，关弹窗时一并关掉
          this.popup = AuthFlow.ctx?.popup || this.popup;
          const row = document.getElementById("reauth-link-row");
          row.hidden = false;
          document.getElementById("reauth-link").href = info.authUrl;
          const manual = document.getElementById("reauth-manual");
          manual.hidden = !info.manual;
          if (info.manual) {
            const tip = document.getElementById("reauth-manual").querySelector(".oauth-manual-tip");
            const input = document.getElementById("reauth-manual-input");
            const ui = CALLBACK_PASTE_UI[a.platform];
            if (ui) {
              if (tip) tip.innerHTML = ui.tip;
              if (input) input.placeholder = ui.placeholder;
            }
          }
          const status = document.getElementById("reauth-status");
          status.hidden = false;
          status.className = "oauth-status";
          const manualKind = !!callbackPasteMeta(a.platform);
          document.getElementById("reauth-status-text").textContent =
            manualKind
              ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
              : "等待你在授权页面完成登录…";
          if (manualKind) {
            setTimeout(() => document.getElementById("reauth-manual-input")?.focus(), 60);
          }
        },
        onGranted: (pf, uid, credentials) => this.apply(pf, uid, credentials),
        onFailed: (msg) => this.fail(`重新授权失败：${msg}`),
        onCaptchaNeeded: () => {
          const el = document.getElementById("reauth-status-text");
          if (el) el.textContent = "请在弹出的滑块中完成验证…";
        },
        onCaptchaDone: () => {
          const el = document.getElementById("reauth-status-text");
          if (el) el.textContent = "验证通过，正在获取授权地址…";
        },
      });
    } catch (e) {
      if (popup && !popup.closed) popup.close();
      if (!popup && this.popup && !this.popup.closed) this.popup.close();
      btn.disabled = false;
      this.fail(e.message);
    }
  },
  async sendSmsCode() {
    const a = this.account;
    const smsFlow = a && smsFlowOf(a.platform);
    if (!smsFlow?.send) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("reauth-sms-phone").value.trim();
    if (!/^1[3-9]\d{9}$/.test(phone)) { toast("请填写 11 位中国大陆手机号", "err"); return; }
    const btn = document.getElementById("reauth-sms-send");
    btn.disabled = true;
    try {
      const res = await api(smsFlow.send, { method: "POST", body: { phone } });
      this.smsSession = res.device_id || res.msgid || res.msg_id || "";
      toast("验证码已发送", "ok");
      document.getElementById("reauth-sms-code").focus();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  /** 手机号 + 验证码登录，然后用新凭证覆盖已有账号（不新建）。 */
  async loginSms() {
    const a = this.account;
    const smsFlow = a && smsFlowOf(a.platform);
    if (!smsFlow?.login) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("reauth-sms-phone").value.trim();
    const code = document.getElementById("reauth-sms-code").value.trim();
    if (!phone || !code) { toast("请填写手机号与验证码", "err"); return; }
    const oldUid = String(a.uid || "").trim();
    const btn = document.getElementById("reauth-sms-login");
    btn.disabled = true;
    try {
      // 会话键由平台声明（autoclaw=device_id，loomy=msgid），没有就不带
      const body = { phone, code };
      if (this.smsSession) body[smsFlow.session_body || "device_id"] = this.smsSession;
      const res = await api(smsFlow.login, { method: "POST", body });
      const newUid = String(res.uid || "").trim();
      // 登录到的是另一个号：覆盖会把原账号的凭证换掉，先让用户确认
      if (newUid && oldUid && newUid !== oldUid) {
        const ok = confirm(
          `这次登录的手机号对应另一个账号（uid ${newUid}），与当前账号（uid ${oldUid}）不一致。\n`
          + "覆盖后该账号原有凭证会被替换；如果这是两个不同的号，请到「添加账号」新建。\n\n确定继续覆盖？");
        if (!ok) return;
      }
      toast("登录成功，正在更新授权…", "ok");
      await this.apply(a.platform, newUid, res.credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async submitCred() {
    const a = this.account;
    if (!a) return;
    const text = document.getElementById("reauth-cred-input").value.trim();
    if (!text) { toast("请先粘贴凭证", "err"); return; }
    if (isWasmPlatform(a.platform)) {
      return this.submitWasmCred(a.platform, text);
    }
    let credentials;
    try {
      credentials = parseManualCreds(a.platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    }
    const btn = document.getElementById("reauth-cred-btn");
    if (btn) btn.disabled = true;
    try {
      // 与「添加账号」同一条校验：声明了 paste.check 的平台先测活再覆盖凭证
      const verified = await verifyPastedCreds(a.platform, text, credentials);
      if (!verified) return;
      await this.apply(a.platform, "", verified);
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  /** WASM 插件平台：用新的插件原生 secret 覆盖该账号（不新建）。 */
  async submitWasmCred(platform, text) {
    const btn = document.getElementById("reauth-cred-btn");
    if (btn) btn.disabled = true;
    try {
      const credentials = await buildWasmCredentials(platform, text);
      await this.apply(platform, "", credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  async pasteCallbackFromClipboard() {
    const input = document.getElementById("reauth-manual-input");
    try {
      const text = await navigator.clipboard.readText();
      if (!text || !text.trim()) { toast("剪贴板是空的", "err"); input.focus(); return; }
      input.value = text.trim();
      await this.submitManualCallback();
    } catch (e) {
      toast("浏览器不允许读取剪贴板，请手动粘贴链接", "err");
      input.focus();
    }
  },
  async submitManualCallback() {
    const url = document.getElementById("reauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    const platform = this.account?.platform || "trae";
    const invalid = validateCallbackUrl(platform, url);
    if (invalid) { this.fail(`重新授权失败：${invalid}`); return; }
    AuthFlow.stop();
    const btn = document.getElementById("reauth-manual-btn");
    btn.disabled = true;
    try {
      // 端点一律取平台 manifest（auth.callbackPaste.endpoint）：
      // 之前这里按平台硬编码、非 raccoon/autoclaw-intl 一律落到 Trae 的解析器，
      // CodeArts 的回调就被当成 Trae 的（报「没有 token 参数」）。
      const endpoint = callbackPasteMeta(platform)?.endpoint;
      if (!endpoint) { this.fail("该平台不支持回调粘贴"); return; }
      const res = await api(endpoint, {
        method: "POST", body: { flow_id: this.flowId, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在更新授权…", "ok");
        await this.apply(platform, res.uid || res.screen_name || res.user_id || "",
                         res.credentials);
      } else if (res.status === "pending") {
        toast("已收到链接，等待门户返回结果…", "ok");
        document.getElementById("reauth-status-text").textContent =
          "已收到链接，等待门户返回结果…";
        AuthFlow.resume(this.flowId);
      } else {
        this.fail(`重新授权失败：${res.error || "未知错误"}`);
      }
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  copyLink() {
    navigator.clipboard.writeText(document.getElementById("reauth-link").href)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
  // 授权拿到凭证：覆盖已有账号，随后实际校验一次是否真的可用
  async apply(platform, uid, credentials) {
    const a = this.account;
    if (!a) { toast("账号不存在，无法恢复", "err"); return; }
    const statusEl = document.getElementById("reauth-status");
    const statusText = document.getElementById("reauth-status-text");
    statusEl.hidden = false;
    statusEl.className = "oauth-status";
    statusText.innerHTML = `<span class="spinner spinner-sm"></span> 正在更新授权信息…`;
    try {
      await api(`/api/accounts/${a.id}/reauth`, {
        method: "POST", body: { uid, credentials },
      });
    } catch (e) {
      this.fail(`保存授权失败：${e.message}`);
      return;
    }

    statusText.innerHTML = `<span class="spinner spinner-sm"></span> 正在校验新授权是否可用…`;
    try {
      const chk = await api(`/api/accounts/${a.id}/reauth-check`, { method: "POST" });
      if (chk.expired) {
        this.fail(chk.error || "新授权校验未通过，仍提示登录失效，请重新授权");
        return;
      }
    } catch (e) {
      // 校验请求本身失败（网络/限流）不否定授权已保存，提示后正常关闭
      toast("授权已更新，但可用性校验未完成，可稍后手动刷新额度", "err");
    }

    statusEl.className = "oauth-status done";
    statusText.textContent = "已恢复该账号：名称、分组、备注与启用状态均保持原样";
    document.getElementById("reauth-btn").disabled = false;
    toast("重新授权成功", "ok");
    this.close();
    Tree.load();
    Quota.load();
    // 新授权的账号可能带来新的可用模型（尤其 Trae 动态拉取），强制刷新模型列表
    if (window.ProxyLogs) ProxyLogs.reloadModels();
  },
  fail(msg) {
    const statusEl = document.getElementById("reauth-status");
    statusEl.hidden = false;
    statusEl.className = "oauth-status failed";
    document.getElementById("reauth-status-text").textContent = msg;
    document.getElementById("reauth-btn").disabled = false;
  },
};


/* ---------- ZCode 活动套餐领取（浏览器过码）----------
   ZCode 的福利以活动套餐形式投放在上游 billing/preview；领取必须携带阿里云
   无痕验证参数，而该参数只能在真实浏览器里跑阿里云官方 SDK 产出。故本弹窗：
     1. 拉取可领套餐（免验证码）；
     2. 加载阿里云 SDK 并自动尝试无痕验证（过不了则显示按钮让用户点击）；
     3. 拿到 verify_param 后提交领取，并顺带把它存进服务端缓存，供 Plan 通道
        反代请求复用（见后端 /api/zcode/captcha）。 */
const ZCODE_CAPTCHA_SDK = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
const ZcodeClaim = {
  accountId: null, plans: [], cfg: null, region: "",
  open(accountId) {
    this.accountId = accountId;
    this.plans = [];
    document.getElementById("modal-zcode-claim").hidden = false;
    document.getElementById("zcode-claim-plans").innerHTML = "";
    document.getElementById("zcode-claim-status").hidden = true;
    document.getElementById("zcode-captcha-btn").hidden = true;
    document.getElementById("zcode-captcha-holder").innerHTML = "";
    this.hint("正在拉取可领套餐…");
    this.load();
  },
  close() {
    document.getElementById("modal-zcode-claim").hidden = true;
  },
  hint(text, cls) {
    const el = document.getElementById("zcode-claim-hint");
    el.textContent = text;
    el.className = "oauth-hint" + (cls ? ` ${cls}` : "");
  },
  status(text) {
    const box = document.getElementById("zcode-claim-status");
    if (!text) { box.hidden = true; return; }
    box.hidden = false;
    box.className = "oauth-status";
    document.getElementById("zcode-claim-status-text").textContent = text;
  },
  async load() {
    try {
      const res = await api(`/api/zcode/claim/preview?account_id=${encodeURIComponent(this.accountId)}`);
      this.plans = res.plans || [];
      this.cfg = res.captcha || {};
      this.autoCaptcha = !!res.auto_captcha;
      // claim 门禁三态（上游 0.1.61）：false = 上游无校验，前端跳过过码直领；
      // true/null 维持过码流程（true 时上游只会回「仅官方 App 可领」）
      this.noGuard = res.claim_guard === false;
      this.region = this.cfg.region || "";
      this.renderPlans();
    } catch (e) {
      this.hint(`拉取可领套餐失败：${e.message}`, "failed");
    }
  },
  renderPlans() {
    const box = document.getElementById("zcode-claim-plans");
    if (!this.plans.length) {
      this.hint("当前没有可领取的活动套餐。ZCode 活动不定时投放，点「全部签到」也会自动发现并领取。");
      box.innerHTML = "";
      return;
    }
    this.hint(this.autoCaptcha
      ? `发现 ${this.plans.length} 个可领套餐。服务端已启用自动过码，可直接点「立即领取」；也可逐条手动领取。`
      : `发现 ${this.plans.length} 个可领套餐，点击领取（需完成一次人机验证）：`);
    const bulk = this.autoCaptcha
      ? `<div class="zcode-claim-bulk"><button class="btn btn-primary btn-sm" id="zcode-claim-all">${svgIcon("gift")} 立即领取全部</button></div>`
      : "";
    box.innerHTML = bulk + this.plans.map((p) => {
      const grants = (p.grants || []).map((g) => {
        const period = { daily: "每日", weekly: "每周", monthly: "每月" }[g.period] || "一次性";
        return `<span class="zcode-grant">${esc(g.name)} ${fmtCredits(g.units)} · ${period}</span>`;
      }).join("");
      return `<div class="zcode-plan">
        <div class="zcode-plan-head">
          <span class="zcode-plan-name">${esc(p.name || p.plan_id)}</span>
          <button class="btn btn-primary btn-sm" data-claim-plan="${esc(p.plan_id)}">领取</button>
        </div>
        ${p.description ? `<div class="zcode-plan-desc">${esc(p.description)}</div>` : ""}
        ${grants ? `<div class="zcode-plan-grants">${grants}</div>` : ""}
      </div>`;
    }).join("");
    box.querySelectorAll("[data-claim-plan]").forEach((btn) => {
      btn.onclick = () => this.beginClaim(btn.dataset.claimPlan, btn);
    });
    const all = document.getElementById("zcode-claim-all");
    if (all) all.onclick = () => this.claimAuto(all);
  },
  async claimAuto(btn) {
    btn.disabled = true;
    this.status("服务端正在自动过码并领取，可能需要十几秒…");
    try {
      const res = await api(`/api/zcode/claim/auto`, {
        method: "POST", body: { account_id: this.accountId },
      });
      this.status("");
      const n = (res.claimed || []).length;
      const f = (res.failed || []).length;
      this.hint(n ? `已领取 ${n} 个套餐${f ? `，${f} 个失败` : ""}` : "没有新入账的套餐",
                n ? "ok" : "");
      if (n) toast(`ZCode 领取成功 ${n} 个`, "ok");
      this.load();
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`自动领取失败：${e.message}。可改用逐条手动领取。`, "failed");
    } finally {
      btn.disabled = false;
    }
  },
  async beginClaim(planId, btn) {
    this.pendingPlan = planId;
    btn.disabled = true;
    // 无校验期（门禁 false）：不带验签头直接提交，无需过码
    if (this.noGuard) {
      await this.submitDirect(btn);
      return;
    }
    this.status("正在准备人机验证…");
    try {
      await this.loadSdk();
    } catch (e) {
      this.status("");
      this.hint(`验证码组件加载失败：${e.message}。可稍后重试。`, "failed");
      btn.disabled = false;
      return;
    }
    const cfg = this.cfg || {};
    if (!cfg.sceneId) {
      this.status("");
      this.hint("未获取到验证码配置，请稍后重试。", "failed");
      btn.disabled = false;
      return;
    }
    window.AliyunCaptchaConfig = { region: cfg.region, prefix: cfg.prefix };
    this.status("正在自动完成无痕验证…（若长时间无反应，请点击下方按钮）");
    const submit = (param) => this.submit(param);
    try {
      window.initAliyunCaptcha({
        SceneId: cfg.sceneId,
        mode: "popup",
        language: "zh-CN",
        showErrorTip: false,
        element: "#zcode-captcha-holder",
        button: "#zcode-captcha-btn",
        getInstance: (instance) => {
          if (instance && typeof instance.startTracelessVerification === "function") {
            instance.startTracelessVerification();
          } else {
            document.getElementById("zcode-captcha-btn").hidden = false;
          }
        },
        success: (param) => submit(typeof param === "string" ? param : param?.captchaVerifyParam),
        fail: () => {
          document.getElementById("zcode-captcha-btn").hidden = false;
          this.status("");
          this.hint("无痕验证未通过，请点击下方按钮手动完成验证。", "failed");
        },
        onError: () => {
          document.getElementById("zcode-captcha-btn").hidden = false;
          this.status("");
          this.hint("验证码组件异常，请点击下方按钮重试。", "failed");
        },
      });
    } catch (e) {
      this.status("");
      this.hint(`验证码初始化失败：${e}`, "failed");
      btn.disabled = false;
    }
  },
  loadSdk() {
    return new Promise((resolve, reject) => {
      if (typeof window.initAliyunCaptcha === "function") return resolve();
      const s = document.createElement("script");
      s.src = ZCODE_CAPTCHA_SDK;
      s.onload = () => resolve();
      s.onerror = () => reject(new Error("SDK 加载失败（检查网络/浏览器拦截）"));
      document.head.appendChild(s);
    });
  },
  async submitDirect(btn) {
    this.status("正在提交领取…（当前无需人机验证）");
    try {
      const res = await api("/api/zcode/claim", {
        method: "POST",
        body: { account_id: this.accountId, plan_id: this.pendingPlan },
      });
      this.status("");
      const when = res.ends_at ? `，有效期至 ${fmtDateTime(res.ends_at)}` : "";
      this.hint(`领取成功${when}`, "ok");
      toast("ZCode 套餐领取成功", "ok");
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`领取失败：${e.message}`, "failed");
    } finally {
      btn.disabled = false;
    }
  },
  async submit(param) {
    if (!param || !param.trim()) return;
    this.status("正在提交领取…");
    try {
      // 同时存入服务端缓存：Plan 通道反代请求复用同一枚验证参数
      api("/api/zcode/captcha", { method: "POST", body: { verify_param: param, region: this.region } })
        .catch(() => {});
      const res = await api("/api/zcode/claim", {
        method: "POST",
        body: { account_id: this.accountId, plan_id: this.pendingPlan,
                verify_param: param, region: this.region },
      });
      this.status("");
      const when = res.ends_at ? `，有效期至 ${fmtDateTime(res.ends_at)}` : "";
      this.hint(`领取成功${when}`, "ok");
      toast("ZCode 套餐领取成功", "ok");
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`领取失败：${e.message}`, "failed");
    }
  },
};

