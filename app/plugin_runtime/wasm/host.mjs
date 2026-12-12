#!/usr/bin/env node
// Agent2API WASM 插件宿主 —— 我们自己的实现，不依赖 Agent2API 进程。
//
// ── 为什么要有这一层 ────────────────────────────────────────────
// Agent2API 的 provider 插件是 wasm32 模块，ABI 极小（实测 zcode 0.1.4）：
//
//   import  agent2api.call(ptr,len) -> i32   宿主处理一次 JSON-RPC，返回应答长度
//   import  agent2api.read(dst,cap) -> i32   插件把暂存的应答取走
//   export  memory / a2a_abi_version / a2a_alloc / a2a_call / a2a_message_limit
//
// 一次调用：a2a_alloc → 写入 {"method","params"} → a2a_call → 读 packed(ptr,len)。
// 插件在 a2a_call 内部同步地反向请求宿主（account.get / http.open …）。
//
// ── 同步 import 怎么接异步宿主 ──────────────────────────────────
// WebAssembly 的 import 必须是同步函数，而宿主方法（HTTP、磁盘）是异步的。
// 这里用「Worker + SharedArrayBuffer + Atomics」把两者接起来：
//
//   Worker（跑 wasm）             主线程（异步宿主）
//   ─────────────────            ──────────────────
//   a2a_call()
//     └ agent2api.call()
//         postMessage(req)  ──►  收到 req，await 处理
//         Atomics.wait() 阻塞      写结果进 SAB
//         ◄── Atomics.notify ──  设置 ready 标志
//         读 SAB，返回长度
//
// 主线程事件循环照常跑（HTTP 服务不阻塞），Worker 侧同步等待，语义正确。
//
// ── 能力边界（刻意）─────────────────────────────────────────────
// 实现核心子集：账号 / 模型 / 对话（conversation + 流式分片）/ 额度 / 签到 /
// 登录 / HTTP / 存储 / 设置 / 状态 / 时钟 / 随机数 / 日志。以下能力**不实现**，
// 调用即返回 unsupported：
//   desktop.credentials.*  读本机客户端凭据
//   desktop.launch.*       拉起桌面程序
//   verification.lease.*   验证码租约
//   protocol.request       一次性协议转换（流式走 protocol.open/push/close）
//   images.* / resources.* / tasks.* / websocket.*
// 这是安全边界：插件不能读本机凭据、不能起进程。

import http from "node:http"
import https from "node:https"
import dns from "node:dns/promises"
import net from "node:net"
import { createHash, generateKeyPairSync, randomBytes, randomUUID } from "node:crypto"
import { existsSync, mkdirSync, readFileSync, writeFileSync, readdirSync, statSync } from "node:fs"
import { dirname, join, resolve, sep } from "node:path"
import { Worker, isMainThread, parentPort, workerData } from "node:worker_threads"

const HOST_VERSION = "1.0.0"
const BODY_LIMIT = 32 * 1024 * 1024
// 与官方 ABI 一致：单条消息上限 128 MiB，但宿主实际只放行 16 MiB，
// 避免插件用超大 JSON 把内存打满。
const MESSAGE_LIMIT = 16 * 1024 * 1024
// 单次插件调用的期限。超过后必须真正杀掉 worker 再重拉：只 reject Promise
// 会让 wasm 继续跑、继续占着账号锁，后续调用全部排队直到 Python 先超时。
const INVOKE_TIMEOUT_MS = 60_000
// 对话是长任务：插件要等待上游完整响应/流式输出，不能用普通调用的 60s 期限。
// 官方宿主给 conversation 的期限是一小时；这里留同样的量级，且 Python 代理
// 会在等待首帧期间收到 SSE 保活注释，不会被 180s 空闲超时误杀。
const CONVERSATION_TIMEOUT_MS = 60 * 60_000
const CONVERSATION_HTTP_TIMEOUT_MS = 15 * 60_000
// 插件流式分片直接写给下游，不落数组；上限防止单个坏插件无限输出。
const STREAM_BYTE_LIMIT = 64 * 1024 * 1024
const STREAM_KEEPALIVE_MS = 15_000
// Worker 等待一次宿主应答的上限（HTTP 默认 25s，留出锁等待余量）。
const HOSTCALL_TIMEOUT_MS = 75_000
// 插件没显式传 timeout_ms 时的上游请求期限。Agent2Providers 的 Rust 版本
// 对签到/额度都按 20s 设计，这里取相近值，避免一次慢慢不回的上游请求把
// 整次插件调用拖满 60s。
const DEFAULT_HTTP_TIMEOUT_MS = 25_000

function log(...parts) {
  const line = parts.map((p) => (typeof p === "string" ? p : JSON.stringify(p))).join(" ")
  process.stderr.write(`[wasm-host] ${line}\n`)
}

function readJSON(path, fallback) {
  try { return JSON.parse(readFileSync(path, "utf8")) } catch { return fallback }
}

function writeJSON(path, payload) {
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, JSON.stringify(payload, null, 1), "utf8")
}

// ===========================================================================
// Worker 侧：跑 wasm，把 import 阻塞成同步等待
// ===========================================================================
// 用 workerData 判断而不是 isMainThread：ESM 的顶层语句顺序在 Worker 里
// 与主线程一致，但 Worker 实例化时 workerData 一定非空，主线程一定为空。
// 显式检查比依赖 isMainThread 更稳（后者在个别打包/入口场景会误判）。
const IN_WORKER = Boolean(workerData && workerData.wasmPath)
if (IN_WORKER) {
  runWorker()
}

function runWorker() {
  const { wasmPath, pluginId, sab } = workerData
  const ctl = new Int32Array(sab, 0, 4)      // [0]=phase [1]=replyLen [2]=seq [3]=reserved
  const data = new Uint8Array(sab, 32)       // 宿主 → 插件的应答缓冲
  const enc = new TextEncoder()
  let instance = null
  let pendingSeq = 0
  // 暂存最近一次宿主应答（官方语义：call 只回长度，read 才把字节拷进
  // 插件自己的缓冲）。不能在 call 里自己 a2a_alloc 写内存——那时插件正
  // 在 a2a_call 内部执行，二次分配会打乱它的栈/堆视图。
  let pendingReply = null

  function hostCall(ptr, len) {
    if (!Number.isInteger(ptr) || !Number.isInteger(len) || ptr < 0 || len < 0) {
      throw new Error("wasm 传入的宿主调用参数非法")
    }
    if (len > MESSAGE_LIMIT) throw new Error("wasm 请求过大")
    const raw = new Uint8Array(instance.exports.memory.buffer, ptr, len)
    let text = ""
    try { text = new TextDecoder().decode(raw) } catch { text = "" }
    let req = null
    try { req = JSON.parse(text) } catch { req = null }
    if (!req || typeof req.method !== "string") {
      throw new Error("wasm 宿主调用不是合法 JSON-RPC")
    }
    const seq = ++pendingSeq
    Atomics.store(ctl, 0, 0)
    parentPort.postMessage({
      type: "hostcall", seq,
      // 插件通常不发 id（实测 zcode 0.1.4 的 account.get 就没有 id 字段）；
      // 保留 undefined 让宿主按「无关联 id」回信封，不要硬塞 0——
      // 协议里 id=0 是「通知，无应答」的保留值。
      id: req.id,
      method: req.method, params: req.params ?? null,
    })
    // 同步等待主线程处理完
    const deadline = Date.now() + HOSTCALL_TIMEOUT_MS
    for (;;) {
      const r = Atomics.wait(ctl, 0, 0, 200)
      if (Atomics.load(ctl, 0) !== 0) break
      if (r === "not-equal") break
      if (Date.now() > deadline) throw new Error("宿主调用超时")
    }
    const replyLen = Atomics.load(ctl, 1)
    Atomics.store(ctl, 0, 0)
    if (replyLen < 0 || replyLen > data.length) throw new Error("宿主应答长度非法")
    // 只在 Worker 侧留一份副本；等插件调 read 再写进它的内存
    pendingReply = data.slice(0, replyLen)
    Atomics.store(ctl, 2, seq)
    return replyLen
  }

  function hostRead(ptr, capacity) {
    // 官方语义：call 返回长度后，插件调 read 把「暂存的应答」拷进自己的缓冲。
    if (!Number.isInteger(ptr) || !Number.isInteger(capacity) || ptr < 0 || capacity < 0) {
      throw new Error("read 参数非法")
    }
    if (!pendingReply) return 0
    const replyLen = pendingReply.length
    if (capacity < replyLen) throw new Error("read 缓冲不足")
    new Uint8Array(instance.exports.memory.buffer, ptr, replyLen).set(pendingReply)
    pendingReply = null
    return replyLen
  }

  try {
    const mod = new WebAssembly.Module(readFileSync(wasmPath))
    // 只放行 ABI 规定的两个 import：其余一律拒绝装载
    for (const imp of WebAssembly.Module.imports(mod)) {
      if (imp.module !== "agent2api" || !["call", "read"].includes(imp.name)) {
        throw new Error(`插件导入了未授权的系统接口：${imp.module}.${imp.name}`)
      }
    }
    instance = new WebAssembly.Instance(mod, {
      agent2api: { call: hostCall, read: hostRead },
    })
    const abi = instance.exports.a2a_abi_version()
    if (abi !== 1) throw new Error(`插件 ABI ${abi} 不受支持（需要 1）`)
    parentPort.postMessage({ type: "ready", abi })
  } catch (e) {
    parentPort.postMessage({ type: "failed", error: String(e?.message ?? e) })
    return
  }

  function invoke(method, params) {
    const payload = enc.encode(JSON.stringify({ method, params: params ?? {} }))
    if (payload.length > MESSAGE_LIMIT) throw new Error("调用参数过大")
    const ptr = Number(instance.exports.a2a_alloc(payload.length))
    if (!Number.isInteger(ptr) || ptr < 0) throw new Error("wasm 分配请求缓冲失败")
    new Uint8Array(instance.exports.memory.buffer, ptr, payload.length).set(payload)
    const packed = instance.exports.a2a_call(ptr, payload.length)
    const outPtr = Number(packed & 0xffffffffn)
    const outLen = Number(packed >> 32n)
    if (!Number.isInteger(outPtr) || !Number.isInteger(outLen)) throw new Error("wasm 返回地址非法")
    if (outLen > MESSAGE_LIMIT) throw new Error("插件应答过大")
    const bytes = new Uint8Array(instance.exports.memory.buffer, outPtr, outLen)
    let reply
    try { reply = JSON.parse(new TextDecoder().decode(bytes)) } catch {
      throw new Error("插件应答不是合法 JSON")
    }
    return reply
  }

  parentPort.on("message", (msg) => {
    if (msg?.type !== "invoke") return
    let reply
    try {
      reply = { ok: true, value: invoke(msg.method, msg.params) }
    } catch (e) {
      reply = { ok: false, error: String(e?.message ?? e) }
    }
    parentPort.postMessage({ type: "result", id: msg.id, ...reply })
  })
  return
}

// ===========================================================================
// 主线程：插件注册表 + 异步宿主方法 + HTTP 网关
// ===========================================================================
// 用 if/else 而不是「Worker 分支 return」：ESM 顶层的 return 只退出
// runWorker()，后面的主线程代码仍会继续执行（Worker 里也会打印 usage 并
// 试图监听端口）。这里显式分成两个互斥分支。
let server = null

if (!IN_WORKER) {
  server = await startMain()
}

async function startMain() {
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

const state = {
  plugins: new Map(),        // provider -> PluginRuntime
  flows: new Map(),          // login flowId -> record
  startedAt: Date.now(),
}

// ---------------------------------------------------------------------------
// 账号存储（与 magpie 的 auth.json 同构：provider -> account -> secret）
// ---------------------------------------------------------------------------
let accountStore = readJSON(config.accountsPath, {})
if (!accountStore || typeof accountStore !== "object" || Array.isArray(accountStore)) {
  accountStore = {}
}

function saveAccounts() {
  try { writeJSON(config.accountsPath, accountStore) } catch (e) {
    log("保存账号失败", e?.message ?? String(e))
  }
}

function accountOf(provider, account) {
  const bucket = accountStore[provider]
  if (!bucket || typeof bucket !== "object") return null
  return bucket[account || "default"] ?? null
}

function putAccount(provider, account, secret, isPublic) {
  if (!accountStore[provider] || typeof accountStore[provider] !== "object") {
    accountStore[provider] = {}
  }
  accountStore[provider][account || "default"] = secret
  // 公开视图单独一层，避免和 provider 同名冲突（provider 名不可能以
  // 双下划线开头，见 pack.json 的 id 规则）。必须在 saveAccounts 之前写。
  if (isPublic !== undefined) {
    if (!accountStore[`__public__`] || typeof accountStore[`__public__`] !== "object") {
      accountStore[`__public__`] = {}
    }
    const view = accountStore[`__public__`]
    if (!view[provider] || typeof view[provider] !== "object") view[provider] = {}
    view[provider][account || "default"] = isPublic
  }
  saveAccounts()
}

function publicOf(provider, account) {
  const view = accountStore[`__public__`]
  return (view?.[provider] ?? {})[account || "default"] ?? null
}

// 账号级状态（state.get / state.compare_exchange），与凭证分开存。
//
// 形状必须对齐官方宿主：每条记录是
// ``{revision, schema, expires_at, value}``，读返回信封、写做比较再换。
// 插件侧的 serde 就按这个信封解析，返回裸值会直接报「状态快照格式无效」。
let stateStore = readJSON(config.statePath, {})
if (!stateStore || typeof stateStore !== "object" || Array.isArray(stateStore)) stateStore = {}

function saveState() {
  try { writeJSON(config.statePath, stateStore) } catch (e) {
    log("保存状态失败", e?.message ?? String(e))
  }
}

// 官方宿主的账号级目录缓存键（catalog.accounts.v1 用它存最近一次远程清单）
const CATALOG_NS = "host.catalog.v1"
const STATE_MAX_BYTES = 256 * 1024
const STATE_DEFAULT_TTL_MS = 900_000
let stateSequence = 0

/** 状态存储的键：provider + 完整命名空间（命名空间已含账号/作用域/key）。 */
function stateKey(provider, ns) {
  return `${provider}\0${ns || "default"}`
}

/** 取一条状态记录；过期视为不存在。 */
function stateEntry(provider, ns) {
  const entry = stateStore[stateKey(provider, ns)]
  if (!entry || typeof entry !== "object") return null
  const expires = Number(entry.expires_at) || 0
  if (expires > 0 && expires <= Date.now()) return null
  return entry
}

/**
 * 官方 ``state.get`` 的应答信封。
 *
 * - 有记录：``{revision, schema, value, compatible, expires_at}``
 * - 无记录：``{revision: 0, schema, value: null, compatible: true}``
 *
 * ``compatible`` 表示记录里的 schema 与插件本次声明的 schema 是否一致；
 * 插件据此决定是丢弃旧快照还是复用。
 */
function stateView(entry, schema) {
  if (!entry) return { revision: 0, schema, value: null, compatible: true }
  return {
    revision: Number(entry.revision) || 0,
    schema: Number(entry.schema) || schema,
    value: entry.value ?? null,
    compatible: (Number(entry.schema) || schema) === schema,
    expires_at: Number(entry.expires_at) || 0,
  }
}

/**
 * 解析一次 ``state.*`` 调用的命名空间。
 *
 * 官方参数是 ``{key, schema, scope, conversation?}``——**不是** ``namespace``：
 * 之前按 ``params.namespace`` 取值，插件传的是 ``key``，于是所有状态键都塌缩
 * 成 ``default`` 命名空间，模型目录缓存/登录态互相覆盖。
 *
 * ``scope``：
 * - ``account``（默认）：当前账号；
 * - ``conversation``：当前账号 + 会话标识；
 * - ``login``：登录流程（没有 flow 时退回账号级，避免登录态写不进去）。
 */
function stateNamespace(plugin, params) {
  const key = String(params?.key ?? "").trim()
  if (!key) throw new WireError("缺少状态键", "bad_params")
  if (key.length > 128 || key.includes("\0")) {
    throw new WireError("状态键非法", "bad_params")
  }
  const scope = String(params?.scope ?? "account").trim() || "account"
  const account = accountOfInvocation(plugin, params)
  if (scope === "conversation") {
    const conversation = String(params?.conversation ?? "").trim()
    return `conversation\0${account}\0${conversation || "default"}\0${key}`
  }
  if (scope === "login") {
    const flow = String(plugin?.currentFlow ?? "").trim()
    return flow
      ? `login\0${flow}\0${key}`
      : `account\0${account}\0${key}`
  }
  if (scope !== "account") {
    throw new WireError("状态范围只能是 login / conversation / account", "bad_params")
  }
  return `account\0${account}\0${key}`
}

function stateCompareExchange(provider, ns, params, schema) {
  const expect = Number(params?.revision ?? 0)
  const entry = stateEntry(provider, ns)
  const revision = entry ? Number(entry.revision) || 0 : 0
  // 读到的版本与插件提交的不一致 → 说明别处改过，让插件重读后重试
  if (revision !== expect) return { updated: false, revision }
  const value = params?.value ?? null
  const bytes = Buffer.byteLength(JSON.stringify(value ?? null), "utf8")
  if (bytes > STATE_MAX_BYTES) {
    throw new WireError("插件状态超过大小限制", "plugin_resource_limit")
  }
  const ttl = Math.min(Math.max(Number(params?.ttl_ms) || STATE_DEFAULT_TTL_MS, 1000),
    STATE_DEFAULT_TTL_MS)
  stateSequence += 1
  stateStore[stateKey(provider, ns)] = {
    revision: stateSequence,
    schema,
    expires_at: Date.now() + ttl,
    value,
  }
  saveState()
  return { updated: true, revision: stateSequence }
}

// provider 级设置（settings.get / settings.set）
let settingsStore = readJSON(config.settingsPath, {})
if (!settingsStore || typeof settingsStore !== "object" || Array.isArray(settingsStore)) {
  settingsStore = {}
}

function saveSettings() {
  try { writeJSON(config.settingsPath, settingsStore) } catch (e) {
    log("保存设置失败", e?.message ?? String(e))
  }
}

// 台账（store.ledger_get / put）
let ledgerStore = readJSON(config.ledgerPath, {})
if (!ledgerStore || typeof ledgerStore !== "object" || Array.isArray(ledgerStore)) {
  ledgerStore = {}
}

// 短时会话（session.*）：只活在进程内，登录流程结束即过期，不落盘。
const sessionStore = {}

function saveLedger() {
  try { writeJSON(config.ledgerPath, ledgerStore) } catch (e) {
    log("保存台账失败", e?.message ?? String(e))
  }
}

// ---------------------------------------------------------------------------
// HTTP 句柄（http.open / read / close）
// ---------------------------------------------------------------------------
const httpHandles = new Map()

// 账号锁（lock.acquire / lock.release）：key → 队尾 promise；id → 释放器
const locks = new Map()
const lockOwners = new Map()

/** 释放一把锁；幂等（重复释放/未知 id 不报错）。 */
function releaseLock(id) {
  const owner = lockOwners.get(String(id ?? ""))
  if (!owner) return false
  lockOwners.delete(String(id ?? ""))
  if (owner.call) owner.call.locks.delete(String(id ?? ""))
  owner.releaseFn()
  return true
}

/** 调用结束/超时/worker 退出时，兜底释放该次调用仍持有的锁。 */
function releaseLocksOf(call) {
  if (!call) return
  for (const id of [...call.locks]) releaseLock(id)
  call.locks.clear()
}

// 官方宿主校验的是**完整 origin**（``https://zcode.z.ai``），不是裸 hostname：
// manifest 的 ``wasm.json.origins`` 声明成 URL，拿 ``parsed.hostname`` 去比会
// 让**每一个**请求都被判「未声明该域名」——插件因此永远拿不到上游数据。
// 这里按官方口径：https、无 userinfo、无 fragment、origin 完全相等才放行；
// 另外保留 ``*.example.com`` 通配作为社区包的兼容扩展。
function originAllowed(plugin, url) {
  let parsed
  try { parsed = new URL(url) } catch { return false }
  if (parsed.protocol !== "https:") return false
  if (parsed.username || parsed.password) return false
  if (parsed.hash) return false
  const declared = plugin.origins || []
  if (!declared.length) return false
  const origin = parsed.origin.toLowerCase()
  const host = parsed.hostname.toLowerCase()
  for (const rule of declared) {
    const r = String(rule || "").trim()
    if (!r) continue
    const low = r.toLowerCase()
    if (low === origin) return true
    // 兼容把 origin 写成裸 hostname / 通配的社区包
    if (!low.includes("://") && low === host) return true
    if (low.startsWith("*.") && host.endsWith(low.slice(1))) return true
  }
  return false
}

// ---------------------------------------------------------------------------
// 账号委托来源（http.account-origin.v1）
// ---------------------------------------------------------------------------
// 有些 provider 的网关地址按账号下发（如 OfficeAce 的 <id>.officeace...），
// 不能写进 wasm.json.origins 的静态白名单。插件只声明「来源字段 + 基础路径
// + 域名后缀 + 精确方法/路径」；目标 URL 必须由宿主从当前账号的 secret 里
// 取字段拼出来，插件永远不能自己指定地址，也不能借这个入口访问别的账号。
function isOriginIdentifier(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 128
    && /^[A-Za-z0-9_-]+$/.test(value)
    && !["__proto__", "prototype", "constructor"].includes(value)
}

function isOriginPath(value) {
  if (typeof value !== "string" || !value.startsWith("/") || value.length > 512) return false
  if (value !== "/" && value.endsWith("/")) return false
  if (!/^[A-Za-z0-9/_.~-]+$/.test(value)) return false
  if (value === "/") return true
  return value.slice(1).split("/").every((part) => part && part !== "." && part !== "..")
}

/** 读取并校验 wasm.json 的 account_origin 声明；不合法时按未声明处理。 */
function accountOriginDeclaration(plugin) {
  const raw = plugin?.accountOrigin
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null
  const secretField = String(raw.secret_field ?? raw.secretField ?? "").trim()
  const basePath = String(raw.base_path ?? raw.basePath ?? "").trim()
  let hostSuffix = String(raw.host_suffix ?? raw.hostSuffix ?? "").trim().toLowerCase()
  if (hostSuffix && !hostSuffix.startsWith(".")) hostSuffix = "." + hostSuffix
  const labels = hostSuffix.replace(/^\./, "").split(".")
  if (!isOriginIdentifier(secretField) || !isOriginPath(basePath) || !hostSuffix
      || hostSuffix.length > 253 || labels.length < 4
      || labels.some((label) => !label || label.length > 63 || label.startsWith("-")
        || label.endsWith("-") || !/^[a-z0-9-]+$/.test(label))
      || !/^[a-z]{2,}$/.test(labels[labels.length - 1])
      || ["local", "localhost", "internal", "invalid", "test", "example", "onion"]
        .includes(labels[labels.length - 1])) {
    return null
  }
  const routes = Array.isArray(raw.routes) ? raw.routes : []
  if (!routes.length || routes.length > 16) return null
  const seen = new Set()
  const normalized = []
  for (const route of routes) {
    if (!route || typeof route !== "object") return null
    const method = String(route.method ?? "").trim().toUpperCase()
    const path = String(route.path ?? "").trim()
    if (!["GET", "POST"].includes(method) || !isOriginPath(path)) return null
    const key = `${method} ${path}`
    if (seen.has(key)) return null
    seen.add(key)
    normalized.push({ method, path })
  }
  return { secretField, basePath, hostSuffix, routes: normalized }
}

/** 公网地址判定：阻止账号来源字段把宿主引到本机、私网或保留地址。 */
function isPublicAddress(value) {
  const ip = String(value || "")
  const family = net.isIP(ip)
  if (family === 4) {
    const [a, b, c] = ip.split(".").map(Number)
    if (!(a >= 1 && a < 224)) return false
    if (a === 10 || a === 127) return false
    if (a === 169 && b === 254) return false
    if (a === 172 && b >= 16 && b <= 31) return false
    if (a === 192 && b === 168) return false
    if (a === 100 && b >= 64 && b <= 127) return false
    if (a === 198 && (b === 18 || b === 19)) return false
    if (a === 192 && b === 0 && c === 0) return false
    if (a === 192 && b === 0 && c === 2) return false
    if (a === 192 && b === 88 && c === 99) return false
    if (a === 198 && b === 51 && c === 100) return false
    if (a === 203 && b === 0 && c === 113) return false
    return true
  }
  if (family === 6) {
    const lower = ip.toLowerCase()
    const mapped = lower.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/)
    if (mapped) return isPublicAddress(mapped[1])
    if (lower === "::" || lower === "::1") return false
    if (/^f[cd][0-9a-f]{2}:/.test(lower)) return false
    if (/^fe[89ab][0-9a-f]:/.test(lower)) return false
    if (/^ff[0-9a-f]{2}:/.test(lower)) return false
    if (/^2001:0?db8:/.test(lower)) return false
    return true
  }
  return false
}

/** 从当前账号 secret 取来源字段，恢复官方规范化并校验域名/端口/路径。 */
function accountOriginBase(declaration, secret) {
  const raw = secret && typeof secret === "object" ? secret[declaration.secretField] : ""
  if (typeof raw !== "string" || !raw.trim()) {
    throw new WireError("当前账号缺少服务器来源，请重新登录或导入账号",
      "account_origin_authorization_required")
  }
  const text = raw.trim()
  if (text.length > 2048 || text.includes("\\") || /\s/.test(text)
      || /[\u0000-\u001f\u007f]/.test(text)) {
    throw new WireError("账号服务器来源格式无效", "origin_invalid")
  }
  // 与官方宿主一致的 OfficeAce 存量兼容：裸主机或尾斜线补固定 /v2。
  const compat = declaration.secretField === "baseUrl" && declaration.basePath === "/v2"
    && declaration.hostSuffix === ".officeace.cn-southwest-2.huaweicloud-agentarts.com"
  const trimmed = text.replace(/\/+$/, "")
  const candidate = compat ? (trimmed.endsWith("/v2") ? trimmed : trimmed + "/v2") : text
  let url
  try { url = new URL(candidate) } catch {
    throw new WireError("账号服务器来源格式无效", "origin_invalid")
  }
  const host = String(url.hostname || "").toLowerCase()
  if (url.protocol !== "https:" || (url.port && url.port !== "443")
      || url.username || url.password || url.search || url.hash
      || url.pathname !== declaration.basePath
      || !host.endsWith(declaration.hostSuffix)
      || host.length <= declaration.hostSuffix.length) {
    throw new WireError("当前账号服务器来源不符合已授权的域名、端口或基础路径",
      "origin_forbidden")
  }
  return url
}

/** 已解析并校验过的 IP 直接喂给 TLS 连接，避免 DNS 二次解析被重绑定。 */
function pinnedHttpsRequest(url, method, headers, body, timeoutMs, addresses) {
  return new Promise((resolve, reject) => {
    let settled = false
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      fn(value)
    }
    const outgoing = {}
    for (const [name, value] of Object.entries(headers)) outgoing[name] = value
    // 这里用 Node 的 https，核心不会自动解压；显式要求原样（identity），
    // 避免上游回 gzip 时把压缩字节交给插件按 JSON 解析。
    if (!Object.keys(outgoing).some((name) => name.toLowerCase() === "accept-encoding")) {
      outgoing["accept-encoding"] = "identity"
    }
    if (body !== undefined && body !== null
        && !Object.keys(outgoing).some((name) => name.toLowerCase() === "content-length")) {
      outgoing["content-length"] = String(body.length)
    }
    const lookup = (hostname, options, callback) => {
      const family = typeof options === "number" ? options : Number(options?.family) || 0
      const wantAll = typeof options === "object" && Boolean(options?.all)
      const candidates = family
        ? addresses.filter((item) => item.family === family
          || (family === 4 ? net.isIPv4(item.address) : net.isIPv6(item.address)))
        : addresses
      const list = candidates.length ? candidates : addresses
      if (!list.length) return callback(new Error("账号服务器没有可用地址"))
      if (wantAll) return callback(null, list)
      return callback(null, list[0].address, list[0].family)
    }
    const req = https.request({
      method,
      hostname: url.hostname,
      port: 443,
      path: url.pathname + url.search,
      headers: outgoing,
      lookup,
      servername: url.hostname,
      timeout: timeoutMs,
      rejectUnauthorized: true,
    }, (res) => {
      const chunks = []
      res.on("data", (chunk) => chunks.push(chunk))
      res.on("end", () => {
        const respHeaders = {}
        const headersRaw = []
        for (const [name, value] of Object.entries(res.headers)) {
          if (name === "content-encoding") continue
          if (Array.isArray(value)) {
            for (const item of value) headersRaw.push([name, String(item)])
            respHeaders[name] = value.join(", ")
          } else if (value != null) {
            respHeaders[name] = String(value)
            headersRaw.push([name, String(value)])
          }
        }
        finish(resolve, {
          status: res.statusCode || 0,
          headers: respHeaders,
          headersRaw,
          buffer: Buffer.concat(chunks),
        })
      })
      res.on("error", (error) => finish(reject,
        new WireError(`上游请求失败：${error?.message ?? error}`, "upstream_error")))
    })
    req.on("timeout", () => req.destroy(new WireError("上游请求超时", "timeout")))
    req.on("error", (error) => finish(reject, error instanceof WireError
      ? error : new WireError(`上游请求失败：${error?.message ?? error}`, "upstream_error")))
    if (body !== undefined && body !== null) req.write(body)
    req.end()
  })
}

async function httpOpenAccount(plugin, params) {
  const declaration = accountOriginDeclaration(plugin)
  if (!declaration) throw new WireError("插件未声明账号服务器来源", "forbidden")
  const allowed = new Set(["method", "path", "headers", "body", "timeout_ms"])
  if (!params || typeof params !== "object" || Array.isArray(params)
      || Object.keys(params).some((key) => !allowed.has(key))) {
    throw new WireError(
      "账号来源请求仅接受 method、path、headers、可选正文和 timeout_ms", "bad_params")
  }
  const method = String(params.method ?? "").toUpperCase()
  if (!["GET", "POST"].includes(method)) {
    throw new WireError("账号来源请求方法无效", "bad_params")
  }
  if (plugin.currentMethod === "usage.query" && method !== "GET") {
    throw new WireError("余额查询仅允许账号服务器的只读请求", "forbidden")
  }
  const requestPath = String(params.path ?? "")
  if (!isOriginPath(requestPath)) {
    throw new WireError("账号来源请求路径无效", "bad_params")
  }
  if (!declaration.routes.some((route) => route.method === method
      && route.path === requestPath)) {
    throw new WireError("账号来源请求的方法或路径不在已授权清单中", "forbidden")
  }
  const headers = params.headers ?? {}
  if (!headers || typeof headers !== "object" || Array.isArray(headers)
      || Object.keys(headers).length > 128) {
    throw new WireError("账号来源请求头格式无效", "bad_params")
  }
  const safeHeaders = {}
  for (const [name, value] of Object.entries(headers)) {
    if (typeof value !== "string") {
      throw new WireError("账号来源请求头格式无效", "bad_params")
    }
    try {
      http.validateHeaderName(name)
      http.validateHeaderValue(name, value)
    } catch {
      throw new WireError("账号来源请求头格式无效", "bad_params")
    }
    safeHeaders[name] = value
  }
  let body
  if (params.body !== undefined && params.body !== null) {
    if (typeof params.body !== "string" || params.body.length > MESSAGE_LIMIT) {
      throw new WireError("账号来源请求正文无效", "bad_params")
    }
    body = decodeBodyB64(params.body)
  }
  const account = String(plugin.currentAccount ?? "").trim() || "default"
  const secret = accountOf(plugin.provider, account)
  const base = accountOriginBase(declaration, secret)
  const target = new URL(base.href)
  target.pathname = requestPath
  target.search = ""
  target.hash = ""
  let addresses
  try {
    addresses = await dns.lookup(target.hostname, { all: true, verbatim: true })
  } catch {
    throw new WireError("账号服务器域名解析失败", "origin_forbidden")
  }
  if (!addresses.length || addresses.length > 64
      || addresses.some((item) => !isPublicAddress(item.address))) {
    throw new WireError("账号服务器域名包含本机、私网或保留地址，已停止连接",
      "origin_forbidden")
  }
  const timeoutMs = Math.min(
    Math.max(Number(params.timeout_ms)
      || (plugin.currentMethod === "conversation"
        ? CONVERSATION_HTTP_TIMEOUT_MS : DEFAULT_HTTP_TIMEOUT_MS), 1), CONVERSATION_HTTP_TIMEOUT_MS)
  const reply = await pinnedHttpsRequest(
    target, method, safeHeaders, body, timeoutMs, addresses)
  const id = "h-" + randomUUID()
  httpHandles.set(id, { buf: reply.buffer, offset: 0 })
  return {
    id,
    status: reply.status,
    headers: reply.headers,
    headers_raw: reply.headersRaw,
    length: reply.buffer.length,
    url: target.href,
  }
}

// ABI 的请求体是 base64（与应答侧 http.read 对称）。合法 base64 才解码；
// 解不出原文的（社区包直接给纯文本）按原文放行。
function decodeBodyB64(text) {
  const raw = String(text ?? "")
  if (!raw) return ""
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(raw) || raw.length % 4 === 1) return raw
  try {
    const buf = Buffer.from(raw, "base64")
    if (buf.toString("base64").replace(/=+$/, "") === raw.replace(/=+$/, "")) return buf
  } catch { /* 落到原文 */ }
  return raw
}

async function httpOpen(plugin, params) {
  const url = String(params?.url ?? "").trim()
  const method = String(params?.method ?? "GET").toUpperCase()
  if (!url) throw new WireError("缺少请求地址", "bad_params")
  if (!originAllowed(plugin, url)) {
    throw new WireError(`插件未声明该域名：${(() => { try { return new URL(url).hostname } catch { return url } })()}`,
      "forbidden")
  }
  const headers = {}
  for (const [k, v] of Object.entries(params?.headers ?? {})) {
    if (typeof v === "string") headers[k] = v
  }
  let body
  if (params?.body != null) {
    if (typeof params.body !== "string") {
      body = JSON.stringify(params.body)
    } else {
      // ABI 的字节一律走 base64（应答侧 http.read 就是 base64）。官方宿主同样
      // 对请求体解码；发原文会让所有 POST 带上 "eyJwcm92aWRlciI6..." 这种
      // base64 串去上游——表现为「Invalid request parameters」，登录/额度
      // 这类写请求全失败。纯文本体（不是合法 base64）按原文放行，兼容社区包。
      body = decodeBodyB64(params.body)
    }
  }
  const timeoutMs = Number(params?.timeout_ms) > 0
    ? Number(params.timeout_ms)
    : (plugin.currentMethod === "conversation"
      ? CONVERSATION_HTTP_TIMEOUT_MS : DEFAULT_HTTP_TIMEOUT_MS)
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const resp = await fetch(url, {
      method, headers, body, signal: controller.signal,
      redirect: "manual",
    })
    const id = "h-" + randomUUID()
    const buf = Buffer.from(await resp.arrayBuffer())
    const respHeaders = {}
    const headersRaw = []
    resp.headers.forEach((v, k) => {
      // Node 的 fetch 已经把 gzip/br 解开了；再把 content-encoding 原样交给
      // 插件，插件会二次解压（表现为「业务码未返回」这种解析失败）。长度同理。
      if (k === "content-encoding" || k === "content-length") return
      respHeaders[k] = v
      headersRaw.push([k, v])
    })
    httpHandles.set(id, { buf, offset: 0 })
    return {
      result: {
        id,
        status: resp.status,
        headers: respHeaders,
        // 官方 SDK 优先读扁平对列表（``headers_raw``），缺失时才回退到 map；
        // 多值头（Set-Cookie）只能靠它完整带回。
        headers_raw: headersRaw,
        length: buf.length,
        url: resp.url || url,
      },
    }
  } catch (e) {
    if (e?.name === "AbortError") throw new WireError("上游请求超时", "timeout")
    throw new WireError(`上游请求失败：${e?.message ?? String(e)}`, "upstream_error")
  } finally {
    clearTimeout(timer)
  }
}

function httpRead(params) {
  const id = String(params?.id ?? "")
  const handle = httpHandles.get(id)
  if (!handle) throw new WireError("HTTP 句柄不存在或已关闭", "not_found")
  // 契约（wasm/sdk/src/http.rs）：`done=true` 时插件**直接丢弃 data** 并结束读取。
  // 所以「最后一块正文」必须配 done=false，再单独回一次空 data + done=true，
  // 否则插件读到的是空 body（zcode 登录会报「业务码未返回」）。
  const remaining = handle.buf.length - handle.offset
  if (remaining <= 0) {
    return { result: { data: "", done: true } }
  }
  const max = Math.min(Number(params?.max_bytes) || 64 * 1024, 1024 * 1024)
  const slice = handle.buf.subarray(handle.offset, handle.offset + max)
  handle.offset += slice.length
  return {
    result: {
      data: slice.toString("base64"),
      done: false,
    },
  }
}

function httpClose(params) {
  const id = String(params?.id ?? "")
  httpHandles.delete(id)
  return { result: null }
}

// ---------------------------------------------------------------------------
// 错误类型（与官方 WireError 形状一致）
// ---------------------------------------------------------------------------
class WireError extends Error {
  constructor(message, code = "internal", status = 0) {
    super(message)
    this.code = code
    this.status = status
  }
  toWire() {
    const out = { code: this.code, message: this.message }
    if (this.status) out.status = this.status
    return out
  }
}

function unsupported(what) {
  return new WireError(`宿主未实现该能力：${what}`, "unsupported")
}

// ---------------------------------------------------------------------------
// 宿主方法表
// ---------------------------------------------------------------------------
// 官方宿主有一个「本次调用的当前账号」上下文：插件内部发起的宿主调用
// （account.get / state.get / ledger.get / catalog.get / lock.acquire）**不传
// account**，宿主用当前调用的账号去解析。少了这层上下文，多账号下每个账号的
// 额度/签到都会读到 ``default``——数据全错且不会报错。
//
// 这里给 PluginRuntime 挂一个 currentAccount，invoke 时按顶层参数设置，
// 下面的 ``accountOfInvocation`` 统一取值，任何账号级方法都不再硬编码 default。
function accountOfInvocation(plugin, params) {
  const explicit = String(params?.account ?? "").trim()
  if (explicit) return explicit
  return String(plugin?.currentAccount ?? "").trim() || "default"
}

// ---------------------------------------------------------------------------
// 托管网页登录（managed login）
// ---------------------------------------------------------------------------
// 官方 SDK 的 ``sdk::login::managed`` 把「授权页 / 回环监听 / PKCE / 一次换码」
// 全部委托给宿主（插件里只留步骤校验与账号形状校验）。协议分两层：
//
//   通用层
//     login.context          本次 ``login.*`` 调用对应的托管上下文
//     login.step.publish     把「当前步骤」发布给前端（标题 / 授权页 / 验证码）
//     login.input.take       由主程序投递的一次性输入
//     login.loopback.*       宿主管理的回环回调租约
//   provider 适配层（约定名 ``login.<provider>.<动作>``）
//     login.trae.context.prepare  PKCE + 设备密钥 + 授权地址 + 回环监听
//     login.trae.exchange         用一次授权码换取真实凭据
//
// 关键约束来自插件源码，违反任何一条都只会得到 ``trae_managed_login_invalid``：
//   * ``flow`` 必须以 ``managed_`` 开头，仅 [A-Za-z0-9_-]，长度 16..256；
//   * ``interaction`` 同字符集，且不能等于 flow 或 leaseId；
//   * 发布出去的步骤对象字段集合必须**恰好**是插件校验的那 12 个键；
//     ``browser`` 里不能回带 ``leaseId``（插件传进来时会带，回包要求去掉）。
const MANAGED_TTL_MS = 15 * 60 * 1000

// Trae 国内 OAuth 的全部常量，逐项对应插件 ``endpoints.rs`` / ``oauth.rs``。
// 这些值属于**宿主**职责：插件把 PKCE、设备密钥与一次换码都委托给宿主。
const TRAE = {
  origin: "https://www.trae.cn",
  account: "https://api.trae.cn",
  exchangePath: "/trae/api/v3/oauth/ExchangeToken",
  profilePath: "/cloudide/api/v3/trae/GetUserInfo",
  ideVersion: "0.1.69",
  callbackPath: "/authorize",
  clientId: { solo: "en1oxy7wnw8j9n", cn: "ono9krqynydwx5" },
  platformCode: { solo: "SOLO_PC", cn: "IDE_PC" },
}

// 宿主实现了哪些 provider 的托管登录适配。表里有的 provider 才配「主程序分配
// flow + interaction」的完整信封（它的 login.start 会对字段集合作严格校验）。
const MANAGED_LOGIN_ADAPTERS = { trae: TRAE }

function b64url(bytes) {
  return Buffer.from(bytes).toString("base64url")
}

function randomHex(count) {
  return randomBytes(count).toString("hex")
}

function digestHex(text) {
  return createHash("sha256").update(text).digest("hex")
}

/** PEM 编码（64 列换行），与插件 ``device::pem`` 输出的形状一致。 */
function pem(label, der) {
  const body = Buffer.from(der).toString("base64").match(/.{1,64}/g).join("\n")
  return `-----BEGIN ${label}-----\n${body}\n-----END ${label}-----\n`
}

/**
 * 复刻插件 ``oauth::encode``：字母数字与 ``-_.~`` 原样，空格换 ``+``，其余
 * ``%XX``（大写）。**不是** URLSearchParams 编码——用标准编码会让 trae 授权页
 * 认不出 device id 这类字段。
 */
function traeEncode(value) {
  let out = ""
  for (const byte of Buffer.from(String(value), "utf8")) {
    const ch = String.fromCharCode(byte)
    if (/[A-Za-z0-9\-_.~]/.test(ch)) out += ch
    else if (ch === " ") out += "+"
    else out += "%" + byte.toString(16).toUpperCase().padStart(2, "0")
  }
  return out
}

/** 复刻 ``util::millis``：小于 1e11 的按秒，其余按毫秒；非法值返回 0。 */
function millisOf(value) {
  const num = typeof value === "number" ? value : Number(String(value ?? "").trim())
  if (!Number.isFinite(num) || num <= 0) return 0
  const ms = num < 100_000_000_000 ? num * 1000 : num
  return ms < 2 ** 53 ? Math.floor(ms) : 0
}

/** 取第一个非空文本字段（插件 ``util::text`` 的等价物）。 */
function textOf(value, keys) {
  for (const key of keys) {
    const raw = value?.[key]
    if (typeof raw === "string" && raw.trim()) return raw.trim()
  }
  return ""
}

/** 本次调用对应的托管流程记录；插件内部发起的 ``login.*`` 靠它取上下文。 */
function managedFlowOf(plugin) {
  const flow = String(plugin?.currentFlow ?? "").trim()
  if (!flow) return null
  return state.flows.get(flow) ?? null
}

function managedFlow(flow) {
  const record = state.flows.get(String(flow ?? "").trim())
  if (!record) throw new WireError("托管登录流程不存在或已结束", "not_found")
  return record
}

function managedStale() {
  return new WireError("托管登录步骤已失效，请重新发起", "stale_step")
}

/** 校验插件带来的 ``expected`` 是否仍是当前步骤，并返回流程记录。 */
function managedExpect(plugin, params) {
  const record = managedFlowOf(plugin)
  if (!record) throw new WireError("宿主托管登录上下文无效", "bad_context")
  if (String(params?.expected ?? "") !== record.interaction) throw managedStale()
  return record
}

function remainingOf(record) {
  return Math.max(0, Number(record.expiresAt) - Date.now())
}

function closeLoopback(record) {
  const server = record?.loopback
  if (server) {
    try { server.close() } catch {}
    record.loopback = null
  }
}

function pruneFlows() {
  const now = Date.now()
  for (const [flow, record] of state.flows) {
    if (Number(record.expiresAt) > now) continue
    closeLoopback(record)
    state.flows.delete(flow)
  }
}

/**
 * 登记一次托管登录。主程序在调用插件 ``login.start`` **之前**建好这条记录，
 * 并把 ``flow`` / ``interaction`` 一起交给插件——官方口径就是「流程标识由
 * 主程序分配」，插件不接受自己编的 flow。
 */
function openManagedFlow(body) {
  pruneFlows()
  const provider = String(body?.provider ?? "").trim()
  const flow = String(body?.flow ?? "").trim()
  const interaction = String(body?.interaction ?? "").trim()
  if (!state.plugins.get(provider)) {
    throw new WireError(`没有这个 provider：${provider}`, "not_found")
  }
  if (!/^[A-Za-z0-9_-]{16,256}$/.test(flow) || !flow.startsWith("managed_")) {
    throw new WireError("托管登录流程标识非法", "bad_params")
  }
  if (!/^[A-Za-z0-9_-]{16,256}$/.test(interaction) || interaction === flow) {
    throw new WireError("托管登录步骤标识非法", "bad_params")
  }
  const methodIndex = Number(body?.methodIndex ?? 0)
  const expiresAt = Number(body?.expiresAt) || Date.now() + MANAGED_TTL_MS
  if (expiresAt <= Date.now() || expiresAt - Date.now() > MANAGED_TTL_MS) {
    throw new WireError("托管登录有效期非法", "bad_params")
  }
  const adapter = MANAGED_LOGIN_ADAPTERS[provider]
  // 插件在 ``login.start`` 第一步就读 ``authorization_origins`` 并校验它恰好
  // 是它认可的那一个来源；所以登记时就要给对，不能等 prepare 再补。
  const requestedOrigins = Array.isArray(body?.authorizationOrigins)
    ? body.authorizationOrigins.filter((o) => typeof o === "string")
    : []
  const authorizationOrigins = requestedOrigins.length
    ? requestedOrigins
    : (adapter?.origin ? [adapter.origin] : [])
  const record = {
    provider, flow, interaction, methodIndex, expiresAt,
    variant: String(body?.variant ?? "solo").trim() || "solo",
    authorizationOrigins,
    code: "", input: null, step: null, account: null, exchanged: false,
    error: "", loopback: null,
  }
  state.flows.set(flow, record)
  return {
    flow, interaction, methodIndex, expiresAt,
    remainingMs: remainingOf(record),
  }
}

/** ``login.context``：插件用它读回主程序分配的流程信封。 */
function managedContext(plugin) {
  const record = managedFlowOf(plugin)
  if (!record) throw new WireError("宿主未登记本次托管登录", "bad_context")
  const remainingMs = remainingOf(record)
  if (remainingMs === 0) throw managedStale()
  return {
    provider: record.provider,
    flow: record.flow,
    methodIndex: record.methodIndex,
    interaction: record.interaction,
    expiresAt: record.expiresAt,
    remainingMs,
    authorizationOrigins: record.authorizationOrigins,
  }
}

/**
 * 起一个只监听回环的临时 HTTP 服务接收授权回调。
 *
 * 目的：授权页跳回 ``http://127.0.0.1:<port>/authorize?code=…`` 时自动取码，
 * 用户不必手抄。服务器部署时浏览器不在本机，这条走不通——插件声明的
 * ``manualCallback: true`` 允许用户粘贴完整回调链接兜底。
 */
function openTraeLoopback(record) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      let url
      try { url = new URL(req.url, "http://127.0.0.1") } catch { url = null }
      if (!url || url.pathname !== TRAE.callbackPath) {
        res.writeHead(404, { "content-type": "text/plain; charset=utf-8" })
        return res.end("not found")
      }
      const code = callbackCode(url.search)
      if (code) record.code = code
      // 只记「出现过哪些参数」，绝不把授权码本身写进日志。
      log(`[trae] 回调 ${record.flow} code=${code ? "ok" : "missing"} `
        + `params=${[...url.searchParams.keys()].join(",").slice(0, 200)}`)
      const ok = Boolean(code)
      res.writeHead(ok ? 200 : 400, { "content-type": "text/html; charset=utf-8" })
      res.end(ok
        ? "<html><meta charset=\"utf-8\"><body>授权已完成，可以关闭本页并返回应用。"
          + "</body></html>"
        : "<html><meta charset=\"utf-8\"><body>没有收到授权码。请回到授权页完成登录，"
          + "成功后浏览器会自动跳转回来（地址栏里应带 authCodeInfo）。"
          + "</body></html>")
    })
    server.on("error", reject)
    server.listen(0, "127.0.0.1", () => resolve(server))
  })
}

/**
 * 复刻插件 ``oauth::authorization``：query 顺序与逐项编码规则必须一致，
 * 否则 trae 授权页会把它判成非法来源。
 */
function traeAuthorizationUrl(record, callbackUrl) {
  const variant = record.variant === "cn" ? "cn" : "solo"
  const entries = [
    ["login_version", "1", false],
    ["auth_from", variant === "solo" ? "solo" : "trae", false],
    ["login_channel", "native_ide", false],
    ["plugin_version", "1.0.0", true],
    ["auth_type", "local", false],
    ["client_id", TRAE.clientId[variant], false],
    ["redirect", "0", false],
    ["login_trace_id", record.trace, true],
    // 原生把回调地址原样拼进 query（不转义）；照做，否则与插件口径不一致。
    ["auth_callback_url", callbackUrl, false],
    ["machine_id", record.machineId, true],
    ["device_id", record.deviceId, true],
    ["x_device_id", record.deviceId, true],
    ["x_machine_id", record.machineId, true],
    ["x_device_type", record.platform, true],
    ["x_env", "prod", true],
    ["x_app_version", TRAE.ideVersion, true],
    ["x_app_type", "trae", true],
    ["code_challenge", record.challenge, true],
    ["code_challenge_method", "S256", false],
  ]
  if (variant === "solo") entries.push(["hide_saas_login", "true", false])
  const query = entries
    .map(([key, value, encode]) => `${key}=${encode ? traeEncode(value) : value}`)
    .join("&")
  return `${TRAE.origin}/authorization?${query}`
}

/** ``login.trae.context.prepare``：一次性生成 PKCE 与设备密钥，登记回环回调。 */
async function prepareTrae(plugin, params) {
  const record = managedExpect(plugin, params)
  const variant = String(params?.variant ?? "").trim()
  if (variant !== "solo" && variant !== "cn") {
    throw new WireError("Trae 托管登录变体无效", "bad_variant")
  }
  const verifier = b64url(randomBytes(48))
  const keys = generateKeyPairSync("ec", { namedCurve: "prime256v1" })
  const devicePublicKey = pem("PUBLIC KEY", keys.publicKey.export({ type: "spki", format: "der" }))
  const devicePrivateKey = pem("PRIVATE KEY", keys.privateKey.export({ type: "pkcs8", format: "der" }))
  Object.assign(record, {
    variant,
    verifier,
    challenge: b64url(createHash("sha256").update(verifier).digest()),
    trace: randomUUID(),
    machineId: randomUUID(),
    deviceId: randomDeviceId(),
    platform: hostOsFamily(),
    device: { publicKey: devicePublicKey, privateKey: devicePrivateKey },
    leaseId: `lease_${randomHex(16)}`,
    authorizationOrigins: [TRAE.origin],
  })
  closeLoopback(record)
  record.loopback = await openTraeLoopback(record)
  record.callbackUrl = `http://127.0.0.1:${record.loopback.address().port}${TRAE.callbackPath}`
  record.authorizationUrl = traeAuthorizationUrl(record, record.callbackUrl)
  return {
    leaseId: record.leaseId,
    authorizationUrl: record.authorizationUrl,
    expiresAt: record.expiresAt,
  }
}

/** 16 位数字设备标识（插件 ``util::digits(16)``：跳过 >=250 的字节保证均匀）。 */
function randomDeviceId() {
  let out = ""
  while (out.length < 16) {
    for (const byte of randomBytes(32)) {
      if (byte < 250) {
        out += String(byte % 10)
        if (out.length === 16) return out
      }
    }
  }
  return ""
}

function hostPlatform() {
  if (process.platform === "win32") return "win"
  if (process.platform === "darwin") return "mac"
  if (process.platform === "linux") return "linux"
  return "other"
}

/** 插件 ``headers::platform`` 的 OS 族名（trae 的设备信息 ``OSInfo`` 用它）。 */
function hostOsFamily() {
  if (process.platform === "win32") return "windows"
  if (process.platform === "darwin") return "mac"
  if (process.platform === "linux") return "linux"
  return "other"
}

/** ``login.step.publish``：发布当前步骤；字段集合必须与插件的期望完全一致。 */
function publishStep(plugin, params) {
  const record = managedExpect(plugin, params)
  const captcha = params?.captcha ?? null
  const browser = params?.browser ?? null
  const step = {
    type: "managed",
    id: `step_${randomHex(16)}`,
    provider: record.provider,
    flow: record.flow,
    methodIndex: record.methodIndex,
    status: "ready",
    title: String(params?.title ?? "").slice(0, 256),
    message: String(params?.message ?? "").slice(0, 8192),
    fields: [],
    expiresAt: record.expiresAt,
    remainingMs: remainingOf(record),
    captcha,
    browser: browser
      ? {
        url: String(browser.url ?? ""),
        browserMode: String(browser.browserMode ?? "external"),
        manualCallback: Boolean(browser.manualCallback),
        callbackInput: String(browser.callbackInput ?? "url"),
      }
      : null,
  }
  record.step = step
  if (browser?.leaseId) record.leaseId = String(browser.leaseId)
  return step
}

/**
 * 回调里的授权码。
 *
 * 官方宿主认一组别名（``agent2api.exe`` 的字符串表：``authCode`` /
 * ``auth_code`` / ``AuthCode`` / ``Token`` / ``AuthorizationCode`` / ``Code``），
 * 并且支持把整份结果打包在 ``authCodeInfo``（``auth_code_info``）里当 JSON 传。
 *
 * Trae 的网页授权页正是后者：跳回地址形如
 * ``…/authorize?isRedirect=true&scope=…&authCodeInfo={"AuthCode":"…"}``。
 * 只认 ``?code=`` 会得到「回调链接里没有授权码」——之前的误报就出在这里。
 */
const CODE_PARAM_KEYS = ["code", "authCode", "auth_code", "AuthCode", "Token",
  "AuthorizationCode", "Code", "authorization_code", "authorizationCode"]
const CODE_INFO_KEYS = ["authCodeInfo", "auth_code_info", "AuthCodeInfo"]

/** 从任意值里递归取授权码：字符串若是 JSON 就继续拆，对象按别名顺序找。 */
function pickCode(value, depth = 0) {
  if (depth > 4 || value == null) return ""
  if (typeof value === "string") {
    const text = value.trim()
    if (!text) return ""
    if (text.startsWith("{")) {
      try { return pickCode(JSON.parse(text), depth + 1) } catch { return "" }
    }
    return text
  }
  if (typeof value !== "object") return ""
  if (Array.isArray(value)) {
    for (const item of value) {
      const hit = pickCode(item, depth + 1)
      if (hit) return hit
    }
    return ""
  }
  for (const key of CODE_PARAM_KEYS) {
    const hit = pickCode(value[key], depth + 1)
    if (hit) return hit
  }
  for (const key of CODE_INFO_KEYS) {
    const hit = pickCode(value[key], depth + 1)
    if (hit) return hit
  }
  return ""
}

/** 从 query 串（或完整回调链接、或 authCodeInfo JSON）里取授权码。 */
function callbackCode(query) {
  const params = new URLSearchParams(query)
  for (const key of CODE_INFO_KEYS) {
    const hit = pickCode(params.get(key))
    if (hit) return hit
  }
  for (const key of CODE_PARAM_KEYS) {
    const hit = pickCode(params.get(key))
    if (hit) return hit
  }
  return ""
}

/** 授权码可能以「完整链接 / query 串 / JSON」三种形态被用户粘进来。 */
function callbackCodeFromInput(raw) {
  const text = String(raw ?? "").trim()
  if (!text) return ""
  if (text.startsWith("{")) return pickCode(text)
  const query = text.includes("?") ? text.slice(text.indexOf("?") + 1) : text
  return callbackCode(query)
}

async function fetchJson(url, body, headers = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { accept: "application/json", "content-type": "application/json", ...headers },
    body: JSON.stringify(body),
  })
  const text = await resp.text()
  let payload = null
  try { payload = JSON.parse(text) } catch { payload = text.slice(0, 400) }
  return { status: resp.status, ok: resp.ok, payload }
}

function upstreamFailed(payload) {
  if (!payload || typeof payload !== "object") return true
  const code = payload.code ?? payload.providerCode ?? payload?.error?.code
  return code != null && code !== 0 && code !== "0"
}

function upstreamMessage(payload) {
  if (!payload || typeof payload !== "object") return ""
  return textOf(payload, ["message", "Message", "msg"])
    || textOf(payload.error ?? {}, ["message", "Message", "msg"])
}

/** 复刻插件 ``refresh::token_fields``：只认 Result/result，缺令牌即失败。 */
function traeTokenFields(payload) {
  for (const result of [payload?.Result, payload?.result]) {
    if (!result || typeof result !== "object") continue
    const token = textOf(result, ["Token", "token", "AccessToken", "accessToken"])
    if (!token) continue
    const fields = { accessToken: token }
    const refresh = textOf(result, ["RefreshToken", "refreshToken", "refresh_token"])
    if (refresh) fields.refreshToken = refresh
    let expiresAt = ["TokenExpireAt", "tokenExpireAt", "ExpiresAt", "expiresAt"]
      .map((key) => millisOf(result[key]))
      .find((value) => value > 0)
    if (!expiresAt) {
      const duration = ["TokenExpireDuration", "tokenExpireDuration", "ExpiresIn", "expiresIn"]
        .map((key) => Number(String(result[key] ?? "").trim()))
        .find((value) => Number.isFinite(value) && value > 0)
      if (duration) expiresAt = Date.now() + (duration > 1_000_000_000 ? duration : duration * 1000)
    }
    if (expiresAt) fields.expiresAt = expiresAt
    const clientId = textOf(result, ["ClientID", "clientId", "client_id"])
    if (clientId) fields.authClientId = clientId
    return fields
  }
  return null
}

/** 解析 JWT 的 ``exp``（秒）→ 毫秒；失败返回 0。 */
function jwtExpiry(token) {
  const payload = String(token ?? "").split(".")[1]
  if (!payload) return 0
  try {
    const claims = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"))
    return millisOf(claims?.exp)
  } catch {
    return 0
  }
}

/** 复刻插件 ``profile::fetch``：网页登录的 uid 只认本轮 GetUserInfo。 */
async function traeProfile(accessToken) {
  const reply = await fetchJson(`${TRAE.account}${TRAE.profilePath}`,
    { ReqSource: "IDE", IDEVersion: TRAE.ideVersion },
    { "user-agent": `Trae/${TRAE.ideVersion}`, "x-cloudide-token": accessToken })
  if (!reply.ok || upstreamFailed(reply.payload)) return null
  const data = reply.payload
  const source = [data?.Result, data?.result].find((v) => v && typeof v === "object") ?? data
  if (!source || typeof source !== "object") return null
  return {
    uid: textOf(source, ["UserID", "userId", "uid", "UID", "user_id"]),
    nickname: textOf(source, ["ScreenName", "screenName", "Nickname", "nickname",
      "Name", "name", "displayName"]),
    enterpriseId: textOf(source, ["EnterpriseID", "enterpriseId", "TenantID", "tenantId"]),
  }
}

/** ``login.trae.exchange``：用**一次**授权码换真实凭据，再补本轮账号资料。 */
async function exchangeTrae(plugin, params) {
  const record = managedExpect(plugin, params)
  try {
    return await exchangeTraeInner(record)
  } catch (e) {
    // 轮询侧要能看到失败原因；换码是一次性的，失败后只能重新发起。
    record.error = String(e?.message ?? e)
    closeLoopback(record)
    throw e
  }
}

async function exchangeTraeInner(record) {
  if (record.exchanged) {
    throw new WireError("本轮授权码已经兑换过一次，请重新发起登录", "code_spent")
  }
  const code = String(record.code ?? "").trim()
  if (!code) throw new WireError("尚未收到授权回调，请先完成授权或粘贴回调链接", "pending")
  record.exchanged = true
  record.code = ""
  const variant = record.variant === "cn" ? "cn" : "solo"
  const body = {
    ClientID: TRAE.clientId[variant],
    AuthCode: code,
    CodeVerifier: record.verifier,
    IDEVersion: TRAE.ideVersion,
    DeviceInfo: {
      DeviceID: record.deviceId,
      MachineID: record.machineId,
      PlatformCode: TRAE.platformCode[variant],
      DeviceType: "PC",
      DeviceName: "",
      DeviceModel: "",
      ClientVersion: TRAE.ideVersion,
      DevicePublicKey: record.device.publicKey,
      DeviceBrand: "",
      DeviceCPU: "",
      OSInfo: record.platform,
      OSVersion: "",
    },
  }
  const reply = await fetchJson(`${TRAE.account}${TRAE.exchangePath}`, body,
    { "user-agent": `Trae/${TRAE.ideVersion}` })
  if (!reply.ok || upstreamFailed(reply.payload)) {
    const message = upstreamMessage(reply.payload)
      || `Trae 授权码兑换失败（HTTP ${reply.status}）`
    throw new WireError(message, "code_exchange_failed")
  }
  const fields = traeTokenFields(reply.payload)
  if (!fields) throw new WireError("Trae 换证响应缺少有效访问令牌", "bad_upstream")
  fields.authClientId = fields.authClientId || TRAE.clientId[variant]
  const profile = await traeProfile(fields.accessToken)
  if (!profile?.uid) {
    // 插件明确要求「网页登录只接受本轮 GetUserInfo 的真实 UID」，不能拿
    // 回调字段或 unknown 占位糊过去。
    throw new WireError("Trae 本轮授权后的真实账号身份未确认，请重新发起登录",
      "trae_oauth_identity_unconfirmed")
  }
  const account = traeAccount(record, fields, profile)
  record.account = account
  closeLoopback(record)
  return { account }
}

/** 组装插件 ``account::view`` 同形的 public / secret（保持额度与刷新可用）。 */
function traeAccount(record, fields, profile) {
  const variant = record.variant === "cn" ? "cn" : "solo"
  const secret = {
    variant,
    accessToken: fields.accessToken,
    machineId: record.machineId,
    deviceId: record.deviceId,
    authClientId: fields.authClientId,
    devicePublicKey: record.device.publicKey,
    devicePrivateKey: record.device.privateKey,
    uid: profile.uid,
  }
  if (fields.refreshToken) secret.refreshToken = fields.refreshToken
  const expiresAt = fields.expiresAt || jwtExpiry(fields.accessToken)
  if (expiresAt) secret.expiresAt = expiresAt
  if (profile.nickname) secret.nickname = profile.nickname
  if (profile.enterpriseId) secret.enterpriseId = profile.enterpriseId
  const publicView = {
    name: profile.nickname || `Trae ${variant}`,
    uid: profile.uid,
    nickname: profile.nickname,
    enterpriseId: profile.enterpriseId,
    variant,
    tokenTail: fields.accessToken.slice(-4),
    hasRefreshToken: Boolean(fields.refreshToken),
    canRefresh: Boolean(fields.refreshToken),
    hasAccessToken: true,
    available: true,
    desktop: false,
  }
  if (expiresAt) {
    publicView.expiresAt = expiresAt
    publicView.expiresAtMs = expiresAt
  }
  return {
    identity: `trae-${variant}-${profile.uid}`,
    public: publicView,
    secret,
    desktop: false,
  }
}

// ---------------------------------------------------------------------------
// 协议转换（chat.stream.v1 的插件侧依赖）
// ---------------------------------------------------------------------------
// OfficeAce 的 chat::forward 用 SDK 的 ``protocol::Converter`` 把上游 SSE
// 变成可校验的事件；宿主负责 ``protocol.open/push/close``。上游本身就是
// OpenAI Chat SSE，转换器在 ``chat`` 协议下只做字节级透传，真正的 SSE 分帧
// 由插件里的 SseDecoder 完成。这里保留句柄归属、大小上限和 base64 契约，
// 避免把任意字段/跨调用句柄带进宿主。
const PROTOCOL_CHUNK_BYTES = 64 * 1024
const PROTOCOL_TOTAL_BYTES = 64 * 1024 * 1024
const PROTOCOL_OUTPUT_BYTES = 4 * 1024 * 1024
const PROTOCOL_MAX_HANDLES = 8

function protocolOpen(plugin, params) {
  const call = plugin.currentCall
  if (!call) throw new WireError("协议转换缺少调用上下文", "bad_context")
  const allowed = new Set(["protocol", "model", "session"])
  if (!params || typeof params !== "object" || Array.isArray(params)
      || Object.keys(params).some((key) => !allowed.has(key))
      || typeof params.protocol !== "string"
      || typeof params.model !== "string") {
    throw new WireError("协议转换参数无效", "bad_params")
  }
  const protocol = params.protocol.trim()
  // 当前只实现 chat → chat 的透传；anthropic/responses/gemini 需要真正的
  // 协议转换树，不能拿原字节冒充转换结果。
  if (protocol !== "chat") {
    throw new WireError("暂不支持该协议转换", "unsupported")
  }
  if (!params.model || params.model.length > 512) {
    throw new WireError("协议转换模型名无效", "bad_params")
  }
  if (params.session !== undefined
      && (typeof params.session !== "string" || params.session.length > 1024)) {
    throw new WireError("协议转换会话无效", "bad_params")
  }
  call.protocols = call.protocols || new Map()
  if (call.protocols.size >= PROTOCOL_MAX_HANDLES) {
    throw new WireError("单次调用协议转换器超过 8 个", "plugin_resource_limit")
  }
  const id = `wasm-${randomUUID().replace(/-/g, "")}`
  call.protocols.set(id, { protocol, bytes: 0 })
  return { id }
}

function protocolPush(plugin, params) {
  const call = plugin.currentCall
  const id = String(params?.id ?? "")
  const handle = call?.protocols?.get(id)
  if (!handle) {
    throw new WireError("协议转换器不属于当前调用或已结束", "forbidden")
  }
  if (typeof params.finish !== "boolean" || typeof params.data !== "string") {
    throw new WireError("协议转换分片参数无效", "bad_params")
  }
  const raw = params.data
  if (raw.length > PROTOCOL_CHUNK_BYTES * 4 / 3 + 4
      || !/^[A-Za-z0-9+/]*={0,2}$/.test(raw)
      || raw.length % 4 === 1) {
    throw new WireError("协议转换输入不是有效 base64 或超过 64 KiB", "bad_params")
  }
  const bytes = Buffer.from(raw, "base64")
  if (bytes.length > PROTOCOL_CHUNK_BYTES) {
    throw new WireError("协议转换输入分片超过 64 KiB", "plugin_resource_limit")
  }
  if (params.finish && bytes.length) {
    throw new WireError("协议转换收尾必须传空数据", "bad_params")
  }
  handle.bytes += bytes.length
  if (handle.bytes > PROTOCOL_TOTAL_BYTES) {
    throw new WireError("单个协议转换流输入超过 64 MiB", "plugin_resource_limit")
  }
  if (bytes.length > PROTOCOL_OUTPUT_BYTES) {
    throw new WireError("协议转换结果超过 4 MiB", "plugin_resource_limit")
  }
  // chat → chat：字节原样返回，插件用 SseDecoder 自行切分。
  return { data: bytes.toString("base64") }
}

function protocolClose(plugin, params) {
  const call = plugin.currentCall
  const id = String(params?.id ?? "")
  if (!call?.protocols?.has(id)) {
    throw new WireError("协议转换器不属于当前调用或已结束", "forbidden")
  }
  call.protocols.delete(id)
  return null
}

// ---------------------------------------------------------------------------
// 流式应答（chat.stream.v1）
// ---------------------------------------------------------------------------
// 插件（如 OfficeAce）的 conversation 方法通过 `stream.head` / `stream.chunk`
// 把 OpenAI chat SSE 交给宿主。这里直接写进下游 HTTP 响应，不先攒完整数组；
// 等待上游首帧期间发 SSE 注释保活，避免 Python 代理的 180s 空闲超时。
function normalizeStreamHeaders(raw) {
  const out = []
  const push = (name, value) => {
    if (typeof name !== "string" || typeof value !== "string") return
    try {
      http.validateHeaderName(name)
      http.validateHeaderValue(name, value)
    } catch {
      throw new WireError("插件响应头格式无效", "bad_params")
    }
    out.push([name, value])
  }
  if (Array.isArray(raw)) {
    for (const row of raw) {
      if (Array.isArray(row) && row.length >= 2) push(row[0], row[1])
    }
  } else if (raw && typeof raw === "object") {
    for (const [name, value] of Object.entries(raw)) push(name, value)
  }
  if (out.length > 64) throw new WireError("插件响应头过大", "bad_params")
  return out
}

function streamHead(plugin, params) {
  const call = plugin.currentCall
  if (!call || !call.sink) {
    throw new WireError("当前不是流式调用", "bad_context")
  }
  if (call.streamHead) {
    throw new WireError("插件重复发送响应头", "bad_context")
  }
  const status = Number(params?.status)
  if (!Number.isInteger(status) || status < 100 || status > 599) {
    throw new WireError("插件响应状态无效", "bad_params")
  }
  call.streamHead = { status, headers: normalizeStreamHeaders(params?.headers) }
  // 下游响应头已经为了让长时间等待可保活而提前发出；插件声明的 2xx/4xx
  // 只记录在调用上下文里，正文仍按插件随后写入的 SSE 分片原样转出。
  return null
}

function streamChunk(plugin, params) {
  const call = plugin.currentCall
  if (!call || !call.sink) {
    throw new WireError("当前不是流式调用", "bad_context")
  }
  if (!call.streamHead) {
    throw new WireError("插件尚未发送响应头", "bad_context")
  }
  const raw = String(params?.data ?? "")
  if (raw.length > 128 * 1024 || !/^[A-Za-z0-9+/]*={0,2}$/.test(raw)
      || raw.length % 4 === 1) {
    throw new WireError("插件流式分片无效", "bad_params")
  }
  const bytes = Buffer.from(raw, "base64")
  call.streamBytes = (call.streamBytes || 0) + bytes.length
  if (call.streamBytes > STREAM_BYTE_LIMIT) {
    throw new WireError("插件流式输出超过上限", "plugin_resource_limit")
  }
  call.sink.write(bytes)
  return null
}

function sseError(value, status = 502, code = "") {
  const error = {
    message: String(value || "插件代理对话失败"),
    status,
    type: "upstream_error",
  }
  if (code) error.providerCode = code
  return `data: ${JSON.stringify({ error })}\n\n`
}

/** 兼容只实现 `chat`（一次性 JSON）的插件：转成一帧 delta + DONE。 */
function completionToSse(value) {
  const choice = Array.isArray(value?.choices) ? value.choices[0] : null
  const message = choice?.message && typeof choice.message === "object"
    ? choice.message : {}
  const delta = { role: "assistant" }
  if (message.content != null) delta.content = message.content
  if (message.reasoning_content) delta.reasoning_content = message.reasoning_content
  if (Array.isArray(message.tool_calls)) {
    delta.tool_calls = message.tool_calls.map((item, index) => ({
      ...item, index: item?.index ?? index,
    }))
  }
  const frame = {
    id: value.id || `chatcmpl-${randomUUID().replace(/-/g, "").slice(0, 24)}`,
    object: "chat.completion.chunk",
    created: value.created || Math.floor(Date.now() / 1000),
    model: value.model || "",
    choices: [{
      index: 0,
      delta,
      finish_reason: choice?.finish_reason || "stop",
    }],
  }
  let out = `data: ${JSON.stringify(frame)}\n\n`
  if (value.usage && typeof value.usage === "object") {
    out += `data: ${JSON.stringify({ ...frame, choices: [], usage: value.usage })}\n\n`
  }
  return out + "data: [DONE]\n\n"
}

function replyError(reply) {
  if (reply && typeof reply === "object" && reply.error) {
    return reply.error
  }
  return null
}

function isNoMethodError(error) {
  const code = String(error?.code || "").toLowerCase()
  const message = String(error?.message || "").toLowerCase()
  return ["no_method", "unknown_method", "unsupported", "not_supported"]
    .includes(code) || message.includes("不支持") || message.includes("no_method")
    || (message.includes("未知") && message.includes("方法"))
}

function replyValue(reply) {
  if (reply && typeof reply === "object" && "result" in reply) return reply.result
  return reply ?? null
}

async function handleConversation(req, res, rt, account, body, providerName) {
  const model = String(body.model ?? "")
  const params = {
    account,
    provider: providerName,
    body: { ...body, model },
    stream: true,
    client_stream: Boolean(body.stream),
  }

  res.writeHead(200, {
    "content-type": "text/event-stream; charset=utf-8",
    "cache-control": "no-cache, no-transform",
    connection: "keep-alive",
    "x-accel-buffering": "no",
  })
  if (typeof res.flushHeaders === "function") {
    try { res.flushHeaders() } catch {}
  }

  let sawData = false
  let closed = false
  const close = () => { closed = true }
  res.on("close", close)
  res.on("error", close)
  const sink = {
    write(chunk) {
      if (closed || res.writableEnded || res.destroyed) return
      sawData = true
      res.write(chunk)
    },
  }
  const keepalive = setInterval(() => {
    if (closed || res.writableEnded || res.destroyed) return
    res.write(": keep-alive\n\n")
  }, STREAM_KEEPALIVE_MS)
  if (typeof keepalive.unref === "function") keepalive.unref()

  try {
    let reply = await rt.invoke("conversation", params, {
      sink, timeoutMs: CONVERSATION_TIMEOUT_MS,
    })
    let error = replyError(reply)
    if (error && !sawData && isNoMethodError(error)) {
      // 只有一次性 chat 能力的插件：退回到 chat，并把完整回复转成 SSE。
      reply = await rt.invoke("chat", params, {
        sink, timeoutMs: CONVERSATION_TIMEOUT_MS,
      })
      error = replyError(reply)
    }
    const value = replyValue(reply)
    if (error) {
      if (!sawData) {
        res.write(sseError(error.message, Number(error.status) || 502,
          String(error.code || "")))
        res.write("data: [DONE]\n\n")
      }
    } else if (!sawData && value && typeof value === "object") {
      res.write(completionToSse(value))
    } else if (!sawData) {
      res.write(sseError("插件没有返回对话结果"))
      res.write("data: [DONE]\n\n")
    }
  } catch (e) {
    if (!sawData) {
      const message = e?.message ?? String(e)
      res.write(sseError(message, e?.status || 502, e?.code || ""))
      res.write("data: [DONE]\n\n")
    }
  } finally {
    clearInterval(keepalive)
    closed = true
    if (!res.writableEnded) res.end()
  }
  return true
}

// 每个方法：async (plugin, params) => Value（直接返回值，由调用方包 result）
async function dispatch(plugin, method, params) {
  const provider = plugin.provider
  switch (method) {
    // ── 生命周期 ──────────────────────────────────────────────
    case "init": {
      // init 的应答就是 ProviderInfo 数组（官方 SDK 的行为）
      return plugin.info
    }
    case "ping":
      return true
    case "shutdown":
      return null
    case "provider.info":
      return plugin.info

    // ── 账号 ──────────────────────────────────────────────────
    // 形状对齐官方 SDK 的 StoreAccount：{id, provider, secret, public[, proxy]}。
    // 少了 id/provider，插件侧的 serde 反序列化会失败（表现为「主程序返回
    // 内容无效」），所以这两个字段不能省。
    //
    // ``account`` 缺省 = 本次调用的当前账号（插件内部就是这样调的）。
    case "account.get": {
      const account = accountOfInvocation(plugin, params)
      const secret = accountOf(provider, account)
      return {
        id: account,
        provider,
        secret: secret ?? null,
        public: publicOf(provider, account),
      }
    }
    case "account.list": {
      const bucket = accountStore[provider] ?? {}
      return Object.entries(bucket)
        .filter(([k]) => !k.startsWith("__"))
        .map(([id, secret]) => ({
          id, provider, secret, public: publicOf(provider, id),
        }))
    }
    case "account.update": {
      const account = accountOfInvocation(plugin, params)
      const expect = params?.expect
      const current = accountOf(provider, account)
      if (expect !== undefined && expect !== null) {
        // 比较再写：只有当前值仍等于 expect 才落盘
        const same = JSON.stringify(current) === JSON.stringify(expect)
        if (!same) return { updated: false }
      }
      putAccount(provider, account, params?.secret ?? null, params?.public)
      return { updated: true }
    }
    case "account.view": {
      // 由插件实现（handler 在 wasm 内）；宿主侧只做规范化容器
      return params ?? {}
    }
    case "account.normalize":
    case "account.identity":
      // 这两个由插件自己处理，宿主不参与（wasm 内直接返回）
      return params ?? {}

    // ── 模型 ──────────────────────────────────────────────────
    case "models.list":
    case "models.refresh":
      // 由插件实现；宿主侧无缓存语义
      return params ?? {}

    // 账号级模型目录缓存（catalog.v1）。
    //
    // 官方宿主把「最近一次远程刷到的模型清单」按账号存在
    // ``host.catalog.v1`` 这个状态键里，插件读 ``catalog.get`` 拿快照、
    // 自己决定是否远程刷新；没有快照就返回 null（插件会走远程）。
    // 少了这个能力，依赖目录缓存的插件（autoclaw / 千问 / trae 等）
    // models.list 会直接抛「未知宿主方法」。
    case "catalog.get": {
      const account = accountOfInvocation(plugin, params)
      const entry = stateEntry(provider, `account\0${account}\0${CATALOG_NS}`)
      return entry ? (entry.value ?? null) : null
    }

    // ── 额度 / 签到 ────────────────────────────────────────────
    case "usage.query":
    case "checkin.claim":
    case "claim":
    case "claim.status":
      return params ?? {}

    // ── token ─────────────────────────────────────────────────
    case "token.ensure":
    case "token.refresh":
    case "token.expiring":
      return params ?? {}

    // ── 登录：托管网页登录 ────────────────────────────────────
    // 通用层
    case "login.context":
      return managedContext(plugin)
    case "login.step.publish":
      return publishStep(plugin, params)
    case "login.input.take": {
      const record = managedFlowOf(plugin)
      const input = record?.input ?? null
      if (record) record.input = null
      return input
    }
    case "login.loopback.open":
    case "login.loopback.close":
      // 仅 trae 的托管流程需要回调租约，且由宿主在 prepare 时自带回环；
      // 其它 provider 的 loopback 语义未落地，明确拒绝而不是假装成功。
      throw unsupported(method)
    // provider 适配层：trae 把 PKCE/设备密钥/一次换码全部委托给宿主
    case "login.trae.context.prepare":
      return prepareTrae(plugin, params)
    case "login.trae.exchange":
      return exchangeTrae(plugin, params)
    // 插件自身登录方法名出现在这里时按透传处理（主程序直接调插件，不经此处）
    case "login.start":
    case "login.poll":
    case "login.callback":
    case "login.cancel":
      return params ?? {}

    // ── 存储 ──────────────────────────────────────────────────
    // 官方语义：``account`` 为空的 store.get = 该 provider 的**当前账号**
    // （不是字面上的 "default" 槽位）。多账号场景下插件内部无参调用必须落到
    // 本次调用的账号，否则额度/签到全读同一个账号。
    case "store.get": {
      const account = accountOfInvocation(plugin, params)
      const secret = accountOf(provider, account)
      return {
        id: account, provider,
        secret: secret ?? null,
        public: publicOf(provider, account),
      }
    }
    case "store.list": {
      const bucket = accountStore[provider] ?? {}
      return Object.entries(bucket)
        .filter(([k]) => !k.startsWith("__"))
        .map(([id, secret]) => ({
          id, provider, secret, public: publicOf(provider, id),
        }))
    }
    case "store.update": {
      const account = accountOfInvocation(plugin, params)
      const expect = params?.expect
      const current = accountOf(provider, account)
      if (expect !== undefined && expect !== null
          && JSON.stringify(current) !== JSON.stringify(expect)) {
        return { updated: false }
      }
      putAccount(provider, account, params?.secret ?? null, params?.public)
      return { updated: true }
    }
    case "store.mark_limited": {
      const account = accountOfInvocation(plugin, params)
      const model = String(params?.model ?? "")
      const key = `${provider}\0${account}\0limited`
      const marks = stateStore[key] ?? {}
      marks[model] = Number(params?.reset_at) || Date.now() + 300_000
      stateStore[key] = marks
      saveState()
      return null
    }
    // 台账：插件里两种叫法都存在（SDK 早期用 store.ledger_*，
    // 官方宿主统一成 ledger.get/put），两条都接。
    case "store.ledger_get":
    case "ledger.get": {
      const account = accountOfInvocation(plugin, params)
      const kind = String(params?.kind ?? "default")
      return ledgerStore[`${provider}\0${account}\0${kind}`] ?? null
    }
    case "store.ledger_put":
    case "ledger.put": {
      const account = accountOfInvocation(plugin, params)
      const kind = String(params?.kind ?? "default")
      ledgerStore[`${provider}\0${account}\0${kind}`] = params?.value ?? null
      saveLedger()
      return null
    }


    // ── 设置 ──────────────────────────────────────────────────
    case "settings.get":
      return settingsStore[`${provider}\0${params?.key ?? ""}`] ?? null
    case "settings.set":
      settingsStore[`${provider}\0${params?.key ?? ""}`] = params?.value ?? null
      saveSettings()
      return null

    // ── 短时会话（登录流程用）─────────────────────────────────
    // 官方语义：带 TTL 的 KV，登录流程把「等待回调」之类的中间态放这里，
    // 轮询时再取。缺了它插件会直接报「未知宿主方法：session.put」。
    case "session.put": {
      const id = String(params?.id ?? "").trim()
      if (!id) throw new WireError("session.put 缺少 id", "bad_params")
      const ttl = Number(params?.ttl_ms)
      sessionStore[id] = {
        value: params?.value ?? null,
        expiresAt: ttl > 0 ? Date.now() + ttl : 0,
      }
      return null
    }
    case "session.get": {
      const id = String(params?.id ?? "").trim()
      const entry = id ? sessionStore[id] : undefined
      if (!entry) return null
      if (entry.expiresAt && entry.expiresAt <= Date.now()) {
        delete sessionStore[id]
        return null
      }
      return entry.value
    }
    case "session.delete": {
      const id = String(params?.id ?? "").trim()
      if (!id || !sessionStore[id]) return false
      delete sessionStore[id]
      return true
    }

    // ── 状态（账号级、可比较再写）─────────────────────────────
    // 返回值是**信封**而不是裸值：插件按官方 SDK 解析
    // {revision, schema, value, compatible[, expires_at]}。
    case "state.get": {
      const schema = Math.max(Number(params?.schema) || 1, 1)
      const ns = stateNamespace(plugin, params)
      return stateView(stateEntry(provider, ns), schema)
    }
    case "state.compare_exchange": {
      const schema = Math.max(Number(params?.schema) || 1, 1)
      const ns = stateNamespace(plugin, params)
      return stateCompareExchange(provider, ns, params, schema)
    }

    // ── 时钟 / 随机 ────────────────────────────────────────────
    case "clock.now":
      return Date.now()
    case "clock.sleep": {
      // SDK 传的是 milliseconds；早期自测脚本用过 ms，两个都认。
      const raw = params?.milliseconds ?? params?.ms
      const ms = Math.min(Math.max(Number(raw) || 0, 0), 30_000)
      await new Promise((r) => setTimeout(r, ms))
      return null
    }
    case "random.bytes": {
      const n = Math.min(Math.max(Number(params?.length) || 16, 1), 4096)
      return randomBytes(n).toString("base64")
    }

    // ── 账号锁（locks.v1）─────────────────────────────────────
    // 官方宿主用锁把「同一账号的并发操作」串起来（续期与签到撞车会
    // 互相覆盖 token）。这里按 provider:account 建一把内存锁，语义对齐：
    // acquire 返回**唯一 id**，release 按这个 id 释放（幂等）。
    case "lock.acquire": {
      const account = accountOfInvocation(plugin, params)
      const scope = String(params?.scope ?? "").trim()
      const key = `${provider}\0${account}\0${scope === "conversation"
        ? String(params?.conversation ?? "").trim() : ""}`
      if (!locks.has(key)) locks.set(key, Promise.resolve())
      const prev = locks.get(key)
      let releaseFn
      const held = new Promise((resolveHeld) => { releaseFn = resolveHeld })
      locks.set(key, prev.then(() => held))
      const id = "lock-" + randomUUID()
      const call = plugin.currentCall ?? null
      lockOwners.set(id, { key, releaseFn, call })
      if (call) call.locks.add(id)
      await prev
      return id
    }
    case "lock.release": {
      const id = String(params?.id ?? "")
      // 兼容旧版宿主把 "account" 当 id 返回出去的历史形状：按当前调用兜底释放。
      if (id === "account") {
        releaseLocksOf(plugin.currentCall)
        return null
      }
      releaseLock(id)
      return null
    }

    // ── 运行环境自述（只读）───────────────────────────────────
    // 官方 ``runtime.platform`` 只认 win/mac/linux/other；直接回 ``process.platform``
    // 会得到 win32/darwin，插件的平台校验（如 trae 的设备信息）会判成非法。
    case "runtime.platform":
      return hostPlatform()
    case "runtime.architecture":
      return process.arch
    case "request.context":
      return {}

    // ── HTTP ──────────────────────────────────────────────────
    case "http.open":
      return (await httpOpen(plugin, params)).result
    // 账号委托来源：URL 由宿主从当前账号 secret 生成，插件只给 method/path。
    case "http.open_account":
      return await httpOpenAccount(plugin, params)
    case "http.read":
      return httpRead(params).result
    case "http.close":
      return httpClose(params).result
    case "stream.head":
      return streamHead(plugin, params)
    case "stream.chunk":
      return streamChunk(plugin, params)
    case "protocol.open":
      return protocolOpen(plugin, params)
    case "protocol.push":
      return protocolPush(plugin, params)
    case "protocol.close":
      return protocolClose(plugin, params)

    // ── 日志 / 通知 ────────────────────────────────────────────
    case "log": {
      const level = String(params?.level ?? "info")
      const message = String(params?.message ?? "")
      log(`[plugin:${provider}]`, level, message.slice(0, 800))
      return null
    }
    case "notify":
      log(`[plugin:${provider}] notify`, JSON.stringify(params ?? {}).slice(0, 400))
      return null

    // ── 任务声明（只读，供页面展示）───────────────────────────
    case "tasks.list":
      return []
    case "tasks.categories":
      return ["checkin", "growth", "rewards", "maintenance", "other"]

    // ── 明确不支持 ────────────────────────────────────────────
    case "claim.doubao.tasks":
      // 官方只允许「本次豆包原任务领奖调用」进入，宿主侧没有该来源
      throw new WireError("当前调用没有豆包原任务领奖来源", "forbidden")
    case "desktop.credentials.read":
    case "desktop.launch.context":
    case "desktop.launch.read":
    case "verification.lease.open":
    case "verification.lease.check":
    case "verification.lease.close":
    case "protocol.request":
    case "images.generate":
    case "resources.fetch":
    case "resource.fetch_public":
    case "resource.create":
    case "resource.append":
    case "resource.seal":
    case "resource.read":
    case "resource.remove":
    case "websocket.open":
    case "ws.open":
    case "ws.send":
    case "ws.read":
    case "ws.close":
    case "login.sms.send":
    case "login.sms.verify":
    case "login.context":
    case "login.input.take":
    case "login.step.publish":
    case "login.loopback.open":
    case "login.loopback.close":
    case "login.desktop.credentials.take":
    case "native.call":
    case "managed_task.create":
    case "managed_task.observe":
    case "managed_task.read":
    case "managed_task.status":
    case "managed_task.close":
    case "catpaw.turn.prepare":
    case "catpaw.turn.start":
    case "catpaw.turn.read":
    case "catpaw.turn.settle":
    case "catpaw.turn.close":
    case "codearts.login.start":
    case "codearts.login.poll":
    case "codearts.login.callback":
    case "codearts.login.cancel":
    case "codearts.session.open":
    case "codearts.session.close":
    case "doubao.image.upload":
    case "doubao.turn.receipt":
    case "doubao.turn.finish":
    case "crypto.deepseek.pow.solve":
    case "crypto.monkeycode.cap.solve":
    case "credential.kiro.external.refresh":
      throw unsupported(method)

    default:
      throw new WireError(`未知宿主方法：${method}`, "no_method")
  }
}

// ---------------------------------------------------------------------------
// 插件运行时：一个 wasm 实例 + 一个 Worker
// ---------------------------------------------------------------------------
class PluginRuntime {
  constructor(record) {
    this.id = record.id
    this.provider = record.provider
    this.label = record.label || record.provider
    this.wasmPath = record.wasmPath
    this.origins = Array.isArray(record.origins) ? record.origins : []
    // 包内 wasm.json 声明的账号委托来源规则（http.account-origin.v1）。
    // 只有 Python 侧解析出的结构会到这里，插件无法在运行时改写它。
    this.accountOrigin = record.accountOrigin ?? null
    this.info = record.info ?? null
    this.worker = null
    this.ready = false
    this.error = ""
    this.pending = new Map()
    this.seq = 0
    this.sab = new SharedArrayBuffer(32 + MESSAGE_LIMIT)
    this.ctl = new Int32Array(this.sab, 0, 4)
    this.data = new Uint8Array(this.sab, 32)
    this.queue = Promise.resolve()
    // 本次调用的「当前账号 / 当前登录流程」：插件内部发起宿主调用时不传
    // account，宿主据此解析。invoke 入口设置、结束清空。
    this.currentAccount = ""
    this.currentFlow = ""
    // 本次调用的插件方法名，用于账号来源入口做「余额查询只读」这类约束。
    this.currentMethod = ""
    // 当前正在执行的调用上下文（含它持有的账号锁），用于超时/退出时兜底释放。
    this.currentCall = null
  }

  start() {
    if (!existsSync(this.wasmPath)) {
      this.error = `插件文件不存在：${this.wasmPath}`
      return false
    }
    return new Promise((resolveStart) => {
      let settled = false
      const worker = new Worker(new URL(import.meta.url), {
        workerData: { wasmPath: this.wasmPath, pluginId: this.id, sab: this.sab },
      })
      this.worker = worker
      worker.on("message", (msg) => {
        if (worker !== this.worker) return
        if (msg?.type === "ready") {
          this.ready = true
          this.error = ""
          if (!settled) { settled = true; resolveStart(true) }
          return
        }
        if (msg?.type === "failed") {
          this.error = String(msg.error ?? "wasm 加载失败")
          if (!settled) { settled = true; resolveStart(false) }
          return
        }
        if (msg?.type === "hostcall") {
          this.handleHostcall(msg)
          return
        }
        if (msg?.type === "result") {
          const waiter = this.pending.get(msg.id)
          if (waiter) {
            this.pending.delete(msg.id)
            clearTimeout(waiter.timer)
            // 插件正常返回时锁应由 Drop 释放；这里兜底，防止某次异常路径漏放。
            releaseLocksOf(waiter.call)
            this.currentCall = null
            if (msg.ok) waiter.resolve(msg.value)
            else waiter.reject(new Error(msg.error))
          }
        }
      })
      worker.on("error", (e) => {
        if (worker !== this.worker) return
        this.error = String(e?.message ?? e)
        if (!settled) { settled = true; resolveStart(false) }
      })
      worker.on("exit", (code) => {
        if (worker !== this.worker) return
        this.ready = false
        if (code !== 0 && !this.error) this.error = `wasm worker 退出（code=${code}）`
        for (const [, w] of this.pending) {
          clearTimeout(w.timer)
          releaseLocksOf(w.call)
          w.reject(new Error("wasm worker 已退出"))
        }
        this.pending.clear()
        this.currentCall = null
        this.worker = null
        if (!settled) { settled = true; resolveStart(false) }
      })
      setTimeout(() => {
        if (!settled) { settled = true; resolveStart(false) }
      }, 20_000)
    })
  }

  /** 处理插件发起的宿主调用（同步 import 的回调）。 */
  async handleHostcall(msg) {
    let reply
    try {
      const value = await dispatch(this, msg.method, msg.params ?? {})
      // 应答信封：{id?, result} 或 {id?, error}。插件不发 id 时不要补 0。
      reply = msg.id === undefined
        ? { result: value }
        : { id: msg.id, result: value }
      if (config.debugHostcalls) {
        log(`[${this.provider}] ${msg.method}`,
          JSON.stringify(msg.params ?? {}).slice(0, 800), "->",
          JSON.stringify(value).slice(0, 800))
      }
    } catch (e) {
      const wire = e instanceof WireError
        ? e.toWire()
        : { code: "internal", message: String(e?.message ?? e) }
      reply = msg.id === undefined ? { error: wire } : { id: msg.id, error: wire }
      if (config.debugHostcalls) {
        log(`[${this.provider}] ${msg.method}`,
          JSON.stringify(msg.params ?? {}).slice(0, 300), "!!",
          JSON.stringify(wire).slice(0, 300))
      }
    }
    let bytes
    try {
      bytes = Buffer.from(JSON.stringify(reply))
    } catch (e) {
      bytes = Buffer.from(JSON.stringify({
        id: msg.id, error: { code: "internal", message: "宿主应答无法序列化" },
      }))
    }
    if (bytes.length > this.data.length) {
      bytes = Buffer.from(JSON.stringify({
        id: msg.id, error: { code: "plugin_resource_limit", message: "宿主应答过大" },
      }))
    }
    this.data.set(bytes, 0)
    Atomics.store(this.ctl, 1, bytes.length)
    Atomics.store(this.ctl, 0, 1)
    Atomics.notify(this.ctl, 0)
  }

  /**
   * 调用插件的一个方法；同一插件的调用串行（wasm 单实例）。
   *
   * ``params.account`` / ``params.flow`` 会作为**本次调用的账号上下文**：
   * 插件在内部发起 account.get / state.get / ledger.* / catalog.get 等宿主
   * 调用时通常不带 account，宿主用这里设置的当前账号解析（官方语义）。
   */
  invoke(method, params = {}, options = {}) {
    const run = async () => {
      if (!this.ready || !this.worker) {
        // 上一次调用超时会把 worker 杀掉；这里按需重拉，避免 provider 永久失效。
        const started = await this.start()
        if (!started) throw new Error(this.error || "wasm 插件未就绪")
      }
      return await new Promise((resolveInvoke, rejectInvoke) => {
        const id = ++this.seq
        // 账号上下文与调用同生命周期：串行队列保证不会被下一个调用覆盖。
        this.currentAccount = String(params?.account ?? "").trim() || "default"
        this.currentFlow = String(params?.flow ?? "").trim()
        this.currentMethod = String(method ?? "").trim()
        const call = {
          id, method, locks: new Set(), timer: null,
          sink: options.sink ?? null, streamHead: null, streamBytes: 0,
        }
        this.currentCall = call
        this.pending.set(id, { resolve: resolveInvoke, reject: rejectInvoke, call })
        this.worker.postMessage({ type: "invoke", id, method, params })
        const timeout = Number(options.timeoutMs) > 0
          ? Number(options.timeoutMs) : INVOKE_TIMEOUT_MS
        call.timer = setTimeout(() => {
          if (!this.pending.has(id)) return
          this.pending.delete(id)
          // 只 reject Promise 不够：wasm 还在跑、账号锁还占着，后续调用会
          // 一直排队到 Python 超时。必须真的终止 worker 再按需重拉。
          releaseLocksOf(call)
          this.recycle(`插件调用超时：${method}`)
          rejectInvoke(new Error(`插件调用超时：${method}`))
        }, timeout)
      })
    }
    // 串行队列：wasm 实例不是线程安全的
    const next = this.queue.then(run, run)
    this.queue = next.catch(() => {})
    return next
  }

  /** 终止当前 worker 并让已排队调用失败；下一次 invoke 会重新 start。 */
  recycle(reason) {
    const worker = this.worker
    this.worker = null
    this.ready = false
    this.error = reason
    if (worker) {
      try { worker.terminate() } catch {}
    }
    for (const [, w] of this.pending) {
      clearTimeout(w.timer)
      releaseLocksOf(w.call)
      w.reject(new Error(reason))
    }
    this.pending.clear()
    this.currentCall = null
  }

  stop() {
    const worker = this.worker
    this.worker = null
    this.ready = false
    for (const [, w] of this.pending) {
      clearTimeout(w.timer)
      releaseLocksOf(w.call)
      w.reject(new Error("wasm 运行时已停止"))
    }
    this.pending.clear()
    this.currentCall = null
    if (worker) {
      try { worker.terminate() } catch {}
    }
  }

  view() {
    return {
      id: this.provider,
      label: this.label,
      pluginId: this.id,
      ready: this.ready,
      error: this.error,
      origins: this.origins,
      capabilities: capabilitiesOf(this.info),
      // 插件声明的登录方式（网页登录 / 凭据 / Cookie…）。UI 按它渲染
      // 「添加账号」，不再一律只给一个粘贴框。
      loginMethods: loginMethodsOf(this.info),
      // 宿主是否为该 provider 实现了托管网页登录适配（login.<provider>.*）。
      // 插件把 PKCE / 回环回调 / 一次换码委托给宿主的，必须走「主程序分配
      // flow + interaction」的完整信封；其余插件仍用最小信封。
      managedLogin: Boolean(MANAGED_LOGIN_ADAPTERS[this.provider]),
    }
  }
}

function loginMethodsOf(info) {
  const list = info?.login_methods
  if (!Array.isArray(list)) return []
  const out = []
  list.forEach((item, index) => {
    if (!item || typeof item !== "object") return
    out.push({
      index,
      kind: String(item.kind ?? "token"),
      button: String(item.button ?? item.label ?? ""),
      label: String(item.label ?? item.button ?? ""),
      hint: item.hint == null ? "" : String(item.hint),
      placeholder: item.placeholder == null ? "" : String(item.placeholder),
      extraFields: Array.isArray(item.extra_fields) ? item.extra_fields : [],
    })
  })
  return out
}

function capabilitiesOf(info) {
  const caps = info?.capabilities ?? {}
  const out = []
  if (info) out.push("auth")
  if (caps.model_refresh || (info?.default_models?.length ?? 0) > 0) out.push("models")
  if (caps.chat) out.push("chat")
  if (info?.account_features?.usage) out.push("usage")
  if (info?.checkin?.daily) out.push("checkin")
  if (caps.claims) out.push("claims")
  return out
}

// ---------------------------------------------------------------------------
// 加载插件
// ---------------------------------------------------------------------------
async function loadPlugins() {
  state.plugins.clear()
  const records = Array.isArray(config.plugins) ? config.plugins : []
  for (const record of records) {
    if (!record?.provider || !record?.wasmPath) continue
    const rt = new PluginRuntime(record)
    const ok = await rt.start()
    if (!ok) {
      log(`插件 ${record.id} 加载失败：${rt.error}`)
      // 仍然登记，页面能看到失败原因
      state.plugins.set(rt.provider, rt)
      continue
    }
    // 握手：init 返回 ProviderInfo
    try {
      const init = await rt.invoke("init", {
        env: {
          data_dir: String(config.dataDir ?? ""),
          host_version: HOST_VERSION,
          target: "wasm32-unknown-unknown",
          proxy: "",
          debug_traffic: false,
          loopback_port: Number(config.port) || 0,
        },
      })
      const infos = init?.result ?? init
      const list = Array.isArray(infos) ? infos : [infos]
      rt.info = list[0] ?? null
      log(`插件 ${record.provider} 就绪：${(rt.info?.label) ?? record.provider}`)
    } catch (e) {
      rt.error = `握手失败：${e?.message ?? e}`
      log(rt.error)
    }
    state.plugins.set(rt.provider, rt)
  }
  log(`loaded ${state.plugins.size} wasm provider(s)`)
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
  return String(req.headers.authorization ?? "") === `Bearer ${config.key}`
}

function pluginOf(name) {
  const rt = state.plugins.get(String(name ?? ""))
  if (!rt) throw new WireError(`没有这个 provider：${name}`, "not_found")
  return rt
}

function accountArg(body) {
  return String(body?.account ?? "default").trim() || "default"
}

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------
async function handle(req, res) {
  const url = new URL(req.url, `http://127.0.0.1:${config.port}`)
  if (req.method === "OPTIONS") {
    res.writeHead(204, {
      "access-control-allow-origin": "*",
      "access-control-allow-headers": "authorization,content-type,x-wasm-account",
      "access-control-allow-methods": "GET,POST,OPTIONS",
    })
    return res.end()
  }
  if (url.pathname === "/health") {
    return json(res, 200, {
      ok: true,
      version: HOST_VERSION,
      // 与 gateway.json 里写入的那份一致：Python 侧靠它判断「端口上跑的
      // 是不是当前这份插件集」，否则装完插件会一直连到旧 sidecar。
      configHash: config.configHash ?? "",
      providers: state.plugins.size,
      ready: [...state.plugins.values()].filter((p) => p.ready).length,
      errors: [...state.plugins.values()].filter((p) => p.error)
        .map((p) => `${p.provider}: ${p.error}`).slice(0, 20),
      uptime: Math.floor((Date.now() - state.startedAt) / 1000),
    })
  }
  if (!authorized(req)) {
    return json(res, 401, { error: { message: "网关 Key 无效", type: "authentication_error" } })
  }
  if (req.method === "POST" && url.pathname === "/shutdown") {
    json(res, 200, { ok: true })
    setTimeout(() => {
      for (const p of state.plugins.values()) p.stop()
      server.close(() => process.exit(0))
      setTimeout(() => process.exit(0), 1200).unref()
    }, 50).unref()
    return
  }

  const parts = url.pathname.split("/").filter(Boolean)

  if (req.method === "GET" && url.pathname === "/api/providers") {
    return json(res, 200, {
      providers: [...state.plugins.values()].map((p) => p.view()),
    })
  }

  // ── 托管网页登录：主程序登记流程 / 投递回调 / 查询状态 ──────────
  // 官方语义里这些是主程序的职责（分配 flow、持有委派租约、接收浏览器
  // 回调），所以单独开一组端点，而不是塞进插件的 invoke。
  if (url.pathname === "/api/login/managed/open" && req.method === "POST") {
    try {
      const body = await readBody(req)
      return json(res, 200, { ok: true, ...openManagedFlow(body) })
    } catch (e) {
      const wire = e instanceof WireError ? e.toWire() : { code: "internal", message: String(e?.message ?? e) }
      return json(res, 400, { error: wire })
    }
  }

  if (url.pathname === "/api/login/managed/status" && req.method === "GET") {
    const flow = String(url.searchParams.get("flow") ?? "").trim()
    const record = state.flows.get(flow)
    if (!record) {
      return json(res, 200, { ok: false, state: "closed", flow })
    }
    const stateName = record.account ? "done" : (record.code ? "authorized" : "waiting")
    return json(res, 200, {
      ok: true,
      flow,
      state: stateName,
      hasCode: Boolean(record.code),
      error: record.error ?? "",
      interaction: record.interaction,
      methodIndex: record.methodIndex,
      authorizationUrl: record.authorizationUrl ?? "",
      callbackUrl: record.callbackUrl ?? "",
      remainingMs: remainingOf(record),
      step: record.step,
      account: record.account,
    })
  }

  if (url.pathname === "/api/login/managed/callback" && req.method === "POST") {
    try {
      const body = await readBody(req)
      const record = managedFlow(body.flow)
      const raw = String(body.url ?? body.callbackUrl ?? "").trim()
      const code = String(body.code ?? "").trim() || callbackCodeFromInput(raw)
      if (!code) {
        throw new WireError(
          "回调链接里没有授权码：请确认已在授权页完成登录，"
          + "成功后地址栏会带 authCodeInfo 或 code 参数", "bad_params")
      }
      if (!record.code) record.code = code
      return json(res, 200, { ok: true, flow: record.flow, hasCode: true })
    } catch (e) {
      const wire = e instanceof WireError ? e.toWire() : { code: "internal", message: String(e?.message ?? e) }
      return json(res, 400, { error: wire })
    }
  }

  if (url.pathname === "/api/login/managed/close" && req.method === "POST") {
    try {
      const body = await readBody(req)
      const record = state.flows.get(String(body.flow ?? "").trim())
      if (record) {
        closeLoopback(record)
        state.flows.delete(record.flow)
      }
      return json(res, 200, { ok: true })
    } catch (e) {
      return json(res, 400, { error: { message: String(e?.message ?? e) } })
    }
  }

  if (req.method === "GET" && url.pathname === "/v1/models") {
    const account = accountArg({ account: url.searchParams.get("account") })
    const data = []
    for (const rt of state.plugins.values()) {
      if (!rt.ready) continue
      try {
        const reply = await rt.invoke("models.list", { account, provider: rt.provider })
        const models = reply?.result?.models ?? reply?.models ?? []
        for (const m of models) {
          const entry = {
            id: `${rt.provider}/${m.id ?? m}`,
            object: "model",
            created: 0,
            owned_by: rt.provider,
          }
          if (m && typeof m === "object" && m.name) entry.name = m.name
          if (m && typeof m === "object" && typeof m.rate === "number"
              && Number.isFinite(m.rate) && m.rate >= 0) entry.rate = m.rate
          data.push(entry)
        }
      } catch (e) {
        log(`provider ${rt.provider} 模型读取失败`, e?.message ?? String(e))
      }
    }
    return json(res, 200, { object: "list", data })
  }

  // GET /api/providers/:id/models
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "models"
      && req.method === "GET") {
    const rt = pluginOf(parts[2])
    const account = accountArg({ account: url.searchParams.get("account") })
    try {
      const reply = await rt.invoke("models.list", { account, provider: rt.provider })
      const models = reply?.result?.models ?? reply?.models ?? []
      return json(res, 200, {
        provider: rt.provider, account,
        models: models.map((m) => (typeof m === "string"
          ? { id: m }
          : { id: m.id, ...(m.name ? { name: m.name } : {}),
              ...(typeof m.rate === "number" && Number.isFinite(m.rate) && m.rate >= 0
                  ? { rate: m.rate } : {}) })),
      })
    } catch (e) {
      return json(res, 502, { error: { message: String(e?.message ?? e) } })
    }
  }

  // POST /api/providers/:id/call —— 通用插件方法调用（额度/签到/账号视图等）
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "call"
      && req.method === "POST") {
    const rt = pluginOf(parts[2])
    const body = await readBody(req)
    const method = String(body.method ?? "").trim()
    if (!method) return json(res, 400, { error: { message: "缺少 method" } })
    const params = { ...(body.params ?? {}) }
    if (!params.account) params.account = accountArg(body)
    if (!params.provider) params.provider = rt.provider
    try {
      const reply = await rt.invoke(method, params)
      return json(res, 200, { provider: rt.provider, method, reply })
    } catch (e) {
      return json(res, 502, { error: { message: String(e?.message ?? e) } })
    }
  }

  // POST /api/providers/:id/invoke —— 原样转发，不注入任何字段。
  // 插件对 params 的存在性敏感：多一个 account 就会让它从「用传入的
  // secret 直接算」切到「去 store 读凭证再远程刷新」的分支（实测 zcode
  // models.list 会因此报「状态快照格式无效」）。调用方要自己传全。
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "invoke"
      && req.method === "POST") {
    const rt = pluginOf(parts[2])
    const body = await readBody(req)
    const method = String(body.method ?? "").trim()
    if (!method) return json(res, 400, { error: { message: "缺少 method" } })
    const params = body.params ?? {}
    try {
      const reply = await rt.invoke(method, params)
      return json(res, 200, { provider: rt.provider, method, reply })
    } catch (e) {
      return json(res, 502, { error: { message: String(e?.message ?? e) } })
    }
  }

  // POST /api/providers/:id/hostcall —— 直接调用宿主方法（不经过插件）。
  //
  // 只用于诊断与自检：state/catalog/ledger/lock 这些是**宿主内部能力**，
  // 插件不会把它们暴露成自己的 RPC 入口（调插件的 state.get 只会得到
  // 「插件不支持此操作」）。这条路由让我们能验证宿主侧实现本身，
  // 默认关闭，仅在 WASM_RUNTIME_DEBUG 打开时可用。
  if (parts[0] === "api" && parts[1] === "providers" && parts[3] === "hostcall"
      && req.method === "POST") {
    if (!config.debugHostcalls) {
      return json(res, 404, { error: { message: "hostcall 仅在调试模式可用" } })
    }
    const rt = pluginOf(parts[2])
    const body = await readBody(req)
    const method = String(body.method ?? "").trim()
    if (!method) return json(res, 400, { error: { message: "缺少 method" } })
    const params = body.params ?? {}
    try {
      const value = await dispatch(rt, method, params)
      return json(res, 200, { provider: rt.provider, method, result: value })
    } catch (e) {
      const wire = e instanceof WireError
        ? e.toWire()
        : { code: "internal", message: String(e?.message ?? e) }
      return json(res, 200, { provider: rt.provider, method, error: wire })
    }
  }

  // POST /api/accounts/:provider/:account —— 写入账号凭证
  if (parts[0] === "api" && parts[1] === "accounts" && parts[2] && req.method === "POST") {
    const rt = pluginOf(parts[2])
    const body = await readBody(req)
    const account = String(body.account ?? "default").trim() || "default"
    if (!body.secret || typeof body.secret !== "object") {
      return json(res, 400, { error: { message: "secret 必须是对象" } })
    }
    putAccount(rt.provider, account, body.secret, body.public)
    return json(res, 200, { ok: true, provider: rt.provider, account })
  }

  // GET /api/accounts/:provider
  if (parts[0] === "api" && parts[1] === "accounts" && parts[2] && req.method === "GET") {
    const rt = pluginOf(parts[2])
    const bucket = accountStore[rt.provider] ?? {}
    const accounts = Object.entries(bucket)
      .filter(([k]) => !k.startsWith("__"))
      .map(([id, secret]) => ({
        id,
        hasCredentials: Boolean(secret),
        public: publicOf(rt.provider, id),
      }))
    return json(res, 200, { provider: rt.provider, accounts })
  }

  // POST /v1/chat/completions —— 对话
  if (req.method === "POST" && (url.pathname === "/v1/chat/completions"
      || url.pathname === "/chat/completions")) {
    const body = await readBody(req)
    if (!Array.isArray(body.messages)) {
      return json(res, 400, { error: { message: "messages 必须是数组", type: "invalid_request" } })
    }
    const raw = String(body.model ?? "")
    let providerName = ""
    let model = raw
    if (raw.includes("/")) {
      const [prefix, ...rest] = raw.split("/")
      if (state.plugins.has(prefix)) { providerName = prefix; model = rest.join("/") }
    }
    if (!providerName) {
      if (state.plugins.size === 1) providerName = [...state.plugins.keys()][0]
      else return json(res, 400, { error: { message: `没有匹配的 provider：${raw}`, type: "invalid_request" } })
    }
    const rt = state.plugins.get(providerName)
    if (!rt?.ready) {
      return json(res, 503, { error: { message: `${providerName} 未就绪：${rt?.error ?? ""}` } })
    }
    const account = String(req.headers["x-wasm-account"] ?? "default").trim() || "default"
    try {
      await handleConversation(req, res, rt, account,
        { ...body, model }, providerName)
    } catch (e) {
      if (!res.headersSent) {
        return json(res, 502, { error: { message: String(e?.message ?? e), type: "upstream_error" } })
      }
      try { res.end() } catch {}
    }
    return
  }

  return json(res, 404, { error: { message: `未知接口 ${req.method} ${url.pathname}` } })
}

const localServer = http.createServer((req, res) => {
  handle(req, res).catch((e) => {
    log("请求处理失败", e?.stack ?? e)
    if (!res.headersSent) json(res, 500, { error: { message: String(e?.message ?? e) } })
    else res.end()
  })
})

await loadPlugins()
// 端口被占时不要静默崩掉：写一条明确的错误日志再退出，否则调用方只会看到
// 「宿主 running 但 ready=0」，完全不知道是端口冲突。
localServer.on("error", (e) => {
  const reason = e?.code === "EADDRINUSE"
    ? `端口 ${config.port} 已被占用（可能是另一个 sidecar 或残留进程），`
      + `请改 WASM_RUNTIME_PORT 或先释放该端口`
    : `监听 127.0.0.1:${config.port} 失败：${e?.message ?? e}`
  log(`FATAL ${reason}`)
  for (const p of state.plugins.values()) p.stop()
  process.exit(1)
})
localServer.listen(config.port, "127.0.0.1", () => {
  log(`listening 127.0.0.1:${config.port}, providers=${state.plugins.size}`)
})

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    for (const p of state.plugins.values()) p.stop()
    localServer.close(() => process.exit(0))
    setTimeout(() => process.exit(0), 1500).unref()
  })
}

return localServer
}
