/** 额度 / 反代状态的可视化口径（与旧版 app-core.js 对齐，供组件渲染）。 */
import type { Account, ProxyRuntimeState, Quota, QuotaSegment } from "@/api/types";
import { fmtCredits, fmtDateTime, fmtDuration, fmtExpireShort } from "./format";

const boot = (typeof window !== "undefined" && window.__BOOT__) || {};

/** ZCode token→积分 折算比（唯一真相源在后端 config，经 index.html 注入）。 */
export const ZCODE_TOKENS_PER_CREDIT = Number(boot.zcodeTokensPerCredit) || Number(window.ZCODE_TOKENS_PER_CREDIT) || 31874;
export const ZCODE_UNIT_HINT = `1 积分 ≈ ${fmtCredits(ZCODE_TOKENS_PER_CREDIT)} Token`;

export function zcodeTokensToCredits(tokens: unknown): number {
  const n = Number(tokens);
  if (!isFinite(n)) return 0;
  return n / ZCODE_TOKENS_PER_CREDIT;
}

export function zcodeConvertedText(tokens: unknown): string {
  if (tokens === null || tokens === undefined || !isFinite(Number(tokens))) return "";
  return `（${fmtCredits(tokens)} token）`;
}

export type CreditTone = "safe" | "within30" | "within15" | "within7" | "within3" | "within1" | "zcode";

/** 到期紧迫度分档（用于分段条颜色）。 */
export function creditTone(expiresAt?: number | null): CreditTone {
  if (!expiresAt) return "safe";
  const days = (expiresAt - Date.now() / 1000) / 86400;
  if (days > 30) return "safe";
  if (days > 15) return "within30";
  if (days > 7) return "within15";
  if (days > 3) return "within7";
  if (days > 1) return "within3";
  return "within1";
}

/** 分档 → 颜色类。ZCode 一律绿色（token 是赠送额度，不按到期紧迫度变红）。 */
export function toneClass(tone: CreditTone, platform?: string): string {
  return platform === "zcode" ? "zcode" : tone;
}

export function creditTip(seg: QuotaSegment & { platform?: string }): string {
  const src = seg.source || "积分";
  const kind = seg.kind ? `（${seg.kind}）` : "";
  const exp = fmtExpireShort(seg.expires_at);
  let extra = "";
  if (seg.expires_at) {
    const days = Math.max(0, Math.ceil((seg.expires_at - Date.now() / 1000) / 86400));
    extra = `（剩余 ${days} 天）`;
  }
  if (seg.platform === "zcode") {
    const credits = fmtCredits(zcodeTokensToCredits(seg.remaining));
    return `${src}${kind}\n剩余：${credits}\n原始 token：${fmtCredits(seg.remaining)}\n到期：${exp}${extra}\n（${ZCODE_UNIT_HINT}）`;
  }
  return `${src}${kind}\n剩余：${fmtCredits(seg.remaining)}\n到期：${exp}${extra}`;
}

export interface CreditCell {
  key: number;
  weight: number;
  cls: string;
  tip: string;
}

/** 额度到期分布条：每段一个色块，宽度按剩余量占比。 */
export function creditBarCells(segments: QuotaSegment[] | undefined, fallback?: number | null, platform?: string): CreditCell[] {
  let list: QuotaSegment[] = (Array.isArray(segments) ? segments : []).filter((s) => s && Number(s.remaining) > 0);
  if (!list.length && Number(fallback) > 0) {
    list = [{ remaining: Number(fallback), source: "积分", expires_at: null }];
  }
  if (!list.length) return [];
  const total = list.reduce((sum, s) => sum + Math.max(0, Number(s.remaining) || 0), 0) || 1;
  return list.map((seg, i) => {
    const amount = Math.max(0, Number(seg.remaining) || 0);
    const weight = Math.max(0.008, amount / total);
    return {
      key: i,
      weight,
      cls: toneClass(creditTone(seg.expires_at), platform),
      tip: creditTip({ platform, ...seg }),
    };
  });
}

export interface QuotaStateView {
  cls: "off" | "expired" | "unlimited" | "fail" | "ok";
  text: string;
  hasBar: boolean;
}

/** 账号额度状态（用于树内联与额度页）。 */
export function quotaState(q: Quota | null | undefined, platform: string, isCustom: boolean): QuotaStateView {
  if (!q) return { cls: "off", text: "未查询", hasBar: false };
  if (q.expired) return { cls: "expired", text: "登录已失效", hasBar: false };
  if (q.unlimited) return { cls: "unlimited", text: "不限量", hasBar: false };
  if (!q.ok) {
    if (isCustom) return { cls: "off", text: "—", hasBar: false };
    return { cls: "fail", text: "查询失败", hasBar: false };
  }
  const hasBar = creditBarCells(q.segments, q.remaining, platform).length > 0;
  if (platform === "zcode") {
    return { cls: "ok", text: `剩余 ${fmtCredits(zcodeTokensToCredits(q.remaining))}`, hasBar };
  }
  return { cls: "ok", text: `剩余 ${fmtCredits(q.remaining)}`, hasBar };
}

export const PROXY_CHANNEL_LABEL: Record<string, string> = { solo: "通用积分", work: "Work 积分" };

export function proxyChannelsText(list?: string[] | null): string {
  return (Array.isArray(list) ? list : []).map((c) => PROXY_CHANNEL_LABEL[c] || c).join(" · ");
}

export interface ProxyStateView {
  cls: "ok" | "warn" | "fail" | "off";
  short: string;
  long: string;
}

/** 账号反代运行态（与 API 反代页账号池同源）。 */
export function proxyStateOf(a: Account): ProxyStateView {
  const px: ProxyRuntimeState = a.proxy || {};
  if (!a.enabled) return { cls: "off", short: "已停用", long: "已停用（不参与反代）" };
  if (a.proxy_enabled === false) return { cls: "off", short: "不反代", long: "未参与反代（可在账号编辑中开启）" };
  if (px.disabled) {
    return { cls: "fail", short: "登录失效", long: `登录失效：${px.reason || "凭证无效"}，反代不再调度该账号` };
  }
  if (px.cooling) {
    const left = px.cooldown_until ? fmtDuration(px.cooldown_until - Date.now() / 1000) : "";
    const models = Array.isArray(px.cooling_models) ? px.cooling_models : [];
    const cool = models.length ? models.join(" · ") : proxyChannelsText(px.cooling_channels);
    const usable = proxyChannelsText(px.usable_channels);
    const scope = models.length ? "模型" : "通道";
    if (px.partial) {
      return {
        cls: "ok",
        short: models.length ? "部分模型冷却" : "部分可用",
        long: `${cool || `部分${scope}`}冷却中：${px.reason || "未知原因"}${left ? `，约 ${left} 后自动恢复` : ""}；${models.length ? "其它模型" : (usable || "其余通道")}仍可正常反代`,
      };
    }
    return {
      cls: "warn",
      short: "冷却中",
      long: `冷却中：${px.reason || "未知原因"}${cool ? `（${cool}）` : ""}${left ? `，约 ${left} 后自动恢复` : ""}`,
    };
  }
  if (px.max_concurrency && px.max_concurrency > 0 && (px.in_flight ?? 0) >= px.max_concurrency) {
    return {
      cls: "warn",
      short: "并发满",
      long: `并发已满：进行中请求 ${px.in_flight}/${px.max_concurrency}，新请求自动改用其它账号或平台，请求结束即恢复`,
    };
  }
  const busy = (px.in_flight ?? 0) > 0 ? `，进行中请求 ${px.in_flight}` : "";
  return { cls: "ok", short: "可用", long: `反代可用${busy}` };
}

/** 签到状态配色：优先使用后端落库的真实布尔 last_ok。 */
export function statusClassFor(platform: string, status: string | undefined, ok: boolean | number | null | undefined): string {
  const s = status || "";
  if (platform === "zcode" && s.includes("发现") && s.includes("可领")) return "claimable";
  if (typeof ok === "boolean" || ok === 0 || ok === 1) return ok ? "ok" : "fail";
  if (s.includes("失败") || s.includes("失效") || s.includes("异常")) return "fail";
  if (platform === "zcode") return "ok";
  return (s.includes("成功") || s.includes("已签") || s.includes("已领") || s.includes("完成")) ? "ok" : "fail";
}

export function membershipLine(q: Quota): string {
  if (!q.membership_expire) return "";
  return `会员到期：${fmtExpireShort(q.membership_expire)}${q.membership_next_billing ? ` · 下次续费：${fmtDateTime(q.membership_next_billing)}` : ""}`;
}