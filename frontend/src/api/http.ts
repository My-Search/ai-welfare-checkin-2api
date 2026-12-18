/** 统一 HTTP 客户端：与旧版 api() 语义保持一致（失败抛错、未登录跳 /login），并补上类型与二进制下载。 */

export class ApiError extends Error {
  readonly status: number;
  readonly payload: unknown;

  constructor(message: string, status = 0, payload?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

export interface RequestOptions {
  method?: string;
  body?: unknown;
  /** 表单上传（不设置 Content-Type，交给浏览器生成 boundary） */
  form?: FormData;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

function errorMessage(data: unknown, status: number): string {
  if (data && typeof data === "object") {
    const d = data as Record<string, unknown>;
    if (typeof d.detail === "string" && d.detail) return d.detail;
    if (Array.isArray(d.detail) && d.detail.length) {
      return d.detail.map((x) => (x && typeof x === "object" && "msg" in x ? String((x as { msg: unknown }).msg) : String(x))).join("；");
    }
    if (typeof d.error === "string" && d.error) return d.error;
    if (d.error && typeof d.error === "object" && typeof (d.error as { message?: unknown }).message === "string") {
      return String((d.error as { message: string }).message);
    }
    if (typeof d.message === "string" && d.message) return d.message;
  }
  if (typeof data === "string" && data.trim()) {
    const text = data.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
    if (text) return text.length < 300 ? text : `${text.slice(0, 200)}…（HTTP ${status}）`;
  }
  return `请求失败(${status})`;
}

function gotoLogin(): void {
  if (location.pathname !== "/login") location.href = "/login";
}

async function send(url: string, opts: RequestOptions = {}): Promise<Response> {
  const headers: Record<string, string> = { ...(opts.headers || {}) };
  if (!opts.form && opts.body !== undefined) headers["Content-Type"] = "application/json";
  let resp: Response;
  try {
    resp = await fetch(url, {
      method: opts.method || (opts.body !== undefined || opts.form ? "POST" : "GET"),
      headers,
      body: opts.form ?? (opts.body !== undefined ? JSON.stringify(opts.body) : undefined),
      signal: opts.signal,
      credentials: "same-origin",
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError("网络错误，请检查服务是否在线");
  }
  // 登录 / 初始化接口的 401 表示「账号或口令不对」，要把后端提示原样带回页面；
  // 其余接口的 401 才是会话失效，统一跳登录页。
  const isAuthCall = url.startsWith("/api/auth/login") || url.startsWith("/api/auth/setup");
  if (resp.status === 401 && !isAuthCall) {
    gotoLogin();
    throw new ApiError("未登录", 401);
  }
  if (!isAuthCall && resp.redirected && new URL(resp.url, location.origin).pathname === "/login") {
    gotoLogin();
    throw new ApiError("未登录", 401);
  }
  return resp;
}

export async function request<T = unknown>(url: string, opts: RequestOptions = {}): Promise<T> {
  const resp = await send(url, opts);
  const contentType = resp.headers.get("content-type") || "";
  const data: unknown = contentType.includes("json")
    ? await resp.json().catch(() => ({}))
    : await resp.text().catch(() => "");
  if (!resp.ok) throw new ApiError(errorMessage(data, resp.status), resp.status, data);
  return data as T;
}

export const http = {
  get<T = unknown>(url: string, opts?: Pick<RequestOptions, "signal">): Promise<T> {
    return request<T>(url, { ...opts, method: "GET" });
  },
  post<T = unknown>(url: string, body?: unknown, opts?: RequestOptions): Promise<T> {
    return request<T>(url, { ...opts, method: "POST", body: body ?? {} });
  },
  patch<T = unknown>(url: string, body?: unknown): Promise<T> {
    return request<T>(url, { method: "PATCH", body: body ?? {} });
  },
  del<T = unknown>(url: string, body?: unknown): Promise<T> {
    return request<T>(url, body !== undefined ? { method: "DELETE", body } : { method: "DELETE" });
  },
  upload<T = unknown>(url: string, form: FormData): Promise<T> {
    return request<T>(url, { method: "POST", form });
  },
  /** 原始 Response（流式对话、SSE 等需要自己读 body 的场景） */
  raw(url: string, opts: RequestOptions = {}): Promise<Response> {
    return send(url, opts);
  },
};

/** 构建查询串，忽略 undefined / null / 空串。 */
export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === "") continue;
    sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

/** 触发浏览器下载（Blob）。 */
export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}