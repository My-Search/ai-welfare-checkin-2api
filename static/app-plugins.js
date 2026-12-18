/* AI福利自动签到系统 前端逻辑：自定义提供商 + 插件中心 / 插件市场 / Magpie 运行时。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- 自定义提供商管理（新建 / 编辑 / 删除） ---------- */
const ProviderModal = {
  /** 编辑目标：null = 新建；custom:<id> = 编辑该提供商 */
  editing: null,
  providers: [],
  open() {
    this.editing = null;
    const row = document.getElementById("provider-icon-row");
    if (row) row.hidden = true;
    // 初始 API Key 批量添加仅创建模式提供（编辑模式请用「添加账号」）
    const keysRow = document.getElementById("provider-initial-keys-row");
    if (keysRow) keysRow.hidden = false;
    document.getElementById("provider-title").textContent = "添加自定义提供商";
    document.getElementById("provider-name").value = "";
    document.getElementById("provider-base-url").value = "";
    document.getElementById("provider-slug").value = "";
    document.getElementById("provider-static-models").value = "";
    document.getElementById("provider-initial-keys").value = "";
    document.getElementById("provider-slug-hint").textContent =
      "选填：客户端用「前缀/模型」指定该提供商的模型（如 myrelay/gpt-x），留空按名称自动生成";
    document.getElementById("modal-provider").hidden = false;
  },
  async edit(platform) {
    try {
      const res = await api("/api/providers");
      this.providers = res.providers || [];
    } catch (e) { toast(e.message, "err"); return; }
    const pid = String(platform).split(":")[1];
    const p = this.providers.find((x) => x.id === pid);
    if (!p) { toast("提供商不存在", "err"); return; }
    this.editing = p;
    const row = document.getElementById("provider-icon-row");
    if (row) row.hidden = false;
    const keysRow = document.getElementById("provider-initial-keys-row");
    if (keysRow) keysRow.hidden = true;
    const preview = document.getElementById("provider-icon-preview");
    if (preview) {
      preview.style.display = "";
      preview.src = `/api/providers/${encodeURIComponent(pid)}/icon?v=${Date.now()}`;
      preview.dataset.pid = pid;
    }
    document.getElementById("provider-title").textContent = "编辑自定义提供商";
    document.getElementById("provider-name").value = p.name || "";
    document.getElementById("provider-base-url").value = p.baseUrl || "";
    document.getElementById("provider-slug").value = p.slug || "";
    document.getElementById("provider-static-models").value = (p.staticModels || []).join("\n");
    document.getElementById("provider-slug-hint").textContent =
      `当前前缀：${p.slug}（修改后客户端需改用新前缀）`;
    document.getElementById("modal-provider").hidden = false;
  },
  close() {
    document.getElementById("modal-provider").hidden = true;
    this.editing = null;
  },
  async save() {
    const name = document.getElementById("provider-name").value.trim();
    const baseUrl = document.getElementById("provider-base-url").value.trim();
    const slug = document.getElementById("provider-slug").value.trim();
    const staticModels = document.getElementById("provider-static-models").value;
    const initialKeys = document.getElementById("provider-initial-keys")?.value || "";
    if (!name) { toast("请填写提供商名称", "err"); return; }
    if (!baseUrl) { toast("请填写 baseUrl", "err"); return; }
    try {
      if (this.editing) {
        await api(`/api/providers/${this.editing.id}`, {
          method: "PATCH",
          body: { name, baseUrl, slug: slug || undefined, staticModels },
        });
        toast("提供商已更新", "ok");
      } else {
        const res = await api("/api/providers", {
          method: "POST",
          body: { name, baseUrl, slug: slug || undefined, staticModels, initialKeys },
        });
        const acc = res.accounts || { created: 0, failed: [] };
        if (acc.created > 0 && !acc.failed.length) {
          toast(`提供商已创建，并添加 ${acc.created} 个账号`, "ok");
        } else if (acc.created > 0 && acc.failed.length) {
          toast(`提供商已创建：${acc.created} 个账号添加成功，`
                + `${acc.failed.length} 个 Key 校验失败已跳过（${acc.failed.map((f) => f.key).join("、")}）`,
                "warn");
        } else if (acc.failed.length) {
          toast(`提供商已创建，但 ${acc.failed.length} 个 Key 校验失败未添加`, "warn");
        } else {
          toast("提供商已创建，可在其根目录下添加 API Key 账号", "ok");
        }
      }
      this.close();
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
  async refreshIcon() {
    const preview = document.getElementById("provider-icon-preview");
    if (!preview || !preview.dataset.pid) return;
    const pid = preview.dataset.pid;
    try {
      const res = await api(`/api/providers/${pid}/refresh-icon`, { method: "POST" });
      if (res.ok) {
        preview.style.display = "";
        preview.src = `/api/providers/${pid}/icon?v=${Date.now()}`;
        toast("图标已更新", "ok");
      } else {
        toast("上游没有可识别的图标（favicon）", "err");
      }
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 插件中心：Tab 分区 ---------- */
const PluginTabs = {
  key: "plugins-tab",
  tabs: ["market", "installed", "runtime"],
  init() {
    const tabs = this.tabs;
    let saved = "market";
    try {
      const hash = (location.hash || "").replace(/^#/, "");
      saved = tabs.includes(hash) ? hash : (localStorage.getItem(this.key) || "market");
    } catch (e) {}
    this.switch(saved, false);
  },
  switch(tabId, save = true) {
    const tabs = this.tabs;
    if (!tabs.includes(tabId)) tabId = "market";
    const pane = document.getElementById(`plugin-tab-pane-${tabId}`);
    if (!pane) return;
    document.querySelectorAll(".plugin-tabs-bar .settings-tab-btn").forEach((btn) => {
      const active = btn.dataset.pluginTab === tabId;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".plugin-tab-pane").forEach((p) => {
      const active = p.id === `plugin-tab-pane-${tabId}`;
      p.hidden = !active;
      p.classList.toggle("active", active);
    });
    if (save) {
      try { localStorage.setItem(this.key, tabId); } catch (e) {}
      try { history.replaceState(null, "", `#${tabId}`); } catch (e) {}
    }
    if (tabId === "runtime" && typeof PluginMarket !== "undefined") {
      PluginMarket.loadProviders().catch(() => {});
    }
    if (tabId === "installed" && typeof PluginMarket !== "undefined") {
      PluginMarket.renderInstalled();
    }
  },
  count(tabId, text, tone = "") {
    const el = document.getElementById(`plugin-tab-${tabId}-count`);
    if (!el) return;
    el.textContent = text || "";
    el.classList.toggle("is-ok", tone === "ok");
    el.classList.toggle("is-warn", tone === "warn");
  },
};

/* ---------- 插件中心（平台安装/卸载） ----------
 * 平台 = 插件：默认不安装，在设置页按需启用；安装状态全局生效。
 * 外部插件（本地压缩包 / GitHub 安装）额外支持从插件目录装新包，卸载即删目录。
 */
const PlatformCenter = {
  plugins: [],   // /center 返回的清单缓存：toggle 时判断 external / managed
  async load() {
    // 「已安装」列表由 PluginMarket 统一渲染；这里只维护平台动作需要的缓存。
    try {
      const res = await api("/api/platforms/center");
      this.plugins = res.plugins || [];
    } catch (e) { /* 保留旧缓存；平台动作本身仍会由后端校验 */ }
  },
  async toggle(key, installing, force = false) {
    const plugin = (this.plugins || []).find((p) => p.key === key);
    if (plugin?.managed) {
      toast("该平台由插件市场管理，请在「插件中心 → 插件市场」里启停/卸载", "err");
      this.gotoMarket();
      return;
    }
    if (!installing && !force) {
      const ext = (this.plugins || []).some((p) => p.key === key && p.external);
      const tip = ext
        ? `卸载将删除插件文件（data/plugins/${key}），平台树/反代入口随之隐藏；账号数据保留，重新安装同名插件即恢复。确定卸载 ${key} 吗？`
        : `卸载后该平台的树/反代入口将隐藏（账号数据保留，重新安装即恢复）。确定卸载 ${key} 吗？`;
      if (!confirm(tip)) return;
    }
    try {
      await api(`/api/platforms/center/${encodeURIComponent(key)}/` +
                (installing ? "install" : "uninstall"),
                { method: "POST", body: { force } });
      toast(installing ? "插件已安装" : "插件已卸载", "ok");
      // 平台清单是页面级缓存：刷新让树/额度卡/添加入口同步
      setTimeout(() => location.reload(), 600);
    } catch (e) {
      // 有账号时给出强制卸载选项：一并删除该平台全部账号（含签到记录）
      if (String(e.message).includes("账号") && confirm(
            `${e.message}

点「确定」将一并删除这些账号（含签到记录），强制卸载。`)) {
        return this.toggle(key, installing, true);
      }
      toast(e.message, "err");
    }
  },
  gotoMarket() {
    PluginTabs.switch("market");
    setTimeout(() => {
      const card = document.querySelector(".market-card");
      if (!card) return;
      card.scrollIntoView({ behavior: "smooth", block: "start" });
      card.classList.add("is-flash");
      setTimeout(() => card.classList.remove("is-flash"), 1600);
    }, 30);
  },
  /* 本地压缩包安装：隐藏 file input + 按钮代点（与备份导入同款模式） */
  pickZip() { document.getElementById("plugin-zip-file")?.click(); },
  async onZip(input) {
    const f = input.files && input.files[0];
    input.value = "";
    if (!f) return;
    if (f.size > 20 * 1024 * 1024) { toast("压缩包超过 20MB 上限", "err"); return; }
    const form = new FormData();
    form.append("zip_file", f);
    toast("正在安装插件…");
    try {
      const res = await api("/api/platforms/center/install-zip", { method: "POST", form });
      toast(`插件 ${res.key} 已安装并启用`, "ok");
      setTimeout(() => location.reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  },
  /* GitHub 仓库 / zip 直链安装（弹窗） */
  openGithub() {
    const m = document.getElementById("modal-plugin-github");
    if (!m) return;
    m.hidden = false;
    document.getElementById("plugin-github-url").value = "";
    document.getElementById("plugin-github-error").hidden = true;
  },
  closeGithub() {
    const m = document.getElementById("modal-plugin-github");
    if (m) m.hidden = true;
  },
  async submitGithub() {
    const url = document.getElementById("plugin-github-url").value.trim();
    const err = document.getElementById("plugin-github-error");
    err.hidden = true;
    if (!url) { err.textContent = "请填写 GitHub 仓库地址或 zip 直链"; err.hidden = false; return; }
    try {
      const res = await api("/api/platforms/center/install-github",
                            { method: "POST", body: { url } });
      this.closeGithub();
      toast(`插件 ${res.key} 已安装并启用`, "ok");
      setTimeout(() => location.reload(), 600);
    } catch (e) { err.textContent = e.message; err.hidden = false; }
  },
};

/* ---------- 插件市场（统一目录 + Magpie 运行时） ---------- */
const PluginMarket = {
  data: null,
  entries: [],
  filtered: [],
  providers: [],
  _providersLoading: false,
  runtime: null,
  shown: 40,
  detailId: "",
  authProvider: null,
  authMethods: [],
  authFlowTimer: null,
  authFlowId: "",
  installedTabKey: "plugins-installed-tab",
  installedTabs: ["native-python", "magpie"],
  _installedTab: "",

  async load(force = false) {
    const list = document.getElementById("plugin-market-list");
    if (!list) return;
    // 搜索框只是纯前端过滤，不是表单：避免浏览器把保存的用户名/个人资料
    // 自动填进来（首次进入清空一次；之后刷新目录保留用户已输入的关键词）。
    if (!this._queryInit) {
      this._queryInit = true;
      const q = document.getElementById("market-search");
      if (q) q.value = "";
    }
    list.innerHTML = `<div class="muted market-loading">正在加载目录…（首次抓取远程索引可能需要几秒）</div>`;
    try {
      const res = await api(`/api/plugin-market/entries?refresh=${force ? 1 : 0}`);
      this.data = res;
      this.entries = res.entries || [];
      const counts = res.counts || {};
      const installedCount = this.entries.filter((e) => e.installed).length;
      this.data.counts = {
        ...counts,
        total: this.entries.length,
        installed: installedCount,
      };
      this.runtimes = res.runtimes || {};
      this.renderSummary();
      PluginTabs.count("installed", String(installedCount));
      this.applyFilter();
      this.renderInstalled();
      this.renderRuntime();
      this.loadProviders().catch(() => {});
    } catch (e) {
      list.innerHTML = `<div class="notice notice-error">目录加载失败：${esc(e.message)}</div>`;
      const installed = document.getElementById("installed-plugin-list");
      if (installed) installed.innerHTML =
        `<div class="notice notice-error">已安装列表加载失败：${esc(e.message)}</div>`;
    }
  },

  /** 市场图标：支持远程 URL、data URI、/static 与平台 logo 文件名。 */
  iconMarkup(value, fallback = "folder") {
    const src = assetIconSrc(value);
    if (src) {
      if (isMonoIcon(src)) return monoIconMarkup(src, "market-icon-img");
      return `<img class="market-icon-img" src="${esc(src)}" alt="" loading="lazy"
        onerror="marketIconFallback(this, '${esc(fallback)}')">`;
    }
    return `<span class="market-icon-glyph">${svgIcon(fallback)}</span>`;
  },

  applyFilter() {
    const q = (document.getElementById("market-search")?.value || "").trim().toLowerCase();
    const source = document.getElementById("market-source")?.value || "";
    this.filtered = (this.entries || []).filter((e) => {
      if (source && e.source !== source) return false;
      if (!q) return true;
      return [e.id, e.name, e.title, e.description, (e.providers || []).join(" ")]
        .join(" ").toLowerCase().includes(q);
    });
    this.shown = 40;
    this.renderSummary();
    this.renderList();
  },

  more() {
    this.shown += 60;
    this.renderList();
  },

  renderSummary() {
    const el = document.getElementById("market-summary");
    if (!el) return;
    const c = this.data?.counts || {};
    const rs = this.runtimes || this.data?.runtimes || {};
    const total = c.total || 0;
    const shown = (this.filtered || []).length;
    const labels = { magpie: "Magpie" };
    const states = Object.entries(rs).map(([key, rt]) =>
      `<span class="tag ${rt?.running ? "ok" : "warn"}">${esc(labels[key] || key)} ${rt?.running ? "运行中" : "未启动"}</span>`).join("");
    const anyRunning = Object.values(rs).some((rt) => rt?.running);
    el.innerHTML = `<span class="market-count">共 ${total} 个条目${shown !== total ? ` · 当前筛选 ${shown}` : ""} · 已安装 ${c.installed || 0}</span>
      ${states}<span class="muted">目录源：本仓库 / Magpie / GitHub</span>`;
    PluginTabs.count("market", total ? String(total) : "");
    PluginTabs.count("runtime", anyRunning ? "运行中" : "未启动", anyRunning ? "ok" : "warn");
    const warn = document.getElementById("market-warnings");
    if (!warn) return;
    const items = this.data?.warnings || [];
    warn.hidden = !items.length;
    warn.innerHTML = items.length
      ? `<strong>目录部分源刷新失败（已回退缓存）</strong><ul>${items.slice(0, 6).map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`
      : "";
  },

  renderList() {
    const list = document.getElementById("plugin-market-list");
    if (!list) return;
    const rows = (this.filtered || []).slice(0, this.shown);
    if (!rows.length) {
      list.innerHTML = `<div class="empty-market muted">没有匹配的插件。可以换关键词或来源筛选。</div>`;
    } else {
      list.innerHTML = rows.map((e) => this.renderRow(e)).join("");
    }
    const btn = document.getElementById("market-more-btn");
    if (btn) {
      btn.hidden = (this.filtered || []).length <= this.shown;
      btn.textContent = `显示更多（还剩 ${Math.max(0, (this.filtered || []).length - this.shown)} 个）`;
    }
  },

  /** 已安装页的二级来源 tab：本仓库 / Magpie */
  installedTabId() {
    if (this.installedTabs.includes(this._installedTab)) return this._installedTab;
    try {
      const saved = localStorage.getItem(this.installedTabKey);
      return this.installedTabs.includes(saved) ? saved : "native-python";
    } catch (e) {
      return "native-python";
    }
  },

  switchInstalled(tabId, save = true) {
    if (!this.installedTabs.includes(tabId)) tabId = "native-python";
    this._installedTab = tabId;
    if (save) {
      try { localStorage.setItem(this.installedTabKey, tabId); } catch (e) {}
    }
    this.renderInstalled();
  },

  renderInstalled() {
    const list = document.getElementById("installed-plugin-list");
    if (!list) return;
    const active = this.installedTabId();
    const installed = (this.entries || []).filter((e) => e.installed);
    const counts = { "native-python": 0, magpie: 0 };
    for (const e of installed) {
      if (counts[e.runtime] !== undefined) counts[e.runtime] += 1;
    }
    for (const key of this.installedTabs) {
      const el = document.getElementById(`installed-tab-${key}-count`);
      if (el) el.textContent = counts[key] ? String(counts[key]) : "";
    }
    document.querySelectorAll(".installed-subtabs .installed-subtab-btn").forEach((btn) => {
      const on = btn.dataset.installedTab === active;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    const rows = installed.filter((e) => e.runtime === active);
    list.innerHTML = rows.length
      ? rows.map((e) => this.renderRow(e)).join("")
      : `<div class="empty-market muted">该来源还没有已安装的插件。可以到「插件市场」安装。</div>`;
  },

  renderRow(e) {
    const icon = this.iconMarkup(
      e.icon,
      e.runtime === "native-python" ? "folder" : "sparkle");
    const compatClass = e.compatibility === "full" ? "ok"
      : e.compatibility === "partial" ? "warn" : "muted";
    const tags = [
      `<span class="tag">${esc(e.publisherLabel || e.publisher)}</span>`,
      `<span class="tag">${esc(this.runtimeLabel(e.runtime))}</span>`,
      `<span class="tag ${compatClass}" title="${esc(e.compatibilityNote || "")}">${esc(e.compatibilityLabel || e.compatibility)}</span>`,
    ];
    if (e.installed) tags.unshift(`<span class="tag ok">已安装${e.updateAvailable ? " · 可更新" : ""}</span>`);
    if (e.installed && e.enabled === false) tags.push(`<span class="tag warn">已停用</span>`);
    const caps = (e.capabilityLabels || []).slice(0, 6)
      .map((c) => `<span class="chip">${esc(c)}</span>`).join("");
    const perms = e.permissionLabels || [];
    const risky = perms.filter((p) => p !== "访问上游网络");
    const permLine = perms.length
      ? `<div class="market-perms ${risky.length ? "warn" : ""}" title="${esc(perms.join("、"))}">
           ${svgIcon(risky.length ? "shield" : "lock")} 权限：${esc(perms.join("、"))}</div>`
      : "";
    return `<div class="market-row ${e.installed ? "installed" : ""}" data-id="${esc(e.id)}">
      <div class="market-icon">${icon}</div>
      <div class="market-main">
        <div class="market-name"><button class="link-btn" data-id="${esc(e.id)}"
          onclick="PluginMarket.openDetail(this.dataset.id)">${esc(e.title || e.name)}</button>${tags.join("")}</div>
        <div class="market-desc">${esc(shortText(e.description || "", 220))}</div>
        <div class="market-meta">
          <span>${esc(e.version || "—")}</span>
          ${e.providers?.length ? `<span>provider：${esc(e.providers.join("、"))}</span>` : ""}
          ${e.meta?.platformKeys?.length ? `<span>平台：${esc(e.meta.platformKeys.join("、"))}</span>` : ""}
          <span class="market-caps">${caps}</span>
        </div>
        ${permLine}
      </div>
      <div class="market-actions">${this.rowActions(e)}</div>
    </div>`;
  },

  rowActions(e) {
    if (e.source === "native") {
      if (e.installed) {
        return `<button class="btn btn-ghost btn-sm" onclick="PlatformCenter.toggle('${esc(e.name)}', false)">${svgIcon("trash")} 卸载</button>`;
      }
      return `<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("plus")} 安装</button>`;
    }
    if (e.compatibility === "unsupported") {
      return `<button class="btn btn-ghost btn-sm" disabled title="${esc(e.compatibilityNote)}">不支持</button>`;
    }
    if (!e.installable && !e.installed) {
      return `<button class="btn btn-ghost btn-sm" disabled title="${esc(e.compatibilityNote)}">不可安装</button>`;
    }
    if (!e.installed) {
      return `<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("download")} 安装</button>`;
    }
    const buttons = [];
    if (e.updateAvailable && e.installable) {
      buttons.push(`<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("refresh")} 更新</button>`);
    }
    buttons.push(`<button class="btn btn-ghost btn-sm" data-id="${esc(e.id)}" data-enabled="${e.enabled ? 1 : 0}"
      onclick="PluginMarket.toggle(this.dataset.id, this.dataset.enabled !== '1')">${e.enabled ? `${svgIcon("pause")} 停用` : `${svgIcon("play")} 启用`}</button>`);
    buttons.push(`<button class="btn btn-ghost btn-sm" data-id="${esc(e.id)}"
      onclick="PluginMarket.uninstall(this.dataset.id)">${svgIcon("trash")} 卸载</button>`);
    return buttons.join("");
  },

  runtimeLabel(runtime) {
    return runtime === "native-python" ? "Python 进程内"
      : runtime === "magpie" ? "Magpie sidecar" : runtime;
  },

  find(id) {
    return (this.entries || []).find((e) => e.id === id);
  },

  openDetail(id) {
    const e = this.find(id);
    if (!e) return;
    this.detailId = id;
    const modal = document.getElementById("modal-market-detail");
    const title = document.getElementById("market-detail-title");
    const body = document.getElementById("market-detail-body");
    if (!modal || !body) return;
    if (title) title.textContent = e.title || e.name;
    const repo = e.repository
      ? `<a class="link-btn" href="${esc(e.repository)}" target="_blank" rel="noopener">${svgIcon("external")} 仓库 / 主页</a>` : "";
    body.innerHTML = `
      <div class="market-detail-head">
        <div><strong>${esc(e.name)}</strong><span class="muted"> · ${esc(e.version || "—")}</span></div>
        <div class="market-detail-tags">${esc(e.publisherLabel || e.publisher)} · ${esc(this.runtimeLabel(e.runtime))}</div>
      </div>
      <p>${esc(e.description || "无描述")}</p>
      <div class="market-detail-grid">
        <div><span class="muted">兼容性</span><div>${esc(e.compatibilityLabel || e.compatibility)}</div></div>
        <div><span class="muted">来源</span><div>${esc(e.source)}</div></div>
        <div><span class="muted">provider</span><div>${esc((e.providers || []).join("、") || "—")}</div></div>
        <div><span class="muted">已安装版本</span><div>${esc(e.installedVersion || (e.installed ? "是" : "否"))}</div></div>
      </div>
      <div class="market-detail-note">${esc(e.compatibilityNote || "")}</div>
      <div class="market-detail-line"><span class="muted">能力</span>${(e.capabilityLabels || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("") || "—"}</div>
      <div class="market-detail-line"><span class="muted">权限</span>${(e.permissionLabels || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("") || "—"}</div>
      ${repo}
      ${e.meta?.readme ? `<pre class="market-readme">${esc(e.meta.readme)}</pre>` : ""}
      <div class="market-detail-footer">
        ${e.installed
          ? `<button class="btn btn-ghost" onclick="PluginMarket.closeDetail()">关闭</button>`
          : e.compatibility === "unsupported" || !e.installable
            ? `<span class="muted">当前不可本地安装</span><button class="btn btn-ghost" onclick="PluginMarket.closeDetail()">关闭</button>`
            : `<button class="btn btn-primary" data-id="${esc(e.id)}" onclick="PluginMarket.install(this.dataset.id)">安装</button>`}
      </div>`;
    modal.hidden = false;
  },

  closeDetail() {
    const modal = document.getElementById("modal-market-detail");
    if (modal) modal.hidden = true;
  },

  async install(id) {
    const e = this.find(id);
    if (!e) return;
    try {
      toast(e.source === "native" ? "正在安装平台插件…" : `正在安装 ${e.title || e.name}…`);
      await api("/api/plugin-market/install", { method: "POST", body: { id } });
      toast("安装完成", "ok");
      this.closeDetail();
      if (e.source === "native") {
        setTimeout(() => location.reload(), 600);
      } else {
        await this.refreshAfterChange();
      }
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /** 市场动作后热刷新：市场条目 + 平台清单 + 树 + 插件中心，无需整页重载。 */
  async refreshAfterChange() {
    await this.load();
    await refreshPlatformMeta();
    try { await PlatformCenter.load(); } catch (e) { /* 页面不在插件页时忽略 */ }
    try { await Tree.load(); } catch (e) { /* 同上 */ }
  },

  /** 卸载请求本身：被账号占用拒绝时，管理员确认后可连同账号强制卸载。
   *  失败原样抛出，提示与刷新交给调用方。 */
  async uninstallEntry(id) {
    const post = (force) => api("/api/plugin-market/uninstall",
      { method: "POST", body: { id, force } });
    try {
      return await post(false);
    } catch (err) {
      const forced = String(err.message).includes("账号") && confirm(
        `${err.message}

点「确定」将一并删除全部用户在这些平台下的账号（含签到记录），强制卸载。`);
      if (!forced) throw err;
      return post(true);
    }
  },

  async uninstall(id) {
    const e = this.find(id);
    if (!e) return;
    if (!confirm(`确定卸载 ${e.title || e.name}？它提供的平台会从账号树/反代中移除；若还有账号会拒绝，请先删除账号。`)) return;
    try {
      await this.uninstallEntry(id);
      toast("已卸载", "ok");
      await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /** 一键清理所有无账号插件：先预览候选清单，确认后批量卸载。 */
  async cleanupUnused() {
    let preview;
    try {
      preview = await api("/api/plugin-market/cleanup-unused",
        { method: "POST", body: { dryRun: true } });
    } catch (err) {
      toast(err.message, "err");
      return;
    }
    const candidates = preview.candidates || [];
    if (!candidates.length) {
      toast(`没有可清理的插件：${preview.kept || 0} 个已安装插件全部有账号在用。`, "ok");
      return;
    }
    const lines = candidates.map((c) => `· ${c.title}（${this.runtimeLabel(c.runtime)}）`);
    if (!confirm(`以下 ${candidates.length} 个插件没有任何账号，将被卸载：\n\n${lines.join("\n")}\n\n账号数据不受影响（它们本来就没有账号）。继续吗？`)) return;
    try {
      toast(`正在清理 ${candidates.length} 个插件…`);
      const result = await api("/api/plugin-market/cleanup-unused", { method: "POST", body: {} });
      const removed = result.removed || [];
      const failed = result.failed || [];
      if (removed.length) toast(`已清理 ${removed.length} 个无账号插件`, "ok");
      if (failed.length) toast(`${failed.length} 个清理失败：${failed.map((f) => f.title).join("、")}`, "err");
      if (!removed.length && !failed.length) toast("没有需要清理的插件", "ok");
      if (removed.length) await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  async toggle(id, enabled) {
    try {
      await api("/api/plugin-market/enable", { method: "POST", body: { id, enabled } });
      toast(enabled ? "已启用" : "已停用", "ok");
      await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /* ---- Magpie 运行时 ---- */
  renderRuntime() {
    const el = document.getElementById("magpie-runtime-body");
    if (!el) return;
    const r = (this.runtimes || {}).magpie || {};
    const state = r.running ? `<span class="tag ok">运行中</span>` : `<span class="tag warn">未启动</span>`;
    const avail = r.available ? `<span class="tag">${esc(r.bin || "")}</span>` : `<span class="tag err">未找到 Node/Bun</span>`;
    el.innerHTML = `
      <div class="runtime-line">${state}${avail}
        <span class="muted">端口 ${esc(r.port || "—")}</span>
        <span class="muted">插件 ${esc(r.plugins ?? 0)} · provider ${esc(r.providers ?? 0)}</span>
        ${r.error ? `<span class="err-text">${esc(r.error)}</span>` : ""}
        ${(r.errors || []).length ? `<span class="err-text" title="${esc((r.errors || []).join("\n"))}">${esc((r.errors || [])[0])}</span>` : ""}
      </div>
      <div class="runtime-hint muted">安装 Magpie provider 包后，每个 provider 会以
        <code>magpie-&lt;provider&gt;</code> 平台出现在账号树与「添加账号」；「鉴权」成功会自动
        创建/更新该 provider 的账号（也可点「建账号」用已有授权补建）。「接入反代」是
        可选的整栈入口，另建 <code>magpie-runtime</code> 自定义提供商。</div>`;
  },

  async runtimeStart() {
    try { await api("/api/plugin-market/magpie/start", { method: "POST", body: {} }); await this.loadProviders(); }
    catch (e) { toast(e.message, "err"); }
  },
  async runtimeReload() {
    try {
      toast("正在重载运行时…");
      await api("/api/plugin-market/magpie/reload", { method: "POST", body: {} });
      await this.loadProviders();
    } catch (e) { toast(e.message, "err"); }
  },
  async runtimeStop() {
    try { await api("/api/plugin-market/magpie/stop", { method: "POST", body: {} }); await this.loadProviders(); }
    catch (e) { toast(e.message, "err"); }
  },

  async loadProviders() {
    const box = document.getElementById("magpie-provider-list");
    if (!box) return;
    if (this._providersLoading) return;
    this._providersLoading = true;
    box.innerHTML = `<div class="muted market-loading">同步运行时…</div>`;
    try {
      const res = await api("/api/plugin-market/magpie/providers");
      this.providers = res.providers || [];
      this.runtimes = { ...(this.runtimes || {}), magpie: res.runtime || {} };
      const rs = this.runtimes || {};
      const anyRunning = Object.values(rs).some((rt) => rt?.running);
      PluginTabs.count("runtime", anyRunning ? "运行中" : "未启动", anyRunning ? "ok" : "warn");
      this.renderRuntime();
      this.renderProviders();
    } catch (e) {
      box.innerHTML = `<div class="notice notice-error">运行时不可用：${esc(e.message)}</div>`;
    } finally {
      this._providersLoading = false;
    }
  },

  renderProviders() {
    const box = document.getElementById("magpie-provider-list");
    if (!box) return;
    if (!this.providers.length) {
      box.innerHTML = `<div class="empty-market muted">还没有已启用的 Magpie provider。先在上面的市场里安装
        <code>@magpie-community/opencode-*-auth</code> 包并启用。</div>`;
      return;
    }
    box.innerHTML = this.providers.map((p) => {
      const caps = (p.capabilities || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("");
      const auth = p.auth?.configured
        ? `<span class="tag ok">已鉴权${p.auth.current?.accountId ? " · " + esc(p.auth.current.accountId) : ""}</span>`
        : `<span class="tag warn">未鉴权</span>`;
      const accounts = p.platform
        ? `<span class="tag ${Number(p.accounts || 0) > 0 ? "ok" : "warn"}">${Number(p.accounts || 0)} 账号</span>`
        : "";
      // 插件声明的开关（free_first 等）：直接放在行内，改完下次请求即生效。
      // 勾选状态 = 当前生效值（用户设过的用设过的，否则是插件声明的默认值），
      // 与插件在请求里读到的严格一致，不能自己猜默认值。
      const optionSwitches = (p.auth?.options || []).map((o) => {
        const on = o.on === true;
        const label = o.labels?.zh || o.label || o.key;
        const tip = o.descriptions?.zh || o.description || "";
        return `<label class="provider-switch" title="${esc(tip)}">
            <input type="checkbox" ${on ? "checked" : ""}
                   onchange="PluginMarket.setProviderOption('${esc(p.id)}','${esc(o.key)}',this.checked)">
            <span>${esc(label)}</span></label>`;
      }).join("");
      const icon = pluginRowIcon(p, "magpie");
      return `<div class="provider-row" data-provider="${esc(p.id)}">
        <div class="provider-main">
          <div class="provider-name">${icon}${esc(p.name)} <span class="tag">${esc(p.id)}</span>${auth}${accounts}</div>
          <div class="provider-meta">${caps}
            <span class="muted">静态模型 ${esc((p.models || []).length)} 个 · ${esc(p.npm || "未声明 npm")}</span></div>
          ${optionSwitches ? `<div class="provider-options">${optionSwitches}</div>` : ""}
        </div>
        <div class="provider-actions">
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.openAuth('${esc(p.id)}')">${svgIcon("key")} 鉴权</button>
          ${p.auth?.configured && p.platform ? `<button class="btn btn-primary btn-sm" onclick="PluginMarket.importAccount('${esc(p.id)}')">${svgIcon("user-plus")} 建账号</button>` : ""}
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerModels('${esc(p.id)}')">${svgIcon("list")} 模型</button>
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerCall('${esc(p.id)}', 'usage')">${svgIcon("gauge")} 用量</button>
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerCall('${esc(p.id)}', 'checkin')">${svgIcon("coins")} 签到</button>
        </div>
        <pre class="provider-output" id="provider-out-${esc(p.id)}" hidden></pre>
      </div>`;
    }).join("");
  },

  providerOutput(id, data) {
    const el = document.getElementById(`provider-out-${id}`);
    if (!el) return;
    el.hidden = false;
    el.textContent = JSON.stringify(data, null, 2).slice(0, 20000);
  },

  /** 切换插件声明的 provider 开关（如 ZCode 的 free_first）。 */
  async setProviderOption(providerId, key, value) {
    try {
      const res = await api(
        `/api/plugin-market/magpie/providers/${encodeURIComponent(providerId)}/options`,
        { method: "POST", body: { options: { [key]: Boolean(value) } } });
      // 用服务端回显的**生效值**校正 UI（未声明的 key 会被丢弃）
      const provider = this.providers.find((p) => p.id === providerId);
      if (provider) {
        const echoed = new Map((res?.declared || []).map((o) => [o.key, o]));
        for (const option of provider.auth?.options || []) {
          const current = echoed.get(option.key);
          if (current) option.on = current.on === true;
        }
      }
      toast(`${key} 已${value ? "开启" : "关闭"}`, "ok");
    } catch (e) {
      toast(`保存开关失败：${e.message}`, "err");
      this.renderProviders();
    }
  },

  async providerModels(id) {
    try { this.providerOutput(id, await api(`/api/plugin-market/magpie/models/${encodeURIComponent(id)}`)); }
    catch (e) { toast(e.message, "err"); }
  },

  async providerCall(id, kind) {
    try {
      toast(kind === "usage" ? "正在查询额度…" : "正在签到…");
      const res = await api(`/api/plugin-market/magpie/${kind}`,
        { method: "POST", body: { provider: id } });
      this.providerOutput(id, res.result ?? res);
    } catch (e) { toast(e.message, "err"); }
  },

  async connectMagpie() {
    try {
      toast("正在接入 Magpie 网关…");
      const res = await api("/api/plugin-market/magpie/connect", { method: "POST", body: {} });
      toast(`已接入自定义提供商 ${res.provider?.name || "Magpie Runtime"}（${res.providers?.join("、") || "无 provider"}）`, "ok");
      setTimeout(() => location.reload(), 900);
    } catch (e) { toast(e.message, "err"); }
  },

  /* ---- Magpie 鉴权 ---- */
  openAuth(providerId) {
    const provider = this.providers.find((p) => p.id === providerId);
    const modal = document.getElementById("modal-magpie-auth");
    if (!provider || !modal) return;
    this.authProvider = provider;
    this.authMethods = provider.auth?.methods || [];
    const title = document.getElementById("magpie-auth-title");
    if (title) title.textContent = `${provider.name} · 鉴权`;
    const sel = document.getElementById("magpie-auth-method");
    if (sel) {
      sel.innerHTML = this.authMethods.map((m) =>
        `<option value="${m.index}">${esc(m.label)}（${esc(m.type)}）</option>`).join("");
    }
    document.getElementById("magpie-auth-error").hidden = true;
    modal.hidden = false;
    this.authMethodChanged();
  },

  closeAuth() {
    if (this.authFlowTimer) clearInterval(this.authFlowTimer);
    this.authFlowTimer = null;
    this.authFlowId = "";
    const codeWrap = document.getElementById("magpie-auth-code-wrap");
    if (codeWrap) codeWrap.hidden = true;
    const modal = document.getElementById("modal-magpie-auth");
    if (modal) modal.hidden = true;
  },

  currentAuthMethod() {
    const sel = document.getElementById("magpie-auth-method");
    const index = Number(sel?.value ?? 0);
    return this.authMethods.find((m) => m.index === index) || this.authMethods[0] || null;
  },

  authMethodChanged() {
    const method = this.currentAuthMethod();
    const prompts = document.getElementById("magpie-auth-prompts");
    const keyWrap = document.getElementById("magpie-auth-key-wrap");
    const oauth = document.getElementById("magpie-auth-oauth");
    const flow = document.getElementById("magpie-auth-flow");
    if (flow) flow.textContent = "";
    const url = document.getElementById("magpie-auth-url");
    if (url) { url.href = "#"; url.style.display = "none"; }
    if (!method) {
      if (prompts) prompts.innerHTML = `<div class="notice notice-error">该 provider 没有可用的鉴权方式。</div>`;
      if (keyWrap) keyWrap.hidden = true;
      if (oauth) oauth.hidden = true;
      return;
    }
    if (prompts) {
      prompts.innerHTML = (method.prompts || []).map((p) => {
        const key = esc(p.key || "value");
        const label = esc(p.message || p.label || p.key);
        if (p.type === "select") {
          const opts = (p.options || []).map((o) =>
            `<option value="${esc(o.value ?? "")}">${esc(o.label ?? o.value ?? "")}</option>`).join("");
          return `<label class="field-label" style="margin-top:10px">${label}</label>
            <select class="input" data-key="${key}">${opts}</select>`;
        }
        if ((method.import || method.file?.field === p.key) && p.key === "key") {
          return `<label class="field-label" style="margin-top:10px">${label}</label>
            <textarea class="input" rows="4" data-key="${key}"
              placeholder="${esc(p.placeholder || "粘贴导出的 JSON / JWT.json 内容")}"></textarea>`;
        }
        return `<label class="field-label" style="margin-top:10px">${label}</label>
          <input class="input" data-key="${key}" placeholder="${esc(p.message || p.key)}">`;
      }).join("");
    }
    const isApi = method.type === "api";
    const needsKey = magpieNeedsKey(method);
    if (keyWrap) keyWrap.hidden = !needsKey;
    if (oauth) oauth.hidden = isApi;
    const fileWrap = document.getElementById("magpie-auth-file-wrap");
    const fileInput = document.getElementById("magpie-auth-file");
    if (method.file && fileInput) {
      fileInput.accept = method.file.accept || ".json,application/json";
      fileInput.dataset.field = method.file.field || "key";
      fileInput.dataset.max = String(method.file.maxBytes || 262144);
    }
    if (fileWrap) fileWrap.hidden = !method.file;
    const tip = document.getElementById("magpie-auth-method-tip");
    if (tip) {
      const notes = [];
      if (method.instructions) notes.push(String(method.instructions));
      if (method.localOnly) notes.push("这种方式读取的是运行 Magpie 那台机器上的本机客户端与回调端口，不是打开面板的这台电脑。服务器/容器部署请改用「粘贴 Token / 导入凭据」方式。");
      tip.textContent = notes.join("\n");
      tip.style.whiteSpace = "pre-line";
      tip.hidden = !notes.length;
    }
  },

  /** 选择凭据文件后读成文本填进对应输入框。 */
  readAuthFile(input) {
    const file = input && input.files && input.files[0];
    if (!file) return;
    const method = this.currentAuthMethod();
    const field = input.dataset.field || method?.file?.field || method?.prompts?.[0]?.key || "key";
    const max = Number(input.dataset.max || method?.file?.maxBytes || 262144);
    if (file.size > max) {
      toast(`文件太大（上限 ${Math.max(1, Math.round(max / 1024))} KB）`, "err");
      return;
    }
    file.text().then((text) => {
      const target = document.querySelector(`#magpie-auth-prompts [data-key="${field}"]`);
      if (!target) { toast("当前鉴权方式没有可粘贴的输入框", "err"); return; }
      target.value = text;
      toast(`已读取 ${file.name}`, "ok");
    }).catch((e) => toast(`读取文件失败：${e.message}`, "err"));
  },

  collectAuthInputs() {
    const out = {};
    document.querySelectorAll("#magpie-auth-prompts [data-key]").forEach((el) => {
      out[el.dataset.key] = el.value;
    });
    return out;
  },

  async submitAuth() {
    const provider = this.authProvider;
    const method = this.currentAuthMethod();
    const err = document.getElementById("magpie-auth-error");
    if (!provider || !method) return;
    const inputs = this.collectAuthInputs();
    for (const k of Object.keys(inputs)) inputs[k] = String(inputs[k] ?? "").trim();
    const apiKey = (document.getElementById("magpie-auth-key")?.value || "").trim();
    if (magpieNeedsKey(method) && !apiKey) {
      err.textContent = "请填写 API Key";
      err.hidden = false;
      return;
    }
    try {
      const res = await api("/api/plugin-market/magpie/auth/method", {
        method: "POST",
        body: { provider: provider.id, index: method.index, inputs, key: apiKey },
      });
      err.hidden = true;
      if (method.type === "api") {
        toast("鉴权已保存", "ok");
        await this.importAfterAuth(provider);
        this.closeAuth();
        await this.loadProviders();
        return;
      }
      const flowId = res.flowId;
      const link = document.getElementById("magpie-auth-url");
      if (res.url && link) { link.href = res.url; link.style.display = "inline-flex"; }
      const instructions = document.getElementById("magpie-auth-instructions");
      const baseInstr = res.instructions || "在浏览器完成登录后，本页会自动轮询结果。";
      // method=code（短信验证码 / 粘贴回调）：插件要用户输入才能完成；
      // method=auto 且授权页回调到本机回环端口（manualCallback）：远程/容器
      // 部署可粘贴浏览器最终地址，由服务端重放到插件本地监听端口。
      this.authFlowId = flowId;
      const codeWrap = document.getElementById("magpie-auth-code-wrap");
      const codeInput = document.getElementById("magpie-auth-code");
      const codeLabel = document.getElementById("magpie-auth-code-label");
      const isCode = String(res.method || "").toLowerCase() === "code" || !!res.acceptsCode;
      const ports = Array.isArray(res.loopbackPorts) ? res.loopbackPorts : [];
      const manual = !isCode && (!!res.manualCallback || ports.length > 0);
      const needsCode = isCode || manual;
      this.authManualCallback = manual;
      if (instructions) {
        instructions.textContent = manual
          ? `${baseInstr}\n若浏览器打不开 127.0.0.1 页面：复制浏览器地址栏完整地址粘贴到下方提交，由服务器本机重放给插件完成登录。`
          : baseInstr;
      }
      if (codeWrap) codeWrap.hidden = !needsCode;
      if (codeInput) {
        codeInput.value = "";
        codeInput.placeholder = manual && ports.length
          ? `浏览器地址栏里 127.0.0.1:${ports[0]}/callback?... 的完整地址`
          : "";
      }
      if (needsCode && codeLabel) {
        codeLabel.textContent = manual ? "服务器部署：粘贴浏览器回调地址" : "验证码 / 回调链接";
      }
      this.pollAuthFlow(provider.id, flowId);
    } catch (e) {
      err.textContent = e.message;
      err.hidden = false;
    }
  },

  /** 提交 method=code 的验证码 / 回调链接。 */
  async submitAuthCode() {
    const flowId = this.authFlowId;
    const input = document.getElementById("magpie-auth-code");
    const err = document.getElementById("magpie-auth-error");
    const code = (input?.value || "").trim();
    if (!flowId) return;
    if (!code) {
      if (err) { err.textContent = this.authManualCallback ? "请粘贴浏览器最终停留的完整回调地址" : "请填写验证码或回调链接"; err.hidden = false; }
      return;
    }
    try {
      const res = await api(
        `/api/plugin-market/magpie/oauth/${encodeURIComponent(flowId)}/code`,
        { method: "POST", body: { code } });
      if (err) err.hidden = true;
      if (res.status === "success") {
        if (this.authFlowTimer) clearInterval(this.authFlowTimer);
        this.authFlowTimer = null;
        toast("登录成功", "ok");
        const provider = this.authProvider;
        await this.importAfterAuth(provider || {});
        await this.loadProviders();
        setTimeout(() => this.closeAuth(), 800);
        return;
      }
      if (res.status === "failed") {
        if (err) { err.textContent = res.error || "授权未完成"; err.hidden = false; }
        return;
      }
      if (res.nextUrl) {
        const link = document.getElementById("magpie-auth-url");
        if (link) { link.href = res.nextUrl; link.style.display = "inline-flex"; }
        window.open(res.nextUrl, "_blank", "noopener");
        if (input) input.value = "";
        const box = document.getElementById("magpie-auth-flow");
        if (box) box.textContent = res.hint || "还需继续授权，请打开下一步授权页并回填新的回调地址。";
        return;
      }
      if (res.error) {
        if (err) { err.textContent = res.error; err.hidden = false; }
      } else if (res.hint) {
        const box = document.getElementById("magpie-auth-flow");
        if (box) box.textContent = res.hint;
      }
    } catch (e) {
      if (err) { err.textContent = e.message; err.hidden = false; }
    }
  },

  pollAuthFlow(providerId, flowId) {
    if (this.authFlowTimer) clearInterval(this.authFlowTimer);
    const box = document.getElementById("magpie-auth-flow");
    const tick = async () => {
      try {
        const res = await api(`/api/plugin-market/magpie/oauth/${encodeURIComponent(flowId)}`);
        if (box) box.textContent = `状态：${res.status}${res.error ? " · " + res.error : ""}`;
        if (res.status === "success") {
          clearInterval(this.authFlowTimer);
          this.authFlowTimer = null;
          toast("OAuth 登录成功", "ok");
          const provider = this.providers.find((p) => p.id === providerId);
          await this.importAfterAuth(provider || { id: providerId });
          await this.loadProviders();
          setTimeout(() => this.closeAuth(), 800);
        } else if (res.status === "failed") {
          clearInterval(this.authFlowTimer);
          this.authFlowTimer = null;
          const err = document.getElementById("magpie-auth-error");
          if (err) { err.textContent = res.error || "OAuth 未完成"; err.hidden = false; }
        }
      } catch (e) {
        if (box) box.textContent = `轮询失败：${e.message}`;
      }
    };
    tick();
    this.authFlowTimer = setInterval(tick, 2200);
  },

  /** 把 provider 已保存的鉴权直接落成账号（不重新登录）。 */
  async importAccount(providerId) {
    const p = (this.providers || []).find((x) => x.id === providerId) || {};
    if (!p.platform) {
      toast("该 provider 还没有映射平台，请先在插件市场启用对应插件", "err");
      return;
    }
    try {
      toast("正在用已授权凭证创建账号…");
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(p.platform)}/import-current`,
        { method: "POST", body: {} });
      toast(res.created ? `账号已创建：${res.uid}` : "已更新该账号的凭证", "ok");
      await Tree.load();
    } catch (e) {
      toast(`创建账号失败：${e.message}`, "err");
    }
  },

  /** 鉴权成功后的收尾：自动建/更新账号，避免「已鉴权但 0 账号」。 */
  async importAfterAuth(provider) {
    if (!provider?.platform) return;
    try {
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(provider.platform)}/import-current`,
        { method: "POST", body: {} });
      toast(res.created ? `已自动创建账号：${res.uid}` : "已更新该账号的凭证", "ok");
      await Tree.load();
    } catch (e) {
      toast(`鉴权已保存，但自动建账号失败：${e.message}`, "err");
    }
  },
};

