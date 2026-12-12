// 凭据缓存的落盘加密：与 Python 侧 app/core/at_rest.py 同一格式与同一密钥派生。
//
//   atrest:v1:<base64(nonce | 密文 | tag)>
//   dataKey = HKDF-SHA256(master, salt="wc-checkin-at-rest",
//                         info="wc-checkin:plugin-credentials", 32)
//   AAD = "plugin-credentials"
//
// 主密钥只从进程环境 AWC_SECRET_KEY 取（Python 侧启动 sidecar 时注入），不写进
// 任何配置文件——配置文件与数据卷放在一起，密钥不能跟着去。
//
// 读不到密钥时的规则与 Python 一致：
//   - 文件是明文（历史数据）→ 照常读；写出时没有密钥就保持明文（仅测试环境）；
//   - 文件是密文 → 明确报错，绝不返回空值覆盖掉真实凭据。
import { createCipheriv, createDecipheriv, hkdfSync, randomBytes } from "node:crypto"
import { mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { dirname } from "node:path"

export const SECRET_PREFIX = "atrest:v1:"
const SALT = Buffer.from("wc-checkin-at-rest", "utf8")
const PURPOSE = "plugin-credentials"
const INFO = Buffer.from(`wc-checkin:${PURPOSE}`, "utf8")
const AAD = Buffer.from(PURPOSE, "utf8")
const NONCE = 12
const TAG = 16

function masterKey() {
  const raw = (process.env.AWC_SECRET_KEY || "").trim()
  return raw ? Buffer.from(raw, "utf8") : null
}

export function hasSecretKey() {
  return masterKey() !== null
}

function dataKey() {
  const master = masterKey()
  return master ? Buffer.from(hkdfSync("sha256", master, SALT, INFO, 32)) : null
}

export function readStore(path, fallback) {
  let raw
  try {
    raw = readFileSync(path, "utf8")
  } catch {
    return fallback
  }
  if (!raw.trim()) return fallback
  if (!raw.startsWith(SECRET_PREFIX)) {
    try {
      return JSON.parse(raw)
    } catch {
      return fallback
    }
  }
  const key = dataKey()
  if (!key) {
    throw new Error("凭据缓存已加密，但宿主缺少 AWC_SECRET_KEY（请通过本系统启动运行时）")
  }
  const blob = Buffer.from(raw.slice(SECRET_PREFIX.length), "base64")
  if (blob.length <= NONCE + TAG) throw new Error("凭据缓存密文长度不合法")
  const nonce = blob.subarray(0, NONCE)
  const sealed = blob.subarray(NONCE, blob.length - TAG)
  const tag = blob.subarray(blob.length - TAG)
  try {
    const decipher = createDecipheriv("aes-256-gcm", key, nonce)
    decipher.setAAD(AAD)
    decipher.setAuthTag(tag)
    const text = Buffer.concat([decipher.update(sealed), decipher.final()])
    return JSON.parse(text.toString("utf8"))
  } catch (e) {
    throw new Error(`凭据缓存无法解密（主密钥与数据不匹配）：${e?.message ?? String(e)}`)
  }
}

export function writeStore(path, payload) {
  const text = JSON.stringify(payload, null, 1)
  mkdirSync(dirname(path), { recursive: true })
  const key = dataKey()
  if (!key) {
    writeFileSync(path, text, "utf8")
    return
  }
  const nonce = randomBytes(NONCE)
  const cipher = createCipheriv("aes-256-gcm", key, nonce)
  cipher.setAAD(AAD)
  const sealed = Buffer.concat([cipher.update(text, "utf8"), cipher.final()])
  const blob = Buffer.concat([nonce, sealed, cipher.getAuthTag()])
  writeFileSync(path, SECRET_PREFIX + blob.toString("base64"), "utf8")
}