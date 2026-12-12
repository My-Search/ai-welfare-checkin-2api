/* AI福利自动签到系统 前端逻辑：授权窗口 / AutoClaw 滑块 / 授权流程 / 手动凭证工具。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- 授权窗口 ----------
   授权地址往往要等异步请求（WorkBuddy 取 state、AutoClaw 过风控验证）才拿到，
   等到那时再 window.open 会被浏览器当成非用户操作拦截。因此点击按钮时先同步
   打开一个占位窗口，拿到地址后再导航过去。 */
function openPlaceholderWindow() {
  let win = null;
  try { win = window.open("about:blank", "_blank"); } catch (e) { win = null; }
  if (win) {
    try {
      win.document.write(
        "<!doctype html><title>正在打开授权页面…</title>"
        + "<body style='font-family:system-ui,sans-serif;display:flex;"
        + "align-items:center;justify-content:center;height:90vh;color:#666'>"
        + "<p>正在初始化登录，请稍候…</p></body>");
      win.document.close();
    } catch (e) { /* 跨源前正常可写；失败不影响后续导航 */ }
  }
  return win;
}

/* ---------- AutoClaw 阿里云滑块（官方风控，必须用户在浏览器里完成） ----------
   AutoClaw 国际版的 oauth-url 接口强制要求 ali_captcha_verify_param，而该场景是
   **交互式滑块**（服务端无痕求解拿不到串）。这里按参考实现把官方 SDK 搬到页面里：
   初始化 → 预热 2.1s → 模拟鼠标活动 → 点击隐藏按钮弹出滑块 → 用户拖动 →
   captchaVerifyCallback 拿到参数。 */
const OfficeAceTrial = {
  accountId: "",
  canActivate: false,
  agreements: [],
  async open(accountId) {
    this.accountId = accountId;
    this.canActivate = false;
    this.agreements = [];
    try {
      const res = await api(`/api/officeace/accounts/${accountId}/subscription`);
      if (!res || !res.status) { toast("套餐状态未知", "err"); return; }
      if (res.status !== "inactive" || !res.canActivate) {
        toast(res.message || "当前不能开通", res.status === "active" ? "ok" : "");
        return;
      }
      this.canActivate = true;
      this.agreements = Array.isArray(res.agreements) ? res.agreements : [];
      document.getElementById("oa-trial-message").textContent = res.message || "";
      const list = document.getElementById("oa-trial-agreements");
      const links = this.agreements.filter((row) => row
        && /^https?:\/\//i.test(String(row.url || "")));
      list.innerHTML = links.map((row) => `<li><a href="${esc(row.url)}" target="_blank" rel="noreferrer">${esc(row.title || row.statement || "服务声明")}</a></li>`).join("");
      list.hidden = links.length === 0;
      document.getElementById("oa-trial-consent").checked = false;
      const btn = document.getElementById("oa-trial-activate");
      btn.disabled = true;
      btn.textContent = "开通免费套餐";
      const status = document.getElementById("oa-trial-status");
      status.className = "muted";
      status.textContent = "";
      document.getElementById("modal-officeace-trial").hidden = false;
    } catch (e) {
      toast(e.message || "查询套餐失败", "err");
    }
  },
  close() { document.getElementById("modal-officeace-trial").hidden = true; },
  toggle() {
    const consent = document.getElementById("oa-trial-consent");
    document.getElementById("oa-trial-activate").disabled =
      !(consent.checked && this.canActivate);
  },
  async activate() {
    if (!document.getElementById("oa-trial-consent").checked || !this.canActivate) return;
    const btn = document.getElementById("oa-trial-activate");
    const status = document.getElementById("oa-trial-status");
    btn.disabled = true;
    btn.textContent = "开通中…";
    status.className = "muted";
    status.textContent = "正在校验零元套餐并提交订单…";
    try {
      const res = await api(`/api/officeace/accounts/${this.accountId}/subscription`, {
        method: "POST",
        body: {
          confirm_agreements: true,
          agreements: this.agreements
            .filter((row) => row && row.statement && row.version)
            .map((row) => ({ statement: row.statement, version: row.version })),
        },
      });
      status.textContent = res.message || "";
      if (res.status === "activated" || res.status === "already_active") {
        toast(res.message || "套餐已开通", "ok");
        this.close();
        Tree.load();
        setTimeout(() => {
          const refresh = document.querySelector(`[data-quota-refresh="${this.accountId}"]`);
          if (refresh) refresh.click();
        }, 400);
      } else {
        toast(res.message || "开通结果待确认", res.status === "pending" ? "" : "err");
        btn.textContent = "已提交，请稍后查询";
        btn.disabled = true;
      }
    } catch (e) {
      status.textContent = e.message || "开通失败";
      toast(e.message || "开通失败", "err");
      btn.disabled = false;
      btn.textContent = "重试";
    }
  },
};

const AutoClawCaptcha = {
  _key: "",
  _loaded: false,
  _instance: null,
  _initPromise: null,
  _waiter: null,
  _lastParam: "",

  _sleep(ms) { return new Promise((r) => setTimeout(r, ms)); },

  _status(text) {
    const el = document.getElementById("autoclaw-captcha-status-text");
    if (el) el.textContent = text;
  },

  async _loadSdk(cfg) {
    const key = `${cfg.region || "ga"}:${cfg.prefix}:${cfg.sceneId}`;
    if (this._loaded && this._key === key) return;
    this._key = key;
    // AliyunCaptchaConfig 必须在 SDK 脚本执行前设置
    window.AliyunCaptchaConfig = {
      region: cfg.region || "ga", prefix: cfg.prefix || "",
    };
    if (typeof window.initAliyunCaptcha === "function") {
      this._loaded = true;
      return;
    }
    await new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
      script.onload = () => { this._loaded = true; resolve(); };
      script.onerror = () => reject(new Error("验证码组件加载失败，请检查网络"));
      document.head.appendChild(script);
    });
  },

  async _ensureInstance(cfg) {
    if (this._instance) return this._instance;
    if (this._initPromise) return this._initPromise;
    this._initPromise = (async () => {
      await this._loadSdk(cfg);
      if (typeof window.initAliyunCaptcha !== "function") {
        throw new Error("验证码组件不可用");
      }
      const instance = await new Promise((resolve, reject) => {
        let settled = false;
        const timer = setTimeout(() => {
          if (!settled) { settled = true; reject(new Error("验证码初始化超时")); }
        }, 20000);
        try {
          window.initAliyunCaptcha({
            SceneId: cfg.sceneId,
            mode: "popup",
            region: cfg.region || "ga",
            prefix: cfg.prefix,
            element: "#aliyun-captcha-element",
            button: "#aliyun-captcha-start",
            language: "cn",
            showErrorTip: false,
            getInstance: (inst) => {
              if (settled) return;
              settled = true;
              clearTimeout(timer);
              resolve(inst);
            },
            // SDK 会 await 这个回调；参考实现是 async。返回普通对象时
            // 部分浏览器/SDK 版本不会继续收尾，表现为「验证完了但界面一直等」。
            captchaVerifyCallback: async (result) => {
              const value = typeof result === "string"
                ? result
                : (result && (result.captchaVerifyParam || result.verifyParam));
              this._lastParam = value || "";
              try {
                console.log("[autoclaw-captcha] verify callback",
                            typeof result, String(value || "").slice(0, 120));
              } catch (e) { /* 忽略 */ }
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) {
                this._lastParam = "";   // 交给 waiter 即消费掉，不留到下一次
                this._status("验证通过，正在继续…");
                waiter.resolve(value || "");
              }
              return { captchaResult: true, bizResult: true };
            },
            onBizResultCallback: () => {},
            fail: () => {
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) waiter.reject(new Error("验证码校验失败，请重试"));
            },
            onError: (err) => {
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) waiter.reject(new Error((err && err.message) || "验证码组件出错"));
            },
          });
        } catch (e) {
          if (!settled) { settled = true; clearTimeout(timer); reject(e); }
        }
      });
      this._instance = instance;
      return instance;
    })();
    try {
      return await this._initPromise;
    } finally {
      this._initPromise = null;
    }
  },

  _simulateHuman() {
    try {
      for (let i = 0; i < 3; i++) {
        const x = Math.floor(100 + Math.random() * 300);
        const y = Math.floor(100 + Math.random() * 200);
        window.dispatchEvent(new MouseEvent("mousemove", {
          bubbles: true, cancelable: true, view: window,
          clientX: x, clientY: y, screenX: x + 50, screenY: y + 50,
        }));
      }
    } catch (e) { /* 忽略 */ }
  },

  async solve(cfg) {
    if (!cfg || !cfg.enabled) {
      throw new Error("上游未开放网页登录（验证码配置未启用）");
    }
    if (!cfg.prefix || !cfg.sceneId) {
      throw new Error("风控验证配置不完整，请稍后重试");
    }
    const modal = document.getElementById("modal-autoclaw-captcha");
    if (modal) modal.hidden = false;
    const startBtn = document.getElementById("aliyun-captcha-start");
    try {
      this._status("正在加载验证码…");
      const instance = await this._ensureInstance(cfg);
      this._instance = instance;
      // 客户端实测：SDK 预热不足 2.1 秒时触发会失败
      await this._sleep(2100);
      this._simulateHuman();
      if (startBtn) startBtn.disabled = false;
      this._status("请点击「开始验证」，然后在弹层左侧勾选「确认您不是机器人」…");

      return await new Promise((resolve, reject) => {
        let timer = 0;
        let settled = false;
        const done = (fn, value) => {
          if (settled) return;
          settled = true;
          this._waiter = null;
          clearTimeout(timer);
          if (modal) modal.hidden = true;
          if (startBtn) startBtn.disabled = true;
          // 一次验证后 SDK 内部状态已消耗：成功路径也复位，保证下次 solve 全新
          const keepResult = value;
          setTimeout(() => this.reset(), 0);
          fn(keepResult);
        };
        this._waiter = {
          resolve: (value) => {
            if (!value) { done(reject, new Error("未获取到验证参数，请重试")); return; }
            done(resolve, value);
          },
          reject: (error) => done(reject, error || new Error("验证码校验失败")),
        };
        timer = setTimeout(() => {
          if (!settled && this._waiter) {
            this._waiter.reject(new Error("验证码超时，请重试"));
          }
        }, 120000);
        // 极端情况下 SDK 在 waiter 建立前就回调了（复用实例），直接用缓存值
        // （_lastParam 只承载「刚拿到、还没交给 waiter」的瞬时报；交出去即清，
        //  绝不留到下一次 solve——验证串是一次性的，复用必被上游拒绝）
        if (this._lastParam) {
          const cached = this._lastParam;
          this._lastParam = "";
          this._waiter.resolve(cached);
        }
        // 由用户点击可见按钮触发滑块（程序化 click 在部分浏览器会被忽略）
      });
    } catch (e) {
      if (modal) modal.hidden = true;
      if (startBtn) startBtn.disabled = true;
      this.reset();   // 失败即复位，下次点击重新走完整滑块流程
      throw e;
    }
  },

  /** 复位验证码状态：弹层/按钮/等待者/残留参数全部清掉，并销毁 SDK 实例。
   *  一次验证（无论成败）后验证串与 SDK 内部状态都已消耗，不复位的话下一次
   *  点「授权添加」会表现为：旧参数秒回 → 换授权地址被上游风控拒绝 →
   *  「没弹滑块、没开授权页、直接失败」。 */
  reset() {
    this._lastParam = "";
    const waiter = this._waiter;
    this._waiter = null;
    if (waiter) waiter.reject(new Error("已取消验证"));
    try { this._instance?.destroy?.(); } catch (e) { /* SDK 老版本无 destroy */ }
    this._instance = null;
    this._initPromise = null;
    // 容器与触发按钮整体换新节点：SDK 会把内部状态/监听挂在元素上，
    // 复用旧节点重新 init 可能卡在初始化（参考实现为此每次换新容器）
    const holder = document.getElementById("aliyun-captcha-element");
    if (holder) holder.replaceWith(holder.cloneNode(false));
    const startBtn = document.getElementById("aliyun-captcha-start");
    if (startBtn) {
      const fresh = startBtn.cloneNode(false);
      startBtn.replaceWith(fresh);
      fresh.disabled = true;
    }
    this._status("正在加载验证码…");
  },

  /** 「开始验证」按钮：SDK 自己会在按钮上挂点击逻辑；这里只更新提示。 */
  begin() {
    this._status("请在弹出的弹层左侧勾选「确认您不是机器人」…");
  },

  cancel() {
    const waiter = this._waiter;
    this._waiter = null;
    const modal = document.getElementById("modal-autoclaw-captcha");
    if (modal) modal.hidden = true;
    const startBtn = document.getElementById("aliyun-captcha-start");
    if (startBtn) startBtn.disabled = true;
    if (waiter) waiter.reject(new Error("已取消验证"));
    this.reset();
  },
};

/* ---------- 授权流程（添加账号 / 重新授权共用） ----------
 * OAuth 逻辑不关心「新建」还是「覆盖已有账号」，只负责：
 *   发起授权 → 打开授权页 → 轮询直到拿到凭证 → 交给回调 onGranted 落库。
 * AddModal（新建）与 ReauthModal（重新授权）各自提供 onGranted。
 */
const AuthFlow = {
  // ctx: { platform, accountId, onGranted(platform, uid, credentials, flow), onFailed(msg) }
  stop() {
    this.stopped = true;
    if (this.timer) { clearTimeout(this.timer); this.timer = null; }
  },
  /** 在预先打开的占位窗口里打开授权页；没有可用窗口时退回 window.open。 */
  openAuth(url) {
    if (!url) return;
    const win = this.ctx?.popup;
    if (win && !win.closed) {
      try { win.location.replace(url); return; } catch (e) { /* fall through */ }
    }
    window.open(url, "_blank");
  },
  /** 通用鉴权流分发：流程类型/端点/间隔/文案全部来自平台 manifest。
   *  唯一保留的动态文案是 autoclaw-intl（hint 含上游返回的回调地址）。 */
  async start(ctx) {
    this.ctx = ctx;
    this.timer = null;
    this.stopped = true;   // 尚未开始轮询：stop() 尽早调用也不会漏掉定时器
    const meta = platformMeta(ctx.platform);
    const auth = meta?.auth;
    if (!auth || auth.type === "none" || auth.type === "paste-only") {
      throw new Error("该平台不支持 OAuth 授权，请用粘贴凭证方式添加");
    }
    if (auth.type === "sms") {
      throw new Error("该平台使用手机验证码登录，请回到添加弹窗操作");
    }
    let captchaParam = "";
    let popup = null;
    if (auth.captcha === "slider") {
      // 交互式滑块必须由用户在当前页面完成；参数交给后端换授权地址。
      // 授权页窗口等验证通过、拿到授权地址后才打开（用户要求：没过验证
      // 不开任何页面）；若 window.open 被拦截，step2 的「打开授权页面」
      // 链接兜底（点击属于用户手势，必然可开）。
      const cfg = await api(auth.prestart?.captchaConfig);
      if (!cfg || !cfg.enabled) {
        throw new Error("该平台当前未开放网页登录（上游验证码开关关闭）");
      }
      this.ctx.onCaptchaNeeded?.();
      captchaParam = await AutoClawCaptcha.solve(cfg);
      this.ctx.onCaptchaDone?.();
    } else {
      popup = this.ctx.popup;
    }
    const res = await api(auth.start, {
      method: "POST",
      body: { account_id: ctx.accountId || "",
              vendor: ctx.vendor || auth.vendor?.default || "",
              captcha_param: captchaParam },
    });
    const authUrl = res[auth.urlField || "auth_url"];
    if (auth.captcha === "slider") {
      // 滑块平台：验证已通过才到这里，现在才开授权页
      popup = openPlaceholderWindow();
      this.ctx.popup = popup;
    }
    this.openAuth(authUrl);
    const hint = HINT_BUILDERS[ctx.platform]
      ? HINT_BUILDERS[ctx.platform](res)
      : (auth.hint || "");
    this.ctx.onStarted?.({
      authUrl,
      manual: !!auth.manual,
      flowId: res.flow_id,
      hint,
    });
    this.poll(`${auth.poll}?flow_id=${res.flow_id}`, auth.interval || 3000);
  },
  /** 粘贴回调返回 ``pending``（如 CodeArts 的 secret 链接）后，续上原流程的轮询。 */
  resume(flowId) {
    const auth = platformMeta(this.ctx?.platform)?.auth;
    if (!flowId || !auth?.poll) return false;
    this.poll(`${auth.poll}?flow_id=${flowId}`, auth.interval || 3000);
    return true;
  },
  poll(url, interval, kind) {
    // 串行轮询：上一次请求返回后才排下一次（不再用 setInterval）。
    // setInterval 在上一次没返回时会继续堆叠新请求，服务端慢/卡时会把
    // 服务端压得更死、页面越来越卡；串行 + 连续失败指数退避可避免堆积。
    // 服务端还可以用 retry_after_ms 指定下一次间隔（上游 429 时退避）。
    this.stopped = false;
    let fails = 0;
    const tick = async () => {
      if (this.stopped) return;
      let retry = 0;
      try {
        const res = await api(url);
        fails = 0;
        if (res.status === "done") {
          this.stop();
          await this.ctx.onGranted(this.ctx.platform, res.uid || res.user_id || "", res.credentials);
          return;
        } else if (res.status === "failed") {
          this.stop();
          this.ctx.onFailed?.(res.error || "未知错误");
          return;
        } else if (res.status === "expired") {
          this.stop();
          this.ctx.onFailed?.("授权已超时，请关闭后重试。");
          return;
        }
        retry = Number(res.retry_after_ms) || 0;
      } catch (e) {
        fails += 1;   // 网络抖动 / 服务端忙：忽略，但退避后再试
      }
      if (this.stopped) return;
      const delay = retry > 0 ? retry
        : (fails ? Math.min(interval * Math.pow(2, fails - 1), 15000)
                 : interval);
      this.timer = setTimeout(tick, delay);
    };
    this.timer = setTimeout(tick, interval);
  },
};

/* 个别平台的动态授权文案（含上游响应数据；静态文案走 manifest 的 auth.hint） */
const HINT_BUILDERS = {
  "autoclaw-intl": (res) =>
    `1. 已打开 Z.ai 登录页（若被拦截，点击下方链接）。<br>`
    + `2. 登录成功后浏览器会跳转到 <code>${esc(res.callback_uri)}?code=…&amp;state=…</code>。`
    + "<b>本机部署</b>时本窗口会自动检测并保存；<b>服务器部署</b>时该地址落在你本机、"
    + "页面打不开是正常的——把<b>浏览器地址栏里的完整链接</b>粘贴到下方输入框，"
    + "点「提交回调完成添加」（也可点「从剪贴板粘贴」）。",
  // MiniMax Code（CN/国际）：设备码登录，本次确认码由 start 响应携带
  "minimax": (res) => minimaxHint(res, "MiniMax Code"),
  "minimax-global": (res) => minimaxHint(res, "MiniMax Code 国际版"),
};

function minimaxHint(res, label) {
  const code = esc(res.user_code || "");
  return `1. 已打开 ${label} 授权页（若被拦截，点击下方链接）。<br>`
    + `2. 登录后确认页面显示的验证码是 <b><code style="font-size:1.3em">${code || "（上游未返回，见授权页）"}</code></b>。<br>`
    + `3. 确认后本窗口会自动检测并保存凭证，无需粘贴任何链接。`;
}

/* ---------- 手动凭证（自定义提供商 / 小浣熊 / AutoClaw） ---------- */
function manualTip(platform) {
  if (isCustomPlatform(platform)) {
    return "直接粘贴该提供商的 API Key（Bearer 鉴权），保存时会先请求 "
      + "<code>{baseUrl}/models</code> 校验连通性。"
      + "<br>支持裸 Key、逐行 <code>apiKey=值</code>，或整段 JSON。";
  }
  return platformMeta(platform)?.paste?.tip || "粘贴该平台的登录凭证。";
}

function manualPlaceholder(platform) {
  if (isCustomPlatform(platform)) return "sk-...（API Key）或 apiKey=...";
  return platformMeta(platform)?.paste?.placeholder || "accessToken=...";
}

/** 从账号名里取手机号（Loomy 默认命名 `Loomy-手机号`），没有返回空串。 */
function phoneFromAccountName(name) {
  const m = String(name || "").match(/1[3-9]\d{9}/);
  return m ? m[0] : "";
}

/** 在账号树里按「平台 + uid」找已有账号（「重新添加已失效账号」的落点）。 */
function findTreeAccount(platform, uid, data = null) {
  const wanted = String(uid || "").trim();
  if (!wanted) return null;
  let found = null;
  const walk = (node) => {
    if (node.type === "account" && node.platform === platform
        && String(node.uid || "").trim() === wanted) found = node;
    (node.children || []).forEach(walk);
  };
  ((data || Tree.data)?.platforms || []).forEach(walk);
  return found;
}

/** 把粘贴文本解析成凭证对象：整段 JSON / 逐行 k=v / 裸 token。 */
function parseManualCreds(platform, text) {
  const raw = String(text || "").trim();
  if (!raw) return {};
  if (raw.startsWith("{")) {
    try {
      const obj = JSON.parse(raw);
      return normalizeManualCreds(platform, obj);
    } catch (e) {
      throw new Error("凭证 JSON 解析失败：" + e.message);
    }
  }
  const out = {};
  for (const line of raw.split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z][\w-]*)\s*[:=]\s*(.+?)\s*$/);
    if (!m) continue;
    out[m[1]] = m[2].replace(/^["']|["']$/g, "");
  }
  if (!Object.keys(out).length) {
    if (isCustomPlatform(platform)) return normalizeManualCreds(platform, { apiKey: raw });
    // Cookie 型平台：整段原文就是 Cookie 串（无 `k=v` 结构也照原样交给后端，
    // 由后端按平台口径解析）；其它平台裸文本按 accessToken 处理。
    const field = platformMeta(platform)?.tokenField || "accessToken";
    if (field === "cookie") return normalizeManualCreds(platform, { cookie: raw });
    return normalizeManualCreds(platform, { [field]: raw });
  }
  // Cookie 型平台（tokenField=cookie）：形如 "a=1; b=2" 的整行是**一条 Cookie**
  // （多个键），不是多个凭证字段——原样交给后端解析。
  if ((platformMeta(platform)?.tokenField || "accessToken") === "cookie") {
    const single = Object.keys(out).length === 1
      && /^(cookie|Cookie|cookies)$/.test(Object.keys(out)[0]);
    if (!single) return normalizeManualCreds(platform, { cookie: raw });
  }
  return normalizeManualCreds(platform, out);
}

/** 常见字段别名归一（参考实现兼容 api_base / appKey / appSecret 等写法）。 */
function normalizeManualCreds(platform, src) {
  const c = { ...(src || {}) };
  const pick = (...keys) => {
    for (const k of keys) {
      const v = c[k];
      if (typeof v === "string" && v.trim()) return v.trim();
    }
    return "";
  };
  if (isCustomPlatform(platform)) {
    const key = pick("apiKey", "api_key", "key", "token", "accessToken", "access_token");
    if (!key) throw new Error("缺少 API Key");
    const out = { apiKey: key };
    const base = pick("baseUrl", "base_url", "api_base", "apiBase");
    if (base) out.baseUrl = base;
    return out;
  }
  if (platform === "officeace") {
    // 果办凭据是模型网关基址 + Basic(appKey:appSecret)，完整登录凭据还带
    // AK/SK/DPoP。官方 models.json 的嵌套结构交给后端 probe 归一，这里保留
    // 全部字段（不要落到 accessToken 的单 token 口径）。
    if (!Object.keys(c || {}).length) throw new Error("缺少 OfficeAce 凭据");
    return { ...c };
  }
  // 凭证字段名由平台 manifest 的 tokenField 决定（默认 accessToken）：
  // Cookie 型平台（百度搭子）落 cookie 字段，其余仍是 accessToken。
  // 注意：主凭证校验必须按 tokenField 分派——Cookie 型平台没有 accessToken，
  // 先查 accessToken 会让「粘贴整行 Cookie」必然报「缺少 accessToken」。
  const tokenField = platformMeta(platform)?.tokenField || "accessToken";
  const access = pick(tokenField, "accessToken", "access_token", "token", "access",
                      "apiKey", "api_key", "key");
  const out = {};
  if (tokenField === "cookie") {
    // 粘贴的是「name=value; name2=value2」整行 Cookie
    const cookie = pick("cookie", "Cookie", "cookies") || access;
    if (!cookie) throw new Error("缺少 Cookie");
    out.cookie = cookie;
  } else {
    if (!access) throw new Error(`缺少 ${tokenField}`);
    out[tokenField] = access;
    if (tokenField === "accessToken") {
      out.refreshToken = pick("refreshToken", "refresh_token");
    }
  }
  const device = pick("deviceId", "device_id");
  if (device) out.deviceId = device;
  const expires = pick("expiresAt", "expires_at");
  if (expires) {
    const n = Number(expires);
    if (isFinite(n)) out.expiresAt = n > 1e11 ? n / 1000 : n;
  }
  // 平台连接信息（gateway / provider / baseUrl 等）由后端
  // `_decorate_platform_credentials` 统一注入，前端不再各自拼这些字段。
  return out;
}

/** 粘贴凭证的保存前测活（manifest 的 paste.check 声明端点）。
 *
 * 平台声明了 ``paste.check``（POST，body 用平台主凭证字段名）时，先用粘贴
 * 原文探一次上游：凭证拼错、缺 httpOnly 会话键、已过期都会在这里被拦住，
 * 不会先入库再显示「登录已失效」。
 *
 * 返回：通过 → 测活端点回传的凭证（可能含上游签发的 token，优先用它）；
 *       失败/未声明 → null 表示已提示用户、调用方应中止；未声明测活时
 *       原样返回传入的 credentials。
 */
async function verifyPastedCreds(platform, text, credentials) {
  const check = platformMeta(platform)?.paste?.check;
  if (!check) return credentials;
  const field = platformMeta(platform)?.paste?.tokenField || "accessToken";
  // 带上平台与已解析的完整凭证：通用测活端点按平台构客户端（CodeArts 这类
  // 多字段凭证只传 access_key_id 探不了）；旧端点只会读自己认识的字段。
  const body = { platform, credentials, [field]: credentials[field] || text };
  try {
    const res = await api(check, { method: "POST", body });
    if (res && res.credentials && Object.keys(res.credentials).length) {
      return res.credentials;
    }
    return credentials;
  } catch (e) {
    toast(`凭证校验失败：${e.message}`, "err");
    return null;
  }
}

/** WASM 插件平台：把录入的插件原生凭证交 `account.normalize`，一次性拿到
 *  可入库的 secret（插件在 normalize 里自己做校验/换 token）。裸文本（如整段
 *  Cookie 或 accessToken）与 JSON 凭据都按原文提交，不再强行包成对象。
 *  provider / 账号槽位由后端 `_decorate_platform_credentials` 统一补齐。 */
async function buildWasmCredentials(platform, text) {
  const raw = String(text || "").trim();
  if (!raw) throw new Error("请先填写插件凭证");
  let res;
  try {
    res = await api(`/api/wasm/platforms/${encodeURIComponent(platform)}/normalize`,
      { method: "POST", body: { credentials: raw } });
  } catch (e) {
    throw new Error(e.message || "凭证校验失败");
  }
  const account = res && res.account;
  const secret = account && account.secret;
  if (secret == null || (typeof secret === "object" && !Object.keys(secret).length)) {
    throw new Error("插件没有返回可用凭证");
  }
  const pub = (account && account.public) || {};
  return { wasmSecret: secret, wasmLabel: pub.name || pub.nickname || "" };
}

/** 校验粘贴的是不是「回调链接」而不是授权页/登录页地址。返回错误文案，空串=通过。

    校验规则来自平台 manifest（auth.callbackPaste.validate：hosts/paths/schemes）。
 */
function validateCallbackUrl(platform, raw) {
  const cp = platformMeta(platform)?.auth?.callbackPaste?.validate;
  if (!cp) return "";
  let u;
  try { u = new URL(String(raw || "").trim()); } catch (e) {
    return "不是合法链接，请复制浏览器地址栏里的完整回调链接";
  }
  // 多种合法形态取并集：自定义协议（schemes 前缀）或 http(s) 回调（hosts+paths）。
  // 无 schemes 的平台 schemeOk 恒为 false，行为与旧的「hosts+paths」规则一致。
  const schemeOk = (cp.schemes || []).some((s) => String(raw || "").startsWith(s));
  const hostOk = !(cp.hosts || []).length || cp.hosts.includes(u.hostname);
  const pathOk = !(cp.paths || []).length || cp.paths.includes(u.pathname);
  if (!(schemeOk || hostOk && pathOk)) {
    return "不是该平台的回调链接，请复制浏览器地址栏里的完整回调链接";
  }
  return "";
}

/** 粘贴回调这一步的引导文案（按平台），endpoint 一律取自 manifest。 */
const CALLBACK_PASTE_UI = {
  codearts: {
    tip: "登录过程中可能有两跳（门户中转），最后浏览器会回到 "
      + "<code>http://127.0.0.1:18080/oauth/callback?code=…</code>。<b>本机部署</b>会自动完成；"
      + "<b>服务器部署</b>时该地址在你本机、页面打不开是正常的。请复制<b>地址栏里的完整链接</b>"
      + "粘贴提交；登录页「复制链接」给的 <code>secret=…</code> 形态也能用"
      + "（但拿不到刷新令牌，约一小时后需重登）。",
    placeholder: "http://127.0.0.1:18080/oauth/callback?code=...",
  },
  raccoon: {
    tip: "登录成功后浏览器会跳转到 <code>http://127.0.0.1:18080/auth/callback?code=…</code>"
      + "（或 <code>office-raccoon://…</code>）。<b>本机部署</b>会自动完成；"
      + "<b>服务器部署</b>时页面打不开是正常的，请复制<b>地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://127.0.0.1:18080/auth/callback?code=...&state=...",
  },
  "autoclaw-intl": {
    tip: "登录成功后浏览器会跳转到 <code>http://localhost:&lt;端口&gt;/auth/callback-…?code=…</code>，"
      + "本机没有监听该端口、页面打不开是正常的。<b>请复制地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://localhost:18432/auth/callback-zai?code=...&state=...",
  },
  trae: {
    tip: "登录成功后浏览器会跳转到 <code>127.0.0.1:18080/authorize?refreshToken=…</code>，"
      + "服务器部署时收不到，请复制<b>地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://127.0.0.1:18080/authorize?refreshToken=...",
  },
};

/** 该平台是否支持「粘贴回调链接」，以及提交端点（manifest: auth.callbackPaste）。 */
function callbackPasteMeta(platform) {
  return platformMeta(platform)?.auth?.callbackPaste || null;
}


