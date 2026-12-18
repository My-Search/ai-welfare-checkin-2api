/* AI福利自动签到系统 前端逻辑：调用日志 / 在线测试台 / 国际版设置 / 自动更新 / 同步 / 页面初始化。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- API 反代：Tab 分区 ---------- */
const ProxyTabs = {
  key: "proxy-tab",
  tabs: ["guide", "keys", "models", "logs"],
  current: "guide",
  init() {
    let saved = "guide";
    try {
      const hash = (location.hash || "").replace(/^#/, "");
      saved = this.tabs.includes(hash) ? hash : (localStorage.getItem(this.key) || "guide");
    } catch (e) {}
    this.switch(saved, false);
  },
  switch(tabId, save = true) {
    if (!this.tabs.includes(tabId)) tabId = "guide";
    const pane = document.getElementById(`proxy-tab-pane-${tabId}`);
    if (!pane) return;
    this.current = tabId;
    document.querySelectorAll(".proxy-tabs-bar .settings-tab-btn").forEach((btn) => {
      const active = btn.dataset.proxyTab === tabId;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
      btn.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll(".proxy-tab-pane").forEach((p) => {
      const active = p.id === `proxy-tab-pane-${tabId}`;
      p.hidden = !active;
      p.classList.toggle("active", active);
    });
    if (save) {
      try { localStorage.setItem(this.key, tabId); } catch (e) {}
      try { history.replaceState(null, "", `#${tabId}`); } catch (e) {}
    }
  },
  /** 顶部「刷新」：重新拉取本页数据（不强制打上游，强刷模型在「可用模型」分区内）。 */
  async refresh(btn) {
    if (btn) btn.disabled = true;
    try {
      await Promise.allSettled([ApiKeys.load(), ProxyLogs.loadLogs(), ProxyLogs.loadModels(false)]);
    } finally {
      if (btn) btn.disabled = false;
    }
  },
};

/* ---------- 调用日志 ---------- */
/** 模型显示模式的 localStorage 键（ProxyLogs 初始化时读取，故提到模块级）。 */
const MODEL_MODE_KEY = "proxy-model-mode";

const ProxyLogs = {
  /** 模型显示模式：'id' = 实际调用用的模型 ID（默认），'name' = 上游显示名。
      只影响展示，复制始终复制 ID（填客户端必须用 ID）。
      该偏好是纯本地展示项，存 localStorage（页面每次导航都是整页加载，
      不存的话切一次页面就被重置）；读写都兜异常，隐私模式下退回默认值。 */
  MODEL_MODE_KEY,
  modelMode: (() => {
    try {
      return localStorage.getItem(MODEL_MODE_KEY) === "name" ? "name" : "id";
    } catch (e) {
      return "id";
    }
  })(),
  async load() {
    this.loadLogs();
  },
  copyBase() {
    const url = document.getElementById("proxy-base-url").textContent;
    navigator.clipboard.writeText(url)
      .then(() => toast("已复制 Base URL", "ok")).catch(() => toast("复制失败", "err"));
  },
  /** 切换模型显示模式并重渲染（数据已在 lastStatus 里，无需重拉上游）。 */
  setModelMode(mode) {
    if (mode !== "id" && mode !== "name") return;
    this.modelMode = mode;
    try { localStorage.setItem(this.MODEL_MODE_KEY, mode); } catch (e) { /* 忽略 */ }
    this.syncModelMode();
    const cat = (this.lastStatus && this.lastStatus.catalog) || null;
    if (cat) this.renderCatalog(cat);
  },
  /** 同步分段按钮的选中态与 aria 状态。 */
  syncModelMode() {
    for (const m of ["id", "name"]) {
      const b = document.getElementById(`model-mode-${m}`);
      if (!b) continue;
      const on = this.modelMode === m;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  },
  /** 该模型在「名称」模式下展示的文本：优先上游 name，缺失/占位（"-"）回退 ID。
      返回 {text, isName}，isName 用于决定是否加等宽样式与提示。 */
  modelLabel(m) {
    const fallback = { text: m.id, isName: false };
    if (this.modelMode !== "name") return fallback;
    const name = String(m.name || "").trim();
    // 占位名（Trae 的 sagitta/aquila 下发 "-"、空串）没有展示价值，回退 ID
    if (!name || name === "-") return fallback;
    return { text: name, isName: true };
  },
  filterKeyword: "",
  filterModels(kw) {
    this.filterKeyword = (kw || "").trim().toLowerCase();
    const cat = (this.lastStatus && this.lastStatus.catalog) || null;
    if (cat) this.renderCatalog(cat);
  },
  /** 可用模型块：按平台分区渲染，支持复制单个模型名。 */
  renderCatalog(catalog) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    if (!catalog || !catalog.length) {
      el.innerHTML = `<div class="muted">暂无模型信息。</div>`;
      return;
    }
    const kw = this.filterKeyword;
    const filtered = kw
      ? catalog.map((g) => ({
          ...g,
          models: (g.models || []).filter((m) =>
            m.id.toLowerCase().includes(kw) || (m.name && m.name.toLowerCase().includes(kw))
          ),
        })).filter((g) => g.models.length > 0)
      : catalog;

    if (!filtered.length) {
      el.innerHTML = `<div class="muted" style="padding:16px 0;">未找到匹配「${esc(kw)}」的模型。</div>`;
      return;
    }
    el.innerHTML = filtered.map((g) => {
      const src = g.source;
      let badge, meta = "";
      if (src === "dynamic") {
        badge = `<span class="tag ok">实时拉取</span>`;
        if (g.fetched_at) meta = `<span class="muted model-meta">更新于 ${fmtTime(g.fetched_at)}</span>`;
      } else if (src === "builtin") {
        badge = `<span class="tag">内置列表</span>`;
        meta = `<span class="muted model-meta">该平台未接入动态模型清单，恒用内置表；模型名透传，未列出的同样可直接调用</span>`;
      } else if (src === "static") {
        badge = `<span class="tag fail">拉取失败</span>`;
        meta = `<span class="muted model-meta" title="${esc(g.error || "")}">已回退默认列表${g.error ? " · " + esc(g.error) : ""}</span>`;
      } else {
        badge = `<span class="tag">默认列表</span>`;
        meta = `<span class="muted model-meta">点击「刷新模型」获取该账号真实可用模型</span>`;
      }
      // 默认显示实际调用的模型 ID（等宽字体），切到「名称」后显示上游显示名；
      // 倍率始终拼在右侧、用更淡的灰色与主体区分。复制始终复制 ID。
      const chips = g.models.map((m) => {
        const rate = fmtRate(m.rate);
        const rateHtml = rate
          ? ` <span class="model-rate">(${esc(rate)})</span>` : "";
        const { text, isName } = this.modelLabel(m);
        // 悬停时补齐「另一种写法」，便于对照 ID 与名称
        const alt = isName
          ? `ID：${m.id}`
          : (m.name && m.name !== m.id ? `名称：${m.name}` : "");
        const title = [alt, rate ? `消耗倍率 ${rate}` : "", "点击复制模型 ID"]
          .filter(Boolean).join(" · ");
        const cls = isName ? "model-chip is-name" : "model-chip";
        // catalog 快照里的 m.id 已是「平台/模型」完整调用名（catalog_snapshot
        // 统一加了前缀），这里不能再拼一次 g.platform——否则测试台会发出
        // workbuddy/workbuddy/x，编排层剥掉一层后上游仍收到 workbuddy/x（11102）。
        const modelFull = esc(m.id);
        return `<div class="${cls}" role="button" tabindex="0"
            data-model="${esc(m.id)}" data-model-full="${modelFull}" title="${esc(title)}">
          <span class="model-chip-label">${esc(text)}${rateHtml}</span>
          <span class="model-chip-actions">
            <button type="button" class="icon-btn chip-act" title="复制模型 ID" aria-label="复制模型 ID" data-act="copy">${svgIcon("copy")}</button>
            <button type="button" class="icon-btn chip-act" title="在测试台测试该模型" aria-label="在测试台测试该模型" data-act="test">${svgIcon("play")}</button>
          </span>
        </div>`;
      }).join("");
      return `<div class="model-group">
        <div class="model-group-head">
          ${platformIcon(g.platform)}
          <span class="model-group-name">${esc(g.label)}</span>
          ${badge}
          <span class="muted model-count">${g.models.length} 个</span>
          ${meta}
        </div>
        <div class="model-chips">${chips}</div>
      </div>`;
    }).join("");
    el.querySelectorAll(".model-chip").forEach((c) => {
      const doCopy = () => navigator.clipboard.writeText(c.dataset.model)
        .then(() => toast(`已复制 ${c.dataset.model}`, "ok")).catch(() => toast("复制失败", "err"));
      // 整块点击（含键盘 Enter/空格）复制模型 ID；点内部操作按钮时不触发
      c.onclick = (e) => {
        if (e.target.closest(".model-chip-actions")) return;
        doCopy();
      };
      c.onkeydown = (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        if (e.target.closest(".model-chip-actions")) return;
        e.preventDefault();
        doCopy();
      };
      c.querySelectorAll("[data-act]").forEach((b) => {
        b.onclick = (e) => {
          e.stopPropagation();
          if (b.dataset.act === "test") {
            ProxyPlayground.openWith(c.dataset.modelFull);
          } else {
            doCopy();
          }
        };
      });
    });
  },
  async loadModels(force) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    this.syncModelMode();   // 回显上次选择的显示模式（纯本地偏好）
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
      body.innerHTML = res.logs.map((l) => {
        // 路由来源：入口模型调用才有 route_source；直连有 member_model 但无
        // route_source；老日志两者皆空。latency / speed 是 v1.0.9 历史日志的
        // 来源标注（这两种方式已下线），保留映射以便旧记录仍可读。
        let routeTag = "";
        if (l.route_source === "sticky") {
          routeTag = ` <span class="tag" title="粘性命中：本次会话固定使用该成员">粘性</span>`;
        } else if (l.route_source === "sticky_fallback") {
          routeTag = ` <span class="tag fail" title="粘性回退：命中成员失败后由组内其他成员承接">粘性回退</span>`;
        } else if (l.route_source === "latency") {
          routeTag = ` <span class="tag" title="最小首字节：优先使用首字最快的成员">最快首字</span>`;
        } else if (l.route_source === "latency_fallback") {
          routeTag = ` <span class="tag fail" title="最快成员失败后由其余成员承接">首字回退</span>`;
        } else if (l.route_source === "speed") {
          routeTag = ` <span class="tag" title="最大输出速度：优先使用输出最快的成员">最快输出</span>`;
        } else if (l.route_source === "speed_fallback") {
          routeTag = ` <span class="tag fail" title="最快输出成员失败后由其余成员承接">速度回退</span>`;
        } else if (l.route_source === "circuit_open") {
          routeTag = ` <span class="tag fail" title="入口模型下所有平台账号均不可用，未向上游发送请求">熔断跳过</span>`;
        }
        const memberHtml = l.member_model && l.member_model !== l.model
          ? ` <span class="muted proxy-account-name">→ ${esc(l.member_model)}</span>` : "";
        return `
        <tr>
          <td class="muted">${fmtTime(l.created_at)}</td>
          <td>${esc(l.key_name || "—")}</td>
          <td>${esc(l.model || "—")}${routeTag}${memberHtml}</td>
          <td>${l.platform
            ? `<span class="tag ${l.platform}">${PLATFORM_LABEL[l.platform] || l.platform}</span>${l.account_name ? ` <span class="proxy-account-name muted">${esc(l.account_name)}</span>` : ""}`
            : "—"}</td>
          <td>${l.stream ? "流式" : "非流式"}</td>
          <td>${l.status === "ok"
            ? `<span class="tag ok">成功${l.completion_tokens != null ? ` · ${l.completion_tokens} tok` : ""}</span>`
            : `<span class="tag fail tag-reason" title="${esc(l.error || "")}">失败${l.error ? ` · ${esc(shortText(l.error))}` : ""}</span>`}</td>
        </tr>`;
      }).join("");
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

/* ---------- API 在线测试台 (Playground) ---------- */
const ProxyPlayground = {
  open() {
    this.openWith();
  },
  /** 打开测试台并预选模型。modelFull 为「平台/模型」，与「调用模型」下拉框
      的选项值一致；不传则维持下拉框原有默认项。预选后聚焦提示词输入框，
      方便直接修改后点「发送请求」。弹窗立即显示，鉴权 Key 列表缺失时
      （如聚合路由页没有 Key 表格）先补拉再填充下拉框。 */
  async openWith(modelFull) {
    const modal = document.getElementById("modal-playground");
    if (!modal) return;
    document.getElementById("playground-result").hidden = true;
    modal.hidden = false;
    if (!ApiKeys.list.length) {
      try { await ApiKeys.load(); } catch (e) { /* 拉取失败时 populateKeys 给出提示 */ }
    }
    this.populateKeys();
    this.populateModels();
    if (modelFull) {
      this.selectModel(modelFull);
      const prompt = document.getElementById("playground-prompt");
      if (prompt) prompt.focus();
    }
  },
  /** 在下拉框中选中目标模型；精确值缺失时按「/模型ID」后缀兜底匹配。 */
  selectModel(modelFull) {
    const sel = document.getElementById("playground-model");
    if (!sel) return;
    const opts = Array.from(sel.options);
    if (opts.some((o) => o.value === modelFull)) { sel.value = modelFull; return; }
    const suffix = "/" + String(modelFull).split("/").pop();
    const hit = opts.find((o) => o.value.endsWith(suffix));
    if (hit) sel.value = hit.value;
  },
  close() {
    const modal = document.getElementById("modal-playground");
    if (modal) modal.hidden = true;
  },
  populateKeys() {
    const sel = document.getElementById("playground-key");
    if (!sel) return;
    const keys = (ApiKeys.list || []).filter((k) => k.enabled);
    if (!keys.length) {
      sel.innerHTML = `<option value="">(暂无可用 Key，请先创建并启用 Key)</option>`;
      return;
    }
    sel.innerHTML = keys.map((k) =>
      `<option value="${esc(k.key)}">${esc(k.name)} (${esc(k.key.slice(0, 10))}…)</option>`
    ).join("");
  },
  populateModels() {
    const sel = document.getElementById("playground-model");
    if (!sel) return;
    const cat = (ProxyLogs.lastStatus && ProxyLogs.lastStatus.catalog) || [];
    const options = [];
    cat.forEach((g) => {
      (g.models || []).forEach((m) => {
        // 选项值直接用快照里的完整调用名（已带平台前缀）；展示去掉前缀避免
        // 出现「WorkBuddy / workbuddy/xxx」这种平台名重复。
        const full = String(m.id || "");
        const bare = full.includes("/") ? full.slice(full.indexOf("/") + 1) : full;
        options.push(`<option value="${esc(full)}">${esc(g.label)} / ${esc(bare)}${m.name && m.name !== bare ? ' (' + esc(m.name) + ')' : ''}</option>`);
      });
    });
    if (!options.length) {
      sel.innerHTML = `<option value="workbuddy/glm-5.2">workbuddy/glm-5.2</option><option value="trae/DeepSeek-V4-Pro">trae/DeepSeek-V4-Pro</option>`;
      return;
    }
    sel.innerHTML = options.join("");
  },
  async send() {
    const key = document.getElementById("playground-key").value;
    if (!key) { toast("请先选择或创建有效的 API Key", "err"); return; }
    const model = document.getElementById("playground-model").value;
    const prompt = document.getElementById("playground-prompt").value.trim();
    if (!prompt) { toast("请输入测试提示词", "err"); return; }
    const stream = document.getElementById("playground-stream").checked;

    const resBox = document.getElementById("playground-result");
    const badge = document.getElementById("playground-status-badge");
    const meta = document.getElementById("playground-meta-info");
    const out = document.getElementById("playground-output");
    const sendBtn = document.getElementById("playground-send-btn");

    resBox.hidden = false;
    badge.className = "tag";
    badge.textContent = "请求中…";
    meta.textContent = "";
    out.textContent = "";
    sendBtn.disabled = true;

    const t0 = performance.now();
    try {
      const resp = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${key}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          model,
          messages: [{ role: "user", content: prompt }],
          stream,
        }),
      });

      const elapsed = Math.round(performance.now() - t0);
      if (!resp.ok) {
        const errText = await resp.text();
        badge.className = "tag fail";
        badge.textContent = `${resp.status} ${resp.statusText}`;
        meta.textContent = `耗时 ${elapsed}ms`;
        out.textContent = errText || "请求失败";
        return;
      }

      badge.className = "tag ok";
      badge.textContent = `${resp.status} OK`;
      meta.textContent = `耗时 ${elapsed}ms`;

      if (stream) {
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let fullContent = "";
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() || "";
          for (const line of lines) {
            const tr = line.trim();
            if (!tr || tr.startsWith(":")) continue;
            if (tr === "data: [DONE]") break;
            if (tr.startsWith("data: ")) {
              try {
                const parsed = JSON.parse(tr.slice(6));
                const delta = parsed.choices?.[0]?.delta?.content || "";
                fullContent += delta;
                out.textContent = fullContent;
              } catch (e) {}
            }
          }
        }
        if (!fullContent) out.textContent = "(流式传输完成，未产生文本内容)";
      } else {
        const data = await resp.json();
        const content = data.choices?.[0]?.message?.content || JSON.stringify(data, null, 2);
        out.textContent = content;
        if (data.usage) {
          meta.textContent += ` · 输入: ${data.usage.prompt_tokens || 0} / 输出: ${data.usage.completion_tokens || 0} tokens`;
        }
      }
    } catch (e) {
      badge.className = "tag fail";
      badge.textContent = "网络错误";
      out.textContent = e.message;
    } finally {
      sendBtn.disabled = false;
    }
  },
};

/* ---------- WorkBuddy 国际版全局设置（仅管理员可见/可改） ----------
 * 值存在后端 meta 表，读取按请求实时生效——改完不用重启服务。
 * 候选模型用 datalist 提示（来自后端缓存，不打网络），并标出免费档：
 * 每日活跃模型应保持免费档，否则账号额度耗尽后连每日活跃都跑不动。 */
const WbIntl = {
  async load() {
    if (!document.getElementById("wbintl-daily-model")) return;  // 非管理员页面没有这块
    try {
      this.apply(await api("/api/settings/wbintl"));
    } catch (e) { /* 非管理员或网络抖动：静默，不影响设置页其它块 */ }
  },
  apply(res) {
    if (!res) return;
    document.getElementById("wbintl-daily-model").value = res.daily_model || "";
    document.getElementById("wbintl-daily-web").checked = !!res.daily_web;
    document.getElementById("wbintl-web-timeout").value = res.web_turn_timeout ?? "";
    this.renderModels(res.models || []);
    this.renderStatus(res);
  },
  renderModels(models) {
    const list = document.getElementById("wbintl-model-list");
    if (!list) return;
    list.innerHTML = models.map((m) => {
      const rate = typeof m.rate === "number" ? `x${m.rate.toFixed(2)}` : "";
      const tag = m.rate === 0 ? "免费档" : rate;
      const label = [m.name ? `${m.id}（${m.name}）` : m.id, tag]
        .filter(Boolean).join(" · ");
      return `<option value="${esc(m.id)}">${esc(label)}</option>`;
    }).join("");
  },
  // 哪些项还没被面板覆盖过（仍吃环境变量/内置默认），让管理员一眼看出当前来源
  renderStatus(res) {
    const el = document.getElementById("wbintl-status");
    if (!el) return;
    const ov = res.overridden || {};
    const fromDefault = [];
    if (!ov.daily_model) fromDefault.push("每日活跃模型");
    if (!ov.daily_web) fromDefault.push("网页通道开关");
    if (!ov.web_turn_timeout) fromDefault.push("等待上限");
    el.textContent = fromDefault.length
      ? `未覆盖项仍用环境变量/内置默认：${fromDefault.join("、")}`
      : "三项均由面板设置";
  },
  payload() {
    return {
      wbintl_daily_model: document.getElementById("wbintl-daily-model").value.trim(),
      wbintl_daily_web: document.getElementById("wbintl-daily-web").checked,
      wbintl_web_turn_timeout: document.getElementById("wbintl-web-timeout").value.trim(),
    };
  },
  async save() {
    const btn = document.getElementById("wbintl-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/wbintl", { method: "POST", body: this.payload() });
      this.apply(res);
      toast("国际版设置已保存并立即生效", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },
  async reset() {
    if (!confirm("把国际版三项设置全部恢复为默认值？")) return;
    try {
      this.apply(await api("/api/settings/wbintl/reset", { method: "POST", body: {} }));
      toast("已恢复默认值", "ok");
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 插件自动更新（仅管理员） ----------
 * Magpie 插件默认自动更新；后台按间隔检查
 * 市场目录，只更新检测到新版本的已安装插件。开关存 meta，立即生效。
 * 支持「立即检查更新」与最近一轮报告展示（逐插件结果与目录告警）。 */
const PluginAutoUpdate = {
  async load() {
    if (!document.getElementById("plugin-autoupdate-magpie")) return;  // 非管理员页面没有这块
    try {
      this.apply(await api("/api/settings/plugins"));
      await this.loadReport();
    } catch (e) { /* 非管理员或网络抖动：静默 */ }
  },
  apply(res) {
    if (!res) return;
    const values = res.autoupdate || {};
    document.getElementById("plugin-autoupdate-magpie").checked = values.magpie !== false;
    this.renderStatus(res);
  },
  renderStatus(res) {
    const el = document.getElementById("plugin-autoupdate-status");
    if (!el) return;
    const values = res.autoupdate || {};
    const overridden = res.overridden || {};
    const state = [
      values.magpie === false ? "Magpie 已关闭" : "Magpie 自动更新",
    ];
    const defaults = [];
    if (!overridden.magpie) defaults.push("Magpie");
    const interval = Number(res.interval_hours ?? 6);
    const timer = interval <= 0 ? "后台检查已关闭（环境变量）" : `每 ${interval} 小时检查`;
    el.textContent = state.join(" · ") + ` · ${timer}`
      + (defaults.length ? `（${defaults.join("、")}仍用默认开启）` : "");
  },
  async loadReport() {
    const el = document.getElementById("plugin-autoupdate-report");
    if (!el) return;
    try {
      const res = await api("/api/settings/plugins/report");
      this.renderReport(res.report);
    } catch (e) { /* 静默 */ }
  },
  renderReport(report) {
    const el = document.getElementById("plugin-autoupdate-report");
    if (!el) return;
    if (!report || !report.checked_at) { el.textContent = ""; return; }
    const items = report.items || [];
    const parts = [`最近检查 ${fmtTime(report.checked_at)}`];
    if (!items.length) {
      parts.push("（无已安装插件）");
    } else {
      const counts = { updated: 0, failed: 0, skip: 0 };
      for (const item of items) {
        if (item.action === "updated") counts.updated++;
        else if (item.action === "failed") counts.failed++;
        else counts.skip++;
      }
      parts.push(`更新 ${counts.updated} · 失败 ${counts.failed} · 跳过 ${counts.skip}`);
    }
    const warnings = (report.warnings || []).length;
    if (warnings) parts.push(`目录告警 ${warnings} 条`);
    el.textContent = parts.join(" · ");
  },
  async checkNow() {
    const btn = document.getElementById("plugin-autoupdate-check");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/plugins/check", { method: "POST", body: {} });
      this.renderReport(res.report);
      const counts = (res.report.results || []).filter((r) => r.ok).length;
      toast(`检查完成：更新 ${counts} 个插件`, counts ? "ok" : "");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  payload() {
    return {
      magpie: document.getElementById("plugin-autoupdate-magpie").checked,
    };
  },
  async save() {
    const btn = document.getElementById("plugin-autoupdate-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/plugins", { method: "POST", body: this.payload() });
      this.apply(res);
      toast("插件自动更新设置已保存", "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  async reset() {
    if (!confirm("把 Magpie 插件的自动更新恢复为默认开启？")) return;
    try {
      const res = await api("/api/settings/plugins/reset", { method: "POST", body: {} });
      this.apply(res);
      toast("已恢复默认：Magpie 插件自动更新", "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  },
};

/* ---------- 反代冷却消除（仅管理员） ----------
 * 每平台三选一：关闭（默认）/ 无差别消除 / 有余额消除。
 * 平台参与反代的账号「全部冷却」时按所选模式解冷却，
 * 后端在冷却发生的那一刻判定并执行（见 pool.maybe_clear_platform_cooldowns）。 */
const CooldownClear = {
  choices: [],
  async load() {
    const box = document.getElementById("cooldown-platforms");
    if (!box) return;   // 非管理员页面没有这块
    try {
      const res = await api("/api/settings/cooldown");
      this.choices = res.choices || [];
      const modes = res.modes || {};
      const labels = res.mode_labels || { off: "关闭", any: "无差别消除", balance: "有余额消除" };
      box.innerHTML = this.choices.map((c) => {
        const mode = modes[c.id] || "off";
        const opts = Object.entries(labels).map(([v, t]) =>
          `<option value="${esc(v)}" ${v === mode ? "selected" : ""}>${esc(t)}</option>`).join("");
        return `
        <label class="cooldown-mode">
          <span class="cooldown-mode-name">${esc(c.label)}</span>
          <select class="input cooldown-mode-select" data-platform="${esc(c.id)}">${opts}</select>
        </label>`;
      }).join("");
      this.renderStatus(res);
    } catch (e) { /* 非管理员或网络抖动：静默 */ }
  },
  renderStatus(res) {
    const el = document.getElementById("cooldown-status");
    if (!el) return;
    const modes = res.modes || {};
    const on = Object.values(modes).filter((m) => m && m !== "off");
    el.textContent = on.length
      ? `已对 ${on.length} 个平台启用自动解冷却`
      : "当前全部平台关闭（保持既有行为）";
  },
  payload() {
    const box = document.getElementById("cooldown-platforms");
    const out = {};
    box.querySelectorAll("select[data-platform]").forEach((s) => { out[s.dataset.platform] = s.value; });
    return out;
  },
  async save() {
    const btn = document.getElementById("cooldown-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/cooldown", {
        method: "POST", body: { modes: this.payload() },
      });
      this.renderStatus(res);
      toast("冷却消除设置已保存并立即生效", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },
};

/* ---------- WebDAV 数据同步 ----------
 * 后台每 N 分钟自动双向同步账号/分组/自定义提供商；这里负责配置与手动触发。
 * 口令字段永远不回显（后端只回 has_password / has_passphrase），留空 = 保持不变。
 * 同步文件经同步口令做端到端 AES-256-GCM 加密，WebDAV 只见密文。 */
const WebdavSync = {
  state: null,

  async load() {
    if (!document.getElementById("sync-url")) return;   // 非设置页
    try {
      this.state = await api("/api/sync/settings");
      this.render(this.state);
    } catch (e) { /* 未登录/网络抖动：静默 */ }
  },

  render(res) {
    const set = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.value = val ?? "";
    };
    set("sync-url", res.url);
    set("sync-username", res.username);
    set("sync-directory", res.directory);
    set("sync-filename", res.filename || "wc-checkin-sync.json");
    set("sync-interval", res.interval_minutes || 5);
    set("sync-ca-bundle", res.ca_bundle);
    const check = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.checked = !!val;
    };
    check("sync-enabled", res.enabled);
    check("sync-allow-insecure-tls", res.allow_insecure_tls);
    check("sync-allow-plain-http", res.allow_plain_http);
    const auth = document.getElementById("sync-auth-type");
    if (auth) auth.value = res.auth_type || "basic";
    // 口令输入框永远清空（不回显）；用 placeholder 提示「已设置」
    const pwd = document.getElementById("sync-password");
    if (pwd) pwd.placeholder = res.has_password
      ? "密码已设置（留空 = 保持不变）" : "密码（留空 = 不使用认证）";
    const pass = document.getElementById("sync-passphrase");
    if (pass) pass.placeholder = res.has_passphrase
      ? "同步口令已设置（留空 = 保持不变）" : "同步口令（至少 8 位，两台机器必须相同）";
    this.renderStatus(res);
  },

  renderStatus(res, extra) {
    const el = document.getElementById("sync-status");
    if (!el) return;
    // 「撤销上次删除」按钮只在有可回滚快照时出现（含删除的轮次才会存快照）
    const undo = document.getElementById("sync-undo");
    if (undo) undo.hidden = !res.has_snapshot;
    const lines = [];
    if (extra) lines.push(extra);
    if (!res.configured) {
      lines.push("尚未配置：填写地址、账号与同步口令后点「保存同步设置」。");
    } else {
      const parts = [];
      parts.push(res.enabled ? "自动同步已启用" : "自动同步已关闭");
      parts.push(`间隔 ${res.interval_minutes} 分钟`);
      if (res.records) parts.push(`已跟踪 ${res.records} 条记录`);
      if (res.last_ok_at) parts.push(`上次成功 ${fmtDateTime(res.last_ok_at)}`);
      else if (res.last_run_at) parts.push(`上次运行 ${fmtDateTime(res.last_run_at)}`);
      lines.push(parts.join(" · "));
      if (res.last_error) lines.push(`⚠️ 上次错误：${res.last_error}`);
      if (res.configured && !res.has_passphrase) {
        lines.push("⚠️ 尚未设置同步口令——没有它无法加密同步文件。");
      }
    }
    el.hidden = false;
    el.className = "notice " + (res.last_error || (extra && extra.startsWith("⚠️"))
      ? "notice-error" : "notice-info");
    el.textContent = lines.join("\n");
    el.style.whiteSpace = "pre-line";
  },

  payload() {
    const val = (id) => {
      const el = document.getElementById(id);
      return el ? el.value.trim() : "";
    };
    const checked = (id) => {
      const el = document.getElementById(id);
      return !!(el && el.checked);
    };
    const body = {
      url: val("sync-url"),
      username: val("sync-username"),
      directory: val("sync-directory"),
      filename: val("sync-filename"),
      auth_type: val("sync-auth-type") || "basic",
      interval_minutes: parseInt(val("sync-interval"), 10) || 5,
      ca_bundle: val("sync-ca-bundle"),
      enabled: checked("sync-enabled"),
      allow_plain_http: checked("sync-allow-plain-http"),
      allow_insecure_tls: checked("sync-allow-insecure-tls"),
    };
    // 口令留空 = 保持原值，因此不放进请求体（后端只认非空值）
    const pwd = val("sync-password");
    if (pwd) body.password = pwd;
    const pass = val("sync-passphrase");
    if (pass) body.passphrase = pass;
    return body;
  },

  async save() {
    const btn = document.getElementById("sync-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/sync/settings", { method: "POST", body: this.payload() });
      this.state = res;
      this.render(res);
      toast("同步设置已保存", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },

  async test() {
    const btn = document.getElementById("sync-test");
    // 必须先存原文案再覆盖，否则结束时会把「测试中…」当成原文案恢复回去
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 测试中…`; }
    try {
      const res = await api("/api/sync/test", { method: "POST", body: this.payload() });
      const bits = [`✓ 连接成功（${res.tls ? "TLS 加密链路" : "明文链路"}）`];
      bits.push(res.file_exists ? "远端已有同步文件" : "远端尚无同步文件（首次同步将创建）");
      if (res.passphrase_ok === false) bits.push("⚠️ " + (res.warning || "同步口令与远端文件不匹配"));
      this.renderStatus(this.state || {}, bits.join(" · "));
      toast("WebDAV 连接正常", "ok");
    } catch (e) {
      this.renderStatus(this.state || {}, "⚠️ " + e.message);
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async run() {
    const btn = document.getElementById("sync-run");
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 同步中…`; }
    try {
      const res = await api("/api/sync/run", { method: "POST", body: {} });
      const s = res.stats || {};
      const a = res.applied || {};
      const parts = [];
      if (a.accounts_created) parts.push(`新增 ${a.accounts_created} 个账号`);
      if (a.accounts_updated) parts.push(`更新 ${a.accounts_updated} 个账号`);
      if (a.accounts_deleted) parts.push(`删除 ${a.accounts_deleted} 个账号`);
      if (a.groups_created) parts.push(`新增 ${a.groups_created} 个分组`);
      if (a.providers_created) parts.push(`新增 ${a.providers_created} 个提供商`);
      // 智能同步的自愈动作（误清库拉回 / 远端文件回退修复）
      if (s.restored_local) parts.push(`从远端恢复 ${s.restored_local} 条`);
      if (s.healed_remote) parts.push(`修复远端 ${s.healed_remote} 条`);
      if (s.deleted_remote || s.deleted_local) parts.push(`传播删除 ${res.deleted ?? (s.deleted_remote + s.deleted_local)} 条`);
      const msg = parts.length ? parts.join("，") : "两边数据已一致，无需改动";
      this.renderStatus(this.state || {}, `✓ 同步完成：${msg}（共 ${res.records} 条记录）`);
      toast("同步完成", "ok");
      await this.load();
      if (location.pathname === "/dashboard") Tree.load();
    } catch (e) {
      this.renderStatus(this.state || {}, "⚠️ " + e.message);
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async restoreSnapshot() {
    if (!confirm("撤销上一轮含删除的同步？\n\n本地与远端将回滚到删除前的快照，之后新增的内容不受影响。")) return;
    const btn = document.getElementById("sync-undo");
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 撤销中…`; }
    try {
      const res = await api("/api/sync/restore-snapshot", { method: "POST", body: { confirm: true } });
      const n = (res.keys || []).length || (res.applied ? res.applied.accounts_created : 0);
      toast("已撤销上一轮删除", "ok");
      this.renderStatus(this.state || {}, `✓ 已回滚到删除前快照（本轮涉及 ${n} 条删除）`);
      await this.load();
      if (location.pathname === "/dashboard") Tree.load();
    } catch (e) {
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async reset() {
    if (!confirm("清除本机的 WebDAV 同步配置与同步水位？\n\n远端文件不会被删除（另一台机器可能还在使用）。")) return;
    try {
      await api("/api/sync/reset", { method: "POST", body: { confirm: true } });
      toast("已清除同步配置", "ok");
      await this.load();
    } catch (e) { toast(e.message, "err"); }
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

document.addEventListener("DOMContentLoaded", async () => {
  await ensurePlatformMeta();
  // 「?」气泡与额度条共用同一套 tooltip：全站初始化一次，
  // 否则聚合路由页的说明图标点了没反应。
  CreditTooltip.init();
  const path = location.pathname;
  if (path === "/dashboard") Dashboard.init();
  else if (path === "/logs-view") Logs.load();
  else if (path === "/proxy-view") { ProxyTabs.init(); ApiKeys.load(); ProxyLogs.load(); ProxyLogs.loadModels(); }
  else if (path === "/settings-view") { SettingsTabs.init(); Settings.load(); Users.load(); WbIntl.load(); PluginAutoUpdate.load(); CooldownClear.load(); WebdavSync.load(); }
  else if (path === "/plugins-view") { PluginTabs.init(); PlatformCenter.load(); PluginMarket.load(); }

  // 全局快捷键 Ctrl+K / Cmd+K 快速定位搜索框
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      const s = document.getElementById("tree-search") || document.getElementById("model-search-input");
      if (s) {
        e.preventDefault();
        // 模型搜索框位于「可用模型」Tab 内：先切到该 Tab 再聚焦，隐藏元素无法获得焦点
        const hiddenPane = s.closest && s.closest(".proxy-tab-pane[hidden]");
        if (hiddenPane && typeof ProxyTabs !== "undefined") ProxyTabs.switch("models");
        s.focus();
        s.select();
      }
    }
  });
});

// 浏览器从 bfcache 恢复页面时可能还原表单值：搜索框只是纯前端过滤，
// 清掉值并恢复 readonly（防浏览器自动填充后再触发一次过滤）。
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  for (const id of ["market-search", "model-search-input"]) {
    const q = document.getElementById(id);
    if (!q) continue;
    q.value = "";
    q.setAttribute("readonly", "");
  }
  if (typeof PluginMarket !== "undefined" && document.getElementById("market-search")) {
    PluginMarket.applyFilter();
  }
  if (typeof ProxyLogs !== "undefined") ProxyLogs.filterModels("");
});
