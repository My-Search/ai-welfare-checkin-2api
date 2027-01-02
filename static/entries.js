/* 聚合路由：反代实时流向可视化 + 右侧配置抽屉。
 *
 * 页面主体只展示「聚合路由视图」（入口模型泳道 + 直连临时卡片）；
 * 点击任意入口泳道时从右侧滑出配置抽屉，编辑入口模型、成员与模型库。
 *
 * 数据来源：
 *  - GET  /api/entries              入口模型列表 + 可拖拽的模型清单（按平台分组）
 *  - POST/PATCH/DELETE /api/entries…  入口模型与成员的增删改
 *  - GET  /api/entries/flow/stream  反代实时流向（SSE）
 *
 * 舞台的两种形态（与后端 service.chat_completions 的分支一一对应）：
 *  - **入口模型常驻泳道**：每个入口模型固定一条泳道。同一入口模型上并发的多个
 *    请求**聚合到这一条泳道**里展示——泳道上的流动点数量 = 并发数，点速 =
 *    吞吐（并发越高越快），成员胶囊显示聚合后的状态与成功/失败次数。
 *    泳道常驻，点击泳道即从右侧滑出该入口模型的配置抽屉。
 *  - **直连临时卡片**：客户端直接请求 平台/模型 时，按「平台/模型」聚合出一张
 *    临时卡片（同一个直连模型的多个并发请求也只占一张），处理完淡出并移除。
 */
/** 思考强度档位（与后端 routing.EFFORT_LEVELS 对齐）。 */
const EFFORT_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"];
const EFFORT_LABELS = {
  none: "none（关闭思考）", minimal: "minimal", low: "low", medium: "medium",
  high: "high", xhigh: "xhigh", max: "max",
};
/** 路由方式（与后端 routing.ROUTING_MODES 对齐）：value -> 展示名。 */
const ROUTING_MODES = {
  ordered: "顺序",
  sticky: "粘性",
};
const ROUTING_NOTES = {
  ordered: "从第一个成员开始依次尝试，某个成员全部账号失败才换下一个；权重不影响顺序。",
  sticky: "同一会话优先固定命中同一成员（加权一致性哈希，权重越大越容易命中），失败仍会回退。",
};
/** 成员方式（与后端 entry_sync.MEMBER_MODES 对齐）。 */
const MEMBER_MODES = {
  manual: "手动（拖拽添加与排序）",
  rule: "规则（按规则自动同步）",
};
const MEMBER_MODE_NOTE = "手动：从下方模型库拖入、拖拽或按 ↑↓ 排序。"
  + "规则：成员由规则决定——命中的模型自动加入、不再命中的自动移除；"
  + "成员顺序按「账号管理」里拖拽保存的平台顺序排列。"
  + "规则方式下点「保存并同步」手动触发，新平台 / 新账号加入时也会自动同步。";
/** 并发测活按钮的说明；按钮只显示图标，完整语义放在 title / aria-label。 */
const MEMBER_TEST_TIP = "并发测活：对全部成员（含已停用）发起最小请求，快速检查是否可用；会消耗少量上游额度";
/** 单成员测活：只测这一行，不碰其它成员；同样会消耗少量上游额度。 */
const MEMBER_ONE_TEST_TIP = "单独测活：只对这个成员（含已停用）发一条最小请求，不消耗其它成员的额度；会消耗少量上游额度";
/** 请求点走完单程的时长（毫秒）。去程比回程稍慢，读起来像「发出 → 返回」。 */
const TOKEN_OUT_MS = 1400;
const TOKEN_BACK_MS = 1100;

const Entries = {
  entries: [],
  sources: [],
  /** 平台显示名：固定平台查 PLATFORM_LABEL；custom:<id> 用模型清单分组的 label */
  sourcePlatformLabel(platform) {
    if (String(platform).startsWith("custom:")) {
      const g = (this.sources || []).find((x) => x.platform === platform);
      return (g && g.label) || platform;
    }
    return PLATFORM_LABEL[platform] || platform;
  },
  selectedId: "",
  /** 模型清单显示模式（id / name），与「API 反代」页共用同一偏好键。 */
  modelMode: (() => {
    try {
      return localStorage.getItem(MODEL_MODE_KEY) === "name" ? "name" : "id";
    } catch (e) {
      return "id";
    }
  })(),
  _sourcesLoaded: false,
  _cards: new Map(),          // 直连聚合 key -> { el, flows: Map, timers, linkKey }
  _lanes: new Map(),          // 入口模型 id -> { flows: Map, doneAt: [], failAt: [], linkKeys }
  _es: null,
  _dragMember: "",
  _dragEntry: "",
  _dragRef: "",
  _ruleDrafts: new Map(),   // 入口 id -> 尚未保存的规则草稿（重绘/切页不丢）
  _dragY: null,
  _scrollRaf: 0,
  _tokens: new Map(),         // flow id -> 请求点（一条请求一颗点）
  _tokenRaf: 0,

  // ---------------------------------------------------------------- 数据加载
  async load(forceSources = false) {
    // 重绘详情面板会重建规则输入框：先把未保存草稿按入口收好，避免
    // 点「刷新模型」/ 切成员开关时把正在编辑的规则弄丢。
    const ruleBox = document.getElementById("entry-rule-text");
    if (ruleBox && this.selectedId) this._ruleDrafts.set(this.selectedId, ruleBox.value);
    try {
      const res = await api(`/api/entries${forceSources ? "?refresh=1" : ""}`);
      this.entries = res.entries || [];
      if (!this._sourcesLoaded || forceSources) {
        this.sources = res.sources || [];
        this._sourcesLoaded = true;
        // 同步给在线测试台：聚合路由页没有反代页的 model-catalog，
        // 测试台的「调用模型」下拉框依赖 ProxyLogs.lastStatus.catalog，
        // 两份清单同源（后端同一份模型表），直接复用避免重复拉取。
        if (typeof ProxyLogs !== "undefined") ProxyLogs.lastStatus = { catalog: this.sources };
      }
      if (this.selectedId && !this.entries.some((e) => e.id === this.selectedId)) {
        this.selectedId = "";
        this.closeDrawer(true);
      }
      this.renderLanes();
      this.renderDetail();
      this.renderPalette();
    } catch (e) {
      const wrap = document.getElementById("rt-lanes");
      if (wrap) wrap.innerHTML = `<div class="rt-idle muted">${esc(e.message)}</div>`;
      const el = document.getElementById("entry-detail");
      if (el) el.innerHTML = `<div class="muted">${esc(e.message)}</div>`;
    }
  },

  async reloadSources(btn) {
    if (btn) btn.disabled = true;
    const el = document.getElementById("model-palette");
    if (el) el.innerHTML = `<div class="muted"><span class="spinner spinner-sm"></span> 正在拉取上游模型…</div>`;
    try { await this.load(true); toast("模型清单已刷新", "ok"); }
    catch (e) { toast(e.message, "err"); }
    finally { if (btn) btn.disabled = false; }
  },
  current() {
    return this.entries.find((e) => e.id === this.selectedId) || null;
  },

  select(id) {
    if (!id) return;
    if (this.selectedId !== id) {
      const box = document.getElementById("entry-rule-text");
      if (box && this.selectedId) this._ruleDrafts.set(this.selectedId, box.value);
      this.selectedId = id;
      this.renderLanes();
      this.renderDetail();
    }
    this.openDrawer();
  },

  // --------------------------------------------------------- 右侧配置抽屉
  openDrawer() {
    const drawer = document.getElementById("entry-drawer");
    const mask = document.getElementById("entry-drawer-mask");
    if (!drawer || !mask) return;
    drawer.classList.add("open");
    drawer.setAttribute("aria-hidden", "false");
    mask.classList.add("open");
    document.body.classList.add("rt-drawer-open");
    const body = document.getElementById("entry-drawer-body");
    if (body) body.scrollTop = 0;
    this.setAutosaveState("");
    const closeBtn = drawer.querySelector(".rt-drawer-close");
    if (closeBtn) closeBtn.focus({ preventScroll: true });
  },
  /** 关闭右侧抽屉；skipRender=true 用于 load()/删除后由调用方自行重绘。 */
  closeDrawer(skipRender) {
    const drawer = document.getElementById("entry-drawer");
    const mask = document.getElementById("entry-drawer-mask");
    if (!drawer) return;
    // 关闭前把未保存的规则草稿存好，并让正在编辑的输入框失焦提交（自动保存）
    const box = document.getElementById("entry-rule-text");
    if (box && this.selectedId) this._ruleDrafts.set(this.selectedId, box.value);
    const active = document.activeElement;
    if (active && drawer.contains(active) && typeof active.blur === "function") active.blur();
    drawer.classList.remove("open");
    drawer.setAttribute("aria-hidden", "true");
    if (mask) mask.classList.remove("open");
    document.body.classList.remove("rt-drawer-open");
    if (skipRender) return;
    this.selectedId = "";
    this.renderLanes();
    this.renderDetail();
  },
  bindDrawer() {
    if (this._drawerBound) return;
    this._drawerBound = true;
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      const modal = document.getElementById("modal-entry");
      if (modal && !modal.hidden) return;   // 新建弹窗打开时 Esc 不关闭抽屉
      const drawer = document.getElementById("entry-drawer");
      if (drawer && drawer.classList.contains("open")) {
        ev.preventDefault();
        this.closeDrawer();
      }
    });
  },

  // ------------------------------------------------------- 拖拽时自动滚动
  /* 抽屉打开时滚动抽屉内容区（模型库在下方、成员列表在上方），
     平时滚动窗口；拖到可视区上下边缘时自动滚，否则跨屏拖放必须靠人手
     一边按住一边滚轮，实际不可用。 */
  startDragScroll() {
    if (this._scrollRaf) return;
    const tick = () => {
      const y = this._dragY;
      this._scrollRaf = 0;
      if (y === null || y === undefined) return;
      const drawer = document.getElementById("entry-drawer");
      const drawerBody = document.getElementById("entry-drawer-body");
      const inDrawer = Boolean(drawer && drawerBody && drawer.classList.contains("open"));
      const rect = inDrawer
        ? drawerBody.getBoundingClientRect()
        : { top: 0, bottom: window.innerHeight };
      const edge = inDrawer
        ? Math.min(96, Math.max(56, (rect.bottom - rect.top) * 0.18))
        : Math.min(140, Math.max(70, window.innerHeight * 0.16));
      let dy = 0;
      if (y < rect.top + edge) dy = -Math.ceil((rect.top + edge - y) / 5) - 3;
      else if (y > rect.bottom - edge) dy = Math.ceil((y - (rect.bottom - edge)) / 5) + 3;
      if (dy) {
        if (inDrawer) drawerBody.scrollTop += dy;
        else window.scrollBy(0, dy);
        this._scrollRaf = requestAnimationFrame(tick);
      }
    };
    this._scrollRaf = requestAnimationFrame(tick);
  },

  stopDragScroll() {
    if (this._scrollRaf) cancelAnimationFrame(this._scrollRaf);
    this._scrollRaf = 0;
    this._dragY = null;
  },
  bindDragScroll() {
    if (this._dragBound) return;
    this._dragBound = true;
    const track = (ev) => {
      if (ev.clientY === undefined) return;
      this._dragY = ev.clientY;
      if (!this._scrollRaf) this.startDragScroll();
    };
    document.addEventListener("dragover", track, true);
    document.addEventListener("drag", track, true);
    document.addEventListener("dragend", () => this.stopDragScroll(), true);
    document.addEventListener("drop", () => this.stopDragScroll(), true);
    window.addEventListener("blur", () => this.stopDragScroll());
    // 换横竖屏 / 拉窗口宽度会改变单行还是堆叠布局：竖干位置、点的路径都依赖
    // 真实几何，静置时不会再有 SSE 事件来触发重绘，必须自己重算一次。
    // 用 rAF 合并连续 resize，避免拖动窗口时每帧都重排。
    let raf = 0;
    window.addEventListener("resize", () => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        for (const e of this.entries) this.paintLane(e.id);
        this.startTokenTick();
      });
    });
  },

  // ======================================================= 聚合：把多条 flow 合成一个视图
  /* 同一入口模型上的并发请求只画一条泳道，所以先把这些 flow 折叠成：
     并发数、成功/失败数、吞吐、客户端、成员状态。 */
  aggregate(flows, fallbackMembers) {
    const now = Date.now() / 1000;
    const running = flows.filter((f) => f.state === "running");
    const done = flows.filter((f) => f.state === "done");
    const failed = flows.filter((f) => f.state === "failed");

    // 客户端：不同 Key / 会话去重，最多展示两个
    const clients = [];
    for (const f of running.concat(done, failed)) {
      const n = f.key_name || "客户端";
      if (!clients.includes(n)) clients.push(n);
    }

    // 成员：按 平台/模型 合并状态。running > ok > failed > idle；
    // 同一成员在多次请求里的成功/失败次数单独累计，便于看出「谁在扛」。
    // 「命中 / 回退」不是成员属性而是**这一刻的请求归属**：后端在发请求前就
    // 把命中者标 sticky、其余成员全标 sticky_fallback，若照搬就会一上来同时
    // 显示「命中 + 回退」。这里只统计正在 running 的那个成员，命中者失败、
    // 回退成员接手后，命中标注随 running 消失，回退标注才出现。
    const map = new Map();
    const order = [];
    const seen = new Set();
    const push = (platform, model) => {
      const key = `${platform}/${model}`;
      if (!seen.has(key)) { seen.add(key); order.push(key); }
      if (!map.has(key)) {
        map.set(key, { platform, model, running: 0, ok: 0, failed: 0,
                       sticky: 0, fallback: 0, probe: 0, overloaded: 0 });
      }
      return map.get(key);
    };
    // 用最近一次 flow 的成员顺序作为展示顺序（它反映当前实际尝试顺序）
    const latest = running[0] || flows[0] || null;
    const source = latest && latest.members && latest.members.length
      ? latest.members : (fallbackMembers || []);
    for (const m of source) push(m.platform, m.model);
    for (const f of flows) {
      (f.members || []).forEach((m) => {
        const rec = push(m.platform, m.model);
        if (m.state === "running") rec.running += 1;
        else if (m.state === "ok") rec.ok += 1;
        else if (m.state === "failed") rec.failed += 1;
        // 并发满载（后端 overloaded 状态）：不是失败，是「暂让别人先走，
        // 轮到自己时仍会硬尝试」（顺序模式排到队尾，粘性模式保持会话顺序）
        else if (m.state === "overloaded") rec.overloaded += 1;
        // 只有「此刻正在被这条请求使用」的成员才带首选/回退标注：
        // 后端给整条成员队列都预置了 source，直接用会把还没轮到的成员
        // 也画成「回退」，且首选者失败后仍然挂着「命中」。
        if (m.state === "running") {
          if (m.source && !m.source.endsWith("_fallback")) rec.sticky += 1;
          else if (m.source) rec.fallback += 1;
        }
      });
    }
    const members = order.map((k, i) => {
      const m = map.get(k);
      let state = "";
      if (m.running) state = "running";
      else if (m.ok) state = "ok";
      else if (m.failed) state = "failed";
      return { ...m, state, index: i + 1 };
    });

    const oldest = running.length
      ? Math.max(0, now - Math.min(...running.map((f) => f.started || now))) : 0;
    const accounts = [];
    for (const f of running) {
      const a = (f.members || []).find((m) => m.account);
      if (a && !accounts.includes(a.account)) accounts.push(a.account);
    }
    return {
      running: running.length, done: done.length, failed: failed.length,
      clients, members, oldest, accounts,
      state: running.length ? "running"
        : (failed.length && !done.length ? "failed" : (done.length ? "done" : "idle")),
      sticky: Boolean((latest && latest.sticky) || (running[0] || {}).sticky),
    };
  },

  /** 吞吐：近 20 秒完成的请求折算成「每分钟」。只用于展示节奏，不参与路由。 */
  rateOf(rec) {
    if (!rec) return 0;
    const now = Date.now() / 1000;
    rec.doneAt = (rec.doneAt || []).filter((t) => now - t <= 30);
    const recent = rec.doneAt.filter((t) => now - t <= 20).length;
    return Math.round(recent * 3);           // 20s 窗口 × 3 = 每分钟
  },

  // --------------------------------------------------------------- 流动连线（点）
  /* 连线自身的虚线：状态靠 data-state 上色。点不再按并发数复制 ——
     一条请求只有一颗点，由 paintTokens 沿真实路径移动。 */
  paintLink(link, { state }) {
    if (!link) return;
    link.dataset.key = `0|${state}`;
    link.dataset.state = state;
  },

  // ============================================================ 实时流向：入口泳道
  renderLanes() {
    const wrap = document.getElementById("rt-lanes");
    if (!wrap) return;
    const alive = new Set(this.entries.map((e) => e.id));
    for (const id of [...this._lanes.keys()]) if (!alive.has(id)) this._lanes.delete(id);
    const cnt = document.getElementById("rt-entry-count");
    if (cnt) cnt.textContent = this.entries.length ? `${this.entries.length} 个入口模型` : "";

    if (!this.entries.length) {
      wrap.dataset.layout = "";
      wrap.innerHTML = `<div class="rt-idle muted">还没有入口模型。点右上角「新建入口模型」，点击任意泳道即可在右侧面板配置成员与路由方式。</div>`;
      return;
    }
    // 只重建骨架（entries 数量/顺序变化时）；同一入口模型的请求更新只改内容，
    // 不动 DOM 结构，动画才不会被打断。
    const want = this.entries.map((e) => e.id).join(",");
    if (wrap.dataset.layout === want) {
      this.entries.forEach((e) => this.paintLane(e.id));
      return;
    }
    wrap.dataset.layout = want;
    wrap.innerHTML = "";
    for (const e of this.entries) {
      const lane = document.createElement("div");
      lane.className = "rt-lane";
      lane.dataset.entry = e.id;
      // 泳道同时是入口模型的「配置卡」：可拖动排序、可拖入模型、点击滑出右侧配置
      lane.draggable = true;
      lane.tabIndex = 0;
      lane.setAttribute("role", "button");
      lane.innerHTML = `
        <div class="rt-lane-top">
          <span class="rt-lane-grip" title="拖动排序">≡</span>
          <span class="rt-lane-name"></span>
          <span class="rt-lane-tags"></span>
          <span class="rt-lane-pills"></span>
          <span class="rt-lane-state"></span>
          <span class="rt-lane-cfg" aria-hidden="true">${svgIcon("cog")}<span>配置</span></span>
        </div>
        <div class="rt-lane-body">
          <div class="rt-node rt-node-src">
            <b class="rt-src-name"><span class="rt-node-icon">${svgIcon("desktop")}</span><span class="rt-src-text"></span></b>
            <small class="rt-src-sub"></small>
          </div>
          <div class="rt-link rt-link-1"><i class="rt-arrow"></i></div>
          <div class="rt-node rt-node-entry">
            <b class="rt-entry-name"><span class="rt-node-icon">${svgIcon("gateway")}</span><span class="rt-entry-text"></span></b>
            <small class="rt-entry-sub"></small>
          </div>
          <div class="rt-link rt-link-2"><i class="rt-arrow"></i></div>
          <div class="rt-fan">
            <ol class="rt-branches"></ol>
          </div>
          <div class="rt-tokens"><i class="rt-rail" hidden></i></div>
        </div>`;
      wrap.appendChild(lane);
      this.paintLane(e.id);
    }
    this.bindLanes();
  },

  laneRec(id) {
    let rec = this._lanes.get(id);
    if (!rec) { rec = { flows: new Map(), doneAt: [], failAt: [] }; this._lanes.set(id, rec); }
    return rec;
  },

  paintLane(entryId) {
    const e = this.entries.find((x) => x.id === entryId);
    const lane = document.querySelector(`.rt-lane[data-entry="${CSS.escape(entryId)}"]`);
    if (!e || !lane) return;

    const rec = this.laneRec(entryId);
    const now = Date.now() / 1000;
    // 后端会回收被遗弃的活动 flow 且不广播 remove，这里按同一上限自清，
    // 避免泳道永远停在「处理中」（正常请求最长 600s，不会误伤）。
    for (const [fid, f] of [...rec.flows.entries()]) {
      if (f.state === "running" && now - (f.started || now) > 900) rec.flows.delete(fid);
    }
    const flows = [...rec.flows.values()];
    const agg = this.aggregate(flows, e.members.map((m) => ({
      platform: m.platform, model: m.model, enabled: m.enabled })));
    // 分支树要能看出「这个成员已停用」，序号也按配置顺序（回退顺序）标，
    // 而不是按 flow 里「粘性命中者排第一」的尝试顺序。
    const cfgByKey = new Map(e.members.map((m, i) => [`${m.platform}/${m.model}`, { ...m, pos: i + 1 }]));
    agg.members.forEach((m) => {
      const cfg = cfgByKey.get(`${m.platform}/${m.model}`);
      m.enabled = !cfg || cfg.enabled !== false;
      m.circuitOpen = Boolean(
        cfg && (cfg.availability || {}).state === "circuit_open");
      if (cfg) m.index = cfg.pos;
    });
    const rate = this.rateOf(rec);

    lane.dataset.state = agg.state;
    lane.classList.toggle("active", e.id === this.selectedId);
    lane.classList.toggle("off", !e.enabled);
    lane.setAttribute("aria-label", `入口模型 ${e.name}，点击在右侧面板配置`);

    lane.querySelector(".rt-lane-name").textContent = e.name;
    // 覆盖了思考强度时把目标档位也标在泳道头，一眼看出「这次不是客户端说了算」
    const effortBadge = e.effort_mode && e.effort_mode !== "off" && e.reasoning_effort
      ? `<span class="badge badge-effort" title="${esc(this.effortNote(e.effort_mode, e.reasoning_effort))}">
           ${esc(e.reasoning_effort === "none" ? "无思考" : e.reasoning_effort)}</span>` : "";
    // 路由方式徽章：顺序是默认行为，不占版面；其余三种一眼可辨。
    const mode = e.routing_mode || (e.sticky ? "sticky" : "ordered");
    const modeBadge = mode !== "ordered"
      ? `<span class="badge badge-routing badge-routing-${mode}"
                title="${esc(ROUTING_NOTES[mode] || "")}">${esc(ROUTING_MODES[mode] || mode)}</span>`
      : "";
    lane.querySelector(".rt-lane-tags").innerHTML =
      modeBadge + effortBadge +
      `${e.enabled ? "" : `<span class="badge badge-off">已停用</span>`}`;

    // 右侧小药丸只放「进度」类数字（耗时 / 吞吐 / 成败计数），
    // 「处理中」这种状态交给最右的徽章说，避免同一行重复两遍。
    const pills = [];
    if (agg.running && agg.oldest >= 1) {
      pills.push(`<span class="rt-pill">${agg.oldest.toFixed(agg.oldest < 10 ? 1 : 0)}s</span>`);
    }
    if (rate) pills.push(`<span class="rt-pill">${rate}/分</span>`);
    lane.querySelector(".rt-lane-pills").innerHTML = pills.join("");
    // 状态徽章：空闲时「已选中」要能和普通「空闲」区分开，否则两个灰底
    // 徽章长得一模一样，选中态只能靠边框颜色去猜。
    const stateEl = lane.querySelector(".rt-lane-state");
    const selected = e.id === this.selectedId;
    stateEl.textContent = this.stateLabel(agg, selected);
    stateEl.classList.toggle("selected", selected && agg.state === "idle");

    // 第一段：客户端 → 入口模型
    lane.querySelector(".rt-src-text").textContent =
      agg.clients.length ? agg.clients.slice(0, 2).join(" / ") : "等待请求";
    lane.querySelector(".rt-src-sub").textContent =
      agg.clients.length
        ? (agg.clients.length > 2 ? `${agg.clients.length} 个客户端` : "客户端")
        : (e.description || "暂无请求");

    // 第二段：入口模型自身
    lane.querySelector(".rt-entry-text").textContent = e.name;
    lane.querySelector(".rt-entry-sub").textContent =
      agg.running ? `入口模型 · ${agg.running} 并发`
        : `入口模型 · ${e.members.length} 个成员`;

    // 连线本身只保留虚线 + 状态配色；流动的点改成「一条请求一个 token」，
    // 由 paintTokens 沿真实路径从客户端走到成员，请求结束后同一颗点原路回流。
    this.paintLink(lane.querySelector(".rt-link-1"), { state: agg.state });
    this.paintLink(lane.querySelector(".rt-link-2"), { state: agg.state });

    this.paintBranches(lane.querySelector(".rt-branches"), agg);
    this.paintRail(lane);
    this.paintTokens(lane, flows);
  },

  /** 窄屏（单列堆叠）时，三段节点竖排，横向连线已被 CSS 隐藏：
      补一条从客户端中线贯通到最后一条分支中线的竖干，让请求点有「线」可顺。
      位置按真实几何写入（与 tokenPath 同一坐标系），所以点和线严格重合；
      宽屏仍是原来的横向虚线，竖干直接收起。 */
  paintRail(lane) {
    const rail = lane.querySelector(".rt-rail");
    if (!rail) return;
    const box = lane.querySelector(".rt-tokens");
    const src = lane.querySelector(".rt-node-src");
    const entry = lane.querySelector(".rt-node-entry");
    const fan = lane.querySelector(".rt-fan");
    if (!box || !src || !entry || !fan) { rail.hidden = true; return; }

    // 先判定布局并切换 class，再量几何：.stacked 会改变分支行的左边距，
    // 若反过来（先量后切）写进去的位置会与随后画点的坐标差 28px。
    const base = box.getBoundingClientRect();
    const sr0 = src.getBoundingClientRect();
    const er0 = entry.getBoundingClientRect();
    const stacked = er0.top - base.top >= sr0.bottom - base.top - 4;
    lane.classList.toggle("stacked", stacked);
    if (!stacked) { rail.hidden = true; return; }

    const rect = (el) => el.getBoundingClientRect();
    const fr = rect(fan);
    const rows = [...lane.querySelectorAll(".rt-branch")];
    const last = rows.length ? rect(rows[rows.length - 1]) : rect(entry);
    const x = Math.round(fr.left - base.left);
    // 顶端接「客户端」图标中心、底端接最后一条分支行中线：与 tokenPath 的
    // 起终点同高，点和线才严丝合缝（图标坐在干上，所以顶端就是源点）。
    const topIcon = rect(src.querySelector(".rt-node-icon") || src.querySelector("b") || src);
    const top = topIcon.top - base.top + topIcon.height / 2;
    const bottom = last.top - base.top + last.height / 2;
    rail.hidden = false;
    // 竖干用 1px 左边框画，视觉中心在 left+0.5；tokenPath 里的 railX 也按
    // round+0.5 算，两边严格重合（差 0.5px 时点会看起来「贴边」）。
    rail.style.left = `${x}px`;
    rail.style.top = `${top}px`;
    rail.style.height = `${Math.max(1, bottom - top)}px`;
  },

  /** 状态徽章文案：处理中带上并发数，空闲时区分「已选中」与普通空闲。 */
  stateLabel(agg, selected) {
    if (agg.state === "running") return agg.running > 1 ? `处理中 ×${agg.running}` : "处理中";
    if (agg.state === "done") return agg.done > 1 ? `完成 ×${agg.done}` : "完成";
    if (agg.state === "failed") return agg.failed > 1 ? `失败 ×${agg.failed}` : "失败";
    return selected ? "配置中" : "空闲";
  },

  /** 分支树：入口模型向右分叉，每条分支指向一个真实模型（平台/模型）。
      分支只画虚线和状态配色，点由 paintTokens 统一定位（一条请求一颗点）。
      节点按成员 key 复用，否则每次 flow 事件都会重建 DOM、动画从头播放。 */
  paintBranches(list, agg) {
    if (!list) return;
    const members = agg.members;
    if (!members.length) {
      // 成员被删空时，旧的 branch 行也要一起清掉，否则会留下悬空的分支
      list.querySelectorAll(".rt-branch").forEach((r) => r.remove());
      if (!list.querySelector(".rt-lane-empty")) {
        list.innerHTML = `<li class="rt-lane-empty">还没有成员，点击此泳道在右侧配置添加</li>`;
      }
      return;
    }
    const empty = list.querySelector(".rt-lane-empty");
    if (empty) empty.remove();

    // 有请求时把活跃成员排前面，让眼睛先看到正在扛流量的那个；
    // 序号仍用配置顺序（m.index），不随展示顺序变化。
    const ordered = members.slice().sort((a, b) => {
      const rank = (m) => (m.running ? 0 : m.ok ? 1 : m.failed ? 2 : 3);
      return rank(a) - rank(b);
    });
    const seen = new Set();
    let last = null;
    for (const m of ordered) {
      const key = `${m.platform}/${m.model}`;
      seen.add(key);
      let row = [...list.querySelectorAll(".rt-branch")]
        .find((r) => r.dataset.key === key);
      if (!row) {
        row = document.createElement("li");
        row.className = "rt-branch";
        row.dataset.key = key;
        row.innerHTML = `<span class="rt-branch-link"><i class="rt-arrow"></i></span>
          <span class="rt-lane-mem"><span class="rt-lane-mem-idx"></span>
            <span class="rt-mem-icon"></span>
            <code></code>
            <span class="rt-mem-counts"></span>
            <span class="rt-mem-tags"></span>
          </span>`;
      }
      // 保持展示顺序：按 ordered 顺序重新插入（已有的节点只是移动，不重建）
      const at = last ? last.nextSibling : list.firstChild;
      if (at !== row) list.insertBefore(row, at);
      last = row;

      row.dataset.state = m.state || "";
      const mem = row.querySelector(".rt-lane-mem");
      mem.dataset.state = m.state || "";
      mem.classList.toggle("off", !m.enabled);
      mem.title = `${key}${m.enabled ? "" : " · 已停用"}`;
      row.querySelector(".rt-lane-mem-idx").textContent = m.index;
      const icon = row.querySelector(".rt-mem-icon");
      const iconHtml = platformIcon(m.platform);
      if (icon.innerHTML !== iconHtml) icon.innerHTML = iconHtml;
      row.querySelector("code").textContent = m.model || "直连";

      const counts = [];
      if (m.running) counts.push(`<span class="rt-mem-count run">${m.running}</span>`);
      if (m.ok) counts.push(`<span class="rt-mem-count ok">${m.ok}</span>`);
      if (m.failed) counts.push(`<span class="rt-mem-count err">${m.failed}</span>`);
      row.querySelector(".rt-mem-counts").innerHTML = counts.join("");

      const tags = [];
      // 命中 / 回退互斥：同一个成员在同一时刻只可能是其中一种身份。
      // （aggregate 已只统计 running 的成员，正常情况下也只会有一个计数）
      if (m.circuitOpen) tags.push(`<i class="rt-mem-tag circuit">熔断中</i>`);
      else if (m.overloaded) tags.push(`<i class="rt-mem-tag overload">并发满</i>`);
      else if (m.sticky) tags.push(`<i class="rt-mem-tag sticky">首选</i>`);
      else if (m.fallback) tags.push(`<i class="rt-mem-tag fallback">回退</i>`);
      if (!m.enabled) tags.push(`<i class="rt-mem-tag off">停用</i>`);
      row.querySelector(".rt-mem-tags").innerHTML = tags.join("");

      const state = m.running ? "running" : m.ok ? "done" : m.failed ? "failed" : "idle";
      this.paintLink(row.querySelector(".rt-branch-link"), { state });
    }
    for (const row of [...list.querySelectorAll(".rt-branch")]) {
      if (!seen.has(row.dataset.key)) row.remove();
    }
  },

  /* ======================================================================== 请求点
     一条请求 = 一颗点。点沿真实路径移动：
       去程（请求）：客户端 → 入口模型 → 命中成员的那条分支；
       回程（响应）：同一颗点原路从右向左退回客户端，
                     用颜色区分成功（绿）与失败（红）。
     位置由元素几何算出来，所以泳道宽窄变化、分支换行都能自动贴合。 */
  tokenEl(lane, fid) {
    let box = lane.querySelector(".rt-tokens");
    if (!box) {
      box = document.createElement("div");
      box.className = "rt-tokens";
      lane.querySelector(".rt-lane-body").appendChild(box);
    }
    let el = box.querySelector(`[data-flow="${CSS.escape(fid)}"]`);
    // 同一个 flow id 在淡出期间又收到事件：那颗正在淡出的点不能再复用，
    // 否则新请求会顶着 opacity:0 的旧元素跑（看起来「不显示」）。
    if (el && el.dataset.phase === "done") { el.remove(); el = null; }
    if (!el) {
      el = document.createElement("i");
      el.className = "rt-token";
      el.dataset.flow = fid;
      box.appendChild(el);
    }
    return el;
  },

  /** 一条请求当前处在哪个阶段、该接到哪个成员分支上。
      - out：请求已发出、还没拿到成员（连到入口模型就停一下）
      - wait：已选中成员，正在等上游（停在分支起点，缓慢呼吸）
      - back：已拿到响应，原路回流
  */
  tokenPhase(f) {
    const members = f.members || [];
    const hit = members.find((m) => m.state === "running")
      || members.find((m) => m.state === "ok")
      || members.find((m) => m.state === "failed")
      || null;
    const reached = members.some((m) => m.state && m.state !== "idle");
    return { hit, reached };
  },

  /** 把「客户端 → 入口模型 → 成员」读成一条真实折线（坐标相对 `.rt-tokens`，
      也就是泳道的 padding box——点就是画在这个坐标系里的）。
      宽屏时三段在同一行，路线是「横向 → 竖脊 → 分支横线」；
      窄屏（单列堆叠）时三段纵向排列，路线是「沿左列主干往下 → 分支横线」。
      点必须贴着这些虚线走：直接连一条斜线会穿过中间的空白区，看起来悬在半空。 */
  tokenPath(lane, memberKey) {
    const box = lane.querySelector(".rt-tokens");
    const base = (box || lane).getBoundingClientRect();
    const rel = (el) => {
      const r = el.getBoundingClientRect();
      return { x: r.left - base.left, y: r.top - base.top, w: r.width, h: r.height,
               cy: r.top - base.top + r.height / 2 };
    };
    const src = lane.querySelector(".rt-node-src");
    const entry = lane.querySelector(".rt-node-entry");
    const fan = lane.querySelector(".rt-fan");
    if (!src || !entry || !fan) return null;

    const sr = rel(src);
    const er = rel(entry);
    const fr = rel(fan);
    // 单列堆叠（手机/窄屏）：入口模型被排到客户端下面一行，整条流向变成竖的
    const stacked = er.y >= sr.y + sr.h - 4;
    const branch = memberKey
      ? [...lane.querySelectorAll(".rt-branch")].find((b) => b.dataset.key === memberKey) : null;
    const br = branch ? rel(branch.querySelector(".rt-branch-link")) : null;

    // 主干 x：与分支竖脊同列。取整规则必须与 paintRail 相同（都是相对
    // .rt-tokens 的 left 再 round + 0.5），否则点会与竖干差半个像素。
    const railX = Math.round(fr.x) + 0.5;
    const branchY = br ? br.cy : er.cy;
    const pts = [];
    const push = (x, y) => {
      const last = pts[pts.length - 1];
      if (last && Math.abs(last.x - x) < 0.5 && Math.abs(last.y - y) < 0.5) return;
      pts.push({ x, y });
    };

    // 堆叠布局里两个节点图标就坐在竖干上（CSS 把图标绝对定位到干上），
    // 所以源点/终点直接用图标中心；宽屏图标仍在文字行内，用节点中线。
    const srcIcon = rel(src.querySelector(".rt-node-icon") || src);
    const entryIcon = rel(entry.querySelector(".rt-node-icon") || entry);
    if (stacked) {
      // 源点就是「客户端」图标本身 → 沿竖干下行。只画竖干、不从图标出发的话，
      // 点会凭空出现在干上，回程也会走到干顶就消失，而不是拐回客户端图标。
      push(railX, srcIcon.cy);
    } else {
      // 宽屏：三段在同一行，横线从客户端节点左边缘出发，经入口模型到分支竖脊
      push(sr.x, sr.cy);
      push(railX, sr.cy);
    }
    if (branch) {
      // 走到成员那一行，再横进胶囊。少了这个拐点，点会从连线末端斜穿到胶囊上。
      push(railX, branchY);
      push(br.x + br.w - 6, branchY);
    } else if (stacked) {
      // 还没有命中成员（或成员全被禁用）：沿竖干走到入口模型图标就停
      push(railX, entryIcon.cy);
    } else {
      // 宽屏且无成员：停在入口模型节点
      push(er.x + er.w * 0.5, er.cy);
    }

    // 按各段实际长度累加，点沿折线走时视觉上仍是匀速的
    const cum = [0];
    for (let i = 1; i < pts.length; i += 1) {
      cum.push(cum[i - 1] + Math.max(1, Math.hypot(
        pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y)));
    }
    const total = cum[cum.length - 1];
    // 「分叉口」= 入口模型所在处的进度。回退换成员时点退回这里、再沿新分支
    // 往下走，而不是从客户端整条重走（那看起来像一条新请求），也不是直接
    // 跳到新分支那一行（那看起来像瞬移）。
    const forkLen = stacked
      ? Math.max(0, entryIcon.cy - srcIcon.cy)
      : Math.max(0, er.x + er.w * 0.5 - sr.x);
    return { pts, cum, total,
             forkT: total > 0 ? Math.min(0.95, forkLen / total) : 0 };
  },

  /** 关键帧：把「走完整条折线的进度 t（0→1）」映射成泳道内坐标。 */
  tokenPoint(path, t) {
    const { pts, cum, total } = path;
    if (!pts.length) return { x: 0, y: 0 };
    let left = Math.min(1, Math.max(0, t)) * total;
    for (let i = 1; i < pts.length; i += 1) {
      const seg = cum[i] - cum[i - 1];
      if (left <= seg || i === pts.length - 1) {
        const k = seg > 0 ? Math.min(1, left / seg) : 1;
        return { x: pts[i - 1].x + (pts[i].x - pts[i - 1].x) * k,
                 y: pts[i - 1].y + (pts[i].y - pts[i - 1].y) * k };
      }
      left -= seg;
    }
    const last = pts[pts.length - 1];
    return { x: last.x, y: last.y };
  },

  /** 请求点的统一绘制入口：为每条活动请求维护一颗点。
      动画由 startTokenTick 的 rAF 循环按时间推进（路径依赖真实布局，
      且分支会换行，CSS keyframes 只能沿直线跑，没法在分叉处拐弯）。 */
  paintTokens(lane, flows) {
    const box = lane.querySelector(".rt-tokens");
    if (!box) return;
    const alive = new Set();
    const now = performance.now();
    for (const f of flows) {
      alive.add(f.id);
      const { hit } = this.tokenPhase(f);
      const key = hit ? `${hit.platform}/${hit.model}` : null;
      let tok = this._tokens.get(f.id);
      if (!tok) {
        // 已经结束的请求不再补点。结束的 flow 会在泳道里多留约 3 秒，期间每次
        // 重绘都会走到这里；若补一颗新点，它会以 t=0 停在源点、随即淡出，
        // 看起来就像「回程走到源点后凭空冒个点又消失」。
        if (f.state !== "running") continue;
        tok = { el: this.tokenEl(lane, f.id), phase: "out", t: 0, from: 0,
                outStart: now, key, lane };
        this._tokens.set(f.id, tok);
      }
      const prevKey = tok.key;
      tok.key = key;
      tok.lane = lane;

      if (f.state === "running") {
        if (tok.phase === "back") {
          // 同一条请求又回到处理中（回退到下一个成员）：从当前位置重新出发
          tok.phase = "out";
          tok.outStart = now - tok.t * TOKEN_OUT_MS;
        } else if (prevKey && prevKey !== key) {
          // 换了承接成员（回退）：点已经走到分叉口，从分叉口往下一条分支走，
          // 而不是从客户端整条重走一遍，否则看起来像一条新请求。
          tok.t = Math.min(tok.t, this.forkProgress(lane, key));
          tok.outStart = now - tok.t * TOKEN_OUT_MS;
        }
        tok.el.dataset.phase = "out";
        tok.el.dataset.state = "out";
      } else if (tok.phase !== "back") {
        // 拿到响应：同一颗点从「当时走到哪」原路退回起点
        tok.phase = "back";
        tok.backStart = now;
        tok.backFrom = tok.t;
        tok.ok = f.state === "done";
        tok.el.dataset.state = tok.ok ? "return-ok" : "return-err";
        tok.el.dataset.phase = "back";
      }
    }
    for (const [fid, tok] of [...this._tokens.entries()]) {
      if (!alive.has(fid) && tok.phase !== "back") {
        // flow 被后端回收（已经不在列表里）：让这颗点当场原路退回并淡出，
        // 而不是突然消失。仍留在 _tokens 里，由 advanceTokens 走完回程后移除。
        tok.phase = "back";
        tok.backStart = now;
        tok.backFrom = tok.t;
        tok.ok = true;
        tok.el.dataset.state = "return-ok";
        tok.el.dataset.phase = "back";
      }
    }
    this.startTokenTick();
  },

  /** 分叉口在整条路径上的进度（0~1）：回退换成员时从这里接着往下走。
      必须用「新成员」的分支几何算，否则拿不到那条分支的位置。 */
  forkProgress(lane, key) {
    const path = this.tokenPath(lane, key);
    return path ? path.forkT : 0;
  },

  /** 按当前时间推进所有点并落位。抽成独立方法：rAF 循环只负责按时调用它，
      这样逻辑本身可以脱离动画帧单独验证。返回仍在动的点数。 */
  advanceTokens(now) {
    let live = 0;
    for (const [fid, tok] of this._tokens.entries()) {
      const lane = tok.lane;
      if (!lane || !lane.isConnected) { tok.el.remove(); this._tokens.delete(fid); continue; }
      if (tok.phase === "out") {
        tok.t = Math.min(1, Math.max(0, (now - tok.outStart) / TOKEN_OUT_MS));
      } else {
        const k = Math.min(1, Math.max(0, (now - tok.backStart) / TOKEN_BACK_MS));
        tok.t = tok.backFrom * (1 - k);
        if (k >= 1) {
          // 回程走完：先落到起点（客户端节点）再淡出，别在离终点还有几像素的
          // 位置直接 remove —— 那样看起来像「走到半路就消失」。
          const path = this.tokenPath(lane, tok.key);
          if (path) {
            const pos = this.tokenPoint(path, 0);
            tok.el.style.transform =
              `translate(${pos.x.toFixed(1)}px, ${pos.y.toFixed(1)}px)`;
          }
          tok.el.dataset.phase = "done";
          // 交给 CSS 的 opacity 过渡淡出，过一会儿再摘掉节点；
          // 立即 remove 会让「落位」这一帧根本没机会画出来。
          const el = tok.el;
          setTimeout(() => el.remove(), 220);
          this._tokens.delete(fid);
          continue;
        }
      }
      const path = this.tokenPath(lane, tok.key);
      if (!path) continue;
      const pos = this.tokenPoint(path, tok.t);
      tok.el.style.transform = `translate(${pos.x.toFixed(1)}px, ${pos.y.toFixed(1)}px)`;
      live += 1;
    }
    return live;
  },

  /** 单独一个 rAF 循环推进所有点，避免每个 SSE 事件都触发重排。 */
  startTokenTick() {
    if (this._tokenRaf) return;
    const tick = () => {
      this._tokenRaf = 0;
      if (this.advanceTokens(performance.now())) {
        this._tokenRaf = requestAnimationFrame(tick);
      }
    };
    this._tokenRaf = requestAnimationFrame(tick);
  },

  // ------------------------------------------------------------ 触摸拖拽（移动端）
  /* HTML5 的 dragstart/dragover/drop 在触摸屏上根本不触发，所以移动端
     必须另走一套：长按（或按住 300ms）进入拖拽，之后用 pointermove 跟手，
     松手时用 elementFromPoint 找落点。桌面端仍走原生 drag，两套并存：
     原生 drag 只在鼠标按下时启动，触摸不会进到那条路径，不会互相打架。 */
  bindTouchDrag() {
    if (this._touchBound) return;
    this._touchBound = true;
    const LIFT_MS = 220;       // 按住多久算「抓起」，太短会误伤滚动

    document.addEventListener("pointerdown", (ev) => {
      if (ev.pointerType === "mouse") return;   // 鼠标走原生 drag
      const chip = ev.target.closest(".palette-chip");
      const grip = ev.target.closest(".member-grip, .rt-lane-grip");
      const lane = ev.target.closest(".rt-lane");
      const memberRow = ev.target.closest(".member-row");
      if (!chip && !grip) return;
      // 抓手必须落在具体的泳道/成员行里，否则不知道拖的是哪一个
      if (grip && !lane && !memberRow) return;

      const kind = chip ? "ref" : (lane ? "entry" : "member");
      const ref = chip ? chip.dataset.ref : "";
      const entryId = lane ? lane.dataset.entry : "";
      const memberId = memberRow ? memberRow.dataset.member : "";
      if (kind === "entry" && !entryId) return;
      if (kind === "member" && !memberId) return;

      let started = false;
      let ghost = null;
      const src = chip || grip;
      const timer = setTimeout(() => {
        started = true;
        this._touchDrag = { kind, ref, entryId, memberId };
        src.classList.add("dragging");
        ghost = this.buildGhost(chip ? chip.dataset.ref : (lane ? lane.querySelector(".rt-lane-name").textContent : memberRow.querySelector(".member-model").textContent));
        this.moveGhost(ghost, ev.clientX, ev.clientY);
        this.highlightDropTarget(ev.clientX, ev.clientY);
        navigator.vibrate && navigator.vibrate(12);
      }, LIFT_MS);

      const move = (e) => {
        if (!started) {
          // 还没到长按阈值就移动太多 = 用户想滚动页面，取消这次拖拽
          if (Math.abs(e.clientY - ev.clientY) > 10 || Math.abs(e.clientX - ev.clientX) > 10) {
            clearTimeout(timer);
            cleanup();
          }
          return;
        }
        e.preventDefault();
        this.moveGhost(ghost, e.clientX, e.clientY);
        this._dragY = e.clientY;
        if (!this._scrollRaf) this.startDragScroll();
        this.highlightDropTarget(e.clientX, e.clientY);
      };
      const up = async (e) => {
        clearTimeout(timer);
        // 先取出拖拽数据再 cleanup：cleanup 会把 _touchDrag 置空
        const drag = this._touchDrag;
        const drop = started ? this.pickDropTarget(e.clientX, e.clientY) : null;
        cleanup();
        if (!started || !drag) return;
        await this.applyDrop(drop, drag);
      };
      const cleanup = () => {
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", up);
        document.removeEventListener("pointercancel", up);
        if (ghost) { ghost.remove(); ghost = null; }
        src.classList.remove("dragging");
        this._touchDrag = null;
        this.stopDragScroll();
        document.querySelectorAll(".drop-into,.drop-before,.drop-after").forEach((el) =>
          el.classList.remove("drop-into", "drop-before", "drop-after"));
      };
      document.addEventListener("pointermove", move, { passive: false });
      document.addEventListener("pointerup", up);
      document.addEventListener("pointercancel", up);
    }, { passive: true });
  },

  /** 跟随手指的小标签，让「抓起了什么」可见。 */
  buildGhost(text) {
    const el = document.createElement("div");
    el.className = "rt-ghost";
    el.textContent = text || "";
    document.body.appendChild(el);
    return el;
  },
  moveGhost(ghost, x, y) {
    if (!ghost) return;
    ghost.style.transform = `translate(${x + 10}px, ${y - 14}px)`;
  },

  /** 手指下方最合适的落点：模型清单拖到成员列表/泳道；成员/泳道拖到泳道或成员行。 */
  pickDropTarget(x, y) {
    const stack = document.elementsFromPoint(x, y);
    for (const el of stack) {
      const memberRow = el.closest(".member-row");
      if (memberRow) {
        const rect = memberRow.getBoundingClientRect();
        return { type: "member-row", el: memberRow, after: y > rect.top + rect.height / 2 };
      }
      const memberList = el.closest(".member-list");
      if (memberList) return { type: "member-list", el: memberList };
      const lane = el.closest(".rt-lane");
      if (lane) {
        const rect = lane.getBoundingClientRect();
        return { type: "lane", el: lane, after: this.laneAfter(x, y, rect) };
      }
      const palette = el.closest(".model-palette");
      if (palette) return { type: "palette", el: palette };
    }
    return null;
  },

  highlightDropTarget(x, y) {
    const t = this.pickDropTarget(x, y);
    document.querySelectorAll(".drop-into,.drop-before,.drop-after").forEach((el) =>
      el.classList.remove("drop-into", "drop-before", "drop-after"));
    if (!t) return;
    if (t.type === "member-row") t.el.classList.add(t.after ? "drop-after" : "drop-before");
    else if (t.type === "lane") {
      // 触屏拖泳道排序时用左右/上下插入线；拖模型清单进来仍用整块高亮
      const entryDrag = this._touchDrag && this._touchDrag.kind === "entry";
      t.el.classList.add(entryDrag
        ? (t.after ? "drop-after" : "drop-before") : "drop-into");
    }
    else if (t.type === "member-list") t.el.classList.add("drop-into");
  },

  /** 把一次触摸拖放翻译成与原生 drag 相同的操作。 */
  async applyDrop(t, drag) {
    drag = drag || this._touchDrag;
    if (!t || !drag) return;
    if (t.type === "lane") {
      const laneId = t.el.dataset.entry;
      if (drag.kind === "ref") { await this.addMembers(laneId, [drag.ref]); return; }
      if (drag.kind === "entry") await this.reorderEntry(drag.entryId, laneId, t.after);
      return;
    }
    if (t.type === "member-row") {
      const e = this.current();
      if (!e) return;
      const targetId = t.el.dataset.member;
      if (drag.kind === "ref") { await this.addMembers(e.id, [drag.ref], { before: targetId, after: t.after }); return; }
      if (drag.kind === "member" && drag.memberId !== targetId) {
        await this.reorderMember(e, drag.memberId, targetId, t.after);
      }
    }
    if (t.type === "member-list") {
      const e = this.current();
      if (!e) return;
      if (drag.kind === "ref") { await this.addMembers(e.id, [drag.ref]); return; }
      if (drag.kind === "member") {
        // 拖到空白处 → 移到末尾
        const ids = e.members.map((m) => m.id).filter((x) => x !== drag.memberId);
        ids.push(drag.memberId);
        try {
          await api(`/api/entries/${e.id}/members/reorder`,
                    { method: "POST", body: { ids } });
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      }
    }
  },

  /** 泳道排序落点在目标泳道的哪一侧：横向并排看左右半区，窄屏堆叠看上下半区。
      必须区分「插到之前 / 之后」——只按插到之前处理时，把第一个泳道往后拖
      会插回原位，看起来就是完全无法排序。 */
  laneAfter(x, y, rect) {
    const lanes = [...document.querySelectorAll("#rt-lanes .rt-lane")];
    const a = lanes[0];
    const b = lanes[1];
    const sideBySide = a && b
      && Math.abs(a.getBoundingClientRect().top - b.getBoundingClientRect().top) < 2;
    // 插入线的方向（左右/上下）跟着布局走，CSS 按 side-by-side 切换
    const wrap = document.getElementById("rt-lanes");
    if (wrap) wrap.classList.toggle("side-by-side", sideBySide);
    return sideBySide
      ? x > rect.left + rect.width / 2
      : y > rect.top + rect.height / 2;
  },

  async reorderEntry(fromId, toId, after) {
    if (!fromId || fromId === toId) return;
    const ids = this.entries.map((e) => e.id).filter((x) => x !== fromId);
    let at = ids.indexOf(toId);
    if (at < 0) at = ids.length - 1;
    ids.splice(after ? at + 1 : at, 0, fromId);
    try {
      await api("/api/entries/reorder", { method: "POST", body: { ids } });
      await this.load();
    } catch (e) { toast(e.message, "err"); }
  },

  bindLanes() {
    const wrap = document.getElementById("rt-lanes");
    if (!wrap) return;
    wrap.querySelectorAll(".rt-lane").forEach((lane) => {
      const id = lane.dataset.entry;
      lane.onclick = () => this.select(id);
      lane.onkeydown = (ev) => {
        if (ev.key !== "Enter" && ev.key !== " ") return;
        ev.preventDefault();
        this.select(id);
      };

      // 拖泳道 = 给入口模型排序；拖模型 chip 进来 = 加成员（两个来源靠
      // dataTransfer 的前缀区分，与之前入口卡片列表的约定一致）
      lane.ondragstart = (ev) => {
        this._dragEntry = id;
        ev.dataTransfer.effectAllowed = "move";
        ev.dataTransfer.setData("text/plain", `entry:${id}`);
        lane.classList.add("dragging");
        this.startDragScroll();
      };
      lane.ondragend = () => {
        lane.classList.remove("dragging");
        this._dragEntry = "";
        this.stopDragScroll();
        wrap.querySelectorAll(".drop-into,.drop-before,.drop-after")
          .forEach((l) => l.classList.remove("drop-into", "drop-before", "drop-after"));
      };
      lane.ondragover = (ev) => {
        if (!ev.dataTransfer.types.includes("text/plain")) return;
        ev.preventDefault();
        if (this._dragEntry) {
          ev.dataTransfer.dropEffect = "move";
          const after = this.laneAfter(ev.clientX, ev.clientY,
                                       lane.getBoundingClientRect());
          lane.classList.toggle("drop-before", !after);
          lane.classList.toggle("drop-after", after);
          lane.classList.remove("drop-into");
        } else {
          ev.dataTransfer.dropEffect = "copy";
          lane.classList.add("drop-into");
          lane.classList.remove("drop-before", "drop-after");
        }
      };
      lane.ondragleave = () =>
        lane.classList.remove("drop-into", "drop-before", "drop-after");
      lane.ondrop = async (ev) => {
        ev.preventDefault();
        const after = lane.classList.contains("drop-after");
        lane.classList.remove("drop-into", "drop-before", "drop-after");
        const ref = ev.dataTransfer.getData("text/plain");
        if (this._dragEntry) {
          await this.reorderEntry(this._dragEntry, id, after);
          return;
        }
        if (ref && !ref.startsWith("entry:") && !ref.startsWith("member:")) {
          await this.addMembers(id, [ref]);
        }
      };
    });
  },

  /** 收到一条入口模型 flow：并入对应泳道并重绘（泳道本身不新增、不消失）。 */
  upsertLaneFlow(f) {
    if (!f.entry_id) return;
    const rec = this.laneRec(f.entry_id);
    rec.flows.set(f.id, f);
    if (f.state === "done" || f.state === "failed") {
      // 记录完成时刻：既用于吞吐统计，也决定这条 flow 在泳道里保留多久
      const at = f.ended || Date.now() / 1000;
      if (f.state === "done") rec.doneAt.push(at); else rec.failAt.push(at);
      // 请求结束 = 成员统计刚更新：拉一次快照（节流），让成员行的
      // 成功率 / 首字节 / 输出速度不用等手动刷新。
      this.refreshStatsSoon(f.entry_id);
      setTimeout(() => {
        if (rec.flows.get(f.id) === f) rec.flows.delete(f.id);
        this.paintLane(f.entry_id);
      }, 3200);
    }
    this.paintLane(f.entry_id);
  },

  /** 成员统计刷新节流：同一入口模型 3 秒内最多拉一次，避免并发请求打爆接口。 */
  refreshStatsSoon(entryId) {
    if (!entryId) return;
    this._statsAt = this._statsAt || new Map();
    const now = Date.now();
    const last = this._statsAt.get(entryId) || 0;
    const wait = Math.max(0, 1200 - (now - last));
    clearTimeout((this._statsTimers || (this._statsTimers = new Map())).get(entryId));
    const timer = setTimeout(async () => {
      this._statsAt.set(entryId, Date.now());
      try {
        const res = await api(`/api/entries/${entryId}/stats`);
        const entry = this.entries.find((x) => x.id === entryId);
        if (!entry) return;
        for (const m of entry.members) {
          if (res.stats && res.stats[m.id]) {
            m.stats = res.stats[m.id];
          }
          if (res.availability && res.availability[m.platform]) {
            m.availability = res.availability[m.platform];
          }
          this.paintMemberAvailability(entry.id, m);
          this.paintMemberStats(entry.id, m);
        }
      } catch (e) { /* 统计刷新失败不影响页面 */ }
    }, wait);
    this._statsTimers.set(entryId, timer);
  },

  /** 平台熔断状态变化不依赖请求结束，静置时也低频刷新一次。 */
  refreshAvailabilitySoon(entryId) {
    if (!entryId) return;
    this._availabilityAt = this._availabilityAt || new Map();
    this._availabilityTimers = this._availabilityTimers || new Map();
    const now = Date.now();
    if (now - (this._availabilityAt.get(entryId) || 0) < 10000) return;
    clearTimeout(this._availabilityTimers.get(entryId));
    const timer = setTimeout(async () => {
      this._availabilityAt.set(entryId, Date.now());
      try {
        const res = await api(`/api/entries/${entryId}/stats`);
        const entry = this.entries.find((x) => x.id === entryId);
        if (!entry) return;
        for (const m of entry.members) {
          if (res.availability && res.availability[m.platform]) {
            m.availability = res.availability[m.platform];
          }
          this.paintMemberAvailability(entry.id, m);
        }
        this.paintLane(entry.id);
      } catch (e) { /* 状态刷新失败不影响页面 */ }
    }, 1000);
    this._availabilityTimers.set(entryId, timer);
  },

  // ============================================================ 实时流向：直连聚合卡片
  connectFlow() {
    if (this._es) return;
    const dot = document.getElementById("rt-live-dot");
    const es = new EventSource("/api/entries/flow/stream");
    this._es = es;
    es.onopen = () => dot && dot.classList.add("on");
    es.onerror = () => dot && dot.classList.remove("on");
    es.addEventListener("snapshot", (ev) => {
      let data = {};
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      (data.flows || []).forEach((f) => this.routeFlow(f));
    });
    es.addEventListener("flow", (ev) => {
      let data = {};
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      this.routeFlow(data);
    });
    es.addEventListener("remove", (ev) => {
      let data = {};
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      this.removeFlow(data.id);
    });
  },

  routeFlow(f) {
    if (!f || !f.id) return;
    if (f.mode === "entry" && f.entry_id) this.upsertLaneFlow(f);
    else this.upsertDirect(f);
  },

  /** 直连聚合 key：同一个「平台/模型」的并发请求合成一张卡片。 */
  directKey(f) {
    return `${f.platform || ""}/${f.member_model || f.model || ""}`;
  },

  upsertDirect(f) {
    const key = this.directKey(f);
    let card = this._cards.get(key);
    if (!card) {
      const stage = document.getElementById("rt-transient");
      if (!stage) return;
      const el = this.buildDirectEl();
      stage.appendChild(el);
      card = { el, flows: new Map(), timer: null };
      this._cards.set(key, card);
      this.trimDirect();
    }
    card.flows.set(f.id, f);
    if (f.state === "done" || f.state === "failed") {
      setTimeout(() => {
        if (card.flows.get(f.id) === f) card.flows.delete(f.id);
        if (!card.flows.size) this.dropDirect(key);
        else this.paintDirect(key);
      }, 2600);
    }
    this.paintDirect(key);
  },

  removeFlow(id) {
    // 入口泳道里的 flow 被回收：摘掉它（泳道常驻）
    for (const [eid, rec] of this._lanes.entries()) {
      if (rec.flows.delete(id)) this.paintLane(eid);
    }
    // 直连卡片：摘掉后没有剩余 flow 就移除整张卡
    for (const [key, card] of this._cards.entries()) {
      if (card.flows.delete(id)) {
        if (!card.flows.size) this.dropDirect(key);
        else this.paintDirect(key);
      }
    }
  },

  trimDirect() {
    if (this._cards.size <= 4) return;
    for (const [key, card] of this._cards.entries()) {
      if (this._cards.size <= 4) break;
      if (![...card.flows.values()].some((f) => f.state === "running")) this.dropDirect(key);
    }
  },

  dropDirect(key) {
    const card = this._cards.get(key);
    if (!card) return;
    this._cards.delete(key);
    if (card.timer) clearTimeout(card.timer);
    card.el.classList.add("leaving");
    setTimeout(() => card.el.remove(), 420);
  },

  buildDirectEl() {
    const el = document.createElement("div");
    el.className = "rt-flow";
    el.innerHTML = `
      <div class="rt-node rt-node-src">
        <b class="rt-src-name"><span class="rt-node-icon">${svgIcon("desktop")}</span><span class="rt-src-text"></span></b>
        <small class="rt-src-sub"></small>
      </div>
      <div class="rt-link rt-link-1"><i class="rt-arrow"></i></div>
      <div class="rt-node rt-node-entry">
        <b class="rt-entry-name"><span class="rt-node-icon">${svgIcon("server")}</span><span class="rt-entry-text"></span></b>
        <small class="rt-entry-sub"></small>
      </div>
      <div class="rt-link rt-link-2"><i class="rt-arrow"></i></div>
      <div class="rt-node rt-node-account">
        <b class="rt-acct-name"></b>
        <small class="rt-acct-sub"></small>
      </div>
      <div class="rt-flow-side">
        <span class="rt-lane-pills"></span>
        <span class="rt-flow-state"></span>
      </div>`;
    return el;
  },

  paintDirect(key) {
    const card = this._cards.get(key);
    if (!card) return;
    const flows = [...card.flows.values()];
    if (!flows.length) return;
    const rec = { doneAt: flows.filter((f) => f.state === "done").map((f) => f.ended || 0) };
    const agg = this.aggregate(flows, []);
    const rate = this.rateOf(rec);
    const el = card.el;
    const latest = flows[flows.length - 1];
    el.dataset.state = agg.state;

    el.querySelector(".rt-src-text").textContent =
      agg.clients.length ? agg.clients.slice(0, 2).join(" / ") : "客户端";
    el.querySelector(".rt-src-sub").textContent =
      agg.clients.length > 2 ? `${agg.clients.length} 个客户端` : "直连请求";
    el.querySelector(".rt-entry-text").textContent = key;
    el.querySelector(".rt-entry-sub").textContent =
      agg.running > 1 ? `直连模型 · ${agg.running} 并发` : "直连模型";

    const acct = agg.accounts[0]
      || ((latest.members || [])[0] || {}).account
      || (agg.state === "failed" ? "无可用账号" : "—");
    el.querySelector(".rt-acct-name").textContent = acct;
    el.querySelector(".rt-acct-sub").textContent =
      agg.running ? (agg.accounts.length > 1 ? `${agg.accounts.length} 个账号在跑` : "账号")
        : (agg.state === "failed" ? "请求失败" : "已处理");

    const pills = [];
    if (agg.running && agg.oldest >= 1) {
      pills.push(`<span class="rt-pill">${agg.oldest.toFixed(agg.oldest < 10 ? 1 : 0)}s</span>`);
    }
    if (rate) pills.push(`<span class="rt-pill">${rate}/分</span>`);
    el.querySelector(".rt-lane-pills").innerHTML = pills.join("");
    el.querySelector(".rt-flow-state").textContent = this.stateLabel(agg, false);

    this.paintLink(el.querySelector(".rt-link-1"), { state: agg.state });
    this.paintLink(el.querySelector(".rt-link-2"), { state: agg.state });
    if (latest.error) el.title = latest.error;
  },

  // ---------------------------------------------------------------- 详情面板
  renderDetail() {
    const el = document.getElementById("entry-detail");
    const titleEl = document.getElementById("entry-drawer-title");
    if (!el) return;
    const e = this.current();
    if (!e) {
      if (titleEl) titleEl.textContent = "—";
      el.innerHTML = `<div class="muted">点击聚合路由视图中的任意路由，在这里查看与编辑配置</div>`;
      return;
    }
    if (titleEl) titleEl.textContent = e.name || "入口模型";
    el.innerHTML = `
      <div class="detail-head">
        <div class="detail-title">
          <span class="detail-label">入口模型</span>
          <input id="entry-edit-name" class="input input-inline" maxlength="64" value="${esc(e.name)}">
          ${helpTip(`客户端把 model 填成「${e.name}」即可路由到这里；填 平台/模型 则直连该平台。`)}
        </div>
        <div class="detail-actions">
          <span class="toggle-group">
            <label class="switch">
              <input type="checkbox" id="entry-edit-enabled" ${e.enabled ? "checked" : ""}>
              <span class="switch-track" aria-hidden="true"></span>
              <span class="switch-text">启用</span>
            </label>
            ${helpTip("停用后该入口模型不再参与路由，使用该模型名的调用会直接失败。")}
          </span>
          <button class="btn btn-danger-ghost btn-sm" onclick="Entries.deleteEntry()">删除</button>
        </div>
      </div>
      <input id="entry-edit-desc" class="input entry-desc" maxlength="200" placeholder="说明（可选）"
             value="${esc(e.description || "")}">
      ${this.routingRow(e)}
      ${this.memberModeRow(e)}
      ${this.effortRow(e)}
      <div class="member-head">
        <span>成员</span>
        <span class="muted rt-add-hint">${this.ruleMode(e) ? "规则同步自动维护成员与顺序" : "用 ↑↓ 调整顺序"}</span>
        <button type="button" class="btn btn-ghost btn-sm member-test-btn"
                onclick="Entries.testMembers()"
                title="${esc(MEMBER_TEST_TIP)}"
                aria-label="${esc(MEMBER_TEST_TIP)}">${svgIcon("pulse")}</button>
      </div>
      ${this.ruleMode(e) ? this.rulesRow(e) : this.addMemberBar(e)}
      <div id="member-list" class="member-list">
        ${e.members.length ? e.members.map((m, i) => this.memberRow(e, m, i)).join("")
          : `<div class="rt-idle muted">${this.ruleMode(e)
              ? "规则还没有同步出成员：填写规则后点「保存并同步」。"
              : "还没有成员：从下方模型库拖入，或在上方下拉里选择添加。"}</div>`}
      </div>`;
    this.bindMembers(e);
    this.bindAddBar(e);
    this.bindRouting(e);
    this.bindMemberMode(e);
    this.bindRules(e);
    this.bindEffort(e);
    this.bindAutosave(e);
    this.refreshAvailabilitySoon(e.id);
    // 模型库说明随模式切换：规则方式下拖拽不再添加成员，避免误操作
    const hint = document.getElementById("palette-hint");
    if (hint) {
      hint.textContent = this.ruleMode(e)
        ? "规则方式：成员由上方规则自动同步；悬停标签点 ＋/－ 增删成员时会先确认并切换为手动方式。"
          + "也可以点标签复制模型 ID 写进规则。清单与「API 反代」页同源，并按账号管理里拖拽保存的平台顺序排列。"
        : "手动方式：把下方模型标签拖到上方成员列表，或悬停标签点 ＋ 添加到列表末尾；已添加的置灰，悬停点 － 可移除。"
          + "清单与「API 反代」页同源，并按账号管理里拖拽保存的平台顺序排列。";
    }
    // 模型库标签的「已添加置灰 / ＋－按钮」依赖当前入口模型的成员列表与成员方式，
    // 每次切换入口或重绘详情后都要同步刷新，否则会残留上一个入口的状态。
    this.renderPalette();
  },

  ruleMode(e) {
    return (e.member_mode || "manual") === "rule";
  },

  /** 成员方式：手动（当前交互）/ 规则（自动同步）。切换后重绘详情面板，
      让添加栏、拖拽抓手、删除按钮等随模式一起收起或恢复。 */
  memberModeRow(e) {
    const mode = e.member_mode || "manual";
    const opts = Object.entries(MEMBER_MODES).map(([v, label]) =>
      `<option value="${v}" ${mode === v ? "selected" : ""}>${label}</option>`).join("");
    return `<div class="routing-row member-mode-row">
      <span class="routing-label">${svgIcon("list")} 成员方式${helpTip(MEMBER_MODE_NOTE)}</span>
      <select id="entry-edit-member-mode" class="input input-select">${opts}</select>
    </div>`;
  },

  bindMemberMode(e) {
    const sel = document.getElementById("entry-edit-member-mode");
    if (!sel) return;
    sel.onchange = async () => {
      const next = sel.value;
      const box = document.getElementById("entry-rule-text");
      if (box) this._ruleDrafts.set(e.id, box.value);   // 切回手动也保住草稿
      // 手动转规则且还没配规则：先把现有成员转成精确规则放输入框，供用户
      // 改成通配后再保存；不直接落库，避免一上来就按空规则清空成员。
      if (next === "rule" && !(e.member_rules || "").trim()
          && this._ruleDrafts.get(e.id) === undefined && e.members.length) {
        this._ruleDrafts.set(e.id,
          e.members.map((m) => `${m.platform}/${m.model}`).join("\n"));
      }
      try {
        await this.submitDetail(e, { member_mode: next });
        this.renderDetail();
      } catch (err) {
        sel.value = e.member_mode || "manual";
        toast(err.message, "err");
      }
    };
  },

  /** 规则编辑区（仅规则方式显示）：手写平台/模型通配或关键字，保存后立即同步。 */
  rulesRow(e) {
    const draft = this._ruleDrafts.get(e.id);
    const text = draft !== undefined ? draft : (e.member_rules || "");
    const last = e.last_synced_at
      ? `上次同步 ${fmtDateTime(e.last_synced_at)}`
        + (e.last_sync_summary ? ` · ${e.last_sync_summary}` : "")
      : "尚未同步";
    const note = "每行一条；平台/模型两侧支持 * 通配（如 workbuddy/*、*/glm-*）；"
      + "不写 / 时按关键字匹配平台名或模型名（如 kimi 命中所有 kimi 模型，"
      + "workbuddy 命中该平台全部模型）；# 开头为注释。"
      + "规则是成员的唯一来源：保存并同步会加入命中的模型、移除不再命中的成员；"
      + "规则为空会清空全部成员。"
      + "成员顺序按「账号管理」里拖拽保存的平台顺序排列，同平台按规则行序与模型清单顺序。"
      + "目录拉取失败只影响新增，不会留下不符合规则的成员。";
    return `<div class="rule-row">
      <div class="rule-head">
        <span class="routing-label">${svgIcon("sparkle")} 匹配规则${helpTip(note)}</span>
        <span class="rule-meta muted" title="${esc(last)}">${esc(last)}</span>
      </div>
      <textarea id="entry-rule-text" class="input entry-rule-text" rows="5"
        spellcheck="false" placeholder="workbuddy/*&#10;*/glm-*&#10;kimi">${esc(text)}</textarea>
      <div class="rule-actions">
        <span class="muted">规则自动维护成员；要手动增删 / 排序请先切回「手动」。</span>
        <button type="button" class="btn btn-primary btn-sm" id="entry-rule-sync"
                onclick="Entries.saveRulesAndSync(this)">${svgIcon("refresh")} 保存并同步</button>
      </div>
    </div>`;
  },

  bindRules(e) {
    const box = document.getElementById("entry-rule-text");
    if (!box) return;
    // 只在输入时提示「待保存」；真正落库与同步由「保存并同步」一次完成。
    box.addEventListener("input", () => this.setAutosaveState("dirty"));
  },

  async saveRulesAndSync(btn) {
    const e = this.current();
    const box = document.getElementById("entry-rule-text");
    if (!e || !box) return;
    const text = box.value;
    // 规则为空 = 清空全部成员：二次确认，避免误删。只有注释/空行也算空。
    const hasRule = text.split("\n").some(
      (line) => line.trim() && !line.trim().startsWith("#"));
    if (!hasRule
        && !confirm("规则为空：保存并同步会移除该入口的全部成员。继续？")) {
      return;
    }
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner spinner-sm" aria-hidden="true"></span> 同步中…`;
    try {
      const res = await api(`/api/entries/${e.id}`, {
        method: "PATCH", body: { member_rules: text },
      });
      Object.assign(e, res.entry);
      const synced = await api(`/api/entries/${e.id}/sync`, {
        method: "POST", body: { refresh: true },
      });
      this._ruleDrafts.delete(e.id);
      Object.assign(e, synced.entry);
      const s = synced.sync || {};
      toast(s.summary || "同步完成", s.added || s.removed ? "ok" : "");
      await this.load();
      this._ruleDrafts.delete(e.id);   // 已落库，之后以服务端规则为准
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.innerHTML = old;
    }
  },

  /** 路由方式：一个下拉（顺序 / 粘性），默认顺序；切换立即生效（自动保存）。
      顺序 = 从第一个成员开始的纯故障转移；粘性 = 会话固定 + 加权哈希。 */
  routingRow(e) {
    const mode = e.routing_mode || (e.sticky ? "sticky" : "ordered");
    const opts = Object.entries(ROUTING_MODES).map(([v, label]) =>
      `<option value="${v}" ${mode === v ? "selected" : ""}>${label}</option>`).join("");
    return `<div class="routing-row">
      <span class="routing-label">${svgIcon("gateway")} 路由方式${helpTip(
        "顺序：从第一个成员开始依次尝试，某个成员全部账号失败才换下一个；权重不影响顺序。"
        + "粘性：同一会话固定先用同一成员，权重越大越容易命中；失败后仍回退到其余成员。")}</span>
      <select id="entry-edit-routing" class="input input-select">${opts}</select>
      ${helpTip(ROUTING_NOTES[mode] || "", "routing-tip")}
    </div>`;
  },

  bindRouting(e) {
    const sel = document.getElementById("entry-edit-routing");
    const tip = document.querySelector(".routing-tip");
    if (!sel) return;
    sel.onchange = () => {
      const mode = sel.value;
      if (tip) {
        const text = ROUTING_NOTES[mode] || "";
        tip.dataset.tip = text;
        tip.title = text;
        tip.setAttribute("aria-label", text);
      }
      this.submitDetail(e, { routing_mode: mode }).catch(() => {
        sel.value = e.routing_mode || "ordered";
      });
    };
  },

  /** 并发测活：对入口下全部成员（含已停用）发一条最小请求，结果直接标在成员行。 */
  setTestButtonState(btn, testing) {
    if (!btn) return;
    btn.disabled = testing;
    btn.classList.toggle("is-testing", testing);
    btn.setAttribute("aria-busy", testing ? "true" : "false");
    btn.title = testing ? "正在并发测活…" : MEMBER_TEST_TIP;
    btn.setAttribute("aria-label", testing ? "正在并发测活" : MEMBER_TEST_TIP);
    btn.innerHTML = testing
      ? `<span class="spinner spinner-sm" aria-hidden="true"></span>`
      : svgIcon("pulse");
  },

  async testMembers() {
    const e = this.current();
    if (!e) return;
    const btn = document.querySelector(".member-test-btn");
    this.setTestButtonState(btn, true);
    try {
      const res = await api(`/api/entries/${e.id}/test`, { method: "POST", body: {} });
      const byId = new Map((res.results || []).map((r) => [r.member_id, r]));
      for (const m of e.members) {
        m.test = byId.get(m.id) || null;
        this.paintMemberTest(e.id, m);
      }
      const total = res.total != null ? res.total : e.members.length;
      toast(`测活完成：${res.available || 0}/${total} 可用`,
        res.available ? "ok" : "err");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      this.setTestButtonState(btn, false);
    }
  },

  /** 单成员测活按钮：只换这一行的图标为转圈，不影响顶部批量测活按钮。 */
  setMemberTestButtonState(btn, testing) {
    if (!btn) return;
    btn.disabled = testing;
    btn.classList.toggle("is-testing", testing);
    btn.setAttribute("aria-busy", testing ? "true" : "false");
    btn.title = testing ? "正在单独测活…" : MEMBER_ONE_TEST_TIP;
    btn.setAttribute("aria-label", testing ? "正在单独测活" : MEMBER_ONE_TEST_TIP);
    btn.innerHTML = testing
      ? `<span class="spinner spinner-sm" aria-hidden="true"></span>`
      : `${svgIcon("pulse")}<span>测活</span>`;
  },

  /** 单独测一个成员：只发一条最小请求，不改其它成员的展示结果。 */
  async testMember(mid) {
    const e = this.current();
    if (!e) return;
    const m = (e.members || []).find((x) => x.id === mid);
    if (!m) return;
    const row = document.querySelector(
      `#member-list .member-row[data-member="${CSS.escape(mid)}"]`);
    const btn = row && row.querySelector(".member-one-test");
    this.setMemberTestButtonState(btn, true);
    try {
      const res = await api(`/api/entries/${e.id}/members/${mid}/test`,
                            { method: "POST", body: {} });
      m.test = res.result || null;
      this.paintMemberTest(e.id, m);
      const r = m.test;
      if (!r) { toast("测活没有返回结果", "err"); return; }
      const ms = r.latency_ms != null
        ? (r.latency_ms >= 1000 ? `${(r.latency_ms / 1000).toFixed(1)}s`
          : `${Math.round(r.latency_ms)}ms`) : "";
      if (r.ok) {
        toast(`测活通过：${m.label} 可用${ms ? " · " + ms : ""}`, "ok");
      } else if (r.status === "circuit_open" || r.status === "no_account") {
        toast(`测活未通过：${m.label} 无可用账号`, "err");
      } else if (r.status === "timeout") {
        toast(`测活超时：${m.label}`, "err");
      } else {
        toast(`测活未通过：${m.label} 不可用${ms ? " · " + ms : ""}`, "err");
      }
    } catch (err) {
      toast(err.message, "err");
    } finally {
      this.setMemberTestButtonState(btn, false);
    }
  },

  paintMemberTest(entryId, m) {
    if (entryId !== this.selectedId) return;
    const row = document.querySelector(
      `#member-list .member-row[data-member="${CSS.escape(m.id)}"]`);
    if (!row) return;
    const old = row.querySelector(".member-test");
    const holder = document.createElement("span");
    holder.innerHTML = this.memberTestHtml(m);
    const fresh = holder.firstElementChild;
    if (old && fresh) row.replaceChild(fresh, old);
    else if (old) old.remove();
    else if (fresh) {
      // 新结果紧跟「测活」按钮，读起来是「点测活 → 右侧出结果」
      const action = row.querySelector(".member-one-test");
      if (action) action.insertAdjacentElement("afterend", fresh);
      else {
        const sub = row.querySelector(".member-sub");
        if (sub) sub.appendChild(fresh);
      }
    }
  },

  memberTestHtml(m) {
    const r = m.test;
    if (!r) return "";
    const ms = r.latency_ms != null
      ? (r.latency_ms >= 1000 ? `${(r.latency_ms / 1000).toFixed(1)}s`
        : `${Math.round(r.latency_ms)}ms`) : "";
    if (r.ok) {
      return `<span class="member-test ok" title="测试可用${r.account ? " · " + esc(r.account) : ""}">可用${ms ? " · " + ms : ""}</span>`;
    }
    if (r.status === "circuit_open" || r.status === "no_account") {
      return `<span class="member-test warn" title="${esc(r.error || "")}">无可用账号</span>`;
    }
    if (r.status === "timeout") {
      return `<span class="member-test warn" title="${esc(r.error || "")}">超时</span>`;
    }
    return `<span class="member-test fail" title="${esc(r.error || "")}">不可用${ms ? " · " + ms : ""}</span>`;
  },

  // ------------------------------------------------------- 移动端：下拉添加成员
  /* 触摸屏上没有可用的拖拽源（右侧清单在移动端不显示），所以移动端改为
     「平台 → 模型」两级下拉 + 添加按钮。入口模型名与权重等仍照旧编辑。
     桌面端这块整块隐藏（.rt-add-mobile），拖拽方式保持不变。 */
  addMemberBar(e) {
    const groups = (this.sources || []).filter((g) => (g.models || []).length);
    if (!groups.length) {
      return `<div class="rt-add-mobile"><span class="muted">模型清单还没加载出来，点「刷新」后再试。</span>
        <button class="btn btn-ghost btn-sm" onclick="Entries.reloadSources(this)">${svgIcon("refresh")} 刷新</button></div>`;
    }
    const pf = this._addPlatform && groups.some((g) => g.platform === this._addPlatform)
      ? this._addPlatform : groups[0].platform;
    // 平台一行、模型一行：手机上把两个下拉挤在同一行时，模型名连
    // 「workbuddy/」都显示不全，等于没得选。
    return `<div class="rt-add-mobile">
      <div class="rt-add-row">
        <select id="entry-add-platform" class="input input-select" aria-label="选择平台">
          ${groups.map((g) => `<option value="${esc(g.platform)}" ${g.platform === pf ? "selected" : ""}>${esc(g.label)}（${g.models.length}）</option>`).join("")}
        </select>
        <button class="btn btn-ghost btn-sm rt-add-refresh" onclick="Entries.reloadSources(this)"
                title="重新拉取上游模型" aria-label="重新拉取上游模型">${svgIcon("refresh")}</button>
      </div>
      <div class="rt-add-row">
        <select id="entry-add-model" class="input input-select" aria-label="选择模型">
          ${this.addModelOptions(pf)}
        </select>
        <button class="btn btn-primary btn-sm" onclick="Entries.addFromPicker()">${svgIcon("plus")} 添加</button>
      </div>
    </div>`;
  },

  /** 某一平台下可添加的模型选项：已加入的标出来并禁用，避免白点一次。 */
  addModelOptions(platform) {
    const e = this.current();
    const group = (this.sources || []).find((g) => g.platform === platform);
    const models = (group && group.models) || [];
    if (!models.length) return `<option value="">该平台暂无模型</option>`;
    // 成员身份键 = 平台串/模型；自定义提供商（custom:<id>）的清单模型 id
    // 用「路由前缀/模型」，这里按组内第一个模型 id 的前缀归一后比对，
    // 否则「已添加」标记对 custom 成员永远不命中。
    const prefixOf = (platform) => {
      const g = (this.sources || []).find((x) => x.platform === platform);
      const first = g && g.models && g.models[0] && String(g.models[0].id || "");
      if (first && first.includes("/")) return first.slice(0, first.lastIndexOf("/") + 1);
      return `${platform}/`;
    };
    const exist = new Set((e ? e.members : [])
      .map((m) => prefixOf(m.platform) + m.model));
    const opts = models.map((m) => {
      const { text } = this.modelLabel(m);
      const rate = fmtRate(m.rate);
      const added = exist.has(m.id);
      const label = `${added ? "已添加 · " : ""}${text}${rate ? ` (${rate})` : ""}`;
      return `<option value="${esc(m.id)}" ${added ? "disabled" : ""}>${esc(label)}</option>`;
    });
    // 默认选中第一个还没加入的，省掉「展开再找」这一步
    const firstFree = models.findIndex((m) => !exist.has(m.id));
    if (firstFree > 0) opts[firstFree] = opts[firstFree].replace("<option ", "<option selected ");
    return opts.join("");
  },

  bindAddBar(e) {
    const pfSel = document.getElementById("entry-add-platform");
    const mSel = document.getElementById("entry-add-model");
    if (!pfSel || !mSel) return;
    pfSel.onchange = () => {
      this._addPlatform = pfSel.value;
      mSel.innerHTML = this.addModelOptions(pfSel.value);
    };
  },

  /** 下拉选中的模型加入当前入口模型（等价于桌面端把标签拖进成员列表）。 */
  async addFromPicker() {
    const e = this.current();
    const sel = document.getElementById("entry-add-model");
    if (!e) { toast("请先选择一个入口模型", "err"); return; }
    if (!sel || !sel.value) { toast("该平台没有可添加的模型", "warn"); return; }
    await this.addMembers(e.id, [sel.value]);
  },

  /** 模式切到 off 时禁用强度下拉，切回来时恢复（避免把「无意义的强度」
     当成有效配置提交上去）。 */
  bindEffort(e) {
    const mode = document.getElementById("entry-edit-effort-mode");
    const level = document.getElementById("entry-edit-effort");
    const tip = document.querySelector(".effort-tip");
    if (!mode || !level) return;
    // 说明不占版面：写进「?」气泡，随选择的模式/档位实时更新
    const syncTip = () => {
      if (!tip) return;
      const text = this.effortNote(mode.value, level.value);
      tip.dataset.tip = text;
      tip.title = text;
      tip.setAttribute("aria-label", text);
    };
    mode.onchange = () => {
      level.disabled = mode.value === "off";
      if (mode.value !== "off" && !level.value) {
        // 切换到覆盖模式但还没选档位：给个常用默认值，省一次点击
        level.value = "medium";
      }
      syncTip();
      this.commitEffort(e);
    };
    level.onchange = () => { syncTip(); this.commitEffort(e); };
    syncTip();
  },

  /** 思考强度的两个字段必须成对提交（后端会一起校验），
      所以模式/档位任一变化都提交同一份组合。 */
  commitEffort(e) {
    const modeEl = document.getElementById("entry-edit-effort-mode");
    const levelEl = document.getElementById("entry-edit-effort");
    if (!modeEl || !levelEl) return;
    const patch = { effort_mode: modeEl.value, reasoning_effort: levelEl.value };
    if (patch.effort_mode === (e.effort_mode || "off")
        && patch.reasoning_effort === (e.reasoning_effort || "")) return;
    this.submitDetail(e, patch).catch(() => {});
  },

  /** 思考强度覆盖：一行两个下拉——「模式」决定是否忽略请求里的强度，
      「强度」是覆盖后统一使用的档位。模式为 off 时强度不可选。
      两种模式的差别写在模式旁的「?」里，当前行为的说明写在档位旁。 */
  effortRow(e) {
    const mode = e.effort_mode || "off";
    const level = e.reasoning_effort || "";
    const off = mode === "off";
    const modeOpts = [
      ["off", "不覆盖（跟随请求）"],
      ["force", "强制覆盖（忽略请求）"],
      ["fill", "仅补齐（请求没传时才用）"],
    ].map(([v, label]) =>
      `<option value="${v}" ${mode === v ? "selected" : ""}>${label}</option>`).join("");
    const levelOpts = [["", "未配置"]]
      .concat(EFFORT_LEVELS.map((v) => [v, EFFORT_LABELS[v] || v]))
      .map(([v, label]) =>
        `<option value="${esc(v)}" ${level === v ? "selected" : ""}>${esc(label)}</option>`)
      .join("");
    const modeTip = "不覆盖：请求里的 reasoning_effort 原样透传。"
      + "强制覆盖：一律用下面的档位，忽略请求传的强度。"
      + "仅补齐：请求没传才用下面的档位，显式指定的保留。";
    return `<div class="effort-row">
      <span class="effort-label">${svgIcon("zap")} 思考强度${helpTip(modeTip)}</span>
      <select id="entry-edit-effort-mode" class="input input-select">${modeOpts}</select>
      <select id="entry-edit-effort" class="input input-select" ${off ? "disabled" : ""}>${levelOpts}</select>
      ${helpTip(this.effortNote(mode, level), "effort-tip")}
    </div>`;
  },

  effortNote(mode, level) {
    if (mode === "off") return "请求里的 reasoning_effort 原样透传";
    if (!level) return "选一个目标强度后才会生效";
    if (level === "none") return "统一关闭思考，忽略请求传的强度";
    return mode === "force"
      ? `统一按 ${level} 处理，忽略请求传的强度`
      : `请求未指定强度时补 ${level}，显式指定的保留`;
  },

  memberRow(e, m, index) {
    const last = e.members.length - 1;
    const rule = this.ruleMode(e);
    return `<div class="member-row ${m.enabled ? "" : "off"}" data-member="${m.id}" draggable="${rule ? "false" : "true"}">
      <div class="member-top">
        <span class="member-main">
          ${rule ? "" : `<span class="member-grip" title="拖动排序">≡</span>`}
          <span class="member-index">${index + 1}</span>
          ${rule ? "" : `<span class="member-move">
            <button class="icon-btn" title="上移" data-member-up="${m.id}" ${index === 0 ? "disabled" : ""}>${svgIcon("chevron-down", "flip")}</button>
            <button class="icon-btn" title="下移" data-member-down="${m.id}" ${index === last ? "disabled" : ""}>${svgIcon("chevron-down")}</button>
          </span>`}
          ${platformIcon(m.platform)}
          <span class="tag ${m.platform}">${esc(this.sourcePlatformLabel(m.platform))}</span>
          <code class="member-model">${esc(m.model)}</code>
          ${rule ? `<span class="member-rule" title="成员由规则同步维护；顺序按平台排序">规则</span>` : ""}
        </span>
        <span class="member-ops">
          <span class="member-weight" title="粘性模式下的命中权重：数值越大，同一会话越容易被分配到该成员；顺序模式按配置顺序，不受权重影响。默认 1。">
            权重 <input class="input input-mini" type="number" min="1" max="1000"
                        value="${m.weight}" data-weight="${m.id}">
          </span>
          <label class="switch" title="停用后该成员不参与路由，请求按顺序跳过它">
            <input type="checkbox" ${m.enabled ? "checked" : ""} data-member-enabled="${m.id}">
            <span class="switch-track" aria-hidden="true"></span>
            <span class="switch-text">启用</span>
          </label>
          ${rule ? "" : `<button class="icon-btn danger" title="移除成员" data-member-del="${m.id}">${svgIcon("trash")}</button>`}
        </span>
      </div>
      <div class="member-sub">
        ${this.memberTestActionHtml(m)}
        ${this.memberTestHtml(m)}
        ${this.memberAvailabilityHtml(m)}
        ${this.memberStatsHtml(m)}
      </div>
    </div>`;
  },

  /** 单成员测活按钮：只测当前这一行，结果仍显示在行内。 */
  memberTestActionHtml(m) {
    return `<button type="button" class="btn btn-ghost btn-sm member-one-test"
      data-member-test="${m.id}" draggable="false"
      title="${esc(MEMBER_ONE_TEST_TIP)}" aria-label="${esc(MEMBER_ONE_TEST_TIP)}">${svgIcon("pulse")}<span>测活</span></button>`;
  },

  /** 就地更新成员的首字节 / 输出速度胶囊（不重绘整块面板）。 */
  paintMemberStats(entryId, m) {
    if (entryId !== this.selectedId) return;
    const row = document.querySelector(
      `#member-list .member-row[data-member="${CSS.escape(m.id)}"]`);
    if (!row) return;
    const old = row.querySelector(".member-stats");
    const holder = document.createElement("span");
    holder.innerHTML = this.memberStatsHtml(m);
    const fresh = holder.firstElementChild;
    if (old && fresh) row.replaceChild(fresh, old);
    else if (old) old.remove();
    else if (fresh) {
      const sub = row.querySelector(".member-sub");
      if (sub) sub.appendChild(fresh);
    }
  },

  /** 平台级账号全部不可用时，成员不参与路由。 */
  memberAvailabilityHtml(m) {
    const availability = m.availability || {};
    if (availability.state !== "circuit_open") return "";
    const tip = availability.reason || "该平台账号均不可用，路由会跳过该成员";
    return `<span class="member-availability" title="${esc(tip)}">熔断中</span>`;
  },

  paintMemberAvailability(entryId, m) {
    if (entryId !== this.selectedId) return;
    const row = document.querySelector(
      `#member-list .member-row[data-member="${CSS.escape(m.id)}"]`);
    if (!row) return;
    const old = row.querySelector(".member-availability");
    const holder = document.createElement("span");
    holder.innerHTML = this.memberAvailabilityHtml(m);
    const fresh = holder.firstElementChild;
    if (old && fresh) row.replaceChild(fresh, old);
    else if (old) old.remove();
    else if (fresh) {
      const test = row.querySelector(".member-test");
      if (test) test.insertAdjacentElement("afterend", fresh);
      else {
        const sub = row.querySelector(".member-sub");
        if (sub) sub.appendChild(fresh);
      }
    }
  },

  /** 成员性能：只展示首字节耗时与输出速度。
      可用性/成功率、暂无样本、不可用等状态不再展示；没有样本时不占位。 */
  memberStatsHtml(m) {
    const s = m.stats || {};
    const hasTtfb = (s.ttfb_samples || 0) > 0;
    const hasSpeed = (s.speed_samples || 0) > 0;
    if (!hasTtfb && !hasSpeed) return "";
    const ttfb = hasTtfb ? (s.ttfb_ms >= 1000
      ? `${(s.ttfb_ms / 1000).toFixed(1)}s` : `${Math.round(s.ttfb_ms || 0)}ms`) : "";
    const speed = hasSpeed ? `${Number(s.speed_tps || 0).toFixed(1)} tok/s` : "";
    const parts = [];
    if (hasTtfb) {
      parts.push(`<span class="member-stat" title="平均首字节耗时（最近 ${Math.round(s.last_ttfb_ms || 0)}ms）">${ttfb}</span>`);
    }
    if (hasSpeed) {
      parts.push(`<span class="member-stat" title="平均输出速度（最近 ${Number(s.last_speed_tps || 0).toFixed(1)} tok/s）">${speed}</span>`);
    }
    return `<span class="member-stats">${parts.join("")}</span>`;
  },

  bindMembers(e) {
    const list = document.getElementById("member-list");
    if (!list) return;
    const rule = this.ruleMode(e);

    // ── 让 #member-list 自身可接收拖放（解决 0 成员时无法拖入的问题） ──
    // dropEffect 必须与拖源的 effectAllowed 一致：成员行 effectAllowed=move，
    // 这里若固定 copy，Chromium 会判定「不可放置」——只发 dragleave，
    // 永远不触发 drop，成员拖动排序整个失效（合成事件测不出来）。
    list.ondragover = (ev) => {
      if (rule || !ev.dataTransfer.types.includes("text/plain")) return;
      ev.preventDefault();
      ev.dataTransfer.dropEffect = this._dragMember ? "move" : "copy";
      list.classList.add("drop-into");
    };
    list.ondragleave = (ev) => {
      // 仅当真正离开 list 时才移除高亮（排除进入子元素的误触发）
      if (ev.relatedTarget && list.contains(ev.relatedTarget)) return;
      list.classList.remove("drop-into");
    };
    list.ondrop = async (ev) => {
      ev.preventDefault();
      list.classList.remove("drop-into");
      if (rule) return;
      // 如果落点在某个 [data-member] 行上，由行自己的 ondrop 处理
      if (ev.target.closest("[data-member]")) return;
      const ref = ev.dataTransfer.getData("text/plain");
      if (ref && !ref.startsWith("entry:") && !ref.startsWith("member:")) {
        await this.addMembers(e.id, [ref]);
      } else if (ref.startsWith("member:") && this._dragMember) {
        // 拖已有成员到空白区域 → 移到末尾
        const ids = e.members.map((m) => m.id).filter((x) => x !== this._dragMember);
        ids.push(this._dragMember);
        try {
          await api(`/api/entries/${e.id}/members/reorder`,
                    { method: "POST", body: { ids } });
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      }
    };

    list.querySelectorAll("[data-member]").forEach((row) => {
      const mid = row.dataset.member;
      row.ondragstart = (ev) => {
        if (rule) return;
        this._dragMember = mid;
        ev.dataTransfer.effectAllowed = "move";
        ev.dataTransfer.setData("text/plain", `member:${mid}`);
        row.classList.add("dragging");
        this.startDragScroll();
      };
      row.ondragend = () => {
        row.classList.remove("dragging");
        this._dragMember = "";
        this.stopDragScroll();
        list.querySelectorAll(".drop-before,.drop-after").forEach(
          (r) => r.classList.remove("drop-before", "drop-after"));
      };
      row.ondragover = (ev) => {
        if (rule || !ev.dataTransfer.types.includes("text/plain")) return;
        ev.preventDefault();
        const rect = row.getBoundingClientRect();
        const after = ev.clientY > rect.top + rect.height / 2;
        row.classList.toggle("drop-before", !after);
        row.classList.toggle("drop-after", after);
      };
      row.ondragleave = () => row.classList.remove("drop-before", "drop-after");
      row.ondrop = async (ev) => {
        ev.preventDefault();
        ev.stopPropagation(); // 防止冒泡到 list.ondrop
        list.classList.remove("drop-into");
        if (rule) return;
        const after = row.classList.contains("drop-after");
        row.classList.remove("drop-before", "drop-after");
        const ref = ev.dataTransfer.getData("text/plain");
        if (ref.startsWith("member:") && this._dragMember) {
          await this.reorderMember(e, this._dragMember, mid, after);
          return;
        }
        if (ref && !ref.startsWith("entry:") && !ref.startsWith("member:")) {
          await this.addMembers(e.id, [ref], { before: mid, after });
        }
      };
    });
    list.querySelectorAll("[data-member-del]").forEach((b) => {
      b.onclick = async () => {
        try {
          await api(`/api/entries/${e.id}/members/${b.dataset.memberDel}`, { method: "DELETE" });
          toast("已移除成员", "ok");
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      };
    });
    // 单成员测活：只测这一行；批量测活进行中时后端会回 429
    list.querySelectorAll("[data-member-test]").forEach((b) => {
      b.onclick = (ev) => {
        ev.stopPropagation();
        this.testMember(b.dataset.memberTest);
      };
    });
    // 移动端没有拖拽，用上下按钮调顺序（桌面端这两个按钮隐藏）
    list.querySelectorAll("[data-member-up],[data-member-down]").forEach((b) => {
      b.onclick = async () => {
        const mid = b.dataset.memberUp || b.dataset.memberDown;
        const up = Boolean(b.dataset.memberUp);
        const at = e.members.findIndex((m) => m.id === mid);
        const to = e.members[at + (up ? -1 : 1)];
        if (at < 0 || !to) return;
        const ids = e.members.map((m) => m.id).filter((x) => x !== mid);
        ids.splice(ids.indexOf(to.id) + (up ? 0 : 1), 0, mid);
        try {
          await api(`/api/entries/${e.id}/members/reorder`,
                    { method: "POST", body: { ids } });
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      };
    });
    list.querySelectorAll("[data-member-enabled]").forEach((c) => {
      c.onchange = async () => {
        try {
          await api(`/api/entries/${e.id}/members/${c.dataset.memberEnabled}`,
                    { method: "PATCH", body: { enabled: c.checked } });
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      };
    });
    list.querySelectorAll("[data-weight]").forEach((inp) => {
      inp.onchange = async () => {
        const w = Math.max(1, Math.min(1000, parseInt(inp.value, 10) || 1));
        inp.value = w;
        try {
          await api(`/api/entries/${e.id}/members/${inp.dataset.weight}`,
                    { method: "PATCH", body: { weight: w } });
          await this.load();
        } catch (err) { toast(err.message, "err"); }
      };
    });
  },

  async reorderMember(e, fromId, toId, after) {
    if (fromId === toId) return;
    if (this.ruleMode(e)) { toast("规则方式下成员顺序由同步维护", "warn"); return; }
    const ids = e.members.map((m) => m.id).filter((x) => x !== fromId);
    let at = ids.indexOf(toId);
    if (at < 0) at = ids.length - 1;
    ids.splice(after ? at + 1 : at, 0, fromId);
    try {
      await api(`/api/entries/${e.id}/members/reorder`, { method: "POST", body: { ids } });
      await this.load();
    } catch (err) { toast(err.message, "err"); }
  },

  async addMembers(eid, refs, opts = {}) {
    const cur = this.current();
    if (cur && cur.id === eid && this.ruleMode(cur)) {
      toast("规则方式下成员由同步自动维护；如需手动添加请先切换到手动方式", "warn");
      return;
    }
    try {
      const res = await api(`/api/entries/${eid}/members`,
                            { method: "POST", body: { members: refs.map((ref) => ({ ref })) } });
      if (res.added && res.added.length) toast(`已加入 ${res.added.join("、")}`, "ok");
      if (res.skipped && res.skipped.length) toast(`已存在，跳过 ${res.skipped.join("、")}`, "warn");
      this.selectedId = eid;
      await this.load();
      if (opts.before || opts.after) {
        const entry = this.current();
        const added = entry && entry.members.find((m) => res.added.includes(m.label));
        if (added) await this.reorderMember(entry, added.id, opts.before, !!opts.after);
      }
    } catch (e) { toast(e.message, "err"); }
  },

  // ------------------------------------------------------------ 详情面板自动保存
  /* 详情面板不再有「保存」按钮：改动即保存，避免填完忘了点。
     文本输入（名称/说明）用防抖 + 失焦/回车立即提交；开关与下拉即时提交。
     保存成功后不调用 load()——重新渲染详情面板会让正在输入的光标丢焦点，
     这里只原地更新本地数据并重绘泳道（徽章会跟着变）。 */
  _detailSeq: 0,
  _detailApplied: 0,
  _savedFade: 0,

  setAutosaveState(state, msg) {
    const el = document.getElementById("entry-autosave");
    if (!el) return;
    clearTimeout(this._savedFade);
    el.dataset.state = state;
    el.textContent = state === "saving" ? "保存中…"
      : state === "dirty" ? "待保存…"
      : state === "err" ? (msg || "保存失败")
      : state === "saved" ? "已自动保存"
      : "";
    if (state === "saved") {
      this._savedFade = setTimeout(() => {
        if (el.dataset.state === "saved") { el.textContent = ""; el.dataset.state = ""; }
      }, 1600);
    }
  },

  /** 提交详情面板的一处改动。串行编号保证「后发先至」的响应不会把
      更新的数据盖回旧值（同一字段的连续改动由调用方防抖合并）。 */
  async submitDetail(e, patch) {
    const seq = ++this._detailSeq;
    const active = () => this.current() && this.current().id === e.id;
    if (active()) this.setAutosaveState("saving");
    try {
      const res = await api(`/api/entries/${e.id}`, { method: "PATCH", body: patch });
      if (seq >= this._detailApplied) {
        this._detailApplied = seq;
        Object.assign(e, res.entry);
        this.renderLanes();
      }
      if (active() && seq === this._detailSeq) this.setAutosaveState("saved");
    } catch (err) {
      if (active() && seq === this._detailSeq) this.setAutosaveState("err", err.message);
      throw err;
    }
  },

  bindAutosave(e) {
    const nameEl = document.getElementById("entry-edit-name");
    const descEl = document.getElementById("entry-edit-desc");
    const enabledEl = document.getElementById("entry-edit-enabled");

    const bindText = (el, field) => {
      if (!el) return;
      let timer = 0;
      const commit = () => {
        clearTimeout(timer);
        if (!el.isConnected) return;   // 面板已重绘，别把旧值提交上去
        const value = el.value.trim();
        if (value === (e[field] || "")) return;
        this.submitDetail(e, { [field]: value }).catch(() => {
          // 名称被后端拒绝（空 / 重名 / 含非法字符）时回填原值，
          // 免得输入框停在一个从未生效的名字上
          if (field === "name") {
            el.value = e.name;
            const titleEl = document.getElementById("entry-drawer-title");
            if (titleEl) titleEl.textContent = e.name || "入口模型";
          }
        });
      };
      el.addEventListener("input", () => {
        if (this.current() !== e) return;
        if (field === "name") {
          const titleEl = document.getElementById("entry-drawer-title");
          if (titleEl) titleEl.textContent = el.value.trim() || e.name || "入口模型";
        }
        this.setAutosaveState("dirty");
        clearTimeout(timer);
        timer = setTimeout(commit, 600);
      });
      el.addEventListener("blur", commit);
      el.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") { ev.preventDefault(); commit(); el.blur(); }
      });
    };
    bindText(nameEl, "name");
    bindText(descEl, "description");

    const bindToggle = (el, field) => {
      if (!el) return;
      el.addEventListener("change", () => {
        this.submitDetail(e, { [field]: el.checked }).catch(() => {
          el.checked = Boolean(e[field]);
        });
      });
    };
    bindToggle(enabledEl, "enabled");
  },

  async deleteEntry() {
    const e = this.current();
    if (!e) return;
    if (!confirm(`确定删除入口模型「${e.name}」？使用该模型名的调用将立即失效。`)) return;
    try {
      await api(`/api/entries/${e.id}`, { method: "DELETE" });
      this._ruleDrafts.delete(e.id);
      this.selectedId = "";
      this.closeDrawer(true);
      toast("已删除", "ok");
      await this.load();
    } catch (err) { toast(err.message, "err"); }
  },

  // ------------------------------------------------------------ 新建入口模型
  openCreate() {
    document.getElementById("entry-name").value = "";
    document.getElementById("entry-desc").value = "";
    document.getElementById("entry-routing").value = "ordered";
    document.getElementById("modal-entry").hidden = false;
  },
  closeCreate() { document.getElementById("modal-entry").hidden = true; },
  async saveCreate() {
    const name = document.getElementById("entry-name").value.trim();
    if (!name) { toast("请填写对外模型名", "err"); return; }
    try {
      const res = await api("/api/entries", {
        method: "POST",
        body: { name, description: document.getElementById("entry-desc").value.trim(),
                routing_mode: document.getElementById("entry-routing").value },
      });
      this.selectedId = res.entry.id;
      this.closeCreate();
      toast("入口模型已创建", "ok");
      await this.load();
      this.openDrawer();   // 创建后直接滑出右侧配置，接着添加成员即可
    } catch (e) { toast(e.message, "err"); }
  },

  // ------------------------------------------------------------ 模型清单（拖拽源）
  /** 与「API 反代」页的可用模型块同款元信息：来源徽章 + 更新时间/失败原因。 */
  sourceMeta(g) {
    if (g.source === "dynamic") {
      return { badge: `<span class="tag ok">实时拉取</span>`,
               meta: g.fetched_at ? `更新于 ${fmtTime(g.fetched_at)}` : "" };
    }
    if (g.source === "builtin") {
      return { badge: `<span class="tag">内置列表</span>`,
               meta: "未接入动态清单，模型名透传" };
    }
    if (g.source === "static") {
      return { badge: `<span class="tag fail">拉取失败</span>`,
               meta: `已回退默认列表${g.error ? " · " + g.error : ""}` };
    }
    return { badge: `<span class="tag">默认列表</span>`,
             meta: "点「刷新模型」获取真实可用模型" };
  },

  paletteKeyword: "",
  filterPalette(kw) {
    this.paletteKeyword = (kw || "").trim().toLowerCase();
    this.renderPalette();
  },

  renderPalette() {
    const el = document.getElementById("model-palette");
    if (!el) return;
    const countEl = document.getElementById("palette-count");
    if (!this.sources.length) {
      if (countEl) countEl.textContent = "";
      el.innerHTML = `<div class="muted">暂无模型信息。</div>`;
      return;
    }
    const kw = this.paletteKeyword;
    const groups = kw
      ? this.sources.map((g) => ({
          ...g,
          models: (g.models || []).filter((m) =>
            `${g.label || ""} ${m.id || ""} ${m.name || ""}`.toLowerCase().includes(kw)),
        })).filter((g) => g.models.length > 0)
      : this.sources;
    const shown = groups.reduce((n, g) => n + (g.models || []).length, 0);
    if (countEl) {
      countEl.textContent = kw ? `匹配 ${shown} 个` : `共 ${shown} 个`;
    }
    this.syncModelMode();
    if (!groups.length) {
      el.innerHTML = `<div class="muted" style="padding:6px 0;">未找到匹配「${esc(this.paletteKeyword)}」的模型。</div>`;
      return;
    }
    el.innerHTML = groups.map((g) => {
      const { badge, meta } = this.sourceMeta(g);
      return `<div class="palette-group">
        <div class="palette-head">
          ${platformIcon(g.platform)}
          <span class="palette-name">${esc(g.label)}</span>
          ${badge}
          <span class="muted">${g.models.length} 个</span>
          ${meta ? `<span class="muted" title="${esc(meta)}">${esc(meta)}</span>` : ""}
        </div>
        <div class="palette-chips">
          ${g.models.map((m) => this.paletteChip(m, g)).join("")}
        </div>
      </div>`;
    }).join("");
    this.bindPalette(el);
  },

  /** 与「API 反代」页同源的显示模式：ID = 调用时实际填写的模型名，
      名称 = 上游官方显示名（缺失或占位为 "-" 时回退 ID）。
      共用同一个 localStorage 键，两个页面的选择保持一致。 */
  syncModelMode() {
    for (const m of ["id", "name"]) {
      const b = document.getElementById(`entry-model-mode-${m}`);
      if (!b) continue;
      const on = this.modelMode === m;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  },

  setModelMode(mode) {
    if (mode !== "id" && mode !== "name") return;
    this.modelMode = mode;
    try { localStorage.setItem(MODEL_MODE_KEY, mode); } catch (e) { /* 忽略 */ }
    this.renderPalette();
  },

  /** 该模型在当前模式下的展示文本：{ text, isName }。
      isName 用于加等宽/提示区分「这是官方名称，不是可直接填写的 ID」。 */
  modelLabel(m) {
    if (this.modelMode !== "name") return { text: m.id, isName: false };
    const name = String(m.name || "").trim();
    // 占位名（Trae 的 sagitta/aquila 下发 "-"、空串）没有展示价值，回退 ID
    if (!name || name === "-") return { text: m.id, isName: false };
    return { text: name, isName: true };
  },

  /** 在入口模型成员里找该模型库标签对应的成员：优先按完整 label 匹配
      （别名前缀解析后的规范名），否则用组平台 + 去掉前缀的模型名匹配。 */
  memberForChip(e, ref, platform) {
    if (!e) return null;
    const slash = String(ref).indexOf("/");
    const model = slash >= 0 ? String(ref).slice(slash + 1) : String(ref);
    return e.members.find((mb) =>
      mb.label === ref || (mb.platform === platform && mb.model === model)) || null;
  },

  /** 点击模型库标签上的 ＋/－：把模型追加到当前入口模型成员列表末尾 / 移除成员。
      规则方式的成员由规则自动同步，手动增删前先确认并切换为手动方式，
      否则后端会直接拒绝（409）。 */
  async togglePaletteMember(chip, act, btn) {
    const e = this.current();
    if (!e) return;
    if (btn) btn.disabled = true;
    if (this.ruleMode(e)) {
      const verb = act === "remove" ? "移除" : "添加";
      const ok = confirm(
        `「${e.name}」当前为规则方式，成员由规则自动同步。\n\n`
        + `手动${verb}成员会切换为「手动」方式（之后规则不再自动同步成员），是否继续？`);
      if (!ok) {
        if (btn) btn.disabled = false;
        return;
      }
      // 切回手动前先保住规则输入框里的未保存草稿
      const box = document.getElementById("entry-rule-text");
      if (box) this._ruleDrafts.set(e.id, box.value);
      try {
        await this.submitDetail(e, { member_mode: "manual" });
      } catch (err) {
        if (btn) btn.disabled = false;
        toast(err.message, "err");
        return;
      }
      this.renderDetail();
    }
    if (act === "remove") {
      const member = this.memberForChip(e, chip.dataset.ref, chip.dataset.platform)
        || e.members.find((m) => m.id === chip.dataset.memberId);
      if (!member) {
        if (btn) btn.disabled = false;
        return;
      }
      try {
        await api(`/api/entries/${e.id}/members/${member.id}`, { method: "DELETE" });
        toast(`已移除 ${member.model}`, "ok");
        await this.load();
      } catch (err) {
        if (btn) btn.disabled = false;
        toast(err.message, "err");
      }
      return;
    }
    await this.addMembers(e.id, [chip.dataset.ref]);
    if (btn && btn.isConnected) btn.disabled = false;
  },

  /** 单个模型标签。拖拽/复制始终使用真实 ID，显示文本随模式切换。
      右侧操作按钮（悬停显示）：已在当前路由列表中置灰，悬停显示「－」可移除；
      未加入显示「＋」可添加到成员列表末尾；另有「复制 / 测试」按钮。 */
  paletteChip(m, g) {
    const ref = m.id;
    const rate = fmtRate(m.rate);
    const rateHtml = rate ? ` <span class="model-rate">(${esc(rate)})</span>` : "";
    const { text, isName } = this.modelLabel(m);
    const alt = isName ? `ID：${ref}` : (m.name && m.name !== m.id ? `名称：${m.name}` : "");
    const cur = this.current();
    const member = this.memberForChip(cur, ref, g.platform);
    const added = Boolean(member);
    const rule = cur ? this.ruleMode(cur) : false;
    const title = [alt, rate ? `消耗倍率 ${rate}` : "",
      added ? (rule ? "已在路由列表中，悬停可移除（将切换为手动方式）" : "已在路由列表中，悬停可移除")
            : (rule ? "悬停可添加到路由列表末尾（将切换为手动方式）" : "悬停可添加到路由列表末尾"),
      "点击复制模型 ID"].filter(Boolean).join(" · ");
    // 目录快照里的 m.id 已是「平台/模型」完整调用名，提取测试台模型时
    // 不能再拼一次 g.platform（会变成 workbuddy/workbuddy/x，上游 11102）。
    const modelFull = esc(m.id);
    const toggleTitle = added
      ? (rule ? "从路由列表移除（将切换为手动方式）" : "从路由列表移除")
      : (rule ? "添加到路由列表末尾（将切换为手动方式）" : "添加到路由列表末尾");
    const toggleBtn = !cur ? "" : (added
      ? `<button type="button" class="icon-btn chip-act chip-act-toggle danger" title="${toggleTitle}" aria-label="${toggleTitle}" data-act="remove" data-member-id="${esc(member.id)}" draggable="false">${svgIcon("minus")}</button>`
      : `<button type="button" class="icon-btn chip-act chip-act-toggle" title="${toggleTitle}" aria-label="${toggleTitle}" data-act="add" draggable="false">${svgIcon("plus")}</button>`);
    return `<span class="model-chip palette-chip${isName ? " is-name" : ""}${added ? " is-added" : ""}"
                  draggable="true" data-ref="${esc(ref)}" data-platform="${esc(g.platform)}" data-model-full="${modelFull}"
                  title="${esc(title)}">
      <span class="model-chip-label">${esc(text)}${rateHtml}</span>
      <span class="model-chip-actions">
        <button type="button" class="icon-btn chip-act" title="复制模型 ID" aria-label="复制模型 ID" data-act="copy" draggable="false">${svgIcon("copy")}</button>
        <button type="button" class="icon-btn chip-act" title="在测试台测试该模型" aria-label="在测试台测试该模型" data-act="test" draggable="false">${svgIcon("play")}</button>
        ${toggleBtn}
      </span>
    </span>`;
  },

  bindPalette(el) {
    el.querySelectorAll(".palette-chip").forEach((chip) => {
      chip.ondragstart = (ev) => {
        this._dragRef = chip.dataset.ref;
        ev.dataTransfer.effectAllowed = "copy";
        ev.dataTransfer.setData("text/plain", chip.dataset.ref);
        chip.classList.add("dragging");
        this.startDragScroll();
      };
      chip.ondragend = () => {
        chip.classList.remove("dragging");
        this._dragRef = "";
        this.stopDragScroll();
      };
      // 整块点击复制模型 ID；点内部操作按钮时不触发
      chip.onclick = (e) => {
        if (e.target.closest(".model-chip-actions")) return;
        navigator.clipboard.writeText(chip.dataset.ref)
          .then(() => toast(`已复制 ${chip.dataset.ref}`, "ok")).catch(() => toast("复制失败", "err"));
      };
      chip.querySelectorAll("[data-act]").forEach((b) => {
        b.onclick = async (e) => {
          e.stopPropagation();
          if (b.dataset.act === "test") {
            ProxyPlayground.openWith(chip.dataset.modelFull);
          } else if (b.dataset.act === "add" || b.dataset.act === "remove") {
            await this.togglePaletteMember(chip, b.dataset.act, b);
          } else {
            navigator.clipboard.writeText(chip.dataset.ref)
              .then(() => toast(`已复制 ${chip.dataset.ref}`, "ok")).catch(() => toast("复制失败", "err"));
          }
        };
      });
    });
  },
};

document.addEventListener("DOMContentLoaded", () => {
  if (location.pathname !== "/entries-view") return;
  Entries.bindDragScroll();
  Entries.bindTouchDrag();
  Entries.bindDrawer();
  Entries.load();
  Entries.connectFlow();
});
