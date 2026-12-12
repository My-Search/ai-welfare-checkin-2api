/* AI福利自动签到系统 前端逻辑：核心。
   按 dashboard.html 中的 <script> 顺序以经典脚本加载（非 ES module），
   与其它 static/app-*.js 共享全局词法作用域；不引入打包/构建步骤。 */
/* 平台清单（manifest）：/api/platforms/meta 是唯一来源。
   下列容器保留原名（30+ 使用点零改动），内容由 applyPlatformMeta() 填充：
   加平台不再改前端——后端 spec 声明即可。 */
const PLATFORM_LABEL = {};
const PLATFORM_ORDER = [];        /* 固定平台树根/添加下拉顺序（addable 平台） */
const PLATFORM_NAME_PREFIX = {};
const MANUAL_PLATFORMS = [];      /* 无 OAuth 入口（短信登录/粘贴），box 常驻 */
const OAUTH_PASTE_FALLBACK = [];  /* OAuth + 「粘贴凭证」兜底切换 */
const TOKEN_INFO_PLATFORMS = [];  /* 账号行展示 token 掩码的平台 */
const PLATFORM_LOGO = {};
const STAT_LOGO = {};
const PLATFORM_GLYPH = {};

const isCustomPlatform = (platform) => String(platform || "").startsWith("custom:");
/* 自定义提供商平台标签（custom:<id> → 提供商名称），由 meta/Tree 数据填充 */
const CUSTOM_LABELS = {};
const PLATFORM_META_LIST = [];
let _platformMetaPromise = null;

function platformMeta(key) {
  return PLATFORM_META_LIST.find((p) => p.key === key) || null;
}

/** 平台 manifest 的 auth.sms 声明（type=sms 的平台必有）。
 *  端点/字段名全部来自 manifest，前端不再按平台名硬编码。 */
function smsFlowOf(platform) {
  return (platformMeta(platform)?.auth?.sms) || null;
}

/** 同时支持「手机验证码」与「粘贴 Cookie / 凭证」的平台：需要方式切换。 */
function hasBothLoginFlows(platform) {
  // manifest 只序列化「开启粘贴」的平台（paste 为真即代表可用），没有 enabled 字段
  return !!smsFlowOf(platform) && MANUAL_PLATFORMS.includes(platform)
    && !!platformMeta(platform)?.paste;
}

function applyPlatformMeta(list) {
  // 可重复调用（插件市场装/卸后要热刷新，不能等整页重载）
  for (const k of Object.keys(PLATFORM_LABEL)) delete PLATFORM_LABEL[k];
  for (const k of Object.keys(PLATFORM_NAME_PREFIX)) delete PLATFORM_NAME_PREFIX[k];
  for (const k of Object.keys(PLATFORM_LOGO)) delete PLATFORM_LOGO[k];
  for (const k of Object.keys(PLATFORM_GLYPH)) delete PLATFORM_GLYPH[k];
  for (const k of Object.keys(STAT_LOGO)) delete STAT_LOGO[k];
  for (const k of Object.keys(CUSTOM_LABELS)) delete CUSTOM_LABELS[k];
  PLATFORM_ORDER.length = 0;
  MANUAL_PLATFORMS.length = 0;
  OAUTH_PASTE_FALLBACK.length = 0;
  TOKEN_INFO_PLATFORMS.length = 0;
  PLATFORM_META_LIST.length = 0;
  PLATFORM_META_LIST.push(...list);
  const fixed = list.filter((p) => !isCustomPlatform(p.key));
  for (const p of fixed) {
    PLATFORM_LABEL[p.key] = p.label;
    PLATFORM_NAME_PREFIX[p.key] = p.namePrefix || p.label;
    if (p.logo) PLATFORM_LOGO[p.key] = logoUrl(`/static/logos/${p.logo}`, p.key);
    if (p.glyph) PLATFORM_GLYPH[p.key] = p.glyph;
    if (p.extra?.statLogo) {
      STAT_LOGO[p.key] = logoUrl(`/static/logos/${p.extra.statLogo}`,
                                 String(p.extra.statLogo).replace(/\.[^.]+$/, ""));
    }
    if (p.credentialDisplay === "mask_token") TOKEN_INFO_PLATFORMS.push(p.key);
  }
  for (const p of list) {
    if (!isCustomPlatform(p.key)) continue;
    CUSTOM_LABELS[p.key] = p.label;
    PLATFORM_LABEL[p.key] = p.label;
    PLATFORM_NAME_PREFIX[p.key] = p.namePrefix || p.label;
  }
  PLATFORM_ORDER.push(...fixed.filter((p) => p.addable)
    .sort((a, b) => (a.order || 100) - (b.order || 100)).map((p) => p.key));
  for (const p of fixed) {
    const t = p.auth?.type;
    if (t === "url-poll" && p.paste) OAUTH_PASTE_FALLBACK.push(p.key);
    // paste-only（百度搭子）：无 OAuth 入口，凭证框常驻（同 sms/custom）
    if (t === "sms" || t === "paste-only" || t === "wasm") MANUAL_PLATFORMS.push(p.key);
  }
}

/** 是否为自研 WASM 宿主执行的插件平台（凭证是插件原生 secret）。 */
const isWasmPlatform = (platform) => platformMeta(platform)?.auth?.type === "wasm";

/** 拉取平台 manifest（幂等）；页面初始化与各渲染入口 await 它。 */
function ensurePlatformMeta() {
  if (!_platformMetaPromise) {
    _platformMetaPromise = api("/api/platforms/meta")
      .then((res) => applyPlatformMeta(res.platforms || []))
      .catch((e) => { console.warn("[platforms] 清单加载失败", e); });
  }
  return _platformMetaPromise;
}

/** 强制重取平台清单：插件市场安装/启停/卸载后，添加账号下拉要立刻可用。 */
function refreshPlatformMeta() {
  _platformMetaPromise = null;
  return ensurePlatformMeta();
}

function platformLabel(platform) {
  if (isCustomPlatform(platform)) return CUSTOM_LABELS[platform] || platform;
  return PLATFORM_LABEL[platform] || platform || "";
}

/** 平台的备注名前缀（「添加账号」输入框默认值 / 前缀替换用） */
function platformNamePrefix(platform) {
  return PLATFORM_NAME_PREFIX[platform] || platformLabel(platform) || platform || "";
}

/** 静态资源 URL 带版本号破缓存（window.STATIC_VER 由模板注入；缺省则原样返回） */
function logoUrl(path, key) {
  const ver = (window.STATIC_VER || {})[key];
  return ver ? `${path}?v=${ver}` : path;
}

/* ---------- 内联 SVG 图标 ---------- */
const ICONS = {
  "check-shield": '<path d="M12 2.5 4.5 5.5v5.2c0 4.9 3.2 8.6 7.5 10.8 4.3-2.2 7.5-5.9 7.5-10.8V5.5L12 2.5z"/><path d="m8.7 11.8 2.4 2.4 4.4-4.4"/>',
  user: '<circle cx="12" cy="8" r="3.6"/><path d="M4.8 20c.9-3.4 3.8-5.2 7.2-5.2s6.3 1.8 7.2 5.2"/>',
  users: '<circle cx="9.5" cy="8.5" r="3.2"/><path d="M3.5 19.5c.8-3 3.2-4.7 6-4.7s5.2 1.7 6 4.7"/><path d="M15.5 5.6a3.2 3.2 0 0 1 0 5.8"/><path d="M17.5 15.2c1.7.6 2.9 2 3.4 4.3"/>',
  "user-plus": '<circle cx="10" cy="8" r="3.4"/><path d="M3.8 19.6c.9-3.2 3.4-4.9 6.2-4.9 1.3 0 2.5.3 3.5 1"/><path d="M18.5 13.5v6M15.5 16.5h6"/>',
  folder: '<path d="M3.5 6.5c0-1.1.9-2 2-2h4l2 2.5h7c1.1 0 2 .9 2 2v8.5c0 1.1-.9 2-2 2h-13c-1.1 0-2-.9-2-2v-11z"/>',
  "folder-plus": '<path d="M3.5 6.5c0-1.1.9-2 2-2h4l2 2.5h7c1.1 0 2 .9 2 2v8.5c0 1.1-.9 2-2 2h-13c-1.1 0-2-.9-2-2v-11z"/><path d="M12 10.5v5M9.5 13h5"/>',
  trash: '<path d="M4.5 6.5h15"/><path d="M9 6.5V5c0-.8.7-1.5 1.5-1.5h3c.8 0 1.5.7 1.5 1.5v1.5"/><path d="M6.5 6.5 7.3 19c.1 1 .9 1.7 1.9 1.7h5.6c1 0 1.8-.7 1.9-1.7l.8-12.5"/><path d="M10 10.5v6M14 10.5v6"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  play: '<path d="M7 5.2v13.6c0 .8.9 1.3 1.6.9l10.5-6.8c.6-.4.6-1.4 0-1.8L8.6 4.3c-.7-.4-1.6.1-1.6.9z"/>',
  pause: '<rect x="6.5" y="5" width="3.6" height="14" rx="1"/><rect x="13.9" y="5" width="3.6" height="14" rx="1"/>',
  power: '<path d="M12 3.5v8"/><path d="M6.8 6.8a7.3 7.3 0 1 0 10.4 0"/>',
  cog: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.04.04a2 2 0 1 1-2.83 2.83l-.04-.04a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.09A1.7 1.7 0 0 0 8.98 19.4a1.7 1.7 0 0 0-1.87.34l-.04.04a2 2 0 1 1-2.83-2.83l.04-.04a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 8.98a1.7 1.7 0 0 0-.34-1.87l-.04-.04a2 2 0 1 1 2.83-2.83l.04.04a1.7 1.7 0 0 0 1.87.34h.08A1.7 1.7 0 0 0 10 3.09V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1.03 1.56 1.7 1.7 0 0 0 1.87-.34l.04-.04a2 2 0 1 1 2.83 2.83l-.04.04a1.7 1.7 0 0 0-.34 1.87v.08a1.7 1.7 0 0 0 1.56 1.03H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51.88z"/>',
  list: '<path d="M8.5 6.5h12M8.5 12h12M8.5 17.5h12"/><circle cx="4.5" cy="6.5" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="17.5" r="1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20 11.5A8 8 0 0 0 6.3 6.3L4.5 8"/><path d="M4.5 4v4h4"/><path d="M4 12.5a8 8 0 0 0 13.7 5.2l1.8-1.7"/><path d="M19.5 20v-4h-4"/>',
  // 撤销上一轮删除（回溯到快照）：逆时针箭头 + 时钟指针
  history: '<path d="M4.2 11.5A8 8 0 1 1 6.4 17"/><path d="M4.2 5.5v6h6"/><path d="M12 7.8v4.6l3.4 2"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5.5 14.5c-1.1 0-2-.9-2-2v-7c0-1.1.9-2 2-2h7c1.1 0 2 .9 2 2"/>',
  "chevron-down": '<path d="m6.5 9.5 5.5 5.5 5.5-5.5"/>',
  "check-circle": '<circle cx="12" cy="12" r="8.5"/><path d="m8.5 12.2 2.4 2.4 4.6-4.8"/>',
  "x-circle": '<circle cx="12" cy="12" r="8.5"/><path d="m9.2 9.2 5.6 5.6M14.8 9.2l-5.6 5.6"/>',
  shield: '<path d="M12 2.5 4.5 5.5v5.2c0 4.9 3.2 8.6 7.5 10.8 4.3-2.2 7.5-5.9 7.5-10.8V5.5L12 2.5z"/>',
  pencil: '<path d="M14.5 5.5 18.5 9.5 8.5 19.5H4.5v-4L14.5 5.5z"/><path d="m13 7 4 4"/>',
  box: '<path d="M12 2.8 20.5 7v10L12 21.2 3.5 17V7L12 2.8z"/><path d="M3.7 7.2 12 11.5l8.3-4.3"/><path d="M12 11.5v9.5"/>',
cpu: '<rect x="7" y="7" width="10" height="10" rx="1.5"/><rect x="10.2" y="10.2" width="3.6" height="3.6" rx="0.6"/><path d="M10 3.5v3M14 3.5v3M10 17.5v3M14 17.5v3M3.5 10h3M3.5 14h3M17.5 10h3M17.5 14h3"/>',
  gauge: '<path d="M4 18a8 8 0 1 1 16 0"/><path d="m12 18 4.5-6.5"/><circle cx="12" cy="18" r="1.4"/>',
  coins: '<ellipse cx="9" cy="7" rx="5.5" ry="2.5"/><path d="M3.5 7v4c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5V7"/><path d="M3.5 11v4c0 1.4 2.5 2.5 5.5 2.5 1 0 2-.1 2.8-.4"/><ellipse cx="15.5" cy="15.5" rx="5" ry="2.3"/><path d="M10.5 15.5v4c0 1.3 2.2 2.3 5 2.3s5-1 5-2.3v-4"/>',
  server: '<rect x="3.5" y="4" width="17" height="6.5" rx="2"/><rect x="3.5" y="13.5" width="17" height="6.5" rx="2"/><path d="M7 7.2h.01M7 16.7h.01"/>',
  zap: '<path d="M13 2.5 5 13.5h6l-1 8 8-11h-6l1-8z"/>',
  pulse: '<path d="M3.5 12h3l2-6 4 12 2-6h6"/>',
  sparkle: '<path d="M12 3.5c.7 3.9 2.6 5.8 6.5 6.5-3.9.7-5.8 2.6-6.5 6.5-.7-3.9-2.6-5.8-6.5-6.5 3.9-.7 5.8-2.6 6.5-6.5z"/><path d="M18.5 15.5c.3 1.7 1.1 2.5 2.8 2.8-1.7.3-2.5 1.1-2.8 2.8-.3-1.7-1.1-2.5-2.8-2.8 1.7-.3 2.5-1.1 2.8-2.8z"/>',
  key: '<circle cx="8" cy="15.5" r="4"/><path d="m10.8 12.7 8-8"/><path d="M16.5 7l2.5 2.5M14 9.5l2.5 2.5"/>',
  gift: '<rect x="3.5" y="8.5" width="17" height="12" rx="1.5"/><path d="M3.5 12.5h17M12 8.5V20.5"/><path d="M12 8.5C12 6 10.5 4 8.5 4S6 5.5 6 7s1.5 1.5 3 1.5h3zM12 8.5C12 6 13.5 4 15.5 4S18 5.5 18 7s-1.5 1.5-3 1.5h-3z"/>',
  // 「?」帮助图标：把解释收进气泡，界面上只留一个图标
  help: '<circle cx="12" cy="12" r="8.5"/><path d="M9.7 9.4a2.4 2.4 0 0 1 4.6.9c0 1.6-2.3 1.9-2.3 3.4"/><path d="M12 16.6h.01"/>',
  // 流向图的两端：客户端用电脑，入口模型用门（「入口」的具象化）
  desktop: '<rect x="2.5" y="4.5" width="19" height="11.5" rx="1.8"/><path d="M8.5 19.5h7M12 16v3.5"/>',
  gateway: '<path d="M4.5 20.5V9.6c0-1.2.8-1.9 1.7-2.4L12 3.2l5.8 4c.9.5 1.7 1.2 1.7 2.4v10.9"/><path d="M9 20.5v-6h6v6"/>',
  // 主题切换（与 _icons.html 的 moon/sun 保持一致）
  moon: '<path d="M20 14.2A8.2 8.2 0 0 1 9.8 4a8.5 8.5 0 1 0 10.2 10.2z"/>',
  sun: '<circle cx="12" cy="12" r="4.2"/><path d="M12 2.8v2.2M12 19v2.2M2.8 12h2.2M19 12h2.2M5.5 5.5l1.6 1.6M16.9 16.9l1.6 1.6M18.5 5.5l-1.6 1.6M7.1 16.9l-1.6 1.6"/>',
};

/* 填充风格图标：外部图标库原样引入（viewBox 非 24，靠 fill 上色）。
   与描边图标分开放，避免破坏 svgIcon 的 stroke 约定。 */
const FILL_ICONS = {
  // 「刷新额度」专用：单色填充循环箭头，与「重置设备号并重试签到」的描边 refresh 区分
  "refresh-fill": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M958.72 225.856l-82.688 211.136-13.76 35.2c-3.776 9.728-14.784 14.528-24.512 10.688l-35.2-13.76L591.36 386.368C581.632 382.528 576.832 371.584 580.672 361.856l13.76-35.2c3.776-9.728 14.784-14.528 24.512-10.688l174.912 68.544c-50.56-124.416-171.584-212.672-314.112-212.672-187.84 0-340.16 152.32-340.16 340.16s152.256 340.16 340.16 340.16c148.032 0 273.6-94.72 320.384-226.752l79.296 0c-49.408 174.4-209.408 302.336-399.68 302.336C250.112 927.744 64 741.632 64 512s186.112-415.744 415.744-415.744c157.056 0 293.376 87.296 363.968 215.872l44.608-113.856c3.776-9.728 14.784-14.528 24.512-10.688l35.2 13.76C957.696 205.184 962.496 216.128 958.72 225.856z"/>',
  },
  // 统计块水印字形：同时用作账号列表的平台 logo（靠 color 上色）
  "stat-points": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M326.217143 938.666667c-161.645714 0-288.426667-66.072381-288.426667-150.430477V235.76381c0-84.358095 126.780952-150.430476 288.426667-150.430477s288.426667 66.072381 288.426667 150.430477v100.693333c0 6.826667-5.36381 12.190476-12.190477 12.190476s-12.190476-5.36381-12.190476-12.190476V235.76381c0-68.266667-120.929524-126.049524-264.045714-126.049524S62.171429 167.497143 62.171429 235.76381v552.47238c0 68.266667 120.929524 126.049524 264.045714 126.049524 52.906667 0 104.350476-7.558095 147.992381-22.186666a12.190476 12.190476 0 0 1 7.558095 23.161904c-46.08 15.36-99.961905 23.405714-155.550476 23.405715z"/><path d="M326.217143 494.933333c-161.645714 0-288.426667-66.072381-288.426667-150.430476 0-6.826667 5.36381-12.190476 12.190476-12.190476s12.190476 5.36381 12.190477 12.190476c0 68.266667 120.929524 126.049524 264.045714 126.049524 26.331429 0 52.419048-1.950476 77.287619-5.607619a12.190476 12.190476 0 1 1 3.657143 24.137143c-26.331429 3.900952-53.394286 5.851429-80.944762 5.851428zM326.217143 605.866667c-161.645714 0-288.426667-66.072381-288.426667-150.430477 0-6.826667 5.36381-12.190476 12.190476-12.190476s12.190476 5.36381 12.190477 12.190476c0 68.266667 120.929524 126.049524 264.045714 126.049524 11.215238 0 22.186667-0.24381 32.914286-0.975238 6.826667-0.975238 12.434286 4.632381 12.921904 11.459048 0.487619 6.826667-4.632381 12.434286-11.459047 12.921905-11.215238 0.487619-22.674286 0.975238-34.377143 0.975238zM326.217143 716.8c-161.645714 0-288.426667-66.072381-288.426667-150.430476 0-6.826667 5.36381-12.190476 12.190476-12.190476s12.190476 5.36381 12.190477 12.190476c0 68.266667 120.929524 126.049524 264.045714 126.049524 10.971429 0 21.699048-0.24381 32.426667-0.975238 7.070476-0.731429 12.434286 4.632381 12.921904 11.459047 0.487619 6.826667-4.632381 12.434286-11.459047 12.921905-11.215238 0.487619-22.430476 0.975238-33.889524 0.975238zM326.217143 827.733333c-161.645714 0-288.426667-66.072381-288.426667-150.430476 0-6.826667 5.36381-12.190476 12.190476-12.190476s12.190476 5.36381 12.190477 12.190476c0 68.266667 120.929524 126.049524 264.045714 126.049524 23.649524 0 47.299048-1.462857 69.973333-4.632381 6.826667-1.219048 12.921905 3.900952 13.653334 10.48381s-3.900952 12.921905-10.48381 13.653333c-23.893333 3.169524-48.274286 4.87619-73.142857 4.87619z"/><path d="M326.217143 385.950476c-161.645714 0-288.426667-66.072381-288.426667-150.430476s126.780952-150.430476 288.426667-150.430476S614.64381 151.161905 614.64381 235.52c0 84.601905-126.780952 150.430476-288.426667 150.430476z m0-276.23619C183.100952 109.714286 62.171429 167.497143 62.171429 235.76381s120.929524 126.049524 264.045714 126.049523 264.045714-57.782857 264.045714-126.049523S469.333333 109.714286 326.217143 109.714286zM681.447619 938.666667c-167.984762 0-304.761905-136.777143-304.761905-304.761905s136.777143-304.761905 304.761905-304.761905 304.761905 136.777143 304.761905 304.761905-136.533333 304.761905-304.761905 304.761905z m0-585.142857c-154.575238 0-280.380952 125.805714-280.380952 280.380952s125.805714 280.380952 280.380952 280.380952 280.380952-125.805714 280.380952-280.380952-125.805714-280.380952-280.380952-280.380952z"/><path d="M681.447619 598.064762a11.459048 11.459048 0 0 1-8.533333-3.657143l-59.245715-59.245714c-4.87619-4.87619-4.87619-12.434286 0-17.310476s12.434286-4.87619 17.310477 0l50.468571 50.468571 50.468571-50.468571c4.87619-4.87619 12.434286-4.87619 17.310477 0s4.87619 12.434286 0 17.310476l-59.245715 59.245714a11.459048 11.459048 0 0 1-8.533333 3.657143zM760.685714 628.540952h-158.232381c-6.826667 0-12.190476-5.36381-12.190476-12.190476s5.36381-12.190476 12.190476-12.190476h158.232381c6.826667 0 12.190476 5.36381 12.190476 12.190476s-5.607619 12.190476-12.190476 12.190476zM760.685714 689.249524h-158.232381c-6.826667 0-12.190476-5.36381-12.190476-12.190476s5.36381-12.190476 12.190476-12.190477h158.232381c6.826667 0 12.190476 5.36381 12.190476 12.190477s-5.607619 12.190476-12.190476 12.190476z"/><path d="M681.447619 753.127619c-6.826667 0-12.190476-5.36381-12.190476-12.190476v-155.062857c0-6.826667 5.36381-12.190476 12.190476-12.190476s12.190476 5.36381 12.190476 12.190476v155.062857c0 6.826667-5.36381 12.190476-12.190476 12.190476z"/><path d="M841.630476 777.264762c-2.681905 0-5.36381-0.975238-7.801905-2.681905a12.04419 12.04419 0 0 1-1.706666-17.066667c51.2-62.415238 58.514286-151.161905 18.041905-220.891428-40.228571-69.729524-120.685714-107.76381-200.411429-94.841905a11.946667 11.946667 0 0 1-13.897143-9.99619c-0.975238-6.582857 3.413333-12.921905 9.996191-13.897143 89.478095-14.872381 180.175238 28.281905 225.523809 106.544762 45.348571 78.506667 37.059048 178.468571-20.48 248.685714-2.194286 2.681905-5.607619 4.144762-9.264762 4.144762zM681.935238 853.089524c-77.531429 0-150.918095-41.20381-190.415238-109.470476-45.348571-78.506667-37.059048-178.468571 20.48-248.685715 4.144762-5.12 11.946667-6.095238 17.066667-1.706666 5.12 4.144762 6.095238 11.946667 1.706666 17.066666-51.2 62.415238-58.514286 151.161905-18.041904 220.891429 40.228571 69.729524 120.685714 107.76381 200.411428 94.841905 6.826667-0.975238 12.921905 3.413333 13.897143 9.99619 0.975238 6.582857-3.413333 12.921905-9.99619 13.897143-11.702857 2.194286-23.405714 3.169524-35.108572 3.169524z"/><path d="M477.379048 298.422857a12.312381 12.312381 0 0 1-5.607619-23.161905c22.918095-11.459048 36.571429-25.35619 37.546666-38.278095 0.975238-12.921905-10.971429-24.380952-20.967619-31.451428-38.278095-27.062857-115.809524-41.691429-193.340952-36.571429a12.385524 12.385524 0 0 1-12.921905-11.459048c-0.487619-6.826667 4.632381-12.434286 11.459048-12.921904 83.870476-5.607619 165.790476 10.48381 208.944762 40.96 27.550476 19.504762 32.182857 39.740952 31.207619 53.150476-1.219048 15.60381-10.971429 38.278095-50.956191 58.270476a8.533333 8.533333 0 0 1-5.363809 1.462857zM325.729524 327.92381c-71.68 0-138.48381-15.60381-176.030476-42.179048-27.794286-19.748571-32.182857-39.740952-31.207619-53.150476 1.219048-15.60381 10.971429-38.521905 50.95619-58.270476 6.095238-3.169524 13.409524-0.731429 16.335238 5.363809s0.487619 13.409524-5.363809 16.335238c-22.918095 11.459048-36.571429 25.35619-37.546667 38.278095-0.975238 12.921905 10.971429 24.380952 20.967619 31.451429 38.278095 27.062857 115.809524 41.691429 193.340952 36.571429 6.826667 0 12.434286 4.632381 12.921905 11.459047s-4.632381 12.434286-11.459047 12.921905c-10.971429 0.731429-22.186667 1.219048-32.914286 1.219048z"/>',
  },
  "stat-workbuddy": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M218.624 1022.976h138.752l-1.024-2.048H189.952c9.216 1.024 18.944 2.048 28.672 2.048z"/><path d="M1021.952 1.024H2.048v1020.416h187.904c-18.944-2.56-36.864-7.168-53.76-14.336-7.168-40.96 0-76.288 19.968-99.328 6.656-7.68 7.168-8.192 5.632-20.992-2.56-24.064-3.584-48.64-2.56-72.704l1.024-18.944-28.16-50.176c-44.032-78.336-72.192-143.872-82.944-194.048-5.632-27.648-5.12-39.936 1.536-48.64 4.096-5.632 18.432-11.264 34.816-14.336 42.496-7.68 134.656-0.512 237.568 17.408l10.752 2.048 23.552-20.992c38.912-34.304 65.024-53.76 112.64-83.456 49.664-31.232 105.984-56.832 168.96-76.8l20.48-6.656 11.264-29.184c39.936-105.472 80.896-182.784 110.08-208.896 10.24-8.704 10.752-9.216 17.92-9.728 11.776-1.024 23.04 4.608 41.472 21.504 43.52 39.424 103.936 120.32 141.312 189.44l14.336 26.624 20.48 10.24 4.608 2.56v155.136c-59.392-58.88-147.456-79.36-226.816-52.224-20.992 7.168-43.52 19.968-88.576 46.08l-259.584 150.016c-45.056 26.112-67.584 38.912-83.968 53.76-67.072 58.88-92.16 152.576-63.488 237.568 7.168 20.992 19.968 43.52 46.08 88.576l12.288 20.992h666.112V1.024z m-397.824 975.36c-25.088 14.336-56.832 5.632-71.168-18.944l-55.808-96.768c-14.336-25.088-5.632-56.832 18.944-71.168 25.088-14.336 56.832-5.632 71.168 18.944l55.808 96.768c14.336 25.088 5.632 56.832-18.944 71.168z m283.136-163.328c-25.088 14.336-56.832 5.632-71.168-18.944l-55.808-96.768c-14.336-25.088-5.632-56.832 18.944-71.168 25.088-14.336 56.832-5.632 71.168 18.944l55.808 96.768c14.336 25.088 5.632 56.832-18.944 71.168z"/>',
  },
  "stat-trae": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M981.333333 847.061333H176.768v-133.973333H42.666667V176.64h938.666666v670.421333z m-804.565333-133.973333h670.464V310.656H176.768v402.346667zM512 509.781333l-94.848 94.805334-94.805333-94.805334 94.805333-94.805333 94.848 94.805333z m268.16-0.042666l-94.805333 94.805333-94.805334-94.805333 94.805334-94.848 94.805333 94.848z"/>',
  },
  // ZCode 统计块字形（官方 Z 标，靠 color 上色；与账号行图片 logo 同一品牌图形）
  "stat-zcode": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M515.072 154.624L437.76 259.584H107.52l77.312-104.96h330.24z m397.312 607.232l-77.312 104.96H505.856l77.312-104.96h329.216z m26.624-607.232L414.208 867.328H83.968L608.768 154.624h330.24z"/>',
  },
  // 「最近到期」统计块：日历时钟水印（iconfont 原样引入，靠 fill 上色）
  "stat-expire": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M336.2 145.5h249.1v50H336.2z"/><path d="M852.5 500.1c-12.3-12.3-25.7-23.2-39.9-32.5V205c0-32.8-26.7-59.5-59.5-59.5h-65.6v50h65.6c5.2 0 9.5 4.2 9.5 9.5v107H149.9V205c0-5.2 4.2-9.5 9.5-9.5H234v-50h-74.7c-32.8 0-59.5 26.7-59.5 59.5v541.9c0 32.8 26.7 59.5 59.5 59.5h299.9c10.5 17.5 23.3 33.9 38.1 48.8 47.4 47.4 110.5 73.5 177.5 73.5s130.1-26.1 177.5-73.5S926 744.7 926 677.6c0-67-26.1-130.1-73.5-177.5zM159.3 756.4c-5.2 0-9.5-4.2-9.5-9.5V362h612.7v80.2c-27.7-10.3-57.3-15.7-87.7-15.7-67.1 0-130.1 26.1-177.5 73.5-47.4 47.4-73.5 110.5-73.5 177.5 0 27.2 4.3 53.7 12.5 78.7h-277z m515.6 122.3c-61.9 0-117.4-28.1-154.3-72.3-12.5-15-22.9-31.8-30.7-50-10.3-24.2-16.1-50.8-16.1-78.7 0-110.9 90.2-201.1 201.1-201.1 31.4 0 61.2 7.2 87.7 20.1 18.4 9 35.3 20.6 50 34.5 39 36.7 63.4 88.8 63.4 146.4 0 110.9-90.2 201.1-201.1 201.1z"/><path d="M591 562.8h-37.4v50h39.3c4.8 30.5 18.1 56.1 36.6 72.1-18.4 16-31.8 41.6-36.6 72.1h-39.3v50H796.2v-50h-39.3c-4.8-30.5-18.1-56.1-36.6-72.1 18.4-16 31.8-41.6 36.6-72.1h39.3v-50H591zM643.9 757c5.7-23.9 18.9-39.9 31.1-39.9 12.1 0 25.4 16 31.1 39.9h-62.2z m31-104.3c-12.1 0-25.4-16-31.1-39.9H706c-5.7 23.9-18.9 39.9-31.1 39.9zM285.1 229.1c13.8 0 25-11.2 25-25V124c0-6.9-2.8-13.2-7.3-17.7S292 99 285.1 99c-13.8 0-25 11.2-25 25v80c0 13.9 11.2 25.1 25 25.1zM636.5 229.1c13.8 0 25-11.2 25-25V124c0-6.9-2.8-13.2-7.3-17.7S643.4 99 636.5 99c-13.8 0-25 11.2-25 25v80c0 13.9 11.1 25.1 25 25.1z"/>',
  },
  // 自定义提供商 favicon 抓取失败的回退图标（API 接口窗口字形，iconfont
  // 原样引入，靠 fill 上色；平台树上代表「这是个接入的中转服务」）
  "api-provider": {
    viewBox: "0 0 1024 1024",
    body: '<path d="M53.333333 384a32 32 0 0 0 64 0h-64z m853.333334 0a32 32 0 0 0 64 0h-64zM117.333333 384V298.666667h-64v85.333333h64z m0-85.333333c0-56.746667 18.773333-101.546667 49.28-132.053334C197.162667 136.106667 241.92 117.333333 298.666667 117.333333v-64c-71.253333 0-133.12 23.893333-177.28 68.053334C77.226667 165.504 53.333333 227.413333 53.333333 298.666667h64zM298.666667 117.333333h426.666666v-64H298.666667v64z m426.666666 0c56.746667 0 101.546667 18.773333 132.053334 49.28C887.893333 197.162667 906.666667 241.92 906.666667 298.666667h64c0-71.253333-23.893333-133.12-68.053334-177.28C858.496 77.226667 796.586667 53.333333 725.333333 53.333333v64zM906.666667 298.666667v85.333333h64V298.666667h-64zM117.333333 640a32 32 0 1 0-64 0h64z m853.333334 0a32 32 0 0 0-64 0h64z m-917.333334 0v85.333333h64v-85.333333h-64z m0 85.333333c0 71.253333 23.893333 133.12 68.053334 177.28C165.504 946.773333 227.413333 970.666667 298.666667 970.666667v-64c-56.746667 0-101.546667-18.773333-132.053334-49.28C136.106667 826.837333 117.333333 782.08 117.333333 725.333333h-64zM298.666667 970.666667h426.666666v-64H298.666667v64z m426.666666 0c71.253333 0 133.12-23.893333 177.28-68.053334C946.773333 858.496 970.666667 796.586667 970.666667 725.333333h-64c0 56.746667-18.773333 101.546667-49.28 132.053334-30.549333 30.506667-75.306667 49.28-132.053334 49.28v64zM970.666667 725.333333v-85.333333h-64v85.333333h64zM301.909333 367.402667a32 32 0 0 0-32.085333 55.381333l32.085333-55.381333zM512 526.08l-16.042667 27.690667a32 32 0 0 0 32.085334 0L512 526.08z m240.469333-102.442667a32 32 0 0 0-32.085333-55.381333l32.085333 55.381333z m-482.645333-0.853333l226.133333 130.986667 32.085334-55.381334-226.133334-130.986666-32.085333 55.381333z m258.218667 130.986667l224.426666-130.133334-32.085333-55.381333-224.426667 130.133333 32.085334 55.381334z"/><path d="M480 758.186667a32 32 0 0 0 64 0h-64z m64-232.533334a32 32 0 1 0-64 0h64z m0 232.533334v-232.533334h-64v232.533334h64z"/><path d="M459.093333 268.373333l15.573334 27.946667 0.341333-0.170667-15.914667-27.776z m-136.533333 75.946667l15.530667 27.989333-15.530667-27.989333z m0 335.786667l15.573333-27.946667-0.213333-0.128-15.36 28.074667z m136.533333 75.946666l15.616-27.946666h-0.042666l-15.573334 27.946666z m106.24 0l15.445334 28.032 0.128-0.085333-15.573334-27.946667z m136.533334-75.946666l-15.530667-27.989334 15.530667 27.989334z m0-335.786667l-15.573334 27.946667 0.213334 0.128 15.36-28.074667z m-136.533334-75.946667l-15.786666 27.861334 0.213333 0.085333 15.573333-27.946667z m-121.813333-27.946666l-136.533333 75.946666 31.146666 55.893334 136.533334-75.946667-31.146667-55.893333z m-136.533333 75.946666c-21.504 11.946667-39.296 31.701333-51.626667 52.565334-12.373333 20.906667-21.12 46.08-21.12 70.954666h64c0-10.581333 4.053333-24.618667 12.202667-38.4 8.106667-13.781333 18.474667-24.106667 27.648-29.184l-31.061334-55.978666zM234.24 439.893333v144.64h64v-144.64h-64z m0 144.64c0 24.746667 8.533333 49.92 20.906667 70.869334 12.288 20.949333 30.165333 40.789333 52.053333 52.778666l30.72-56.149333c-9.258667-5.077333-19.541333-15.36-27.605333-29.013333-8.064-13.738667-12.074667-27.818667-12.074667-38.485334h-64z m72.746667 123.52l136.533333 75.946667 31.146667-55.893333-136.533334-75.946667-31.146666 55.893333z m136.533333 75.946667c20.48 11.434667 45.397333 16.213333 68.522667 16.213333 23.168 0 48.128-4.778667 68.693333-16.128l-30.848-56.064c-8.832 4.864-22.485333 8.192-37.845333 8.192s-28.8-3.328-37.333334-8.106666l-31.232 55.893333z m137.386667 0l136.533333-75.946667-31.146667-55.893333-136.533333 75.946667 31.146667 55.893333z m136.533333-75.946667c21.504-11.946667 39.338667-31.701333 51.626667-52.565333 12.373333-20.906667 21.12-46.08 21.12-70.954667h-64c0 10.581333-4.053333 24.618667-12.202667 38.4-8.106667 13.781333-18.474667 24.106667-27.648 29.184l31.061333 55.978667zM790.186667 584.533333v-144.64h-64v144.64h64z m0-144.64c0-24.746667-8.533333-49.92-20.906667-70.869333-12.288-20.949333-30.165333-40.789333-52.053333-52.778667l-30.72 56.149334c9.258667 5.077333 19.541333 15.36 27.605333 29.013333 8.064 13.738667 12.074667 27.818667 12.074667 38.485333h64z m-72.746667-123.52l-136.533333-75.946666-31.146667 55.893333 136.533333 75.946667 31.146667-55.893334z m-136.362667-75.861333c-20.650667-11.690667-45.738667-16.64-69.034666-16.64-23.253333 0-48.298667 4.949333-68.864 16.725333l31.829333 55.552c8.448-4.864 21.76-8.277333 37.034667-8.277333 15.232 0 28.757333 3.413333 37.546666 8.362667l31.488-55.722667z"/>',
  },
};

/** 生成内联 SVG 图标 HTML */
function svgIcon(name, cls = "") {
  const fill = FILL_ICONS[name];
  if (fill) {
    return `<svg class="icon ${cls}" viewBox="${fill.viewBox}" fill="currentColor" aria-hidden="true">${fill.body}</svg>`;
  }
  return `<svg class="icon ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;
}

/** 平台 logo：优先官方图片 logo（Trae 深色），其次统计块同款字形（WorkBuddy）；
    未知平台回退到通用图标，避免空白 */
function platformIcon(platform, cls = "") {
  const label = platformLabel(platform) || "平台";
  /* 自定义提供商：用自动抓取的站点图标（favicon），加载失败回退通用图标 */
  if (isCustomPlatform(platform)) {
    const pid = String(platform).split(":")[1] || "";
    return `<img class="platform-icon ${cls}" src="/api/providers/${encodeURIComponent(pid)}/icon"
      alt="${esc(label)}" title="${esc(label)}" draggable="false"
      onerror="customIconFallback(this)">`;
  }
  const src = PLATFORM_LOGO[platform];
  if (src) {
    return `<img class="platform-icon ${platform} ${cls}" src="${src}" alt="${esc(label)}" title="${esc(label)}" draggable="false">`;
  }
  const glyph = PLATFORM_GLYPH[platform];
  if (!glyph) {
    return `<span class="platform-icon group ${cls}">${svgIcon("folder")}</span>`;
  }
  return `<span class="platform-icon ${platform} ${cls}" role="img" aria-label="${esc(label)}" title="${esc(label)}">${svgIcon(glyph)}</span>`;
}

/* 自定义提供商图标加载失败（404/尚未抓到）→ 退回 API 接口窗口字形
   （svgIcon("api-provider")，代表「这是个接入的中转服务」，不是普通分组）。
   供 platformIcon 生成内联 onerror 用；无缓存的提供商同时会触发服务端懒重抓。 */
window.customIconFallback = function (img) {
  if (!img || !img.parentNode) return;
  const span = document.createElement("span");
  span.className = "platform-icon group";
  span.setAttribute("role", "img");
  span.setAttribute("aria-label", img.getAttribute("alt") || "");
  span.setAttribute("title", img.getAttribute("title") || "");
  span.innerHTML = svgIcon("api-provider");
  img.replaceWith(span);
};

/** 图标值 → 可加载 URL：远程 / data URI、站内路径、static/logos 下的文件名。 */
function assetIconSrc(value) {
  const raw = String(value || "").trim();
  if (!raw) return "";
  if (/^(https?:\/\/|data:image\/|\/api\/|\/static\/)/i.test(raw)) return raw;
  if (/^[A-Za-z0-9._-]+\.(svg|png|webp|jpe?g|gif)$/i.test(raw)) {
    return `/static/logos/${raw}`;
  }
  return "";
}

/** 单色图标：SVG 内是 currentColor，经 <img> 加载会被固定成黑色，改用 mask 上色。 */
function isMonoIcon(src) {
  return String(src || "").includes("/static/plugin-icons/mono/");
}

function monoIconMarkup(src, cls) {
  return `<span class="${cls} mono-icon" style="-webkit-mask-image:url('${esc(src)}');mask-image:url('${esc(src)}')"></span>`;
}

/** 插件运行时列表的行图标：优先插件自带 favicon，其次平台品牌图；
    停用的插件不在平台 meta 里，则用后端附带的本机品牌图兜底。 */
function pluginRowIcon(row, runtime = "wasm") {
  const platform = String(row?.platform || "");
  const icon = assetIconSrc(row?.icon);
  if (icon) {
    if (isMonoIcon(icon)) return monoIconMarkup(icon, "provider-icon");
    return `<img class="provider-icon" src="${esc(icon)}" alt="" loading="lazy"
      data-platform="${esc(platform)}" data-runtime="${esc(runtime)}"
      data-logo="${esc(row?.logo || "")}" onerror="pluginRowIconFallback(this)">`;
  }
  if (platform && platformMeta(platform)) return platformIcon(platform, "provider-icon");
  const logo = assetIconSrc(row?.logo);
  if (logo) {
    return `<img class="provider-icon" src="${esc(logo)}" alt="" loading="lazy">`;
  }
  return `<span class="platform-icon group provider-icon">${svgIcon(runtime === "wasm" ? "cpu" : "sparkle")}</span>`;
}

/** 远程 favicon 加载失败 → 退回平台品牌图 / 运行时字形，避免破图。 */
window.pluginRowIconFallback = function (img) {
  if (!img || !img.parentNode) return;
  const tpl = document.createElement("template");
  tpl.innerHTML = pluginRowIcon({
    platform: img.dataset.platform || "",
    logo: img.dataset.logo || "",
  }, img.dataset.runtime || "wasm");
  const node = tpl.content.firstElementChild;
  if (node) img.replaceWith(node);
};

/** 市场卡片图标加载失败 → 退回通用字形，避免破图。 */
window.marketIconFallback = function (img, fallback) {
  if (!img || !img.parentNode) return;
  const span = document.createElement("span");
  span.className = "market-icon-glyph";
  span.innerHTML = svgIcon(fallback || "folder");
  img.replaceWith(span);
};

/* ---------- 工具 ---------- */
async function api(url, opts = {}) {
  const resp = await fetch(url, {
    // FormData 上传（opts.form）不能预设 Content-Type：boundary 由浏览器生成
    headers: opts.form ? {} : { "Content-Type": "application/json" },
    ...opts,
    body: opts.form ? opts.form : (opts.body ? JSON.stringify(opts.body) : undefined),
  });
  if (resp.status === 302 || resp.redirected) { location.href = "/login"; throw new Error("未登录"); }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || data.error || `请求失败(${resp.status})`);
  return data;
}

function toast(msg, type = "") {
  const box = document.getElementById("toast-box");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  const icon = type === "err" ? "x-circle" : type === "warn" ? "clock" : "check-circle";
  el.innerHTML = `${svgIcon(icon)} <span></span>`;
  el.querySelector("span").textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function shortText(s, n = 60) {
  s = String(s ?? "").replace(/\s+/g, " ").trim();
  return s.length > n ? s.slice(0, n) + "…" : s;
}

/* ---------- 额度可视化工具 ---------- */
function fmtCredits(v) {
  const n = Number(v);
  if (!isFinite(n)) return "—";
  const rounded = Math.round(n * 100) / 100;
  return (rounded === 0 ? 0 : rounded).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function fmtDateTime(ts) {
  if (!ts) return "长期有效";
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime()) || d.getFullYear() >= 2099) return "长期有效";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/* ---------- ZCode 积分换算 ----------
   ZCode 上游额度以 **token** 计量，其它平台以「积分」计量。为在统计块/账号树里与
   其它平台**同口径**展示，按「1 积分 ≈ N Token」把 token 折算成积分
   （`credits = tokens / N`，N 由后端 config 注入 window.ZCODE_TOKENS_PER_CREDIT）。
   这是平台内部展示口径，不用于跨平台真实比价。数值兜底与后端默认值一致。 */
const ZCODE_TOKENS_PER_CREDIT = Number(window.ZCODE_TOKENS_PER_CREDIT) || 31874;
const ZCODE_UNIT_HINT = `1 积分 ≈ ${fmtCredits(ZCODE_TOKENS_PER_CREDIT)} Token`;

/** 把 ZCode 的 token 数折算成积分（数值）。 */
function zcodeTokensToCredits(tokens) {
  const n = Number(tokens);
  if (!isFinite(n)) return 0;
  return n / ZCODE_TOKENS_PER_CREDIT;
}

/** 「剩余 N（原始 token）」行内 HTML；无 token 数据返回空串。
    详情面板以**积分为主**，故这里把上游 token 作为次要信息附在积分后面。 */
function zcodeConvertedHtml(tokens) {
  if (tokens === null || tokens === undefined || !isFinite(Number(tokens))) return "";
  return `<span class="unit-conv" title="${esc(ZCODE_UNIT_HINT)}">（${fmtCredits(tokens)} token）</span>`;
}

/** 分片/账号到期文案：不足 1 天显示「Xh」（如 2 小时后 → 2h），否则走完整日期。 */
function fmtExpireShort(ts) {
  if (!ts) return "长期有效";
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime()) || d.getFullYear() >= 2099) return "长期有效";
  const left = ts - Date.now() / 1000;
  if (left > 0 && left < 86400) return `${Math.max(1, Math.ceil(left / 3600))}h`;
  return fmtDateTime(ts);
}

/** 到期紧迫度分档（用于分段条颜色）。 */
function creditTone(expiresAt) {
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
function toneClass(tone, platform) {
  return platform === "zcode" ? "zcode" : tone;
}

function creditTip(seg) {
  const src = seg.source || "积分";
  const kind = seg.kind ? `（${seg.kind}）` : "";
  const exp = fmtExpireShort(seg.expires_at);
  let extra = "";
  if (seg.expires_at) {
    const days = Math.max(0, Math.ceil((seg.expires_at - Date.now() / 1000) / 86400));
    extra = `（剩余 ${days} 天）`;
  }
  // ZCode 分片以 token 计量：主显换算后积分，附原始 token 与换算比
  if (seg.platform === "zcode") {
    const credits = fmtCredits(zcodeTokensToCredits(seg.remaining));
    return `${src}${kind}\n剩余：${credits}\n原始 token：${fmtCredits(seg.remaining)}\n到期：${exp}${extra}\n（${ZCODE_UNIT_HINT}）`;
  }
  return `${src}${kind}\n剩余：${fmtCredits(seg.remaining)}\n到期：${exp}${extra}`;
}

/** 额度到期分布条：每段一个色块，宽度按剩余量占比。 */
function creditBarHtml(segments, fallback, platform) {
  let list = (Array.isArray(segments) ? segments : []).filter((s) => s && Number(s.remaining) > 0);
  if (!list.length && Number(fallback) > 0) {
    list = [{ remaining: Number(fallback), source: "积分", expires_at: null }];
  }
  if (!list.length) return "";
  const total = list.reduce((sum, s) => sum + Math.max(0, Number(s.remaining) || 0), 0) || 1;
  const cells = list.map((seg) => {
    const amount = Math.max(0, Number(seg.remaining) || 0);
    const weight = Math.max(0.008, amount / total);
    const tip = esc(creditTip({ platform, ...seg })).replace(/"/g, "&quot;");
    return `<span class="credit-segment ${toneClass(creditTone(seg.expires_at), platform)}" data-tip="${tip}" style="flex:${weight.toFixed(4)} 1 0"></span>`;
  }).join("");
  return `<span class="credit-bar" role="img" aria-label="额度到期分布">${cells}</span>`;
}

/** 账号额度状态（用于树内联与额度页）。 */
function quotaState(q, platform) {
  if (!q) return { cls: "off", text: "未查询", bar: "" };
  if (q.expired) return { cls: "expired", text: "登录已失效", bar: "" };
  if (q.unlimited) return { cls: "unlimited", text: "不限量", bar: "" };
  if (!q.ok) {
    // 自定义提供商多数没有余额接口：查询失败不渲染成错误，显示 —（反代不受影响）
    if (isCustomPlatform(platform)) return { cls: "off", text: "—", bar: "" };
    return { cls: "fail", text: "查询失败", bar: "" };
  }
  const bar = creditBarHtml(q.segments, q.remaining, platform);
  if (platform === "zcode") {
    // 账号树「剩余」显示**换算后的积分**，与其它平台同口径；上游原始 token 放悬浮提示。
    const credits = fmtCredits(zcodeTokensToCredits(q.remaining));
    return { cls: "ok", bar,
             text: `剩余 ${credits}`,
             conv: credits,
             tokens: fmtCredits(q.remaining) };
  }
  return { cls: "ok", text: `剩余 ${fmtCredits(q.remaining)}`, bar };
}

/** 秒数转人类可读时长（冷却剩余时间用）。 */
function fmtDuration(sec) {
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

/** 模型消耗倍率显示文案：0.78 → "x0.78"；无数据（静态兜底表）返回空串。
    三平台上游字段名与格式各不相同（Trae consumption_rate / WorkBuddy credits
    串 "x0.79 credits" / Qoder price_factor），后端已统一成 rate 数值；这里统一
    加 x 前缀。量纲是各平台自定的相对值，只在同平台内可比，不可跨平台比价。 */
function fmtRate(rate) {
  if (rate === null || rate === undefined || !isFinite(rate)) return "";
  return `x${Number(rate).toFixed(2)}`;
}

/** 反代通道名（与后端 pool.CH_SOLO / CH_WORK 对齐）。 */
const PROXY_CHANNEL_LABEL = { solo: "通用积分", work: "Work 积分" };

/** 通道数组 → 「通用积分」「Work 积分 · 通用积分」文案。 */
function proxyChannelsText(list) {
  const names = (Array.isArray(list) ? list : []).map((c) => PROXY_CHANNEL_LABEL[c] || c);
  return names.join(" · ");
}

/** 账号反代运行态（与 API 反代页账号池同源）：
    cls 同 account-status 配色（ok/fail/warn/off），short 供行内徽章，long 供悬浮与展开面板。
    Trae 双积分池：一侧冷却时另一侧仍可服务（px.partial），此时不能报「账号不可用」
    ——余额还在却显示「冷却中：额度已用尽」会让用户以为账号废了（真实报障）。 */
function proxyStateOf(a) {
  const px = a.proxy || {};
  if (!a.enabled) return { cls: "off", short: "已停用", long: "已停用（不参与反代）" };
  if (a.proxy_enabled === false) return { cls: "off", short: "不反代", long: "未参与反代（可在账号编辑中开启）" };
  if (px.disabled) return { cls: "fail", short: "登录失效", long: `登录失效：${px.reason || "凭证无效"}，反代不再调度该账号` };
  if (px.cooling) {
    const left = px.cooldown_until ? fmtDuration(px.cooldown_until - Date.now() / 1000) : "";
    const models = Array.isArray(px.cooling_models) ? px.cooling_models : [];
    const cool = models.length ? models.join(" · ") : proxyChannelsText(px.cooling_channels);
    const usable = proxyChannelsText(px.usable_channels);
    const scope = models.length ? "模型" : "通道";
    if (px.partial) {
      return { cls: "ok", short: models.length ? "部分模型冷却" : "部分可用",
               long: `${cool || `部分${scope}`}冷却中：${px.reason || "未知原因"}`
                     + `${left ? `，约 ${left} 后自动恢复` : ""}；`
                     + `${models.length ? "其它模型" : (usable || "其余通道")}仍可正常反代` };
    }
    return { cls: "warn", short: "冷却中",
             long: `冷却中：${px.reason || "未知原因"}${cool ? `（${cool}）` : ""}`
                   + `${left ? `，约 ${left} 后自动恢复` : ""}` };
  }
  if (px.max_concurrency > 0 && px.in_flight >= px.max_concurrency) {
    // 并发满载（spec 声明上限）：选号会跳过本账号溢到其它账号/平台，这里让
    // 用户看到「忙」而不是「可用」，避免以为账号空闲却没被选中。
    return { cls: "warn", short: "并发满",
             long: `并发已满：进行中请求 ${px.in_flight}/${px.max_concurrency}，` +
                   `新请求自动改用其它账号或平台，请求结束即恢复` };
  }
  const busy = px.in_flight > 0 ? `，进行中请求 ${px.in_flight}` : "";
  return { cls: "ok", short: "可用", long: `反代可用${busy}` };
}

/** 账号额度详情 HTML（账号行展开面板）。 */
function quotaDetailHtml(a) {
  const q = a.quota;
  const platform = a.platform;
  const isZcode = platform === "zcode";
  const updated = a.quota_updated_at
    ? `<div class="quota-detail-updated">更新于 ${fmtTime(a.quota_updated_at)}</div>` : "";
  if (!q) {
    return `<div class="quota-card-hint muted">${updated}尚未查询额度，点击该账号行的「刷新」图标查询。</div>`;
  }
  const state = quotaState(q, platform);
  if (state.cls === "expired") {
    return `<div class="quota-card-hint expired">${updated}${esc(q.error || "登录已失效，请重新授权添加")}</div>`;
  }
  if (state.cls === "unlimited") {
    return `<div class="quota-card-hint unlimited">${updated}企业配额不限量${q.reset_at ? `，${fmtDateTime(q.reset_at)} 重置` : ""}</div>`;
  }
  if (!q.ok) {
    return `<div class="quota-card-hint fail">${updated}${esc(q.error || "查询失败")}</div>`;
  }
  const segs = (q.segments || []).map((s) => `
      <li class="quota-seg">
        <span class="quota-seg-dot ${toneClass(creditTone(s.expires_at), platform)}"></span>
        <span class="quota-seg-src">${esc(s.source || "积分")}${s.kind ? `<span class="quota-kind">${esc(s.kind)}</span>` : ""}</span>
        <span class="quota-seg-amt">${isZcode ? fmtCredits(zcodeTokensToCredits(s.remaining)) : fmtCredits(s.remaining)}${isZcode ? zcodeConvertedHtml(s.remaining) : ""}</span>
        <span class="quota-seg-exp">${fmtExpireShort(s.expires_at)}</span>
      </li>`).join("");
  return `
    <div class="quota-card-bar">
      <div class="quota-card-total">剩余 <b>${isZcode ? fmtCredits(zcodeTokensToCredits(q.remaining)) : fmtCredits(q.remaining)}</b>${isZcode ? zcodeConvertedHtml(q.remaining) : ""}</div>
      ${creditBarHtml(q.segments, q.remaining, platform) || '<span class="muted">暂无可用额度</span>'}
    </div>
    ${q.membership_expire ? `<div class="quota-card-meta">会员到期：${fmtExpireShort(q.membership_expire)}${q.membership_next_billing ? ` · 下次续费：${fmtDateTime(q.membership_next_billing)}` : ""}</div>` : ""}
    ${segs ? `<ul class="quota-seg-list">${segs}</ul>` : ""}`;
}

/* 通用 tooltip（原额度专用，现由 `data-tip` 全站共用）：事件委托，
   position:fixed 跟随指针。鼠标悬停即显示；触屏没有 hover，改成点按
   「?」图标就地弹出、点别处收起——否则移动端这些说明根本读不到。 */
const CreditTooltip = {
  el: null,
  init() {
    if (this.el) return;
    this.el = document.createElement("div");
    this.el.className = "credit-tooltip";
    this.el.hidden = true;
    document.body.appendChild(this.el);
    document.addEventListener("pointerover", (ev) => {
      if (ev.pointerType === "touch") return;   // 触屏走下面的点按逻辑
      const target = ev.target.closest?.("[data-tip]");
      if (!target) return;
      this.show(target, ev);
    });
    document.addEventListener("pointermove", (ev) => {
      if (this.el.hidden) return;
      if (ev.pointerType === "touch") return;
      this.move(ev.clientX, ev.clientY);
    });
    document.addEventListener("pointerout", (ev) => {
      if (ev.pointerType === "touch") return;
      if (ev.target.closest?.("[data-tip]")) this.el.hidden = true;
    });
    // 触屏：点「?」展开 / 再点收起；点空白处收起。
    // 触屏的 click 没有可靠的 clientX/Y，锚点改用图标自身的位置。
    document.addEventListener("click", (ev) => {
      if (ev.pointerType === "mouse" || ev.pointerType === undefined) return;
      const target = ev.target.closest?.("[data-tip]");
      if (!target) { this.el.hidden = true; return; }
      if (!this.el.hidden) { this.el.hidden = true; return; }
      const r = target.getBoundingClientRect();
      this.show(target, null, r);
    });
  },
  show(target, ev, anchorRect) {
    const text = target.dataset.tip;
    if (!text) return;
    this.el.textContent = text;
    this.el.hidden = false;
    const rect = anchorRect || target.getBoundingClientRect();
    this.move(ev ? ev.clientX : rect.x + rect.width / 2,
              ev ? ev.clientY : rect.bottom);
  },
  /** 把气泡摆到 (x, y) 的右下方；越界时翻到另一侧，并始终留在视口内。 */
  move(x0, y0) {
    const pad = 14;
    const rect = this.el.getBoundingClientRect();
    let x = x0 + pad;
    let y = y0 + pad;
    if (x + rect.width > window.innerWidth - 8) x = x0 - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = y0 - rect.height - pad;
    x = Math.min(Math.max(4, x), Math.max(4, window.innerWidth - rect.width - 4));
    y = Math.min(Math.max(4, y), Math.max(4, window.innerHeight - rect.height - 4));
    this.el.style.left = `${x}px`;
    this.el.style.top = `${y}px`;
  },
};

/** 「?」帮助图标：说明放在气泡里（data-tip），界面只留一个可聚焦的小图标。
    桌面端悬停看、移动端点按看；title 兜底给读屏和键盘用户。 */
function helpTip(text, extraCls = "") {
  return `<span class="help-tip${extraCls ? " " + extraCls : ""}" role="button" tabindex="0"
                data-tip="${esc(text)}" title="${esc(text)}"
                aria-label="${esc(text)}">${svgIcon("help")}</span>`;
}

/* 同步账号签到状态：行内徽章（桌面端显示）+ 展开面板「签到状态」行（移动端收纳处）。
   行内徽章在触屏/窄屏由 CSS 隐藏，避免挤占账号名；状态文案统一走这里更新。 */
function applyAccountStatus(node, cls, text) {
  const badge = node?.querySelector(".account-status");
  if (badge) {
    badge.className = `account-status ${cls}`;
    badge.textContent = text;
    badge.title = text;
  }
  const meta = node?.querySelector(".account-meta-status .meta-status");
  if (meta) {
    meta.className = `account-meta-value meta-status ${cls}`;
    meta.textContent = text;
  }
}

/** 账号行「签到状态」文案 → 徽章配色类。
    ZCode 语义特殊（见 renderAccount）；其它平台沿用 ok/fail。 */
/* 签到状态配色。
   优先用后端落库的**真实布尔** last_ok——文案是各平台自己写的（「今日已签到」
   「每日活跃完成（网页通道 1 段输出）」…），靠关键字猜必然漏，漏了就误报红色。
   仅旧数据（last_ok 为 NULL）才退回文案判定，保持历史行为。 */
function statusClassFor(platform, status, ok) {
  const s = status || "";
  // ZCode「发现可领」是待办态（绿底金字）：既不是成功也不是失败，先于 ok 判定
  if (platform === "zcode" && s.includes("发现") && s.includes("可领")) return "claimable";
  // 真布尔或 SQLite 的 0/1 都算权威结果（后端已按 enabled 的约定转布尔，这里再兜一层）
  if (typeof ok === "boolean" || ok === 0 || ok === 1) return ok ? "ok" : "fail";
  if (s.includes("失败") || s.includes("失效") || s.includes("异常")) return "fail";
  if (platform === "zcode") return "ok";
  return (s.includes("成功") || s.includes("已签") || s.includes("已领")
          || s.includes("完成")) ? "ok" : "fail";
}

