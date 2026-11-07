/* 模型用量统计页（/usage-view）。
   数据来自 /api/usage/summary（usage_daily 日聚合，保留 7 天）；
   复用 app.js 的全局工具（api/esc/fmtCredits/svgIcon/platformIcon 等）。 */

function fmtNum(n) {
  const v = Number(n) || 0;
  return v.toLocaleString("zh-CN");
}

function fmtTokens(n) {
  const v = Number(n) || 0;
  if (v >= 1e8) return (v / 1e8).toFixed(2) + " 亿";
  if (v >= 1e4) return (v / 1e4).toFixed(2) + " 万";
  return fmtNum(v);
}

function usageDayLabel(day) {
  // "2026-11-07" → "11-07（今天）/ 11-06（昨天）"
  const now = new Date();
  const p = (x) => String(x).padStart(2, "0");
  const today = `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())}`;
  const yst = new Date(now.getTime() - 86400000);
  const yday = `${yst.getFullYear()}-${p(yst.getMonth() + 1)}-${p(yst.getDate())}`;
  const md = day.slice(5);
  if (day === today) return `${md}（今天）`;
  if (day === yday) return `${md}（昨天）`;
  return md;
}

const Usage = {
  async load() {
    const groups = document.getElementById("usage-groups");
    if (!groups) return;   // 非统计页静默跳过
    try {
      const params = new URLSearchParams({
        platform: document.getElementById("usage-filter-platform").value || "",
        account_id: document.getElementById("usage-filter-account").value || "",
      });
      const res = await api(`/api/usage/summary?${params}`);
      this.renderFilters(res.platforms || []);
      this.renderTotals(res.total || {});
      this.renderTrend(res.days || []);
      this.renderGroups(res.platforms || []);
    } catch (e) {
      groups.innerHTML = `<div class="card settings-card"><div class="muted">${esc(e.message)}</div></div>`;
    }
  },

  renderFilters(platforms) {
    // 平台下拉保持选择不重置；账号下拉跟随平台变化（清空时列全部平台账号）
    const platSel = document.getElementById("usage-filter-platform");
    const accSel = document.getElementById("usage-filter-account");
    if (!platSel.dataset.ready) {
      platSel.innerHTML = `<option value="">全部平台</option>` +
        [...new Set([...platforms.map((p) => p.platform)])]
          .map((k) => `<option value="${esc(k)}">${esc(platformLabel(k))}</option>`)
          .join("");
      platSel.dataset.ready = "1";
      platSel.value = this._lastPlatform || "";
      platSel.addEventListener("change", () => {
        this._lastPlatform = platSel.value;
        this._lastAccount = "";
      });
    }
    const cur = platSel.value;
    const accs = cur
      ? (platforms.find((p) => p.platform === cur)?.accounts || [])
      : platforms.flatMap((p) => p.accounts || []);
    accSel.innerHTML = `<option value="">全部账号</option>` +
      accs.map((a) =>
        `<option value="${esc(a.account_id)}">${esc(a.account_name || a.account_id)}（${esc(platformLabel(a.platform))}）</option>`
      ).join("");
    accSel.value = this._lastAccount || "";
  },

  renderTotals(total) {
    document.getElementById("usage-total-requests").textContent = fmtNum(total.requests || 0);
    document.getElementById("usage-total-prompt").textContent = fmtTokens(total.prompt_tokens || 0);
    document.getElementById("usage-total-completion").textContent = fmtTokens(total.completion_tokens || 0);
  },

  renderTrend(days) {
    const el = document.getElementById("usage-trend");
    if (!days.length) {
      el.innerHTML = `<div class="muted">近 7 天暂无调用记录（统计从本次部署后开始累计）。</div>`;
      return;
    }
    const max = Math.max(...days.map((d) => d.completion_tokens + d.prompt_tokens), 1);
    el.innerHTML = days.map((d) => {
      const total = d.prompt_tokens + d.completion_tokens;
      const pPct = Math.round((d.prompt_tokens / max) * 100);
      const cPct = Math.round((d.completion_tokens / max) * 100);
      return `<div class="usage-trend-row">
        <span class="usage-trend-day">${esc(usageDayLabel(d.day))}</span>
        <span class="usage-trend-bar" title="输入 ${fmtNum(d.prompt_tokens)} · 输出 ${fmtNum(d.completion_tokens)} tokens">
          <span class="usage-trend-seg prompt" style="width:${pPct}%"></span><span class="usage-trend-seg completion" style="width:${cPct}%"></span>
        </span>
        <span class="usage-trend-val">${fmtTokens(total)} tok · ${fmtNum(d.requests)} 次</span>
      </div>`;
    }).join("");
  },

  renderGroups(platforms) {
    const el = document.getElementById("usage-groups");
    if (!platforms.length) {
      el.innerHTML = `<div class="card settings-card"><div class="muted">暂无用量数据：反代成功调用后这里会按账号统计各模型消耗。</div></div>`;
      return;
    }
    el.innerHTML = platforms.map((p) => `
      <div class="card settings-card">
        <div class="users-head">
          <h3>${platformIcon(p.platform)} ${esc(platformLabel(p.platform))}
            <span class="muted model-meta">${fmtNum(p.requests)} 次 · 输出 ${fmtTokens(p.completion_tokens)} tok</span></h3>
        </div>
        ${(p.accounts || []).map((a) => this.renderAccount(p, a)).join("")}
      </div>`).join("");
  },

  renderAccount(p, a) {
    const rows = (a.models || []).map((m) => `
      <tr>
        <td><code>${esc(m.model)}</code></td>
        <td>${fmtNum(m.requests)}</td>
        <td>${fmtTokens(m.prompt_tokens)}</td>
        <td><strong>${fmtTokens(m.completion_tokens)}</strong></td>
      </tr>`).join("");
    return `
      <div class="usage-account">
        <div class="usage-account-head">
          ${esc(a.account_name || a.account_id || "（已删除账号）")}
          <span class="muted model-meta">${fmtNum(a.requests)} 次 · 输入 ${fmtTokens(a.prompt_tokens)} · 输出 ${fmtTokens(a.completion_tokens)} tok</span>
        </div>
        <div class="table-wrapper">
          <table class="table">
            <thead><tr><th>模型</th><th>请求数</th><th>输入 tokens</th><th>输出 tokens</th></tr></thead>
            <tbody>${rows || `<tr><td colspan="4" class="empty">无明细</td></tr>`}</tbody>
          </table>
        </div>
      </div>`;
  },
};

document.addEventListener("DOMContentLoaded", () => {
  if (location.pathname === "/usage-view") Usage.load();
});
