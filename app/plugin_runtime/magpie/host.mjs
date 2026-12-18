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
//   POST /api/auth/:id/method          {index,inputs,key}
//   GET  /api/oauth/:flow
//   POST /api/oauth/:flow/code         {code|url}（method=code 或回环回调地址重放）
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

/** 与官方 ``authCopy`` 一致：给插件的是副本，插件改字段不会动到宿主状态。 */
function authCopy(auth) {
  if (!auth || typeof auth !== "object") return auth
  try {
    return JSON.parse(JSON.stringify(auth))
  } catch {
    return { ...auth }
  }
}

function storeAuth(provider, account = "default", auth) {
  const key = account || "default"
  if (!authStore[provider] || typeof authStore[provider] !== "object"
      || Array.isArray(authStore[provider])) {
    authStore[provider] = {}
  }
  // 鉴权变了，同一账号旧的 loader 结果（关闭里可能抓着旧 token）作废
  const previous = authStore[provider][key]
  authStore[provider][key] = auth
  saveAuth()
  if (JSON.stringify(previous) !== JSON.stringify(auth)) {
    state.providers.get(provider)?.loaders?.clear()
  }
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
      // 与官方 renewLocked 同口径：refresh(auth, providerId)，第二个参数是
      // provider id 字符串（不是 config 对象）。
      const patch = await withAuthScope(provider.id, account,
        () => provider.hooks.auth.refresh(authCopy(auth), provider.id))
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

/** 官方 keptAs：OAuth 回调成功时必须带回可保存的凭证。 */
function keptAs(result) {
  if (!result || result.type !== "success") return null
  if ("refresh" in result || "key" in result) return result
  if (typeof result.access === "string" && result.access) return { ...result, refresh: "" }
  return null
}

/** API 方法 prompt 里 select 类型的答案才进 metadata（避免把 Token 再抄一遍）。 */
function plainAnswers(method, inputs) {
  if (!inputs || typeof inputs !== "object") return {}
  const prompts = Array.isArray(method?.prompts) ? method.prompts : []
  const out = {}
  for (const [k, v] of Object.entries(inputs)) {
    if (prompts.some((p) => p?.key === k && p.type === "select")) out[k] = v
  }
  return out
}

/** 对齐 Agent2API host/login-prompts.mjs 的 keyPrompt()：api 方式要不要单独的
 *  API Key 输入框。
 *  - keyless / 自带 file 导入 → 不要；
 *  - prompt 里已经有 key 字段 → 不要（插件自己收）；
 *  - 插件带 placeholder（只接受用户粘贴的密钥）→ 要；
 *  - 插件没有 authorize（纯 Key 方式）→ 要；
 *  - 插件没有 ask，且 prompts 为空或全是 select（只需要选选项）→ 要。 */
function needsKeyOf(method) {
  if (lower(method?.type) !== "api" || method?.keyless === true || method?.file) return false
  const prompts = Array.isArray(method?.prompts) ? method.prompts : []
  if (prompts.some((p) => p?.key === "key")) return false
  const placeholder = typeof method?.placeholder === "string" && method.placeholder.trim().length > 0
  return typeof method.authorize !== "function"
    || placeholder
    || (typeof method.ask !== "function"
        && (!prompts.length
            || prompts.every((p) => lower(p?.type) === "select")))
}

/** keyAsked：api 方式内部已用 prompt 收密钥（不需要额外的 Key 输入框）。 */
function keyAskedOf(method) {
  return lower(method?.type) === "api" && !needsKeyOf(method)
    && typeof method?.authorize === "function"
}

/** prompt 归一化（对齐 Agent2API promptView）：旧前端只认 message/type/options，
 *  这里同时保留 message 与 label，选项统一成 {value,label}。 */
function promptViewOf(prompt) {
  const key = String(prompt?.key ?? "").trim()
  if (!key) return null
  const raw = lower(prompt?.type)
  const type = raw === "select" ? "select" : "text"
  const options = (Array.isArray(prompt?.options) ? prompt.options : []).map((o) => {
    if (o && typeof o === "object") {
      return { value: String(o.value ?? o.label ?? ""), label: String(o.label ?? o.value ?? "") }
    }
    return { value: String(o ?? ""), label: String(o ?? "") }
  })
  const secret = raw === "password" || prompt?.secret === true
    || (type !== "select" && /key|token|secret|password|cookie|credential|sid|jwt/i.test(key))
  const optional = typeof prompt?.optional === "boolean" ? prompt.optional
    : typeof prompt?.required === "boolean" ? !prompt.required
      : /^(username|tenant)$/i.test(key)
  const when = prompt?.when && typeof prompt.when === "object" && !Array.isArray(prompt.when)
    ? { key: String(prompt.when.key ?? ""), value: prompt.when.value, op: prompt.when.op === "eq" ? "eq" : "ne" }
    : undefined
  const view = {
    key,
    type,
    message: String(prompt?.message ?? prompt?.label ?? key),
    label: String(prompt?.label ?? prompt?.message ?? key),
    placeholder: String(prompt?.placeholder ?? ""),
    secret,
    optional,
    options,
  }
  if (!secret && typeof prompt?.default === "string") view.default = prompt.default
  if (when) view.when = when
  return view
}

/** 只让非密钥、非条件字段进 metadata（对齐 Agent2API 的 cleanInputs 口径）。 */
function methodFileOf(method, prompts) {
  if (lower(method?.type) !== "api" || !method?.file) return null
  if (typeof method?.ask === "function" || prompts.some((p) => p?.when)) return null
  const raw = typeof method.file === "object" && !Array.isArray(method.file) ? method.file : {}
  const wanted = typeof raw.field === "string" ? raw.field.trim() : ""
  const hit = prompts.find((p) => p.type !== "select" && !p.when && (!wanted || p.key === wanted))
    || prompts.find((p) => p.type !== "select" && !p.when)
  if (!hit) return null
  return {
    field: hit.key,
    accept: typeof raw.accept === "string" && raw.accept.length <= 512 ? raw.accept : ".json,.info,application/json,text/plain",
    maxBytes: Number.isSafeInteger(raw.maxBytes) && raw.maxBytes > 0 && raw.maxBytes <= 262144
      ? raw.maxBytes : 262144,
  }
}

/** 凭据 JSON 里找 token（对齐 Agent2API findCredentialObject）：
 *  DevEco 的 JWT.json、各家导出的账号文件都长这样，深度优先取第一个像凭据的对象。 */
function findCredentialObject(root) {
  const seen = new Set()
  const queue = [{ node: root, depth: 0, parent: null }]
  while (queue.length) {
    const { node, depth, parent } = queue.shift()
    if (!node || typeof node !== "object" || seen.has(node)) continue
    seen.add(node)
    if (Array.isArray(node)) {
      if (depth < 4) for (const item of node) queue.push({ node: item, depth: depth + 1, parent })
      continue
    }
    if (node.auth && typeof node.auth === "object"
        && ("accessToken" in node.auth || "refreshToken" in node.auth || "access_token" in node.auth)) {
      return { node: node.auth, account: node.account && typeof node.account === "object" ? node.account : node }
    }
    const hasToken = ["access", "accessToken", "access_token", "refresh", "refreshToken",
      "refresh_token", "apiKey", "key", "ptKey", "token", "jwtToken", "jwt"]
      .some((name) => textOf(node[name], 8192).length > 0)
    if (hasToken) return { node, account: parent && !Array.isArray(parent) ? parent : null }
    if (depth < 4) {
      for (const name of ["pluginSecret", "data", "accounts", "account", ...Object.keys(node)]) {
        if (name in node) queue.push({ node: node[name], depth: depth + 1, parent: node })
      }
    }
  }
  return null
}

function jwtExpMs(token) {
  const parts = String(token ?? "").trim().split(".")
  if (parts.length !== 3) return 0
  try {
    const exp = Number(JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"))?.exp)
    return Number.isFinite(exp) && exp > 0 ? (exp < 1e11 ? exp * 1000 : exp) : 0
  } catch { return 0 }
}

/** 从粘贴的凭据文本里解析出可保存的鉴权（对齐 Agent2API importCredential）：
 *  - 插件声明 auth.import → 交给插件自己的解析；
 *  - JSON（JWT.json / 导出账号文件 / pluginSecret 备份）→ 提取 access/refresh/expires/key；
 *  - 其它文本 → 当 API Key / 裸 JWT。 */
async function importCredential(provider, rawText, inputs = {}) {
  const text = String(rawText ?? "").trim()
  if (!text) throw new Error("请提供有效的凭据内容")
  const hooks = provider?.hooks
  if (typeof hooks?.auth?.import === "function") {
    const looksJson = text.startsWith("{") || text.startsWith("[")
    let list = []
    try {
      const imported = await hooks.auth.import([text], {})
      list = Array.isArray(imported) ? imported : imported ? [imported] : []
    } catch (error) {
      // 插件 import 只认自己的导出格式：非 JSON 的裸 JWT / API Key 继续往下走纯文本分支
      if (looksJson) throw error
    }
    const hit = list.find((item) => item?.type === "success")
    if (hit) return hit
    const failed = list.find((item) => textOf(item?.error, 500))
    // 插件不认这段文本时，只有看起来是 JSON 才当作「导入失败」报错；
    // 裸 JWT / API Key 继续走下面的纯文本分支（对齐 Agent2API 的兜底顺序）。
    if (looksJson) {
      throw new Error(textOf(failed?.error, 500) || "未能从凭据里解析出有效账号")
    }
  }
  if (text.startsWith("{") || text.startsWith("[")) {
    let parsed
    try { parsed = JSON.parse(text) } catch { throw new Error("凭据 JSON 格式无效，请检查内容是否完整") }
    const secret = parsed && typeof parsed === "object" && !Array.isArray(parsed)
      && parsed.pluginSecret && typeof parsed.pluginSecret === "object"
      && !Array.isArray(parsed.pluginSecret) ? parsed.pluginSecret : null
    if (secret) {
      if ("refresh" in secret && typeof secret.access === "string" && Number.isFinite(secret.expires)) {
        return { ...secret, type: "success" }
      }
      if (typeof secret.key === "string" && secret.key.trim()) return { ...secret, type: "success" }
    }
    const hit = findCredentialObject(parsed)
    if (!hit) throw new Error("凭据 JSON 里没有找到有效的 Token 或 API Key")
    const { node, account } = hit
    const root = parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {}
    const metadata = {
      ...(root.metadata && typeof root.metadata === "object" ? root.metadata : {}),
      ...(node.metadata && typeof node.metadata === "object" ? node.metadata : {}),
    }
    const pub = root.pluginPublic && typeof root.pluginPublic === "object" ? root.pluginPublic : {}
    const access = textOf(node.access ?? node.accessToken ?? node.access_token, 8192)
    const refresh = textOf(node.refresh ?? node.refreshToken ?? node.refresh_token
      ?? node.jwtToken ?? node.jwt, 8192)
    const uid = textOf(node.uid ?? node.userId ?? node.user_id ?? metadata.userId
      ?? account?.uid ?? account?.userId ?? pub.uid ?? root.uid, 200)
    const email = textOf(node.email ?? metadata.email ?? account?.email ?? pub.email ?? root.email, 200)
    const name = textOf(node.name ?? node.userName ?? node.userName ?? node.nickname
      ?? metadata.name ?? metadata.email ?? account?.nickname ?? account?.name ?? pub.name, 200)
    const apiKey = textOf(node.apiKey ?? node.key ?? node.ptKey
      ?? (!refresh ? (node.token ?? access) : ""), 8192)
    if (!refresh && (apiKey || access)) {
      return {
        type: "success", key: apiKey || access,
        ...(uid ? { uid } : {}), ...(name ? { name, accountId: name } : {}),
        ...(email ? { email } : {}),
        ...(Object.keys(metadata).length ? { metadata } : {}),
      }
    }
    if (access || refresh) {
      const expires = (Number.isFinite(Number(node.expires)) ? Number(node.expires) : 0)
        || (Number.isFinite(Number(node.expiresAt)) ? Number(node.expiresAt) : 0)
        || jwtExpMs(access) || 0
      return {
        type: "success", access, refresh, expires,
        ...(uid ? { uid } : {}), ...(name ? { name, accountId: name } : {}),
        ...(email ? { email } : {}),
        ...(Object.keys(metadata).length ? { metadata } : {}),
      }
    }
    throw new Error("凭据 JSON 里没有找到有效的 Token 或 API Key")
  }
  // 纯文本：裸 JWT 或 API Key，交给插件自己判断
  return { type: "success", key: text, ...(Object.keys(inputs).length ? { metadata: inputs } : {}) }
}

/** 校验插件返回的凭据形状（对齐 Agent2API normalized）。 */
function assertSignIn(result) {
  if (!result || typeof result !== "object" || Array.isArray(result)) {
    throw new Error("插件没有返回凭据")
  }
  if (result.type === "failed") throw new Error(textOf(result.error, 1000) || "插件拒绝了该凭据")
  if (result.type !== "success") throw new Error("插件没有返回凭据")
  if ("refresh" in result) {
    if (typeof result.refresh !== "string") throw new Error("插件返回的 OAuth 凭据不完整（缺少 refresh）")
    if (typeof result.access !== "string") throw new Error("插件返回的 OAuth 凭据不完整（缺少 access）")
    if (!Number.isFinite(result.expires) || result.expires < 0) {
      // 没有 expires 就按 JWT 的 exp 推，推不出来按 30 分钟
      result.expires = jwtExpMs(result.access) || Date.now() + 30 * 60_000
    }
    return result
  }
  if (typeof result.key !== "string" || !result.key.trim()) throw new Error("插件没有返回 API Key")
  return result
}

/** api 方式落库（对齐 Agent2API provider.mjs 的 normalize）：
 *  needsKey 才要单独的 Key；粘贴 JSON 走凭据解析；其余交给插件 authorize。 */
async function apiSignIn(provider, view, inputs, key) {
  if (view.import) {
    const raw = String(inputs.key ?? inputs.file ?? key ?? "").trim()
    return assertSignIn(await importCredential(provider, raw))
  }
  const method = view.raw
  if (view.needsKey && !key) throw new Error("请填写 API Key")
  const isJson = /^[[{]/.test(key)
  const cleanInputs = { ...inputs }
  if (view.file?.field) delete cleanInputs[view.file.field]
  if (view.needsKey || isJson) delete cleanInputs.key
  const hasPrompts = Array.isArray(method?.prompts) && method.prompts.length > 0
  const authorizeInputs = view.needsKey && (hasPrompts || typeof method?.ask === "function")
    ? Object.fromEntries(Object.entries(inputs).filter(([name]) => name !== "key"))
    : inputs
  let result
  if (typeof method?.authorize === "function") {
    result = await method.authorize(authorizeInputs, {})
  } else if (isJson) {
    result = await importCredential(provider, key)
  } else {
    result = { type: "success", key, metadata: cleanInputs }
  }
  if (result?.type === "failed") throw new Error(textOf(result.error, 1000) || "插件拒绝了该凭据")
  if (result && result.type === "success" && !("refresh" in result)) {
    const extra = result.metadata && typeof result.metadata === "object" ? result.metadata : {}
    result.metadata = { ...cleanInputs, ...extra }
    if (!("key" in result) && key && !isJson) result.key = key
  }
  return assertSignIn(result)
}

/** 运行 Magpie 的机器上的本机前置条件（对齐 Agent2API 的 local_precondition）。 */
const LOCAL_CLIENT_HINT = "这一步依赖运行 Magpie 的这台机器（本机已登录的客户端、本机回调端口），不是打开面板的电脑。"
  + "服务器/容器里通常没有这些记录：可在这台机器上先完成一次官方客户端登录，或改选插件提供的「粘贴 Token / 导入凭据」方式。"

function describeAuthError(error) {
  const message = String(error?.message ?? error ?? "")
  const local = error?.code === "local_precondition"
    || /accept its product agreements|on this computer, sign in|local precondition|client is not running|not signed in on this computer/i.test(message)
  return {
    code: local ? "local_precondition" : "auth_failed",
    message: local ? `${message}\n提示：${LOCAL_CLIENT_HINT}` : message,
  }
}

function isLoopbackHost(host) {
  return host === "127.0.0.1" || host === "localhost" || host === "[::1]" || host === "::1"
}

function isValidPort(value) {
  if (typeof value !== "string" || !/^\d{1,5}$/.test(value)) return false
  const n = Number(value)
  return Number.isInteger(n) && n >= 1 && n <= 65535
}

/** 从授权页 URL（含嵌套查询参数 / hash 路由查询）里解析本机回环回调目标。
 *  对齐 magpie 的 loopbackPorts 与 Agent2API 的 readLoopbackTargets：
 *  DevEco 的授权页是 ?port=10101，其它插件常见 redirect_uri=http://127.0.0.1:xxxx/callback。
 *  entry = { port, pathname, anyPath }。 */
function readLoopbackQuery(params, depth, add) {
  for (const [key, value] of params.entries()) {
    if (!value) continue
    let nested = null
    try { nested = new URL(value) } catch {}
    if (nested && nested.protocol === "http:" && isLoopbackHost(nested.hostname)
        && !nested.username && !nested.password) {
      const port = nested.port || "80"
      if (isValidPort(port)) {
        add({ port, pathname: nested.pathname || "/", anyPath: false })
        continue
      }
    }
    if (String(key).toLowerCase().includes("port") && isValidPort(String(value))) {
      const port = String(Number(value))
      add({ port, pathname: "/", anyPath: true })
      continue
    }
    if (nested && depth > 1 && (nested.protocol === "https:" || nested.protocol === "http:") && nested.host) {
      readLoopbackTargets(value, depth - 1, add)
    }
  }
}

function readLoopbackTargets(rawUrl, depth, add) {
  let parsed
  try { parsed = new URL(rawUrl) } catch { return }
  readLoopbackQuery(parsed.searchParams, depth, add)
  const hash = parsed.hash ? parsed.hash.slice(1) : ""
  const queryStart = hash.indexOf("?")
  if (queryStart >= 0) readLoopbackQuery(new URLSearchParams(hash.slice(queryStart + 1)), depth, add)
}

function loopbackPorts(rawUrl) {
  const ports = []
  readLoopbackTargets(String(rawUrl || ""), 2, (entry) => {
    if (!ports.includes(entry.port) && ports.length < 8) ports.push(entry.port)
  })
  return ports
}

/** 一次登录的窗口策略（对齐 Agent2API authorizationPolicy）：
 *  - ports / targets：本次登录认哪些本机回环端口、哪些路径；
 *  - manualCallback：code 方式，或授权页回调到本机端口（远程部署可粘贴浏览器地址）；
 *  - callbackInput：用户该提交「回调地址」还是「验证码」；
 *  - browserMode：choice（宿主开页）/ external（插件外部浏览器）/ plugin（插件自己开）/ none。 */
function authorizationPolicy(view, method, authorization) {
  const mode = lower(authorization?.method) === "code" ? "code" : "auto"
  const targets = []
  const ports = []
  if (mode === "auto" && authorization?.url) {
    readLoopbackTargets(String(authorization.url), 2, (entry) => {
      if (!ports.includes(entry.port) && ports.length < 8) ports.push(entry.port)
      const key = `${entry.port}:${entry.anyPath ? "*" : entry.pathname}`
      if (!targets.some((item) => `${item.port}:${item.anyPath ? "*" : item.pathname}` === key)
          && targets.length < 8) {
        targets.push(entry)
      }
    })
  }
  const localPage = (() => {
    try {
      const url = new URL(String(authorization?.url ?? ""))
      if (url.protocol !== "http:" || !isLoopbackHost(url.hostname) || !url.port) return ""
      if (url.username || url.password) return ""
      return `${url.hostname}:${url.port}`
    } catch { return "" }
  })()
  return {
    method: mode,
    ports,
    targets,
    localPage,
    manualCallback: mode === "code" || ports.length > 0,
    callbackInput: mode === "code" ? "code" : "url",
    browserMode: authorization?.opened === true ? "plugin"
      : (typeof method?.browserMode === "string" && method.browserMode
        ? method.browserMode
        : (lower(method?.type) === "oauth" ? "choice" : "none")),
    view,
  }
}

function waitFlowSettled(record, timeoutMs) {
  const deadline = Date.now() + timeoutMs
  return new Promise((resolve) => {
    const tick = () => {
      if (record.status !== "pending" || Date.now() >= deadline) return resolve(record)
      setTimeout(tick, 150)
    }
    tick()
  })
}

/** 远程/容器部署的浏览器回环回调：把用户粘贴的 127.0.0.1:port/callback?... 地址
 *  在本机重放给插件自己的本地监听服务（对齐 Agent2API host/login.mjs 的 callback）。
 *  统一打到 127.0.0.1（规避容器里 localhost 解析偏差），失败再试 [::1]。 */
async function relayLoopbackCallback(record, rawUrl) {
  const text = String(rawUrl || "").trim()
  let parsed
  try { parsed = new URL(text) } catch {
    return { status: "pending", retryable: true, error: "请粘贴浏览器最终停留的完整回调地址（以 http:// 开头）" }
  }
  if (parsed.protocol !== "http:" || !parsed.hostname || parsed.username || parsed.password) {
    return { status: "pending", retryable: true, error: "请粘贴浏览器最终停留的完整回调地址（以 http:// 开头）" }
  }
  const port = parsed.port || "80"
  const ports = Array.isArray(record.policy?.ports) ? record.policy.ports : []
  if (!isLoopbackHost(parsed.hostname) || !ports.includes(port)) {
    return { status: "pending", retryable: true, error: "回调地址不属于本次登录的本机接收端，请确认复制的是本次授权跳转后的完整地址" }
  }
  const primary = new URL(parsed.href)
  primary.hostname = "127.0.0.1"
  const fallback = new URL(parsed.href)
  fallback.hostname = "[::1]"
  let resp
  const send2 = async (target) => {
    const r = await fetch(target.href, {
      method: "GET",
      redirect: "manual",
      signal: AbortSignal.timeout(15_000),
    })
    await r.body?.cancel().catch(() => {})
    return r
  }
  try {
    resp = await send2(primary)
  } catch {
    if (record.status !== "pending") return { status: record.status }
    try {
      resp = await send2(fallback)
    } catch {
      return { status: "pending", retryable: true, error: "本机回调接收端无响应；请确认粘贴的是本次登录的完整回调地址，如已超时请取消后重新发起。" }
    }
  }
  const location = resp.headers.get("location") || ""
  if (resp.status >= 300 && resp.status < 400 && location.startsWith("https://")) {
    const nextPorts = loopbackPorts(location)
    if (nextPorts.some((p) => ports.includes(p))) {
      record.url = location
      return { status: "pending", nextUrl: location, hint: "还需继续授权，请打开下一步授权页，完成后回填新的完整回调地址。" }
    }
  }
  if (resp.status === 404 || resp.status >= 400) {
    return { status: "pending", retryable: true, error: "回调地址未被当前登录接受，请确认复制的是本次授权跳转后的完整地址" }
  }
  // 插件收到回调后还要用 tempToken 换 JWT / 读取账号，稍等它收尾
  return await waitFlowSettled(record, 10_000)
}

/** 按官方 save() 的规则把一次成功登录落盘：带 refresh → oauth，带 key → api。 */
function saveSignIn(provider, account, result, method, inputs = {}) {
  const kept = keptAs(result)
  if (!kept) return false
  if ("refresh" in kept) {
    const { type: _type, provider: _provider, ...fields } = kept
    storeAuth(provider, account, { ...fields, type: "oauth" })
    return true
  }
  if ("key" in kept) {
    const extra = kept.metadata && typeof kept.metadata === "object" ? kept.metadata : {}
    const md = { ...plainAnswers(method, inputs), ...extra }
    // 导入凭据时插件会顺带给 uid / 邮箱 / 账号名，一并存下来做账号标识。
    const identity = {}
    for (const name of ["uid", "accountId", "email", "name"]) {
      if (typeof kept[name] === "string" && kept[name].trim()) identity[name] = kept[name].trim()
    }
    storeAuth(provider, account, {
      type: "api",
      key: kept.key,
      ...identity,
      ...(Object.keys(md).length ? { metadata: md } : {}),
    })
    return true
  }
  return false
}

/** 收尾一次 OAuth flow：成功落鉴权，失败留原因。 */
function finishFlow(record, result) {
  if (result?.type === "success") {
    if (!saveSignIn(record.provider, record.account, result, record.methodDef, record.inputs)) {
      record.status = "failed"
      record.error = "插件没有返回可保存的凭证"
      return
    }
    record.status = "success"
    record.auth = publicAuth(authFor(record.provider, record.account))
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

// 账号续期锁（client.auth.lock，magpie 官方扩展）：同一账号的刷新串行化，
// 避免一次性 refresh token 被两个刷新同时消费。
const _renewLocks = new Map()

function withRenewLock(lockKey, provider, account, fn) {
  const previous = _renewLocks.get(lockKey) ?? Promise.resolve()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  const tail = previous.then(() => gate)
  _renewLocks.set(lockKey, tail)
  return previous.then(async () => {
    try {
      return await fn(authCopy(authFor(provider, account)))
    } finally {
      release()
      if (_renewLocks.get(lockKey) === tail) _renewLocks.delete(lockKey)
    }
  })
}

// 官方 host.js 的 stub：插件访问宿主没有的能力（如 session.*）时返回
// {data: undefined}，而不是抛 “is not a function” 把插件流程带崩。
function clientStubMethod(name) {
  return new Proxy(async () => ({ data: undefined }), {
    get(_, key) {
      if (key === "then") return undefined
      return clientStubMethod(`${name}.${String(key)}`)
    },
    apply() {
      return Promise.resolve({ data: undefined })
    },
  })
}

function clientStub(packageId) {
  const known = {
    app: {
      log: async (opts = {}) => {
        const b = opts?.body ?? opts ?? {}
        log(`[plugin:${packageId}]`, String(b.message ?? b.body ?? "").slice(0, 500))
        return { data: true }
      },
    },
    auth: {
      // OpenCode SDK 形状统一返回 {data}；老代码把它当普通对象用也不影响真值判断。
      get: async (opts = {}) => {
        const scope = currentScope()
        const id = opts?.path?.id ?? opts?.id ?? scope.provider ?? ""
        return { data: authCopy(authFor(id, scope.account)) }
      },
      set: async (opts = {}) => {
        const scope = currentScope()
        const id = opts?.path?.id ?? opts?.id ?? opts?.providerID ?? scope.provider
        const body = opts?.body ?? opts?.auth
        if (typeof id === "string" && body && typeof body === "object") {
          storeAuth(id, scope.account, body)
        }
        return { data: true }
      },
      remove: async (opts = {}) => {
        const scope = currentScope()
        const id = opts?.path?.id ?? opts?.id ?? scope.provider
        if (id && authStore[id] && typeof authStore[id] === "object") {
          delete authStore[id][scope.account]
          saveAuth()
          state.providers.get(id)?.loaders?.clear()
        }
        return { data: true }
      },
      // magpie 官方扩展：lock({path:{id}}, fn) 持账号续期锁运行 fn(stored)，
      // 返回 fn 的返回值；不支持锁的旧宿主不会调用 fn。
      lock: async (opts, fn) => {
        if (typeof fn !== "function") throw new TypeError("auth.lock takes a function to run")
        const scope = currentScope()
        const id = opts?.path?.id ?? opts?.id ?? scope.provider
        if (typeof id !== "string") return fn(undefined)
        return withRenewLock(`${id}\0${scope.account}`, id, scope.account, fn)
      },
    },
    tui: {
      showToast: async (opts = {}) => {
        const b = opts?.body ?? opts ?? {}
        log(`[plugin:${packageId}] toast:`, String(b.title ?? ""), String(b.message ?? "").slice(0, 300))
        return { data: true }
      },
    },
    config: {
      get: async () => ({
        data: {
          provider: Object.fromEntries(
            [...state.providers.values()].map((p) => [p.id, p.config])),
        },
      }),
    },
  }
  const wrap = (obj, name) => new Proxy(obj, {
    get(target, key) {
      if (key in target) {
        const value = target[key]
        return value && typeof value === "object" ? wrap(value, `${name}.${String(key)}`) : value
      }
      if (key === "then") return undefined
      return clientStubMethod(`${name}.${String(key)}`)
    },
  })
  return wrap(known, "client")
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
    // 官方扩展：插件上报模型标签（如"限时免费"）；本宿主只做兼容占位，不展示。
    tag: () => 0,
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

/** provider 的鉴权方式视图（对齐 Agent2API methods()）：
 *  除了 type/label/prompts，还带上插件声明的 instructions、浏览器模式、
 *  是否需要单独 Key、是否读本机客户端（localOnly），以及插件 auth.import
 *  提供的「导入凭据」方式。 */
function authMethodsOf(provider) {
  const hooks = provider?.hooks
  const methods = hooks?.auth?.methods
  const rows = Array.isArray(methods) ? methods.map((m, index) => {
    const type = lower(m?.type) || "oauth"
    const prompts = (Array.isArray(m?.prompts) ? m.prompts : [])
      .map((p) => promptViewOf(p)).filter(Boolean)
    const localOnly = m?.localOnly === true
      || (provider?.localOnlyMethods instanceof Set && provider.localOnlyMethods.has(index))
    return {
      index,
      type,
      label: String(m?.label ?? m?.type ?? `method ${index}`),
      prompts,
      instructions: textOf(m?.instructions, 1000),
      // 官方 methods() 规则：keyless 只对带 authorize 的 api 方式生效。
      keyless: type === "api" && m?.keyless === true && typeof m?.authorize === "function",
      needsKey: needsKeyOf(m),
      keyAsked: keyAskedOf(m),
      // 插件自带 authorize：宿主 /method 必须委托插件校验而不是直接当普通 Key 入库。
      customAuthorize: typeof m?.authorize === "function",
      file: methodFileOf(m, prompts),
      localOnly,
      manualCallback: m?.manualCallback === true,
      callbackInput: m?.callbackInput === "code" ? "code" : "url",
      browserMode: localOnly ? "none"
        : (typeof m?.browserMode === "string" && m.browserMode
          ? m.browserMode : (type === "oauth" ? "choice" : "none")),
      raw: m,
    }
  }) : []
  // 插件声明 auth.import：补一个「导入凭据」api 方式，服务器/远程部署可直接
  // 粘贴导出文件（对齐 Agent2API 给带 import 钩子的插件加的办法）。
  if (typeof hooks?.auth?.import === "function") {
    rows.push({
      index: rows.length,
      type: "api",
      label: "导入凭据（粘贴导出文件）",
      prompts: [{
        key: "key", type: "text", message: "凭据内容", label: "凭据内容",
        placeholder: "粘贴插件导出的账号 JSON 或凭据内容", secret: true, optional: false, options: [],
      }],
      instructions: "把插件导出的账号文件/凭据内容整段粘贴进来，由插件自己解析。",
      keyless: false,
      needsKey: false,
      keyAsked: true,
      customAuthorize: false,
      file: { field: "key", accept: ".json,.info,application/json,text/plain", maxBytes: 262144 },
      localOnly: false,
      manualCallback: false,
      callbackInput: "url",
      browserMode: "none",
      import: true,
    })
  }
  return rows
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
        authMethods: [],
        authOptions: optionDefinitions(hooks),
        icon: iconOf(hooks, providerConfig),
        modelsCache: { at: 0, key: "", rows: [] },
        loads: new Map(),
        loaders: new Map(),
        // 授权时确认「必须读本机客户端」的方式：之后在界面标成本机前置条件。
        localOnlyMethods: new Set(),
      }
      provider.authMethods = authMethodsOf(provider)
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

/** 模型元数据里的上游地址：插件可按模型给出 api.url（动态模型）或
    provider.api（config 静态模型）；空串表示沿用 provider 级 baseURL。 */
function modelEndpointOf(meta) {
  if (!meta || typeof meta !== "object") return { url: "", npm: "" }
  const url = typeof meta.api?.url === "string" ? meta.api.url
    : (typeof meta.provider?.api === "string" ? meta.provider.api : "")
  const npm = typeof meta.api?.npm === "string" ? meta.api.npm
    : (typeof meta.provider?.npm === "string" ? meta.provider.npm : "")
  return {
    url: String(url || "").trim().replace(/\/+$/, ""),
    npm: String(npm || ""),
    headers: modelHeadersOf(meta),
  }
}

/** 模型级请求头（部分插件按模型带 beta/版本头）。 */
function modelHeadersOf(meta) {
  const headers = meta?.headers
  if (!headers || typeof headers !== "object" || Array.isArray(headers)) return {}
  const out = {}
  for (const [key, value] of Object.entries(headers)) {
    if (key && typeof value === "string") out[key] = value
  }
  return out
}

const DEFAULT_NPM = "@ai-sdk/openai-compatible"

/** 与官方 host.js 的 info() 同形的模型描述。 */
function modelInfoOf(provider, key, meta) {
  const raw = meta && typeof meta === "object" ? meta : {}
  const id = String(raw.id ?? key)
  const ep = modelEndpointOf(raw)
  const cfg = provider.config ?? {}
  return {
    ...raw,
    id,
    providerID: provider.id,
    name: typeof raw.name === "string" && raw.name.trim() ? raw.name.trim() : id,
    api: {
      id,
      url: ep.url || cfg.api || "",
      npm: ep.npm || raw.npm || cfg.npm || DEFAULT_NPM,
    },
    options: { ...(raw.options && typeof raw.options === "object" ? raw.options : {}) },
    headers: { ...ep.headers },
    limit: { context: 0, output: 0, ...(raw.limit && typeof raw.limit === "object" ? raw.limit : {}) },
    cost: raw.cost ?? { input: 0, output: 0 },
    capabilities: {
      temperature: true,
      toolcall: true,
      input: { text: true },
      output: { text: true },
      ...(raw.capabilities && typeof raw.capabilities === "object" ? raw.capabilities : {}),
    },
  }
}

/** 与官方 host.js 的 info() 同形的 provider 描述（深拷贝后交给插件钩子）。
    官方把这份 info（而不是 config 片段）传给 loader / provider.models /
    usage / checkin 以及 chat.headers 的 context，不少插件依赖其中的
    models[id].api / options / headers，只给 config 会让它们拿到 undefined。 */
function providerInfo(provider) {
  const cfg = provider.config ?? {}
  const models = {}
  const table = cfg.models && typeof cfg.models === "object" ? cfg.models : {}
  for (const [key, meta] of Object.entries(table)) {
    if (!key || key.startsWith("Symbol(")) continue
    models[key] = modelInfoOf(provider, key, meta)
  }
  try {
    return JSON.parse(JSON.stringify({
      id: provider.id,
      name: cfg.name ?? provider.name ?? provider.id,
      source: "config",
      env: cfg.env ?? [],
      options: { ...(cfg.options && typeof cfg.options === "object" ? cfg.options : {}) },
      npm: cfg.npm ?? DEFAULT_NPM,
      api: cfg.api ?? "",
      website: cfg.website ?? "",
      models,
    }))
  } catch {
    return { id: provider.id, name: provider.name ?? provider.id, options: {}, npm: cfg.npm ?? DEFAULT_NPM, api: cfg.api ?? "", models }
  }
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
  // 每个模型的专属上游地址：部分插件（如 WorkBuddy）loader 不返回 provider
  // 级 baseURL，而是让模型自己的 api.url 指明服务地址（/v2 或 /v1/messages）。
  const endpoints = new Map()
  const remember = (id, meta) => {
    const ep = modelEndpointOf(meta)
    if (ep.url || ep.npm) endpoints.set(String(id), ep)
  }
  const staticTable = provider.config?.models
  if (staticTable && typeof staticTable === "object") {
    for (const [id, meta] of Object.entries(staticTable)) {
      if (id && !id.startsWith("Symbol(")) remember(id, meta)
    }
  }
  let rows = staticModels(provider)
  if (typeof provider.hooks?.provider?.models === "function") {
    // 官方 models(providerInfo, { auth, signal })：第一个参数是完整 info，
    // auth 给副本；超时/取消交给插件的 signal。
    const ctl = new AbortController()
    const timer = setTimeout(() => ctl.abort(), 30_000)
    timer.unref?.()
    try {
      const info = providerInfo(provider)
      const out = await withAuthScope(provider.id, account,
        () => provider.hooks.provider.models(info, { auth: authCopy(auth), signal: ctl.signal }))
      if (out && typeof out === "object") {
        for (const [id, meta] of Object.entries(out)) {
          if (id && !id.startsWith("Symbol(")) remember(id, meta)
        }
        const dynamic = Object.entries(out)
          .filter(([id]) => id && !id.startsWith("Symbol("))
          .map(([id, meta]) => modelMeta(id, meta, provider.loads))
        if (dynamic.length) rows = dynamic
      }
    } catch (e) {
      log(`provider ${provider.id} 动态模型失败`, e?.message ?? String(e))
    } finally {
      clearTimeout(timer)
    }
  }
  provider.modelEndpoints = endpoints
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
      methods: provider.authMethods.map(({ raw: _raw, ...rest }) => rest),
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
function detectProtocol(provider, baseURL, modelNpm = "") {
  const npm = lower(provider.config?.npm)
  const api = lower(provider.config?.api)
  if (lower(modelNpm).includes("anthropic") || npm.includes("anthropic") || api.includes("anthropic")
      || lower(baseURL).includes("anthropic") || lower(baseURL).endsWith("/messages")) {
    return "anthropic"
  }
  return "openai"
}

/** 模型专属上游地址（没有则返回空，由 provider 级 baseURL 兜底）。 */
async function modelEndpoint(provider, modelId, account) {
  let endpoints = provider.modelEndpoints
  if (!endpoints || !endpoints.size) {
    try {
      await providerModels(provider, false, account)
    } catch { /* 模型清单失败时退回 provider 级地址 */ }
    endpoints = provider.modelEndpoints
  }
  const hit = endpoints?.get(String(modelId))
  if (hit) return hit
  return modelEndpointOf(provider.config?.models?.[String(modelId)])
}

async function loadUpstream(provider, account = "default") {
  // 续期要发生在 loader 之前：loader 通常把 auth 闭包进 fetch，拿到旧
  // access 后再续期，请求仍会带着过期 token 出去。
  const auth = await ensureFreshAuth(provider, account)
  const cacheKey = `${account || "default"}\0${JSON.stringify(auth ?? null)}`
  let loaded = provider.loaders?.get(cacheKey)
  if (!loaded) {
    loaded = {}
    if (typeof provider.hooks?.auth?.loader === "function") {
      // 官方约定 loader(getAuth, providerInfo)，getAuth 返回副本；loader 结果
      // 按鉴权缓存（等价于 OpenCode/magpie 每次登录只跑一次 loader）。
      loaded = await withAuthScope(provider.id, account,
        () => provider.hooks.auth.loader(
          () => authCopy(authFor(provider.id, account)), providerInfo(provider))) ?? {}
      provider.loaders?.set(cacheKey, loaded)
    }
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

async function chatHeaders(provider, model, req, account = "default") {
  const output = { headers: {} }
  const hook = provider.hooks?.["chat.headers"]
  if (typeof hook === "function") {
    try {
      // 官方约定 context：model 是规范化后的模型对象，provider.info 是完整
      // provider info；插件常读 model.providerID / model.capabilities 等字段。
      const info = providerInfo(provider)
      const modelInfo = info.models[model] ?? {
        id: model,
        providerID: provider.id,
        api: { id: model, npm: info.npm ?? DEFAULT_NPM, url: info.api ?? "" },
      }
      await withAuthScope(provider.id, account, () => hook({
        sessionID: req.headers["x-session-id"] ?? "",
        agent: "build",
        model: modelInfo,
        provider: { source: "custom", info, options: info.options ?? {} },
      }, output))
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
  // 上游地址优先级：插件 loader 返回的 baseURL → 模型自己的 api.url →
  // provider 级 config.api。WorkBuddy 的 loader 故意返回空 baseURL，
  // 不同模型的地址不一样（聊天 /v2，Claude 原生模型 /v1/messages）。
  const modelEp = await modelEndpoint(provider, model, account)
  const baseURL = String(upstream.baseURL || modelEp.url || provider.config?.api || "")
    .trim().replace(/\/+$/, "")
  if (!baseURL) {
    return json(res, 400, { error: { message: `${provider.id} 没有可用的上游 baseURL`, type: "invalid_request" } })
  }
  const protocol = detectProtocol(provider, baseURL, modelEp.npm)
  const extraHeaders = await chatHeaders(provider, model, req, account)
  // 请求头顺序与官方 fetchAs 一致：模型级 headers 先，chat.headers 钩子最后（覆盖前者）。
  const headers = { "content-type": "application/json", ...(modelEp.headers ?? {}), ...extraHeaders }
  if (typeof upstream.loaded.fetch !== "function" && upstream.apiKey) {
    headers.authorization = `Bearer ${upstream.apiKey}`
    if (protocol === "anthropic") headers["x-api-key"] = upstream.apiKey
  }
  const wantStream = Boolean(body.stream)

  if (protocol === "openai") {
    const payload = { ...body, model, stream: wantStream }
    const url = `${baseURL}/chat/completions`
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
  const url = baseURL.endsWith("/messages")
    ? baseURL : `${baseURL}/messages`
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
      const index = Number(body.index)
      const view = provider.authMethods.find((m) => m.index === index) || provider.authMethods[0]
      if (!view) return json(res, 400, { error: { message: "鉴权方式不存在" } })
      const method = view.raw ?? null
      const type = lower(view.type)
      const inputs = body.inputs && typeof body.inputs === "object" ? body.inputs : {}
      if (type === "api") {
        const key = String(body.key ?? inputs.key ?? inputs.apiKey ?? "").trim()
        let result
        try {
          result = await withAuthScope(provider.id, account,
            () => apiSignIn(provider, view, inputs, key))
        } catch (e) {
          const info = describeAuthError(e)
          return json(res, 400, { error: info })
        }
        if (!saveSignIn(provider.id, account, result, method ?? { type: "api" }, inputs)) {
          return json(res, 400, { error: { message: "该鉴权方式没有返回可保存的凭证" } })
        }
        return json(res, 200, {
          ok: true, provider: provider.id, account,
          auth: publicAuth(authFor(provider.id, account)),
        })
      }
      if (type !== "oauth") {
        return json(res, 400, { error: { message: `暂不支持鉴权方式 ${type}` } })
      }
      if (typeof method?.authorize !== "function") {
        return json(res, 400, { error: { message: "该 OAuth 方式没有 authorize" } })
      }
      let flow
      try {
        // 官方约定：只有声明了 prompts 的方式才收到 inputs，否则传 undefined
        // （插件的 CLI 模式会据此决定是否在终端提问）。
        const asked = Array.isArray(method.prompts) && method.prompts.length ? inputs : undefined
        flow = await withAuthScope(provider.id, account,
          () => method.authorize(asked, {}))
      } catch (e) {
        const info = describeAuthError(e)
        // 确认是「必须读本机客户端」的方式后，下次把它标成本机前置条件
        if (info.code === "local_precondition") {
          provider.localOnlyMethods.add(view.index)
          provider.authMethods = authMethodsOf(provider)
        }
        return json(res, 400, { error: info })
      }
      if (flow?.type === "failed") {
        return json(res, 400, {
          error: { message: String(flow.error ?? flow.message ?? "OAuth 启动失败") },
        })
      }
      const policy = authorizationPolicy(view, method, flow)
      const flowId = randomUUID()
      const record = {
        id: flowId,
        provider: provider.id,
        account,
        status: "pending",
        url: String(flow?.url ?? ""),
        instructions: textOf(flow?.instructions, 2000),
        // "auto"：插件自己等回调（浏览器/本地服务），宿主只轮询；
        //   - 授权页指向本机回环端口（如 DevEco ?port=10101）时，远程部署可
        //     把浏览器最终地址粘贴回来，由宿主在本机重放（manualCallback）。
        // "code"：插件要**用户把验证码/回调链接交给宿主**再完成登录
        //         （autoclaw/loomy 的短信验证码、raccoon 的粘贴回调）。
        method: policy.method,
        policy,
        ports: policy.ports,
        manualCallback: policy.manualCallback,
        callbackInput: policy.callbackInput,
        browserMode: policy.browserMode,
        methodDef: method,
        methodIndex: view.index,
        inputs,
        createdAt: Date.now(),
        error: "",
      }
      // 顺手回收超过 TTL 的旧 flow，避免长时间运行堆积。
      for (const [oldId, old] of state.flows) {
        if (Date.now() - old.createdAt > 15 * 60_000) state.flows.delete(oldId)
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
            const result = await flow.callback(undefined, {})
            finishFlow(record, result)
          } catch (e) {
            record.status = "failed"
            record.error = describeAuthError(e).message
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
        acceptsCode: needsCode,
        manualCallback: record.manualCallback,
        callbackInput: record.callbackInput,
        browserMode: record.browserMode,
        loopbackPorts: record.ports,
        error: record.error,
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
      manualCallback: Boolean(record.manualCallback),
      callbackInput: record.callbackInput || "url",
      browserMode: record.browserMode || "choice",
      loopbackPorts: record.ports || [],
      createdAt: record.createdAt,
      error: record.error,
      auth: record.auth ?? null,
      authFull: full,
    })
  }
  // 用户提交入口：
  // - method=code：短信验证码 / 插件约定的回调链接；
  // - method=auto 且授权页指向本机回环端口：粘贴浏览器最终回调地址，由宿主重放给插件。
  if (parts[0] === "api" && parts[1] === "oauth" && parts[2] && parts[3] === "code"
      && req.method === "POST") {
    const record = state.flows.get(parts[2])
    if (!record) return json(res, 404, { error: { message: "没有这个 OAuth 流程" } })
    if (record.status !== "pending") {
      return json(res, 409, { error: { message: `该流程已结束（${record.status}）` } })
    }
    const body = await readBody(req)
    if (record.method === "auto") {
      if (!record.manualCallback || !Array.isArray(record.ports) || !record.ports.length) {
        return json(res, 400, {
          error: { message: "该流程由插件自行等待回调，不需要提交" },
        })
      }
      const rawUrl = String(body.url ?? body.code ?? body.value ?? "").trim()
      if (!rawUrl) {
        return json(res, 400, { error: { message: "请粘贴浏览器最终停留的完整回调地址（以 http:// 开头）" } })
      }
      const relayed = await relayLoopbackCallback(record, rawUrl)
      return json(res, 200, {
        id: record.id,
        provider: record.provider,
        account: record.account,
        status: record.status,
        url: record.url,
        error: relayed?.status === "pending" && relayed?.error ? relayed.error : record.error,
        hint: relayed?.hint || "",
        nextUrl: relayed?.nextUrl || "",
        retryable: Boolean(relayed?.retryable),
        acceptsCode: Boolean(record.acceptsCode),
        manualCallback: Boolean(record.manualCallback),
        callbackInput: record.callbackInput || "url",
        loopbackPorts: record.ports || [],
        auth: record.auth ?? null,
      })
    }
    if (typeof record.callback !== "function") {
      return json(res, 400, { error: { message: "该流程不能提交验证码" } })
    }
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
        () => callback(code, {}))
      finishFlow(record, result)
    } catch (e) {
      record.status = "failed"
      record.error = describeAuthError(e).message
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
      // 与官方 usageOf/checkinOf 同口径：getAuth 返回副本，第二个参数是 providerInfo。
      await ensureFreshAuth(provider, account)
      const info = providerInfo(provider)
      const result = await withAuthScope(provider.id, account,
        () => hook(() => authCopy(authFor(provider.id, account)), info))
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