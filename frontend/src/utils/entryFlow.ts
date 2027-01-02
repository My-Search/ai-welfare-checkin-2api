/** 聚合路由：实时流向聚合（纯函数）与文案常量，与旧版 static/entries.js 口径一致。 */
export interface MemberStats {
  attempts?: number; success?: number; failure?: number; success_rate?: number | null;
  ttfb_ms?: number | null; speed_tps?: number | null; last_error?: string; last_at?: number | null;
  ttfb_samples?: number; speed_samples?: number; last_ttfb_ms?: number; last_speed_tps?: number;
  recent_samples?: number; recent_success?: number; recent_success_rate?: number | null;
  recent_ttfb_ms?: number | null; recent_speed_tps?: number | null;
  [k: string]: any;
}
export interface MemberTestResult { ok?: boolean; latency_ms?: number | null; account?: string; status?: string; error?: string }
export interface EntryMember {
  id: string; platform: string; model: string; weight: number; enabled: boolean; label: string;
  stats?: MemberStats;
  availability?: { state?: string; reason?: string; accounts?: number; ready_accounts?: number };
  test?: MemberTestResult | null;
  [k: string]: any;
}
export interface Entry {
  id: string; name: string; description: string; routing_mode: string; sticky?: boolean; enabled: boolean;
  reasoning_effort?: string; effort_mode?: string; member_mode?: string; member_rules?: string;
  last_synced_at?: number | null; last_sync_summary?: string; members: EntryMember[];
  [k: string]: any;
}
export interface SourceGroup {
  platform: string; label: string; source?: string; error?: string; fetched_at?: number | null;
  models: Array<{ id: string; name?: string; rate?: number | null }>;
  [k: string]: any;
}

export interface FlowMember {
  platform: string;
  model: string;
  state?: string;
  source?: string;
  account?: string;
  [k: string]: any;
}
export interface Flow {
  id: string;
  mode?: string;
  entry_id?: string;
  platform?: string;
  model?: string;
  member_model?: string;
  state: string;
  started?: number;
  ended?: number;
  members?: FlowMember[];
  sticky?: boolean;
  key_name?: string;
  error?: string;
  [k: string]: any;
}

export interface AggMember {
  platform: string;
  model: string;
  running: number;
  ok: number;
  failed: number;
  sticky: number;
  fallback: number;
  probe: number;
  overloaded: number;
  state: string;
  index: number;
  enabled?: boolean;
  circuitOpen?: boolean;
}

export interface Agg {
  running: number;
  done: number;
  failed: number;
  clients: string[];
  members: AggMember[];
  oldest: number;
  accounts: string[];
  state: "running" | "failed" | "done" | "idle";
  sticky: boolean;
}

export const EFFORT_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;
export const EFFORT_LABELS: Record<string, string> = {
  none: "none（关闭思考）", minimal: "minimal", low: "low", medium: "medium",
  high: "high", xhigh: "xhigh", max: "max",
};
export const ROUTING_MODES: Record<string, string> = { ordered: "顺序", sticky: "粘性", health: "健康值" };
export const ROUTING_NOTES: Record<string, string> = {
  ordered: "从第一个成员开始依次尝试，某个成员全部账号失败才换下一个；权重不影响顺序。",
  sticky: "同一会话优先固定命中同一成员（加权一致性哈希，权重越大越容易命中），失败仍会回退。",
  health: "按每个成员最近 30 次请求样本排序：成功率从高到低，其次首字节耗时越短越优先，最后输出 tps 越高越优先；未试过的成员按 100% / 0ms / 0 tok/s 优先采样，成功率未满 100% 且 5 分钟未再尝试的成员优先复检一次。",
};
export const MEMBER_MODES: Record<string, string> = {
  manual: "手动（拖拽添加与排序）",
  rule: "规则（按规则自动同步）",
};
export const MEMBER_MODE_NOTE =
  "手动：从下方模型库拖入、拖拽或按 ↑↓ 排序。" +
  "规则：成员由规则决定——命中的模型自动加入、不再命中的自动移除；" +
  "成员顺序按「账号管理」里拖拽保存的平台顺序排列。" +
  "规则方式下点「保存并同步」手动触发，新平台 / 新账号加入时也会自动同步。";
export const MEMBER_TEST_TIP = "并发测活：对全部成员（含已停用）发起最小请求，快速检查是否可用；会消耗少量上游额度";
export const MEMBER_ONE_TEST_TIP = "单独测活：只对这个成员（含已停用）发一条最小请求，不消耗其它成员的额度；会消耗少量上游额度";

export function aggregate(flows: Flow[], fallbackMembers: Array<{ platform: string; model: string; enabled?: boolean }>): Agg {
  const now = Date.now() / 1000;
  const running = flows.filter((f) => f.state === "running");
  const done = flows.filter((f) => f.state === "done");
  const failed = flows.filter((f) => f.state === "failed");

  const clients: string[] = [];
  for (const f of [...running, ...done, ...failed]) {
    const n = f.key_name || "客户端";
    if (!clients.includes(n)) clients.push(n);
  }

  interface Rec {
    platform: string; model: string; running: number; ok: number; failed: number;
    sticky: number; fallback: number; probe: number; overloaded: number;
  }
  const map = new Map<string, Rec>();
  const order: string[] = [];
  const seen = new Set<string>();
  const push = (platform: string, model: string): Rec => {
    const key = `${platform}/${model}`;
    if (!seen.has(key)) { seen.add(key); order.push(key); }
    let rec = map.get(key);
    if (!rec) {
      rec = { platform, model, running: 0, ok: 0, failed: 0, sticky: 0, fallback: 0, probe: 0, overloaded: 0 };
      map.set(key, rec);
    }
    return rec;
  };
  const latest = running[0] || flows[0] || null;
  const source: FlowMember[] = latest && latest.members && latest.members.length
    ? latest.members : (fallbackMembers as FlowMember[]);
  for (const m of source) push(m.platform, m.model);
  for (const f of flows) {
    (f.members || []).forEach((m) => {
      const rec = push(m.platform, m.model);
      if (m.state === "running") rec.running += 1;
      else if (m.state === "ok") rec.ok += 1;
      else if (m.state === "failed") rec.failed += 1;
      else if (m.state === "overloaded") rec.overloaded += 1;
      if (m.state === "running") {
        if (m.source && !m.source.endsWith("_fallback")) rec.sticky += 1;
        else if (m.source) rec.fallback += 1;
      }
    });
  }
  const members: AggMember[] = order.map((k, i) => {
    const m = map.get(k)!;
    let state = "";
    if (m.running) state = "running";
    else if (m.ok) state = "ok";
    else if (m.failed) state = "failed";
    return { ...m, state, index: i + 1 };
  });

  const oldest = running.length
    ? Math.max(0, now - Math.min(...running.map((f) => f.started || now))) : 0;
  const accounts: string[] = [];
  for (const f of running) {
    const acc = (f.members || []).find((m) => m.account)?.account;
    if (acc && !accounts.includes(acc)) accounts.push(acc);
  }
  return {
    running: running.length,
    done: done.length,
    failed: failed.length,
    clients,
    members,
    oldest,
    accounts,
    state: running.length ? "running" : (failed.length && !done.length ? "failed" : (done.length ? "done" : "idle")),
    sticky: Boolean((latest && latest.sticky) || (running[0] || {}).sticky),
  };
}

/** 吞吐：近 20 秒完成的请求折算成「每分钟」。 */
export function rateOf(doneAt: number[]): number {
  const now = Date.now() / 1000;
  const recent = doneAt.filter((t) => now - t <= 20).length;
  return Math.round(recent * 3);
}

/** 状态徽章文案：处理中带上并发数，空闲时区分「已选中」与普通空闲。 */
export function stateLabel(agg: Agg, selected: boolean): string {
  if (agg.state === "running") return agg.running > 1 ? `处理中 ×${agg.running}` : "处理中";
  if (agg.state === "done") return agg.done > 1 ? `完成 ×${agg.done}` : "完成";
  if (agg.state === "failed") return agg.failed > 1 ? `失败 ×${agg.failed}` : "失败";
  return selected ? "配置中" : "空闲";
}

export function effortNote(mode: string, level: string): string {
  if (mode === "off") return "请求里的 reasoning_effort 原样透传";
  if (!level) return "选一个目标强度后才会生效";
  if (level === "none") return "统一关闭思考，忽略请求传的强度";
  return mode === "force"
    ? `统一按 ${level} 处理，忽略请求传的强度`
    : `请求未指定强度时补 ${level}，显式指定的保留`;
}