/* AI福利自动签到系统 前端逻辑 */
const PLATFORM_LABEL = { workbuddy: "WorkBuddy", trae: "Trae" };

/* ---------- 内联 SVG 图标 ---------- */
const ICONS = {
  "check-shield": '<path d="M12 2.5 4.5 5.5v5.2c0 4.9 3.2 8.6 7.5 10.8 4.3-2.2 7.5-5.9 7.5-10.8V5.5L12 2.5z"/><path d="m8.7 11.8 2.4 2.4 4.4-4.4"/>',
  user: '<circle cx="12" cy="8" r="3.6"/><path d="M4.8 20c.9-3.4 3.8-5.2 7.2-5.2s6.3 1.8 7.2 5.2"/>',
  users: '<circle cx="9.5" cy="8.5" r="3.2"/><path d="M3.5 19.5c.8-3 3.2-4.7 6-4.7s5.2 1.7 6 4.7"/><path d="M15.5 5.6a3.2 3.2 0 0 1 0 5.8"/><path d="M17.5 15.2c1.7.6 2.9 2 3.4 4.3"/>',
  "user-plus": '<circle cx="10" cy="8" r="3.4"/><path d="M3.8 19.6c.9-3.2 3.4-4.9 6.2-4.9 1.3 0 2.5.3 3.5 1"/><path d="M18.5 13.5v6M15.5 16.5h6"/>',
  folder: '<path d="M3.5 6.5c0-1.1.9-2 2-2h4l2 2.5h7c1.1 0 2 .9 2 2v8.5c0 1.1-.9 2-2 2h-13c-1.1 0-2-.9-2-2v-11z"/>',
  "folder-plus": '<path d="M3.5 6.5c0-1.1.9-2 2-2h4l2 2.5h7c1.1 0 2 .9 2 2v8.5c0 1.1-.9 2-2 2h-13c-1.1 0-2-.9-2-2v-11z"/><path d="M12 10.5v5M9.5 13h5"/>',
  trash: '<path d="M4.5 6.5h15"/><path d="M9 6.5V5c0-.8.7-1.5 1.5-1.5h3c.8 0 1.5.7 1.5 1.5v1.5"/><path d="M6.5 6.5 7.3 19c.1 1 .9 1.7 1.9 1.7h5.6c1 0 1.8-.7 1.9-1.7l.8-12.5"/><path d="M10 10.5v6M14 10.5v6"/>',
  play: '<path d="M7 5.2v13.6c0 .8.9 1.3 1.6.9l10.5-6.8c.6-.4.6-1.4 0-1.8L8.6 4.3c-.7-.4-1.6.1-1.6.9z"/>',
  pause: '<rect x="6.5" y="5" width="3.6" height="14" rx="1"/><rect x="13.9" y="5" width="3.6" height="14" rx="1"/>',
  power: '<path d="M12 3.5v8"/><path d="M6.8 6.8a7.3 7.3 0 1 0 10.4 0"/>',
  cog: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.04.04a2 2 0 1 1-2.83 2.83l-.04-.04a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.09A1.7 1.7 0 0 0 8.98 19.4a1.7 1.7 0 0 0-1.87.34l-.04.04a2 2 0 1 1-2.83-2.83l.04-.04a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 8.98a1.7 1.7 0 0 0-.34-1.87l-.04-.04a2 2 0 1 1 2.83-2.83l.04.04a1.7 1.7 0 0 0 1.87.34h.08A1.7 1.7 0 0 0 10 3.09V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1.03 1.56 1.7 1.7 0 0 0 1.87-.34l.04-.04a2 2 0 1 1 2.83 2.83l-.04.04a1.7 1.7 0 0 0-.34 1.87v.08a1.7 1.7 0 0 0 1.56 1.03H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51.88z"/>',
  list: '<path d="M8.5 6.5h12M8.5 12h12M8.5 17.5h12"/><circle cx="4.5" cy="6.5" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="17.5" r="1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20 11.5A8 8 0 0 0 6.3 6.3L4.5 8"/><path d="M4.5 4v4h4"/><path d="M4 12.5a8 8 0 0 0 13.7 5.2l1.8-1.7"/><path d="M19.5 20v-4h-4"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5.5 14.5c-1.1 0-2-.9-2-2v-7c0-1.1.9-2 2-2h7c1.1 0 2 .9 2 2"/>',
  "chevron-down": '<path d="m6.5 9.5 5.5 5.5 5.5-5.5"/>',
  "check-circle": '<circle cx="12" cy="12" r="8.5"/><path d="m8.5 12.2 2.4 2.4 4.6-4.8"/>',
  "x-circle": '<circle cx="12" cy="12" r="8.5"/><path d="m9.2 9.2 5.6 5.6M14.8 9.2l-5.6 5.6"/>',
  shield: '<path d="M12 2.5 4.5 5.5v5.2c0 4.9 3.2 8.6 7.5 10.8 4.3-2.2 7.5-5.9 7.5-10.8V5.5L12 2.5z"/>',
  pencil: '<path d="M14.5 5.5 18.5 9.5 8.5 19.5H4.5v-4L14.5 5.5z"/><path d="m13 7 4 4"/>',
  box: '<path d="M12 2.8 20.5 7v10L12 21.2 3.5 17V7L12 2.8z"/><path d="M3.7 7.2 12 11.5l8.3-4.3"/><path d="M12 11.5v9.5"/>',
  gauge: '<path d="M4 18a8 8 0 1 1 16 0"/><path d="m12 18 4.5-6.5"/><circle cx="12" cy="18" r="1.4"/>',
  coins: '<ellipse cx="9" cy="7" rx="5.5" ry="2.5"/><path d="M3.5 7v4c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5V7"/><path d="M3.5 11v4c0 1.4 2.5 2.5 5.5 2.5 1 0 2-.1 2.8-.4"/><ellipse cx="15.5" cy="15.5" rx="5" ry="2.3"/><path d="M10.5 15.5v4c0 1.3 2.2 2.3 5 2.3s5-1 5-2.3v-4"/>',
  server: '<rect x="3.5" y="4" width="17" height="6.5" rx="2"/><rect x="3.5" y="13.5" width="17" height="6.5" rx="2"/><path d="M7 7.2h.01M7 16.7h.01"/>',
  zap: '<path d="M13 2.5 5 13.5h6l-1 8 8-11h-6l1-8z"/>',
  sparkle: '<path d="M12 3.5c.7 3.9 2.6 5.8 6.5 6.5-3.9.7-5.8 2.6-6.5 6.5-.7-3.9-2.6-5.8-6.5-6.5 3.9-.7 5.8-2.6 6.5-6.5z"/><path d="M18.5 15.5c.3 1.7 1.1 2.5 2.8 2.8-1.7.3-2.5 1.1-2.8 2.8-.3-1.7-1.1-2.5-2.8-2.8 1.7-.3 2.5-1.1 2.8-2.8z"/>',
  key: '<circle cx="8" cy="15.5" r="4"/><path d="m10.8 12.7 8-8"/><path d="M16.5 7l2.5 2.5M14 9.5l2.5 2.5"/>',
};

/** 生成内联 SVG 图标 HTML */
function svgIcon(name, cls = "") {
  return `<svg class="icon ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;
}

/* ---------- 工具 ---------- */
async function api(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (resp.status === 302 || resp.redirected) { location.href = "/login"; throw new Error("未登录"); }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || data.error || `请求失败(${resp.status})`);
  return data;
}

function toast(msg, type = "") {
  const box = document.getElementById("toast-box");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.innerHTML = `${svgIcon(type === "err" ? "x-circle" : "check-circle")} <span></span>`;
  el.querySelector("span").textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------- 额度可视化工具 ---------- */
function fmtCredits(v) {
  const n = Number(v);
  if (!isFinite(n)) return "—";
  const rounded = Math.round(n * 100) / 100;
  return (rounded === 0 ? 0 : rounded).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function fmtDateTime(ts) {
  if (!ts) return "长期有效";
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime()) || d.getFullYear() >= 2099) return "长期有效";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 到期紧迫度分档（用于分段条颜色）。 */
function creditTone(expiresAt) {
  if (!expiresAt) return "safe";
  const days = (expiresAt - Date.now() / 1000) / 86400;
  if (days > 30) return "safe";
  if (days > 15) return "within30";
  if (days > 7) return "within15";
  if (days > 3) return "within7";
  if (days > 1) return "within3";
  return "within1";
}

function creditTip(seg) {
  const src = seg.source || "积分";
  const kind = seg.kind ? `（${seg.kind}）` : "";
  const exp = fmtDateTime(seg.expires_at);
  let extra = "";
  if (seg.expires_at) {
    const days = Math.max(0, Math.ceil((seg.expires_at - Date.now() / 1000) / 86400));
    extra = `（剩余 ${days} 天）`;
  }
  return `${src}${kind}\n剩余：${fmtCredits(seg.remaining)}\n到期：${exp}${extra}`;
}

/** 额度到期分布条：每段一个色块，宽度按剩余量占比。 */
function creditBarHtml(segments, fallback) {
  let list = (Array.isArray(segments) ? segments : []).filter((s) => s && Number(s.remaining) > 0);
  if (!list.length && Number(fallback) > 0) {
    list = [{ remaining: Number(fallback), source: "积分", expires_at: null }];
  }
  if (!list.length) return "";
  const total = list.reduce((sum, s) => sum + Math.max(0, Number(s.remaining) || 0), 0) || 1;
  const cells = list.map((seg) => {
    const amount = Math.max(0, Number(seg.remaining) || 0);
    const weight = Math.max(0.008, amount / total);
    const tip = esc(creditTip(seg)).replace(/"/g, "&quot;");
    return `<span class="credit-segment ${creditTone(seg.expires_at)}" data-tip="${tip}" style="flex:${weight.toFixed(4)} 1 0"></span>`;
  }).join("");
  return `<span class="credit-bar" role="img" aria-label="额度到期分布">${cells}</span>`;
}

/** 账号额度状态（用于树内联与额度页）。 */
function quotaState(q) {
  if (!q) return { cls: "off", text: "未查询", bar: "" };
  if (q.expired) return { cls: "expired", text: "登录已失效", bar: "" };
  if (q.unlimited) return { cls: "unlimited", text: "不限量", bar: "" };
  if (!q.ok) return { cls: "fail", text: "查询失败", bar: "" };
  const bar = creditBarHtml(q.segments, q.remaining);
  return { cls: "ok", text: `剩余 ${fmtCredits(q.remaining)}`, bar };
}

/** 账号额度详情 HTML（账号行展开面板）。 */
function quotaDetailHtml(a) {
  const q = a.quota;
  const updated = a.quota_updated_at
    ? `<div class="quota-detail-updated">更新于 ${fmtTime(a.quota_updated_at)}</div>` : "";
  if (!q) {
    return `<div class="quota-card-hint muted">${updated}尚未查询额度，点击该账号行的「刷新」图标查询。</div>`;
  }
  const state = quotaState(q);
  if (state.cls === "expired") {
    return `<div class="quota-card-hint expired">${updated}${esc(q.error || "登录已失效，请重新授权添加")}</div>`;
  }
  if (state.cls === "unlimited") {
    return `<div class="quota-card-hint unlimited">${updated}企业配额不限量${q.reset_at ? `，${fmtDateTime(q.reset_at)} 重置` : ""}</div>`;
  }
  if (!q.ok) {
    return `<div class="quota-card-hint fail">${updated}${esc(q.error || "查询失败")}</div>`;
  }
  const segs = (q.segments || []).map((s) => `
      <li class="quota-seg">
        <span class="quota-seg-dot ${creditTone(s.expires_at)}"></span>
        <span class="quota-seg-src">${esc(s.source || "积分")}${s.kind ? `<span class="quota-kind">${esc(s.kind)}</span>` : ""}</span>
        <span class="quota-seg-amt">${fmtCredits(s.remaining)}</span>
        <span class="quota-seg-exp">${fmtDateTime(s.expires_at)}</span>
      </li>`).join("");
  return `
    <div class="quota-card-bar">
      <div class="quota-card-total">剩余 <b>${fmtCredits(q.remaining)}</b></div>
      ${creditBarHtml(q.segments, q.remaining) || '<span class="muted">暂无可用额度</span>'}
    </div>
    ${q.membership_expire ? `<div class="quota-card-meta">会员到期：${fmtDateTime(q.membership_expire)}${q.membership_next_billing ? ` · 下次续费：${fmtDateTime(q.membership_next_billing)}` : ""}</div>` : ""}
    ${segs ? `<ul class="quota-seg-list">${segs}</ul>` : ""}`;
}

/* 额度 tooltip：事件委托，position:fixed 跟随鼠标 */
const CreditTooltip = {
  el: null,
  init() {
    if (this.el) return;
    this.el = document.createElement("div");
    this.el.className = "credit-tooltip";
    this.el.hidden = true;
    document.body.appendChild(this.el);
    document.addEventListener("pointerover", (ev) => {
      const target = ev.target.closest?.("[data-tip]");
      if (!target) return;
      this.el.textContent = target.dataset.tip;
      this.el.hidden = false;
      this.move(ev);
    });
    document.addEventListener("pointermove", (ev) => {
      if (!this.el.hidden) this.move(ev);
    });
    document.addEventListener("pointerout", (ev) => {
      if (ev.target.closest?.("[data-tip]")) this.el.hidden = true;
    });
  },
  move(ev) {
    const pad = 14;
    const rect = this.el.getBoundingClientRect();
    let x = ev.clientX + pad;
    let y = ev.clientY + pad;
    if (x + rect.width > window.innerWidth - 8) x = ev.clientX - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = ev.clientY - rect.height - pad;
    this.el.style.left = `${Math.max(4, x)}px`;
    this.el.style.top = `${Math.max(4, y)}px`;
  },
};

/* ---------- 树 ---------- */
const Tree = {
  data: null,
  expanded: new Set(),
  detailOpen: new Set(),   // 展开额度详情的账号 id
  async load() {
    if (!document.getElementById("tree")) return;   // 非账号管理页无需渲染
    try {
      this.data = await api("/api/tree");
      this.restoreExpanded();
      this.render();
      Quota.load();   // 树变化后同步顶部额度总览（仅在账号管理页生效）
    } catch (e) { toast(e.message, "err"); }
  },
  restoreExpanded() {
    // 默认展开平台根和第一层分组
    for (const p of this.data.platforms) {
      this.expanded.add(p.id);
      for (const c of p.children) if (c.type === "group") this.expanded.add(c.id);
    }
  },
  saveExpanded() {},
  countAccounts(node) {
    if (node.type === "account") return 1;
    return (node.children || []).reduce((s, c) => s + this.countAccounts(c), 0);
  },
  render() {
    const root = document.getElementById("tree");
    if (!this.data) return;
    let html = "";
    for (const p of this.data.platforms) html += this.renderNode(p, 0);
    if (!html) html = `<div class="empty-tree">${svgIcon("box", "empty-tree-icon")}<p>还没有账号，点击右上角「添加账号」开始</p></div>`;
    root.innerHTML = html;
    this.bind();
  },
  renderNode(node, depth) {
    if (node.type === "account") return this.renderAccount(node);
    const isPlatform = node.type === "platform";
    const collapsed = !this.expanded.has(node.id);
    const count = this.countAccounts(node);
    const hasChildren = (node.children || []).length > 0;
    let icon = "";
    if (isPlatform) icon = `<span class="platform-icon ${node.platform}">${svgIcon("shield")}</span>`;
    else icon = `<span class="platform-icon group">${svgIcon("folder")}</span>`;

    const childrenHtml = (node.children || []).map((c) => this.renderNode(c, depth + 1)).join("");
    const emptyHint = !hasChildren && !isPlatform
      ? `<div class="muted" style="padding:4px 0 4px 30px;font-size:12px">（空分组）</div>` : "";

    return `
    <div class="tree-node" data-id="${node.id}" data-type="${node.type}" data-platform="${node.platform}">
      <div class="tree-row ${isPlatform ? "platform-row" : ""}" draggable="${!isPlatform}" data-drop="${node.id}">
        <span class="tree-caret ${collapsed ? "collapsed" : ""} ${!hasChildren && !isPlatform ? "leaf-hidden" : ""}"
              data-toggle="${node.id}">${svgIcon("chevron-down")}</span>
        ${icon}
        <span class="tree-label">
          ${isPlatform
            ? `<span class="tree-name">${esc(node.name)}</span>`
            : `<span class="tree-name name-editable" data-rename="${node.id}" data-type="${node.type}"
                  title="点击重命名">${esc(node.name)}</span>`}
          <span class="group-count">${count} 账号</span>
        </span>
        <span class="tree-actions">
          ${!isPlatform ? `<button class="icon-btn" title="编辑（改名 / 移动）" data-edit="${node.id}" data-type="group">${svgIcon("pencil")}</button>` : ""}
          <button class="icon-btn" title="添加子分组" data-addgroup="${node.id}" data-platform="${node.platform}">${svgIcon("folder-plus")}</button>
          ${!isPlatform ? `<button class="icon-btn danger" title="删除分组" data-delgroup="${node.id}">${svgIcon("trash")}</button>` : ""}
        </span>
      </div>
      <div class="tree-children ${collapsed ? "collapsed-tree" : ""}">${childrenHtml}${emptyHint}</div>
    </div>`;
  },
  renderAccount(a) {
    const fullStatus = a.last_status || "";
    const st = !a.enabled ? `<span class="account-status off">已停用</span>`
      : fullStatus
        ? (fullStatus.includes("成功") || fullStatus.includes("已签") || fullStatus.includes("已领")
          ? `<span class="account-status ok">${esc(fullStatus)}</span>`
          : `<span class="account-status fail">${esc(fullStatus)}</span>`)
      : `<span class="account-status off">未签到</span>`;
    const stHtml = fullStatus ? st.replace('class="account-status', `title="${esc(fullStatus)}" class="account-status`) : st;
    const toggleIcon = a.enabled ? svgIcon("pause") : svgIcon("power");
    const qs = quotaState(a.quota);
    const detailOpen = this.detailOpen.has(a.id);
    return `
    <div class="tree-node" data-id="${a.id}" data-type="account" data-platform="${a.platform}">
      <div class="tree-row" draggable="true" data-drop="${a.id}" data-row-account="${a.id}" title="点击查看额度详情">
        <span class="tree-caret ${detailOpen ? "" : "collapsed"}">${svgIcon("chevron-down")}</span>
        <span class="platform-icon ${a.platform}">${a.platform === "trae" ? svgIcon("play") : svgIcon("check-shield")}</span>
        <span class="tree-label">
          <span class="tree-name name-editable" data-rename="${a.id}" data-type="account"
                title="点击重命名">${esc(a.name)}</span>
          ${a.uid ? `<span class="muted" style="font-size:12px">${esc(a.uid)}</span>` : ""}
</span>
        ${stHtml}
        <span class="account-quota">
          ${qs.bar}
          <span class="account-quota-text ${qs.cls}" title="额度">${esc(qs.text)}</span>
          <button class="icon-btn quota-refresh" title="刷新额度" data-quota-refresh="${a.id}">${svgIcon("refresh")}</button>
        </span>
        <span class="account-time">${fmtTime(a.last_checkin_at)}</span>
        <span class="tree-actions">
          <button class="icon-btn" title="立即签到" data-checkin="${a.id}">${svgIcon("play")}</button>
          ${a.platform === "trae" ? `<button class="icon-btn" title="重置设备号并重试签到" data-reset-device="${a.id}">${svgIcon("refresh")}</button>` : ""}
          <button class="icon-btn" title="编辑（改名 / 移动）" data-edit="${a.id}" data-type="account">${svgIcon("pencil")}</button>
          <button class="icon-btn" title="${a.enabled ? "停用" : "启用"}" data-toggle-enable="${a.id}" data-enabled="${a.enabled}">${toggleIcon}</button>
          <button class="icon-btn danger" title="删除" data-delaccount="${a.id}">${svgIcon("trash")}</button>
        </span>
      </div>
      <div class="tree-account-detail ${detailOpen ? "" : "collapsed-detail"}">
        ${a.platform === "trae" && a.device_id ? `<div class="device-info-row" title="签到设备号"><span class="device-info-label">设备号</span><code>${esc(a.device_id)}</code></div>` : ""}
        ${quotaDetailHtml(a)}
      </div>
    </div>`;
  },
  bind() {
    const root = document.getElementById("tree");
    CreditTooltip.init();

    // 点击账号行展开/收起额度详情（行内按钮均已 stopPropagation）
    root.querySelectorAll("[data-row-account]").forEach((row) => {
      row.onclick = () => {
        const id = row.dataset.rowAccount;
        if (this.detailOpen.has(id)) this.detailOpen.delete(id); else this.detailOpen.add(id);
        this.render();
      };
    });

    // 刷新单账号额度
    root.querySelectorAll("[data-quota-refresh]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const aid = el.dataset.quotaRefresh;
        try {
          await api(`/api/quota/refresh/${aid}`, { method: "POST" });
          toast("正在刷新额度…");
          this.pollQuota(aid);
        } catch (e) { toast(e.message, "err"); }
      };
    });

    // 展开/折叠
    root.querySelectorAll("[data-toggle]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        const id = el.dataset.toggle;
        if (this.expanded.has(id)) this.expanded.delete(id); else this.expanded.add(id);
        this.render();
      };
    });
    // 平台行点击也展开/折叠
    root.querySelectorAll(".platform-row").forEach((row) => {
      row.onclick = () => {
        const id = row.closest(".tree-node").dataset.id;
        if (this.expanded.has(id)) this.expanded.delete(id); else this.expanded.add(id);
        this.render();
      };
    });

    // 重命名（点击名称）
    root.querySelectorAll("[data-rename]").forEach((el) => {
      el.onclick = (ev) => { ev.stopPropagation(); RenameModal.open(el.dataset.rename, el.dataset.type); };
    });
    // 编辑按钮（改名 / 移动）
    root.querySelectorAll("[data-edit]").forEach((el) => {
      el.onclick = (ev) => { ev.stopPropagation(); RenameModal.open(el.dataset.edit, el.dataset.type); };
    });
    // 添加子分组
    root.querySelectorAll("[data-addgroup]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const name = prompt("新分组名称：");
        if (!name || !name.trim()) return;
        try {
          await api("/api/tree/group", { method: "POST", body: { name: name.trim(), parent_id: el.dataset.addgroup } });
          toast("分组已创建", "ok"); this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 删除分组
    root.querySelectorAll("[data-delgroup]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("删除该分组？子分组与账号将移动到上一级。")) return;
        try { await api(`/api/tree/group/${el.dataset.delgroup}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
    // Trae 设备号：每账号独立随机；遇到「当前设备今日已签到」可换设备后重试
    root.querySelectorAll("[data-reset-device]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("将为该 Trae 账号生成新的独立设备号，并立即重试签到，确定继续吗？")) return;
        try {
          const res = await api(`/api/accounts/${el.dataset.resetDevice}/reset-device`, {
            method: "POST", body: { retry_checkin: true },
          });
          toast(`设备号已重置为 ${res.device_id}，正在重试签到…`, "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 删除账号
    root.querySelectorAll("[data-delaccount]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("确定删除该账号？凭证与签到记录将一并删除。")) return;
        try { await api(`/api/tree/account/${el.dataset.delaccount}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
    // 启用/停用
    root.querySelectorAll("[data-toggle-enable]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        try {
          await api(`/api/tree/account/${el.dataset.toggleEnable}`, { method: "PATCH", body: { enabled: el.dataset.enabled !== "true" } });
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 单账号签到：后台执行（限流重试最长约 2 分钟），轮询账号状态直到更新
    root.querySelectorAll("[data-checkin]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const row = el.closest(".tree-node");
        const statusEl = row?.querySelector(".account-status");
        const old = statusEl?.textContent;
        if (statusEl) { statusEl.className = "account-status off"; statusEl.textContent = "签到中…（限流会自动重试，约 1-2 分钟）"; }
        try {
          await api(`/api/checkin/run/${el.dataset.checkin}`, { method: "POST" });
          this.pollAccount(el.dataset.checkin, statusEl, old);
        } catch (e) {
          toast(e.message, "err");
          if (statusEl && old != null) { statusEl.textContent = old; }
        }
      };
    });
    // 拖拽：账号/分组 → 分组或平台根
    let dragId = null, dragType = null;
    root.querySelectorAll("[draggable=true]").forEach((row) => {
      row.ondragstart = (ev) => {
        dragId = row.closest(".tree-node").dataset.id;
        dragType = row.closest(".tree-node").dataset.type;
        row.classList.add("dragging");
        ev.dataTransfer.effectAllowed = "move";
      };
      row.ondragend = () => { row.classList.remove("dragging"); };
    });
    root.querySelectorAll("[data-drop]").forEach((row) => {
      row.ondragover = (ev) => { ev.preventDefault(); row.classList.add("drop-target"); };
      row.ondragleave = () => row.classList.remove("drop-target");
      row.ondrop = async (ev) => {
        ev.preventDefault(); row.classList.remove("drop-target");
        if (!dragId) return;
        const targetId = row.dataset.drop;
        if (targetId === dragId) return;
        try {
          if (dragType === "account") {
            await api(`/api/tree/account/${dragId}`, { method: "PATCH", body: { group_id: targetId } });
          } else {
            await api(`/api/tree/group/${dragId}`, { method: "PATCH", body: { parent_id: targetId } });
          }
          toast("已移动", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
        dragId = null;
      };
    });
  },
  async pollQuota(accountId) {
    const deadline = Date.now() + 60000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 2500));
      try {
        const res = await api(`/api/quota/status`);
        if ((res.refreshing || []).includes(accountId)) continue;
        this.load();
        return;
      } catch (e) { /* 忽略轮询失败 */ }
    }
    this.load();
  },
  async pollAccount(accountId, statusEl, oldText) {    const deadline = Date.now() + 180000;  // 最多等 3 分钟
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 5000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) continue;           // 仍在执行
        if (statusEl && res.last_status) {
          statusEl.textContent = res.last_status;
          statusEl.className = "account-status " + (res.ok ? "ok" : "fail");
          const t = statusEl.closest(".tree-row")?.querySelector(".account-time");
          if (t && res.last_checkin_at) t.textContent = fmtTime(res.last_checkin_at);
          toast(res.ok ? "签到成功" : "签到未成功", res.ok ? "ok" : "");
        }
        return;
      } catch (e) { /* 轮询失败继续 */ }
    }
    if (statusEl && oldText != null) statusEl.textContent = oldText;
  },
  async runAll(btn) {
    btn.disabled = true;
    const label = btn.querySelector("span");
    const oldText = label ? label.textContent : "";
    if (label) label.textContent = "签到中…";
    try {
      const res = await api("/api/checkin/run", { method: "POST", body: {} });
      const okCount = res.results.filter((r) => r.ok).length;
      toast(`签到完成：${okCount}/${res.results.length} 成功`, okCount === res.results.length ? "ok" : "");
      this.load();
    } catch (e) { toast(e.message, "err"); }
    btn.disabled = false;
    if (label) label.textContent = oldText || "全部签到";
  },
};

/* ---------- 授权流程（添加账号 / 重新授权共用） ----------
 * OAuth 逻辑不关心「新建」还是「覆盖已有账号」，只负责：
 *   发起授权 → 打开授权页 → 轮询直到拿到凭证 → 交给回调 onGranted 落库。
 * AddModal（新建）与 ReauthModal（重新授权）各自提供 onGranted。
 */
const AuthFlow = {
  // ctx: { platform, accountId, onGranted(platform, uid, credentials, flow), onFailed(msg) }
  start(ctx) {
    this.ctx = ctx;
    this.timer = null;
    if (ctx.platform === "workbuddy") return this.startWorkbuddy();
    return this.startTrae();
  },
  stop() {
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
  },
  async startWorkbuddy() {
    const { platform, accountId } = this.ctx;
    const res = await api("/api/oauth/workbuddy/start", {
      method: "POST", body: { account_id: accountId || "" },
    });
    window.open(res.auth_url, "_blank");
    this.ctx.onStarted?.({
      authUrl: res.auth_url,
      manual: false,
      hint: "1. 已在新窗口打开腾讯授权页面（若被拦截，点击下方链接）。<br>2. 完成登录后本窗口会自动检测并保存凭证。",
      flowId: res.flow_id,
    });
    this.poll(`/api/oauth/workbuddy/poll?flow_id=${res.flow_id}`, 3000);
  },
  async startTrae() {
    const { accountId } = this.ctx;
    const res = await api("/api/oauth/trae/start", {
      method: "POST", body: { account_id: accountId || "" },
    });
    window.open(res.login_url, "_blank");
    this.ctx.onStarted?.({
      authUrl: res.login_url,
      manual: true,
      flowId: res.flow_id,
      hint: "1. 已在新窗口打开 Trae 登录页（若被拦截，点击下方链接）。<br>"
        + "2. 用手机号验证码完成登录，登录成功后浏览器会跳转 <code>127.0.0.1:18080</code> 回调并自动完成。<br>"
        + "3. <b>若页面没有反应</b>（服务器部署时回调只会落在你本机、服务器收不到），"
        + "请把地址栏中 <code>127.0.0.1:18080/authorize?...</code> 的完整链接粘贴到下方输入框手动提交。",
    });
    this.poll(`/api/oauth/trae/poll?flow_id=${res.flow_id}`, 2000, "trae");
  },
  poll(url, interval, kind) {
    this.timer = setInterval(async () => {
      try {
        const res = await api(url);
        if (res.status === "done") {
          this.stop();
          await this.ctx.onGranted(this.ctx.platform, res.uid || res.user_id || "", res.credentials);
        } else if (res.status === "failed") {
          this.stop();
          this.ctx.onFailed?.(res.error || "未知错误");
        } else if (res.status === "expired") {
          this.stop();
          this.ctx.onFailed?.("授权已超时，请关闭后重试。");
        }
      } catch (e) { /* 网络抖动忽略 */ }
    }, interval);
  },
};

/* ---------- 添加账号弹窗 ---------- */
const AddModal = {
  flow: null, timer: null, groups: [], tree: null,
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
      let html = `<option value="root:workbuddy">WorkBuddy 根目录</option>
                  <option value="root:trae">Trae 根目录</option>`;
      const walk = (node, prefix) => {
        if (node.type !== "group") return;
        html += `<option value="${node.id}">${prefix}${esc(node.name)}（${PLATFORM_LABEL[node.platform]}）</option>`;
        for (const c of node.children || []) walk(c, prefix + "　");
      };
      for (const p of data.platforms) for (const c of p.children || []) walk(c, "");
      sel.innerHTML = html;
    } catch (e) { sel.innerHTML = `<option value="root:workbuddy">WorkBuddy 根</option><option value="root:trae">Trae 根</option>`; }
    sel.onchange = () => this.syncOAuthButton();
    this.syncOAuthButton();
  },
  close() {
    document.getElementById("modal-add").hidden = true;
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    AuthFlow.stop();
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
    toast(`所选分组属于 ${PLATFORM_LABEL[owner || "?"]}，已自动改存到 ${PLATFORM_LABEL[platform]} 根目录`);
    return `root:${platform}`;
  },
  // 根据所选分组解析所属平台（root:xxx 或树中分组节点）
  platformOfGroup() {
    const { group } = this.groupName();
    if (group === "root:workbuddy" || group === "root:trae") return group.split(":")[1];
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
    btn.classList.toggle("btn-workbuddy", platform !== "trae");
    btn.classList.toggle("btn-trae", platform === "trae");
    label.textContent = `${PLATFORM_LABEL[platform] || ""} 授权添加`;
  },
  async startOAuth() {
    const platform = this.platformOfGroup();
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    try {
      await AuthFlow.start({
        platform,
        accountId: "",
        onStarted: (info) => {
          this.flow.flow_id = info.flowId;
          this.showStep2(info.hint, info.manual);
          document.getElementById("oauth-link").href = info.authUrl;
        },
        onGranted: (pf, uid, credentials) => this.saveAccount(pf, uid, credentials),
        onFailed: (msg) => this.failStatus(`添加失败：${msg}`),
      });
    } catch (e) { toast(e.message, "err"); }
  },
  showStep2(hint, showManual) {
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML = hint;
    const manual = document.getElementById("oauth-manual");
    if (manual) manual.hidden = !showManual;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "等待你在授权页面完成登录…";
  },
  copyLink() {
    navigator.clipboard.writeText(document.getElementById("oauth-link").href)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
  // 服务器部署兜底：浏览器被 Trae 跳到本机 127.0.0.1:18080 后服务器收不到回调，
  // 用户把地址栏完整链接粘贴过来，走和回调一样的换 token / 保存流程。
  async submitManualCallback() {
    const url = document.getElementById("oauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    // 先停轮询，避免手动提交与轮询同时命中 done 导致重复建号
    AuthFlow.stop();
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    const btn = document.getElementById("oauth-manual-btn");
    btn.disabled = true;
    try {
      const res = await api("/api/oauth/trae/manual-callback", {
        method: "POST",
        body: { flow_id: this.flow.flow_id, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在保存账号…", "ok");
        await this.saveAccount("trae", res.screen_name || res.user_id || "trae", res.credentials);
      } else {
        this.failStatus(`添加失败：${res.error || "未知错误"}`);
      }
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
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
    const name = this.flow?.name || "";
    try {
      const res = await api("/api/accounts", {
        method: "POST",
        body: { platform, name: name || `${PLATFORM_LABEL[platform]}-${uid}`, uid,
                group_id: group, credentials },
      });
      toast("账号添加成功，正在执行首次签到…", "ok");
      // 后端已自动触发首次签到；弹窗保持在「签到中」状态直到出结果
      this.pollFirstCheckin(res.id, platform, uid);
    } catch (e) {
      if (e.message.includes("已存在")) {
        // 重复账号：后端已拒绝，直接关闭弹窗即可（账号列表本来就有）
        toast(e.message, "err");
        this.close();
        return;
      }
      this.failStatus(`保存失败：${e.message}`);
    }
  },
  async pollFirstCheckin(accountId, platform, uid) {
    const statusEl = document.getElementById("oauth-status");
    const statusText = document.getElementById("oauth-status-text");
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 4000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) {
          if (statusText) statusText.textContent = "首次签到执行中…（限流会自动重试）";
          continue;
        }
        if (statusText && res.last_status) {
          statusEl.className = "oauth-status " + (res.ok ? "done" : "failed");
          statusText.textContent = `首次签到：${res.last_status}`;
        }
        toast(res.ok ? "账号添加成功，首次签到完成" : "账号已添加，首次签到未成功（可稍后手动签到）",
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
  async open(accountId) {
    const a = await this.findAccount(accountId);
    if (!a) { toast("账号不存在", "err"); return; }
    this.account = a;

    // 标题与说明跟随平台
    document.getElementById("reauth-title").textContent = "重新授权";
    document.getElementById("reauth-account").innerHTML =
      `<span class="platform-icon ${a.platform}">${a.platform === "trae" ? svgIcon("play") : svgIcon("check-shield")}</span>
       <span class="reauth-account-name">${esc(a.name)}</span>
       ${a.uid ? `<span class="muted">${esc(a.uid)}</span>` : ""}`;
    const tip = document.getElementById("reauth-tip");
    tip.innerHTML = a.platform === "trae"
      ? "将打开 Trae 登录页重新登录，完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。"
      : "将打开腾讯授权页重新登录，完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。";
    tip.hidden = false;
    document.getElementById("reauth-link-row").hidden = true;
    document.getElementById("reauth-manual").hidden = true;
    const status = document.getElementById("reauth-status");
    status.hidden = true;
    status.className = "oauth-status";

    document.getElementById("modal-reauth").hidden = false;
  },
  close() {
    AuthFlow.stop();
    document.getElementById("modal-reauth").hidden = true;
    this.account = null;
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
    const btn = document.getElementById("reauth-btn");
    btn.disabled = true;
    try {
      await AuthFlow.start({
        platform: a.platform,
        accountId: a.id,
        onStarted: (info) => {
          this.flowId = info.flowId;
          const row = document.getElementById("reauth-link-row");
          row.hidden = false;
          document.getElementById("reauth-link").href = info.authUrl;
          const manual = document.getElementById("reauth-manual");
          manual.hidden = !info.manual;
          const status = document.getElementById("reauth-status");
          status.hidden = false;
          status.className = "oauth-status";
          document.getElementById("reauth-status-text").textContent =
            "等待你在授权页面完成登录…";
        },
        onGranted: (pf, uid, credentials) => this.apply(pf, uid, credentials),
        onFailed: (msg) => this.fail(`重新授权失败：${msg}`),
      });
    } catch (e) {
      btn.disabled = false;
      this.fail(e.message);
    }
  },
  async submitManualCallback() {
    const url = document.getElementById("reauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    AuthFlow.stop();
    const btn = document.getElementById("reauth-manual-btn");
    btn.disabled = true;
    try {
      const res = await api("/api/oauth/trae/manual-callback", {
        method: "POST", body: { flow_id: this.flowId, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在更新授权…", "ok");
        await this.apply("trae", res.screen_name || res.user_id || "", res.credentials);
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
    statusText.textContent = "授权已更新，账号恢复正常";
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


/* ---------- 重命名/移动弹窗 ---------- */
const RenameModal = {
  id: null, type: null, account: null, quotaExpired: false,
  async open(id, type) {
    this.id = id; this.type = type;
    const isAccount = type === "account";
    this.account = null;
    this.quotaExpired = false;
    document.getElementById("rename-title").textContent = isAccount ? "账号设置" : "分组设置";
    document.getElementById("rename-proxy-label").hidden = !isAccount;
    // 取当前值
    let currentName = "";
    try {
      const data = await api("/api/tree");
      const walk = (node) => {
        if (node.id === id) {
          currentName = node.name;
          if (isAccount) {
            this.account = node;
            this.proxyEnabled = node.proxy_enabled !== false;
          }
        }
        for (const c of node.children || []) walk(c);
      };
      for (const p of data.platforms) walk(p);
    } catch (e) {}
    document.getElementById("rename-input").value = currentName;
    if (isAccount) document.getElementById("rename-proxy").checked = this.proxyEnabled !== false;

    // 登录失效提示 + 重新授权入口（仅账号，且额度快照标记为失效时展示）
    this.renderReauthEntry();

    // 目标位置选项
    const sel = document.getElementById("rename-target");
    let html = "";
    try {
      const data = await api("/api/tree");
      const platformOf = (nid) => {
        let found = null;
        const walk = (node, platform) => {
          const pf = node.type === "platform" ? node.platform : platform;
          if (node.id === nid) found = pf;
          for (const c of node.children || []) walk(c, pf);
        };
        for (const p of data.platforms) walk(p, p.platform);
        return found;
      };
      const platform = platformOf(id) || "workbuddy";
      html += `<option value="root:${platform}">${PLATFORM_LABEL[platform]} 根目录</option>`;
      const walk = (node, depth) => {
        if (node.type !== "group" || node.id === id) return;
        html += `<option value="${node.id}">${"　".repeat(depth)}${esc(node.name)}</option>`;
        for (const c of node.children || []) walk(c, depth + 1);
      };
      for (const p of data.platforms) {
        if (p.platform !== platform) continue;
        for (const c of p.children || []) walk(c, 0);
      }
    } catch (e) {}
    sel.innerHTML = html;
    // 选中当前位置
    try {
      const data = await api("/api/tree");
      let parentVal = `root:${(() => { let f = null; const walk = (n, pf) => { const p2 = n.type === "platform" ? n.platform : pf; if (n.id === id) f = p2; (n.children || []).forEach((c) => walk(c, p2)); }; data.platforms.forEach((p) => walk(p, p.platform)); return f || "workbuddy"; })()}`;
      // 找到包含该节点的父节点
      const findParent = (node, parentId) => {
        const p2 = node.type === "platform" ? node.platform : parentId;
        if (node.id === id) return parentId;
        for (const c of node.children || []) { const r = findParent(c, node.type === "platform" ? `root:${node.platform}` : node.id); if (r) return r; }
        return null;
      };
      for (const p of data.platforms) { const r = findParent(p, `root:${p.platform}`); if (r) { parentVal = r; break; } }
      sel.value = parentVal;
    } catch (e) {}

    document.getElementById("modal-rename").hidden = false;
  },
  /** 额度快照标记 expired 时，在编辑弹窗顶部给出「重新授权」入口。 */
  renderReauthEntry() {
    const box = document.getElementById("rename-reauth");
    if (!box) return;
    const q = this.account?.quota;
    const expired = this.type === "account" && !!q?.expired;
    this.quotaExpired = expired;
    if (!expired) { box.hidden = true; return; }
    const reason = q.error || "登录已失效，请重新授权";
    document.getElementById("rename-reauth-text").textContent = reason;
    box.hidden = false;
  },
  async reauth() {
    if (!this.account) return;
    const id = this.id;
    this.close();
    await ReauthModal.open(id);
  },
  close() { document.getElementById("modal-rename").hidden = true; },
  async save() {
    const name = document.getElementById("rename-input").value.trim();
    const target = document.getElementById("rename-target").value;
    if (!name) { toast("名称不能为空", "err"); return; }
    try {
      if (this.type === "account") {
        await api(`/api/tree/account/${this.id}`, { method: "PATCH", body: {
          name, group_id: target,
          proxy_enabled: document.getElementById("rename-proxy").checked } });
      } else {
        await api(`/api/tree/group/${this.id}`, { method: "PATCH", body: { name, parent_id: target } });
      }
      toast("已保存", "ok");
      this.close();
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 用户管理（仅管理员） ---------- */
const Users = {
  list: [],
  currentId: null,
  editing: null,   // null=新建，否则为用户 id
  async load() {
    const body = document.getElementById("users-body");
    if (!body) return;
    try {
      const res = await api("/api/users");
      this.list = res.users;
      this.currentId = res.current_id;
      if (!res.users.length) {
        body.innerHTML = `<tr><td colspan="4" class="empty">暂无用户</td></tr>`;
        return;
      }
      body.innerHTML = res.users.map((u) => {
        const role = u.is_admin
          ? `<span class="role-tag admin">${svgIcon("shield")} 管理员</span>`
          : `<span class="role-tag">${svgIcon("user")} 普通用户</span>`;
        const del = u.is_admin || u.id === res.current_id ? "" :
          `<button class="icon-btn danger" title="删除用户" data-deluser="${u.id}">${svgIcon("trash")}</button>`;
        return `
        <tr>
          <td><span class="users-name">${esc(u.username)}</span>${u.id === res.current_id ? '<span class="you-tag">当前登录</span>' : ""}</td>
          <td>${role}</td>
          <td class="muted">${fmtTime(u.created_at)}</td>
          <td class="td-actions">
            <button class="icon-btn" title="编辑用户" data-edituser="${u.id}">${svgIcon("pencil")}</button>
            ${del}
          </td>
        </tr>`;
      }).join("");
      this.bind();
    } catch (e) {
      body.innerHTML = `<tr><td colspan="4" class="empty">${esc(e.message)}</td></tr>`;
    }
  },
  bind() {
    const body = document.getElementById("users-body");
    body.querySelectorAll("[data-edituser]").forEach((el) => {
      el.onclick = () => this.openEdit(el.dataset.edituser);
    });
    body.querySelectorAll("[data-deluser]").forEach((el) => {
      el.onclick = async () => {
        const u = this.list.find((x) => x.id === el.dataset.deluser);
        if (!u) return;
        if (!confirm(`确定删除用户「${u.username}」？该用户的登录会话将一并失效。`)) return;
        try { await api(`/api/users/${u.id}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
  },
  openCreate() {
    this.editing = null;
    document.getElementById("user-modal-title").textContent = "添加用户";
    document.getElementById("user-modal-error").hidden = true;
    document.getElementById("user-username").value = "";
    document.getElementById("user-password").value = "";
    document.getElementById("user-password-label").textContent = "密码（至少 6 位）";
    document.getElementById("user-modal-hint").hidden = true;
    document.getElementById("modal-user").hidden = false;
  },
  openEdit(uid) {
    const u = this.list.find((x) => x.id === uid);
    if (!u) return;
    this.editing = uid;
    document.getElementById("user-modal-title").textContent = "编辑用户";
    document.getElementById("user-modal-error").hidden = true;
    document.getElementById("user-username").value = u.username;
    document.getElementById("user-password").value = "";
    document.getElementById("user-password-label").textContent = u.is_admin ? "新密码（管理员账号）" : "新密码";
    document.getElementById("user-modal-hint").hidden = false;
    document.getElementById("modal-user").hidden = false;
  },
  closeModal() { document.getElementById("modal-user").hidden = true; },
  showError(msg) {
    const el = document.getElementById("user-modal-error");
    el.textContent = msg;
    el.hidden = false;
  },
  async save() {
    const username = document.getElementById("user-username").value.trim();
    const password = document.getElementById("user-password").value;
    try {
      if (this.editing) {
        const body = { username };
        if (password) body.password = password;
        await api(`/api/users/${this.editing}`, { method: "PATCH", body });
        toast("已保存", "ok");
      } else {
        if (!password) { this.showError("请输入密码"); return; }
        await api("/api/users", { method: "POST", body: { username, password } });
        toast("用户已创建", "ok");
      }
      this.closeModal();
      this.load();
    } catch (e) { this.showError(e.message); }
  },
};

/* ---------- 日志页 ---------- */
const Logs = {
  async load() {
    const platform = document.getElementById("log-filter-platform")?.value || "";
    try {
      const res = await api(`/api/logs?limit=300${platform ? `&platform=${platform}` : ""}`);
      const body = document.getElementById("log-body");
      if (!res.logs.length) { body.innerHTML = `<tr><td colspan="5" class="empty">暂无日志</td></tr>`; return; }
      body.innerHTML = res.logs.map((l) => `
        <tr>
          <td class="muted">${fmtTime(l.created_at)}</td>
          <td>${esc(l.account_name || "（已删除）")}</td>
          <td><span class="tag ${l.platform}">${PLATFORM_LABEL[l.platform] || l.platform}</span></td>
          <td><span class="tag ${l.ok ? "ok" : "fail"}">${esc(l.status)}</span></td>
          <td class="muted">${esc(l.credits || "—")}</td>
        </tr>`).join("");
    } catch (e) { toast(e.message, "err"); }
  },
  async clear() {
    if (!confirm("确定清空全部日志？")) return;
    try { await api("/api/logs", { method: "DELETE" }); toast("已清空", "ok"); this.load(); }
    catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 设置页 ---------- */
const Settings = {
  async load() {
    try {
      const res = await api("/api/settings");
      document.getElementById("schedule-input").value = res.schedule;
    } catch (e) {}
  },
  preset(expr) { document.getElementById("schedule-input").value = expr; },
  async save() {
    const expr = document.getElementById("schedule-input").value.trim();
    try {
      await api("/api/settings", { method: "POST", body: { schedule: expr } });
      toast("已保存，下次将按新时间执行", "ok");
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 数据导入 / 导出（仅管理员） ---------- */
const Backup = {
  files: [],
  async exportData(btn) {
    btn.disabled = true;
    const old = btn.innerHTML;
    btn.innerHTML = `${svgIcon("refresh")} 导出中…`;
    try {
      const resp = await fetch("/api/backup/export");
      if (resp.status === 302 || resp.redirected) { location.href = "/login"; return; }
      if (!resp.ok) {
        const d = await resp.json().catch(() => ({}));
        throw new Error(d.detail || `导出失败(${resp.status})`);
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const m = /filename="?([^"]+)"?/.exec(cd);
      const name = m ? m[1] : `checkin-backup-${Date.now()}.json`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast("已导出备份文件", "ok");
    } catch (e) { toast(e.message, "err"); }
    finally { btn.disabled = false; btn.innerHTML = old; }
  },
  pickFile() { document.getElementById("backup-file").click(); },
  onFiles(input) {
    this.files = Array.from(input.files || []);
    if (!this.files.length) return;
    const names = this.files.map((f) => f.name).join("、");
    const replace = document.getElementById("backup-replace").checked;
    if (replace && !confirm(`⚠️ 覆盖导入将先清空现有全部账号与分组，然后导入：\n${names}\n\n确定继续？`)) {
      input.value = ""; this.files = []; return;
    }
    if (!replace && !confirm(`确定导入以下文件？\n${names}`)) {
      input.value = ""; this.files = []; return;
    }
    this.run(replace, input);
  },
  async run(replace, input) {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    panel.innerHTML = `<div class="backup-loading"><span class="spinner spinner-sm"></span> 正在导入…</div>`;
    try {
      const files = await Promise.all(this.files.map(async (f) => ({
        name: f.name,
        content: await f.text(),
      })));
      const res = await api("/api/backup/import", {
        method: "POST",
        body: { files, mode: replace ? "replace" : "merge", confirm: replace },
      });
      this.showResult(res);
      Tree.load();
      Settings.load();
      // 导入的账号没有额度快照，后端已在后台触发补齐；这里跟随进度并重绘，
      // 避免用户手动反复刷新才看到完整额度。
      if (res.imported) this.trackQuota(res.imported);
    } catch (e) {
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(e.message)}</span></div>`;
    } finally {
      if (input) input.value = "";
      this.files = [];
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
  async load() {
    const summaryEl = document.getElementById("quota-summary");
    if (!summaryEl) return null;
    try {
      const res = await api("/api/quota");
      this.accounts = res.accounts || [];
      this.renderSummary(res.summary);
      return res;
    } catch (e) {
      summaryEl.innerHTML = `<div class="quota-stat"><div class="quota-stat-label">可用总积分</div><div class="quota-stat-value quota-stat-value-sm">${esc(e.message)}</div></div>`;
      return null;
    }
  },
  renderSummary(s) {
    const el = document.getElementById("quota-summary");
    if (!el || !s) return;
    const traeSplit = s.general || s.work
      ? `<div class="quota-stat-sub">通用 ${fmtCredits(s.general)} · Work ${fmtCredits(s.work)}</div>` : "";
    const warn = [];
    if (s.expired_count) warn.push(`${s.expired_count} 个账号登录失效`);
    if (s.unlimited_count) warn.push(`${s.unlimited_count} 个企业账号不限量`);
    el.innerHTML = `
      <div class="quota-stat">
        <div class="quota-stat-label">${svgIcon("coins")} 可用总积分</div>
        <div class="quota-stat-value">${fmtCredits(s.total)}</div>
      </div>
      <div class="quota-stat">
        <div class="quota-stat-label">${svgIcon("check-shield")} WorkBuddy</div>
        <div class="quota-stat-value">${fmtCredits(s.workbuddy)}</div>
      </div>
      <div class="quota-stat">
        <div class="quota-stat-label">${svgIcon("play")} Trae</div>
        <div class="quota-stat-value">${fmtCredits(s.trae)}</div>
        ${traeSplit}
      </div>
      <div class="quota-stat">
        <div class="quota-stat-label">${svgIcon("clock")} 最近到期</div>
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
    try {
      await api("/api/quota/refresh", { method: "POST" });
    } catch (e) { /* 已有刷新在执行（409）或网络抖动：继续轮询等待 */ }
    this.pollUntilDone();
  },
  async pollUntilDone() {
    const deadline = Date.now() + 180000;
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
  },
};

/* ---------- API Key 管理 ---------- */
const ApiKeys = {
  list: [],
  createdKey: "",
  async load() {
    const body = document.getElementById("apikey-body");
    if (!body) return;
    try {
      const res = await api("/api/apikeys");
      this.list = res.keys;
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
    document.getElementById("apikey-created").hidden = true;
    document.getElementById("apikey-modal-title").textContent = "新建 API Key";
    document.getElementById("modal-apikey").hidden = false;
  },
  closeModal() { document.getElementById("modal-apikey").hidden = true; },
  async save() {
    const name = document.getElementById("apikey-name").value.trim();
    if (!name) { toast("请填写名称", "err"); return; }
    try {
      const res = await api("/api/apikeys", { method: "POST", body: { name } });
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

/* ---------- 账号池状态 + 调用日志 ---------- */
const ProxyLogs = {
  async load() {
    this.loadPool();
    this.loadLogs();
  },
  copyBase() {
    const url = document.getElementById("proxy-base-url").textContent;
    navigator.clipboard.writeText(url)
      .then(() => toast("已复制 Base URL", "ok")).catch(() => toast("复制失败", "err"));
  },
  /** 可用模型块：按平台分区渲染，支持复制单个模型名。 */
  renderCatalog(catalog) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    if (!catalog || !catalog.length) {
      el.innerHTML = `<div class="muted">暂无模型信息。</div>`;
      return;
    }
    el.innerHTML = catalog.map((g) => {
      const src = g.source;
      let badge, meta = "";
      if (src === "dynamic") {
        badge = `<span class="tag ok">实时拉取</span>`;
        if (g.fetched_at) meta = `<span class="muted model-meta">更新于 ${fmtTime(g.fetched_at)}</span>`;
      } else if (src === "static") {
        badge = `<span class="tag fail">拉取失败</span>`;
        meta = `<span class="muted model-meta" title="${esc(g.error || "")}">已回退默认列表${g.error ? " · " + esc(g.error) : ""}</span>`;
      } else {
        badge = `<span class="tag">默认列表</span>`;
        meta = `<span class="muted model-meta">点击「刷新模型」获取该账号真实可用模型</span>`;
      }
      const chips = g.models.map((m) =>
        `<button type="button" class="model-chip" data-model="${esc(m.id)}" title="${esc(m.name || m.id)} · 点击复制">${esc(m.id)}</button>`
      ).join("");
      return `<div class="model-group">
        <div class="model-group-head">
          <span class="platform-icon ${g.platform}">${g.platform === "trae" ? svgIcon("play") : svgIcon("check-shield")}</span>
          <span class="model-group-name">${esc(g.label)}</span>
          ${badge}
          <span class="muted model-count">${g.models.length} 个</span>
          ${meta}
        </div>
        <div class="model-chips">${chips}</div>
      </div>`;
    }).join("");
    el.querySelectorAll("[data-model]").forEach((b) => {
      b.onclick = () => navigator.clipboard.writeText(b.dataset.model)
        .then(() => toast(`已复制 ${b.dataset.model}`, "ok")).catch(() => toast("复制失败", "err"));
    });
  },
  async loadModels(force) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    try {
      const res = await api(`/api/proxy/status${force ? "?refresh_models=1" : ""}`);
      this.renderCatalog(res.catalog);
      this.lastStatus = res;
    } catch (e) {
      el.innerHTML = `<div class="muted">${esc(e.message)}</div>`;
    }
  },
  async reloadModels(btn) {
    const el = document.getElementById("model-catalog");
    // 不在反代页（无模型块）时静默跳过，避免误报「模型已刷新」
    if (!el) return;
    el.innerHTML = `<div class="muted"><span class="spinner spinner-sm"></span> 正在拉取上游模型…</div>`;
    if (btn) btn.disabled = true;
    try {
      await this.loadModels(true);
      const groups = (this.lastStatus && this.lastStatus.catalog) || [];
      const bad = groups.filter((g) => g.source === "static");
      const ok = groups.filter((g) => g.source === "dynamic");
      if (bad.length) {
        const names = bad.map((g) => `${g.label}（${g.error || "未知原因"}）`).join("；");
        toast(`部分平台拉取失败：${names}`, "err");
      } else if (ok.length) {
        toast(`已刷新：${ok.map((g) => `${g.label} ${g.models.length} 个`).join("，")}`, "ok");
      }
    }
    catch (e) { toast(e.message, "err"); }
    finally { if (btn) btn.disabled = false; }
  },
  async loadPool() {
    const el = document.getElementById("pool-status");
    if (!el) return;
    try {
      const res = this.lastStatus || await api("/api/proxy/status");
      this.lastStatus = res;
      if (!res.accounts.length) {
        el.innerHTML = `<div class="muted">没有账号参与反代，请在账号管理中启用账号。</div>`;
        return;
      }
      el.innerHTML = res.accounts.map((a) => {
        let state = '<span class="tag ok">可用</span>';
        if (!a.enabled) state = '<span class="tag">已停用</span>';
        else if (a.disabled) state = `<span class="tag fail">登录失效</span>`;
        else if (a.cooling) state = `<span class="tag fail">冷却中：${esc(a.reason || "")}</span>`;
        return `<div class="pool-item">
          <span class="platform-icon ${a.platform}">${a.platform === "trae" ? svgIcon("play") : svgIcon("check-shield")}</span>
          <span class="pool-name">${esc(a.name)}</span>
          <span class="muted">剩余 ${fmtCredits(a.remaining)}</span>
          <span class="pool-state">${state}</span>
        </div>`;
      }).join("");
    } catch (e) {
      el.innerHTML = `<div class="muted">${esc(e.message)}</div>`;
    }
  },
_logPage: 1,
	  _logPageSize: 20,
	  async loadLogs() {
	    const body = document.getElementById("proxy-log-body");
	    const pag = document.getElementById("proxy-log-pagination");
	    if (!body) return;
	    try {
	      const res = await api(`/api/proxy/logs?page=${this._logPage}&page_size=${this._logPageSize}`);
	      if (!res.logs.length) {
	        body.innerHTML = `<tr><td colspan="6" class="empty">暂无调用记录</td></tr>`;
	        if (pag) pag.innerHTML = "";
	        return;
	      }
	      body.innerHTML = res.logs.map((l) => `
	        <tr>
	          <td class="muted">${fmtTime(l.created_at)}</td>
	          <td>${esc(l.key_name || "—")}</td>
	          <td>${esc(l.model || "—")}</td>
	          <td>${esc(l.platform ? (PLATFORM_LABEL[l.platform] || l.platform) : "—")}</td>
	          <td>${l.stream ? "流式" : "非流式"}</td>
	          <td>${l.status === "ok"
	            ? `<span class="tag ok">成功${l.completion_tokens != null ? ` · ${l.completion_tokens} tok` : ""}</span>`
	            : `<span class="tag fail" title="${esc(l.error || "")}">失败</span>`}</td>
	        </tr>`).join("");
	      const totalPages = Math.ceil(res.total / res.page_size) || 1;
	      if (pag) this._renderPagination(pag, res.page, totalPages);
	    } catch (e) { body.innerHTML = `<tr><td colspan="6" class="empty">${esc(e.message)}</td></tr>`; }
	  },
	  _renderPagination(el, cur, total) {
	    if (total <= 1) { el.innerHTML = ""; return; }
	    let html = `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${cur - 1})" ${cur <= 1 ? 'disabled' : ''}>‹ 上一页</button>`;
	    const range = 2;
	    const start = Math.max(1, cur - range);
	    const end = Math.min(total, cur + range);
	    if (start > 1) { html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(1)">1</button>`; if (start > 2) html += `<span class="pagi-ellipsis">…</span>`; }
	    for (let i = start; i <= end; i++) html += `<button class="btn btn-sm ${i === cur ? 'btn-primary' : ''}" onclick="ProxyLogs.goPage(${i})">${i}</button>`;
	    if (end < total) { if (end < total - 1) html += `<span class="pagi-ellipsis">…</span>`; html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${total})">${total}</button>`; }
	    html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${cur + 1})" ${cur >= total ? 'disabled' : ''}>下一页 ›</button>`;
	    el.innerHTML = html;
	  },
	  goPage(p) {
	    this._logPage = p;
	    this.loadLogs();
	  },
  async clear() {
    if (!confirm("确定清空全部反代调用日志？")) return;
    try { await api("/api/proxy/logs", { method: "DELETE" }); toast("已清空", "ok"); this.loadLogs(); }
    catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 页面初始化 ---------- */
const Dashboard = {
  /** 账号管理页：并行加载账号树与顶部额度总览，随后自动查询缺失的额度。 */
  async init() {
    await Promise.all([Tree.load(), Quota.load()]);
    Quota.autoPull();
  },
};

document.addEventListener("DOMContentLoaded", () => {
  const path = location.pathname;
  if (path === "/dashboard") Dashboard.init();
  else if (path === "/logs-view") Logs.load();
  else if (path === "/proxy-view") { ApiKeys.load(); ProxyLogs.load(); ProxyLogs.loadModels(); }
  else if (path === "/settings-view") { Settings.load(); Users.load(); }
});
