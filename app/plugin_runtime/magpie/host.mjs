#!/usr/bin/env node
// Magpie / OpenCode 插件的最小宿主 + OpenAI 兼容网关。
//
// 它不是 OpenCode 的完整实现，而是一个**明确边界的适配器**：
//   - 支持 config / auth.methods / auth.loader / provider.models /
//     chat.headers / auth.usage / auth.checkin / auth.options；
//   - ``input.magpie``（option / options / account / load / usage）与官方宿主的
//     pluginEnvironment 同语义：开关取「用户设过的值，否则插件声明的默认值」；
//   - 不提供浏览器控制、本地进程、WebSocket、tool/event 钩子的宿主能力；
//   - 鉴权按 (provider, account) 各存一份（API Key 或 OAuth 回调结果），由管理页写入。
//
// 进程内 HTTP：
//   GET  /health
//   GET  /api/providers
//   GET  /api/providers/:id/models
//   POST /api/auth/:id                 {auth}
//   POST /api/auth/:id/method          {index,inputs}
//   GET  /api/oauth/:flow
//   POST /api/usage/:id
//   POST /api/checkin/:id
//   GET  /v1/models
//   POST /v1/chat/completions
//
// 只在 127.0.0.1 监听；除 /health 外都要求 Bearer <config.key>。

import http from "node:http"
import { AsyncLocalStorage } from "node:async_hooks"
import { createHash, randomUUID } from "node:crypto"
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { dirname, join, resolve, sep } from "node:path"
import { pathToFileURL } from "node:url"
import { hasSecretKey, readStore, writeStore } from "../secret-store.mjs"

const HOST_VERSION = "1.0.0"
const BODY_LIMIT = 16 * 1024 * 1024

function log(...parts) {
  const line = parts.map((p) => (typeof p === "string" ? p : JSON.stringify(p))).join(" ")
  process.stderr.write(`[magpie-host] ${line}\n`)
}

function lower(value) {
  return typeof value === "string" ? value.toLowerCase() : ""
}

function readJSON(path, fallback) {
  try {
    return JSON.parse(readFileSync(path, "utf8"))
  } catch {
    return fallback
  }
}

function writeJSON(path, payload) {
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, JSON.stringify(payload, null, 1), "utf8")
}

const configPath = process.argv[2]
if (!configPath) {
  console.error("usage: node host.mjs <gateway.json>")
  process.exit(2)
}
const config = readJSON(configPath, null)
if (!config) {
  console.error("gateway.json 无法读取")
  process.exit(2)
}

// 凭据缓存的落盘形态由 secret-store.mjs 决定（与 Python 侧同一格式）：
// 有密钥时一律写密文；文件是历史明文时照常读，下次写入自动转密文。
let authStore = readStore(config.authPath, {})
if (!authStore || typeof authStore !== "object" || Array.isArray(authStore)) authStore = {}
if (!hasSecretKey()) log("未注入凭据密钥：provider 鉴权将以明文保存（仅测试环境应如此）")

// provider 级开关（free_first 等）。与鉴权分开存：它们是「怎么用这个 provider」，
// 不是凭证；网关重启后仍要保留，落 gateway.json 的 providerOptions。
let providerOptions = (config.providerOptions && typeof config.providerOptions === "object"
  && !Array.isArray(config.providerOptions)) ? { ...config.providerOptions } : {}

function saveProviderOptions() {
  // 写独立文件（config.providerOptionsPath）：gateway.json 在每次启动时被
  // Python 侧整份重写，往那里写会被下一次 start 抹掉。
  const target = config.providerOptionsPath
  if (!target) return
  try {
    writeJSON(target, providerOptions)
  } catch (e) {
    log("保存 provider 开关失败", e?.message ?? String(e))
  }
}

// 鉴权按 (provider, account) 分层：同一 provider 的多账号各有自己的
// API Key / OAuth 结果。旧版把鉴权平铺在 provider 上，迁移为 account=default。
function isAuthObject(value) {
  return Boolean(value && typeof value === "object" && !Array.isArray(value)
    && (value.type || value.key || value.access || value.refresh))
}

let authMigrated = false
for (const [provider, value] of Object.entries(authStore)) {
  if (isAuthObject(value)) {
    authStore[provider] = { default: value }
    authMigrated = true
  } else if (!value || typeof value !== "object" || Array.isArray(value)) {
    authStore[provider] = {}
    authMigrated = true
  }
}

function saveAuth() {
  try {
    writeStore(config.authPath, authStore)
  } catch (e) {
    log("保存 provider 鉴权失败", e?.message ?? String(e))
  }
}
if (authMigrated) saveAuth()

const authContext = new AsyncLocalStorage()

function authFor(provider, account = "default") {
  const bucket = authStore[provider]
  if (!bucket || typeof bucket !== "object") return null
  return bucket[account || "default"] ?? null
}

function storeAuth(provider, account = "default", auth) {
  const key = account || "default"
  if (!authStore[provider] || typeof authStore[provider] !== "object"
      || Array.isArray(authStore[provider])) {
    authStore[provider] = {}
  }
  authStore[provider][key] = auth
  saveAuth()
}

function currentScope() {
  return authContext.getStore() ?? { provider: "", account: "default" }
}

function withAuthScope(provider, account, fn) {
  return authContext.run({ provider, account: account || "default" }, fn)
}

// ---------------------------------------------------------------------------
// 鉴权续期（auth.refresh / auth.refreshLead）
// ---------------------------------------------------------------------------
// 社区插件里 21/40 声明了 auth.refresh，配套 refreshLead 表示「到期前多久
// 由宿主代续」。magpie 官方的约定（见 plugins/README 与 Agent2API 的
// script/host/accounts.mjs）：
//   - 只在 auth.type === "oauth" 且带 expires 时考虑；
//   - expires 是毫秒时间戳；0 或缺失表示「不知道到期时间」，不主动续；
//   - refresh(auth, providerId) 返回**变更字段**（access/refresh/expires…），
//     宿主把返回值合并回原 auth 再落盘；返回 undefined 表示无需续期；
//   - 续期失败**不能**吞掉：凭证可能已失效，要让上层按鉴权失败处理。
const DEFAULT_REFRESH_LEAD_MS = 5 * 60 * 1000
const _refreshing = new Map()

function refreshLeadOf(provider) {
  const lead = provider?.hooks?.auth?.refreshLead
  if (typeof lead !== "number" || !Number.isFinite(lead) || lead < 0) {
    return DEFAULT_REFRESH_LEAD_MS
  }
  return Math.min(lead, 86_400_000)
}

function expiryOf(auth) {
  const value = Number(auth?.expires)
  if (!Number.isFinite(value) || value <= 0) return 0
  // 插件偶尔给秒级时间戳；小于 1e12 视为秒，统一成毫秒比较。
  return value < 1e12 ? value * 1000 : value
}

function needsRefresh(auth, provider) {
  if (!auth || auth.type !== "oauth") return false
  if (typeof provider?.hooks?.auth?.refresh !== "function") return false
  const expires = expiryOf(auth)
  if (!expires) return false
  return expires - Date.now() <= refreshLeadOf(provider)
}

async function ensureFreshAuth(provider, account = "default") {
  const key = `${provider.id}\0${account || "default"}`
  if (_refreshing.has(key)) {
    await _refreshing.get(key)
    return authFor(provider.id, account)
  }
  const auth = authFor(provider.id, account)
  if (!needsRefresh(auth, provider)) return auth
  const work = (async () => {
    try {
      const patch = await withAuthScope(provider.id, account,
        () => provider.hooks.auth.refresh({ ...auth }, provider.config))
      if (patch && typeof patch === "object" && !Array.isArray(patch)) {
        const next = { ...auth, ...patch, type: "oauth" }
        storeAuth(provider.id, account, next)
        log(`provider ${provider.id} 鉴权已续期`)
      }
    } catch (e) {
      // 续期失败不落盘、不吞错：调用方（models/chat/usage/checkin）会拿到
      // 原凭证继续尝试；若上游因此 401，平台层会按 session_dead 处理。
      log(`provider ${provider.id} 鉴权续期失败`, e?.message ?? String(e))
    }
  })()
  _refreshing.set(key, work)
  try { await work } finally { _refreshing.delete(key) }
  return authFor(provider.id, account)
}

const state = {
  providers: new Map(),
  flows: new Map(),
  errors: [],
  startedAt: Date.now(),
}

/** 收尾一次 OAuth flow：成功落鉴权，失败留原因。 */
function finishFlow(record, result) {
  if (result?.type === "success") {
    const auth = { ...result, type: "oauth" }
    storeAuth(record.provider, record.account, auth)
    record.status = "success"
    record.auth = publicAuth(auth)
    record.error = ""
  } else {
    record.status = "failed"
    record.error = String(result?.error ?? result?.message ?? "OAuth 未完成")
  }
}

function configHashOf(plugins) {
  const payload = JSON.stringify({
    port: config.port,
    key: config.key,
    plugins: (plugins || []).map((p) => ({ id: p.id, directory: p.directory, entry: p.entry })),
  })
  return createHash("sha256").update(payload).digest("hex")
}

// ---------------------------------------------------------------------------
// 插件加载
// ---------------------------------------------------------------------------
function pluginFunctions(mod) {
  const out = []
  const def = mod?.default
  if (typeof def === "function") out.push(def)
  if (def && typeof def === "object" && ("server" in def || "id" in def || "tui" in def)) {
    if (typeof def.server === "function") out.push(def.server)
    return out
  }
  for (const [key, value] of Object.entries(mod || {})) {
    if (key === "default" || key === "then") continue
    if (typeof value === "function") out.push(value)
  }
  return out
}

function clientStub(packageId) {
  return {
    app: {
      log: ({ body } = {}) => {
        const message = body?.message ?? body?.body ?? ""
        log(`[plugin:${packageId}]`, String(message).slice(0, 500))
      },
    },
    auth: {
      get: async ({ path } = {}) => {
        const scope = currentScope()
        const id = path?.id ?? scope.provider ?? ""
        return authFor(id, scope.account)
      },
      set: async ({ path, body } = {}) => {
        const scope = currentScope()
        const id = path?.id ?? scope.provider
        if (!id) return false
        storeAuth(id, scope.account, body)
        return true
      },
      remove: async ({ path } = {}) => {
        const scope = currentScope()
        const id = path?.id ?? scope.provider
        if (!id) return false
        if (authStore[id] && typeof authStore[id] === "object") {
          delete authStore[id][scope.account]
          saveAuth()
        }
        return true
      },
    },
  }
}

// ---------------------------------------------------------------------------
// provider 级开关（auth.options）与插件环境（input.magpie）
// ---------------------------------------------------------------------------
const OPTION_KEY = /^[a-z0-9_-]{1,40}$/
// 插件上报的模型负载只在这段时间内有效，过期不再附在模型清单上。
const LOAD_TTL_MS = 5 * 60 * 1000

function textOf(value, size) {
  return typeof value === "string" ? value.trim().slice(0, size) : ""
}

/** 多语言文案表：语言码 ≤16 字符、值为字符串，最多 16 条。 */
function wordsOf(value, size) {
  return Object.fromEntries(Object.entries(value ?? {})
    .filter(([key, text]) => key.length <= 16 && typeof text === "string")
    .slice(0, 16)
    .map(([key, text]) => [key, textOf(text, size)]))
}

/** 插件声明的 provider 级开关 → 规范化定义；不合法的项丢弃。 */
function optionDefinitions(hooks) {
  const found = new Set()
  return (Array.isArray(hooks?.auth?.options) ? hooks.auth.options : [])
    .filter((option) => {
      if (!option || !OPTION_KEY.test(option.key ?? "") || !textOf(option.label, 60)
          || found.has(option.key)) {
        return false
      }
      found.add(option.key)
      return true
    })
    .slice(0, 16)
    .map((option) => ({
      key: option.key,
      label: textOf(option.label, 60),
      description: textOf(option.description, 300),
      // 默认开必须是插件明确写出来的：没写 default 的开关默认是关。
      default: option.default === true,
      labels: wordsOf(option.labels, 60),
      descriptions: wordsOf(option.descriptions, 300),
    }))
}

/** 一个 provider 全部开关的**生效值**：用户设过的用用户的，否则用声明的默认值。 */
function effectiveOptions(provider) {
  const values = providerOptions[provider.id] ?? {}
  return Object.fromEntries(provider.authOptions.map((option) => [option.key,
    typeof values[option.key] === "boolean" ? values[option.key] : option.default]))
}

/** 给前端 / Python 侧看的开关定义，附带当前生效值（on）。 */
function optionViews(provider) {
  const effective = effectiveOptions(provider)
  return provider.authOptions.map((option) => ({ ...option, on: effective[option.key] }))
}

/** 插件在 ``input.magpie`` 里拿到的环境：都惰性读当前状态，改完开关即生效。 */
function magpieEnv() {
  const providerOf = (id) => state.providers.get(String(id ?? ""))
  const options = (id) => {
    const provider = providerOf(id)
    return provider ? effectiveOptions(provider) : {}
  }
  return {
    option: (id, key) => options(id)[key] === true,
    options,
    // 当前上下文正在处理的账号；不在这个 provider 的上下文里时，用 provider
    // 自己的 id 当账号名（与官方宿主同口径）。
    account: (id) => {
      const provider = providerOf(id)
      const scope = currentScope()
      return provider && scope.provider === provider.id
        ? scope.account : provider?.id || String(id ?? "")
    },
    // 插件上报各模型的负载（0–10000，null = 未知），宿主附在模型清单上。
    load: (id, loads) => {
      const provider = providerOf(id)
      if (!provider || !loads || typeof loads !== "object" || Array.isArray(loads)) {
        throw new TypeError("Invalid provider load report")
      }
      const at = Date.now()
      for (const [key, value] of Object.entries(loads).slice(0, 1000)) {
        if (key.length > 200 || (value !== null && !Number.isFinite(value))) continue
        provider.loads.set(key, {
          value: value === null ? null : Math.max(0, Math.min(value, 10000)), at })
      }
      return provider.loads.size
    },
    // 插件上报一次调用的用量；本宿主只记日志（用量统计走各自的平台层）。
    usage: (id, value) => {
      const provider = providerOf(id)
      if (!provider || !value || typeof value !== "object"
          || !OPTION_KEY.test(value.kind ?? "") || !textOf(value.model, 200)) {
        throw new TypeError("Invalid provider usage report")
      }
      const count = (n) => (Number.isFinite(n)
        ? Math.max(0, Math.min(1e12, Math.floor(n))) : 0)
      const scope = currentScope()
      const account = value.account || (scope.provider === provider.id ? scope.account : "")
      log("usage", JSON.stringify({
        provider: provider.id, account, kind: value.kind, model: textOf(value.model, 200),
        input: count(value.input), output: count(value.output),
        cacheRead: count(value.cacheRead), cacheWrite: count(value.cacheWrite),
        status: Math.min(999, count(value.status)), ms: count(value.ms),
        error: textOf(value.error, 500),
      }))
      return true
    },
    maxConcurrency: 0,
  }
}

function inputFor(plugin) {
  const directory = plugin.directory
  return {
    client: clientStub(plugin.id),
    directory,
    worktree: directory,
    project: {
      id: "ai-welfare-checkin",
      worktree: directory,
      vcs: undefined,
      time: { created: Date.now() },
    },
    experimental_workspace: { register() {} },
    serverUrl: new URL(`http://127.0.0.1:${config.port}`),
    // 高危宿主能力刻意不给：调用即显式失败，避免“看起来支持”。
    $: () => {
      throw new Error("Magpie 宿主未提供本地 shell 能力")
    },
    magpie: magpieEnv(),
  }
}

function capabilitiesOf(hooks, providerConfig) {
  const out = []
  if (hooks?.auth && (Array.isArray(hooks.auth.methods) || typeof hooks.auth.loader === "function")) {
    out.push("auth")
  }
  if (providerConfig?.models && Object.keys(providerConfig.models).length) out.push("models")
  if (typeof hooks?.provider?.models === "function") out.push("models")
  if (typeof hooks?.auth?.loader === "function") out.push("chat")
  if (typeof hooks?.["chat.headers"] === "function") out.push("chat")
  if (typeof hooks?.auth?.usage === "function") out.push("usage")
  if (typeof hooks?.auth?.checkin === "function") out.push("checkin")
  if (hooks?.tool && typeof hooks.tool === "object") out.push("tools")
  if (typeof hooks?.event === "function") out.push("events")
  return [...new Set(out)]
}

function authMethodsOf(hooks) {
  const methods = hooks?.auth?.methods
  if (!Array.isArray(methods)) return []
  return methods.map((m, index) => ({
    index,
    type: lower(m?.type) || "oauth",
    label: String(m?.label ?? m?.type ?? `method ${index}`),
    prompts: Array.isArray(m?.prompts) ? m.prompts : [],
    // keyless：不需要 API Key 的方式（如 zen-free 的 public 凭证），
    // 前端据此隐藏 Key 输入框。
    keyless: m?.keyless === true,
  }))
}

/** 插件声明的 provider 图标（auth.icon，可为 URL / data URI / 文件名）。 */
function iconOf(hooks, providerConfig) {
  const raw = hooks?.auth?.icon ?? providerConfig?.icon ?? ""
  return typeof raw === "string" ? raw.trim() : ""
}

async function loadProviders() {
  state.providers.clear()
  state.errors = []
  for (const plugin of config.plugins || []) {
    if (!plugin.directory || !plugin.entry) continue
    const root = resolve(plugin.directory)
    const entryPath = resolve(root, plugin.entry)
    // manifest 的 main/exports 不能把宿主带到插件目录之外
    if (!entryPath.startsWith(root + sep)) {
      state.errors.push(`${plugin.id}: 入口越界 ${plugin.entry}`)
      continue
    }
    if (!existsSync(entryPath)) {
      state.errors.push(`${plugin.id}: 入口不存在 ${plugin.entry}`)
      continue
    }
    let mod
    try {
      const url = pathToFileURL(entryPath).href + `?v=${Date.now()}`
      mod = await import(url)
    } catch (e) {
      state.errors.push(`${plugin.id}: 加载失败 ${e?.message ?? String(e)}`)
      log("插件加载失败", plugin.id, e?.stack ?? e)
      continue
    }
    const functions = pluginFunctions(mod)
    if (!functions.length) {
      state.errors.push(`${plugin.id}: 没有导出可识别的插件函数`)
      continue
    }
    for (const fn of functions) {
      let hooks
      try {
        hooks = await fn(inputFor(plugin), {})
      } catch (e) {
        state.errors.push(`${plugin.id}: 初始化失败 ${e?.message ?? String(e)}`)
        continue
      }
      if (!hooks || typeof hooks !== "object") continue
      const id = String(hooks?.auth?.provider ?? hooks?.provider?.id ?? "").trim()
      if (!id) continue
      if (state.providers.has(id)) {
        state.errors.push(`provider ${id} 被多个插件重复声明（${plugin.id}）`)
        continue
      }
      let cfg = { provider: {} }
      if (typeof hooks.config === "function") {
        try {
          await hooks.config(cfg)
        } catch (e) {
          state.errors.push(`${plugin.id}: config 钩子失败 ${e?.message ?? String(e)}`)
        }
      }
      const providerConfig = cfg?.provider?.[id] ?? { models: {} }
      const provider = {
        id,
        name: String(providerConfig?.name ?? id),
        packageId: plugin.id,
        packageName: plugin.name,
        directory: plugin.directory,
        hooks,
        config: providerConfig,
        capabilities: capabilitiesOf(hooks, providerConfig),
        authMethods: authMethodsOf(hooks),
        authOptions: optionDefinitions(hooks),
        icon: iconOf(hooks, providerConfig),
        modelsCache: { at: 0, key: "", rows: [] },
        loads: new Map(),
      }
      state.providers.set(id, provider)
    }
  }
  log(`loaded ${state.providers.size} provider(s)`,
      state.errors.length ? `errors=${state.errors.length}` : "")
}

// ---------------------------------------------------------------------------
// provider / auth 视图
// ---------------------------------------------------------------------------
/** 插件模型条目 → 统一形状 ``{id, name, rate?, load?}``。
    插件 config / provider.models 钩子返回的对象值形如 ``{name, rate}``，
    只取 id 会把显示名与消耗倍率整个丢掉；这里提取 name 与数值 rate，
    缺失的字段不写（与原生平台口径一致：无倍率不显示）。
    ``load`` 是插件近期（5 分钟内）上报的模型负载，过期或没报过就不写。 */
function modelMeta(id, meta, loads) {
  const entry = { id: String(id) }
  if (meta && typeof meta === "object") {
    if (typeof meta.name === "string" && meta.name.trim()) {
      entry.name = meta.name.trim()
    }
    const rate = meta.rate
    if (typeof rate === "number" && Number.isFinite(rate) && rate >= 0) {
      entry.rate = rate
    }
  }
  const load = loads?.get(entry.id)
  if (load && Date.now() - load.at < LOAD_TTL_MS) entry.load = load.value
  return entry
}

function staticModels(provider) {
  const models = provider.config?.models
  if (!models || typeof models !== "object") return []
  return Object.entries(models)
    .filter(([id]) => id && !id.startsWith("Symbol("))
    .map(([id, meta]) => modelMeta(id, meta, provider.loads))
}

async function providerModels(provider, force = false, account = "default") {
  // 模型清单可能按账号的套餐/权限变化，先按需续期再取 auth。
  const auth = await ensureFreshAuth(provider, account)
  const cacheKey = JSON.stringify({ account, auth })
  if (!force && provider.modelsCache.at && provider.modelsCache.key === cacheKey
      && Date.now() - provider.modelsCache.at < 60_000) {
    return provider.modelsCache.rows
  }
  let rows = staticModels(provider)
  if (typeof provider.hooks?.provider?.models === "function") {
    try {
      const out = await withAuthScope(provider.id, account,
        () => provider.hooks.provider.models(provider.config, { auth }))
      if (out && typeof out === "object") {
        const dynamic = Object.entries(out)
          .filter(([id]) => id && !id.startsWith("Symbol("))
          .map(([id, meta]) => modelMeta(id, meta, provider.loads))
        if (dynamic.length) rows = dynamic
      }
    } catch (e) {
      log(`provider ${provider.id} 动态模型失败`, e?.message ?? String(e))
    }
  }
  // 按 id 去重（静态表与动态表可能重叠，保留先出现的那份元数据）
  const seen = new Set()
  rows = rows.filter((r) => (seen.has(r.id) ? false : (seen.add(r.id), true)))
  provider.modelsCache = { at: Date.now(), key: cacheKey, rows }
  return rows
}

function publicAuth(auth) {
  if (!auth || typeof auth !== "object") return null
  return {
    type: auth.type ?? "",
    accountId: auth.accountId ?? "",
    uid: auth.uid ?? "",
    metadata: auth.metadata ?? null,
    expires: auth.expires ?? null,
    hasKey: Boolean(auth.key || auth.access),
  }
}

function providerView(provider, account = "default") {
  const auth = authFor(provider.id, account)
  return {
    id: provider.id,
    name: provider.name,
    icon: provider.icon ?? "",
    package: { id: provider.packageId, name: provider.packageName },
    capabilities: provider.capabilities,
    auth: {
      configured: Boolean(auth),
      current: publicAuth(auth),
      methods: provider.authMethods,
      // 插件声明的开关（free_first 等）+ 当前生效值；前端按它渲染 provider 设置。
      options: optionViews(provider),
    },
    models: staticModels(provider),
    options: provider.config?.options ?? null,
    npm: provider.config?.npm ?? "",
    api: provider.config?.api ?? "",
  }
}

// ---------------------------------------------------------------------------
// Anthropic ⇄ OpenAI
// ---------------------------------------------------------------------------
function textOfContent(content) {
  if (typeof content === "string") return content
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part
        if (part?.type === "text") return part.text ?? ""
        return ""
      })
      .join("")
  }
  return ""
}

function anthropicContent(content) {
  if (typeof content === "string") return content || ""
  if (!Array.isArray(content)) return ""
  const out = []
  for (const part of content) {
    if (typeof part === "string") {
      out.push({ type: "text", text: part })
    } else if (part?.type === "text") {
      out.push({ type: "text", text: String(part.text ?? "") })
    } else if (part?.type === "image_url" && part.image_url?.url) {
      const url = String(part.image_url.url)
      const m = /^data:([^;]+);base64,(.+)$/.exec(url)
      if (m) out.push({ type: "image", source: { type: "base64", media_type: m[1], data: m[2] } })
      else out.push({ type: "image", source: { type: "url", url } })
    }
  }
  return out
}

function toAnthropic(body, model) {
  const messages = []
  let system = ""
  for (const msg of body.messages || []) {
    if (!msg || typeof msg !== "object") continue
    if (msg.role === "system") {
      system += (system ? "\n\n" : "") + textOfContent(msg.content)
      continue
    }
    if (msg.role === "tool") {
      messages.push({
        role: "user",
        content: [{
          type: "tool_result",
          tool_use_id: msg.tool_call_id ?? "",
          content: typeof msg.content === "string" ? msg.content : textOfContent(msg.content),
        }],
      })
      continue
    }
    if (msg.role === "assistant" && Array.isArray(msg.tool_calls) && msg.tool_calls.length) {
      const blocks = []
      const text = textOfContent(msg.content)
      if (text) blocks.push({ type: "text", text })
      for (const call of msg.tool_calls) {
        let input = {}
        try { input = JSON.parse(call?.function?.arguments || "{}") } catch {}
        blocks.push({ type: "tool_use", id: call?.id ?? randomUUID(), name: call?.function?.name ?? "", input })
      }
      messages.push({ role: "assistant", content: blocks })
      continue
    }
    const content = anthropicContent(msg.content)
    if (!content) continue
    messages.push({ role: msg.role === "assistant" ? "assistant" : "user", content })
  }
  const payload = {
    model,
    messages,
    max_tokens: Number(body.max_tokens ?? body.max_completion_tokens ?? 4096) || 4096,
    stream: Boolean(body.stream),
  }
  if (system) payload.system = system
  if (typeof body.temperature === "number") payload.temperature = body.temperature
  if (typeof body.top_p === "number") payload.top_p = body.top_p
  if (typeof body.stop === "string") payload.stop_sequences = [body.stop]
  else if (Array.isArray(body.stop)) payload.stop_sequences = body.stop.slice(0, 4)
  if (Array.isArray(body.tools) && body.tools.length) {
    payload.tools = body.tools
      .filter((t) => t?.function?.name)
      .map((t) => ({
        name: t.function.name,
        description: t.function.description ?? "",
        input_schema: t.function.parameters ?? { type: "object", properties: {} },
      }))
    if (body.tool_choice === "auto") payload.tool_choice = { type: "auto" }
    else if (body.tool_choice === "none") payload.tool_choice = { type: "none" }
    else if (body.tool_choice?.function?.name) {
      payload.tool_choice = { type: "tool", name: body.tool_choice.function.name }
    }
  }
  return payload
}

function finishReason(reason) {
  switch (reason) {
    case "end_turn":
    case "stop_sequence":
      return "stop"
    case "tool_use":
      return "tool_calls"
    case "max_tokens":
      return "length"
    default:
      return reason ? "stop" : null
  }
}

function openAIFromAnthropic(data, model) {
  const blocks = Array.isArray(data?.content) ? data.content : []
  const text = blocks.filter((b) => b?.type === "text").map((b) => b.text ?? "").join("")
  const toolCalls = blocks.filter((b) => b?.type === "tool_use").map((b, index) => ({
    index,
    id: b.id ?? randomUUID(),
    type: "function",
    function: { name: b.name ?? "", arguments: JSON.stringify(b.input ?? {}) },
  }))
  const message = { role: "assistant", content: text || null }
  if (toolCalls.length) message.tool_calls = toolCalls
  return {
    id: `chatcmpl-${randomUUID().replace(/-/g, "").slice(0, 24)}`,
    object: "chat.completion",
    created: Math.floor(Date.now() / 1000),
    model,
    choices: [{ index: 0, message, finish_reason: finishReason(data?.stop_reason) ?? "stop" }],
    usage: {
      prompt_tokens: Number(data?.usage?.input_tokens ?? 0),
      completion_tokens: Number(data?.usage?.output_tokens ?? 0),
      total_tokens: Number(data?.usage?.input_tokens ?? 0) + Number(data?.usage?.output_tokens ?? 0),
    },
  }
}

function chunkBase(id, model) {
  return {
    id,
    object: "chat.completion.chunk",
    created: Math.floor(Date.now() / 1000),
    model,
  }
}

async function streamAnthropicToOpenAI(response, res, model) {
  const id = `chatcmpl-${randomUUID().replace(/-/g, "").slice(0, 24)}`
  const decoder = new TextDecoder()
  let buffer = ""
  let finished = false
  let toolIndex = -1
  const toolBlocks = new Map()

  const send = (delta, finish = null) => {
    const chunk = {
      ...chunkBase(id, model),
      choices: [{ index: 0, delta, finish_reason: finish }],
    }
    res.write(`data: ${JSON.stringify(chunk)}\n\n`)
  }

  send({ role: "assistant", content: "" })

  for await (const raw of response.body) {
    buffer += decoder.decode(raw, { stream: true })
    while (true) {
      const split = buffer.indexOf("\n\n")
      if (split < 0) break
      const block = buffer.slice(0, split)
      buffer = buffer.slice(split + 2)
      let event = ""
      let dataText = ""
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim()
        else if (line.startsWith("data:")) dataText += line.slice(5).trim()
      }
      if (!dataText || dataText === "[DONE]") continue
      let data
      try { data = JSON.parse(dataText) } catch { continue }
      const type = event || data.type || ""
      if (type === "content_block_start") {
        const block = data.content_block ?? {}
        if (block.type === "tool_use") {
          toolIndex += 1
          toolBlocks.set(data.index, toolIndex)
          send({
            tool_calls: [{
              index: toolIndex,
              id: block.id ?? randomUUID(),
              type: "function",
              function: { name: block.name ?? "", arguments: "" },
            }],
          })
        }
      } else if (type === "content_block_delta") {
        const delta = data.delta ?? {}
        if (delta.type === "text_delta" && delta.text) {
          send({ content: delta.text })
        } else if (delta.type === "input_json_delta" && delta.partial_json) {
          const idx = toolBlocks.get(data.index)
          if (idx !== undefined) {
            send({ tool_calls: [{ index: idx, function: { arguments: delta.partial_json } }] })
          }
        }
      } else if (type === "message_delta") {
        const reason = data.delta?.stop_reason ?? data.stop_reason
        if (reason) {
          send({}, finishReason(reason) ?? "stop")
          finished = true
        }
      } else if (type === "message_stop" && !finished) {
        send({}, "stop")
        finished = true
      } else if (type === "error") {
        const message = data?.error?.message ?? "上游返回错误"
        res.write(`data: ${JSON.stringify({ error: { message, type: "upstream_error" } })}\n\n`)
        finished = true
      }
    }
  }
  if (!finished) send({}, "stop")
  res.write("data: [DONE]\n\n")
  res.end()
}

// ---------------------------------------------------------------------------
// 上游调用
// ---------------------------------------------------------------------------
function detectProtocol(provider, baseURL) {
  const npm = lower(provider.config?.npm)
  const api = lower(provider.config?.api)
  if (npm.includes("anthropic") || api.includes("anthropic") || lower(baseURL).includes("anthropic")) {
    return "anthropic"
  }
  return "openai"
}

async function loadUpstream(provider, account = "default") {
  // 续期要发生在 loader 之前：loader 通常把 auth 闭包进 fetch，拿到旧
  // access 后再续期，请求仍会带着过期 token 出去。
  const auth = await ensureFreshAuth(provider, account)
  let loaded = {}
  if (typeof provider.hooks?.auth?.loader === "function") {
    // getAuth 每次都读最新槽位：插件内部 client.auth.set 续期后，
    // 同一条流里的后续调用能看到新凭证。
    loaded = await provider.hooks.auth.loader(
      () => authFor(provider.id, account), provider.config) ?? {}
  }
  return {
    auth,
    loaded,
    baseURL: String(loaded.baseURL ?? loaded.baseUrl ?? provider.config?.api ?? "").replace(/\/+$/, ""),
    apiKey: String(loaded.apiKey ?? auth?.key ?? auth?.access ?? ""),
    fetch: typeof loaded.fetch === "function" ? loaded.fetch : globalThis.fetch,
  }
}

function resolveProvider(model) {
  const raw = String(model ?? "")
  if (raw.includes("/")) {
    const [prefix, ...rest] = raw.split("/")
    if (state.providers.has(prefix)) {
      return { provider: state.providers.get(prefix), model: rest.join("/") }
    }
  }
  for (const provider of state.providers.values()) {
    if (staticModels(provider).some((m) => m.id === raw)) return { provider, model: raw }
  }
  if (state.providers.size === 1) {
    return { provider: state.providers.values().next().value, model: raw }
  }
  return { provider: null, model: raw }
}

async function chatHeaders(provider, model, req) {
  const output = { headers: {} }
  const hook = provider.hooks?.["chat.headers"]
  if (typeof hook === "function") {
    try {
      await hook({
        model: { providerID: provider.id, id: model },
        provider: { info: { id: provider.id } },
        sessionID: req.headers["x-session-id"] ?? "",
      }, output)
    } catch (e) {
      log(`chat.headers 钩子失败 ${provider.id}`, e?.message ?? String(e))
    }
  }
  return output.headers ?? {}
}

async function proxyChat(provider, model, body, req, res, account = "default") {
  let upstream
  try {
    upstream = await loadUpstream(provider, account)
  } catch (e) {
    return json(res, 401, {
      error: { message: `provider ${provider.id} 未鉴权或鉴权失效：${e?.message ?? String(e)}`,
               type: "authentication_error" },
    })
  }
  if (!upstream.baseURL) {
    return json(res, 400, { error: { message: `${provider.id} 没有可用的上游 baseURL`, type: "invalid_request" } })
  }
  const protocol = detectProtocol(provider, upstream.baseURL)
  const extraHeaders = await chatHeaders(provider, model, req)
  const headers = { "content-type": "application/json", ...extraHeaders }
  if (typeof upstream.loaded.fetch !== "function" && upstream.apiKey) {
    headers.authorization = `Bearer ${upstream.apiKey}`
    if (protocol === "anthropic") headers["x-api-key"] = upstream.apiKey
  }
  const wantStream = Boolean(body.stream)

  if (protocol === "openai") {
    const payload = { ...body, model, stream: wantStream }
    const url = `${upstream.baseURL}/chat/completions`
    let response
    try {
      response = await upstream.fetch(url, {
        method: "POST", headers, body: JSON.stringify(payload),
        signal: AbortSignal.timeout(180_000),
      })
    } catch (e) {
      return json(res, 502, {
        error: { message: `provider ${provider.id} 上游不可达：${e?.message ?? String(e)}`,
                 type: "upstream_error" },
      })
    }
    if (!response.ok) return upstreamError(res, response)
    if (!wantStream) {
      const data = await response.json().catch(() => null)
      return json(res, 200, data ?? { error: { message: "上游不是 JSON" } })
    }
    res.writeHead(200, sseHeaders())
    for await (const chunk of response.body) res.write(Buffer.from(chunk))
    res.end()
    return
  }

  const payload = toAnthropic(body, model)
  const url = upstream.baseURL.endsWith("/messages")
    ? upstream.baseURL : `${upstream.baseURL}/messages`
  const anthropicHeaders = {
    ...headers,
    "anthropic-version": "2023-06-01",
    accept: wantStream ? "text/event-stream" : "application/json",
  }
  let response
  try {
    response = await upstream.fetch(url, {
      method: "POST", headers: anthropicHeaders, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(180_000),
    })
  } catch (e) {
    return json(res, 502, {
      error: { message: `provider ${provider.id} 上游不可达：${e?.message ?? String(e)}`,
               type: "upstream_error" },
    })
  }
  if (!response.ok) return upstreamError(res, response)
  if (!wantStream) {
    const data = await response.json().catch(() => null)
    if (!data) return json(res, 502, { error: { message: "上游不是 JSON", type: "upstream_error" } })
    return json(res, 200, openAIFromAnthropic(data, model))
  }
  res.writeHead(200, sseHeaders())
  await streamAnthropicToOpenAI(response, res, model)
}

async function upstreamError(res, response) {
  let text = ""
  try { text = await response.text() } catch {}
  let message = text.slice(0, 2000)
  try {
    const data = JSON.parse(text)
    message = data?.error?.message ?? data?.message ?? message
  } catch {}
  return json(res, response.status || 502, {
    error: { message: message || `上游 HTTP ${response.status}`, type: "upstream_error" },
  })
}

// ---------------------------------------------------------------------------
// HTTP 基础
// ---------------------------------------------------------------------------
function json(res, status, payload) {
  const raw = JSON.stringify(payload)
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(raw),
  })
  res.end(raw)
}

function sseHeaders() {
  return {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache",
    connection: "keep-alive",
    "x-accel-buffering": "no",
  }
}

async function readBody(req) {
  const chunks = []
  let size = 0
  for await (const chunk of req) {
    size += chunk.length
    if (size > BODY_LIMIT) throw new Error("请求体过大")
    chunks.push(chunk)
  }
  if (!chunks.length) return {}
  const text = Buffer.concat(chunks).toString("utf8")
  if (!text.trim()) return {}
  const data = JSON.parse(text)
  return data && typeof data === "object" ? data : {}
}

function authorized(req) {
  const header = String(req.headers.authorization ?? "")
  return header === `Bearer ${config.key}`
}

function parseRoute(url) {
  return url.pathname.split("/").filter(Boolean)
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------
async function handle(req, res) {
  const url = new URL(req.url, `http://127.0.0.1:${config.port}`)
  if (req.method === "OPTIONS") {
    res.writeHead(204, {
      "access-control-allow-origin": "*",
      "access-control-allow-headers": "authorization,content-type,anthropic-version,x-session-id",
      "access-control-allow-methods": "GET,POST,OPTIONS",
    })
    return res.end()
  }
  if (url.pathname === "/health") {
    return json(res, 200, {
      ok: true,
      version: HOST_VERSION,
      providers: state.providers.size,
      configHash: config.configHash ?? configHashOf(config.plugins),
      errors: state.errors.slice(0, 20),
      uptime: Math.floor((Date.now() - state.startedAt) / 1000),
    })
  }
  if (!authorized(req)) {
    return json(res, 401, { error: { message: "网关 Key 无效", type: "authentication_error" } })
  }
  if (req.method === "POST" && url.pathname === "/shutdown") {
    json(res, 200, { ok: true })
    setTimeout(() => {
      server.close(() => process.exit(0))
      setTimeout(() => process.exit(0), 1200).unref()
    }, 50).unref()
    return
  }

  const parts = parseRoute(url)
  const accountOf = (value = "") => String(value || "default").trim() || "default"
  if (req.method === "GET" && url.pathname === "/api/providers") {
    const account = accountOf(url.searchParams.get("account"))
    return json(res, 200, {
      providers: [...state.providers.values()].map((p) => providerView(p, account)),
    })
  }
  if (req.method === "GET" && url.pathname === "/v1/models") {
    const account = accountOf(url.searchParams.get("account"))
    const data = []
    for (const provider of state.providers.values()) {
      const rows = await providerModels(provider, false, account)
      for (const m of rows) {
        const entry = {
          id: `${provider.id}/${m.id}`,
          object: "model",
          created: 0,
          owned_by: provider.id,
        }
        if (m.name) entry.name = m.name
        if (m.rate !== undefined) entry.rate = m.rate
        data.push(entry)
      }
    }
    return json(res, 200, { object: "list", data })
  }
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "models" && req.method === "GET") {
    const provider = state.providers.get(parts[2] ?? "")
    if (!provider) return json(res, 404, { error: { message: "没有这个 provider" } })
    const account = accountOf(url.searchParams.get("account"))
    const rows = await providerModels(provider, url.searchParams.get("force") === "1", account)
    return json(res, 200, { provider: provider.id, account, models: rows })
  }
  // provider 级开关读写（zcode 的 free_first 等，插件用 magpie.options() 读）
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "options"
      && (req.method === "GET" || req.method === "POST")) {
    const provider = state.providers.get(parts[2] ?? "")
    if (!provider) return json(res, 404, { error: { message: "没有这个 provider" } })
    if (req.method === "POST") {
      const body = await readBody(req)
      const incoming = body.options ?? body
      if (!incoming || typeof incoming !== "object" || Array.isArray(incoming)) {
        return json(res, 400, { error: { message: "options 必须是对象" } })
      }
      // 只接受插件声明过的 key，且只认布尔值（开关只有开 / 关两态）：
      // 避免前端把任意字段塞进插件配置。
      const declared = new Set(provider.authOptions.map((o) => o.key))
      const merged = { ...(providerOptions[provider.id] ?? {}) }
      for (const [key, value] of Object.entries(incoming)) {
        if (declared.has(key) && typeof value === "boolean") merged[key] = value
      }
      providerOptions = { ...providerOptions, [provider.id]: merged }
      saveProviderOptions()
      // 开关可能改变插件给出的模型目录（如「免费额度优先」）：换开关后重新取。
      provider.modelsCache = { at: 0, key: "", rows: [] }
    }
    return json(res, 200, {
      provider: provider.id,
      declared: optionViews(provider),
      options: providerOptions[provider.id] ?? {},
    })
  }
  if (parts[0] === "api" && parts[1] === "auth" && parts[2] && req.method === "POST") {
    const provider = state.providers.get(parts[2])
    if (!provider) return json(res, 404, { error: { message: "没有这个 provider" } })
    const body = await readBody(req)
    const account = accountOf(body.account)
    if (parts[3] === "method") {
      const method = provider.hooks?.auth?.methods?.[Number(body.index)]
      if (!method) return json(res, 400, { error: { message: "鉴权方式不存在" } })
      const type = lower(method.type)
      const inputs = body.inputs && typeof body.inputs === "object" ? body.inputs : {}
      if (type === "api") {
        const key = String(inputs.key ?? inputs.apiKey ?? "").trim()
        if (!key) return json(res, 400, { error: { message: "缺少 API Key" } })
        const metadata = { ...inputs }
        delete metadata.key
        delete metadata.apiKey
        const auth = { type: "api", key, metadata }
        storeAuth(provider.id, account, auth)
        return json(res, 200, { ok: true, provider: provider.id, account,
          auth: publicAuth(auth) })
      }
      if (type !== "oauth") {
        return json(res, 400, { error: { message: `暂不支持鉴权方式 ${type}` } })
      }
      if (typeof method.authorize !== "function") {
        return json(res, 400, { error: { message: "该 OAuth 方式没有 authorize" } })
      }
      let flow
      try {
        flow = await withAuthScope(provider.id, account,
          () => method.authorize(inputs))
      } catch (e) {
        return json(res, 502, { error: { message: e?.message ?? String(e) } })
      }
      const flowId = randomUUID()
      const record = {
        id: flowId,
        provider: provider.id,
        account,
        status: "pending",
        url: String(flow?.url ?? ""),
        instructions: String(flow?.instructions ?? ""),
        // "auto"：插件自己等回调（浏览器/本地服务），宿主只轮询；
        // "code"：插件要**用户把验证码/回调链接交给宿主**再完成登录
        //         （autoclaw/loomy 的短信验证码、raccoon 的粘贴回调）。
        method: String(flow?.method ?? "auto"),
        createdAt: Date.now(),
        error: "",
      }
      state.flows.set(flowId, record)
      const needsCode = record.method === "code"
      record.acceptsCode = needsCode
      if (typeof flow?.callback !== "function") {
        record.status = "failed"
        record.error = "该 OAuth 方式没有 callback"
      } else if (needsCode) {
        // method=code：callback 必须等用户提交后才调用，且只调用一次。
        // 记录 callback 本身，由 POST /api/oauth/:flow/code 触发。
        record.callback = flow.callback
      } else {
        // callback 是长轮询：整个流程都绑在 (provider, account) 上下文里，
        // 插件里 client.auth.set 才会写回正确账号，而不是默认槽位。
        withAuthScope(provider.id, account, async () => {
          try {
            const result = await flow.callback()
            finishFlow(record, result)
          } catch (e) {
            record.status = "failed"
            record.error = String(e?.message ?? e)
          }
        })
      }
      return json(res, 200, {
        flowId,
        provider: provider.id,
        account,
        status: record.status,
        url: record.url,
        instructions: record.instructions,
        method: record.method,
      })
    }
    const auth = body.auth
    if (!auth || typeof auth !== "object" || Array.isArray(auth)) {
      return json(res, 400, { error: { message: "auth 必须是对象" } })
    }
    if (body.replace === false) {
      const existing = authFor(provider.id, account)
      if (existing) {
        return json(res, 200, { ok: true, provider: provider.id, account,
          kept: true, auth: publicAuth(existing) })
      }
    }
    storeAuth(provider.id, account, auth)
    return json(res, 200, { ok: true, provider: provider.id, account,
      auth: publicAuth(auth) })
  }
  if (parts[0] === "api" && parts[1] === "oauth" && parts[2] && req.method === "GET") {
    const record = state.flows.get(parts[2])
    if (!record) return json(res, 404, { error: { message: "没有这个 OAuth 流程" } })
    if (record.status === "pending" && Date.now() - record.createdAt > 10 * 60_000) {
      record.status = "failed"
      record.error = "OAuth 流程超时"
    }
    const full = url.searchParams.get("includeAuth") === "1"
      ? authFor(record.provider, record.account)
      : null
    return json(res, 200, {
      id: record.id,
      provider: record.provider,
      account: record.account,
      status: record.status,
      url: record.url,
      instructions: record.instructions,
      method: record.method,
      acceptsCode: Boolean(record.acceptsCode),
      createdAt: record.createdAt,
      error: record.error,
      auth: record.auth ?? null,
      authFull: full,
    })
  }
  // method=code 的提交入口：短信验证码 / 粘贴的授权回调链接。
  if (parts[0] === "api" && parts[1] === "oauth" && parts[2] && parts[3] === "code"
      && req.method === "POST") {
    const record = state.flows.get(parts[2])
    if (!record) return json(res, 404, { error: { message: "没有这个 OAuth 流程" } })
    if (typeof record.callback !== "function") {
      return json(res, 400, {
        error: { message: record.method === "code"
          ? "该流程不能提交验证码" : "该流程由插件自行等待回调，不需要提交" },
      })
    }
    if (record.status !== "pending") {
      return json(res, 409, { error: { message: `该流程已结束（${record.status}）` } })
    }
    const body = await readBody(req)
    const code = String(body.code ?? body.value ?? body.url ?? "").trim()
    if (!code) return json(res, 400, { error: { message: "请填写验证码或回调链接" } })
    const callback = record.callback
    // 一次性：提交后立刻摘掉，避免连点造成插件被调两次（有些插件会真的
    // 消费一次性验证码）。
    delete record.callback
    record.acceptsCode = false
    record.submittedAt = Date.now()
    try {
      const result = await withAuthScope(record.provider, record.account,
        () => callback(code))
      finishFlow(record, result)
    } catch (e) {
      record.status = "failed"
      record.error = String(e?.message ?? e)
    }
    return json(res, 200, {
      id: record.id,
      provider: record.provider,
      account: record.account,
      status: record.status,
      error: record.error,
      auth: record.auth ?? null,
    })
  }
  if (parts[0] === "api" && (parts[1] === "usage" || parts[1] === "checkin")
      && parts[2] && req.method === "POST") {
    const provider = state.providers.get(parts[2])
    if (!provider) return json(res, 404, { error: { message: "没有这个 provider" } })
    const body = await readBody(req)
    const account = accountOf(body.account)
    const hook = parts[1] === "usage" ? provider.hooks?.auth?.usage : provider.hooks?.auth?.checkin
    if (typeof hook !== "function") {
      return json(res, 501, { error: { message: `该 provider 没有 ${parts[1]} 钩子` } })
    }
    try {
      // 额度/签到也要用新 token：先续期，再让插件读 getAuth()。
      await ensureFreshAuth(provider, account)
      const result = await withAuthScope(provider.id, account,
        () => hook(() => authFor(provider.id, account), provider.config))
      return json(res, 200, { provider: provider.id, account, result })
    } catch (e) {
      return json(res, 502, { error: { message: e?.message ?? String(e) } })
    }
  }
  if (req.method === "POST" && (url.pathname === "/v1/chat/completions"
      || url.pathname === "/chat/completions")) {
    const body = await readBody(req)
    if (!Array.isArray(body.messages)) {
      return json(res, 400, { error: { message: "messages 必须是数组", type: "invalid_request" } })
    }
    const resolved = resolveProvider(body.model)
    if (!resolved.provider) {
      return json(res, 400, {
        error: { message: `没有匹配的 provider：${body.model ?? ""}`, type: "invalid_request" },
      })
    }
    const account = accountOf(req.headers["x-magpie-account"])
    return withAuthScope(resolved.provider.id, account,
      () => proxyChat(resolved.provider, resolved.model, body, req, res, account))
  }
  return json(res, 404, { error: { message: `未知接口 ${req.method} ${url.pathname}` } })
}

const server = http.createServer((req, res) => {
  handle(req, res).catch((e) => {
    log("请求处理失败", e?.stack ?? e)
    if (!res.headersSent) json(res, 500, { error: { message: e?.message ?? String(e) } })
    else res.end()
  })
})

await loadProviders()
server.listen(config.port, "127.0.0.1", () => {
  log(`listening 127.0.0.1:${config.port}, providers=${state.providers.size}`)
})

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    server.close(() => process.exit(0))
    setTimeout(() => process.exit(0), 1500).unref()
  })
}