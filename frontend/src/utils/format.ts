/** 时间 / 数值格式化（与旧版 app-core.js 的展示口径保持一致）。 */

export function fmtTime(ts?: number | null): string {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

export function fmtDateTime(ts?: number | null): string {
  if (!ts) return "长期有效";
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime()) || d.getFullYear() >= 2099) return "长期有效";
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 分片/账号到期文案：不足 1 天显示「Xh」，否则走完整日期。 */
export function fmtExpireShort(ts?: number | null): string {
  if (!ts) return "长期有效";
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime()) || d.getFullYear() >= 2099) return "长期有效";
  const left = ts - Date.now() / 1000;
  if (left > 0 && left < 86400) return `${Math.max(1, Math.ceil(left / 3600))}h`;
  return fmtDateTime(ts);
}

export function fmtCredits(v: unknown): string {
  const n = Number(v);
  if (!isFinite(n)) return "—";
  const rounded = Math.round(n * 100) / 100;
  return (rounded === 0 ? 0 : rounded).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

/** 秒数转人类可读时长（冷却剩余时间用）。 */
export function fmtDuration(sec: number): string {
  sec = Math.max(0, Math.ceil(sec));
  if (sec >= 3600) {
    const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
    return m ? `${h}小时${m}分` : `${h}小时`;
  }
  if (sec >= 60) {
    const m = Math.floor(sec / 60), s = sec % 60;
    return s ? `${m}分${s}秒` : `${m}分钟`;
  }
  return `${sec}秒`;
}

export function fmtRate(rate?: number | null): string {
  if (rate === null || rate === undefined || !isFinite(Number(rate))) return "";
  return `x${Number(rate).toFixed(2)}`;
}

export function shortText(s: unknown, n = 60): string {
  const text = String(s ?? "").replace(/\s+/g, " ").trim();
  return text.length > n ? text.slice(0, n) + "…" : text;
}

export function fmtNum(n: unknown): string {
  return (Number(n) || 0).toLocaleString("zh-CN");
}

export function fmtTokens(n: unknown): string {
  const v = Number(n) || 0;
  if (v >= 1e8) return (v / 1e8).toFixed(2) + " 亿";
  if (v >= 1e4) return (v / 1e4).toFixed(2) + " 万";
  return fmtNum(v);
}

/** 用量页的日期标签：2026-11-07 → 11-07（今天）/ 11-06（昨天） */
export function usageDayLabel(day: string): string {
  const now = new Date();
  const p = (x: number) => String(x).padStart(2, "0");
  const today = `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())}`;
  const yst = new Date(now.getTime() - 86400000);
  const yday = `${yst.getFullYear()}-${p(yst.getMonth() + 1)}-${p(yst.getDate())}`;
  const md = (day || "").slice(5);
  if (day === today) return `${md}（今天）`;
  if (day === yday) return `${md}（昨天）`;
  return md || day;
}

export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* 回退到 execCommand */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}