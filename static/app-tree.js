/* AI福利自动签到系统 前端逻辑：账号树。
   以**经典脚本**加载（非 ES module），顶层 const/function 在全局词法作用域内
   互相可见。拆分的目的是按职责分文件，不引入打包/构建步骤。 */
/* ---------- 树 ---------- */
const Tree = {
  data: null,
  expanded: new Set(),
  detailOpen: new Set(),   // 展开额度详情的账号 id
  /* 正在查询额度的账号 id：点「刷新额度」后到后端真正返回之间，行内要能看得出
     「正在刷新」——否则只有一个 2.6s 就消失的 toast，用户会以为按钮没反应。
     这个集合既驱动行内转圈，也驱动轮询的退出条件。 */
  refreshing: new Set(),
  async load(opts = {}) {
    if (!document.getElementById("tree")) return;   // 非账号管理页无需渲染
    try {
      this.data = await api("/api/tree");
      for (const p of this.data.platforms || []) {
        if (isCustomPlatform(p.platform)) CUSTOM_LABELS[p.platform] = p.name;
      }
      this.restoreExpanded(opts.keepExpanded);
      this.render();
      Quota.load();   // 树变化后同步顶部额度总览（仅在账号管理页生效）
    } catch (e) { toast(e.message, "err"); }
  },
  restoreExpanded(keepExpanded = false) {
    // 平台优先级拖拽结束后按拖前状态原样恢复，不再强行展开默认层。
    if (keepExpanded) return;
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
    this.data.platforms.forEach((p) => { html += this.renderNode(p); });
    if (!html) html = `<div class="empty-tree">${svgIcon("box", "empty-tree-icon")}<p>还没有账号，点击右上角「添加账号」开始</p></div>`;
    root.innerHTML = html;
    this.bind();
  },
  renderNode(node) {
    if (node.type === "account") return this.renderAccount(node);
    const isPlatform = node.type === "platform";
    const collapsed = !this.expanded.has(node.id);
    const count = this.countAccounts(node);
    const hasChildren = (node.children || []).length > 0;
    let icon = "";
    if (isPlatform) icon = platformIcon(node.platform);
    else icon = `<span class="platform-icon group">${svgIcon("folder")}</span>`;

    const childrenHtml = (node.children || []).map((c) => this.renderNode(c)).join("");
    const emptyHint = !hasChildren && !isPlatform
      ? `<div class="muted" style="padding:4px 0 4px 30px;font-size:12px">（空分组）</div>` : "";

    return `
    <div class="tree-node" data-id="${node.id}" data-type="${node.type}" data-platform="${node.platform}">
      <div class="tree-row ${isPlatform ? "platform-row" : ""}" draggable="true" data-drop="${node.id}"
           ${isPlatform ? `title="拖动调整平台顺序（越靠上越靠前），点击展开 / 收起"` : ""}>
        ${isPlatform ? `<span class="tree-grip" title="拖动调整平台顺序">≡</span>` : ""}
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
          ${isPlatform && isCustomPlatform(node.platform) ? `<button class="icon-btn" title="编辑提供商（名称 / baseUrl / 模型表）" data-edit-provider="${esc(node.platform)}">${svgIcon("pencil")}</button>
          <button class="icon-btn danger" title="删除提供商（连同其分组与账号）" data-del-provider="${esc(node.platform)}">${svgIcon("trash")}</button>` : ""}
        </span>
      </div>
      <div class="tree-children ${collapsed ? "collapsed-tree" : ""}">${childrenHtml}${emptyHint}</div>
    </div>`;
  },
  renderAccount(a) {
    const fullStatus = a.last_status || "";
    // 状态：桌面端行内显示文字徽章；触屏/窄屏行内隐藏，收进展开面板（account-meta-status）
    // 停用只影响反代（反代徽章显示「已停用」），签到状态照常展示
    let stCls, stText;
    if (platformMeta(a.platform)?.hasCheckin === false) {
      // 自定义提供商无签到概念：中性灰徽章，不渲染成黄色「未签到」
      stCls = "off"; stText = "无需签到";
    } else if (!fullStatus) { stCls = "warn"; stText = "未签到"; }
    else { stCls = statusClassFor(a.platform, fullStatus, a.last_ok); stText = fullStatus; }
    const stHtml = `<span class="account-status ${stCls}" data-status="${esc(stText)}" title="${esc(stText)}">${esc(stText)}</span>`;
    // 反代状态：与 API 反代页账号池同源；桌面端行内显示短徽章，完整原因/剩余时间在悬浮提示与展开面板
    const ps = proxyStateOf(a);
    const psBadge = `<span class="account-proxy ${ps.cls}" title="反代状态：${esc(ps.long)}">${esc(ps.short)}</span>`;
    // 账号级「优先使用该账号」：该平台优先只用勾选账号，全不可用才回落其它账号。
    // 只在真正会生效时显示徽章（参与反代），勾着但不反代的状态没有意义。
    const firstBadge = (a.use_first && a.proxy_enabled !== false && a.enabled)
      ? `<span class="account-first" title="优先使用该账号：本平台优先只调度该账号；它冷却 / 停用 / 额度用尽后才使用其它账号">优先</span>`
      : "";
    const toggleIcon = a.enabled ? svgIcon("pause") : svgIcon("power");
    const qs = quotaState(a.quota, a.platform);
    // 登录已失效：行内直接给「用手机验证码重新登录」入口（不再要求先进账号设置）
    const quotaExpired = !!a.quota?.expired;
    const isZcode = a.platform === "zcode";
    const refreshing = this.refreshing.has(a.id);
    const detailOpen = this.detailOpen.has(a.id);
    // 次要信息统一收纳进账号行展开面板；移动端 UID/签到状态也放这里（行内不再显示）
    const metaRows = [];
    metaRows.push(`<div class="account-meta-row account-meta-status" title="签到状态"><span class="account-meta-label">签到状态</span><span class="account-meta-value meta-status ${stCls}">${esc(stText)}</span></div>`);
    // 反代异常（冷却中/登录失效）时在异常提示旁提供「手动恢复」，立即清除池状态重新参与调度
    const pxNow = a.proxy || {};
    const canRestoreProxy = a.enabled && a.proxy_enabled !== false && (pxNow.cooling || pxNow.disabled);
    const proxyRestoreBtn = canRestoreProxy
      ? `<button class="icon-btn meta-proxy-reset" title="${pxNow.disabled ? "手动恢复：清除登录失效标记（若凭证仍失效会被再次禁用；建议先重新授权）" : "手动恢复：清除冷却，立即重新参与反代调度"}" data-proxy-reset="${a.id}">${svgIcon("refresh")}</button>`
      : "";
    metaRows.push(`<div class="account-meta-row account-meta-proxy" title="API 反代状态"><span class="account-meta-label">反代状态</span><span class="account-meta-value meta-status ${ps.cls}">${esc(ps.long)}</span>${proxyRestoreBtn}</div>`);
    if (a.use_first) {
      metaRows.push(`<div class="account-meta-row" title="账号级「优先使用该账号」"><span class="account-meta-label">调度优先级</span><span class="account-meta-value">优先使用该账号（${a.proxy_enabled === false ? "但未参与反代，暂不生效" : "本平台优先用它，不可用时才轮到其它账号"}）</span></div>`);
    }
    if (a.max_concurrency !== null && a.max_concurrency !== undefined) {
      const eff = a.max_concurrency_effective;
      const text = a.max_concurrency === 0
        ? "不限并发（账号级配置）"
        : `${a.max_concurrency} 路（账号级配置${eff !== a.max_concurrency ? `，忙码收窄中现为 ${eff || "不限"}` : ""}）`;
      metaRows.push(`<div class="account-meta-row" title="账号级并发上限：优先于平台插件默认值"><span class="account-meta-label">并发上限</span><span class="account-meta-value">${text}</span></div>`);
    }
    if (a.uid) {
      metaRows.push(`<div class="account-meta-row account-meta-uid" title="账号 UID"><span class="account-meta-label">UID</span><code>${esc(a.uid)}</code></div>`);
    }
    if (a.platform === "trae") {
      // 重置设备号按钮收纳到设备号值右侧（原行内按钮已移除，空出行宽）
      const dev = a.device_id
        ? `<code>${esc(a.device_id)}</code>`
        : `<span class="account-meta-value muted">未生成</span>`;
      metaRows.push(`<div class="account-meta-row" title="签到设备号"><span class="account-meta-label">设备号</span>${dev}<button class="icon-btn meta-device-reset" title="重置设备号并重试签到" data-reset-device="${a.id}">${svgIcon("refresh")}</button></div>`);
    } else if (a.platform === "qoder" && a.token_masked) {
      metaRows.push(`<div class="account-meta-row" title="Qoder 凭证 Token（脱敏）"><span class="account-meta-label">Token</span><code>${esc(a.token_masked)}</code></div>`);
    } else if (a.platform === "zcode") {
      // ZCode 的 Plan 凭证（zcodejwttoken）没有免交互续期途径：失效只能重新授权。
      // 实测该 JWT 通常不带 exp（只有 iat/sub），故「未声明」是正常状态而非异常。
      const exp = a.zcode_jwt_expires_at;
      const expText = exp ? fmtDateTime(exp) : "未声明（服务端判定）";
      metaRows.push(`<div class="account-meta-row" title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"><span class="account-meta-label">Plan JWT</span><span class="account-meta-value">${esc(expText)}</span></div>`);
    } else if (a.token_masked) {
      // 平台 account_view 钩子 / custom 下发的掩码凭证行
      const label = isCustomPlatform(a.platform) ? "API Key" : "Token";
      const expText = a.token_expires_at ? fmtDateTime(a.token_expires_at) : "不过期";
      metaRows.push(`<div class="account-meta-row" title="${esc(platformLabel(a.platform))} 凭证（脱敏）"><span class="account-meta-label">${label}</span><code>${esc(a.token_masked)}</code><span class="account-meta-value muted">${esc(expText)}</span></div>`);
    } else if (a.zcode_jwt_expires_at !== undefined) {
      // ZCode 业务 JWT 寿命短：展示到期时间供用户判断是否需续期（无 exp 属正常）
      const exp = a.zcode_jwt_expires_at;
      const expText = exp ? fmtDateTime(exp) : "未声明（服务端判定）";
      metaRows.push(`<div class="account-meta-row" title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"><span class="account-meta-label">Plan JWT</span><span class="account-meta-value">${esc(expText)}</span></div>`);
    }
    metaRows.push(`<div class="account-meta-row" title="账号添加时间"><span class="account-meta-label">添加时间</span><span class="account-meta-value">${a.created_at ? fmtDateTime(a.created_at) : "—"}</span></div>`);
    metaRows.push(`<div class="account-meta-row" title="最近签到时间"><span class="account-meta-label">最近签到</span><span class="account-meta-value" data-last-checkin>${a.last_checkin_at ? fmtDateTime(a.last_checkin_at) : "从未签到"}</span></div>`);
    return `
    <div class="tree-node" data-id="${a.id}" data-type="account" data-platform="${a.platform}">
      <div class="tree-row" draggable="true" data-drop="${a.id}" data-row-account="${a.id}" title="点击查看额度详情">
        <span class="tree-caret ${detailOpen ? "" : "collapsed"}">${svgIcon("chevron-down")}</span>
        ${platformIcon(a.platform)}
        <span class="tree-label">
          <span class="tree-name" title="${esc(a.name)}">${esc(a.name)}</span>
</span>
        ${stHtml}
        ${firstBadge}
        ${psBadge}
        <span class="account-quota ${refreshing ? "is-refreshing" : ""}">
          ${qs.bar}
          <span class="account-quota-text ${qs.cls}" title="${isZcode && qs.tokens ? esc(`${qs.tokens} token · ${ZCODE_UNIT_HINT}`) : "额度"}">${refreshing ? "查询中…" : esc(qs.text)}</span>
          <button class="icon-btn quota-refresh" title="${refreshing ? "正在查询额度…" : "刷新额度"}" data-quota-refresh="${a.id}" ${refreshing ? "disabled aria-busy=\"true\"" : ""}>${svgIcon("refresh-fill")}</button>
        </span>
        <span class="tree-actions">
          ${(platformMeta(a.platform)?.hasCheckin === false) ? "" : `<button class="icon-btn" title="立即签到" data-checkin="${a.id}">${svgIcon("play")}</button>`}
          ${platformMeta(a.platform)?.extra?.claims ? `<button class="icon-btn claim-btn" title="领取活动福利" data-claim="${a.id}">${svgIcon("gift")}</button>` : ""}
          ${(a.platform === "officeace") ? `<button class="icon-btn" title="免费体验套餐：查询状态 / 开通（0 元，不自动续费）" data-officeace-trial="${a.id}">${svgIcon("gift")}</button>` : ""}
          ${quotaExpired ? `<button class="icon-btn reauth-quick" title="登录已失效：重新登录（默认手机验证码，也可切换 Cookie / 凭证；名称与分组保持不变）" data-reauth="${a.id}">${svgIcon("key")}</button>` : ""}
          ${platformMeta(a.platform)?.extra?.claimGift ? `<button class="icon-btn claim-btn" title="领取活动套餐（需人机验证）" data-zcode-claim="${a.id}">${svgIcon("gift")}</button>` : ""}
          <button class="icon-btn" title="编辑（改名 / 移动）" data-edit="${a.id}" data-type="account">${svgIcon("pencil")}</button>
          <button class="icon-btn" title="${a.enabled ? "停用（仅退出反代，签到/续期照常）" : "启用"}" data-toggle-enable="${a.id}" data-enabled="${a.enabled}">${toggleIcon}</button>
          <button class="icon-btn danger" title="删除" data-delaccount="${a.id}">${svgIcon("trash")}</button>
        </span>
      </div>
      <div class="tree-account-detail ${detailOpen ? "" : "collapsed-detail"}">
        <div class="account-meta">${metaRows.join("")}</div>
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
        if (this.refreshing.has(aid)) return;      // 已在查询中，忽略重复点击
        // 先进入「查询中」再发请求：结果要等上游，不能让用户对着没反应的按钮干等
        this.refreshing.add(aid);
        this.paintRefresh(aid);
        try {
          await api(`/api/quota/refresh/${aid}`, { method: "POST" });
          this.pollQuota(aid);
        } catch (e) {
          this.refreshing.delete(aid);
          this.paintRefresh(aid);
          toast(e.message, "err");
        }
      };
    });

    // 手动恢复反代异常状态（冷却中/登录失效）：清除账号池标记后立即重新参与调度
    root.querySelectorAll("[data-proxy-reset]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const aid = el.dataset.proxyReset;
        try {
          const res = await api(`/api/proxy/reset/${aid}`, { method: "POST" });
          toast(res.changed ? "已恢复为正常状态" : "该账号当前已是正常状态", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });

    // 插件平台通用领取：调用后端账号的 claim 钩子（不依赖浏览器过码）
    root.querySelectorAll("[data-claim]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (el.disabled) return;
        el.disabled = true;
        try {
          const res = await api(`/api/accounts/${el.dataset.claim}/claim`,
                                { method: "POST" });
          toast(res.status || (res.ok ? "领取成功" : "没有可领取的福利"),
                res.ok ? "ok" : "");
          Quota.load();
        } catch (e) {
          toast(e.message, "err");
        } finally {
          el.disabled = false;
        }
      };
    });

    // ZCode：领取活动套餐（需浏览器过码，见 ZcodeClaim）
    root.querySelectorAll("[data-zcode-claim]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        ZcodeClaim.open(el.dataset.zcodeClaim);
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

    // 登录已失效账号的快捷入口：直接打开「重新登录」弹窗（验证码平台主路径）
    root.querySelectorAll("[data-reauth]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        ReauthModal.open(el.dataset.reauth);
      };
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
    // 编辑/删除自定义提供商（平台根上的按钮）
    root.querySelectorAll("[data-edit-provider]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        await ProviderModal.edit(el.dataset.editProvider);
      };
    });
    root.querySelectorAll("[data-del-provider]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const platform = el.dataset.delProvider;
        const label = platformLabel(platform);
        if (!confirm(`确定删除提供商「${label}」？其分组与账号（含凭证、签到记录）将一并删除。`)) return;
        try {
          await api(`/api/providers/${platform.split(":")[1]}`, { method: "DELETE" });
          toast("提供商已删除", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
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
          this.pollAccount(el.dataset.resetDevice);  // 重试完成后自动刷新额度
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
        const node = el.closest(".tree-node");
        const badge = node?.querySelector(".account-status");
        const old = badge?.dataset.status || badge?.textContent || "";
        const oldCls = badge ? [...badge.classList].find(c => c !== "account-status") || "off" : "off";
        applyAccountStatus(node, "warn", "签到中…（限流会自动重试，约 1-2 分钟）");
        try {
          await api(`/api/checkin/run/${el.dataset.checkin}`, { method: "POST" });
          this.pollAccount(el.dataset.checkin, node, old, oldCls);
        } catch (e) {
          toast(e.message, "err");
          if (node && old) applyAccountStatus(node, oldCls, old);
        }
      };
    });
    // 果办免费体验套餐：先只读预览，确认协议后才会提交零元订单
    root.querySelectorAll("[data-officeace-trial]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        await OfficeAceTrial.open(el.dataset.officeaceTrial);
      };
    });
    // 拖拽：
    //  - 账号/分组 → 分组或平台根（现有移动语义）
    //  - 平台根 → 平台根（重排优先级）；拖动期间用根节点上的类收起全部子节点，
    //    松手后移除类即恢复拖拽前的展开状态，不动 expanded 集合。
    let dragId = null, dragType = null, dragPlatform = null;
    root.querySelectorAll("[draggable=true]").forEach((row) => {
      row.ondragstart = (ev) => {
        const node = row.closest(".tree-node");
        dragType = node.dataset.type;
        if (dragType === "platform") {
          dragId = node.dataset.platform;
          dragPlatform = node.dataset.platform;
          root.classList.add("platform-dragging");
          ev.dataTransfer.setData("text/plain", `platform:${dragPlatform}`);
        } else {
          dragId = node.dataset.id;
          dragPlatform = null;
          ev.dataTransfer.setData("text/plain", `${dragType}:${dragId}`);
        }
        row.classList.add("dragging");
        ev.dataTransfer.effectAllowed = "move";
      };
      row.ondragend = () => {
        row.classList.remove("dragging");
        root.classList.remove("platform-dragging");
        root.querySelectorAll(".drop-target,.drop-before,.drop-after").forEach((x) =>
          x.classList.remove("drop-target", "drop-before", "drop-after"));
        dragId = null; dragType = null; dragPlatform = null;
      };
    });
    root.querySelectorAll("[data-drop]").forEach((row) => {
      const node = row.closest(".tree-node");
      row.ondragover = (ev) => {
        if (!dragId) return;
        if (dragType === "platform") {
          if (node.dataset.type !== "platform") return;   // 平台只与平台根换序
          ev.preventDefault();
          ev.dataTransfer.dropEffect = "move";
          const rect = row.getBoundingClientRect();
          const after = ev.clientY > rect.top + rect.height / 2;
          row.classList.toggle("drop-before", !after);
          row.classList.toggle("drop-after", after);
          row.classList.remove("drop-target");
          return;
        }
        ev.preventDefault();
        row.classList.add("drop-target");
      };
      row.ondragleave = (ev) => {
        // 在行内子元素之间移动会触发 dragleave；只处理真正离开该行
        if (ev.relatedTarget && row.contains(ev.relatedTarget)) return;
        row.classList.remove("drop-target", "drop-before", "drop-after");
      };
      row.ondrop = async (ev) => {
        ev.preventDefault();
        const after = row.classList.contains("drop-after");
        row.classList.remove("drop-target", "drop-before", "drop-after");
        if (!dragId) return;
        if (dragType === "platform") {
          if (node.dataset.type !== "platform") return;
          const from = dragPlatform, to = node.dataset.platform;
          dragId = null; dragType = null; dragPlatform = null;
          await this.reorderPlatform(from, to, after);
          return;
        }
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
        dragId = null; dragType = null; dragPlatform = null;
      };
    });
  },
  /** 平台根重排：ids 顺序即优先级；拖拽结束后按拖前展开状态重绘。 */
  async reorderPlatform(from, to, after) {
    if (!from || !to || from === to) return;
    const ids = this.data.platforms.map((p) => p.platform).filter((x) => x !== from);
    let at = ids.indexOf(to);
    if (at < 0) at = ids.length - 1;
    ids.splice(after ? at + 1 : at, 0, from);
    try {
      await api("/api/tree/platforms/reorder", { method: "POST", body: { ids } });
      toast("平台顺序已更新", "ok");
      await this.load({ keepExpanded: true });
    } catch (e) { toast(e.message, "err"); }
  },
  /** 只重绘某个账号的额度区块（不动整棵树）：
      整树重绘会重建 DOM，打断滚动与展开状态，而额度刷新只需要更新
      那一个「剩余 X / 查询中…」。 */
  paintRefresh(accountId) {
    const row = document.querySelector(`[data-row-account="${CSS.escape(accountId)}"]`);
    const host = row && row.querySelector(".account-quota");
    if (!host) { this.render(); return; }   // 行没找到（例如被折叠）：退回整树重绘
    const account = this.findAccount(accountId);
    if (!account) return;
    const qs = quotaState(account.quota, account.platform);
    const refreshing = this.refreshing.has(accountId);
    const isZcode = account.platform === "zcode";
    host.classList.toggle("is-refreshing", refreshing);
    const text = host.querySelector(".account-quota-text");
    if (text) {
      text.className = `account-quota-text ${qs.cls}`;
      text.textContent = refreshing ? "查询中…" : qs.text;
    }
    const btn = host.querySelector("[data-quota-refresh]");
    if (btn) {
      btn.disabled = refreshing;
      btn.title = refreshing ? "正在查询额度…" : "刷新额度";
      if (refreshing) btn.setAttribute("aria-busy", "true");
      else btn.removeAttribute("aria-busy");
    }
    // 展开面板里的额度详情也一起更新（它由后端快照渲染，刷新完成后才有新值）
    const detail = row.parentElement && row.parentElement.querySelector(".tree-account-detail");
    if (detail && !refreshing) {
      const card = detail.querySelector(".quota-card, .quota-card-hint");
      if (card) card.outerHTML = quotaDetailHtml(account);
    }
    if (isZcode && text) {
      text.title = qs.tokens ? `${qs.tokens} token · ${ZCODE_UNIT_HINT}` : "额度";
    }
  },
  findAccount(accountId) {
    let found = null;
    const walk = (node) => {
      if (found) return;
      if (node.type === "account") {
        if (node.id === accountId) found = node;
        return;
      }
      (node.children || []).forEach(walk);
    };
    ((this.data && this.data.platforms) || []).forEach(walk);
    return found;
  },
  /** 全量刷新期间把每个账号行都标成「查询中」——后端是一起发起的，
      只给顶部总览转圈会让下面每行的旧余额看起来像没在刷。 */
  markAllRefreshing(on) {
    const ids = [];
    const walk = (node) => {
      if (node.type === "account") { ids.push(node.id); return; }
      (node.children || []).forEach(walk);
    };
    ((this.data && this.data.platforms) || []).forEach(walk);
    if (on) ids.forEach((id) => this.refreshing.add(id));
    else ids.forEach((id) => this.refreshing.delete(id));
    if (!document.querySelector("[data-row-account]")) return;
    ids.forEach((id) => this.paintRefresh(id));
  },
  async pollQuota(accountId) {
    const deadline = Date.now() + 60000;
    try {
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        try {
          const res = await api(`/api/quota/status`);
          if ((res.refreshing || []).includes(accountId)) continue;
          await this.load();          // 拿到新快照：整树 + 顶部总览一起更新
          return;
        } catch (e) { /* 忽略轮询失败 */ }
      }
      await this.load();
    } finally {
      // 无论成功、超时还是异常，都要退出刷新态，否则按钮会一直转
      this.refreshing.delete(accountId);
      this.paintRefresh(accountId);
    }
  },
  async pollAccount(accountId, node, oldText, oldCls) {
    const deadline = Date.now() + 180000;  // 最多等 3 分钟
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 5000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) continue;           // 仍在执行
        if (node && res.last_status) {
          const plat = node.dataset?.platform || "";
          // 用接口返回的真实布尔 ok，不按文案关键字猜（ZCode/国际版文案不含关键字）
          applyAccountStatus(node, statusClassFor(plat, res.last_status, res.ok), res.last_status);
          const t = node.querySelector("[data-last-checkin]");
          if (t && res.last_checkin_at) t.textContent = fmtDateTime(res.last_checkin_at);
          toast(res.ok ? "签到成功" : "签到未成功", res.ok ? "ok" : "");
        }
        // 签到完成：重拉账号树与额度总览，额度展示自动更新
        // （后端在签到成功时已同步刷新额度快照，这里只需重新取缓存）
        this.load();
        return;
      } catch (e) { /* 轮询失败继续 */ }
    }
    if (node && oldText) applyAccountStatus(node, oldCls || "off", oldText);
  },
  async runAll(btn) {
    btn.disabled = true;
    const label = btn.querySelector("span");
    const oldText = label ? label.textContent : "";
    if (label) label.textContent = "签到中…";
    // 批量签到走后台队列，账号多时要跑一会儿：轮询进度更新文案，避免看起来卡死
    const started = Date.now();
    let timer = null;
    if (label) {
      timer = setInterval(async () => {
        try {
          const p = await api("/api/checkin/progress");
          if (p && p.running && p.total) {
            const sec = Math.max(0, Math.floor((Date.now() - started) / 1000));
            const mm = Math.floor(sec / 60);
            const ss = String(sec % 60).padStart(2, "0");
            label.textContent = `签到中… ${p.done}/${p.total}（${mm}:${ss}）`;
          }
        } catch (e) { /* 忽略轮询失败 */ }
      }, 2000);
    }
    try {
      const res = await api("/api/checkin/run", { method: "POST", body: {} });
      const okCount = res.results.filter((r) => r.ok).length;
      toast(`签到完成：${okCount}/${res.results.length} 成功`, okCount === res.results.length ? "ok" : "");
      this.load();
    } catch (e) { toast(e.message, "err"); }
    finally {
      if (timer) clearInterval(timer);
      btn.disabled = false;
      if (label) label.textContent = oldText || "全部签到";
    }
  },
};

