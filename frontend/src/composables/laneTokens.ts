/** 聚合路由泳道：请求点动画与竖干绘制（rAF 驱动，沿真实元素几何走折线）。
 *  逐行移植自旧版 static/entries.js 的 paintRail / tokenPath / paintTokens / advanceTokens。 */
import type { Flow } from "@/utils/entryFlow";

const TOKEN_OUT_MS = 1400;
const TOKEN_BACK_MS = 1100;

interface Pt { x: number; y: number }
interface Path { pts: Pt[]; cum: number[]; total: number; forkT: number }
interface Token {
  el: HTMLElement;
  phase: "out" | "back";
  t: number;
  outStart: number;
  backStart?: number;
  backFrom?: number;
  ok?: boolean;
  key: string | null;
  lane: HTMLElement;
}

const tokens = new Map<string, Token>();
let raf = 0;

function rectOf(el: Element): DOMRect {
  return el.getBoundingClientRect();
}

/** 窄屏（单列堆叠）时补一条从客户端中线贯通到最后一条分支中线的竖干。 */
export function paintRail(lane: HTMLElement): void {
  const rail = lane.querySelector<HTMLElement>(".rt-rail");
  if (!rail) return;
  const box = lane.querySelector<HTMLElement>(".rt-tokens");
  const src = lane.querySelector<HTMLElement>(".rt-node-src");
  const entry = lane.querySelector<HTMLElement>(".rt-node-entry");
  const fan = lane.querySelector<HTMLElement>(".rt-fan");
  if (!box || !src || !entry || !fan) { rail.hidden = true; return; }

  const base = rectOf(box);
  const sr0 = rectOf(src);
  const er0 = rectOf(entry);
  const stacked = er0.top - base.top >= sr0.bottom - base.top - 4;
  lane.classList.toggle("stacked", stacked);
  if (!stacked) { rail.hidden = true; return; }

  const fr = rectOf(fan);
  const rows = [...lane.querySelectorAll<HTMLElement>(".rt-branch")];
  const last = rows.length ? rectOf(rows[rows.length - 1]) : rectOf(entry);
  const x = Math.round(fr.left - base.left);
  const topIcon = rectOf(src.querySelector(".rt-node-icon") || src.querySelector("b") || src);
  const top = topIcon.top - base.top + topIcon.height / 2;
  const bottom = last.top - base.top + last.height / 2;
  rail.hidden = false;
  rail.style.left = `${x}px`;
  rail.style.top = `${top}px`;
  rail.style.height = `${Math.max(1, bottom - top)}px`;
}

function tokenEl(lane: HTMLElement, fid: string): HTMLElement {
  let box = lane.querySelector<HTMLElement>(".rt-tokens");
  if (!box) {
    box = document.createElement("div");
    box.className = "rt-tokens";
    lane.querySelector(".rt-lane-body")?.appendChild(box);
  }
  let el = box.querySelector<HTMLElement>(`[data-flow="${CSS.escape(fid)}"]`);
  if (el && el.dataset.phase === "done") { el.remove(); el = null; }
  if (!el) {
    el = document.createElement("i");
    el.className = "rt-token";
    el.dataset.flow = fid;
    box.appendChild(el);
  }
  return el;
}

function tokenPhase(f: Flow): FlowMemberLike | null {
  const members = f.members || [];
  return members.find((m) => m.state === "running")
    || members.find((m) => m.state === "ok")
    || members.find((m) => m.state === "failed")
    || null;
}
type FlowMemberLike = NonNullable<Flow["members"]>[number];

function tokenPath(lane: HTMLElement, memberKey: string | null): Path | null {
  const box = lane.querySelector<HTMLElement>(".rt-tokens");
  const base = rectOf(box || lane);
  const rel = (el: Element): { x: number; y: number; w: number; h: number; cy: number } => {
    const r = rectOf(el);
    return { x: r.left - base.left, y: r.top - base.top, w: r.width, h: r.height, cy: r.top - base.top + r.height / 2 };
  };
  const src = lane.querySelector<HTMLElement>(".rt-node-src");
  const entry = lane.querySelector<HTMLElement>(".rt-node-entry");
  const fan = lane.querySelector<HTMLElement>(".rt-fan");
  if (!src || !entry || !fan) return null;

  const sr = rel(src);
  const er = rel(entry);
  const fr = rel(fan);
  const stacked = er.y >= sr.y + sr.h - 4;
  const branch = memberKey
    ? [...lane.querySelectorAll<HTMLElement>(".rt-branch")].find((b) => b.dataset.key === memberKey) : null;
  const br = branch ? rel(branch.querySelector(".rt-branch-link") || branch) : null;

  const railX = Math.round(fr.x) + 0.5;
  const branchY = br ? br.cy : er.cy;
  const pts: Pt[] = [];
  const push = (x: number, y: number): void => {
    const last = pts[pts.length - 1];
    if (last && Math.abs(last.x - x) < 0.5 && Math.abs(last.y - y) < 0.5) return;
    pts.push({ x, y });
  };

  const srcIcon = rel(src.querySelector(".rt-node-icon") || src);
  const entryIcon = rel(entry.querySelector(".rt-node-icon") || entry);
  if (stacked) {
    push(railX, srcIcon.cy);
  } else {
    push(sr.x, sr.cy);
    push(railX, sr.cy);
  }
  if (branch && br) {
    push(railX, branchY);
    push(br.x + br.w - 6, branchY);
  } else if (stacked) {
    push(railX, entryIcon.cy);
  } else {
    push(er.x + er.w * 0.5, er.cy);
  }

  const cum = [0];
  for (let i = 1; i < pts.length; i += 1) {
    cum.push(cum[i - 1] + Math.max(1, Math.hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y)));
  }
  const total = cum[cum.length - 1];
  const forkLen = stacked
    ? Math.max(0, entryIcon.cy - srcIcon.cy)
    : Math.max(0, er.x + er.w * 0.5 - sr.x);
  return { pts, cum, total, forkT: total > 0 ? Math.min(0.95, forkLen / total) : 0 };
}

function tokenPoint(path: Path, t: number): Pt {
  const { pts, cum, total } = path;
  if (!pts.length) return { x: 0, y: 0 };
  let left = Math.min(1, Math.max(0, t)) * total;
  for (let i = 1; i < pts.length; i += 1) {
    const seg = cum[i] - cum[i - 1];
    if (left <= seg || i === pts.length - 1) {
      const k = seg > 0 ? Math.min(1, left / seg) : 1;
      return {
        x: pts[i - 1].x + (pts[i].x - pts[i - 1].x) * k,
        y: pts[i - 1].y + (pts[i].y - pts[i - 1].y) * k,
      };
    }
    left -= seg;
  }
  const last = pts[pts.length - 1];
  return { x: last.x, y: last.y };
}

function forkProgress(lane: HTMLElement, key: string | null): number {
  const path = tokenPath(lane, key);
  return path ? path.forkT : 0;
}

/** 为每条活动请求维护一颗点：去程沿折线走到成员分支，回程原路退回并淡出。 */
export function paintTokens(lane: HTMLElement, flows: Flow[]): void {
  const box = lane.querySelector(".rt-tokens");
  if (!box) return;
  const alive = new Set<string>();
  const now = performance.now();
  for (const f of flows) {
    alive.add(f.id);
    const hit = tokenPhase(f);
    const key = hit ? `${hit.platform}/${hit.model}` : null;
    let tok = tokens.get(f.id);
    if (!tok) {
      if (f.state !== "running") continue;
      tok = { el: tokenEl(lane, f.id), phase: "out", t: 0, outStart: now, key, lane };
      tokens.set(f.id, tok);
    }
    const prevKey = tok.key;
    tok.key = key;
    tok.lane = lane;

    if (f.state === "running") {
      if (tok.phase === "back") {
        tok.phase = "out";
        tok.outStart = now - tok.t * TOKEN_OUT_MS;
      } else if (prevKey && prevKey !== key) {
        tok.t = Math.min(tok.t, forkProgress(lane, key));
        tok.outStart = now - tok.t * TOKEN_OUT_MS;
      }
      tok.el.dataset.phase = "out";
      tok.el.dataset.state = "out";
    } else if (tok.phase !== "back") {
      tok.phase = "back";
      tok.backStart = now;
      tok.backFrom = tok.t;
      tok.ok = f.state === "done";
      tok.el.dataset.state = tok.ok ? "return-ok" : "return-err";
      tok.el.dataset.phase = "back";
    }
  }
  for (const [fid, tok] of [...tokens.entries()]) {
    if (!alive.has(fid) && tok.phase !== "back") {
      tok.phase = "back";
      tok.backStart = now;
      tok.backFrom = tok.t;
      tok.ok = true;
      tok.el.dataset.state = "return-ok";
      tok.el.dataset.phase = "back";
    }
  }
  startTick();
}

function advanceTokens(now: number): number {
  let live = 0;
  for (const [fid, tok] of tokens.entries()) {
    const lane = tok.lane;
    if (!lane || !lane.isConnected) { tok.el.remove(); tokens.delete(fid); continue; }
    if (tok.phase === "out") {
      tok.t = Math.min(1, Math.max(0, (now - tok.outStart) / TOKEN_OUT_MS));
    } else {
      const k = Math.min(1, Math.max(0, (now - (tok.backStart || now)) / TOKEN_BACK_MS));
      tok.t = (tok.backFrom || 0) * (1 - k);
      if (k >= 1) {
        const path = tokenPath(lane, tok.key);
        if (path) {
          const pos = tokenPoint(path, 0);
          tok.el.style.transform = `translate(${pos.x.toFixed(1)}px, ${pos.y.toFixed(1)}px)`;
        }
        tok.el.dataset.phase = "done";
        const el = tok.el;
        setTimeout(() => el.remove(), 220);
        tokens.delete(fid);
        continue;
      }
    }
    const path = tokenPath(lane, tok.key);
    if (!path) continue;
    const pos = tokenPoint(path, tok.t);
    tok.el.style.transform = `translate(${pos.x.toFixed(1)}px, ${pos.y.toFixed(1)}px)`;
    live += 1;
  }
  return live;
}

function startTick(): void {
  if (raf) return;
  const tick = (): void => {
    raf = 0;
    if (advanceTokens(performance.now())) raf = requestAnimationFrame(tick);
  };
  raf = requestAnimationFrame(tick);
}

/** 清掉已离开 DOM 的泳道上的残留点（组件卸载时调用）。 */
export function releaseLaneTokens(lane: HTMLElement | null): void {
  if (!lane) return;
  for (const [fid, tok] of [...tokens.entries()]) {
    if (tok.lane === lane) { tok.el.remove(); tokens.delete(fid); }
  }
}