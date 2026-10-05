// solver.js — 阿里云无痕验证求解器（puppeteer-core + 系统 Chrome/Edge/Chromium）。
//
// 背景：ZCode 的活动套餐领取必须携带阿里云无痕验证参数（X-Aliyun-Captcha-
// Verify-Param），而该参数只能在真实浏览器里跑阿里云官方 SDK 产出——无痕验证
// 信任真渲染/真 JS 引擎，模拟 DOM 伪造的 token 会被判 bot（参考 zcode2api 的
// solver_pw.js / zcode-switch 的 captcha.js 实证）。
//
// 移植自 zcode2api/captcha_node/solver_pw.js，改动：
//   - 浏览器定位扩到 Windows（Chrome/Edge 常见安装路径 + LOCALAPPDATA）与 Linux；
//   - Linux 容器专属的 --single-process/--no-zygote 仅在 linux 下追加
//     （Windows 上不需要且 --no-zygote 非 Windows 参数）；
//   - 内存门/oom 看门狗仅 Linux 生效（非 Linux 读不到 /proc）。
//
// 子进程模型：一进程一解，成功打印 VERIFY_PARAM=<param> 后退出。
// 用法: node solver.js <scene> <region> <prefix>
// 退出码: 0 成功 / 3 环境缺失（puppeteer/浏览器）/ 4 求解未果 / 5 异常 / 6 参数无效

const path = require("node:path");
const fs = require("node:fs");

const [scene, region, prefix] = process.argv.slice(2);
if (!scene) {
  process.stderr.write("usage: solver.js <scene> <region> <prefix>\n");
  process.exit(6);
}

const DEBUG = /^(1|true|yes)$/i.test(process.env.CAPTCHA_DEBUG || "");
const dbg = (m) => { if (DEBUG) process.stderr.write(`[solver] ${m}\n`); };

// ── 内存门（仅 Linux）：可用内存不足时不启浏览器（每个实例数百 MB） ──────────
function memAvailableMB() {
  if (process.platform !== "linux") return Infinity;
  try {
    const line = fs.readFileSync("/proc/meminfo", "utf8")
      .split("\n").find((l) => l.startsWith("MemAvailable:"));
    return line ? parseInt(line.replace(/\D+/g, ""), 10) : Infinity;
  } catch {
    return Infinity;
  }
}
if (memAvailableMB() < 500) {
  process.stderr.write("[solver] MemAvailable < 500MB，跳过本轮求解\n");
  process.exit(7);
}

// ── 浏览器定位：env 优先，其次平台常见路径 ──────────────────────────────────
function findChromium() {
  const explicit = process.env.ZCODE_CHROMIUM_PATH;
  const candidates = [explicit].filter(Boolean);
  if (process.platform === "win32") {
    for (const base of [
      process.env.PROGRAMFILES,
      process.env["PROGRAMFILES(X86)"],
      process.env.LOCALAPPDATA,
    ].filter(Boolean)) {
      candidates.push(
        path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
        path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
      );
    }
  } else if (process.platform === "darwin") {
    candidates.push(
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
      "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
      "/Applications/Chromium.app/Contents/MacOS/Chromium",
    );
  } else {
    candidates.push(
      "/usr/local/bin/chromium", "/usr/local/bin/google-chrome",
      "/usr/bin/chromium", "/usr/bin/chromium-browser",
      "/usr/bin/google-chrome",
    );
  }
  for (const c of candidates) {
    try { fs.accessSync(c, fs.constants.X_OK); return c; } catch { /* next */ }
  }
  return null;
}

let puppeteer;
try {
  puppeteer = require("puppeteer-core");
} catch (err) {
  process.stderr.write(`[solver] puppeteer-core 未安装（captcha_node 下 npm install）: ${err.message}\n`);
  process.exit(3);
}

// UA/平台与账号档案一致（win32-x64），避免自相矛盾的风控信号。
const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36";

const PAGE_URL = "file://" + path.join(__dirname, "page.html");

function chromeArgs(proxy) {
  const args = [
    "--no-sandbox", "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--disable-features=site-per-process",
    "--lang=zh-CN",
    "--disable-gpu", "--disable-software-rasterizer", "--disable-extensions",
    "--disable-background-networking", "--disable-default-apps",
    "--disable-component-update", "--disable-sync", "--no-first-run",
    "--memory-pressure-off", "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows",
  ];
  // Linux 容器专属：多进程 Chromium 起不来，--single-process 是实测唯一跑得通的形态
  if (process.platform === "linux") {
    args.push("--single-process", "--no-zygote", "--renderer-process-limit=1");
  }
  if (proxy) args.push("--proxy-server=" + proxy);
  return args;
}

function clearOomScore(pid) {
  if (process.platform !== "linux") return;
  try { fs.writeFileSync(`/proc/${pid}/oom_score_adj`, "0"); } catch { /* 尽力 */ }
}

// oom 看门狗（仅 Linux）：Chromium 启动时自设 oom_score_adj=800，内存压力下
// 总是它先被 OOM 杀；持续压回 0，让 OOM killer 选择真正的泄漏大户。
function oomWatchdog(pid) {
  clearOomScore(pid);
  const t = setInterval(() => clearOomScore(pid), 150);
  if (t.unref) t.unref();
  return () => clearInterval(t);
}

(async () => {
  clearOomScore(process.pid);
  const executablePath = findChromium();
  if (!executablePath) {
    process.stderr.write("[solver] 未找到 Chrome/Edge/Chromium（可设 ZCODE_CHROMIUM_PATH）\n");
    process.exit(3);
  }
  const proxy = process.env.HTTP_PROXY || process.env.HTTPS_PROXY || "";

  for (let attempt = 1; attempt <= 3; attempt++) {
    if (memAvailableMB() < 500) {
      process.stderr.write(`[solver] 第 ${attempt}/3 次：MemAvailable < 500MB，等待后重试\n`);
      await new Promise((r) => setTimeout(r, 8000));
      continue;
    }
    try {
      const param = await solveOnce(executablePath, proxy, scene, region, prefix);
      if (param && param.trim()) {
        console.log("VERIFY_PARAM=" + param.trim());
        process.exit(0);
      }
      process.stderr.write(`[solver] 第 ${attempt}/3 次未产出 verifyParam\n`);
    } catch (e) {
      process.stderr.write(`[solver] 第 ${attempt}/3 次异常: ${(e && e.message) || e}\n`);
    }
    await new Promise((r) => setTimeout(r, 3000));
  }
  process.exit(4);
})().catch((e) => {
  process.stderr.write("[solver] ERR " + (e && e.message) + "\n");
  process.exit(5);
});

async function solveOnce(executablePath, proxy, scene, region, prefix) {
  dbg(`launch ${executablePath}`);
  const browser = await puppeteer.launch({
    executablePath,
    headless: true,
    args: chromeArgs(proxy),
    defaultViewport: { width: 1280, height: 720 },
    protocolTimeout: 60_000,
    timeout: 90_000,
  });
  const stopWatchdog = oomWatchdog(browser.process() ? browser.process().pid : process.pid);
  try {
    const page = await browser.newPage();
    await page.setUserAgent(UA, {
      architecture: "x86", bitness: "64", mobile: false, model: "",
      platform: "Windows", platformVersion: "10.0.0", wow64: false,
    });
    await page.evaluateOnNewDocument(() => {
      Object.defineProperty(navigator, "webdriver", { get: () => undefined });
      Object.defineProperty(navigator, "languages", { get: () => ["zh-CN", "zh", "en"] });
      Object.defineProperty(navigator, "platform", { get: () => "Win32" });
    });
    dbg("goto " + PAGE_URL);
    await page.goto(PAGE_URL, { waitUntil: "networkidle2", timeout: 30_000 });
    await page.waitForFunction("typeof window.initAliyunCaptcha === 'function'", { timeout: 20_000 });
    dbg("SDK ready");

    return await page.evaluate(async (scene, region, prefix) => {
      window.AliyunCaptchaConfig = { region, prefix };
      return await new Promise((resolve) => {
        let done = false;
        const finish = (v) => { if (!done) { done = true; resolve(v || null); } };
        try {
          window.initAliyunCaptcha({
            SceneId: scene,
            mode: "popup",
            language: "zh-CN",
            showErrorTip: false,
            element: "#cap-holder",
            button: "#cap-btn",
            getInstance: (instance) => {
              try { instance.startTracelessVerification(); }
              catch { finish(null); }
            },
            success: (p) => {
              const v = typeof p === "string" ? p : p && p.captchaVerifyParam;
              finish(v);
            },
            fail: () => finish(null),
            onError: () => finish(null),
          });
        } catch { finish(null); }
        setTimeout(() => finish(null), 20_000);
      });
    }, scene, region, prefix);
  } finally {
    stopWatchdog();
    try { await browser.close(); } catch { /* 退出码不受影响 */ }
  }
}
