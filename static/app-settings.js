/* AI福利自动签到系统 前端逻辑：重命名移动 / 用户管理 / 日志 / 设置。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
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
    document.getElementById("rename-usefirst-label").hidden = !isAccount;
    document.getElementById("rename-concurrency-label").hidden = !isAccount;
    // 取当前值
    let currentName = "";
    try {
      const data = await api("/api/tree");
      const walk = (node) => {
        if (node.id === id) {
          currentName = node.name;
          if (isAccount) this.account = node;
        }
        for (const c of node.children || []) walk(c);
      };
      for (const p of data.platforms) walk(p);
    } catch (e) {}
    document.getElementById("rename-input").value = currentName;
    if (isAccount) {
      this.proxyEnabled = this.account ? this.account.proxy_enabled !== false : true;
      document.getElementById("rename-proxy").checked = this.proxyEnabled;
      document.getElementById("rename-usefirst").checked =
        !!(this.account && this.account.use_first);
      // 该开关不能脱离反代：不参与反代的账号不能勾（避免「勾了却没效果」的困惑）
      document.getElementById("rename-usefirst").disabled = !this.proxyEnabled;
      // 账号级并发上限：留空 = 跟随平台插件默认；0 = 不限
      const mc = document.getElementById("rename-concurrency");
      const rawMc = this.account?.max_concurrency;
      mc.value = (rawMc === null || rawMc === undefined) ? "" : String(rawMc);
      const def = this.account?.max_concurrency_default;
      mc.placeholder = def > 0 ? `留空 = 跟随平台默认（${def}）` : "留空 = 跟随平台默认（不限）";
      const hint = document.getElementById("rename-concurrency-hint");
      if (hint) {
        hint.textContent = def > 0
          ? `平台插件默认 ${def} 路；填 0 表示该账号不限并发。`
          : "该平台插件未声明默认上限（默认不限）；填 0 或不填都表示不限。";
      }
    }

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
    const reason = q.error || "登录已失效，请重新登录";
    document.getElementById("rename-reauth-text").textContent = reason;
    const btn = box.querySelector("button");
    if (btn) {
      btn.innerHTML = smsFlowOf(this.account?.platform)
        ? `${svgIcon("key")} 重新登录`
        : `${svgIcon("key")} 重新授权`;
    }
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
        const rawMc = document.getElementById("rename-concurrency").value.trim();
        let maxConcurrency = null;
        if (rawMc !== "") {
          const n = Number(rawMc);
          if (!Number.isInteger(n) || n < 0 || n > 64) {
            toast("并发上限需为 0..64 的整数（留空 = 跟随平台默认）", "err");
            return;
          }
          maxConcurrency = n;
        }
        await api(`/api/tree/account/${this.id}`, { method: "PATCH", body: {
          name, group_id: target,
          proxy_enabled: document.getElementById("rename-proxy").checked,
          max_concurrency: maxConcurrency,
          // 不参与反代时标记无意义，一并关掉，避免「勾着但没效果」的状态残留
          use_first: document.getElementById("rename-proxy").checked
            && document.getElementById("rename-usefirst").checked } });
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
  /* 平台过滤下拉：固定平台之外动态补自定义提供商（按用户） */
  async syncPlatformOptions() {
    const sel = document.getElementById("log-filter-platform");
    if (!sel || sel.dataset.customSynced) return;
    try {
      const res = await api("/api/providers");
      const opts = (res.providers || [])
        .map((p) => `<option value="${esc(p.platform)}">${esc(p.name)}</option>`)
        .join("");
      if (opts) sel.insertAdjacentHTML("beforeend", opts);
      sel.dataset.customSynced = "1";
    } catch (e) { /* 忽略：非致命 */ }
  },
  async load() {
    await this.syncPlatformOptions();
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
const SettingsTabs = {
  init() {
    const bar = document.querySelector(".settings-tabs-bar");
    if (!bar) return;
    let saved = "personal";
    try {
      saved = localStorage.getItem("settings-tab") || (location.hash ? location.hash.replace("#", "") : "personal");
    } catch (e) {}
    this.switch(saved, false);
  },
  switch(tabId, save = true) {
    let pane = document.getElementById(`tab-pane-${tabId}`);
    if (!pane) {
      tabId = "personal";
      pane = document.getElementById("tab-pane-personal");
    }
    document.querySelectorAll(".settings-tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabId);
    });
    document.querySelectorAll(".settings-tab-pane").forEach((p) => {
      const match = p.id === `tab-pane-${tabId}`;
      p.hidden = !match;
      p.classList.toggle("active", match);
    });
    if (save) {
      try { localStorage.setItem("settings-tab", tabId); } catch (e) {}
    }
  },
};

const Settings = {
  async load() {
    try {
      const res = await api("/api/settings");
      document.getElementById("schedule-input").value = res.schedule;
      document.getElementById("offset-input").value = res.offset || 0;
      document.getElementById("retention-input").value = res.log_retention_days ?? 1;
      this.renderPreview(res);
      // 明文链路（非本机）下停用导入/导出并给出提示：后端同样会拦，
      // 这里只是让用户在点按钮前就知道原因。
      Backup.transportOk = res.backup_transport_ok !== false;
      Backup.applyTransportState();
    } catch (e) {}
  },
  preset(expr) { document.getElementById("schedule-input").value = expr; },
  presetOffset(min) { document.getElementById("offset-input").value = min; },
  presetRetention(days) { document.getElementById("retention-input").value = days; },
  /** 展示「下次执行」提示；多时间点时列出今日各时间点的实际时刻与随机量。 */
  renderPreview(res) {
    const el = document.getElementById("settings-preview");
    if (!el) return;
    if (!res || !res.next_run) { el.textContent = ""; return; }
    if (!res.has_accounts) {
      el.textContent = "暂无账号，到达时间也不会触发签到";
      return;
    }
    const fmtShift = (shift) => {
      if (!shift) return "";
      return `随机${shift < 0 ? "提前" : "延后"} ${Math.abs(shift)} 分钟`;
    };
    const fmtHM = (ts) => {
      const d = new Date(ts * 1000);
      const p = (n) => String(n).padStart(2, "0");
      return `${p(d.getHours())}:${p(d.getMinutes())}`;
    };
    const next = fmtDateTime(res.next_run);
    if (res.pending) {
      el.textContent = `今日计划时间（${next}）已到，即将自动执行`;
      return;
    }
    const slots = Array.isArray(res.today_slots) ? res.today_slots : [];
    let text;
    if (slots.length > 1) {
      // 多时间点：逐点展示今日实际时刻 + 各自的随机量（✓ 表示该时段已执行）
      const parts = slots.map((s) => {
        const sh = fmtShift(s.shift);
        return `${fmtHM(s.target)}${sh ? `（${sh}）` : ""}${s.done ? "✓" : ""}`;
      });
      text = `今日时间点：${parts.join(" / ")} · 下次自动签到：${next}`;
    } else {
      text = `下次自动签到：${next}`;
      const sh = slots.length === 1 ? fmtShift(slots[0].shift) : "";
      if (sh) text += `（${sh}）`;
    }
    if (res.tomorrow_first) {
      const sh = fmtShift(res.tomorrow_shift);
      text += ` · 明日首次约 ${fmtDateTime(res.tomorrow_first)}${sh ? `（${sh}）` : ""}`;
    }
    el.textContent = text;
  },
  async save() {
    const expr = document.getElementById("schedule-input").value.trim();
    const offset = document.getElementById("offset-input").value.trim();
    try {
      const res = await api("/api/settings", {
        method: "POST", body: { schedule: expr, offset: offset === "" ? 0 : offset },
      });
      toast("已保存，下次将按新时间执行", "ok");
      this.renderPreview(res);
    } catch (e) { toast(e.message, "err"); }
  },
  async saveRetention() {
    const raw = document.getElementById("retention-input").value.trim();
    try {
      await api("/api/settings", {
        method: "POST", body: { log_retention_days: raw },
      });
      toast(raw === "0" ? "已保存：日志不再自动清理" : `已保存：日志将保留 ${raw || 1} 天`, "ok");
    } catch (e) { toast(e.message, "err"); }
  },
};

