/* AI福利自动签到系统 前端逻辑：数据导入导出 / 额度总览 / API Key。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- 数据导入 / 导出（所有登录用户可用） ---------- */
// 加密备份信封的格式标识（须与 app/core/backup_crypto.py 的 ENVELOPE_FORMAT 一致）。
// 用于导入前判断文件是否加密，从而决定是否弹出「输入解密口令」。
const BACKUP_ENC_FORMAT = "wc-checkin-encrypted-backup";

const Backup = {
  files: [],
  replace: false,
  input: null,
  texts: [],          // 与 files 一一对应的文本内容
  importPassword: "", // 自定义解密口令（仅本次导入内使用，不持久化）
  importEncrypted: false, // 本次所选文件是否含加密备份（决定弹窗里是否要口令）
  transportOk: true,  // 当前链路能否用于导入/导出（明文非本机 = false，由 /api/settings 告知）

  /** 导出/导入按钮的可用态 + 顶部提示：明文链路上不让点，提前说清原因。
   *  后端也会在接口上再拦一次（前端提示只是体验，不是安全边界）。 */
  applyTransportState() {
    const warn = document.getElementById("backup-transport-warn");
    if (warn) {
      warn.hidden = this.transportOk;
      warn.innerHTML = this.transportOk ? "" :
        `${svgIcon("x-circle", "notice-icon")}<span>当前是<strong>明文 HTTP</strong>链路（非本机访问），` +
        `为防凭证外泄已停用导入/导出。请改用 <strong>HTTPS</strong> 访问本页` +
        `（或在服务端配置 TLS 后重试）。</span>`;
    }
    for (const id of ["backup-export-open", "backup-import-open"]) {
      const btn = document.getElementById(id);
      if (btn) btn.disabled = !this.transportOk;
    }
  },

  /** 「口令沿用登录密码」勾选框：勾上时隐藏自定义口令输入，避免用户以为两个都要填。 */
  onUseLoginChange() {
    const sync = (boxId, customId) => {
      const box = document.getElementById(boxId);
      const custom = document.getElementById(customId);
      if (box && custom) custom.hidden = box.checked;
    };
    sync("backup-export-use-login", "backup-export-custom");
    sync("backup-import-use-login", "backup-import-custom");
  },

  /* ----- 导出（必须加密） ----- */
  openExport() {
    const err = document.getElementById("backup-export-error");
    err.hidden = true;
    document.getElementById("backup-export-login-pwd").value = "";
    document.getElementById("backup-export-pwd").value = "";
    document.getElementById("backup-export-pwd2").value = "";
    document.getElementById("backup-export-use-login").checked = true;
    this.onUseLoginChange();
    document.getElementById("modal-backup-export").hidden = false;
    setTimeout(() => document.getElementById("backup-export-login-pwd").focus(), 30);
  },
  closeExport() {
    document.getElementById("modal-backup-export").hidden = true;
  },
  async confirmExport() {
    const loginPwd = document.getElementById("backup-export-login-pwd").value;
    const useLogin = document.getElementById("backup-export-use-login").checked;
    const pwd = document.getElementById("backup-export-pwd").value;
    const pwd2 = document.getElementById("backup-export-pwd2").value;
    const err = document.getElementById("backup-export-error");
    const fail = (msg) => { err.textContent = msg; err.hidden = false; };
    if (!loginPwd) return fail("请输入登录密码");
    if (!useLogin) {
      if (pwd.length < 6) return fail("加密口令至少 6 位");
      if (pwd !== pwd2) return fail("两次输入的口令不一致");
    }
    err.hidden = true;

    const btn = document.getElementById("backup-export-btn");
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `${svgIcon("refresh")} 导出中…`;
    try {
      const body = { login_password: loginPwd, use_login_password: useLogin };
      if (!useLogin) body.password = pwd;
      const resp = await fetch("/api/backup/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (resp.status === 302 || resp.redirected) { location.href = "/login"; return; }
      if (!resp.ok) {
        const d = await resp.json().catch(() => ({}));
        throw new Error(d.detail || `导出失败(${resp.status})`);
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const m = /filename="?([^"]+)"?/.exec(cd);
      const name = m ? m[1] : `checkin-backup-${Date.now()}.wcenc.json`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      this.closeExport();
      toast(useLogin
        ? "已导出加密备份（口令＝登录密码，重置登录密码后该备份将无法导入）"
        : "已导出加密备份（请牢记自定义口令）", "ok");
    } catch (e) {
      fail(e.message);
    } finally {
      btn.disabled = false; btn.innerHTML = old;
    }
  },

  /* ----- 导入 ----- */
  pickFile() { document.getElementById("backup-file").click(); },
  async onFiles(input) {
    this.input = input;
    this.files = Array.from(input.files || []);
    if (!this.files.length) return;
    const names = this.files.map((f) => f.name).join("、");
    this.replace = document.getElementById("backup-replace").checked;
    if (this.replace && !confirm(`⚠️ 覆盖导入将先清空你名下的全部账号与分组，然后导入：\n${names}\n\n确定继续？`)) {
      this.reset(); return;
    }
    if (!this.replace && !confirm(`确定导入以下文件？\n${names}`)) {
      this.reset(); return;
    }
    // 先把文件读成文本（后续判断是否加密、需要时可重试解密而无需重选文件）
    try {
      this.texts = await Promise.all(this.files.map((f) => f.text()));
    } catch (e) { toast("读取文件失败：" + e.message, "err"); this.reset(); return; }

    // 导入一律走弹窗：即便是明文备份也需要重输登录密码（step-up），
    // 弹窗里再按是否加密决定要不要展开「口令」输入。
    this.openImportPwd();
  },
  anyEncrypted() {
    return this.texts.some((t) => {
      try { const o = JSON.parse(t); return !!(o && o.format === BACKUP_ENC_FORMAT); }
      catch (e) { return false; }
    });
  },
  openImportPwd() {
    const err = document.getElementById("backup-import-error");
    err.hidden = true;
    const enc = this.anyEncrypted();
    this.importEncrypted = enc;
    document.getElementById("backup-import-hint").innerHTML = enc
      ? "所选备份是<strong>加密文件</strong>，请输入导出时设置的口令。"
      : "所选文件为<strong>明文备份</strong>，无需解密口令，仅需确认登录密码。";
    document.getElementById("backup-import-enc-block").hidden = !enc;
    document.getElementById("backup-import-login-pwd").value = "";
    const useLogin = document.getElementById("backup-import-use-login");
    useLogin.checked = true;
    document.getElementById("backup-import-pwd").value = this.importPassword || "";
    this.onUseLoginChange();
    document.getElementById("modal-backup-import").hidden = false;
    setTimeout(() => document.getElementById("backup-import-login-pwd").focus(), 30);
  },
  closeImportPwd() {
    document.getElementById("modal-backup-import").hidden = true;
    this.reset();
  },
  confirmImport() {
    const loginPwd = document.getElementById("backup-import-login-pwd").value;
    const err = document.getElementById("backup-import-error");
    const fail = (msg) => { err.textContent = msg; err.hidden = false; };
    if (!loginPwd) return fail("请输入登录密码");
    if (this.importEncrypted && !document.getElementById("backup-import-use-login").checked) {
      const pwd = document.getElementById("backup-import-pwd").value;
      if (!pwd) return fail("请输入解密口令");
      this.importPassword = pwd;
    } else {
      this.importPassword = "";
    }
    err.hidden = true;
    this.run();
  },
  reset() {
    if (this.input) this.input.value = "";
    this.files = []; this.texts = []; this.importPassword = ""; this.replace = false;
    this.importEncrypted = false;
  },
  async run() {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    panel.innerHTML = `<div class="backup-loading"><span class="spinner spinner-sm"></span> 正在导入…</div>`;
    try {
      const files = this.files.map((f, i) => ({ name: f.name, content: this.texts[i] }));
      const useLogin = this.importEncrypted
        ? document.getElementById("backup-import-use-login").checked : true;
      const res = await api("/api/backup/import", {
        method: "POST",
        body: {
          files, mode: this.replace ? "replace" : "merge", confirm: this.replace,
          login_password: document.getElementById("backup-import-login-pwd").value,
          use_login_password: useLogin,
          password: this.importPassword,
        },
      });
      this.closeImportPwd();
      this.showResult(res);
      Tree.load();
      Settings.load();
      // 导入的账号没有额度快照，后端已在后台触发补齐；这里跟随进度并重绘，
      // 避免用户手动反复刷新才看到完整额度。
      if (res.imported) this.trackQuota(res.imported);
    } catch (e) {
      // 口令错误 / 登录密码错误 / 未提供：留在弹窗内提示，允许重输后重试
      // （不丢已读文件内容）。传输层被拒（明文链路）也留在弹窗里，用户改完
      // 访问方式后可直接重试。
      const msg = e.message || "导入失败";
      const inModal = this.anyEncrypted() || this.importEncrypted
        ? /口令|解密|密码|明文|HTTPS/.test(msg)
        : /密码|明文|HTTPS/.test(msg);
      if (inModal) {
        const err = document.getElementById("backup-import-error");
        err.textContent = msg; err.hidden = false;
        panel.hidden = true;
        return;
      }
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(msg)}</span></div>`;
      this.reset();
    }
  },
  /** 导入后跟踪额度补齐进度：轮询到没有缺失账号为止，期间在结果面板显示进度。 */
  async trackQuota(imported) {
    if (!document.getElementById("tree")) return;   // 非账号管理页不跟踪
    const panel = document.getElementById("backup-result");
    const tip = document.createElement("div");
    tip.className = "backup-loading";
    tip.innerHTML = `<span class="spinner spinner-sm"></span> 正在查询新导入账号的额度…`;
    panel.appendChild(tip);

    // 显式触发一次缺失补齐，不受自动刷新防抖影响
    try { await api("/api/quota/refresh-missing", { method: "POST" }); } catch (e) {}

    const deadline = Date.now() + 300000;
    let lastPending = -1;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 2500));
      try {
        const res = await api("/api/quota");
        const accounts = res.accounts || [];
        const pending = accounts.filter((a) => !a.quota).length;
        if (pending !== lastPending) {
          lastPending = pending;
          tip.innerHTML = pending
            ? `<span class="spinner spinner-sm"></span> 正在查询额度…剩余 <b>${pending}</b> 个账号待完成`
            : `<span class="spinner spinner-sm"></span> 额度查询完成`;
        }
        Quota.accounts = accounts;
        Quota.renderSummary(res.summary);
        if (!pending) break;
      } catch (e) { /* 网络抖动忽略 */ }
    }
    tip.remove();
    await Tree.load();
  },
  /** 清理孤儿账号：平台已不受支持、因而不在账号管理树下的历史账号。 */
  async cleanOrphans(btn) {
    const panel = document.getElementById("backup-result");
    // 先预览：让用户在确认前看到到底会删掉什么
    let preview;
    try {
      preview = await api("/api/backup/orphans");
    } catch (e) {
      panel.hidden = false;
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(e.message)}</span></div>`;
      return;
    }
    if (!preview.count) {
      panel.hidden = false;
      panel.innerHTML = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>没有孤儿账号，无需清理。</span></div>`;
      toast("没有孤儿账号", "ok");
      return;
    }

    const detail = preview.platforms.map((p) =>
      `· ${p.platform}：${p.count} 个`).join("\n");
    const names = preview.platforms.flatMap((p) => p.names).slice(0, 10).join("、");
    if (!confirm(`⚠️ 将删除 ${preview.count} 个孤儿账号（所属平台已不受支持，不在账号管理树里）：\n\n${detail}\n${names}${preview.count > 10 ? " 等" : ""}\n\n这些账号的凭证与签到记录会一并删除，操作不可恢复。确定继续？`)) {
      return;
    }

    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 清理中…`; }
    panel.hidden = false;
    panel.innerHTML = `<div class="backup-loading"><span class="spinner spinner-sm"></span> 正在清理孤儿账号…</div>`;
    try {
      const res = await api("/api/backup/orphans/cleanup", {
        method: "POST", body: { confirm: true },
      });
      this.showOrphanResult(res);
      Tree.load();
      Quota.load();
      toast(`已清理 ${res.removed} 个孤儿账号`, "ok");
    } catch (e) {
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(e.message)}</span></div>`;
    } finally {
      if (btn) { btn.disabled = false; btn.innerHTML = old; }
    }
  },
  showOrphanResult(res) {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    if (!res.removed) {
      panel.innerHTML = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>没有孤儿账号，无需清理。</span></div>`;
      return;
    }
    let html = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>已清理 <strong>${res.removed}</strong> 个孤儿账号</span></div>`;
    html += `<div class="backup-skipped-title">清理明细（按平台）：</div>
      <ul class="backup-skipped">${res.platforms.map((p) => `
        <li><span class="backup-skip-name">${esc(p.platform)}</span>
          <span class="tag">${p.count} 个</span>
          <span class="muted">${esc(p.names.slice(0, 5).join("、"))}${p.names.length > 5 ? " 等" : ""}</span></li>`).join("")}</ul>`;
    panel.innerHTML = html;
  },
  showResult(res) {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    const parts = [`成功导入 <strong>${res.imported}</strong> 个账号`];
    if (res.groups_created) parts.push(`新建 <strong>${res.groups_created}</strong> 个分组`);
    if (res.settings_applied) parts.push("已同步签到时间设置");
    let html = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>${parts.join("，")}</span></div>`;
    const skipped = res.skipped || [];
    const errors = res.errors || [];
    if (skipped.length) {
      html += `<div class="backup-skipped-title">跳过 ${skipped.length} 项：</div>
        <ul class="backup-skipped">${skipped.map((s) => `
          <li><span class="backup-skip-name">${esc(s.name)}</span>
            <span class="tag">${esc(s.provider)}</span>
            <span class="muted">${esc(s.reason)}</span></li>`).join("")}</ul>`;
    }
    if (errors.length) {
      html += `<div class="backup-skipped-title">${errors.length} 个文件解析失败：</div>
        <ul class="backup-skipped">${errors.map((s) => `
          <li><span class="backup-skip-name">${esc(s.name || "(未命名)")}</span>
            <span class="muted">${esc(s.error)}</span></li>`).join("")}</ul>`;
    }
    if (!res.imported && !skipped.length && !errors.length) {
      html += `<div class="muted" style="margin-top:8px">文件中没有可导入的账号。</div>`;
    }
    panel.innerHTML = html;
    if (res.imported) toast(`导入完成：${res.imported} 个账号`, "ok");
    else toast("未导入任何账号", "err");
  },
};

/* ---------- 额度总览（整合进账号管理页） ---------- */
const Quota = {
  accounts: [],        // 最近一次 /api/quota 返回的账号列表
  _autoPulled: false,  // 本次会话是否已尝试过自动刷新
  refreshing: false,   // 是否有全量刷新在进行（决定总览的「刷新中」外观）
  async load() {
    const summaryEl = document.getElementById("quota-summary");
    if (!summaryEl) return null;
    try {
      const res = await api("/api/quota");
      this.accounts = res.accounts || [];
      this.renderSummary(res.summary);
      return res;
    } catch (e) {
      summaryEl.innerHTML = `<div class="quota-stat stat-total"><div class="stat-bg">${svgIcon("stat-points")}</div><div class="quota-stat-label">可用总积分</div><div class="quota-stat-value quota-stat-value-sm">${esc(e.message)}</div></div>`;
      return null;
    }
  },
  /** 总览的「刷新中」外观：整块加个类，某个正在查询的账号所在平台块转圈。 */
  setRefreshing(on) {
    this.refreshing = on;
    const el = document.getElementById("quota-summary");
    if (el) el.classList.toggle("is-refreshing", on);
  },
  renderSummary(s) {
    const el = document.getElementById("quota-summary");
    if (!el || !s) return;
    const traeSplit = s.general || s.work
      ? `<div class="quota-stat-sub">通用 ${fmtCredits(s.general)} · Work ${fmtCredits(s.work)}</div>` : "";
    const warn = [];
    if (s.expired_count) warn.push(`${s.expired_count} 个账号登录失效`);
    if (s.unlimited_count) warn.push(`${s.unlimited_count} 个企业账号不限量`);
    /* 水印字形（stat-*）优先：它带平台配色（.stat-<key> .stat-bg 上色），
       logo 图只给没有字形的项目（raccoon/autoclaw/qoder——CSS 对它们的
       .stat-logo 有尺寸约束）。两者都用会把 trae/zcode 的无约束 svg 撑爆卡片。
       插件平台（Magpie / WASM）的 glyph 只是通用占位（sparkle / cpu），
       有插件品牌图时优先用图，避免所有三方平台统计块长得一模一样。 */
    const pluginRuntime = (key) => platformMeta(key)?.extra?.pluginRuntime || "";
    const statIcon = (key, kind) => {
      const logo = kind === "bg"
        ? (STAT_LOGO[key] || PLATFORM_LOGO[key])
        : PLATFORM_LOGO[key];
      const glyph = PLATFORM_GLYPH[key];
      if (glyph && !(pluginRuntime(key) && logo)) return svgIcon(glyph);
      if (logo) {
        return `<img${kind === "label" ? ' class="stat-logo"' : ""} src="${logo}" alt="">`;
      }
      return svgIcon(kind === "bg" ? "stat-points" : "coins");
    };
    const iconBg = (key) => statIcon(key, "bg");
    const iconLabel = (key) => statIcon(key, "label");
    // 固定平台卡片按 manifest 顺序逐平台渲染（各平台独立一张，不合并）
    const fixedCards = [];
    for (const p of PLATFORM_META_LIST) {
      if (isCustomPlatform(p.key) || !p.hasCheckin) continue;
      const value = Number(s.by_platform?.[p.key] ?? 0) || 0;
      let sub = "";
      if (p.extra?.quotaSplit && (s.general || s.work)) {
        sub = `<div class="quota-stat-sub">通用 ${fmtCredits(s.general)} · Work ${fmtCredits(s.work)}</div>`;
      }
      if (p.extra?.quotaTokenSub && s.zcode_tokens !== undefined) {
        sub = `<div class="quota-stat-sub" title="${esc(ZCODE_UNIT_HINT)}">token：${fmtCredits(s.zcode_tokens)}</div>`;
      }
      fixedCards.push(`
      <div class="quota-stat stat-${p.key}">
        <div class="stat-bg">${iconBg(p.key)}</div>
        <div class="quota-stat-label">${iconLabel(p.key)} ${esc(p.label)}</div>
        <div class="quota-stat-value">${fmtCredits(value)}</div>
        ${sub}
      </div>`);
    }
    el.innerHTML = `
      <div class="quota-stat stat-total">
        <div class="stat-bg">${svgIcon("stat-points")}</div>
        <div class="quota-stat-label">${svgIcon("coins")} 可用总积分</div>
        <div class="quota-stat-value">${fmtCredits(s.total)}</div>
      </div>
      ${fixedCards.join("")}
      ${(Object.entries(s.custom || {})).map(([pid, c]) => `
      <div class="quota-stat stat-custom">
        <div class="stat-bg"><img src="/api/providers/${encodeURIComponent(pid)}/icon" alt="" onerror="this.style.display='none'"></div>
        <div class="quota-stat-label"><img class="stat-logo" src="/api/providers/${encodeURIComponent(pid)}/icon" alt="" onerror="this.style.display='none'"> ${esc(c.label || pid)}</div>
        <div class="quota-stat-value">${fmtCredits(c.credits)}</div>
      </div>`).join("")}
      <div class="quota-stat stat-expire">
        <div class="stat-bg">${svgIcon("stat-expire")}</div>
        <div class="quota-stat-label">${svgIcon("stat-expire")} 最近到期</div>
        <div class="quota-stat-value quota-stat-value-sm">${fmtDateTime(s.earliest_expire)}</div>
        ${warn.length ? `<div class="quota-stat-sub warn">${esc(warn.join(" · "))}</div>` : ""}
      </div>`;
  },
  /** 每次进入账号管理页自动拉取最新额度：
   *  快照距今超过 _FRESH_MS，或存在从未查询的账号时，后台刷新并轮询到结果后重绘，
   *  保证页面展示的是最新剩余而非旧缓存。 */
  _FRESH_MS: 120_000,
  async autoPull() {
    if (this._autoPulled) return;
    this._autoPulled = true;
    const tsList = this.accounts.filter((a) => a.quota_updated_at)
      .map((a) => a.quota_updated_at);
    const newest = tsList.length ? Math.max(...tsList) : 0;
    const now = Date.now() / 1000;
    const hasMissing = this.accounts.length > 0 && tsList.length !== this.accounts.length;
    if (!hasMissing && now - newest <= this._FRESH_MS / 1000) return; // 数据足够新
    // 进入「刷新中」：总览块立刻给出反馈，不必等第一个 3s 轮询回来
    this.setRefreshing(true);
    Tree.markAllRefreshing(true);
    try {
      await api("/api/quota/refresh", { method: "POST" });
    } catch (e) { /* 已有刷新在执行（409）或网络抖动：继续轮询等待 */ }
    this.pollUntilDone();
  },
  async pollUntilDone() {
    const deadline = Date.now() + 180000;
    try {
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 3000));
        try {
          const st = await api("/api/quota/status");
          const res = await this.load();
          if (!(st.refreshing || []).length) {
            if (res) Tree.load();
            return;
          }
        } catch (e) { /* 网络抖动忽略 */ }
      }
      await this.load();
      Tree.load();
    } finally {
      // 退出刷新态：无论正常结束、超时还是异常，都不该一直转圈
      this.setRefreshing(false);
      Tree.markAllRefreshing(false);
    }
  },
};

/* ---------- API Key 管理 ---------- */
const ApiKeys = {
  list: [],
  createdKey: "",
  async load() {
    const body = document.getElementById("apikey-body");
    try {
      const res = await api("/api/apikeys");
      this.list = res.keys;
      // 无表格容器（如聚合路由页）：只存数据供在线测试台的 Key 下拉框使用，不渲染
      if (!body) return;
      if (!res.keys.length) {
        body.innerHTML = `<tr><td colspan="6" class="empty">还没有 API Key，点击右上角新建。</td></tr>`;
        return;
      }
      body.innerHTML = res.keys.map((k) => {
        const short = k.key.length > 16 ? `${k.key.slice(0, 11)}…${k.key.slice(-4)}` : k.key;
        return `
        <tr>
          <td><span class="users-name">${esc(k.name)}</span></td>
          <td><code class="apikey-code" title="${esc(k.key)}">${esc(short)}</code>
              <button class="icon-btn" title="复制" data-copykey="${esc(k.key)}">${svgIcon("copy")}</button></td>
          <td class="muted">${k.request_count || 0}</td>
          <td class="muted">${k.last_used_at ? fmtTime(k.last_used_at) : "—"}</td>
          <td>${k.enabled ? '<span class="tag ok">启用</span>' : '<span class="tag">停用</span>'}</td>
          <td class="td-actions">
            <button class="icon-btn" title="${k.enabled ? "停用" : "启用"}" data-togglekey="${k.id}" data-enabled="${k.enabled}">${svgIcon(k.enabled ? "pause" : "power")}</button>
            <button class="icon-btn danger" title="删除" data-delkey="${k.id}">${svgIcon("trash")}</button>
          </td>
        </tr>`;
      }).join("");
      this.bind();
    } catch (e) {
      body.innerHTML = `<tr><td colspan="6" class="empty">${esc(e.message)}</td></tr>`;
    }
  },
  bind() {
    const body = document.getElementById("apikey-body");
    body.querySelectorAll("[data-copykey]").forEach((el) => {
      el.onclick = () => navigator.clipboard.writeText(el.dataset.copykey)
        .then(() => toast("已复制 Key", "ok")).catch(() => toast("复制失败", "err"));
    });
    body.querySelectorAll("[data-togglekey]").forEach((el) => {
      el.onclick = async () => {
        try {
          await api(`/api/apikeys/${el.dataset.togglekey}`, {
            method: "PATCH", body: { enabled: el.dataset.enabled !== "true" } });
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    body.querySelectorAll("[data-delkey]").forEach((el) => {
      el.onclick = async () => {
        if (!confirm("确定删除该 API Key？使用该 Key 的调用将立即失效。")) return;
        try { await api(`/api/apikeys/${el.dataset.delkey}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
  },
  openCreate() {
    this.createdKey = "";
    document.getElementById("apikey-name").value = "";
    document.getElementById("apikey-custom").value = "";
    document.getElementById("apikey-created").hidden = true;
    document.getElementById("apikey-modal-title").textContent = "新建 API Key";
    document.getElementById("modal-apikey").hidden = false;
  },
  closeModal() { document.getElementById("modal-apikey").hidden = true; },
  async save() {
    const name = document.getElementById("apikey-name").value.trim();
    if (!name) { toast("请填写名称", "err"); return; }
    const custom = document.getElementById("apikey-custom").value.trim();
    if (custom && !/^sk-[A-Za-z0-9_-]{8,64}$/.test(custom)) {
      toast("自定义 Key 需以 sk- 开头，后缀为 8~64 位字母、数字、_ 或 -", "err");
      return;
    }
    try {
      const res = await api("/api/apikeys", {
        method: "POST", body: custom ? { name, key: custom } : { name } });
      this.createdKey = res.key.key;
      document.getElementById("apikey-value-text").textContent = this.createdKey;
      document.getElementById("apikey-created").hidden = false;
      document.getElementById("apikey-modal-title").textContent = "创建成功";
      toast("API Key 已创建", "ok");
      this.load();
    } catch (e) { toast(e.message, "err"); }
  },
  copyCreated() {
    navigator.clipboard.writeText(this.createdKey)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
};

