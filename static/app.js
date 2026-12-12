/* AI福利自动签到系统 前端逻辑 */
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

/* ---------- 自定义提供商管理（新建 / 编辑 / 删除） ---------- */
const ProviderModal = {
  /** 编辑目标：null = 新建；custom:<id> = 编辑该提供商 */
  editing: null,
  providers: [],
  open() {
    this.editing = null;
    const row = document.getElementById("provider-icon-row");
    if (row) row.hidden = true;
    // 初始 API Key 批量添加仅创建模式提供（编辑模式请用「添加账号」）
    const keysRow = document.getElementById("provider-initial-keys-row");
    if (keysRow) keysRow.hidden = false;
    document.getElementById("provider-title").textContent = "添加自定义提供商";
    document.getElementById("provider-name").value = "";
    document.getElementById("provider-base-url").value = "";
    document.getElementById("provider-slug").value = "";
    document.getElementById("provider-static-models").value = "";
    document.getElementById("provider-initial-keys").value = "";
    document.getElementById("provider-slug-hint").textContent =
      "选填：客户端用「前缀/模型」指定该提供商的模型（如 myrelay/gpt-x），留空按名称自动生成";
    document.getElementById("modal-provider").hidden = false;
  },
  async edit(platform) {
    try {
      const res = await api("/api/providers");
      this.providers = res.providers || [];
    } catch (e) { toast(e.message, "err"); return; }
    const pid = String(platform).split(":")[1];
    const p = this.providers.find((x) => x.id === pid);
    if (!p) { toast("提供商不存在", "err"); return; }
    this.editing = p;
    const row = document.getElementById("provider-icon-row");
    if (row) row.hidden = false;
    const keysRow = document.getElementById("provider-initial-keys-row");
    if (keysRow) keysRow.hidden = true;
    const preview = document.getElementById("provider-icon-preview");
    if (preview) {
      preview.style.display = "";
      preview.src = `/api/providers/${encodeURIComponent(pid)}/icon?v=${Date.now()}`;
      preview.dataset.pid = pid;
    }
    document.getElementById("provider-title").textContent = "编辑自定义提供商";
    document.getElementById("provider-name").value = p.name || "";
    document.getElementById("provider-base-url").value = p.baseUrl || "";
    document.getElementById("provider-slug").value = p.slug || "";
    document.getElementById("provider-static-models").value = (p.staticModels || []).join("\n");
    document.getElementById("provider-slug-hint").textContent =
      `当前前缀：${p.slug}（修改后客户端需改用新前缀）`;
    document.getElementById("modal-provider").hidden = false;
  },
  close() {
    document.getElementById("modal-provider").hidden = true;
    this.editing = null;
  },
  async save() {
    const name = document.getElementById("provider-name").value.trim();
    const baseUrl = document.getElementById("provider-base-url").value.trim();
    const slug = document.getElementById("provider-slug").value.trim();
    const staticModels = document.getElementById("provider-static-models").value;
    const initialKeys = document.getElementById("provider-initial-keys")?.value || "";
    if (!name) { toast("请填写提供商名称", "err"); return; }
    if (!baseUrl) { toast("请填写 baseUrl", "err"); return; }
    try {
      if (this.editing) {
        await api(`/api/providers/${this.editing.id}`, {
          method: "PATCH",
          body: { name, baseUrl, slug: slug || undefined, staticModels },
        });
        toast("提供商已更新", "ok");
      } else {
        const res = await api("/api/providers", {
          method: "POST",
          body: { name, baseUrl, slug: slug || undefined, staticModels, initialKeys },
        });
        const acc = res.accounts || { created: 0, failed: [] };
        if (acc.created > 0 && !acc.failed.length) {
          toast(`提供商已创建，并添加 ${acc.created} 个账号`, "ok");
        } else if (acc.created > 0 && acc.failed.length) {
          toast(`提供商已创建：${acc.created} 个账号添加成功，`
                + `${acc.failed.length} 个 Key 校验失败已跳过（${acc.failed.map((f) => f.key).join("、")}）`,
                "warn");
        } else if (acc.failed.length) {
          toast(`提供商已创建，但 ${acc.failed.length} 个 Key 校验失败未添加`, "warn");
        } else {
          toast("提供商已创建，可在其根目录下添加 API Key 账号", "ok");
        }
      }
      this.close();
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
  async refreshIcon() {
    const preview = document.getElementById("provider-icon-preview");
    if (!preview || !preview.dataset.pid) return;
    const pid = preview.dataset.pid;
    try {
      const res = await api(`/api/providers/${pid}/refresh-icon`, { method: "POST" });
      if (res.ok) {
        preview.style.display = "";
        preview.src = `/api/providers/${pid}/icon?v=${Date.now()}`;
        toast("图标已更新", "ok");
      } else {
        toast("上游没有可识别的图标（favicon）", "err");
      }
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 插件中心：Tab 分区 ---------- */
const PluginTabs = {
  key: "plugins-tab",
  runtimeKey: "plugins-runtime-tab",
  tabs: ["market", "installed", "runtime"],
  runtimeTabs: ["wasm", "magpie"],
  init() {
    const tabs = this.tabs;
    let saved = "market";
    try {
      const hash = (location.hash || "").replace(/^#/, "");
      saved = tabs.includes(hash) ? hash : (localStorage.getItem(this.key) || "market");
    } catch (e) {}
    this.switch(saved, false);
  },
  switch(tabId, save = true) {
    const tabs = this.tabs;
    if (!tabs.includes(tabId)) tabId = "market";
    const pane = document.getElementById(`plugin-tab-pane-${tabId}`);
    if (!pane) return;
    document.querySelectorAll(".plugin-tabs-bar .settings-tab-btn").forEach((btn) => {
      const active = btn.dataset.pluginTab === tabId;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".plugin-tab-pane").forEach((p) => {
      const active = p.id === `plugin-tab-pane-${tabId}`;
      p.hidden = !active;
      p.classList.toggle("active", active);
    });
    if (save) {
      try { localStorage.setItem(this.key, tabId); } catch (e) {}
      try { history.replaceState(null, "", `#${tabId}`); } catch (e) {}
    }
    if (tabId === "runtime") this.switchRuntime(this.runtimeTab(), false);
    if (tabId === "installed" && typeof PluginMarket !== "undefined") {
      PluginMarket.renderInstalled();
    }
  },
  /** 记住上次查看的运行时；默认 WASM（自研宿主，没有外部依赖） */
  runtimeTab() {
    try {
      const saved = localStorage.getItem(this.runtimeKey);
      return this.runtimeTabs.includes(saved) ? saved : "wasm";
    } catch (e) {
      return "wasm";
    }
  },
  switchRuntime(tabId, save = true) {
    if (!this.runtimeTabs.includes(tabId)) tabId = "wasm";
    document.querySelectorAll(".runtime-subtabs .runtime-subtab-btn").forEach((btn) => {
      const active = btn.dataset.runtimeTab === tabId;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".runtime-subpane").forEach((p) => {
      const active = p.id === `runtime-subpane-${tabId}`;
      p.hidden = !active;
      p.classList.toggle("active", active);
    });
    if (save) {
      try { localStorage.setItem(this.runtimeKey, tabId); } catch (e) {}
    }
    // 只刷新当前可见的运行时，另一套留在后台，切过去时再取。
    if (tabId === "wasm" && typeof WasmPlugins !== "undefined") {
      WasmPlugins.load();
    }
    if (tabId === "magpie" && typeof PluginMarket !== "undefined") {
      PluginMarket.loadProviders().catch(() => {});
    }
  },
  count(tabId, text, tone = "") {
    const el = document.getElementById(`plugin-tab-${tabId}-count`);
    if (!el) return;
    el.textContent = text || "";
    el.classList.toggle("is-ok", tone === "ok");
    el.classList.toggle("is-warn", tone === "warn");
  },
};

/* ---------- 插件中心（平台安装/卸载） ----------
 * 平台 = 插件：默认不安装，在设置页按需启用；安装状态全局生效。
 * 外部插件（本地压缩包 / GitHub 安装）额外支持从插件目录装新包，卸载即删目录。
 */
const PlatformCenter = {
  plugins: [],   // /center 返回的清单缓存：toggle 时判断 external / managed
  async load() {
    // 「已安装」列表由 PluginMarket 统一渲染；这里只维护平台动作需要的缓存。
    try {
      const res = await api("/api/platforms/center");
      this.plugins = res.plugins || [];
    } catch (e) { /* 保留旧缓存；平台动作本身仍会由后端校验 */ }
  },
  async toggle(key, installing, force = false) {
    const plugin = (this.plugins || []).find((p) => p.key === key);
    if (plugin?.managed) {
      toast("该平台由插件市场管理，请在「插件中心 → 插件市场」里启停/卸载", "err");
      this.gotoMarket();
      return;
    }
    if (!installing && !force) {
      const ext = (this.plugins || []).some((p) => p.key === key && p.external);
      const tip = ext
        ? `卸载将删除插件文件（data/plugins/${key}），平台树/反代入口随之隐藏；账号数据保留，重新安装同名插件即恢复。确定卸载 ${key} 吗？`
        : `卸载后该平台的树/反代入口将隐藏（账号数据保留，重新安装即恢复）。确定卸载 ${key} 吗？`;
      if (!confirm(tip)) return;
    }
    try {
      await api(`/api/platforms/center/${encodeURIComponent(key)}/` +
                (installing ? "install" : "uninstall"),
                { method: "POST", body: { force } });
      toast(installing ? "插件已安装" : "插件已卸载", "ok");
      // 平台清单是页面级缓存：刷新让树/额度卡/添加入口同步
      setTimeout(() => location.reload(), 600);
    } catch (e) {
      // 有账号时给出强制卸载选项：一并删除该平台全部账号（含签到记录）
      if (String(e.message).includes("账号") && confirm(
            `${e.message}

点「确定」将一并删除这些账号（含签到记录），强制卸载。`)) {
        return this.toggle(key, installing, true);
      }
      toast(e.message, "err");
    }
  },
  gotoMarket() {
    PluginTabs.switch("market");
    setTimeout(() => {
      const card = document.querySelector(".market-card");
      if (!card) return;
      card.scrollIntoView({ behavior: "smooth", block: "start" });
      card.classList.add("is-flash");
      setTimeout(() => card.classList.remove("is-flash"), 1600);
    }, 30);
  },
  /* 本地压缩包安装：隐藏 file input + 按钮代点（与备份导入同款模式） */
  pickZip() { document.getElementById("plugin-zip-file")?.click(); },
  async onZip(input) {
    const f = input.files && input.files[0];
    input.value = "";
    if (!f) return;
    if (f.size > 20 * 1024 * 1024) { toast("压缩包超过 20MB 上限", "err"); return; }
    const form = new FormData();
    form.append("zip_file", f);
    toast("正在安装插件…");
    try {
      const res = await api("/api/platforms/center/install-zip", { method: "POST", form });
      toast(`插件 ${res.key} 已安装并启用`, "ok");
      setTimeout(() => location.reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  },
  /* GitHub 仓库 / zip 直链安装（弹窗） */
  openGithub() {
    const m = document.getElementById("modal-plugin-github");
    if (!m) return;
    m.hidden = false;
    document.getElementById("plugin-github-url").value = "";
    document.getElementById("plugin-github-error").hidden = true;
  },
  closeGithub() {
    const m = document.getElementById("modal-plugin-github");
    if (m) m.hidden = true;
  },
  async submitGithub() {
    const url = document.getElementById("plugin-github-url").value.trim();
    const err = document.getElementById("plugin-github-error");
    err.hidden = true;
    if (!url) { err.textContent = "请填写 GitHub 仓库地址或 zip 直链"; err.hidden = false; return; }
    try {
      const res = await api("/api/platforms/center/install-github",
                            { method: "POST", body: { url } });
      this.closeGithub();
      toast(`插件 ${res.key} 已安装并启用`, "ok");
      setTimeout(() => location.reload(), 600);
    } catch (e) { err.textContent = e.message; err.hidden = false; }
  },
};

/* ---------- 插件市场（统一目录 + Magpie/WASM 运行时） ---------- */
const PluginMarket = {
  data: null,
  entries: [],
  filtered: [],
  providers: [],
  _providersLoading: false,
  runtime: null,
  shown: 40,
  detailId: "",
  authProvider: null,
  authMethods: [],
  authFlowTimer: null,
  authFlowId: "",
  installedTabKey: "plugins-installed-tab",
  installedTabs: ["native-python", "magpie", "wasm"],
  _installedTab: "",

  async load(force = false) {
    const list = document.getElementById("plugin-market-list");
    if (!list) return;
    // 搜索框只是纯前端过滤，不是表单：避免浏览器把保存的用户名/个人资料
    // 自动填进来（首次进入清空一次；之后刷新目录保留用户已输入的关键词）。
    if (!this._queryInit) {
      this._queryInit = true;
      const q = document.getElementById("market-search");
      if (q) q.value = "";
    }
    list.innerHTML = `<div class="muted market-loading">正在加载目录…（首次抓取远程索引可能需要几秒）</div>`;
    try {
      const res = await api(`/api/plugin-market/entries?refresh=${force ? 1 : 0}`);
      this.data = res;
      this.entries = res.entries || [];
      const counts = res.counts || {};
      const installedCount = this.entries.filter((e) => e.installed).length;
      this.data.counts = {
        ...counts,
        total: this.entries.length,
        installed: installedCount,
      };
      this.runtimes = res.runtimes || {};
      this.renderSummary();
      PluginTabs.count("installed", String(installedCount));
      this.applyFilter();
      this.renderInstalled();
      this.renderRuntime();
      this.loadProviders().catch(() => {});
    } catch (e) {
      list.innerHTML = `<div class="notice notice-error">目录加载失败：${esc(e.message)}</div>`;
      const installed = document.getElementById("installed-plugin-list");
      if (installed) installed.innerHTML =
        `<div class="notice notice-error">已安装列表加载失败：${esc(e.message)}</div>`;
    }
  },

  /** 市场图标：支持远程 URL、data URI、/static 与平台 logo 文件名。 */
  iconMarkup(value, fallback = "folder") {
    const src = assetIconSrc(value);
    if (src) {
      if (isMonoIcon(src)) return monoIconMarkup(src, "market-icon-img");
      return `<img class="market-icon-img" src="${esc(src)}" alt="" loading="lazy"
        onerror="marketIconFallback(this, '${esc(fallback)}')">`;
    }
    return `<span class="market-icon-glyph">${svgIcon(fallback)}</span>`;
  },

  applyFilter() {
    const q = (document.getElementById("market-search")?.value || "").trim().toLowerCase();
    const source = document.getElementById("market-source")?.value || "";
    this.filtered = (this.entries || []).filter((e) => {
      if (source && e.source !== source) return false;
      if (!q) return true;
      return [e.id, e.name, e.title, e.description, (e.providers || []).join(" ")]
        .join(" ").toLowerCase().includes(q);
    });
    this.shown = 40;
    this.renderSummary();
    this.renderList();
  },

  more() {
    this.shown += 60;
    this.renderList();
  },

  renderSummary() {
    const el = document.getElementById("market-summary");
    if (!el) return;
    const c = this.data?.counts || {};
    const rs = this.runtimes || this.data?.runtimes || {};
    const total = c.total || 0;
    const shown = (this.filtered || []).length;
    const labels = { magpie: "Magpie", wasm: "WASM" };
    const states = Object.entries(rs).map(([key, rt]) =>
      `<span class="tag ${rt?.running ? "ok" : "warn"}">${esc(labels[key] || key)} ${rt?.running ? "运行中" : "未启动"}</span>`).join("");
    const anyRunning = Object.values(rs).some((rt) => rt?.running);
    el.innerHTML = `<span class="market-count">共 ${total} 个条目${shown !== total ? ` · 当前筛选 ${shown}` : ""} · 已安装 ${c.installed || 0}</span>
      ${states}<span class="muted">目录源：本仓库 / Magpie / Agent2Providers WASM / GitHub</span>`;
    PluginTabs.count("market", total ? String(total) : "");
    PluginTabs.count("runtime", anyRunning ? "运行中" : "未启动", anyRunning ? "ok" : "warn");
    const warn = document.getElementById("market-warnings");
    if (!warn) return;
    const items = this.data?.warnings || [];
    warn.hidden = !items.length;
    warn.innerHTML = items.length
      ? `<strong>目录部分源刷新失败（已回退缓存）</strong><ul>${items.slice(0, 6).map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`
      : "";
  },

  renderList() {
    const list = document.getElementById("plugin-market-list");
    if (!list) return;
    const rows = (this.filtered || []).slice(0, this.shown);
    if (!rows.length) {
      list.innerHTML = `<div class="empty-market muted">没有匹配的插件。可以换关键词或来源筛选。</div>`;
    } else {
      list.innerHTML = rows.map((e) => this.renderRow(e)).join("");
    }
    const btn = document.getElementById("market-more-btn");
    if (btn) {
      btn.hidden = (this.filtered || []).length <= this.shown;
      btn.textContent = `显示更多（还剩 ${Math.max(0, (this.filtered || []).length - this.shown)} 个）`;
    }
  },

  /** 已安装页的二级来源 tab：本仓库 / Magpie / WASM */
  installedTabId() {
    if (this.installedTabs.includes(this._installedTab)) return this._installedTab;
    try {
      const saved = localStorage.getItem(this.installedTabKey);
      return this.installedTabs.includes(saved) ? saved : "native-python";
    } catch (e) {
      return "native-python";
    }
  },

  switchInstalled(tabId, save = true) {
    if (!this.installedTabs.includes(tabId)) tabId = "native-python";
    this._installedTab = tabId;
    if (save) {
      try { localStorage.setItem(this.installedTabKey, tabId); } catch (e) {}
    }
    this.renderInstalled();
  },

  renderInstalled() {
    const list = document.getElementById("installed-plugin-list");
    if (!list) return;
    const active = this.installedTabId();
    const installed = (this.entries || []).filter((e) => e.installed);
    const counts = { "native-python": 0, magpie: 0, wasm: 0 };
    for (const e of installed) {
      if (counts[e.runtime] !== undefined) counts[e.runtime] += 1;
    }
    for (const key of this.installedTabs) {
      const el = document.getElementById(`installed-tab-${key}-count`);
      if (el) el.textContent = counts[key] ? String(counts[key]) : "";
    }
    document.querySelectorAll(".installed-subtabs .installed-subtab-btn").forEach((btn) => {
      const on = btn.dataset.installedTab === active;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    const rows = installed.filter((e) => e.runtime === active);
    list.innerHTML = rows.length
      ? rows.map((e) => this.renderRow(e)).join("")
      : `<div class="empty-market muted">该来源还没有已安装的插件。可以到「插件市场」安装。</div>`;
  },

  renderRow(e) {
    const icon = this.iconMarkup(
      e.icon,
      e.runtime === "native-python" ? "folder" : e.runtime === "wasm" ? "cpu" : "sparkle");
    const compatClass = e.compatibility === "full" ? "ok"
      : e.compatibility === "partial" ? "warn" : "muted";
    const tags = [
      `<span class="tag">${esc(e.publisherLabel || e.publisher)}</span>`,
      `<span class="tag">${esc(this.runtimeLabel(e.runtime))}</span>`,
      `<span class="tag ${compatClass}" title="${esc(e.compatibilityNote || "")}">${esc(e.compatibilityLabel || e.compatibility)}</span>`,
    ];
    if (e.installed) tags.unshift(`<span class="tag ok">已安装${e.updateAvailable ? " · 可更新" : ""}</span>`);
    if (e.installed && e.enabled === false) tags.push(`<span class="tag warn">已停用</span>`);
    const caps = (e.capabilityLabels || []).slice(0, 6)
      .map((c) => `<span class="chip">${esc(c)}</span>`).join("");
    const perms = e.permissionLabels || [];
    const risky = perms.filter((p) => p !== "访问上游网络");
    const permLine = perms.length
      ? `<div class="market-perms ${risky.length ? "warn" : ""}" title="${esc(perms.join("、"))}">
           ${svgIcon(risky.length ? "shield" : "lock")} 权限：${esc(perms.join("、"))}</div>`
      : "";
    return `<div class="market-row ${e.installed ? "installed" : ""}" data-id="${esc(e.id)}">
      <div class="market-icon">${icon}</div>
      <div class="market-main">
        <div class="market-name"><button class="link-btn" data-id="${esc(e.id)}"
          onclick="PluginMarket.openDetail(this.dataset.id)">${esc(e.title || e.name)}</button>${tags.join("")}</div>
        <div class="market-desc">${esc(shortText(e.description || "", 220))}</div>
        <div class="market-meta">
          <span>${esc(e.version || "—")}</span>
          ${e.providers?.length ? `<span>provider：${esc(e.providers.join("、"))}</span>` : ""}
          ${e.meta?.platformKeys?.length ? `<span>平台：${esc(e.meta.platformKeys.join("、"))}</span>` : ""}
          <span class="market-caps">${caps}</span>
        </div>
        ${permLine}
      </div>
      <div class="market-actions">${this.rowActions(e)}</div>
    </div>`;
  },

  rowActions(e) {
    if (e.source === "native") {
      if (e.installed) {
        return `<button class="btn btn-ghost btn-sm" onclick="PlatformCenter.toggle('${esc(e.name)}', false)">${svgIcon("trash")} 卸载</button>`;
      }
      return `<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("plus")} 安装</button>`;
    }
    if (e.compatibility === "unsupported") {
      return `<button class="btn btn-ghost btn-sm" disabled title="${esc(e.compatibilityNote)}">不支持</button>`;
    }
    if (!e.installable && !e.installed) {
      return `<button class="btn btn-ghost btn-sm" disabled title="${esc(e.compatibilityNote)}">不可安装</button>`;
    }
    if (!e.installed) {
      return `<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("download")} 安装</button>`;
    }
    const buttons = [];
    if (e.updateAvailable && e.installable) {
      buttons.push(`<button class="btn btn-primary btn-sm" data-id="${esc(e.id)}"
        onclick="PluginMarket.install(this.dataset.id)">${svgIcon("refresh")} 更新</button>`);
    }
    buttons.push(`<button class="btn btn-ghost btn-sm" data-id="${esc(e.id)}" data-enabled="${e.enabled ? 1 : 0}"
      onclick="PluginMarket.toggle(this.dataset.id, this.dataset.enabled !== '1')">${e.enabled ? `${svgIcon("pause")} 停用` : `${svgIcon("play")} 启用`}</button>`);
    buttons.push(`<button class="btn btn-ghost btn-sm" data-id="${esc(e.id)}"
      onclick="PluginMarket.uninstall(this.dataset.id)">${svgIcon("trash")} 卸载</button>`);
    return buttons.join("");
  },

  runtimeLabel(runtime) {
    return runtime === "native-python" ? "Python 进程内"
      : runtime === "magpie" ? "Magpie sidecar"
        : runtime === "wasm" ? "自研 WASM 宿主" : runtime;
  },

  find(id) {
    return (this.entries || []).find((e) => e.id === id);
  },

  openDetail(id) {
    const e = this.find(id);
    if (!e) return;
    this.detailId = id;
    const modal = document.getElementById("modal-market-detail");
    const title = document.getElementById("market-detail-title");
    const body = document.getElementById("market-detail-body");
    if (!modal || !body) return;
    if (title) title.textContent = e.title || e.name;
    const repo = e.repository
      ? `<a class="link-btn" href="${esc(e.repository)}" target="_blank" rel="noopener">${svgIcon("external")} 仓库 / 主页</a>` : "";
    body.innerHTML = `
      <div class="market-detail-head">
        <div><strong>${esc(e.name)}</strong><span class="muted"> · ${esc(e.version || "—")}</span></div>
        <div class="market-detail-tags">${esc(e.publisherLabel || e.publisher)} · ${esc(this.runtimeLabel(e.runtime))}</div>
      </div>
      <p>${esc(e.description || "无描述")}</p>
      <div class="market-detail-grid">
        <div><span class="muted">兼容性</span><div>${esc(e.compatibilityLabel || e.compatibility)}</div></div>
        <div><span class="muted">来源</span><div>${esc(e.source)}</div></div>
        <div><span class="muted">provider</span><div>${esc((e.providers || []).join("、") || "—")}</div></div>
        <div><span class="muted">已安装版本</span><div>${esc(e.installedVersion || (e.installed ? "是" : "否"))}</div></div>
      </div>
      <div class="market-detail-note">${esc(e.compatibilityNote || "")}</div>
      <div class="market-detail-line"><span class="muted">能力</span>${(e.capabilityLabels || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("") || "—"}</div>
      <div class="market-detail-line"><span class="muted">权限</span>${(e.permissionLabels || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("") || "—"}</div>
      ${repo}
      ${e.meta?.readme ? `<pre class="market-readme">${esc(e.meta.readme)}</pre>` : ""}
      <div class="market-detail-footer">
        ${e.installed
          ? `<button class="btn btn-ghost" onclick="PluginMarket.closeDetail()">关闭</button>`
          : e.compatibility === "unsupported" || !e.installable
            ? `<span class="muted">当前不可本地安装</span><button class="btn btn-ghost" onclick="PluginMarket.closeDetail()">关闭</button>`
            : `<button class="btn btn-primary" data-id="${esc(e.id)}" onclick="PluginMarket.install(this.dataset.id)">安装</button>`}
      </div>`;
    modal.hidden = false;
  },

  closeDetail() {
    const modal = document.getElementById("modal-market-detail");
    if (modal) modal.hidden = true;
  },

  async install(id) {
    const e = this.find(id);
    if (!e) return;
    try {
      toast(e.source === "native" ? "正在安装平台插件…" : `正在安装 ${e.title || e.name}…`);
      await api("/api/plugin-market/install", { method: "POST", body: { id } });
      toast("安装完成", "ok");
      this.closeDetail();
      if (e.source === "native") {
        setTimeout(() => location.reload(), 600);
      } else {
        await this.refreshAfterChange();
      }
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /** 市场动作后热刷新：市场条目 + 平台清单 + 树 + 插件中心，无需整页重载。 */
  async refreshAfterChange() {
    await this.load();
    await refreshPlatformMeta();
    try { await PlatformCenter.load(); } catch (e) { /* 页面不在插件页时忽略 */ }
    try { await Tree.load(); } catch (e) { /* 同上 */ }
  },

  async uninstall(id) {
    const e = this.find(id);
    if (!e) return;
    if (!confirm(`确定卸载 ${e.title || e.name}？它提供的平台会从账号树/反代中移除；若还有账号会拒绝，请先删除账号。`)) return;
    try {
      await api("/api/plugin-market/uninstall", { method: "POST", body: { id } });
      toast("已卸载", "ok");
      await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /** 一键清理所有无账号插件：先预览候选清单，确认后批量卸载。 */
  async cleanupUnused() {
    let preview;
    try {
      preview = await api("/api/plugin-market/cleanup-unused",
        { method: "POST", body: { dryRun: true } });
    } catch (err) {
      toast(err.message, "err");
      return;
    }
    const candidates = preview.candidates || [];
    if (!candidates.length) {
      toast(`没有可清理的插件：${preview.kept || 0} 个已安装插件全部有账号在用。`, "ok");
      return;
    }
    const lines = candidates.map((c) => `· ${c.title}（${this.runtimeLabel(c.runtime)}）`);
    if (!confirm(`以下 ${candidates.length} 个插件没有任何账号，将被卸载：\n\n${lines.join("\n")}\n\n账号数据不受影响（它们本来就没有账号）。继续吗？`)) return;
    try {
      toast(`正在清理 ${candidates.length} 个插件…`);
      const result = await api("/api/plugin-market/cleanup-unused", { method: "POST", body: {} });
      const removed = result.removed || [];
      const failed = result.failed || [];
      if (removed.length) toast(`已清理 ${removed.length} 个无账号插件`, "ok");
      if (failed.length) toast(`${failed.length} 个清理失败：${failed.map((f) => f.title).join("、")}`, "err");
      if (!removed.length && !failed.length) toast("没有需要清理的插件", "ok");
      if (removed.length) await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  async toggle(id, enabled) {
    try {
      await api("/api/plugin-market/enable", { method: "POST", body: { id, enabled } });
      toast(enabled ? "已启用" : "已停用", "ok");
      await this.refreshAfterChange();
    } catch (err) {
      toast(err.message, "err");
    }
  },

  /* ---- Magpie 运行时 ---- */
  renderRuntime() {
    const el = document.getElementById("magpie-runtime-body");
    if (!el) return;
    const r = (this.runtimes || {}).magpie || {};
    const state = r.running ? `<span class="tag ok">运行中</span>` : `<span class="tag warn">未启动</span>`;
    const avail = r.available ? `<span class="tag">${esc(r.bin || "")}</span>` : `<span class="tag err">未找到 Node/Bun</span>`;
    el.innerHTML = `
      <div class="runtime-line">${state}${avail}
        <span class="muted">端口 ${esc(r.port || "—")}</span>
        <span class="muted">插件 ${esc(r.plugins ?? 0)} · provider ${esc(r.providers ?? 0)}</span>
        ${r.error ? `<span class="err-text">${esc(r.error)}</span>` : ""}
        ${(r.errors || []).length ? `<span class="err-text" title="${esc((r.errors || []).join("\n"))}">${esc((r.errors || [])[0])}</span>` : ""}
      </div>
      <div class="runtime-hint muted">安装 Magpie provider 包后，每个 provider 会以
        <code>magpie-&lt;provider&gt;</code> 平台出现在账号树与「添加账号」；「鉴权」成功会自动
        创建/更新该 provider 的账号（也可点「建账号」用已有授权补建）。「接入反代」是
        可选的整栈入口，另建 <code>magpie-runtime</code> 自定义提供商。</div>`;
  },

  async runtimeStart() {
    try { await api("/api/plugin-market/magpie/start", { method: "POST", body: {} }); await this.loadProviders(); }
    catch (e) { toast(e.message, "err"); }
  },
  async runtimeReload() {
    try {
      toast("正在重载运行时…");
      await api("/api/plugin-market/magpie/reload", { method: "POST", body: {} });
      await this.loadProviders();
    } catch (e) { toast(e.message, "err"); }
  },
  async runtimeStop() {
    try { await api("/api/plugin-market/magpie/stop", { method: "POST", body: {} }); await this.loadProviders(); }
    catch (e) { toast(e.message, "err"); }
  },

  async loadProviders() {
    const box = document.getElementById("magpie-provider-list");
    if (!box) return;
    if (this._providersLoading) return;
    this._providersLoading = true;
    box.innerHTML = `<div class="muted market-loading">同步运行时…</div>`;
    try {
      const res = await api("/api/plugin-market/magpie/providers");
      this.providers = res.providers || [];
      this.runtimes = { ...(this.runtimes || {}), magpie: res.runtime || {} };
      const rs = this.runtimes || {};
      const anyRunning = Object.values(rs).some((rt) => rt?.running);
      PluginTabs.count("runtime", anyRunning ? "运行中" : "未启动", anyRunning ? "ok" : "warn");
      this.renderRuntime();
      this.renderProviders();
    } catch (e) {
      box.innerHTML = `<div class="notice notice-error">运行时不可用：${esc(e.message)}</div>`;
    } finally {
      this._providersLoading = false;
    }
  },

  renderProviders() {
    const box = document.getElementById("magpie-provider-list");
    if (!box) return;
    if (!this.providers.length) {
      box.innerHTML = `<div class="empty-market muted">还没有已启用的 Magpie provider。先在上面的市场里安装
        <code>@magpie-community/opencode-*-auth</code> 包并启用。</div>`;
      return;
    }
    box.innerHTML = this.providers.map((p) => {
      const caps = (p.capabilities || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("");
      const auth = p.auth?.configured
        ? `<span class="tag ok">已鉴权${p.auth.current?.accountId ? " · " + esc(p.auth.current.accountId) : ""}</span>`
        : `<span class="tag warn">未鉴权</span>`;
      const accounts = p.platform
        ? `<span class="tag ${Number(p.accounts || 0) > 0 ? "ok" : "warn"}">${Number(p.accounts || 0)} 账号</span>`
        : "";
      // 插件声明的开关（free_first 等）：直接放在行内，改完下次请求即生效。
      const optionSwitches = (p.auth?.options || []).map((o) => {
        const on = o.default !== false;
        const label = o.labels?.zh || o.label || o.key;
        const tip = o.descriptions?.zh || o.description || "";
        return `<label class="provider-switch" title="${esc(tip)}">
            <input type="checkbox" ${on ? "checked" : ""}
                   onchange="PluginMarket.setProviderOption('${esc(p.id)}','${esc(o.key)}',this.checked)">
            <span>${esc(label)}</span></label>`;
      }).join("");
      const icon = pluginRowIcon(p, "magpie");
      return `<div class="provider-row" data-provider="${esc(p.id)}">
        <div class="provider-main">
          <div class="provider-name">${icon}${esc(p.name)} <span class="tag">${esc(p.id)}</span>${auth}${accounts}</div>
          <div class="provider-meta">${caps}
            <span class="muted">静态模型 ${esc((p.models || []).length)} 个 · ${esc(p.npm || "未声明 npm")}</span></div>
          ${optionSwitches ? `<div class="provider-options">${optionSwitches}</div>` : ""}
        </div>
        <div class="provider-actions">
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.openAuth('${esc(p.id)}')">${svgIcon("key")} 鉴权</button>
          ${p.auth?.configured && p.platform ? `<button class="btn btn-primary btn-sm" onclick="PluginMarket.importAccount('${esc(p.id)}')">${svgIcon("user-plus")} 建账号</button>` : ""}
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerModels('${esc(p.id)}')">${svgIcon("list")} 模型</button>
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerCall('${esc(p.id)}', 'usage')">${svgIcon("gauge")} 用量</button>
          <button class="btn btn-ghost btn-sm" onclick="PluginMarket.providerCall('${esc(p.id)}', 'checkin')">${svgIcon("coins")} 签到</button>
        </div>
        <pre class="provider-output" id="provider-out-${esc(p.id)}" hidden></pre>
      </div>`;
    }).join("");
  },

  providerOutput(id, data) {
    const el = document.getElementById(`provider-out-${id}`);
    if (!el) return;
    el.hidden = false;
    el.textContent = JSON.stringify(data, null, 2).slice(0, 20000);
  },

  /** 切换插件声明的 provider 开关（如 ZCode 的 free_first）。 */
  async setProviderOption(providerId, key, value) {
    try {
      const res = await api(
        `/api/plugin-market/magpie/providers/${encodeURIComponent(providerId)}/options`,
        { method: "POST", body: { options: { [key]: Boolean(value) } } });
      const saved = res?.options || {};
      // 用服务端回显校正 UI（未声明的 key 会被丢弃）
      const provider = this.providers.find((p) => p.id === providerId);
      if (provider) {
        for (const option of provider.auth?.options || []) {
          if (Object.prototype.hasOwnProperty.call(saved, option.key)) {
            option.default = Boolean(saved[option.key]);
          }
        }
      }
      toast(`${key} 已${value ? "开启" : "关闭"}`, "ok");
    } catch (e) {
      toast(`保存开关失败：${e.message}`, "err");
      this.renderProviders();
    }
  },

  async providerModels(id) {
    try { this.providerOutput(id, await api(`/api/plugin-market/magpie/models/${encodeURIComponent(id)}`)); }
    catch (e) { toast(e.message, "err"); }
  },

  async providerCall(id, kind) {
    try {
      toast(kind === "usage" ? "正在查询额度…" : "正在签到…");
      const res = await api(`/api/plugin-market/magpie/${kind}`,
        { method: "POST", body: { provider: id } });
      this.providerOutput(id, res.result ?? res);
    } catch (e) { toast(e.message, "err"); }
  },

  async connectMagpie() {
    try {
      toast("正在接入 Magpie 网关…");
      const res = await api("/api/plugin-market/magpie/connect", { method: "POST", body: {} });
      toast(`已接入自定义提供商 ${res.provider?.name || "Magpie Runtime"}（${res.providers?.join("、") || "无 provider"}）`, "ok");
      setTimeout(() => location.reload(), 900);
    } catch (e) { toast(e.message, "err"); }
  },

  /* ---- Magpie 鉴权 ---- */
  openAuth(providerId) {
    const provider = this.providers.find((p) => p.id === providerId);
    const modal = document.getElementById("modal-magpie-auth");
    if (!provider || !modal) return;
    this.authProvider = provider;
    this.authMethods = provider.auth?.methods || [];
    const title = document.getElementById("magpie-auth-title");
    if (title) title.textContent = `${provider.name} · 鉴权`;
    const sel = document.getElementById("magpie-auth-method");
    if (sel) {
      sel.innerHTML = this.authMethods.map((m) =>
        `<option value="${m.index}">${esc(m.label)}（${esc(m.type)}）</option>`).join("");
    }
    document.getElementById("magpie-auth-error").hidden = true;
    modal.hidden = false;
    this.authMethodChanged();
  },

  closeAuth() {
    if (this.authFlowTimer) clearInterval(this.authFlowTimer);
    this.authFlowTimer = null;
    this.authFlowId = "";
    const codeWrap = document.getElementById("magpie-auth-code-wrap");
    if (codeWrap) codeWrap.hidden = true;
    const modal = document.getElementById("modal-magpie-auth");
    if (modal) modal.hidden = true;
  },

  currentAuthMethod() {
    const sel = document.getElementById("magpie-auth-method");
    const index = Number(sel?.value ?? 0);
    return this.authMethods.find((m) => m.index === index) || this.authMethods[0] || null;
  },

  authMethodChanged() {
    const method = this.currentAuthMethod();
    const prompts = document.getElementById("magpie-auth-prompts");
    const keyWrap = document.getElementById("magpie-auth-key-wrap");
    const oauth = document.getElementById("magpie-auth-oauth");
    const flow = document.getElementById("magpie-auth-flow");
    if (flow) flow.textContent = "";
    const url = document.getElementById("magpie-auth-url");
    if (url) { url.href = "#"; url.style.display = "none"; }
    if (!method) {
      if (prompts) prompts.innerHTML = `<div class="notice notice-error">该 provider 没有可用的鉴权方式。</div>`;
      if (keyWrap) keyWrap.hidden = true;
      if (oauth) oauth.hidden = true;
      return;
    }
    if (prompts) {
      prompts.innerHTML = (method.prompts || []).map((p) => {
        const key = esc(p.key || "value");
        if (p.type === "select") {
          const opts = (p.options || []).map((o) =>
            `<option value="${esc(o.value ?? "")}">${esc(o.label ?? o.value ?? "")}</option>`).join("");
          return `<label class="field-label" style="margin-top:10px">${esc(p.message || p.key)}</label>
            <select class="input" data-key="${key}">${opts}</select>`;
        }
        return `<label class="field-label" style="margin-top:10px">${esc(p.message || p.key)}</label>
          <input class="input" data-key="${key}" placeholder="${esc(p.message || p.key)}">`;
      }).join("");
    }
    const isApi = method.type === "api";
    if (keyWrap) keyWrap.hidden = !isApi;
    if (oauth) oauth.hidden = isApi;
  },

  collectAuthInputs() {
    const out = {};
    document.querySelectorAll("#magpie-auth-prompts [data-key]").forEach((el) => {
      out[el.dataset.key] = el.value;
    });
    return out;
  },

  async submitAuth() {
    const provider = this.authProvider;
    const method = this.currentAuthMethod();
    const err = document.getElementById("magpie-auth-error");
    if (!provider || !method) return;
    const inputs = this.collectAuthInputs();
    if (method.type === "api") {
      inputs.key = (document.getElementById("magpie-auth-key")?.value || "").trim();
      if (!inputs.key) {
        err.textContent = "请填写 API Key";
        err.hidden = false;
        return;
      }
    }
    try {
      const res = await api("/api/plugin-market/magpie/auth/method", {
        method: "POST",
        body: { provider: provider.id, index: method.index, inputs },
      });
      err.hidden = true;
      if (method.type === "api") {
        toast("鉴权已保存", "ok");
        await this.importAfterAuth(provider);
        this.closeAuth();
        await this.loadProviders();
        return;
      }
      const flowId = res.flowId;
      const link = document.getElementById("magpie-auth-url");
      if (res.url && link) { link.href = res.url; link.style.display = "inline-flex"; }
      const instructions = document.getElementById("magpie-auth-instructions");
      if (instructions) instructions.textContent = res.instructions || "在浏览器完成登录后，本页会自动轮询结果。";
      // method=code（短信验证码 / 粘贴回调）：插件要用户输入才能完成，
      // 显示输入框；其余流程由插件自己等浏览器回调。
      this.authFlowId = flowId;
      const codeWrap = document.getElementById("magpie-auth-code-wrap");
      const codeInput = document.getElementById("magpie-auth-code");
      const needsCode = String(res.method || "").toLowerCase() === "code";
      if (codeWrap) codeWrap.hidden = !needsCode;
      if (codeInput) codeInput.value = "";
      if (needsCode) {
        const label = document.getElementById("magpie-auth-code-label");
        if (label) label.textContent = "验证码 / 回调链接";
      }
      this.pollAuthFlow(provider.id, flowId);
    } catch (e) {
      err.textContent = e.message;
      err.hidden = false;
    }
  },

  /** 提交 method=code 的验证码 / 回调链接。 */
  async submitAuthCode() {
    const flowId = this.authFlowId;
    const input = document.getElementById("magpie-auth-code");
    const err = document.getElementById("magpie-auth-error");
    const code = (input?.value || "").trim();
    if (!flowId) return;
    if (!code) {
      if (err) { err.textContent = "请填写验证码或回调链接"; err.hidden = false; }
      return;
    }
    try {
      const res = await api(
        `/api/plugin-market/magpie/oauth/${encodeURIComponent(flowId)}/code`,
        { method: "POST", body: { code } });
      if (err) err.hidden = true;
      if (res.status === "success") {
        if (this.authFlowTimer) clearInterval(this.authFlowTimer);
        this.authFlowTimer = null;
        toast("登录成功", "ok");
        const provider = this.authProvider;
        await this.importAfterAuth(provider || {});
        await this.loadProviders();
        setTimeout(() => this.closeAuth(), 800);
        return;
      }
      if (err) { err.textContent = res.error || "验证码未通过"; err.hidden = false; }
    } catch (e) {
      if (err) { err.textContent = e.message; err.hidden = false; }
    }
  },

  pollAuthFlow(providerId, flowId) {
    if (this.authFlowTimer) clearInterval(this.authFlowTimer);
    const box = document.getElementById("magpie-auth-flow");
    const tick = async () => {
      try {
        const res = await api(`/api/plugin-market/magpie/oauth/${encodeURIComponent(flowId)}`);
        if (box) box.textContent = `状态：${res.status}${res.error ? " · " + res.error : ""}`;
        if (res.status === "success") {
          clearInterval(this.authFlowTimer);
          this.authFlowTimer = null;
          toast("OAuth 登录成功", "ok");
          const provider = this.providers.find((p) => p.id === providerId);
          await this.importAfterAuth(provider || { id: providerId });
          await this.loadProviders();
          setTimeout(() => this.closeAuth(), 800);
        } else if (res.status === "failed") {
          clearInterval(this.authFlowTimer);
          this.authFlowTimer = null;
          const err = document.getElementById("magpie-auth-error");
          if (err) { err.textContent = res.error || "OAuth 未完成"; err.hidden = false; }
        }
      } catch (e) {
        if (box) box.textContent = `轮询失败：${e.message}`;
      }
    };
    tick();
    this.authFlowTimer = setInterval(tick, 2200);
  },

  /** 把 provider 已保存的鉴权直接落成账号（不重新登录）。 */
  async importAccount(providerId) {
    const p = (this.providers || []).find((x) => x.id === providerId) || {};
    if (!p.platform) {
      toast("该 provider 还没有映射平台，请先在插件市场启用对应插件", "err");
      return;
    }
    try {
      toast("正在用已授权凭证创建账号…");
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(p.platform)}/import-current`,
        { method: "POST", body: {} });
      toast(res.created ? `账号已创建：${res.uid}` : "已更新该账号的凭证", "ok");
      await Tree.load();
    } catch (e) {
      toast(`创建账号失败：${e.message}`, "err");
    }
  },

  /** 鉴权成功后的收尾：自动建/更新账号，避免「已鉴权但 0 账号」。 */
  async importAfterAuth(provider) {
    if (!provider?.platform) return;
    try {
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(provider.platform)}/import-current`,
        { method: "POST", body: {} });
      toast(res.created ? `已自动创建账号：${res.uid}` : "已更新该账号的凭证", "ok");
      await Tree.load();
    } catch (e) {
      toast(`鉴权已保存，但自动建账号失败：${e.message}`, "err");
    }
  },
};

/* ---------- WASM 插件宿主（自研兼容层） ----------
 * 我们自己的宿主进程 + 我们自己的插件目录，不连任何外部进程。
 * 插件装好后会映射成 wasm-<provider> 平台。
 */
const WasmPlugins = {
  data: null,
  runtime: null,
  loading: false,

  async load(force = false) {
    const box = document.getElementById("wasm-plugin-list");
    if (!box) return;
    if (this.loading && !force) return;
    this.loading = true;
    try {
      const res = await api("/api/plugin-market/wasm/providers");
      this.data = res;
      this.runtime = res.runtime || {};
      this.renderRuntime();
      this.renderList();
    } catch (e) {
      box.innerHTML = `<div class="notice notice-error">读取失败：${esc(e.message)}</div>`;
      const badge = document.getElementById("wasm-runtime-badge");
      if (badge) { badge.className = "tag warn"; badge.textContent = "不可用"; }
    } finally {
      this.loading = false;
    }
  },

  renderRuntime() {
    const rt = this.runtime || {};
    const badge = document.getElementById("wasm-runtime-badge");
    const status = document.getElementById("wasm-runtime-status");
    if (badge) {
      badge.className = `tag ${rt.running ? "ok" : rt.available ? "warn" : ""}`;
      badge.textContent = rt.running
        ? `运行中 · ${rt.ready}/${rt.providers} 就绪`
        : ((rt.plugins || 0) === 0
          ? "未启动（无插件）"
          : (rt.available ? "未启动" : "未找到 Node"));
    }
    if (!status) return;
    const bits = [
      `<span class="tag">${esc(rt.version || "—")}</span>`,
      rt.port ? `<span class="tag">127.0.0.1:${esc(rt.port)}</span>` : "",
      `<span class="tag">${rt.plugins || 0} 个插件</span>`,
    ].filter(Boolean);
    const noPluginHint = (!rt.running && (rt.plugins || 0) === 0)
      ? " —— 先点「导入本机官方插件」或从插件市场装一个 wasm 包，装好后宿主会自动启动。"
      : "";
    // 登记表与端口上跑着的插件集不一致 = 旧 sidecar 还在（换插件后没重启）。
    // 如实指出，而不是让 provider 行一直显示「未就绪」却不知道为什么。
    const stale = rt.running && (rt.plugins || 0) !== (rt.providers || 0)
      ? `<div class="notice notice-warn">运行中的宿主只加载了 ${rt.providers || 0} 个插件，
          登记表有 ${rt.plugins} 个。点「重载」让两者对齐。</div>` : "";
    const err = rt.error
      ? `<div class="notice notice-error">${esc(rt.error)}${esc(noPluginHint)}</div>` : "";
    status.innerHTML = bits.join(" ") + stale + err;
  },

  renderList() {
    const box = document.getElementById("wasm-plugin-list");
    if (!box) return;
    const rows = this.data?.providers || [];
    if (!rows.length) {
      box.innerHTML = `<div class="empty-market muted">还没有装任何 WASM 插件。点「导入本机官方插件」把
        Agent2API 目录里的包复制过来（之后由我们自己的宿主执行），或上传本地 zip。</div>`;
      return;
    }
    box.innerHTML = rows.map((row) => {
      const caps = (row.capabilities || [])
        .map((c) => `<span class="tag">${esc(c)}</span>`).join("");
      const state = row.ready
        ? '<span class="tag ok">就绪</span>'
        : `<span class="tag warn">${esc(row.error || "未就绪")}</span>`;
      const icon = pluginRowIcon(row, "wasm");
      return `<div class="provider-row wasm-pack-row" data-provider="${esc(row.provider)}">
        <div class="provider-main">
          <div class="provider-name">${icon}${esc(row.label)}
            <span class="tag">${esc(row.version || "—")}</span>
            <span class="tag ${row.enabled ? "ok" : "warn"}">${row.enabled ? "已启用" : "已停用"}</span>
            ${state}
          </div>
          <div class="provider-meta">
            <code>${esc(row.platform)}</code>
            <span class="muted">${row.accounts} 个账号</span>
            ${caps}
          </div>
        </div>
        <div class="provider-actions">
          <button class="btn btn-ghost btn-sm" onclick="WasmPlugins.toggle('${esc(row.id)}', ${row.enabled ? "false" : "true"})">
            ${row.enabled ? `${svgIcon("pause")} 停用` : `${svgIcon("play")} 启用`}</button>
          <button class="btn btn-ghost btn-sm" onclick="WasmPlugins.uninstall('${esc(row.id)}')">${svgIcon("trash")} 卸载</button>
        </div>
      </div>`;
    }).join("");
  },

  async action(path, okText, body) {
    try {
      const res = await api(`/api/plugin-market/wasm/${path}`, { method: "POST", body });
      // start/reload 在「没有已启用的 wasm 插件」时会按设计拒绝启动：
      // 不能报成功，否则弹「已启动」而卡片仍是「未启动」，自相矛盾。
      const wantsRunning = path === "start" || path === "reload";
      if (wantsRunning && res && res.running === false) {
        toast(res.error || "WASM 宿主未启动：还没有已启用的 wasm 插件", "err");
      } else {
        toast(okText, "ok");
      }
      await this.load(true);
      try { await PlatformCenter.load(); } catch (e) {}
      try { await Tree.load(); } catch (e) {}
      return res;
    } catch (e) {
      toast(e.message, "err");
      return null;
    }
  },

  startHost() {
    toast("正在启动 WASM 宿主…（首次会先从本机官方插件库采纳插件）");
    return this.action("start", "WASM 宿主已启动");
  },
  reloadHost() {
    toast("正在重载 WASM 宿主…");
    return this.action("reload", "WASM 宿主已重载");
  },
  stopHost() { return this.action("stop", "WASM 宿主已停止"); },

  async discover() {
    toast("正在扫描本机插件目录…");
    try {
      const res = await api("/api/plugin-market/wasm/plugins/discover",
        { method: "POST", body: {} });
      if (res.reason === "missing") {
        toast(`没有找到本机插件目录：${res.source}。请用「本地 zip」安装，或到插件市场装一个 wasm 包。`, "err");
      } else if (res.added?.length) {
        toast(`已导入 ${res.added.length} 个插件`
          + (res.failed?.length ? `，失败 ${res.failed.length} 个` : ""), "ok");
      } else {
        toast("没有新的插件可导入"
          + (res.skipped?.length ? `（已装 ${res.skipped.length} 个）` : ""), "ok");
      }
      await this.load(true);
      try { await PlatformCenter.load(); } catch (e) {}
      try { await Tree.load(); } catch (e) {}
    } catch (e) { toast(e.message, "err"); }
  },

  pickZip() {
    const input = document.getElementById("wasm-plugin-zip");
    if (input) input.click();
  },

  async onZip(input) {
    const file = input?.files?.[0];
    input.value = "";
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    try {
      toast("正在安装插件包…");
      await api("/api/plugin-market/wasm/plugins/upload", { method: "POST", form: form });
      toast("插件已安装", "ok");
      await this.load(true);
      try { await PlatformCenter.load(); } catch (e) {}
    } catch (e) { toast(e.message, "err"); }
  },

  toggle(id, enabled) {
    return this.action("plugins/toggle", enabled ? "插件已启用" : "插件已停用",
      { id, enabled });
  },

  async uninstall(id) {
    if (!confirm(`确定卸载 ${id}？它映射的平台会从平台清单消失。`)) return;
    await this.action("plugins/uninstall", "插件已卸载", { id });
  },
};

/* ---------- 树 ---------- */
const Tree = {
  data: null,
  expanded: new Set(),
  detailOpen: new Set(),   // 展开额度详情的账号 id
  /* 正在查询额度的账号 id：点「刷新额度」后到后端真正返回之间，行内要能看得出
     「正在刷新」——否则只有一个 2.6s 就消失的 toast，用户会以为按钮没反应。
     这个集合既驱动行内转圈，也驱动轮询的退出条件。 */
  refreshing: new Set(),
  async load(opts = {}) {
    if (!document.getElementById("tree")) return;   // 非账号管理页无需渲染
    try {
      this.data = await api("/api/tree");
      for (const p of this.data.platforms || []) {
        if (isCustomPlatform(p.platform)) CUSTOM_LABELS[p.platform] = p.name;
      }
      this.restoreExpanded(opts.keepExpanded);
      this.render();
      Quota.load();   // 树变化后同步顶部额度总览（仅在账号管理页生效）
    } catch (e) { toast(e.message, "err"); }
  },
  restoreExpanded(keepExpanded = false) {
    // 平台优先级拖拽结束后按拖前状态原样恢复，不再强行展开默认层。
    if (keepExpanded) return;
    // 默认展开平台根和第一层分组
    for (const p of this.data.platforms) {
      this.expanded.add(p.id);
      for (const c of p.children) if (c.type === "group") this.expanded.add(c.id);
    }
  },
  saveExpanded() {},
  countAccounts(node) {
    if (node.type === "account") return 1;
    return (node.children || []).reduce((s, c) => s + this.countAccounts(c), 0);
  },
  render() {
    const root = document.getElementById("tree");
    if (!this.data) return;
    let html = "";
    this.data.platforms.forEach((p) => { html += this.renderNode(p); });
    if (!html) html = `<div class="empty-tree">${svgIcon("box", "empty-tree-icon")}<p>还没有账号，点击右上角「添加账号」开始</p></div>`;
    root.innerHTML = html;
    this.bind();
  },
  renderNode(node) {
    if (node.type === "account") return this.renderAccount(node);
    const isPlatform = node.type === "platform";
    const collapsed = !this.expanded.has(node.id);
    const count = this.countAccounts(node);
    const hasChildren = (node.children || []).length > 0;
    let icon = "";
    if (isPlatform) icon = platformIcon(node.platform);
    else icon = `<span class="platform-icon group">${svgIcon("folder")}</span>`;

    const childrenHtml = (node.children || []).map((c) => this.renderNode(c)).join("");
    const emptyHint = !hasChildren && !isPlatform
      ? `<div class="muted" style="padding:4px 0 4px 30px;font-size:12px">（空分组）</div>` : "";

    return `
    <div class="tree-node" data-id="${node.id}" data-type="${node.type}" data-platform="${node.platform}">
      <div class="tree-row ${isPlatform ? "platform-row" : ""}" draggable="true" data-drop="${node.id}"
           ${isPlatform ? `title="拖动调整平台顺序（越靠上越靠前），点击展开 / 收起"` : ""}>
        ${isPlatform ? `<span class="tree-grip" title="拖动调整平台顺序">≡</span>` : ""}
        <span class="tree-caret ${collapsed ? "collapsed" : ""} ${!hasChildren && !isPlatform ? "leaf-hidden" : ""}"
              data-toggle="${node.id}">${svgIcon("chevron-down")}</span>
        ${icon}
        <span class="tree-label">
          ${isPlatform
            ? `<span class="tree-name">${esc(node.name)}</span>`
            : `<span class="tree-name name-editable" data-rename="${node.id}" data-type="${node.type}"
                  title="点击重命名">${esc(node.name)}</span>`}
          <span class="group-count">${count} 账号</span>
        </span>
        <span class="tree-actions">
          ${!isPlatform ? `<button class="icon-btn" title="编辑（改名 / 移动）" data-edit="${node.id}" data-type="group">${svgIcon("pencil")}</button>` : ""}
          <button class="icon-btn" title="添加子分组" data-addgroup="${node.id}" data-platform="${node.platform}">${svgIcon("folder-plus")}</button>
          ${!isPlatform ? `<button class="icon-btn danger" title="删除分组" data-delgroup="${node.id}">${svgIcon("trash")}</button>` : ""}
          ${isPlatform && isCustomPlatform(node.platform) ? `<button class="icon-btn" title="编辑提供商（名称 / baseUrl / 模型表）" data-edit-provider="${esc(node.platform)}">${svgIcon("pencil")}</button>
          <button class="icon-btn danger" title="删除提供商（连同其分组与账号）" data-del-provider="${esc(node.platform)}">${svgIcon("trash")}</button>` : ""}
        </span>
      </div>
      <div class="tree-children ${collapsed ? "collapsed-tree" : ""}">${childrenHtml}${emptyHint}</div>
    </div>`;
  },
  renderAccount(a) {
    const fullStatus = a.last_status || "";
    // 状态：桌面端行内显示文字徽章；触屏/窄屏行内隐藏，收进展开面板（account-meta-status）
    // 停用只影响反代（反代徽章显示「已停用」），签到状态照常展示
    let stCls, stText;
    if (platformMeta(a.platform)?.hasCheckin === false) {
      // 自定义提供商无签到概念：中性灰徽章，不渲染成黄色「未签到」
      stCls = "off"; stText = "无需签到";
    } else if (!fullStatus) { stCls = "warn"; stText = "未签到"; }
    else { stCls = statusClassFor(a.platform, fullStatus, a.last_ok); stText = fullStatus; }
    const stHtml = `<span class="account-status ${stCls}" data-status="${esc(stText)}" title="${esc(stText)}">${esc(stText)}</span>`;
    // 反代状态：与 API 反代页账号池同源；桌面端行内显示短徽章，完整原因/剩余时间在悬浮提示与展开面板
    const ps = proxyStateOf(a);
    const psBadge = `<span class="account-proxy ${ps.cls}" title="反代状态：${esc(ps.long)}">${esc(ps.short)}</span>`;
    // 账号级「优先使用该账号」：该平台优先只用勾选账号，全不可用才回落其它账号。
    // 只在真正会生效时显示徽章（参与反代），勾着但不反代的状态没有意义。
    const firstBadge = (a.use_first && a.proxy_enabled !== false && a.enabled)
      ? `<span class="account-first" title="优先使用该账号：本平台优先只调度该账号；它冷却 / 停用 / 额度用尽后才使用其它账号">优先</span>`
      : "";
    const toggleIcon = a.enabled ? svgIcon("pause") : svgIcon("power");
    const qs = quotaState(a.quota, a.platform);
    // 登录已失效：行内直接给「用手机验证码重新登录」入口（不再要求先进账号设置）
    const quotaExpired = !!a.quota?.expired;
    const isZcode = a.platform === "zcode";
    const refreshing = this.refreshing.has(a.id);
    const detailOpen = this.detailOpen.has(a.id);
    // 次要信息统一收纳进账号行展开面板；移动端 UID/签到状态也放这里（行内不再显示）
    const metaRows = [];
    metaRows.push(`<div class="account-meta-row account-meta-status" title="签到状态"><span class="account-meta-label">签到状态</span><span class="account-meta-value meta-status ${stCls}">${esc(stText)}</span></div>`);
    // 反代异常（冷却中/登录失效）时在异常提示旁提供「手动恢复」，立即清除池状态重新参与调度
    const pxNow = a.proxy || {};
    const canRestoreProxy = a.enabled && a.proxy_enabled !== false && (pxNow.cooling || pxNow.disabled);
    const proxyRestoreBtn = canRestoreProxy
      ? `<button class="icon-btn meta-proxy-reset" title="${pxNow.disabled ? "手动恢复：清除登录失效标记（若凭证仍失效会被再次禁用；建议先重新授权）" : "手动恢复：清除冷却，立即重新参与反代调度"}" data-proxy-reset="${a.id}">${svgIcon("refresh")}</button>`
      : "";
    metaRows.push(`<div class="account-meta-row account-meta-proxy" title="API 反代状态"><span class="account-meta-label">反代状态</span><span class="account-meta-value meta-status ${ps.cls}">${esc(ps.long)}</span>${proxyRestoreBtn}</div>`);
    if (a.use_first) {
      metaRows.push(`<div class="account-meta-row" title="账号级「优先使用该账号」"><span class="account-meta-label">调度优先级</span><span class="account-meta-value">优先使用该账号（${a.proxy_enabled === false ? "但未参与反代，暂不生效" : "本平台优先用它，不可用时才轮到其它账号"}）</span></div>`);
    }
    if (a.max_concurrency !== null && a.max_concurrency !== undefined) {
      const eff = a.max_concurrency_effective;
      const text = a.max_concurrency === 0
        ? "不限并发（账号级配置）"
        : `${a.max_concurrency} 路（账号级配置${eff !== a.max_concurrency ? `，忙码收窄中现为 ${eff || "不限"}` : ""}）`;
      metaRows.push(`<div class="account-meta-row" title="账号级并发上限：优先于平台插件默认值"><span class="account-meta-label">并发上限</span><span class="account-meta-value">${text}</span></div>`);
    }
    if (a.uid) {
      metaRows.push(`<div class="account-meta-row account-meta-uid" title="账号 UID"><span class="account-meta-label">UID</span><code>${esc(a.uid)}</code></div>`);
    }
    if (a.platform === "trae") {
      // 重置设备号按钮收纳到设备号值右侧（原行内按钮已移除，空出行宽）
      const dev = a.device_id
        ? `<code>${esc(a.device_id)}</code>`
        : `<span class="account-meta-value muted">未生成</span>`;
      metaRows.push(`<div class="account-meta-row" title="签到设备号"><span class="account-meta-label">设备号</span>${dev}<button class="icon-btn meta-device-reset" title="重置设备号并重试签到" data-reset-device="${a.id}">${svgIcon("refresh")}</button></div>`);
    } else if (a.platform === "qoder" && a.token_masked) {
      metaRows.push(`<div class="account-meta-row" title="Qoder 凭证 Token（脱敏）"><span class="account-meta-label">Token</span><code>${esc(a.token_masked)}</code></div>`);
    } else if (a.platform === "zcode") {
      // ZCode 的 Plan 凭证（zcodejwttoken）没有免交互续期途径：失效只能重新授权。
      // 实测该 JWT 通常不带 exp（只有 iat/sub），故「未声明」是正常状态而非异常。
      const exp = a.zcode_jwt_expires_at;
      const expText = exp ? fmtDateTime(exp) : "未声明（服务端判定）";
      metaRows.push(`<div class="account-meta-row" title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"><span class="account-meta-label">Plan JWT</span><span class="account-meta-value">${esc(expText)}</span></div>`);
    } else if (a.token_masked) {
      // 平台 account_view 钩子 / custom 下发的掩码凭证行
      const label = isCustomPlatform(a.platform) ? "API Key" : "Token";
      const expText = a.token_expires_at ? fmtDateTime(a.token_expires_at) : "不过期";
      metaRows.push(`<div class="account-meta-row" title="${esc(platformLabel(a.platform))} 凭证（脱敏）"><span class="account-meta-label">${label}</span><code>${esc(a.token_masked)}</code><span class="account-meta-value muted">${esc(expText)}</span></div>`);
    } else if (a.zcode_jwt_expires_at !== undefined) {
      // ZCode 业务 JWT 寿命短：展示到期时间供用户判断是否需续期（无 exp 属正常）
      const exp = a.zcode_jwt_expires_at;
      const expText = exp ? fmtDateTime(exp) : "未声明（服务端判定）";
      metaRows.push(`<div class="account-meta-row" title="ZCode 业务 JWT（Plan 通道凭证）。该凭证无免交互续期途径，失效时请重新授权"><span class="account-meta-label">Plan JWT</span><span class="account-meta-value">${esc(expText)}</span></div>`);
    }
    metaRows.push(`<div class="account-meta-row" title="账号添加时间"><span class="account-meta-label">添加时间</span><span class="account-meta-value">${a.created_at ? fmtDateTime(a.created_at) : "—"}</span></div>`);
    metaRows.push(`<div class="account-meta-row" title="最近签到时间"><span class="account-meta-label">最近签到</span><span class="account-meta-value" data-last-checkin>${a.last_checkin_at ? fmtDateTime(a.last_checkin_at) : "从未签到"}</span></div>`);
    return `
    <div class="tree-node" data-id="${a.id}" data-type="account" data-platform="${a.platform}">
      <div class="tree-row" draggable="true" data-drop="${a.id}" data-row-account="${a.id}" title="点击查看额度详情">
        <span class="tree-caret ${detailOpen ? "" : "collapsed"}">${svgIcon("chevron-down")}</span>
        ${platformIcon(a.platform)}
        <span class="tree-label">
          <span class="tree-name" title="${esc(a.name)}">${esc(a.name)}</span>
</span>
        ${stHtml}
        ${firstBadge}
        ${psBadge}
        <span class="account-quota ${refreshing ? "is-refreshing" : ""}">
          ${qs.bar}
          <span class="account-quota-text ${qs.cls}" title="${isZcode && qs.tokens ? esc(`${qs.tokens} token · ${ZCODE_UNIT_HINT}`) : "额度"}">${refreshing ? "查询中…" : esc(qs.text)}</span>
          <button class="icon-btn quota-refresh" title="${refreshing ? "正在查询额度…" : "刷新额度"}" data-quota-refresh="${a.id}" ${refreshing ? "disabled aria-busy=\"true\"" : ""}>${svgIcon("refresh-fill")}</button>
        </span>
        <span class="tree-actions">
          ${(platformMeta(a.platform)?.hasCheckin === false) ? "" : `<button class="icon-btn" title="立即签到" data-checkin="${a.id}">${svgIcon("play")}</button>`}
          ${platformMeta(a.platform)?.extra?.claims ? `<button class="icon-btn claim-btn" title="领取活动福利" data-claim="${a.id}">${svgIcon("gift")}</button>` : ""}
          ${(a.platform === "officeace" || a.platform === "wasm-officeace") ? `<button class="icon-btn" title="免费体验套餐：查询状态 / 开通（0 元，不自动续费）" data-officeace-trial="${a.id}">${svgIcon("gift")}</button>` : ""}
          ${quotaExpired ? `<button class="icon-btn reauth-quick" title="登录已失效：重新登录（默认手机验证码，也可切换 Cookie / 凭证；名称与分组保持不变）" data-reauth="${a.id}">${svgIcon("key")}</button>` : ""}
          ${platformMeta(a.platform)?.extra?.claimGift ? `<button class="icon-btn claim-btn" title="领取活动套餐（需人机验证）" data-zcode-claim="${a.id}">${svgIcon("gift")}</button>` : ""}
          <button class="icon-btn" title="编辑（改名 / 移动）" data-edit="${a.id}" data-type="account">${svgIcon("pencil")}</button>
          <button class="icon-btn" title="${a.enabled ? "停用（仅退出反代，签到/续期照常）" : "启用"}" data-toggle-enable="${a.id}" data-enabled="${a.enabled}">${toggleIcon}</button>
          <button class="icon-btn danger" title="删除" data-delaccount="${a.id}">${svgIcon("trash")}</button>
        </span>
      </div>
      <div class="tree-account-detail ${detailOpen ? "" : "collapsed-detail"}">
        <div class="account-meta">${metaRows.join("")}</div>
        ${quotaDetailHtml(a)}
      </div>
    </div>`;
  },
  bind() {
    const root = document.getElementById("tree");
    CreditTooltip.init();

    // 点击账号行展开/收起额度详情（行内按钮均已 stopPropagation）
    root.querySelectorAll("[data-row-account]").forEach((row) => {
      row.onclick = () => {
        const id = row.dataset.rowAccount;
        if (this.detailOpen.has(id)) this.detailOpen.delete(id); else this.detailOpen.add(id);
        this.render();
      };
    });

    // 刷新单账号额度
    root.querySelectorAll("[data-quota-refresh]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const aid = el.dataset.quotaRefresh;
        if (this.refreshing.has(aid)) return;      // 已在查询中，忽略重复点击
        // 先进入「查询中」再发请求：结果要等上游，不能让用户对着没反应的按钮干等
        this.refreshing.add(aid);
        this.paintRefresh(aid);
        try {
          await api(`/api/quota/refresh/${aid}`, { method: "POST" });
          this.pollQuota(aid);
        } catch (e) {
          this.refreshing.delete(aid);
          this.paintRefresh(aid);
          toast(e.message, "err");
        }
      };
    });

    // 手动恢复反代异常状态（冷却中/登录失效）：清除账号池标记后立即重新参与调度
    root.querySelectorAll("[data-proxy-reset]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const aid = el.dataset.proxyReset;
        try {
          const res = await api(`/api/proxy/reset/${aid}`, { method: "POST" });
          toast(res.changed ? "已恢复为正常状态" : "该账号当前已是正常状态", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });

    // 插件平台通用领取：调用后端账号的 claim 钩子（不依赖浏览器过码）
    root.querySelectorAll("[data-claim]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (el.disabled) return;
        el.disabled = true;
        try {
          const res = await api(`/api/accounts/${el.dataset.claim}/claim`,
                                { method: "POST" });
          toast(res.status || (res.ok ? "领取成功" : "没有可领取的福利"),
                res.ok ? "ok" : "");
          Quota.load();
        } catch (e) {
          toast(e.message, "err");
        } finally {
          el.disabled = false;
        }
      };
    });

    // ZCode：领取活动套餐（需浏览器过码，见 ZcodeClaim）
    root.querySelectorAll("[data-zcode-claim]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        ZcodeClaim.open(el.dataset.zcodeClaim);
      };
    });

    // 展开/折叠
    root.querySelectorAll("[data-toggle]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        const id = el.dataset.toggle;
        if (this.expanded.has(id)) this.expanded.delete(id); else this.expanded.add(id);
        this.render();
      };
    });
    // 平台行点击也展开/折叠
    root.querySelectorAll(".platform-row").forEach((row) => {
      row.onclick = () => {
        const id = row.closest(".tree-node").dataset.id;
        if (this.expanded.has(id)) this.expanded.delete(id); else this.expanded.add(id);
        this.render();
      };
    });

    // 重命名（点击名称）
    root.querySelectorAll("[data-rename]").forEach((el) => {
      el.onclick = (ev) => { ev.stopPropagation(); RenameModal.open(el.dataset.rename, el.dataset.type); };
    });
    // 编辑按钮（改名 / 移动）
    root.querySelectorAll("[data-edit]").forEach((el) => {
      el.onclick = (ev) => { ev.stopPropagation(); RenameModal.open(el.dataset.edit, el.dataset.type); };
    });

    // 登录已失效账号的快捷入口：直接打开「重新登录」弹窗（验证码平台主路径）
    root.querySelectorAll("[data-reauth]").forEach((el) => {
      el.onclick = (ev) => {
        ev.stopPropagation();
        ReauthModal.open(el.dataset.reauth);
      };
    });
    // 添加子分组
    root.querySelectorAll("[data-addgroup]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const name = prompt("新分组名称：");
        if (!name || !name.trim()) return;
        try {
          await api("/api/tree/group", { method: "POST", body: { name: name.trim(), parent_id: el.dataset.addgroup } });
          toast("分组已创建", "ok"); this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 删除分组
    root.querySelectorAll("[data-delgroup]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("删除该分组？子分组与账号将移动到上一级。")) return;
        try { await api(`/api/tree/group/${el.dataset.delgroup}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
    // 编辑/删除自定义提供商（平台根上的按钮）
    root.querySelectorAll("[data-edit-provider]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        await ProviderModal.edit(el.dataset.editProvider);
      };
    });
    root.querySelectorAll("[data-del-provider]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const platform = el.dataset.delProvider;
        const label = platformLabel(platform);
        if (!confirm(`确定删除提供商「${label}」？其分组与账号（含凭证、签到记录）将一并删除。`)) return;
        try {
          await api(`/api/providers/${platform.split(":")[1]}`, { method: "DELETE" });
          toast("提供商已删除", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // Trae 设备号：每账号独立随机；遇到「当前设备今日已签到」可换设备后重试
    root.querySelectorAll("[data-reset-device]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("将为该 Trae 账号生成新的独立设备号，并立即重试签到，确定继续吗？")) return;
        try {
          const res = await api(`/api/accounts/${el.dataset.resetDevice}/reset-device`, {
            method: "POST", body: { retry_checkin: true },
          });
          toast(`设备号已重置为 ${res.device_id}，正在重试签到…`, "ok");
          this.load();
          this.pollAccount(el.dataset.resetDevice);  // 重试完成后自动刷新额度
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 删除账号
    root.querySelectorAll("[data-delaccount]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("确定删除该账号？凭证与签到记录将一并删除。")) return;
        try { await api(`/api/tree/account/${el.dataset.delaccount}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
    // 启用/停用
    root.querySelectorAll("[data-toggle-enable]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        try {
          await api(`/api/tree/account/${el.dataset.toggleEnable}`, { method: "PATCH", body: { enabled: el.dataset.enabled !== "true" } });
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    // 单账号签到：后台执行（限流重试最长约 2 分钟），轮询账号状态直到更新
    root.querySelectorAll("[data-checkin]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        const node = el.closest(".tree-node");
        const badge = node?.querySelector(".account-status");
        const old = badge?.dataset.status || badge?.textContent || "";
        const oldCls = badge ? [...badge.classList].find(c => c !== "account-status") || "off" : "off";
        applyAccountStatus(node, "warn", "签到中…（限流会自动重试，约 1-2 分钟）");
        try {
          await api(`/api/checkin/run/${el.dataset.checkin}`, { method: "POST" });
          this.pollAccount(el.dataset.checkin, node, old, oldCls);
        } catch (e) {
          toast(e.message, "err");
          if (node && old) applyAccountStatus(node, oldCls, old);
        }
      };
    });
    // 果办免费体验套餐：先只读预览，确认协议后才会提交零元订单
    root.querySelectorAll("[data-officeace-trial]").forEach((el) => {
      el.onclick = async (ev) => {
        ev.stopPropagation();
        await OfficeAceTrial.open(el.dataset.officeaceTrial);
      };
    });
    // 拖拽：
    //  - 账号/分组 → 分组或平台根（现有移动语义）
    //  - 平台根 → 平台根（重排优先级）；拖动期间用根节点上的类收起全部子节点，
    //    松手后移除类即恢复拖拽前的展开状态，不动 expanded 集合。
    let dragId = null, dragType = null, dragPlatform = null;
    root.querySelectorAll("[draggable=true]").forEach((row) => {
      row.ondragstart = (ev) => {
        const node = row.closest(".tree-node");
        dragType = node.dataset.type;
        if (dragType === "platform") {
          dragId = node.dataset.platform;
          dragPlatform = node.dataset.platform;
          root.classList.add("platform-dragging");
          ev.dataTransfer.setData("text/plain", `platform:${dragPlatform}`);
        } else {
          dragId = node.dataset.id;
          dragPlatform = null;
          ev.dataTransfer.setData("text/plain", `${dragType}:${dragId}`);
        }
        row.classList.add("dragging");
        ev.dataTransfer.effectAllowed = "move";
      };
      row.ondragend = () => {
        row.classList.remove("dragging");
        root.classList.remove("platform-dragging");
        root.querySelectorAll(".drop-target,.drop-before,.drop-after").forEach((x) =>
          x.classList.remove("drop-target", "drop-before", "drop-after"));
        dragId = null; dragType = null; dragPlatform = null;
      };
    });
    root.querySelectorAll("[data-drop]").forEach((row) => {
      const node = row.closest(".tree-node");
      row.ondragover = (ev) => {
        if (!dragId) return;
        if (dragType === "platform") {
          if (node.dataset.type !== "platform") return;   // 平台只与平台根换序
          ev.preventDefault();
          ev.dataTransfer.dropEffect = "move";
          const rect = row.getBoundingClientRect();
          const after = ev.clientY > rect.top + rect.height / 2;
          row.classList.toggle("drop-before", !after);
          row.classList.toggle("drop-after", after);
          row.classList.remove("drop-target");
          return;
        }
        ev.preventDefault();
        row.classList.add("drop-target");
      };
      row.ondragleave = (ev) => {
        // 在行内子元素之间移动会触发 dragleave；只处理真正离开该行
        if (ev.relatedTarget && row.contains(ev.relatedTarget)) return;
        row.classList.remove("drop-target", "drop-before", "drop-after");
      };
      row.ondrop = async (ev) => {
        ev.preventDefault();
        const after = row.classList.contains("drop-after");
        row.classList.remove("drop-target", "drop-before", "drop-after");
        if (!dragId) return;
        if (dragType === "platform") {
          if (node.dataset.type !== "platform") return;
          const from = dragPlatform, to = node.dataset.platform;
          dragId = null; dragType = null; dragPlatform = null;
          await this.reorderPlatform(from, to, after);
          return;
        }
        const targetId = row.dataset.drop;
        if (targetId === dragId) return;
        try {
          if (dragType === "account") {
            await api(`/api/tree/account/${dragId}`, { method: "PATCH", body: { group_id: targetId } });
          } else {
            await api(`/api/tree/group/${dragId}`, { method: "PATCH", body: { parent_id: targetId } });
          }
          toast("已移动", "ok");
          this.load();
        } catch (e) { toast(e.message, "err"); }
        dragId = null; dragType = null; dragPlatform = null;
      };
    });
  },
  /** 平台根重排：ids 顺序即优先级；拖拽结束后按拖前展开状态重绘。 */
  async reorderPlatform(from, to, after) {
    if (!from || !to || from === to) return;
    const ids = this.data.platforms.map((p) => p.platform).filter((x) => x !== from);
    let at = ids.indexOf(to);
    if (at < 0) at = ids.length - 1;
    ids.splice(after ? at + 1 : at, 0, from);
    try {
      await api("/api/tree/platforms/reorder", { method: "POST", body: { ids } });
      toast("平台顺序已更新", "ok");
      await this.load({ keepExpanded: true });
    } catch (e) { toast(e.message, "err"); }
  },
  /** 只重绘某个账号的额度区块（不动整棵树）：
      整树重绘会重建 DOM，打断滚动与展开状态，而额度刷新只需要更新
      那一个「剩余 X / 查询中…」。 */
  paintRefresh(accountId) {
    const row = document.querySelector(`[data-row-account="${CSS.escape(accountId)}"]`);
    const host = row && row.querySelector(".account-quota");
    if (!host) { this.render(); return; }   // 行没找到（例如被折叠）：退回整树重绘
    const account = this.findAccount(accountId);
    if (!account) return;
    const qs = quotaState(account.quota, account.platform);
    const refreshing = this.refreshing.has(accountId);
    const isZcode = account.platform === "zcode";
    host.classList.toggle("is-refreshing", refreshing);
    const text = host.querySelector(".account-quota-text");
    if (text) {
      text.className = `account-quota-text ${qs.cls}`;
      text.textContent = refreshing ? "查询中…" : qs.text;
    }
    const btn = host.querySelector("[data-quota-refresh]");
    if (btn) {
      btn.disabled = refreshing;
      btn.title = refreshing ? "正在查询额度…" : "刷新额度";
      if (refreshing) btn.setAttribute("aria-busy", "true");
      else btn.removeAttribute("aria-busy");
    }
    // 展开面板里的额度详情也一起更新（它由后端快照渲染，刷新完成后才有新值）
    const detail = row.parentElement && row.parentElement.querySelector(".tree-account-detail");
    if (detail && !refreshing) {
      const card = detail.querySelector(".quota-card, .quota-card-hint");
      if (card) card.outerHTML = quotaDetailHtml(account);
    }
    if (isZcode && text) {
      text.title = qs.tokens ? `${qs.tokens} token · ${ZCODE_UNIT_HINT}` : "额度";
    }
  },
  findAccount(accountId) {
    let found = null;
    const walk = (node) => {
      if (found) return;
      if (node.type === "account") {
        if (node.id === accountId) found = node;
        return;
      }
      (node.children || []).forEach(walk);
    };
    ((this.data && this.data.platforms) || []).forEach(walk);
    return found;
  },
  /** 全量刷新期间把每个账号行都标成「查询中」——后端是一起发起的，
      只给顶部总览转圈会让下面每行的旧余额看起来像没在刷。 */
  markAllRefreshing(on) {
    const ids = [];
    const walk = (node) => {
      if (node.type === "account") { ids.push(node.id); return; }
      (node.children || []).forEach(walk);
    };
    ((this.data && this.data.platforms) || []).forEach(walk);
    if (on) ids.forEach((id) => this.refreshing.add(id));
    else ids.forEach((id) => this.refreshing.delete(id));
    if (!document.querySelector("[data-row-account]")) return;
    ids.forEach((id) => this.paintRefresh(id));
  },
  async pollQuota(accountId) {
    const deadline = Date.now() + 60000;
    try {
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        try {
          const res = await api(`/api/quota/status`);
          if ((res.refreshing || []).includes(accountId)) continue;
          await this.load();          // 拿到新快照：整树 + 顶部总览一起更新
          return;
        } catch (e) { /* 忽略轮询失败 */ }
      }
      await this.load();
    } finally {
      // 无论成功、超时还是异常，都要退出刷新态，否则按钮会一直转
      this.refreshing.delete(accountId);
      this.paintRefresh(accountId);
    }
  },
  async pollAccount(accountId, node, oldText, oldCls) {
    const deadline = Date.now() + 180000;  // 最多等 3 分钟
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 5000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) continue;           // 仍在执行
        if (node && res.last_status) {
          const plat = node.dataset?.platform || "";
          // 用接口返回的真实布尔 ok，不按文案关键字猜（ZCode/国际版文案不含关键字）
          applyAccountStatus(node, statusClassFor(plat, res.last_status, res.ok), res.last_status);
          const t = node.querySelector("[data-last-checkin]");
          if (t && res.last_checkin_at) t.textContent = fmtDateTime(res.last_checkin_at);
          toast(res.ok ? "签到成功" : "签到未成功", res.ok ? "ok" : "");
        }
        // 签到完成：重拉账号树与额度总览，额度展示自动更新
        // （后端在签到成功时已同步刷新额度快照，这里只需重新取缓存）
        this.load();
        return;
      } catch (e) { /* 轮询失败继续 */ }
    }
    if (node && oldText) applyAccountStatus(node, oldCls || "off", oldText);
  },
  async runAll(btn) {
    btn.disabled = true;
    const label = btn.querySelector("span");
    const oldText = label ? label.textContent : "";
    if (label) label.textContent = "签到中…";
    try {
      const res = await api("/api/checkin/run", { method: "POST", body: {} });
      const okCount = res.results.filter((r) => r.ok).length;
      toast(`签到完成：${okCount}/${res.results.length} 成功`, okCount === res.results.length ? "ok" : "");
      this.load();
    } catch (e) { toast(e.message, "err"); }
    btn.disabled = false;
    if (label) label.textContent = oldText || "全部签到";
  },
};

/* ---------- 授权窗口 ----------
   授权地址往往要等异步请求（WorkBuddy 取 state、AutoClaw 过风控验证）才拿到，
   等到那时再 window.open 会被浏览器当成非用户操作拦截。因此点击按钮时先同步
   打开一个占位窗口，拿到地址后再导航过去。 */
function openPlaceholderWindow() {
  let win = null;
  try { win = window.open("about:blank", "_blank"); } catch (e) { win = null; }
  if (win) {
    try {
      win.document.write(
        "<!doctype html><title>正在打开授权页面…</title>"
        + "<body style='font-family:system-ui,sans-serif;display:flex;"
        + "align-items:center;justify-content:center;height:90vh;color:#666'>"
        + "<p>正在初始化登录，请稍候…</p></body>");
      win.document.close();
    } catch (e) { /* 跨源前正常可写；失败不影响后续导航 */ }
  }
  return win;
}

/* ---------- AutoClaw 阿里云滑块（官方风控，必须用户在浏览器里完成） ----------
   AutoClaw 国际版的 oauth-url 接口强制要求 ali_captcha_verify_param，而该场景是
   **交互式滑块**（服务端无痕求解拿不到串）。这里按参考实现把官方 SDK 搬到页面里：
   初始化 → 预热 2.1s → 模拟鼠标活动 → 点击隐藏按钮弹出滑块 → 用户拖动 →
   captchaVerifyCallback 拿到参数。 */
const OfficeAceTrial = {
  accountId: "",
  canActivate: false,
  agreements: [],
  async open(accountId) {
    this.accountId = accountId;
    this.canActivate = false;
    this.agreements = [];
    try {
      const res = await api(`/api/officeace/accounts/${accountId}/subscription`);
      if (!res || !res.status) { toast("套餐状态未知", "err"); return; }
      if (res.status !== "inactive" || !res.canActivate) {
        toast(res.message || "当前不能开通", res.status === "active" ? "ok" : "");
        return;
      }
      this.canActivate = true;
      this.agreements = Array.isArray(res.agreements) ? res.agreements : [];
      document.getElementById("oa-trial-message").textContent = res.message || "";
      const list = document.getElementById("oa-trial-agreements");
      const links = this.agreements.filter((row) => row
        && /^https?:\/\//i.test(String(row.url || "")));
      list.innerHTML = links.map((row) => `<li><a href="${esc(row.url)}" target="_blank" rel="noreferrer">${esc(row.title || row.statement || "服务声明")}</a></li>`).join("");
      list.hidden = links.length === 0;
      document.getElementById("oa-trial-consent").checked = false;
      const btn = document.getElementById("oa-trial-activate");
      btn.disabled = true;
      btn.textContent = "开通免费套餐";
      const status = document.getElementById("oa-trial-status");
      status.className = "muted";
      status.textContent = "";
      document.getElementById("modal-officeace-trial").hidden = false;
    } catch (e) {
      toast(e.message || "查询套餐失败", "err");
    }
  },
  close() { document.getElementById("modal-officeace-trial").hidden = true; },
  toggle() {
    const consent = document.getElementById("oa-trial-consent");
    document.getElementById("oa-trial-activate").disabled =
      !(consent.checked && this.canActivate);
  },
  async activate() {
    if (!document.getElementById("oa-trial-consent").checked || !this.canActivate) return;
    const btn = document.getElementById("oa-trial-activate");
    const status = document.getElementById("oa-trial-status");
    btn.disabled = true;
    btn.textContent = "开通中…";
    status.className = "muted";
    status.textContent = "正在校验零元套餐并提交订单…";
    try {
      const res = await api(`/api/officeace/accounts/${this.accountId}/subscription`, {
        method: "POST",
        body: {
          confirm_agreements: true,
          agreements: this.agreements
            .filter((row) => row && row.statement && row.version)
            .map((row) => ({ statement: row.statement, version: row.version })),
        },
      });
      status.textContent = res.message || "";
      if (res.status === "activated" || res.status === "already_active") {
        toast(res.message || "套餐已开通", "ok");
        this.close();
        Tree.load();
        setTimeout(() => {
          const refresh = document.querySelector(`[data-quota-refresh="${this.accountId}"]`);
          if (refresh) refresh.click();
        }, 400);
      } else {
        toast(res.message || "开通结果待确认", res.status === "pending" ? "" : "err");
        btn.textContent = "已提交，请稍后查询";
        btn.disabled = true;
      }
    } catch (e) {
      status.textContent = e.message || "开通失败";
      toast(e.message || "开通失败", "err");
      btn.disabled = false;
      btn.textContent = "重试";
    }
  },
};

const AutoClawCaptcha = {
  _key: "",
  _loaded: false,
  _instance: null,
  _initPromise: null,
  _waiter: null,
  _lastParam: "",

  _sleep(ms) { return new Promise((r) => setTimeout(r, ms)); },

  _status(text) {
    const el = document.getElementById("autoclaw-captcha-status-text");
    if (el) el.textContent = text;
  },

  async _loadSdk(cfg) {
    const key = `${cfg.region || "ga"}:${cfg.prefix}:${cfg.sceneId}`;
    if (this._loaded && this._key === key) return;
    this._key = key;
    // AliyunCaptchaConfig 必须在 SDK 脚本执行前设置
    window.AliyunCaptchaConfig = {
      region: cfg.region || "ga", prefix: cfg.prefix || "",
    };
    if (typeof window.initAliyunCaptcha === "function") {
      this._loaded = true;
      return;
    }
    await new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
      script.onload = () => { this._loaded = true; resolve(); };
      script.onerror = () => reject(new Error("验证码组件加载失败，请检查网络"));
      document.head.appendChild(script);
    });
  },

  async _ensureInstance(cfg) {
    if (this._instance) return this._instance;
    if (this._initPromise) return this._initPromise;
    this._initPromise = (async () => {
      await this._loadSdk(cfg);
      if (typeof window.initAliyunCaptcha !== "function") {
        throw new Error("验证码组件不可用");
      }
      const instance = await new Promise((resolve, reject) => {
        let settled = false;
        const timer = setTimeout(() => {
          if (!settled) { settled = true; reject(new Error("验证码初始化超时")); }
        }, 20000);
        try {
          window.initAliyunCaptcha({
            SceneId: cfg.sceneId,
            mode: "popup",
            region: cfg.region || "ga",
            prefix: cfg.prefix,
            element: "#aliyun-captcha-element",
            button: "#aliyun-captcha-start",
            language: "cn",
            showErrorTip: false,
            getInstance: (inst) => {
              if (settled) return;
              settled = true;
              clearTimeout(timer);
              resolve(inst);
            },
            // SDK 会 await 这个回调；参考实现是 async。返回普通对象时
            // 部分浏览器/SDK 版本不会继续收尾，表现为「验证完了但界面一直等」。
            captchaVerifyCallback: async (result) => {
              const value = typeof result === "string"
                ? result
                : (result && (result.captchaVerifyParam || result.verifyParam));
              this._lastParam = value || "";
              try {
                console.log("[autoclaw-captcha] verify callback",
                            typeof result, String(value || "").slice(0, 120));
              } catch (e) { /* 忽略 */ }
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) {
                this._lastParam = "";   // 交给 waiter 即消费掉，不留到下一次
                this._status("验证通过，正在继续…");
                waiter.resolve(value || "");
              }
              return { captchaResult: true, bizResult: true };
            },
            onBizResultCallback: () => {},
            fail: () => {
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) waiter.reject(new Error("验证码校验失败，请重试"));
            },
            onError: (err) => {
              const waiter = this._waiter;
              this._waiter = null;
              if (waiter) waiter.reject(new Error((err && err.message) || "验证码组件出错"));
            },
          });
        } catch (e) {
          if (!settled) { settled = true; clearTimeout(timer); reject(e); }
        }
      });
      this._instance = instance;
      return instance;
    })();
    try {
      return await this._initPromise;
    } finally {
      this._initPromise = null;
    }
  },

  _simulateHuman() {
    try {
      for (let i = 0; i < 3; i++) {
        const x = Math.floor(100 + Math.random() * 300);
        const y = Math.floor(100 + Math.random() * 200);
        window.dispatchEvent(new MouseEvent("mousemove", {
          bubbles: true, cancelable: true, view: window,
          clientX: x, clientY: y, screenX: x + 50, screenY: y + 50,
        }));
      }
    } catch (e) { /* 忽略 */ }
  },

  async solve(cfg) {
    if (!cfg || !cfg.enabled) {
      throw new Error("上游未开放网页登录（验证码配置未启用）");
    }
    if (!cfg.prefix || !cfg.sceneId) {
      throw new Error("风控验证配置不完整，请稍后重试");
    }
    const modal = document.getElementById("modal-autoclaw-captcha");
    if (modal) modal.hidden = false;
    const startBtn = document.getElementById("aliyun-captcha-start");
    try {
      this._status("正在加载验证码…");
      const instance = await this._ensureInstance(cfg);
      this._instance = instance;
      // 客户端实测：SDK 预热不足 2.1 秒时触发会失败
      await this._sleep(2100);
      this._simulateHuman();
      if (startBtn) startBtn.disabled = false;
      this._status("请点击「开始验证」，然后在弹层左侧勾选「确认您不是机器人」…");

      return await new Promise((resolve, reject) => {
        let timer = 0;
        let settled = false;
        const done = (fn, value) => {
          if (settled) return;
          settled = true;
          this._waiter = null;
          clearTimeout(timer);
          if (modal) modal.hidden = true;
          if (startBtn) startBtn.disabled = true;
          // 一次验证后 SDK 内部状态已消耗：成功路径也复位，保证下次 solve 全新
          const keepResult = value;
          setTimeout(() => this.reset(), 0);
          fn(keepResult);
        };
        this._waiter = {
          resolve: (value) => {
            if (!value) { done(reject, new Error("未获取到验证参数，请重试")); return; }
            done(resolve, value);
          },
          reject: (error) => done(reject, error || new Error("验证码校验失败")),
        };
        timer = setTimeout(() => {
          if (!settled && this._waiter) {
            this._waiter.reject(new Error("验证码超时，请重试"));
          }
        }, 120000);
        // 极端情况下 SDK 在 waiter 建立前就回调了（复用实例），直接用缓存值
        // （_lastParam 只承载「刚拿到、还没交给 waiter」的瞬时报；交出去即清，
        //  绝不留到下一次 solve——验证串是一次性的，复用必被上游拒绝）
        if (this._lastParam) {
          const cached = this._lastParam;
          this._lastParam = "";
          this._waiter.resolve(cached);
        }
        // 由用户点击可见按钮触发滑块（程序化 click 在部分浏览器会被忽略）
      });
    } catch (e) {
      if (modal) modal.hidden = true;
      if (startBtn) startBtn.disabled = true;
      this.reset();   // 失败即复位，下次点击重新走完整滑块流程
      throw e;
    }
  },

  /** 复位验证码状态：弹层/按钮/等待者/残留参数全部清掉，并销毁 SDK 实例。
   *  一次验证（无论成败）后验证串与 SDK 内部状态都已消耗，不复位的话下一次
   *  点「授权添加」会表现为：旧参数秒回 → 换授权地址被上游风控拒绝 →
   *  「没弹滑块、没开授权页、直接失败」。 */
  reset() {
    this._lastParam = "";
    const waiter = this._waiter;
    this._waiter = null;
    if (waiter) waiter.reject(new Error("已取消验证"));
    try { this._instance?.destroy?.(); } catch (e) { /* SDK 老版本无 destroy */ }
    this._instance = null;
    this._initPromise = null;
    // 容器与触发按钮整体换新节点：SDK 会把内部状态/监听挂在元素上，
    // 复用旧节点重新 init 可能卡在初始化（参考实现为此每次换新容器）
    const holder = document.getElementById("aliyun-captcha-element");
    if (holder) holder.replaceWith(holder.cloneNode(false));
    const startBtn = document.getElementById("aliyun-captcha-start");
    if (startBtn) {
      const fresh = startBtn.cloneNode(false);
      startBtn.replaceWith(fresh);
      fresh.disabled = true;
    }
    this._status("正在加载验证码…");
  },

  /** 「开始验证」按钮：SDK 自己会在按钮上挂点击逻辑；这里只更新提示。 */
  begin() {
    this._status("请在弹出的弹层左侧勾选「确认您不是机器人」…");
  },

  cancel() {
    const waiter = this._waiter;
    this._waiter = null;
    const modal = document.getElementById("modal-autoclaw-captcha");
    if (modal) modal.hidden = true;
    const startBtn = document.getElementById("aliyun-captcha-start");
    if (startBtn) startBtn.disabled = true;
    if (waiter) waiter.reject(new Error("已取消验证"));
    this.reset();
  },
};

/* ---------- 授权流程（添加账号 / 重新授权共用） ----------
 * OAuth 逻辑不关心「新建」还是「覆盖已有账号」，只负责：
 *   发起授权 → 打开授权页 → 轮询直到拿到凭证 → 交给回调 onGranted 落库。
 * AddModal（新建）与 ReauthModal（重新授权）各自提供 onGranted。
 */
const AuthFlow = {
  // ctx: { platform, accountId, onGranted(platform, uid, credentials, flow), onFailed(msg) }
  stop() {
    this.stopped = true;
    if (this.timer) { clearTimeout(this.timer); this.timer = null; }
  },
  /** 在预先打开的占位窗口里打开授权页；没有可用窗口时退回 window.open。 */
  openAuth(url) {
    if (!url) return;
    const win = this.ctx?.popup;
    if (win && !win.closed) {
      try { win.location.replace(url); return; } catch (e) { /* fall through */ }
    }
    window.open(url, "_blank");
  },
  /** 通用鉴权流分发：流程类型/端点/间隔/文案全部来自平台 manifest。
   *  唯一保留的动态文案是 autoclaw-intl（hint 含上游返回的回调地址）。 */
  async start(ctx) {
    this.ctx = ctx;
    this.timer = null;
    this.stopped = true;   // 尚未开始轮询：stop() 尽早调用也不会漏掉定时器
    const meta = platformMeta(ctx.platform);
    const auth = meta?.auth;
    if (!auth || auth.type === "none" || auth.type === "paste-only") {
      throw new Error("该平台不支持 OAuth 授权，请用粘贴凭证方式添加");
    }
    if (auth.type === "sms") {
      throw new Error("该平台使用手机验证码登录，请回到添加弹窗操作");
    }
    let captchaParam = "";
    let popup = null;
    if (auth.captcha === "slider") {
      // 交互式滑块必须由用户在当前页面完成；参数交给后端换授权地址。
      // 授权页窗口等验证通过、拿到授权地址后才打开（用户要求：没过验证
      // 不开任何页面）；若 window.open 被拦截，step2 的「打开授权页面」
      // 链接兜底（点击属于用户手势，必然可开）。
      const cfg = await api(auth.prestart?.captchaConfig);
      if (!cfg || !cfg.enabled) {
        throw new Error("该平台当前未开放网页登录（上游验证码开关关闭）");
      }
      this.ctx.onCaptchaNeeded?.();
      captchaParam = await AutoClawCaptcha.solve(cfg);
      this.ctx.onCaptchaDone?.();
    } else {
      popup = this.ctx.popup;
    }
    const res = await api(auth.start, {
      method: "POST",
      body: { account_id: ctx.accountId || "",
              vendor: ctx.vendor || auth.vendor?.default || "",
              captcha_param: captchaParam },
    });
    const authUrl = res[auth.urlField || "auth_url"];
    if (auth.captcha === "slider") {
      // 滑块平台：验证已通过才到这里，现在才开授权页
      popup = openPlaceholderWindow();
      this.ctx.popup = popup;
    }
    this.openAuth(authUrl);
    const hint = HINT_BUILDERS[ctx.platform]
      ? HINT_BUILDERS[ctx.platform](res)
      : (auth.hint || "");
    this.ctx.onStarted?.({
      authUrl,
      manual: !!auth.manual,
      flowId: res.flow_id,
      hint,
    });
    this.poll(`${auth.poll}?flow_id=${res.flow_id}`, auth.interval || 3000);
  },
  /** 粘贴回调返回 ``pending``（如 CodeArts 的 secret 链接）后，续上原流程的轮询。 */
  resume(flowId) {
    const auth = platformMeta(this.ctx?.platform)?.auth;
    if (!flowId || !auth?.poll) return false;
    this.poll(`${auth.poll}?flow_id=${flowId}`, auth.interval || 3000);
    return true;
  },
  poll(url, interval, kind) {
    // 串行轮询：上一次请求返回后才排下一次（不再用 setInterval）。
    // setInterval 在上一次没返回时会继续堆叠新请求，服务端慢/卡时会把
    // 服务端压得更死、页面越来越卡；串行 + 连续失败指数退避可避免堆积。
    // 服务端还可以用 retry_after_ms 指定下一次间隔（上游 429 时退避）。
    this.stopped = false;
    let fails = 0;
    const tick = async () => {
      if (this.stopped) return;
      let retry = 0;
      try {
        const res = await api(url);
        fails = 0;
        if (res.status === "done") {
          this.stop();
          await this.ctx.onGranted(this.ctx.platform, res.uid || res.user_id || "", res.credentials);
          return;
        } else if (res.status === "failed") {
          this.stop();
          this.ctx.onFailed?.(res.error || "未知错误");
          return;
        } else if (res.status === "expired") {
          this.stop();
          this.ctx.onFailed?.("授权已超时，请关闭后重试。");
          return;
        }
        retry = Number(res.retry_after_ms) || 0;
      } catch (e) {
        fails += 1;   // 网络抖动 / 服务端忙：忽略，但退避后再试
      }
      if (this.stopped) return;
      const delay = retry > 0 ? retry
        : (fails ? Math.min(interval * Math.pow(2, fails - 1), 15000)
                 : interval);
      this.timer = setTimeout(tick, delay);
    };
    this.timer = setTimeout(tick, interval);
  },
};

/* 个别平台的动态授权文案（含上游响应数据；静态文案走 manifest 的 auth.hint） */
const HINT_BUILDERS = {
  "autoclaw-intl": (res) =>
    `1. 已打开 Z.ai 登录页（若被拦截，点击下方链接）。<br>`
    + `2. 登录成功后浏览器会跳转到 <code>${esc(res.callback_uri)}?code=…&amp;state=…</code>。`
    + "<b>本机部署</b>时本窗口会自动检测并保存；<b>服务器部署</b>时该地址落在你本机、"
    + "页面打不开是正常的——把<b>浏览器地址栏里的完整链接</b>粘贴到下方输入框，"
    + "点「提交回调完成添加」（也可点「从剪贴板粘贴」）。",
  // MiniMax Code（CN/国际）：设备码登录，本次确认码由 start 响应携带
  "minimax": (res) => minimaxHint(res, "MiniMax Code"),
  "minimax-global": (res) => minimaxHint(res, "MiniMax Code 国际版"),
};

function minimaxHint(res, label) {
  const code = esc(res.user_code || "");
  return `1. 已打开 ${label} 授权页（若被拦截，点击下方链接）。<br>`
    + `2. 登录后确认页面显示的验证码是 <b><code style="font-size:1.3em">${code || "（上游未返回，见授权页）"}</code></b>。<br>`
    + `3. 确认后本窗口会自动检测并保存凭证，无需粘贴任何链接。`;
}

/* ---------- 手动凭证（自定义提供商 / 小浣熊 / AutoClaw） ---------- */
function manualTip(platform) {
  if (isCustomPlatform(platform)) {
    return "直接粘贴该提供商的 API Key（Bearer 鉴权），保存时会先请求 "
      + "<code>{baseUrl}/models</code> 校验连通性。"
      + "<br>支持裸 Key、逐行 <code>apiKey=值</code>，或整段 JSON。";
  }
  return platformMeta(platform)?.paste?.tip || "粘贴该平台的登录凭证。";
}

function manualPlaceholder(platform) {
  if (isCustomPlatform(platform)) return "sk-...（API Key）或 apiKey=...";
  return platformMeta(platform)?.paste?.placeholder || "accessToken=...";
}

/** 从账号名里取手机号（Loomy 默认命名 `Loomy-手机号`），没有返回空串。 */
function phoneFromAccountName(name) {
  const m = String(name || "").match(/1[3-9]\d{9}/);
  return m ? m[0] : "";
}

/** 在账号树里按「平台 + uid」找已有账号（「重新添加已失效账号」的落点）。 */
function findTreeAccount(platform, uid, data = null) {
  const wanted = String(uid || "").trim();
  if (!wanted) return null;
  let found = null;
  const walk = (node) => {
    if (node.type === "account" && node.platform === platform
        && String(node.uid || "").trim() === wanted) found = node;
    (node.children || []).forEach(walk);
  };
  ((data || Tree.data)?.platforms || []).forEach(walk);
  return found;
}

/** 把粘贴文本解析成凭证对象：整段 JSON / 逐行 k=v / 裸 token。 */
function parseManualCreds(platform, text) {
  const raw = String(text || "").trim();
  if (!raw) return {};
  if (raw.startsWith("{")) {
    try {
      const obj = JSON.parse(raw);
      return normalizeManualCreds(platform, obj);
    } catch (e) {
      throw new Error("凭证 JSON 解析失败：" + e.message);
    }
  }
  const out = {};
  for (const line of raw.split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Za-z][\w-]*)\s*[:=]\s*(.+?)\s*$/);
    if (!m) continue;
    out[m[1]] = m[2].replace(/^["']|["']$/g, "");
  }
  if (!Object.keys(out).length) {
    if (isCustomPlatform(platform)) return normalizeManualCreds(platform, { apiKey: raw });
    // Cookie 型平台：整段原文就是 Cookie 串（无 `k=v` 结构也照原样交给后端，
    // 由后端按平台口径解析）；其它平台裸文本按 accessToken 处理。
    const field = platformMeta(platform)?.tokenField || "accessToken";
    if (field === "cookie") return normalizeManualCreds(platform, { cookie: raw });
    return normalizeManualCreds(platform, { [field]: raw });
  }
  // Cookie 型平台（tokenField=cookie）：形如 "a=1; b=2" 的整行是**一条 Cookie**
  // （多个键），不是多个凭证字段——原样交给后端解析。
  if ((platformMeta(platform)?.tokenField || "accessToken") === "cookie") {
    const single = Object.keys(out).length === 1
      && /^(cookie|Cookie|cookies)$/.test(Object.keys(out)[0]);
    if (!single) return normalizeManualCreds(platform, { cookie: raw });
  }
  return normalizeManualCreds(platform, out);
}

/** 常见字段别名归一（参考实现兼容 api_base / appKey / appSecret 等写法）。 */
function normalizeManualCreds(platform, src) {
  const c = { ...(src || {}) };
  const pick = (...keys) => {
    for (const k of keys) {
      const v = c[k];
      if (typeof v === "string" && v.trim()) return v.trim();
    }
    return "";
  };
  if (isCustomPlatform(platform)) {
    const key = pick("apiKey", "api_key", "key", "token", "accessToken", "access_token");
    if (!key) throw new Error("缺少 API Key");
    const out = { apiKey: key };
    const base = pick("baseUrl", "base_url", "api_base", "apiBase");
    if (base) out.baseUrl = base;
    return out;
  }
  if (platform === "officeace") {
    // 果办凭据是模型网关基址 + Basic(appKey:appSecret)，完整登录凭据还带
    // AK/SK/DPoP。官方 models.json 的嵌套结构交给后端 probe 归一，这里保留
    // 全部字段（不要落到 accessToken 的单 token 口径）。
    if (!Object.keys(c || {}).length) throw new Error("缺少 OfficeAce 凭据");
    return { ...c };
  }
  // 凭证字段名由平台 manifest 的 tokenField 决定（默认 accessToken）：
  // Cookie 型平台（百度搭子）落 cookie 字段，其余仍是 accessToken。
  // 注意：主凭证校验必须按 tokenField 分派——Cookie 型平台没有 accessToken，
  // 先查 accessToken 会让「粘贴整行 Cookie」必然报「缺少 accessToken」。
  const tokenField = platformMeta(platform)?.tokenField || "accessToken";
  const access = pick(tokenField, "accessToken", "access_token", "token", "access",
                      "apiKey", "api_key", "key");
  const out = {};
  if (tokenField === "cookie") {
    // 粘贴的是「name=value; name2=value2」整行 Cookie
    const cookie = pick("cookie", "Cookie", "cookies") || access;
    if (!cookie) throw new Error("缺少 Cookie");
    out.cookie = cookie;
  } else {
    if (!access) throw new Error(`缺少 ${tokenField}`);
    out[tokenField] = access;
    if (tokenField === "accessToken") {
      out.refreshToken = pick("refreshToken", "refresh_token");
    }
  }
  const device = pick("deviceId", "device_id");
  if (device) out.deviceId = device;
  const expires = pick("expiresAt", "expires_at");
  if (expires) {
    const n = Number(expires);
    if (isFinite(n)) out.expiresAt = n > 1e11 ? n / 1000 : n;
  }
  // 平台连接信息（gateway / provider / baseUrl 等）由后端
  // `_decorate_platform_credentials` 统一注入，前端不再各自拼这些字段。
  return out;
}

/** 粘贴凭证的保存前测活（manifest 的 paste.check 声明端点）。
 *
 * 平台声明了 ``paste.check``（POST，body 用平台主凭证字段名）时，先用粘贴
 * 原文探一次上游：凭证拼错、缺 httpOnly 会话键、已过期都会在这里被拦住，
 * 不会先入库再显示「登录已失效」。
 *
 * 返回：通过 → 测活端点回传的凭证（可能含上游签发的 token，优先用它）；
 *       失败/未声明 → null 表示已提示用户、调用方应中止；未声明测活时
 *       原样返回传入的 credentials。
 */
async function verifyPastedCreds(platform, text, credentials) {
  const check = platformMeta(platform)?.paste?.check;
  if (!check) return credentials;
  const field = platformMeta(platform)?.paste?.tokenField || "accessToken";
  // 带上平台与已解析的完整凭证：通用测活端点按平台构客户端（CodeArts 这类
  // 多字段凭证只传 access_key_id 探不了）；旧端点只会读自己认识的字段。
  const body = { platform, credentials, [field]: credentials[field] || text };
  try {
    const res = await api(check, { method: "POST", body });
    if (res && res.credentials && Object.keys(res.credentials).length) {
      return res.credentials;
    }
    return credentials;
  } catch (e) {
    toast(`凭证校验失败：${e.message}`, "err");
    return null;
  }
}

/** WASM 插件平台：把录入的插件原生凭证交 `account.normalize`，一次性拿到
 *  可入库的 secret（插件在 normalize 里自己做校验/换 token）。裸文本（如整段
 *  Cookie 或 accessToken）与 JSON 凭据都按原文提交，不再强行包成对象。
 *  provider / 账号槽位由后端 `_decorate_platform_credentials` 统一补齐。 */
async function buildWasmCredentials(platform, text) {
  const raw = String(text || "").trim();
  if (!raw) throw new Error("请先填写插件凭证");
  let res;
  try {
    res = await api(`/api/wasm/platforms/${encodeURIComponent(platform)}/normalize`,
      { method: "POST", body: { credentials: raw } });
  } catch (e) {
    throw new Error(e.message || "凭证校验失败");
  }
  const account = res && res.account;
  const secret = account && account.secret;
  if (secret == null || (typeof secret === "object" && !Object.keys(secret).length)) {
    throw new Error("插件没有返回可用凭证");
  }
  const pub = (account && account.public) || {};
  return { wasmSecret: secret, wasmLabel: pub.name || pub.nickname || "" };
}

/** 校验粘贴的是不是「回调链接」而不是授权页/登录页地址。返回错误文案，空串=通过。

    校验规则来自平台 manifest（auth.callbackPaste.validate：hosts/paths/schemes）。
 */
function validateCallbackUrl(platform, raw) {
  const cp = platformMeta(platform)?.auth?.callbackPaste?.validate;
  if (!cp) return "";
  let u;
  try { u = new URL(String(raw || "").trim()); } catch (e) {
    return "不是合法链接，请复制浏览器地址栏里的完整回调链接";
  }
  // 多种合法形态取并集：自定义协议（schemes 前缀）或 http(s) 回调（hosts+paths）。
  // 无 schemes 的平台 schemeOk 恒为 false，行为与旧的「hosts+paths」规则一致。
  const schemeOk = (cp.schemes || []).some((s) => String(raw || "").startsWith(s));
  const hostOk = !(cp.hosts || []).length || cp.hosts.includes(u.hostname);
  const pathOk = !(cp.paths || []).length || cp.paths.includes(u.pathname);
  if (!(schemeOk || hostOk && pathOk)) {
    return "不是该平台的回调链接，请复制浏览器地址栏里的完整回调链接";
  }
  return "";
}

/** 粘贴回调这一步的引导文案（按平台），endpoint 一律取自 manifest。 */
const CALLBACK_PASTE_UI = {
  codearts: {
    tip: "登录过程中可能有两跳（门户中转），最后浏览器会回到 "
      + "<code>http://127.0.0.1:18080/oauth/callback?code=…</code>。<b>本机部署</b>会自动完成；"
      + "<b>服务器部署</b>时该地址在你本机、页面打不开是正常的。请复制<b>地址栏里的完整链接</b>"
      + "粘贴提交；登录页「复制链接」给的 <code>secret=…</code> 形态也能用"
      + "（但拿不到刷新令牌，约一小时后需重登）。",
    placeholder: "http://127.0.0.1:18080/oauth/callback?code=...",
  },
  raccoon: {
    tip: "登录成功后浏览器会跳转到 <code>http://127.0.0.1:18080/auth/callback?code=…</code>"
      + "（或 <code>office-raccoon://…</code>）。<b>本机部署</b>会自动完成；"
      + "<b>服务器部署</b>时页面打不开是正常的，请复制<b>地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://127.0.0.1:18080/auth/callback?code=...&state=...",
  },
  "autoclaw-intl": {
    tip: "登录成功后浏览器会跳转到 <code>http://localhost:&lt;端口&gt;/auth/callback-…?code=…</code>，"
      + "本机没有监听该端口、页面打不开是正常的。<b>请复制地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://localhost:18432/auth/callback-zai?code=...&state=...",
  },
  trae: {
    tip: "登录成功后浏览器会跳转到 <code>127.0.0.1:18080/authorize?refreshToken=…</code>，"
      + "服务器部署时收不到，请复制<b>地址栏里的完整链接</b>粘贴到下面提交。",
    placeholder: "http://127.0.0.1:18080/authorize?refreshToken=...",
  },
};

/** 该平台是否支持「粘贴回调链接」，以及提交端点（manifest: auth.callbackPaste）。 */
function callbackPasteMeta(platform) {
  return platformMeta(platform)?.auth?.callbackPaste || null;
}


/* ---------- 添加账号弹窗 ---------- */
const AddModal = {
  flow: null, timer: null, groups: [], tree: null,
  smsDeviceId: "", smsMsgId: "",
  magpie: null,    // 当前 Magpie 插件平台声明的鉴权方法
  wasm: null,      // 当前 WASM 插件平台的登录方式与进行中的流程
  method: "sms",   // 登录方式：sms=手机验证码（默认）/ cred=粘贴 Cookie·凭证
  async open() {
    document.getElementById("modal-add").hidden = false;
    document.getElementById("add-step1").hidden = false;
    document.getElementById("add-step2").hidden = true;
    document.getElementById("add-name").value = "";
    // 加载分组选项
    const sel = document.getElementById("add-group");
    try {
      const data = await api("/api/tree");
      this.tree = data;
      for (const p of data.platforms || []) {
        if (isCustomPlatform(p.platform)) CUSTOM_LABELS[p.platform] = p.name;
      }
      // 平台根直接取树数据（自定义提供商根天然动态）；树拉取失败才退固定表
      const roots = (data.platforms || []).filter((p) => p.type === "platform");
      let html = roots.map((p) =>
        `<option value="root:${esc(p.platform)}">${esc(p.name)} 根目录</option>`).join("\n");
      const walk = (node, prefix) => {
        if (node.type !== "group") return;
        html += `<option value="${node.id}">${prefix}${esc(node.name)}（${esc(platformLabel(node.platform))}）</option>`;
        for (const c of node.children || []) walk(c, prefix + "　");
      };
      for (const p of data.platforms) for (const c of p.children || []) walk(c, "");
      sel.innerHTML = html;
    } catch (e) {
      sel.innerHTML = PLATFORM_ORDER.map((p) =>
        `<option value="root:${p}">${PLATFORM_LABEL[p]} 根</option>`).join("");
    }
    sel.onchange = () => this.syncOAuthButton();
    this.syncOAuthButton();
  },
  // 备注名跟随所选平台预填前缀（WorkBuddy- / Trae-）：
  // 未填或只留前缀时替换为新前缀；已带旧前缀的自定义后缀保留，纯自定义名不动
  syncNamePrefix(platform) {
    const input = document.getElementById("add-name");
    if (!input) return;
    const cur = input.value.trim();
    const newPrefix = `${platformNamePrefix(platform)}-`;
    if (!cur) { input.value = newPrefix; return; }
    // 长前缀优先匹配：「WorkBuddy-Intl-主号」不能被「WorkBuddy-」先截走
    const hit = [...Object.keys(PLATFORM_LABEL), ...Object.keys(CUSTOM_LABELS)]
      .map(platformNamePrefix)
      .sort((a, b) => b.length - a.length)
      .find((l) => cur.startsWith(`${l}-`));
    if (hit) input.value = newPrefix + cur.slice(hit.length + 1);
  },
  close() {
    document.getElementById("modal-add").hidden = true;
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    AuthFlow.stop();
    this.cancelWasmLogin();
    if (this.popup && !this.popup.closed) this.popup.close();
    this.popup = null;
    this.flow = null;
    this.smsDeviceId = "";
    this.smsMsgId = "";
    this.magpie = null;
    this.wasm = null;
  },
  groupName() {
    const v = document.getElementById("add-group").value;
    const n = document.getElementById("add-name").value.trim();
    return { group: v, name: n };
  },
  // 所选分组与目标平台不符时自动落到该平台根目录
  groupForPlatform(platform) {
    const { group } = this.groupName();
    if (!group || group === `root:${platform}`) return `root:${platform}`;
    // 在树里找该分组的所属平台
    let owner = null;
    const walk = (node, pf) => {
      const cur = node.type === "platform" ? node.platform : pf;
      if (node.id === group) owner = cur;
      (node.children || []).forEach((c) => walk(c, cur));
    };
    (this.tree?.platforms || []).forEach((p) => walk(p, p.platform));
    if (owner === platform) return group;
    toast(`所选分组属于 ${platformLabel(owner)}，已自动改存到 ${platformLabel(platform)} 根目录`);
    return `root:${platform}`;
  },
  // 根据所选分组解析所属平台（root:xxx 或树中分组节点）。
  // ⚠️ 自定义提供商的平台根是 root:custom:<id>（含第二个冒号），必须只截掉
  // "root:" 前缀——用 split(":")[1] 会得到 "custom"，isCustomPlatform 判定失败，
  // 添加弹窗就会既没有授权按钮也没有粘贴框。
  platformOfGroup() {
    const { group } = this.groupName();
    if (String(group).startsWith("root:")) return group.slice("root:".length);
    let owner = null;
    const walk = (node, pf) => {
      const cur = node.type === "platform" ? node.platform : pf;
      if (node.id === group) owner = cur;
      (node.children || []).forEach((c) => walk(c, cur));
    };
    (this.tree?.platforms || []).forEach((p) => walk(p, p.platform));
    return owner;
  },
  // 底部仅保留一个 OAuth 按钮，文案与配色跟随所选分组的平台
  syncOAuthButton() {
    const platform = this.platformOfGroup();
    const btn = document.getElementById("add-oauth-btn");
    const label = document.getElementById("add-oauth-label");
    if (!btn || !label) return;
    if (platform) this.syncNamePrefix(platform);
    const auth = platformMeta(platform)?.auth;
    const brand = platform === "autoclaw-intl" ? "btn-autoclaw" : `btn-${platform}`;
    for (const cls of [...btn.classList]) {
      if (cls.startsWith("btn-") && cls !== "btn-sm") btn.classList.remove(cls);
    }
    if (brand !== "btn-undefined" && platform) btn.classList.add(brand);
    label.textContent = `${platformLabel(platform)} 授权添加`;

    // OAuth 按钮 / 粘贴兜底 / 国际版登录方式 —— 全部由 manifest 驱动
    const oauthCapable = !!(auth && (auth.type === "device-poll"
                                     || auth.type === "url-poll"));
    const manualOnly = MANUAL_PLATFORMS.includes(platform);
    const isCustom = isCustomPlatform(platform);
    const smsFlow = smsFlowOf(platform);
    // 第三方插件平台（Magpie）：鉴权方式由插件声明，走独立面板
    const magpieFlow = !!(auth && auth.type === "magpie");
    // Agent2Providers WASM 插件平台：登录方式同样由插件声明（login_methods）
    const wasmFlow = !!(auth && auth.type === "wasm");
    const magpieBox = document.getElementById("add-magpie");
    if (magpieBox) magpieBox.hidden = !magpieFlow;
    const wasmBox = document.getElementById("add-wasm");
    if (wasmBox) wasmBox.hidden = !wasmFlow;
    if (!wasmFlow) {
      this.stopWasmPoll();
      this.wasm = null;
    }
    // 短信 + 粘贴都能用 → 给「手机验证码 / Cookie·凭证」切换，默认验证码
    const both = hasBothLoginFlows(platform);
    btn.hidden = manualOnly || isCustom || magpieFlow || wasmFlow || !oauthCapable;
    const pasteToggle = document.getElementById("add-paste-toggle");
    if (pasteToggle) {
      // 短信/纯粘贴平台靠「方式切换」或常驻凭证框，不再额外放「填写凭证」按钮；
      // 只有 OAuth + 粘贴兜底平台需要这个切换
      pasteToggle.hidden = !OAUTH_PASTE_FALLBACK.includes(platform);
      pasteToggle.textContent = "或粘贴凭证添加";
    }
    const vendorRow = document.getElementById("add-vendor-row");
    if (vendorRow) vendorRow.hidden = !auth?.vendor;
    const box = document.getElementById("add-manual");
    if (!box) return;
    box.hidden = true;
    const smsBox = document.getElementById("add-sms");
    if (smsBox) {
      smsBox.hidden = !smsFlow;
      this.smsDeviceId = "";
      this.smsMsgId = "";
      const phone = document.getElementById("add-sms-phone");
      const code = document.getElementById("add-sms-code");
      if (phone) phone.value = "";
      if (code) code.value = "";
      // 提示按平台生成：这段文案原先写死「AutoClaw 国内版」，Loomy 选到同一区块
      // 时标签会张冠李戴。
      const smsTip = document.getElementById("add-sms-tip");
      if (smsTip && smsFlow) {
        smsTip.innerHTML = `${esc(platformLabel(platform))}上游没有 OAuth，默认用`
          + "<b>手机号 + 短信验证码</b>登录。";
      }
    }
    const switchEl = document.getElementById("add-method-switch");
    if (switchEl) switchEl.hidden = !both;
    if (both) {
      this.setMethod("sms");
    } else if (smsFlow) {
      // 短信平台（即使没开粘贴兜底）默认且只走验证码
      this.method = "sms";
    } else if (magpieFlow) {
      // 插件鉴权面板：方法列表异步加载，未加载完不显示保存按钮
      this.method = "magpie";
      this.loadMagpieMethods(platform);
    } else if (wasmFlow) {
      // WASM 插件：登录方式由插件声明；下方凭据框常驻作兜底
      this.method = "wasm";
      box.hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      this.loadWasmMethods(platform);
    } else if (manualOnly || isCustom) {
      this.method = "cred";
      box.hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
    } else {
      this.method = "";
    }
  },
  /** 读取 Magpie provider 声明的鉴权方式（API Key / OAuth）并渲染下拉。 */
  async loadMagpieMethods(platform) {
    if (!platform) return;
    this.magpie = { platform, methods: [], accountId: "" };
    const sel = document.getElementById("add-magpie-method");
    const prompts = document.getElementById("add-magpie-prompts");
    const tip = document.getElementById("add-magpie-tip");
    const keyWrap = document.getElementById("add-magpie-key-wrap");
    const linkRow = document.getElementById("add-magpie-link-row");
    const status = document.getElementById("add-magpie-status");
    if (!sel) return;
    sel.innerHTML = `<option value="">加载中…</option>`;
    if (prompts) prompts.innerHTML = "";
    if (keyWrap) keyWrap.hidden = true;
    if (linkRow) linkRow.hidden = true;
    const importBtn = document.getElementById("add-magpie-import-btn");
    if (importBtn) importBtn.hidden = true;
    if (status) status.hidden = true;
    if (tip) {
      tip.innerHTML = platformMeta(platform)?.auth?.hint
        || "该平台由第三方插件提供，鉴权方式由插件声明。";
    }
    try {
      const info = await api(`/api/magpie/platforms/${encodeURIComponent(platform)}`);
      // 用户可能已切到别的分组：丢弃过期响应
      if (!this.magpie || this.magpie.platform !== platform) return;
      const methods = Array.isArray(info.methods) ? info.methods : [];
      this.magpie.methods = methods;
      const importBtn = document.getElementById("add-magpie-import-btn");
      if (importBtn) {
        importBtn.hidden = !(info.provider?.auth?.configured);
      }
      if (!methods.length) {
        sel.innerHTML = `<option value="">该插件没有声明鉴权方式</option>`;
        this.magpieStatus("插件没有 auth.methods，无法添加账号", true);
        return;
      }
      sel.innerHTML = methods.map((m, i) => {
        const label = m.label || (m.type === "api" ? "API Key" : "OAuth 登录");
        return `<option value="${Number(m.index ?? i)}">${esc(label)}</option>`;
      }).join("");
      this.magpieMethodChanged();
    } catch (e) {
      if (!this.magpie || this.magpie.platform !== platform) return;
      sel.innerHTML = `<option value="">无法读取插件鉴权方式</option>`;
      this.magpieStatus(e.message, true);
    }
  },
  magpieStatus(text, failed = false) {
    const box = document.getElementById("add-magpie-status");
    const el = document.getElementById("add-magpie-status-text");
    if (!box || !el) return;
    box.hidden = !text;
    box.className = "oauth-status" + (failed ? " failed" : "");
    el.textContent = text || "";
  },

  /* ---------- WASM 插件平台：按插件 login_methods 渲染登录方式 ---------- */
  async loadWasmMethods(platform) {
    if (!platform) return;
    this.stopWasmPoll();
    this.wasm = { platform, methods: [], index: 0, flow: "" };
    this.resetWasmFlow();
    const box = document.getElementById("add-wasm-methods");
    const tip = document.getElementById("add-wasm-tip");
    if (!box) return;
    box.innerHTML = `<span class="muted">正在读取插件登录方式…</span>`;
    if (tip) {
      tip.innerHTML = platformMeta(platform)?.auth?.hint
        || "该平台由 Agent2Providers WASM 插件提供。";
    }
    try {
      const res = await api(`/api/wasm/platforms/${encodeURIComponent(platform)}`);
      // 用户可能已切到别的分组：丢弃过期响应
      if (!this.wasm || this.wasm.platform !== platform) return;
      this.wasm.methods = Array.isArray(res.provider?.loginMethods)
        ? res.provider.loginMethods : [];
      if (!this.wasm.methods.length) {
        box.innerHTML = `<span class="muted">插件没有声明登录方式，请直接填写凭据。</span>`;
        this.applyWasmMethod();
        return;
      }
      this.selectWasmMethod(0);
    } catch (e) {
      if (!this.wasm || this.wasm.platform !== platform) return;
      box.innerHTML = `<span class="muted">读取插件登录方式失败：${esc(e.message)}</span>`;
      const startBtn = document.getElementById("add-wasm-start");
      if (startBtn) startBtn.hidden = true;
    }
  },
  renderWasmMethodButtons() {
    const box = document.getElementById("add-wasm-methods");
    const methods = this.wasm?.methods || [];
    if (!box) return;
    // 登录方式只是「选哪一个入口」，用 tab 样式；不要再和下方真正的
    // 「开始网页登录」动作按钮共用 btn-primary，两个蓝按钮会互相误导。
    box.innerHTML = methods.map((m, i) => {
      const kindTag = m.kind === "browser" ? "网页登录" : m.kind === "token" ? "凭据"
        : m.kind === "desktop" ? "本机" : m.kind === "sms" ? "短信" : m.kind || "";
      const active = i === (this.wasm.index || 0);
      return `<button type="button" class="wasm-method-tab ${active ? "is-active" : ""}"
        aria-pressed="${active ? "true" : "false"}"
        onclick="AddModal.selectWasmMethod(${i})">${esc(m.button || m.label || kindTag)}</button>`;
    }).join("");
  },
  selectWasmMethod(index) {
    if (!this.wasm) return;
    this.stopWasmPoll();
    this.resetWasmFlow();
    this.wasm.index = Number(index) || 0;
    this.renderWasmMethodButtons();
    this.applyWasmMethod();
  },
  /** 当前方法决定「主入口」：网页登录给按钮，凭据类复用下方文本框。 */
  applyWasmMethod() {
    const m = (this.wasm?.methods || [])[this.wasm?.index || 0] || {};
    const startBtn = document.getElementById("add-wasm-start");
    const tipEl = document.getElementById("add-manual-tip");
    const input = document.getElementById("add-manual-input");
    const browser = m.kind === "browser";
    if (startBtn) {
      startBtn.hidden = !browser;
      // 动作按钮明确表达「开始」，避免和上方登录方式 tab 的文案完全相同。
      const action = m.button || (m.kind === "browser" ? "网页登录" : "登录");
      startBtn.textContent = /^(开始|打开|使用|去)/.test(action)
        ? action : `开始${action}`;
      startBtn.disabled = false;
    }
    if (browser) {
      if (tipEl) {
        tipEl.innerHTML = m.hint
          ? `${esc(m.hint)}<br>也可以直接粘贴插件原生凭据 JSON（网页登录不可用时兜底）。`
          : "或直接粘贴插件原生凭据 JSON（网页登录不可用时兜底）。";
      }
      if (input) {
        input.placeholder = platformMeta(this.wasm.platform)?.paste?.placeholder || "";
      }
    } else if (m.kind === "token") {
      if (tipEl) tipEl.innerHTML = m.hint || `粘贴${esc(m.label || "登录凭据")}。`;
      if (input) input.placeholder = m.placeholder || "";
    } else {
      if (tipEl) {
        tipEl.innerHTML = m.kind === "desktop"
          ? "该登录方式需要读取本机客户端凭据，本系统不支持；请改用凭据粘贴。"
          : "插件声明的该登录方式当前不可用；请改用凭据粘贴。";
      }
    }
  },
  setWasmStatus(text, failed = false) {
    const box = document.getElementById("add-wasm-status");
    const el = document.getElementById("add-wasm-status-text");
    if (!box || !el) return;
    box.hidden = !text;
    box.className = "oauth-status" + (failed ? " failed" : "");
    el.textContent = text || "";
  },
  resetWasmFlow() {
    if (this.wasm) this.wasm.flow = "";
    for (const id of ["add-wasm-flow", "add-wasm-link-row", "add-wasm-callback-row",
                      "add-wasm-status"]) {
      const el = document.getElementById(id);
      if (el) el.hidden = true;
    }
    const input = document.getElementById("add-wasm-callback");
    if (input) input.value = "";
  },
  async startWasmLogin() {
    if (!this.wasm) return;
    const m = (this.wasm.methods || [])[this.wasm.index] || {};
    if (m.kind === "desktop") {
      toast("该登录方式需要读取本机客户端凭据，本系统不支持；请改用凭据粘贴。", "err");
      return;
    }
    this.stopWasmPoll();
    this.resetWasmFlow();
    const flowBox = document.getElementById("add-wasm-flow");
    if (flowBox) flowBox.hidden = false;
    const btn = document.getElementById("add-wasm-start");
    if (btn) btn.disabled = true;
    try {
      const res = await api(
        `/api/wasm/platforms/${encodeURIComponent(this.wasm.platform)}/login/start`,
        { method: "POST", body: { methodIndex: this.wasm.index } });
      this.wasm.flow = res.flow || "";
      const linkRow = document.getElementById("add-wasm-link-row");
      const link = document.getElementById("add-wasm-link");
      if (res.url) {
        if (linkRow) linkRow.hidden = false;
        if (link) link.href = res.url;
        // 官方授权页：新窗口打开；弹窗被拦截时用户仍可点链接
        window.open(res.url, "_blank", "noopener");
      }
      const hint = document.getElementById("add-wasm-flow-hint");
      if (hint) hint.innerHTML = res.instructions || "请在打开的官方页面完成登录…";
      this.setWasmStatus("等待你在官方页面完成登录…");
      // 插件可以把授权页放在顶层 url（zcode）或 interaction.browser.url（托管
      // 流程，如 trae）；后端已把两处归一。是否需要手动粘贴回调由插件声明的
      // callbackInput 决定，与有没有轮询间隔无关。
      const wantsCallback = (res.callbackInput || res.loginUi?.callbackInput) === "url";
      const callbackRow = document.getElementById("add-wasm-callback-row");
      if (callbackRow) callbackRow.hidden = !wantsCallback;
      if (wantsCallback) {
        this.setWasmStatus("完成授权后会自动回到本页；若浏览器停在回调地址，"
          + "请复制地址栏里的完整链接粘贴提交。");
      }
      this.beginWasmPoll(res.pollIntervalMs > 0 ? res.pollIntervalMs : 2000);
    } catch (e) {
      this.setWasmStatus(e.message, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  beginWasmPoll(intervalMs) {
    this.stopWasmPoll();
    if (!this.wasm) return;
    // 轮询是「一次往返可能超过间隔」的异步调用：加在途保护，避免两个 poll
    // 同时打到后端（托管流程的换码是一次性的，重复请求只会报 code_spent）。
    this.wasm.busy = false;
    const tick = async () => {
      if (!this.wasm || !this.wasm.flow || this.wasm.busy) return;
      const platform = this.wasm.platform;
      const flow = this.wasm.flow;
      this.wasm.busy = true;
      try {
        const res = await api(
          `/api/wasm/platforms/${encodeURIComponent(platform)}/login/poll`,
          { method: "POST", body: { flow } });
        if (!this.wasm || this.wasm.flow !== flow) return;
        if (res.state === "pending") {
          if (res.hint) this.setWasmStatus(res.hint);
          return;
        }
        this.stopWasmPoll();
        if (res.state === "done") { await this.finishWasmLogin(res); return; }
        this.setWasmStatus(res.message || "登录失败或被取消，请重新发起", true);
      } catch (e) {
        this.stopWasmPoll();
        this.setWasmStatus(e.message, true);
      } finally {
        if (this.wasm && this.wasm.flow === flow) this.wasm.busy = false;
      }
    };
    this.wasm.timer = setInterval(tick, Math.max(1000, Number(intervalMs) || 2000));
    tick();
  },
  stopWasmPoll() {
    if (this.wasm?.timer) {
      clearInterval(this.wasm.timer);
      this.wasm.timer = null;
    }
  },
  async finishWasmLogin(res) {
    const secret = res.secret;
    if (secret == null || (typeof secret === "object" && !Object.keys(secret).length)) {
      this.setWasmStatus(res.message || "登录完成但插件没有返回可用凭证", true);
      return;
    }
    const platform = this.wasm?.platform;
    if (!platform) return;
    const pub = res.public || {};
    const uid = pub.uid || "";
    const { name } = this.groupName();
    if (!this.flow || this.flow.platform !== platform) {
      this.flow = { platform, name, group: this.groupForPlatform(platform) };
    }
    this.setWasmStatus("登录成功，正在保存账号…");
    const credentials = { wasmSecret: secret, wasmLabel: pub.name || pub.nickname || "" };
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML = "网页登录已完成，正在保存账号…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, uid, credentials);
  },
  async submitWasmCallback() {
    if (!this.wasm?.flow) { toast("请先开始网页登录", "err"); return; }
    const input = document.getElementById("add-wasm-callback");
    const url = (input?.value || "").trim();
    if (!url) { toast("请粘贴回调地址或 Cookie", "err"); return; }
    try {
      const res = await api(
        `/api/wasm/platforms/${encodeURIComponent(this.wasm.platform)}/login/callback`,
        { method: "POST", body: { flow: this.wasm.flow, url } });
      if (res.state === "done") { await this.finishWasmLogin(res); return; }
      this.setWasmStatus(res.message || res.hint || "回调已提交，等待插件确认…");
    } catch (e) {
      this.setWasmStatus(e.message, true);
    }
  },
  async cancelWasmLogin() {
    const flow = this.wasm?.flow;
    this.stopWasmPoll();
    this.resetWasmFlow();
    if (!flow) return;
    const platform = this.wasm.platform;
    try {
      await api(`/api/wasm/platforms/${encodeURIComponent(platform)}/login/cancel`,
        { method: "POST", body: { flow } });
    } catch (e) { /* 取消失败不打扰用户 */ }
  },
  magpieMethodChanged() {
    const sel = document.getElementById("add-magpie-method");
    const prompts = document.getElementById("add-magpie-prompts");
    const keyWrap = document.getElementById("add-magpie-key-wrap");
    const btn = document.getElementById("add-magpie-btn");
    if (!sel || !prompts || !this.magpie) return;
    const index = Number(sel.value);
    const method = this.magpie.methods.find((m) => Number(m.index) === index);
    if (!method) { prompts.innerHTML = ""; if (keyWrap) keyWrap.hidden = true; return; }
    const isApi = String(method.type || "").toLowerCase() === "api";
    prompts.innerHTML = (method.prompts || []).map((p, i) => {
      const key = esc(p.key || `p${i}`);
      const label = esc(p.message || p.label || p.key || "参数");
      const hint = p.placeholder ? ` placeholder="${esc(p.placeholder)}"` : "";
      if (String(p.type || "").toLowerCase() === "select") {
        const opts = (p.options || []).map((o) => {
          const val = esc(o.value ?? o.label ?? "");
          const text = esc(o.label ?? o.value ?? "");
          const suffix = o.hint ? `（${esc(o.hint)}）` : "";
          return `<option value="${val}">${text}${suffix}</option>`;
        }).join("");
        return `<label class="field-label">${label}</label>
          <select class="input" data-magpie-key="${key}">${opts}</select>`;
      }
      const secret = /key|token|secret|password|cookie/i.test(`${p.key || ""} ${p.message || ""}`);
      return `<label class="field-label">${label}</label>
        <input class="input" data-magpie-key="${key}" type="${secret ? "password" : "text"}"
          autocomplete="off"${hint}>`;
    }).join("");
    if (keyWrap) keyWrap.hidden = !isApi;
    if (btn) btn.textContent = isApi ? "鉴权并添加" : "打开授权页并添加";
  },
  /** 用插件声明的鉴权方式添加账号：API 直接入库，OAuth 轮询 flow。 */
  async startMagpieAuth() {
    const platform = this.platformOfGroup();
    const state = this.magpie;
    if (!state || state.platform !== platform) { toast("鉴权方式尚未加载", "err"); return; }
    const sel = document.getElementById("add-magpie-method");
    const index = Number(sel?.value);
    const method = state.methods.find((m) => Number(m.index) === index);
    if (!method) { toast("请选择鉴权方式", "err"); return; }
    const inputs = {};
    document.querySelectorAll("#add-magpie-prompts [data-magpie-key]")
      .forEach((el) => { inputs[el.dataset.magpieKey] = el.value.trim(); });
    const isApi = String(method.type || "").toLowerCase() === "api";
    if (isApi) {
      const key = document.getElementById("add-magpie-key").value.trim();
      if (!key) { toast("请填写 API Key", "err"); return; }
      inputs.key = key;
    }
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    const btn = document.getElementById("add-magpie-btn");
    btn.disabled = true;
    this.magpieStatus(isApi ? "正在校验并登记凭证…" : "正在获取授权地址…");
    try {
      const res = await api(`/api/magpie/platforms/${encodeURIComponent(platform)}/auth`, {
        method: "POST",
        body: { index, inputs, account_id: state.accountId || "" },
      });
      if (!res.oauth) {
        toast("鉴权通过，正在保存账号…", "ok");
        this.magpieStatus("鉴权通过，正在保存账号…");
        await this.saveAccount(platform, res.credentials?.magpieUid || "", res.credentials);
        return;
      }
      const linkRow = document.getElementById("add-magpie-link-row");
      const link = document.getElementById("add-magpie-link");
      if (res.url) {
        if (link) link.href = res.url;
        if (linkRow) linkRow.hidden = false;
        window.open(res.url, "_blank", "noopener");
      }
      this.magpieStatus(res.instructions || "请在打开的授权页完成登录，完成后会自动继续…");
      const deadline = Date.now() + 15 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        let data;
        try {
          data = await api(`/api/magpie/flows/${encodeURIComponent(res.flowId)}`);
        } catch (e) { continue; }
        if (data.status === "done") {
          toast("授权完成，正在保存账号…", "ok");
          this.magpieStatus("授权完成，正在保存账号…");
          await this.saveAccount(platform, data.uid || "", data.credentials);
          return;
        }
        if (data.status === "failed") {
          this.magpieStatus(`授权失败：${data.error || "未知错误"}`, true);
          return;
        }
      }
      this.magpieStatus("授权超时，请重试", true);
    } catch (e) {
      this.magpieStatus(`鉴权失败：${e.message}`, true);
    } finally {
      btn.disabled = false;
    }
  },
  /** 插件市场里已鉴权过：复用现有凭证直接建账号，不用再走一遍浏览器登录。 */
  async importMagpieAccount() {
    const platform = this.platformOfGroup();
    if (!platform) return;
    const importBtn = document.getElementById("add-magpie-import-btn");
    if (importBtn) importBtn.disabled = true;
    this.flow = this.flow || {};
    this.flow.platform = platform;
    const { name } = this.groupName();
    const group = this.groupForPlatform(platform);
    try {
      const res = await api(
        `/api/magpie/platforms/${encodeURIComponent(platform)}/import-current`,
        { method: "POST", body: { name, group_id: group } });
      toast(res.created ? `账号已创建：${res.uid}` : "已更新该账号的凭证", "ok");
      this.close();
      await Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.magpieStatus(`创建账号失败：${e.message}`, true);
    } finally {
      if (importBtn) importBtn.disabled = false;
    }
  },
  /** 切换登录方式：手机验证码（默认）/ 粘贴 Cookie·凭证（仅双通道平台可切）。 */
  setMethod(method) {
    const platform = this.platformOfGroup();
    if (!hasBothLoginFlows(platform)) return;
    const wantSms = method !== "cred";
    this.method = wantSms ? "sms" : "cred";
    const smsBox = document.getElementById("add-sms");
    const credBox = document.getElementById("add-manual");
    if (smsBox) smsBox.hidden = !wantSms;
    if (credBox) {
      credBox.hidden = wantSms;
      if (!wantSms) {
        document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
        document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
        document.getElementById("add-manual-input").focus();
      }
    }
    const sw = document.getElementById("add-method-switch");
    if (sw) {
      sw.querySelectorAll(".login-method").forEach((el) => {
        el.classList.toggle("is-active", el.dataset.method === (wantSms ? "sms" : "cred"));
      });
    }
  },
  togglePaste() {
    const box = document.getElementById("add-manual");
    if (!box) return;
    box.hidden = !box.hidden;
    const platform = this.platformOfGroup();
    if (!box.hidden) {
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      document.getElementById("add-oauth-btn").hidden = true;
    } else if (!MANUAL_PLATFORMS.includes(platform) && !isCustomPlatform(platform)) {
      document.getElementById("add-oauth-btn").hidden = false;
    }
  },
  async sendSmsCode() {
    const platform = this.platformOfGroup();
    const smsFlow = smsFlowOf(platform);
    if (!smsFlow?.send) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("add-sms-phone").value.trim();
    if (!/^1[3-9]\d{9}$/.test(phone)) { toast("请填写 11 位中国大陆手机号", "err"); return; }
    const btn = document.getElementById("add-sms-send");
    btn.disabled = true;
    try {
      const res = await api(smsFlow.send, {
        method: "POST", body: { phone },
      });
      this.smsDeviceId = res.device_id || "";
      this.smsMsgId = res.msgid || res.msg_id || "";
      toast("验证码已发送", "ok");
      document.getElementById("add-sms-code").focus();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async loginSms() {
    const platform = this.platformOfGroup();
    const smsFlow = smsFlowOf(platform);
    if (!smsFlow?.login) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("add-sms-phone").value.trim();
    const code = document.getElementById("add-sms-code").value.trim();
    if (!phone || !code) { toast("请填写手机号与验证码", "err"); return; }
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    const btn = document.getElementById("add-sms-login");
    btn.disabled = true;
    try {
      // 会话键由平台声明（autoclaw=device_id，loomy=msgid），没有就不带
      const body = { phone, code };
      const sessionVal = this.smsDeviceId || this.smsMsgId || "";
      if (sessionVal) body[smsFlow.session_body || "device_id"] = sessionVal;
      const res = await api(smsFlow.login, {
        method: "POST", body,
      });
      toast("登录成功，正在保存账号…", "ok");
      this.showStep2("登录成功，正在保存账号并执行首次签到…", false);
      document.getElementById("oauth-link").parentElement.hidden = true;
      document.getElementById("add-sms").hidden = true;
      await this.saveAccount(platform, res.uid || "", res.credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async startOAuth() {
    const platform = this.platformOfGroup();
    const { name } = this.groupName();
    this.flow = { platform, name, group: this.groupForPlatform(platform) };
    if (MANUAL_PLATFORMS.includes(platform)) {
      document.getElementById("add-manual").hidden = false;
      document.getElementById("add-manual-tip").innerHTML = manualTip(platform);
      document.getElementById("add-manual-input").placeholder = manualPlaceholder(platform);
      document.getElementById("add-manual-input").value = "";
      document.getElementById("add-manual-input").focus();
      return;
    }
    // 点击时先同步开窗，避免异步返回后被弹窗拦截。
    // 例外：需要交互滑块验证的平台（autoclaw-intl）——验证没通过前不该出现
    // 授权页窗口，开窗改到验证通过后（AuthFlow.start 内）。
    const needCaptcha = platformMeta(platform)?.auth?.captcha === "slider";
    const popup = needCaptcha ? null : openPlaceholderWindow();
    this.popup = popup;
    // AutoClaw 国际版要过风控验证码，初始化较慢：先把进度展示出来，
    // 避免用户以为按钮没反应
    const slow = !!platformMeta(platform)?.auth?.slowPrepare;
    if (slow) {
      this.showStep2("正在准备风控验证…", false);
      document.getElementById("oauth-link").parentElement.hidden = true;
    }
    const vendor = document.getElementById("add-autoclaw-vendor")?.value || "zai";
    try {
      await AuthFlow.start({
        platform,
        accountId: "",
        vendor,
        popup,
        onStarted: (info) => {
          this.flow.flow_id = info.flowId;
          // 滑块平台的开窗发生在 AuthFlow.start 内：同步回来，关弹窗时一并关掉
          this.popup = AuthFlow.ctx?.popup || this.popup;
          this.showStep2(info.hint, info.manual);
          document.getElementById("oauth-link").href = info.authUrl;
        },
        onGranted: (pf, uid, credentials) => this.saveAccount(pf, uid, credentials),
        onFailed: (msg) => this.failStatus(`添加失败：${msg}`),
        onCaptchaNeeded: () => {
          const el = document.getElementById("oauth-status-text");
          if (el) el.textContent = "请在弹出的滑块中完成验证…";
        },
        onCaptchaDone: () => {
          const el = document.getElementById("oauth-status-text");
          if (el) el.textContent = "验证通过，正在获取授权地址…";
        },
      });
    } catch (e) {
      // 滑块平台的开窗在 AuthFlow.start 内（ctx.popup）；这里关本地占位窗
      if (popup && !popup.closed) popup.close();
      if (!popup && this.popup && !this.popup.closed) this.popup.close();
      if (slow) this.failStatus(`发起登录失败：${e.message}`);
      else toast(e.message, "err");
    }
  },
  // 粘贴凭证添加（自定义提供商 / 小浣熊 / AutoClaw）：把文本解析成凭证对象后走同一保存链路
  async submitManual() {
    const platform = this.flow?.platform || this.platformOfGroup();
    // 用户可能没点「授权添加」就直接填凭证：这里补一份 flow（分组/备注名按当前选择）
    if (!this.flow || this.flow.platform !== platform) {
      const { name } = this.groupName();
      this.flow = { platform, name, group: this.groupForPlatform(platform) };
    }
    const text = document.getElementById("add-manual-input").value.trim();
    if (!text) { toast("请先粘贴凭证", "err"); return; }
    if (isWasmPlatform(platform)) {
      return this.submitWasmManual(platform, text);
    }
    let credentials;
    try {
      credentials = parseManualCreds(platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    }
    if (!credentials || !Object.keys(credentials).length) {
      toast("没有解析到有效凭证", "err");
      return;
    }
    // 平台声明了粘贴测活端点（paste.check）：先探一次上游再入库，
    // 把「凭证拼错 / 缺关键字段 / 已过期」挡在保存之前。
    const verified = await verifyPastedCreds(platform, text, credentials);
    if (!verified) return;
    credentials = verified;
    // 自定义提供商：入库前用 Key 实际请求一次 {base}/models，失败不出库
    if (isCustomPlatform(platform)) {
      const pid = platform.split(":")[1] || "";
      try {
        const check = await api(`/api/providers/${pid}/check-key`,
                                { method: "POST", body: { apiKey: credentials.apiKey } });
        if (!check.ok) { toast(`Key 校验失败：${check.error || "未知错误"}`, "err"); return; }
      } catch (e) { toast(`Key 校验失败：${e.message}`, "err"); return; }
    }
    // 切到 step2 显示保存/首次签到进度
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML =
      "凭证已提交，正在保存账号并执行首次签到…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    document.getElementById("oauth-manual").hidden = true;
    const smsBox = document.getElementById("add-sms");
    if (smsBox) smsBox.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, "", credentials);
  },
  /** WASM 插件平台专用：凭证是插件原生 secret，交插件校验后落成 wasmSecret。 */
  async submitWasmManual(platform, text) {
    const btn = document.getElementById("add-manual-btn");
    if (btn) btn.disabled = true;
    let credentials;
    try {
      credentials = await buildWasmCredentials(platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    } finally {
      if (btn) btn.disabled = false;
    }
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-hint").innerHTML =
      "凭证已提交，正在保存账号并触发首次同步…";
    document.getElementById("oauth-link").parentElement.hidden = true;
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    document.getElementById("oauth-status-text").textContent = "正在保存账号…";
    await this.saveAccount(platform, "", credentials);
  },
  showStep2(hint, showManual) {
    document.getElementById("add-step1").hidden = true;
    document.getElementById("add-step2").hidden = false;
    document.getElementById("oauth-link").parentElement.hidden = false;
    document.getElementById("oauth-hint").innerHTML = hint;
    const manual = document.getElementById("oauth-manual");
    if (manual) manual.hidden = !showManual;
    const platform = this.flow?.platform || "";
    const tip = document.getElementById("oauth-manual-tip");
    const input = document.getElementById("oauth-manual-input");
    if (tip && input && showManual) {
      const ui = CALLBACK_PASTE_UI[platform];
      if (ui) {
        tip.innerHTML = ui.tip;
        input.placeholder = ui.placeholder;
      }
    }
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status";
    const manualKind = !!callbackPasteMeta(platform);
    document.getElementById("oauth-status-text").textContent = manualKind
      ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
      : "等待你在授权页面完成登录…";
    if (manualKind && input) {
      setTimeout(() => input.focus(), 60);
    }
  },
  copyLink() {
    navigator.clipboard.writeText(document.getElementById("oauth-link").href)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
  // 服务器部署兜底：Trae / 小浣熊 / AutoClaw 国际版都会把浏览器跳到「本机」
// 回调地址，线上部署时服务器收不到。用户把地址栏完整链接粘贴过来，
// 走和回调一样的换 token / 保存流程。
  async submitManualCallback() {
    const url = document.getElementById("oauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    const platform = this.flow?.platform || "trae";
    const invalid = validateCallbackUrl(platform, url);
    if (invalid) { this.failStatus(`添加失败：${invalid}`); return; }
    // 先停轮询，避免手动提交与轮询同时命中 done 导致重复建号
    AuthFlow.stop();
    if (this.timer) { clearInterval(this.timer); this.timer = null; }
    const btn = document.getElementById("oauth-manual-btn");
    btn.disabled = true;
    try {
      const endpoint = platformMeta(platform)?.auth?.callbackPaste?.endpoint;
      if (!endpoint) { this.failStatus("该平台不支持回调粘贴"); return; }
      const res = await api(endpoint, {
        method: "POST",
        body: { flow_id: this.flow.flow_id, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在保存账号…", "ok");
        await this.saveAccount(platform, res.uid || res.screen_name || res.user_id || "",
                               res.credentials);
      } else if (res.status === "pending") {
        // CodeArts 的 secret 链接要走门户 ticket 通道，结果稍后才回：
        // 续上原流程的轮询，done 时会走 onGranted 保存账号。
        toast("已收到链接，等待门户返回结果…", "ok");
        document.getElementById("oauth-status-text").textContent =
          "已收到链接，等待门户返回结果…";
        AuthFlow.resume(this.flow?.flow_id);
      } else {
        this.failStatus(`添加失败：${res.error || "未知错误"}`);
      }
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async pasteCallbackFromClipboard() {
    const input = document.getElementById("oauth-manual-input");
    try {
      const text = await navigator.clipboard.readText();
      if (!text || !text.trim()) { toast("剪贴板是空的", "err"); input.focus(); return; }
      input.value = text.trim();
      await this.submitManualCallback();
    } catch (e) {
      toast("浏览器不允许读取剪贴板，请手动粘贴链接", "err");
      input.focus();
    }
  },
  failStatus(msg) {
    const status = document.getElementById("oauth-status");
    status.className = "oauth-status failed";
    document.getElementById("oauth-status-text").textContent = msg;
  },
  async saveAccount(platform, uid, credentials) {
    // 用发起授权时校正过的分组（flow.group），避免用户中途改下拉导致跨平台
    const group = this.flow?.group || `root:${platform}`;
    // 只填了平台前缀（或留空）→ 用「短前缀 + UID」自动补全；无 UID（手填凭证）用展示名
    const shortPrefix = `${platformNamePrefix(platform)}-`;
    const longPrefix = `${PLATFORM_LABEL[platform] || platform}-`;
    const typed = (this.flow?.name || "").trim();
    const isPlaceholder = !typed || typed === shortPrefix || typed === longPrefix;
    const name = isPlaceholder
      ? (uid ? shortPrefix + uid : platformLabel(platform))
      : typed;
    try {
      const res = await api("/api/accounts", {
        method: "POST",
        body: { platform, name, uid, group_id: group, credentials },
      });
      if (isCustomPlatform(platform)) {
        // 自定义提供商无签到概念：后端仅后台刷新额度，直接收尾
        toast("账号添加成功", "ok");
        document.getElementById("oauth-status-text").textContent = "账号已保存";
        setTimeout(() => { this.close(); Tree.load(); }, 600);
        return;
      }
      if (platformMeta(platform)?.hasCheckin === false) {
        // 三方插件/网关没有统一签到协议：别让用户空等「首次签到」
        toast("账号添加成功", "ok");
        document.getElementById("oauth-status-text").textContent = "账号已保存";
        setTimeout(() => { this.close(); Tree.load(); }, 600);
        return;
      }
      toast("账号添加成功，正在执行首次签到…", "ok");
      // 后端已自动触发首次签到；弹窗保持在「签到中」状态直到出结果
      this.pollFirstCheckin(res.id, platform, uid);
    } catch (e) {
      if (e.message.includes("已存在")) {
        // 「重新添加」撞上已有账号：不直接失败——用这次登录的凭证恢复它，
        // 保留添加时的名称/分组/备注/启用状态（Loomy 登录失效后最常见的路径）。
        await this.recoverExisting(platform, uid, credentials, e.message);
        return;
      }
      this.failStatus(`保存失败：${e.message}`);
    }
  },
  /** 添加时提示「已存在相同账号」：改为恢复该账号（不新建、不改名、不移组）。 */
  async recoverExisting(platform, uid, credentials, fallbackMsg) {
    let existed = findTreeAccount(platform, uid);
    if (!existed) {
      try {
        const data = await api("/api/tree");
        existed = findTreeAccount(platform, uid, data);
      } catch (e) { /* 拉树失败就用后端原文提示 */ }
    }
    if (!existed) { toast(fallbackMsg, "err"); this.close(); return; }
    const who = smsFlowOf(platform) ? "该手机号" : "这次登录的账号";
    const ok = confirm(
      `${who}对应已有账号「${existed.name}」，它可能已经登录失效。\n\n`
      + "是否用这次登录的结果直接恢复它？\n"
      + "恢复后名称、分组、备注与启用状态都保持添加时的样子，不会新建账号。");
    if (!ok) { this.close(); return; }
    this.close();
    await ReauthModal.open(existed.id);
    await ReauthModal.apply(platform, uid, credentials);
  },
  async pollFirstCheckin(accountId, platform, uid) {
    const word = "首次签到";
    const statusEl = document.getElementById("oauth-status");
    const statusText = document.getElementById("oauth-status-text");
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 4000));
      try {
        const res = await api(`/api/accounts/${accountId}/status`);
        if (res.checking) {
          if (statusText) statusText.textContent = `${word}执行中…（限流会自动重试）`;
          continue;
        }
        if (statusText && res.last_status) {
          statusEl.className = "oauth-status " + (res.ok ? "done" : "failed");
          statusText.textContent = `${word}：${res.last_status}`;
        }
        toast(res.ok ? "账号添加成功，" + word + "完成"
                     : "账号已添加，" + word + "未成功（可稍后手动执行）",
              res.ok ? "ok" : "");
        this.close();
        Tree.load();
        return;
      } catch (e) { break; }
    }
    this.close();
    Tree.load();
  },
};

/* ---------- 重新授权弹窗（编辑账号时凭证失效） ---------- */
const ReauthModal = {
  account: null,
  smsSession: "",
  magpie: null,    // 当前 Magpie 账号的 provider/槽位/鉴权方法
  method: "sms",   // 登录方式：sms=手机验证码（默认）/ cred=粘贴 Cookie·session
  async open(accountId) {
    const a = await this.findAccount(accountId);
    if (!a) { toast("账号不存在", "err"); return; }
    this.account = a;

    // 标题与说明跟随平台
    document.getElementById("reauth-title").textContent = "重新授权";
    document.getElementById("reauth-account").innerHTML =
      `${platformIcon(a.platform)}
       <span class="reauth-account-name">${esc(a.name)}</span>
       ${a.uid ? `<span class="muted">${esc(a.uid)}</span>` : ""}`;
    const tip = document.getElementById("reauth-tip");
    const manualPlatform = MANUAL_PLATFORMS.includes(a.platform) || isCustomPlatform(a.platform);
    const meta = platformMeta(a.platform);
    // 第三方插件平台：鉴权方式由插件声明，复用市场运行时
    const magpieFlow = !!(meta?.auth && meta.auth.type === "magpie");
    const magpieBox = document.getElementById("reauth-magpie");
    if (magpieBox) magpieBox.hidden = !magpieFlow;
    const smsFlow = smsFlowOf(a.platform);
    // 验证码平台按钮/入口都叫「重新登录」，弹窗标题跟随，避免「授权」听起来像 OAuth
    if (smsFlow) document.getElementById("reauth-title").textContent = "重新登录";
    const genericReauth = `将打开 ${esc(platformLabel(a.platform))} 授权页重新登录，完成后自动用新凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。`;
    tip.innerHTML = smsFlow
      ? `用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号（与「添加账号」同一条通道）；`
        + "登录后<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。"
      : (manualPlatform
        ? (isCustomPlatform(a.platform)
          ? "请粘贴新的 API Key 覆盖该账号（保存时会先校验连通性），<b>不会新建账号</b>，原分组、备注名与启用状态均保留。"
          : "该平台没有 OAuth：请粘贴新的凭证覆盖该账号，<b>不会新建账号</b>，原分组、备注名与启用状态均保留。")
        : (meta?.auth?.reauthHint || genericReauth));
    tip.hidden = false;
    document.getElementById("reauth-link-row").hidden = true;
    document.getElementById("reauth-manual").hidden = true;
    // 验证码登录区块：与添加账号同一条通道（Loomy / AutoClaw 国内版）
    const smsBox = document.getElementById("reauth-sms");
    if (smsBox) {
      smsBox.hidden = !smsFlow;
      this.smsSession = "";
      const phoneEl = document.getElementById("reauth-sms-phone");
      const codeEl = document.getElementById("reauth-sms-code");
      // 账号名里带手机号（Loomy 默认命名 `Loomy-手机号`）时预填，省得手抄错
      if (phoneEl) phoneEl.value = phoneFromAccountName(a.name);
      if (codeEl) codeEl.value = "";
      // 账号名里没有完整手机号时，至少把上次登录的尾号告诉用户
      const hintEl = document.getElementById("reauth-sms-hint");
      if (hintEl) {
        const tail = String(a.phone_tail || "").trim();
        hintEl.textContent = tail
          ? `该账号上次登录手机号：${tail}；换号登录会把凭证覆盖成新的手机号。`
          : "用添加该账号时的手机号接收验证码；换号登录会覆盖成新的手机号。";
      }
    }
    // 登录方式：短信平台默认验证码，可切到「粘贴 Cookie / session」；
    // 纯粘贴平台只给凭证框。两者都保留，不再让人以为只能填 cookie。
    const both = hasBothLoginFlows(a.platform);
    const pasteOnly = manualPlatform && !smsFlow;
    const credBox = document.getElementById("reauth-cred");
    if (credBox) {
      credBox.hidden = !pasteOnly;
      document.getElementById("reauth-btn").hidden = manualPlatform || magpieFlow;
      const credInput = document.getElementById("reauth-cred-input");
      if (manualPlatform) {
        credInput.value = "";
        credInput.placeholder = manualPlaceholder(a.platform);
        document.getElementById("reauth-cred-tip").innerHTML = manualTip(a.platform);
      }
    }
    const switchEl = document.getElementById("reauth-method-switch");
    if (switchEl) switchEl.hidden = !both || magpieFlow;
    this.method = both ? "sms" : "";
    if (both) this.setMethod("sms");
    if (magpieFlow) {
      this.method = "magpie";
      this.loadMagpieContext(a.id, a.platform);
    }
    const vendorSel = document.getElementById("reauth-autoclaw-vendor");
    if (vendorSel) vendorSel.hidden = !platformMeta(a.platform)?.auth?.vendor;
    const status = document.getElementById("reauth-status");
    status.hidden = true;
    status.className = "oauth-status";

    document.getElementById("modal-reauth").hidden = false;
  },
  close() {
    AuthFlow.stop();
    if (this.popup && !this.popup.closed) this.popup.close();
    this.popup = null;
    this.smsSession = "";
    document.getElementById("modal-reauth").hidden = true;
    this.account = null;
    this.magpie = null;
  },
  /** 切换登录方式：手机验证码（默认）/ 粘贴 Cookie·session（仅双通道平台可切）。 */
  setMethod(method) {
    const a = this.account;
    if (!a) return;
    if (!hasBothLoginFlows(a.platform)) return;
    const wantSms = method !== "cred";
    this.method = wantSms ? "sms" : "cred";
    const smsBox = document.getElementById("reauth-sms");
    const credBox = document.getElementById("reauth-cred");
    if (smsBox) smsBox.hidden = !wantSms;
    if (credBox) {
      credBox.hidden = wantSms;
      if (!wantSms) {
        document.getElementById("reauth-cred-tip").innerHTML = manualTip(a.platform);
        const input = document.getElementById("reauth-cred-input");
        input.placeholder = manualPlaceholder(a.platform);
        input.focus();
      }
    }
    const sw = document.getElementById("reauth-method-switch");
    if (sw) {
      sw.querySelectorAll(".login-method").forEach((el) => {
        el.classList.toggle("is-active", el.dataset.method === (wantSms ? "sms" : "cred"));
      });
    }
    const tip = document.getElementById("reauth-tip");
    if (tip) {
      tip.innerHTML = wantSms
        ? "用<b>手机号 + 短信验证码</b>重新登录即可恢复该账号；登录后"
          + "<b>沿用原来的名称、分组与启用状态</b>，不会新建账号。"
          + "也可切到「Cookie / 凭证」粘贴新的 session。"
        : "请粘贴新的 <b>Cookie / session 凭证</b>覆盖该账号（保存时先校验可用性），"
          + "<b>不会新建账号</b>，原名称、分组与启用状态均保留。";
    }
  },
  /** 读取该 Magpie 账号的 provider/账号槽位与鉴权方式。 */
  async loadMagpieContext(accountId, platform) {
    this.magpie = { platform, accountId: "", methods: [] };
    const sel = document.getElementById("reauth-magpie-method");
    const prompts = document.getElementById("reauth-magpie-prompts");
    const keyWrap = document.getElementById("reauth-magpie-key-wrap");
    const linkRow = document.getElementById("reauth-magpie-link-row");
    const status = document.getElementById("reauth-status");
    if (!sel) return;
    sel.innerHTML = `<option value="">加载中…</option>`;
    if (prompts) prompts.innerHTML = "";
    if (keyWrap) keyWrap.hidden = true;
    if (linkRow) linkRow.hidden = true;
    if (status) status.hidden = true;
    try {
      const ctx = await api(`/api/magpie/accounts/${encodeURIComponent(accountId)}/context`);
      if (!this.magpie || this.magpie.platform !== platform) return;
      this.magpie.accountId = String(ctx.accountId || "");
      const methods = Array.isArray(ctx.methods) ? ctx.methods : [];
      this.magpie.methods = methods;
      if (!methods.length) {
        sel.innerHTML = `<option value="">该插件没有声明鉴权方式</option>`;
        return;
      }
      sel.innerHTML = methods.map((m, i) => {
        const label = m.label || (m.type === "api" ? "API Key" : "OAuth 登录");
        return `<option value="${Number(m.index ?? i)}">${esc(label)}</option>`;
      }).join("");
      this.magpieMethodChanged();
    } catch (e) {
      if (!this.magpie || this.magpie.platform !== platform) return;
      sel.innerHTML = `<option value="">无法读取插件鉴权方式</option>`;
      this.fail(`读取插件鉴权方式失败：${e.message}`);
    }
  },
  magpieMethodChanged() {
    const sel = document.getElementById("reauth-magpie-method");
    const prompts = document.getElementById("reauth-magpie-prompts");
    const keyWrap = document.getElementById("reauth-magpie-key-wrap");
    const btn = document.getElementById("reauth-magpie-btn");
    if (!sel || !prompts || !this.magpie) return;
    const index = Number(sel.value);
    const method = this.magpie.methods.find((m) => Number(m.index) === index);
    if (!method) { prompts.innerHTML = ""; if (keyWrap) keyWrap.hidden = true; return; }
    const isApi = String(method.type || "").toLowerCase() === "api";
    prompts.innerHTML = (method.prompts || []).map((p, i) => {
      const key = esc(p.key || `p${i}`);
      const label = esc(p.message || p.label || p.key || "参数");
      const hint = p.placeholder ? ` placeholder="${esc(p.placeholder)}"` : "";
      if (String(p.type || "").toLowerCase() === "select") {
        const opts = (p.options || []).map((o) => {
          const val = esc(o.value ?? o.label ?? "");
          const text = esc(o.label ?? o.value ?? "");
          const suffix = o.hint ? `（${esc(o.hint)}）` : "";
          return `<option value="${val}">${text}${suffix}</option>`;
        }).join("");
        return `<label class="field-label">${label}</label>
          <select class="input" data-magpie-key="${key}">${opts}</select>`;
      }
      const secret = /key|token|secret|password|cookie/i.test(`${p.key || ""} ${p.message || ""}`);
      return `<label class="field-label">${label}</label>
        <input class="input" data-magpie-key="${key}" type="${secret ? "password" : "text"}"
          autocomplete="off"${hint}>`;
    }).join("");
    if (keyWrap) keyWrap.hidden = !isApi;
    if (btn) btn.textContent = isApi ? "鉴权并恢复该账号" : "打开授权页并恢复";
  },
  /** 用插件声明的方式重新鉴权：覆盖当前账号，不新建。 */
  async startMagpie() {
    const a = this.account;
    const state = this.magpie;
    if (!a || !state || state.platform !== a.platform) {
      toast("鉴权方式尚未加载", "err"); return;
    }
    const sel = document.getElementById("reauth-magpie-method");
    const index = Number(sel?.value);
    const method = state.methods.find((m) => Number(m.index) === index);
    if (!method) { toast("请选择鉴权方式", "err"); return; }
    const inputs = {};
    document.querySelectorAll("#reauth-magpie-prompts [data-magpie-key]")
      .forEach((el) => { inputs[el.dataset.magpieKey] = el.value.trim(); });
    const isApi = String(method.type || "").toLowerCase() === "api";
    if (isApi) {
      const key = document.getElementById("reauth-magpie-key").value.trim();
      if (!key) { toast("请填写 API Key", "err"); return; }
      inputs.key = key;
    }
    const btn = document.getElementById("reauth-magpie-btn");
    btn.disabled = true;
    const statusEl = document.getElementById("reauth-status");
    const statusText = document.getElementById("reauth-status-text");
    statusEl.hidden = false;
    statusEl.className = "oauth-status";
    statusText.textContent = isApi ? "正在校验并登记凭证…" : "正在获取授权地址…";
    try {
      const res = await api(`/api/magpie/platforms/${encodeURIComponent(a.platform)}/auth`, {
        method: "POST",
        body: { index, inputs, account_id: state.accountId || "" },
      });
      if (!res.oauth) {
        toast("鉴权通过，正在覆盖该账号…", "ok");
        await this.apply(a.platform, res.credentials?.magpieUid || "", res.credentials);
        return;
      }
      const linkRow = document.getElementById("reauth-magpie-link-row");
      const link = document.getElementById("reauth-magpie-link");
      if (res.url) {
        if (link) link.href = res.url;
        if (linkRow) linkRow.hidden = false;
        window.open(res.url, "_blank", "noopener");
      }
      statusText.textContent = res.instructions || "请在打开的授权页完成登录，完成后会自动继续…";
      const deadline = Date.now() + 15 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        let data;
        try {
          data = await api(`/api/magpie/flows/${encodeURIComponent(res.flowId)}`);
        } catch (e) { continue; }
        if (data.status === "done") {
          toast("授权完成，正在覆盖该账号…", "ok");
          await this.apply(a.platform, data.uid || "", data.credentials);
          return;
        }
        if (data.status === "failed") {
          this.fail(`重新授权失败：${data.error || "未知错误"}`);
          return;
        }
      }
      this.fail("授权超时，请重试");
    } catch (e) {
      this.fail(`重新授权失败：${e.message}`);
    } finally {
      btn.disabled = false;
    }
  },
  async findAccount(accountId) {
    try {
      const data = await api("/api/tree");
      let found = null;
      const walk = (n) => { if (n.id === accountId) found = n; (n.children || []).forEach(walk); };
      (data.platforms || []).forEach(walk);
      return found;
    } catch (e) { return null; }
  },
  async start() {
    const a = this.account;
    if (!a) return;
    if (smsFlowOf(a.platform)) {
      // 验证码平台没有 OAuth：主按钮已隐藏，这里再兜一层（防旧页面/重复点击）
      document.getElementById("reauth-sms-phone")?.focus();
      toast("该平台用手机号 + 短信验证码登录，请在下方填写", "warn");
      return;
    }
    if (MANUAL_PLATFORMS.includes(a.platform)) {
      // 验证码平台优先聚焦手机号（「添加账号」也是这么引导的）
      const sms = smsFlowOf(a.platform);
      (sms ? document.getElementById("reauth-sms-phone")
        : document.getElementById("reauth-cred-input"))?.focus();
      return;
    }
    const slow = !!platformMeta(a.platform)?.auth?.slowPrepare;
    // 滑块平台（autoclaw-intl）验证没通过前不开任何窗口：开窗由 AuthFlow.start
    // 在拿到授权地址后做（ctx.popup 预置 null）
    const needCaptcha = platformMeta(a.platform)?.auth?.captcha === "slider";
    const popup = needCaptcha ? null : openPlaceholderWindow();
    this.popup = popup;
    if (slow) {
      const status = document.getElementById("reauth-status");
      status.hidden = false;
      status.className = "oauth-status";
      document.getElementById("reauth-status-text").textContent =
        "正在准备风控验证…";
      document.getElementById("reauth-link-row").hidden = true;
    }
    const btn = document.getElementById("reauth-btn");
    btn.disabled = true;
    try {
      await AuthFlow.start({
        platform: a.platform,
        accountId: a.id,
        vendor: document.getElementById("reauth-autoclaw-vendor")?.value || "zai",
        popup,
        onStarted: (info) => {
          this.flowId = info.flowId;
          // 滑块平台的开窗发生在 AuthFlow.start 内：同步回来，关弹窗时一并关掉
          this.popup = AuthFlow.ctx?.popup || this.popup;
          const row = document.getElementById("reauth-link-row");
          row.hidden = false;
          document.getElementById("reauth-link").href = info.authUrl;
          const manual = document.getElementById("reauth-manual");
          manual.hidden = !info.manual;
          if (info.manual) {
            const tip = document.getElementById("reauth-manual").querySelector(".oauth-manual-tip");
            const input = document.getElementById("reauth-manual-input");
            const ui = CALLBACK_PASTE_UI[a.platform];
            if (ui) {
              if (tip) tip.innerHTML = ui.tip;
              if (input) input.placeholder = ui.placeholder;
            }
          }
          const status = document.getElementById("reauth-status");
          status.hidden = false;
          status.className = "oauth-status";
          const manualKind = !!callbackPasteMeta(a.platform);
          document.getElementById("reauth-status-text").textContent =
            manualKind
              ? "等待你粘贴回调链接（授权完成后复制浏览器地址栏里的完整链接）…"
              : "等待你在授权页面完成登录…";
          if (manualKind) {
            setTimeout(() => document.getElementById("reauth-manual-input")?.focus(), 60);
          }
        },
        onGranted: (pf, uid, credentials) => this.apply(pf, uid, credentials),
        onFailed: (msg) => this.fail(`重新授权失败：${msg}`),
        onCaptchaNeeded: () => {
          const el = document.getElementById("reauth-status-text");
          if (el) el.textContent = "请在弹出的滑块中完成验证…";
        },
        onCaptchaDone: () => {
          const el = document.getElementById("reauth-status-text");
          if (el) el.textContent = "验证通过，正在获取授权地址…";
        },
      });
    } catch (e) {
      if (popup && !popup.closed) popup.close();
      if (!popup && this.popup && !this.popup.closed) this.popup.close();
      btn.disabled = false;
      this.fail(e.message);
    }
  },
  async sendSmsCode() {
    const a = this.account;
    const smsFlow = a && smsFlowOf(a.platform);
    if (!smsFlow?.send) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("reauth-sms-phone").value.trim();
    if (!/^1[3-9]\d{9}$/.test(phone)) { toast("请填写 11 位中国大陆手机号", "err"); return; }
    const btn = document.getElementById("reauth-sms-send");
    btn.disabled = true;
    try {
      const res = await api(smsFlow.send, { method: "POST", body: { phone } });
      this.smsSession = res.device_id || res.msgid || res.msg_id || "";
      toast("验证码已发送", "ok");
      document.getElementById("reauth-sms-code").focus();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  /** 手机号 + 验证码登录，然后用新凭证覆盖已有账号（不新建）。 */
  async loginSms() {
    const a = this.account;
    const smsFlow = a && smsFlowOf(a.platform);
    if (!smsFlow?.login) { toast("该平台不支持验证码登录", "err"); return; }
    const phone = document.getElementById("reauth-sms-phone").value.trim();
    const code = document.getElementById("reauth-sms-code").value.trim();
    if (!phone || !code) { toast("请填写手机号与验证码", "err"); return; }
    const oldUid = String(a.uid || "").trim();
    const btn = document.getElementById("reauth-sms-login");
    btn.disabled = true;
    try {
      // 会话键由平台声明（autoclaw=device_id，loomy=msgid），没有就不带
      const body = { phone, code };
      if (this.smsSession) body[smsFlow.session_body || "device_id"] = this.smsSession;
      const res = await api(smsFlow.login, { method: "POST", body });
      const newUid = String(res.uid || "").trim();
      // 登录到的是另一个号：覆盖会把原账号的凭证换掉，先让用户确认
      if (newUid && oldUid && newUid !== oldUid) {
        const ok = confirm(
          `这次登录的手机号对应另一个账号（uid ${newUid}），与当前账号（uid ${oldUid}）不一致。\n`
          + "覆盖后该账号原有凭证会被替换；如果这是两个不同的号，请到「添加账号」新建。\n\n确定继续覆盖？");
        if (!ok) return;
      }
      toast("登录成功，正在更新授权…", "ok");
      await this.apply(a.platform, newUid, res.credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  async submitCred() {
    const a = this.account;
    if (!a) return;
    const text = document.getElementById("reauth-cred-input").value.trim();
    if (!text) { toast("请先粘贴凭证", "err"); return; }
    if (isWasmPlatform(a.platform)) {
      return this.submitWasmCred(a.platform, text);
    }
    let credentials;
    try {
      credentials = parseManualCreds(a.platform, text);
    } catch (e) {
      toast(e.message, "err");
      return;
    }
    const btn = document.getElementById("reauth-cred-btn");
    if (btn) btn.disabled = true;
    try {
      // 与「添加账号」同一条校验：声明了 paste.check 的平台先测活再覆盖凭证
      const verified = await verifyPastedCreds(a.platform, text, credentials);
      if (!verified) return;
      await this.apply(a.platform, "", verified);
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  /** WASM 插件平台：用新的插件原生 secret 覆盖该账号（不新建）。 */
  async submitWasmCred(platform, text) {
    const btn = document.getElementById("reauth-cred-btn");
    if (btn) btn.disabled = true;
    try {
      const credentials = await buildWasmCredentials(platform, text);
      await this.apply(platform, "", credentials);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  async pasteCallbackFromClipboard() {
    const input = document.getElementById("reauth-manual-input");
    try {
      const text = await navigator.clipboard.readText();
      if (!text || !text.trim()) { toast("剪贴板是空的", "err"); input.focus(); return; }
      input.value = text.trim();
      await this.submitManualCallback();
    } catch (e) {
      toast("浏览器不允许读取剪贴板，请手动粘贴链接", "err");
      input.focus();
    }
  },
  async submitManualCallback() {
    const url = document.getElementById("reauth-manual-input").value.trim();
    if (!url) { toast("请先粘贴回调链接", "err"); return; }
    const platform = this.account?.platform || "trae";
    const invalid = validateCallbackUrl(platform, url);
    if (invalid) { this.fail(`重新授权失败：${invalid}`); return; }
    AuthFlow.stop();
    const btn = document.getElementById("reauth-manual-btn");
    btn.disabled = true;
    try {
      // 端点一律取平台 manifest（auth.callbackPaste.endpoint）：
      // 之前这里按平台硬编码、非 raccoon/autoclaw-intl 一律落到 Trae 的解析器，
      // CodeArts 的回调就被当成 Trae 的（报「没有 token 参数」）。
      const endpoint = callbackPasteMeta(platform)?.endpoint;
      if (!endpoint) { this.fail("该平台不支持回调粘贴"); return; }
      const res = await api(endpoint, {
        method: "POST", body: { flow_id: this.flowId, url },
      });
      if (res.status === "done") {
        toast("回调已接收，正在更新授权…", "ok");
        await this.apply(platform, res.uid || res.screen_name || res.user_id || "",
                         res.credentials);
      } else if (res.status === "pending") {
        toast("已收到链接，等待门户返回结果…", "ok");
        document.getElementById("reauth-status-text").textContent =
          "已收到链接，等待门户返回结果…";
        AuthFlow.resume(this.flowId);
      } else {
        this.fail(`重新授权失败：${res.error || "未知错误"}`);
      }
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  },
  copyLink() {
    navigator.clipboard.writeText(document.getElementById("reauth-link").href)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
  // 授权拿到凭证：覆盖已有账号，随后实际校验一次是否真的可用
  async apply(platform, uid, credentials) {
    const a = this.account;
    if (!a) { toast("账号不存在，无法恢复", "err"); return; }
    const statusEl = document.getElementById("reauth-status");
    const statusText = document.getElementById("reauth-status-text");
    statusEl.hidden = false;
    statusEl.className = "oauth-status";
    statusText.innerHTML = `<span class="spinner spinner-sm"></span> 正在更新授权信息…`;
    try {
      await api(`/api/accounts/${a.id}/reauth`, {
        method: "POST", body: { uid, credentials },
      });
    } catch (e) {
      this.fail(`保存授权失败：${e.message}`);
      return;
    }

    statusText.innerHTML = `<span class="spinner spinner-sm"></span> 正在校验新授权是否可用…`;
    try {
      const chk = await api(`/api/accounts/${a.id}/reauth-check`, { method: "POST" });
      if (chk.expired) {
        this.fail(chk.error || "新授权校验未通过，仍提示登录失效，请重新授权");
        return;
      }
    } catch (e) {
      // 校验请求本身失败（网络/限流）不否定授权已保存，提示后正常关闭
      toast("授权已更新，但可用性校验未完成，可稍后手动刷新额度", "err");
    }

    statusEl.className = "oauth-status done";
    statusText.textContent = "已恢复该账号：名称、分组、备注与启用状态均保持原样";
    document.getElementById("reauth-btn").disabled = false;
    toast("重新授权成功", "ok");
    this.close();
    Tree.load();
    Quota.load();
    // 新授权的账号可能带来新的可用模型（尤其 Trae 动态拉取），强制刷新模型列表
    if (window.ProxyLogs) ProxyLogs.reloadModels();
  },
  fail(msg) {
    const statusEl = document.getElementById("reauth-status");
    statusEl.hidden = false;
    statusEl.className = "oauth-status failed";
    document.getElementById("reauth-status-text").textContent = msg;
    document.getElementById("reauth-btn").disabled = false;
  },
};


/* ---------- ZCode 活动套餐领取（浏览器过码）----------
   ZCode 的福利以活动套餐形式投放在上游 billing/preview；领取必须携带阿里云
   无痕验证参数，而该参数只能在真实浏览器里跑阿里云官方 SDK 产出。故本弹窗：
     1. 拉取可领套餐（免验证码）；
     2. 加载阿里云 SDK 并自动尝试无痕验证（过不了则显示按钮让用户点击）；
     3. 拿到 verify_param 后提交领取，并顺带把它存进服务端缓存，供 Plan 通道
        反代请求复用（见后端 /api/zcode/captcha）。 */
const ZCODE_CAPTCHA_SDK = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
const ZcodeClaim = {
  accountId: null, plans: [], cfg: null, region: "",
  open(accountId) {
    this.accountId = accountId;
    this.plans = [];
    document.getElementById("modal-zcode-claim").hidden = false;
    document.getElementById("zcode-claim-plans").innerHTML = "";
    document.getElementById("zcode-claim-status").hidden = true;
    document.getElementById("zcode-captcha-btn").hidden = true;
    document.getElementById("zcode-captcha-holder").innerHTML = "";
    this.hint("正在拉取可领套餐…");
    this.load();
  },
  close() {
    document.getElementById("modal-zcode-claim").hidden = true;
  },
  hint(text, cls) {
    const el = document.getElementById("zcode-claim-hint");
    el.textContent = text;
    el.className = "oauth-hint" + (cls ? ` ${cls}` : "");
  },
  status(text) {
    const box = document.getElementById("zcode-claim-status");
    if (!text) { box.hidden = true; return; }
    box.hidden = false;
    box.className = "oauth-status";
    document.getElementById("zcode-claim-status-text").textContent = text;
  },
  async load() {
    try {
      const res = await api(`/api/zcode/claim/preview?account_id=${encodeURIComponent(this.accountId)}`);
      this.plans = res.plans || [];
      this.cfg = res.captcha || {};
      this.autoCaptcha = !!res.auto_captcha;
      // claim 门禁三态（上游 0.1.61）：false = 上游无校验，前端跳过过码直领；
      // true/null 维持过码流程（true 时上游只会回「仅官方 App 可领」）
      this.noGuard = res.claim_guard === false;
      this.region = this.cfg.region || "";
      this.renderPlans();
    } catch (e) {
      this.hint(`拉取可领套餐失败：${e.message}`, "failed");
    }
  },
  renderPlans() {
    const box = document.getElementById("zcode-claim-plans");
    if (!this.plans.length) {
      this.hint("当前没有可领取的活动套餐。ZCode 活动不定时投放，点「全部签到」也会自动发现并领取。");
      box.innerHTML = "";
      return;
    }
    this.hint(this.autoCaptcha
      ? `发现 ${this.plans.length} 个可领套餐。服务端已启用自动过码，可直接点「立即领取」；也可逐条手动领取。`
      : `发现 ${this.plans.length} 个可领套餐，点击领取（需完成一次人机验证）：`);
    const bulk = this.autoCaptcha
      ? `<div class="zcode-claim-bulk"><button class="btn btn-primary btn-sm" id="zcode-claim-all">${svgIcon("gift")} 立即领取全部</button></div>`
      : "";
    box.innerHTML = bulk + this.plans.map((p) => {
      const grants = (p.grants || []).map((g) => {
        const period = { daily: "每日", weekly: "每周", monthly: "每月" }[g.period] || "一次性";
        return `<span class="zcode-grant">${esc(g.name)} ${fmtCredits(g.units)} · ${period}</span>`;
      }).join("");
      return `<div class="zcode-plan">
        <div class="zcode-plan-head">
          <span class="zcode-plan-name">${esc(p.name || p.plan_id)}</span>
          <button class="btn btn-primary btn-sm" data-claim-plan="${esc(p.plan_id)}">领取</button>
        </div>
        ${p.description ? `<div class="zcode-plan-desc">${esc(p.description)}</div>` : ""}
        ${grants ? `<div class="zcode-plan-grants">${grants}</div>` : ""}
      </div>`;
    }).join("");
    box.querySelectorAll("[data-claim-plan]").forEach((btn) => {
      btn.onclick = () => this.beginClaim(btn.dataset.claimPlan, btn);
    });
    const all = document.getElementById("zcode-claim-all");
    if (all) all.onclick = () => this.claimAuto(all);
  },
  async claimAuto(btn) {
    btn.disabled = true;
    this.status("服务端正在自动过码并领取，可能需要十几秒…");
    try {
      const res = await api(`/api/zcode/claim/auto`, {
        method: "POST", body: { account_id: this.accountId },
      });
      this.status("");
      const n = (res.claimed || []).length;
      const f = (res.failed || []).length;
      this.hint(n ? `已领取 ${n} 个套餐${f ? `，${f} 个失败` : ""}` : "没有新入账的套餐",
                n ? "ok" : "");
      if (n) toast(`ZCode 领取成功 ${n} 个`, "ok");
      this.load();
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`自动领取失败：${e.message}。可改用逐条手动领取。`, "failed");
    } finally {
      btn.disabled = false;
    }
  },
  async beginClaim(planId, btn) {
    this.pendingPlan = planId;
    btn.disabled = true;
    // 无校验期（门禁 false）：不带验签头直接提交，无需过码
    if (this.noGuard) {
      await this.submitDirect(btn);
      return;
    }
    this.status("正在准备人机验证…");
    try {
      await this.loadSdk();
    } catch (e) {
      this.status("");
      this.hint(`验证码组件加载失败：${e.message}。可稍后重试。`, "failed");
      btn.disabled = false;
      return;
    }
    const cfg = this.cfg || {};
    if (!cfg.sceneId) {
      this.status("");
      this.hint("未获取到验证码配置，请稍后重试。", "failed");
      btn.disabled = false;
      return;
    }
    window.AliyunCaptchaConfig = { region: cfg.region, prefix: cfg.prefix };
    this.status("正在自动完成无痕验证…（若长时间无反应，请点击下方按钮）");
    const submit = (param) => this.submit(param);
    try {
      window.initAliyunCaptcha({
        SceneId: cfg.sceneId,
        mode: "popup",
        language: "zh-CN",
        showErrorTip: false,
        element: "#zcode-captcha-holder",
        button: "#zcode-captcha-btn",
        getInstance: (instance) => {
          if (instance && typeof instance.startTracelessVerification === "function") {
            instance.startTracelessVerification();
          } else {
            document.getElementById("zcode-captcha-btn").hidden = false;
          }
        },
        success: (param) => submit(typeof param === "string" ? param : param?.captchaVerifyParam),
        fail: () => {
          document.getElementById("zcode-captcha-btn").hidden = false;
          this.status("");
          this.hint("无痕验证未通过，请点击下方按钮手动完成验证。", "failed");
        },
        onError: () => {
          document.getElementById("zcode-captcha-btn").hidden = false;
          this.status("");
          this.hint("验证码组件异常，请点击下方按钮重试。", "failed");
        },
      });
    } catch (e) {
      this.status("");
      this.hint(`验证码初始化失败：${e}`, "failed");
      btn.disabled = false;
    }
  },
  loadSdk() {
    return new Promise((resolve, reject) => {
      if (typeof window.initAliyunCaptcha === "function") return resolve();
      const s = document.createElement("script");
      s.src = ZCODE_CAPTCHA_SDK;
      s.onload = () => resolve();
      s.onerror = () => reject(new Error("SDK 加载失败（检查网络/浏览器拦截）"));
      document.head.appendChild(s);
    });
  },
  async submitDirect(btn) {
    this.status("正在提交领取…（当前无需人机验证）");
    try {
      const res = await api("/api/zcode/claim", {
        method: "POST",
        body: { account_id: this.accountId, plan_id: this.pendingPlan },
      });
      this.status("");
      const when = res.ends_at ? `，有效期至 ${fmtDateTime(res.ends_at)}` : "";
      this.hint(`领取成功${when}`, "ok");
      toast("ZCode 套餐领取成功", "ok");
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`领取失败：${e.message}`, "failed");
    } finally {
      btn.disabled = false;
    }
  },
  async submit(param) {
    if (!param || !param.trim()) return;
    this.status("正在提交领取…");
    try {
      // 同时存入服务端缓存：Plan 通道反代请求复用同一枚验证参数
      api("/api/zcode/captcha", { method: "POST", body: { verify_param: param, region: this.region } })
        .catch(() => {});
      const res = await api("/api/zcode/claim", {
        method: "POST",
        body: { account_id: this.accountId, plan_id: this.pendingPlan,
                verify_param: param, region: this.region },
      });
      this.status("");
      const when = res.ends_at ? `，有效期至 ${fmtDateTime(res.ends_at)}` : "";
      this.hint(`领取成功${when}`, "ok");
      toast("ZCode 套餐领取成功", "ok");
      if (window.Tree) Tree.load();
      if (window.Quota) Quota.load();
    } catch (e) {
      this.status("");
      this.hint(`领取失败：${e.message}`, "failed");
    }
  },
};

/* ---------- 重命名/移动弹窗 ---------- */
const RenameModal = {
  id: null, type: null, account: null, quotaExpired: false,
  async open(id, type) {
    this.id = id; this.type = type;
    const isAccount = type === "account";
    this.account = null;
    this.quotaExpired = false;
    document.getElementById("rename-title").textContent = isAccount ? "账号设置" : "分组设置";
    document.getElementById("rename-proxy-label").hidden = !isAccount;
    document.getElementById("rename-usefirst-label").hidden = !isAccount;
    document.getElementById("rename-concurrency-label").hidden = !isAccount;
    // 取当前值
    let currentName = "";
    try {
      const data = await api("/api/tree");
      const walk = (node) => {
        if (node.id === id) {
          currentName = node.name;
          if (isAccount) this.account = node;
        }
        for (const c of node.children || []) walk(c);
      };
      for (const p of data.platforms) walk(p);
    } catch (e) {}
    document.getElementById("rename-input").value = currentName;
    if (isAccount) {
      this.proxyEnabled = this.account ? this.account.proxy_enabled !== false : true;
      document.getElementById("rename-proxy").checked = this.proxyEnabled;
      document.getElementById("rename-usefirst").checked =
        !!(this.account && this.account.use_first);
      // 该开关不能脱离反代：不参与反代的账号不能勾（避免「勾了却没效果」的困惑）
      document.getElementById("rename-usefirst").disabled = !this.proxyEnabled;
      // 账号级并发上限：留空 = 跟随平台插件默认；0 = 不限
      const mc = document.getElementById("rename-concurrency");
      const rawMc = this.account?.max_concurrency;
      mc.value = (rawMc === null || rawMc === undefined) ? "" : String(rawMc);
      const def = this.account?.max_concurrency_default;
      mc.placeholder = def > 0 ? `留空 = 跟随平台默认（${def}）` : "留空 = 跟随平台默认（不限）";
      const hint = document.getElementById("rename-concurrency-hint");
      if (hint) {
        hint.textContent = def > 0
          ? `平台插件默认 ${def} 路；填 0 表示该账号不限并发。`
          : "该平台插件未声明默认上限（默认不限）；填 0 或不填都表示不限。";
      }
    }

    // 登录失效提示 + 重新授权入口（仅账号，且额度快照标记为失效时展示）
    this.renderReauthEntry();

    // 目标位置选项
    const sel = document.getElementById("rename-target");
    let html = "";
    try {
      const data = await api("/api/tree");
      const platformOf = (nid) => {
        let found = null;
        const walk = (node, platform) => {
          const pf = node.type === "platform" ? node.platform : platform;
          if (node.id === nid) found = pf;
          for (const c of node.children || []) walk(c, pf);
        };
        for (const p of data.platforms) walk(p, p.platform);
        return found;
      };
      const platform = platformOf(id) || "workbuddy";
      html += `<option value="root:${platform}">${PLATFORM_LABEL[platform]} 根目录</option>`;
      const walk = (node, depth) => {
        if (node.type !== "group" || node.id === id) return;
        html += `<option value="${node.id}">${"　".repeat(depth)}${esc(node.name)}</option>`;
        for (const c of node.children || []) walk(c, depth + 1);
      };
      for (const p of data.platforms) {
        if (p.platform !== platform) continue;
        for (const c of p.children || []) walk(c, 0);
      }
    } catch (e) {}
    sel.innerHTML = html;
    // 选中当前位置
    try {
      const data = await api("/api/tree");
      let parentVal = `root:${(() => { let f = null; const walk = (n, pf) => { const p2 = n.type === "platform" ? n.platform : pf; if (n.id === id) f = p2; (n.children || []).forEach((c) => walk(c, p2)); }; data.platforms.forEach((p) => walk(p, p.platform)); return f || "workbuddy"; })()}`;
      // 找到包含该节点的父节点
      const findParent = (node, parentId) => {
        const p2 = node.type === "platform" ? node.platform : parentId;
        if (node.id === id) return parentId;
        for (const c of node.children || []) { const r = findParent(c, node.type === "platform" ? `root:${node.platform}` : node.id); if (r) return r; }
        return null;
      };
      for (const p of data.platforms) { const r = findParent(p, `root:${p.platform}`); if (r) { parentVal = r; break; } }
      sel.value = parentVal;
    } catch (e) {}

    document.getElementById("modal-rename").hidden = false;
  },
  /** 额度快照标记 expired 时，在编辑弹窗顶部给出「重新授权」入口。 */
  renderReauthEntry() {
    const box = document.getElementById("rename-reauth");
    if (!box) return;
    const q = this.account?.quota;
    const expired = this.type === "account" && !!q?.expired;
    this.quotaExpired = expired;
    if (!expired) { box.hidden = true; return; }
    const reason = q.error || "登录已失效，请重新登录";
    document.getElementById("rename-reauth-text").textContent = reason;
    const btn = box.querySelector("button");
    if (btn) {
      btn.innerHTML = smsFlowOf(this.account?.platform)
        ? `${svgIcon("key")} 重新登录`
        : `${svgIcon("key")} 重新授权`;
    }
    box.hidden = false;
  },
  async reauth() {
    if (!this.account) return;
    const id = this.id;
    this.close();
    await ReauthModal.open(id);
  },
  close() { document.getElementById("modal-rename").hidden = true; },
  async save() {
    const name = document.getElementById("rename-input").value.trim();
    const target = document.getElementById("rename-target").value;
    if (!name) { toast("名称不能为空", "err"); return; }
    try {
      if (this.type === "account") {
        const rawMc = document.getElementById("rename-concurrency").value.trim();
        let maxConcurrency = null;
        if (rawMc !== "") {
          const n = Number(rawMc);
          if (!Number.isInteger(n) || n < 0 || n > 64) {
            toast("并发上限需为 0..64 的整数（留空 = 跟随平台默认）", "err");
            return;
          }
          maxConcurrency = n;
        }
        await api(`/api/tree/account/${this.id}`, { method: "PATCH", body: {
          name, group_id: target,
          proxy_enabled: document.getElementById("rename-proxy").checked,
          max_concurrency: maxConcurrency,
          // 不参与反代时标记无意义，一并关掉，避免「勾着但没效果」的状态残留
          use_first: document.getElementById("rename-proxy").checked
            && document.getElementById("rename-usefirst").checked } });
      } else {
        await api(`/api/tree/group/${this.id}`, { method: "PATCH", body: { name, parent_id: target } });
      }
      toast("已保存", "ok");
      this.close();
      Tree.load();
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 用户管理（仅管理员） ---------- */
const Users = {
  list: [],
  currentId: null,
  editing: null,   // null=新建，否则为用户 id
  async load() {
    const body = document.getElementById("users-body");
    if (!body) return;
    try {
      const res = await api("/api/users");
      this.list = res.users;
      this.currentId = res.current_id;
      if (!res.users.length) {
        body.innerHTML = `<tr><td colspan="4" class="empty">暂无用户</td></tr>`;
        return;
      }
      body.innerHTML = res.users.map((u) => {
        const role = u.is_admin
          ? `<span class="role-tag admin">${svgIcon("shield")} 管理员</span>`
          : `<span class="role-tag">${svgIcon("user")} 普通用户</span>`;
        const del = u.is_admin || u.id === res.current_id ? "" :
          `<button class="icon-btn danger" title="删除用户" data-deluser="${u.id}">${svgIcon("trash")}</button>`;
        return `
        <tr>
          <td><span class="users-name">${esc(u.username)}</span>${u.id === res.current_id ? '<span class="you-tag">当前登录</span>' : ""}</td>
          <td>${role}</td>
          <td class="muted">${fmtTime(u.created_at)}</td>
          <td class="td-actions">
            <button class="icon-btn" title="编辑用户" data-edituser="${u.id}">${svgIcon("pencil")}</button>
            ${del}
          </td>
        </tr>`;
      }).join("");
      this.bind();
    } catch (e) {
      body.innerHTML = `<tr><td colspan="4" class="empty">${esc(e.message)}</td></tr>`;
    }
  },
  bind() {
    const body = document.getElementById("users-body");
    body.querySelectorAll("[data-edituser]").forEach((el) => {
      el.onclick = () => this.openEdit(el.dataset.edituser);
    });
    body.querySelectorAll("[data-deluser]").forEach((el) => {
      el.onclick = async () => {
        const u = this.list.find((x) => x.id === el.dataset.deluser);
        if (!u) return;
        if (!confirm(`确定删除用户「${u.username}」？该用户的登录会话将一并失效。`)) return;
        try { await api(`/api/users/${u.id}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
  },
  openCreate() {
    this.editing = null;
    document.getElementById("user-modal-title").textContent = "添加用户";
    document.getElementById("user-modal-error").hidden = true;
    document.getElementById("user-username").value = "";
    document.getElementById("user-password").value = "";
    document.getElementById("user-password-label").textContent = "密码（至少 6 位）";
    document.getElementById("user-modal-hint").hidden = true;
    document.getElementById("modal-user").hidden = false;
  },
  openEdit(uid) {
    const u = this.list.find((x) => x.id === uid);
    if (!u) return;
    this.editing = uid;
    document.getElementById("user-modal-title").textContent = "编辑用户";
    document.getElementById("user-modal-error").hidden = true;
    document.getElementById("user-username").value = u.username;
    document.getElementById("user-password").value = "";
    document.getElementById("user-password-label").textContent = u.is_admin ? "新密码（管理员账号）" : "新密码";
    document.getElementById("user-modal-hint").hidden = false;
    document.getElementById("modal-user").hidden = false;
  },
  closeModal() { document.getElementById("modal-user").hidden = true; },
  showError(msg) {
    const el = document.getElementById("user-modal-error");
    el.textContent = msg;
    el.hidden = false;
  },
  async save() {
    const username = document.getElementById("user-username").value.trim();
    const password = document.getElementById("user-password").value;
    try {
      if (this.editing) {
        const body = { username };
        if (password) body.password = password;
        await api(`/api/users/${this.editing}`, { method: "PATCH", body });
        toast("已保存", "ok");
      } else {
        if (!password) { this.showError("请输入密码"); return; }
        await api("/api/users", { method: "POST", body: { username, password } });
        toast("用户已创建", "ok");
      }
      this.closeModal();
      this.load();
    } catch (e) { this.showError(e.message); }
  },
};

/* ---------- 日志页 ---------- */
const Logs = {
  /* 平台过滤下拉：固定平台之外动态补自定义提供商（按用户） */
  async syncPlatformOptions() {
    const sel = document.getElementById("log-filter-platform");
    if (!sel || sel.dataset.customSynced) return;
    try {
      const res = await api("/api/providers");
      const opts = (res.providers || [])
        .map((p) => `<option value="${esc(p.platform)}">${esc(p.name)}</option>`)
        .join("");
      if (opts) sel.insertAdjacentHTML("beforeend", opts);
      sel.dataset.customSynced = "1";
    } catch (e) { /* 忽略：非致命 */ }
  },
  async load() {
    await this.syncPlatformOptions();
    const platform = document.getElementById("log-filter-platform")?.value || "";
    try {
      const res = await api(`/api/logs?limit=300${platform ? `&platform=${platform}` : ""}`);
      const body = document.getElementById("log-body");
      if (!res.logs.length) { body.innerHTML = `<tr><td colspan="5" class="empty">暂无日志</td></tr>`; return; }
      body.innerHTML = res.logs.map((l) => `
        <tr>
          <td class="muted">${fmtTime(l.created_at)}</td>
          <td>${esc(l.account_name || "（已删除）")}</td>
          <td><span class="tag ${l.platform}">${PLATFORM_LABEL[l.platform] || l.platform}</span></td>
          <td><span class="tag ${l.ok ? "ok" : "fail"}">${esc(l.status)}</span></td>
          <td class="muted">${esc(l.credits || "—")}</td>
        </tr>`).join("");
    } catch (e) { toast(e.message, "err"); }
  },
  async clear() {
    if (!confirm("确定清空全部日志？")) return;
    try { await api("/api/logs", { method: "DELETE" }); toast("已清空", "ok"); this.load(); }
    catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 设置页 ---------- */
const SettingsTabs = {
  init() {
    const bar = document.querySelector(".settings-tabs-bar");
    if (!bar) return;
    let saved = "personal";
    try {
      saved = localStorage.getItem("settings-tab") || (location.hash ? location.hash.replace("#", "") : "personal");
    } catch (e) {}
    this.switch(saved, false);
  },
  switch(tabId, save = true) {
    let pane = document.getElementById(`tab-pane-${tabId}`);
    if (!pane) {
      tabId = "personal";
      pane = document.getElementById("tab-pane-personal");
    }
    document.querySelectorAll(".settings-tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabId);
    });
    document.querySelectorAll(".settings-tab-pane").forEach((p) => {
      const match = p.id === `tab-pane-${tabId}`;
      p.hidden = !match;
      p.classList.toggle("active", match);
    });
    if (save) {
      try { localStorage.setItem("settings-tab", tabId); } catch (e) {}
    }
  },
};

const Settings = {
  async load() {
    try {
      const res = await api("/api/settings");
      document.getElementById("schedule-input").value = res.schedule;
      document.getElementById("offset-input").value = res.offset || 0;
      document.getElementById("retention-input").value = res.log_retention_days ?? 1;
      this.renderPreview(res);
      // 明文链路（非本机）下停用导入/导出并给出提示：后端同样会拦，
      // 这里只是让用户在点按钮前就知道原因。
      Backup.transportOk = res.backup_transport_ok !== false;
      Backup.applyTransportState();
    } catch (e) {}
  },
  preset(expr) { document.getElementById("schedule-input").value = expr; },
  presetOffset(min) { document.getElementById("offset-input").value = min; },
  presetRetention(days) { document.getElementById("retention-input").value = days; },
  /** 展示「下次执行」提示；多时间点时列出今日各时间点的实际时刻与随机量。 */
  renderPreview(res) {
    const el = document.getElementById("settings-preview");
    if (!el) return;
    if (!res || !res.next_run) { el.textContent = ""; return; }
    if (!res.has_accounts) {
      el.textContent = "暂无账号，到达时间也不会触发签到";
      return;
    }
    const fmtShift = (shift) => {
      if (!shift) return "";
      return `随机${shift < 0 ? "提前" : "延后"} ${Math.abs(shift)} 分钟`;
    };
    const fmtHM = (ts) => {
      const d = new Date(ts * 1000);
      const p = (n) => String(n).padStart(2, "0");
      return `${p(d.getHours())}:${p(d.getMinutes())}`;
    };
    const next = fmtDateTime(res.next_run);
    if (res.pending) {
      el.textContent = `今日计划时间（${next}）已到，即将自动执行`;
      return;
    }
    const slots = Array.isArray(res.today_slots) ? res.today_slots : [];
    let text;
    if (slots.length > 1) {
      // 多时间点：逐点展示今日实际时刻 + 各自的随机量（✓ 表示该时段已执行）
      const parts = slots.map((s) => {
        const sh = fmtShift(s.shift);
        return `${fmtHM(s.target)}${sh ? `（${sh}）` : ""}${s.done ? "✓" : ""}`;
      });
      text = `今日时间点：${parts.join(" / ")} · 下次自动签到：${next}`;
    } else {
      text = `下次自动签到：${next}`;
      const sh = slots.length === 1 ? fmtShift(slots[0].shift) : "";
      if (sh) text += `（${sh}）`;
    }
    if (res.tomorrow_first) {
      const sh = fmtShift(res.tomorrow_shift);
      text += ` · 明日首次约 ${fmtDateTime(res.tomorrow_first)}${sh ? `（${sh}）` : ""}`;
    }
    el.textContent = text;
  },
  async save() {
    const expr = document.getElementById("schedule-input").value.trim();
    const offset = document.getElementById("offset-input").value.trim();
    try {
      const res = await api("/api/settings", {
        method: "POST", body: { schedule: expr, offset: offset === "" ? 0 : offset },
      });
      toast("已保存，下次将按新时间执行", "ok");
      this.renderPreview(res);
    } catch (e) { toast(e.message, "err"); }
  },
  async saveRetention() {
    const raw = document.getElementById("retention-input").value.trim();
    try {
      await api("/api/settings", {
        method: "POST", body: { log_retention_days: raw },
      });
      toast(raw === "0" ? "已保存：日志不再自动清理" : `已保存：日志将保留 ${raw || 1} 天`, "ok");
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 数据导入 / 导出（所有登录用户可用） ---------- */
// 加密备份信封的格式标识（须与 app/core/backup_crypto.py 的 ENVELOPE_FORMAT 一致）。
// 用于导入前判断文件是否加密，从而决定是否弹出「输入解密口令」。
const BACKUP_ENC_FORMAT = "wc-checkin-encrypted-backup";

const Backup = {
  files: [],
  replace: false,
  input: null,
  texts: [],          // 与 files 一一对应的文本内容
  importPassword: "", // 自定义解密口令（仅本次导入内使用，不持久化）
  importEncrypted: false, // 本次所选文件是否含加密备份（决定弹窗里是否要口令）
  transportOk: true,  // 当前链路能否用于导入/导出（明文非本机 = false，由 /api/settings 告知）

  /** 导出/导入按钮的可用态 + 顶部提示：明文链路上不让点，提前说清原因。
   *  后端也会在接口上再拦一次（前端提示只是体验，不是安全边界）。 */
  applyTransportState() {
    const warn = document.getElementById("backup-transport-warn");
    if (warn) {
      warn.hidden = this.transportOk;
      warn.innerHTML = this.transportOk ? "" :
        `${svgIcon("x-circle", "notice-icon")}<span>当前是<strong>明文 HTTP</strong>链路（非本机访问），` +
        `为防凭证外泄已停用导入/导出。请改用 <strong>HTTPS</strong> 访问本页` +
        `（或在服务端配置 TLS 后重试）。</span>`;
    }
    for (const id of ["backup-export-open", "backup-import-open"]) {
      const btn = document.getElementById(id);
      if (btn) btn.disabled = !this.transportOk;
    }
  },

  /** 「口令沿用登录密码」勾选框：勾上时隐藏自定义口令输入，避免用户以为两个都要填。 */
  onUseLoginChange() {
    const sync = (boxId, customId) => {
      const box = document.getElementById(boxId);
      const custom = document.getElementById(customId);
      if (box && custom) custom.hidden = box.checked;
    };
    sync("backup-export-use-login", "backup-export-custom");
    sync("backup-import-use-login", "backup-import-custom");
  },

  /* ----- 导出（必须加密） ----- */
  openExport() {
    const err = document.getElementById("backup-export-error");
    err.hidden = true;
    document.getElementById("backup-export-login-pwd").value = "";
    document.getElementById("backup-export-pwd").value = "";
    document.getElementById("backup-export-pwd2").value = "";
    document.getElementById("backup-export-use-login").checked = true;
    this.onUseLoginChange();
    document.getElementById("modal-backup-export").hidden = false;
    setTimeout(() => document.getElementById("backup-export-login-pwd").focus(), 30);
  },
  closeExport() {
    document.getElementById("modal-backup-export").hidden = true;
  },
  async confirmExport() {
    const loginPwd = document.getElementById("backup-export-login-pwd").value;
    const useLogin = document.getElementById("backup-export-use-login").checked;
    const pwd = document.getElementById("backup-export-pwd").value;
    const pwd2 = document.getElementById("backup-export-pwd2").value;
    const err = document.getElementById("backup-export-error");
    const fail = (msg) => { err.textContent = msg; err.hidden = false; };
    if (!loginPwd) return fail("请输入登录密码");
    if (!useLogin) {
      if (pwd.length < 6) return fail("加密口令至少 6 位");
      if (pwd !== pwd2) return fail("两次输入的口令不一致");
    }
    err.hidden = true;

    const btn = document.getElementById("backup-export-btn");
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `${svgIcon("refresh")} 导出中…`;
    try {
      const body = { login_password: loginPwd, use_login_password: useLogin };
      if (!useLogin) body.password = pwd;
      const resp = await fetch("/api/backup/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (resp.status === 302 || resp.redirected) { location.href = "/login"; return; }
      if (!resp.ok) {
        const d = await resp.json().catch(() => ({}));
        throw new Error(d.detail || `导出失败(${resp.status})`);
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const m = /filename="?([^"]+)"?/.exec(cd);
      const name = m ? m[1] : `checkin-backup-${Date.now()}.wcenc.json`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      this.closeExport();
      toast(useLogin
        ? "已导出加密备份（口令＝登录密码，重置登录密码后该备份将无法导入）"
        : "已导出加密备份（请牢记自定义口令）", "ok");
    } catch (e) {
      fail(e.message);
    } finally {
      btn.disabled = false; btn.innerHTML = old;
    }
  },

  /* ----- 导入 ----- */
  pickFile() { document.getElementById("backup-file").click(); },
  async onFiles(input) {
    this.input = input;
    this.files = Array.from(input.files || []);
    if (!this.files.length) return;
    const names = this.files.map((f) => f.name).join("、");
    this.replace = document.getElementById("backup-replace").checked;
    if (this.replace && !confirm(`⚠️ 覆盖导入将先清空你名下的全部账号与分组，然后导入：\n${names}\n\n确定继续？`)) {
      this.reset(); return;
    }
    if (!this.replace && !confirm(`确定导入以下文件？\n${names}`)) {
      this.reset(); return;
    }
    // 先把文件读成文本（后续判断是否加密、需要时可重试解密而无需重选文件）
    try {
      this.texts = await Promise.all(this.files.map((f) => f.text()));
    } catch (e) { toast("读取文件失败：" + e.message, "err"); this.reset(); return; }

    // 导入一律走弹窗：即便是明文备份也需要重输登录密码（step-up），
    // 弹窗里再按是否加密决定要不要展开「口令」输入。
    this.openImportPwd();
  },
  anyEncrypted() {
    return this.texts.some((t) => {
      try { const o = JSON.parse(t); return !!(o && o.format === BACKUP_ENC_FORMAT); }
      catch (e) { return false; }
    });
  },
  openImportPwd() {
    const err = document.getElementById("backup-import-error");
    err.hidden = true;
    const enc = this.anyEncrypted();
    this.importEncrypted = enc;
    document.getElementById("backup-import-hint").innerHTML = enc
      ? "所选备份是<strong>加密文件</strong>，请输入导出时设置的口令。"
      : "所选文件为<strong>明文备份</strong>，无需解密口令，仅需确认登录密码。";
    document.getElementById("backup-import-enc-block").hidden = !enc;
    document.getElementById("backup-import-login-pwd").value = "";
    const useLogin = document.getElementById("backup-import-use-login");
    useLogin.checked = true;
    document.getElementById("backup-import-pwd").value = this.importPassword || "";
    this.onUseLoginChange();
    document.getElementById("modal-backup-import").hidden = false;
    setTimeout(() => document.getElementById("backup-import-login-pwd").focus(), 30);
  },
  closeImportPwd() {
    document.getElementById("modal-backup-import").hidden = true;
    this.reset();
  },
  confirmImport() {
    const loginPwd = document.getElementById("backup-import-login-pwd").value;
    const err = document.getElementById("backup-import-error");
    const fail = (msg) => { err.textContent = msg; err.hidden = false; };
    if (!loginPwd) return fail("请输入登录密码");
    if (this.importEncrypted && !document.getElementById("backup-import-use-login").checked) {
      const pwd = document.getElementById("backup-import-pwd").value;
      if (!pwd) return fail("请输入解密口令");
      this.importPassword = pwd;
    } else {
      this.importPassword = "";
    }
    err.hidden = true;
    this.run();
  },
  reset() {
    if (this.input) this.input.value = "";
    this.files = []; this.texts = []; this.importPassword = ""; this.replace = false;
    this.importEncrypted = false;
  },
  async run() {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    panel.innerHTML = `<div class="backup-loading"><span class="spinner spinner-sm"></span> 正在导入…</div>`;
    try {
      const files = this.files.map((f, i) => ({ name: f.name, content: this.texts[i] }));
      const useLogin = this.importEncrypted
        ? document.getElementById("backup-import-use-login").checked : true;
      const res = await api("/api/backup/import", {
        method: "POST",
        body: {
          files, mode: this.replace ? "replace" : "merge", confirm: this.replace,
          login_password: document.getElementById("backup-import-login-pwd").value,
          use_login_password: useLogin,
          password: this.importPassword,
        },
      });
      this.closeImportPwd();
      this.showResult(res);
      Tree.load();
      Settings.load();
      // 导入的账号没有额度快照，后端已在后台触发补齐；这里跟随进度并重绘，
      // 避免用户手动反复刷新才看到完整额度。
      if (res.imported) this.trackQuota(res.imported);
    } catch (e) {
      // 口令错误 / 登录密码错误 / 未提供：留在弹窗内提示，允许重输后重试
      // （不丢已读文件内容）。传输层被拒（明文链路）也留在弹窗里，用户改完
      // 访问方式后可直接重试。
      const msg = e.message || "导入失败";
      const inModal = this.anyEncrypted() || this.importEncrypted
        ? /口令|解密|密码|明文|HTTPS/.test(msg)
        : /密码|明文|HTTPS/.test(msg);
      if (inModal) {
        const err = document.getElementById("backup-import-error");
        err.textContent = msg; err.hidden = false;
        panel.hidden = true;
        return;
      }
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(msg)}</span></div>`;
      this.reset();
    }
  },
  /** 导入后跟踪额度补齐进度：轮询到没有缺失账号为止，期间在结果面板显示进度。 */
  async trackQuota(imported) {
    if (!document.getElementById("tree")) return;   // 非账号管理页不跟踪
    const panel = document.getElementById("backup-result");
    const tip = document.createElement("div");
    tip.className = "backup-loading";
    tip.innerHTML = `<span class="spinner spinner-sm"></span> 正在查询新导入账号的额度…`;
    panel.appendChild(tip);

    // 显式触发一次缺失补齐，不受自动刷新防抖影响
    try { await api("/api/quota/refresh-missing", { method: "POST" }); } catch (e) {}

    const deadline = Date.now() + 300000;
    let lastPending = -1;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 2500));
      try {
        const res = await api("/api/quota");
        const accounts = res.accounts || [];
        const pending = accounts.filter((a) => !a.quota).length;
        if (pending !== lastPending) {
          lastPending = pending;
          tip.innerHTML = pending
            ? `<span class="spinner spinner-sm"></span> 正在查询额度…剩余 <b>${pending}</b> 个账号待完成`
            : `<span class="spinner spinner-sm"></span> 额度查询完成`;
        }
        Quota.accounts = accounts;
        Quota.renderSummary(res.summary);
        if (!pending) break;
      } catch (e) { /* 网络抖动忽略 */ }
    }
    tip.remove();
    await Tree.load();
  },
  /** 清理孤儿账号：平台已不受支持、因而不在账号管理树下的历史账号。 */
  async cleanOrphans(btn) {
    const panel = document.getElementById("backup-result");
    // 先预览：让用户在确认前看到到底会删掉什么
    let preview;
    try {
      preview = await api("/api/backup/orphans");
    } catch (e) {
      panel.hidden = false;
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(e.message)}</span></div>`;
      return;
    }
    if (!preview.count) {
      panel.hidden = false;
      panel.innerHTML = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>没有孤儿账号，无需清理。</span></div>`;
      toast("没有孤儿账号", "ok");
      return;
    }

    const detail = preview.platforms.map((p) =>
      `· ${p.platform}：${p.count} 个`).join("\n");
    const names = preview.platforms.flatMap((p) => p.names).slice(0, 10).join("、");
    if (!confirm(`⚠️ 将删除 ${preview.count} 个孤儿账号（所属平台已不受支持，不在账号管理树里）：\n\n${detail}\n${names}${preview.count > 10 ? " 等" : ""}\n\n这些账号的凭证与签到记录会一并删除，操作不可恢复。确定继续？`)) {
      return;
    }

    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 清理中…`; }
    panel.hidden = false;
    panel.innerHTML = `<div class="backup-loading"><span class="spinner spinner-sm"></span> 正在清理孤儿账号…</div>`;
    try {
      const res = await api("/api/backup/orphans/cleanup", {
        method: "POST", body: { confirm: true },
      });
      this.showOrphanResult(res);
      Tree.load();
      Quota.load();
      toast(`已清理 ${res.removed} 个孤儿账号`, "ok");
    } catch (e) {
      panel.innerHTML = `<div class="notice notice-error">${svgIcon("x-circle", "notice-icon")}<span>${esc(e.message)}</span></div>`;
    } finally {
      if (btn) { btn.disabled = false; btn.innerHTML = old; }
    }
  },
  showOrphanResult(res) {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    if (!res.removed) {
      panel.innerHTML = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>没有孤儿账号，无需清理。</span></div>`;
      return;
    }
    let html = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>已清理 <strong>${res.removed}</strong> 个孤儿账号</span></div>`;
    html += `<div class="backup-skipped-title">清理明细（按平台）：</div>
      <ul class="backup-skipped">${res.platforms.map((p) => `
        <li><span class="backup-skip-name">${esc(p.platform)}</span>
          <span class="tag">${p.count} 个</span>
          <span class="muted">${esc(p.names.slice(0, 5).join("、"))}${p.names.length > 5 ? " 等" : ""}</span></li>`).join("")}</ul>`;
    panel.innerHTML = html;
  },
  showResult(res) {
    const panel = document.getElementById("backup-result");
    panel.hidden = false;
    const parts = [`成功导入 <strong>${res.imported}</strong> 个账号`];
    if (res.groups_created) parts.push(`新建 <strong>${res.groups_created}</strong> 个分组`);
    if (res.settings_applied) parts.push("已同步签到时间设置");
    let html = `<div class="notice notice-info">${svgIcon("check-circle", "notice-icon")}<span>${parts.join("，")}</span></div>`;
    const skipped = res.skipped || [];
    const errors = res.errors || [];
    if (skipped.length) {
      html += `<div class="backup-skipped-title">跳过 ${skipped.length} 项：</div>
        <ul class="backup-skipped">${skipped.map((s) => `
          <li><span class="backup-skip-name">${esc(s.name)}</span>
            <span class="tag">${esc(s.provider)}</span>
            <span class="muted">${esc(s.reason)}</span></li>`).join("")}</ul>`;
    }
    if (errors.length) {
      html += `<div class="backup-skipped-title">${errors.length} 个文件解析失败：</div>
        <ul class="backup-skipped">${errors.map((s) => `
          <li><span class="backup-skip-name">${esc(s.name || "(未命名)")}</span>
            <span class="muted">${esc(s.error)}</span></li>`).join("")}</ul>`;
    }
    if (!res.imported && !skipped.length && !errors.length) {
      html += `<div class="muted" style="margin-top:8px">文件中没有可导入的账号。</div>`;
    }
    panel.innerHTML = html;
    if (res.imported) toast(`导入完成：${res.imported} 个账号`, "ok");
    else toast("未导入任何账号", "err");
  },
};

/* ---------- 额度总览（整合进账号管理页） ---------- */
const Quota = {
  accounts: [],        // 最近一次 /api/quota 返回的账号列表
  _autoPulled: false,  // 本次会话是否已尝试过自动刷新
  refreshing: false,   // 是否有全量刷新在进行（决定总览的「刷新中」外观）
  async load() {
    const summaryEl = document.getElementById("quota-summary");
    if (!summaryEl) return null;
    try {
      const res = await api("/api/quota");
      this.accounts = res.accounts || [];
      this.renderSummary(res.summary);
      return res;
    } catch (e) {
      summaryEl.innerHTML = `<div class="quota-stat stat-total"><div class="stat-bg">${svgIcon("stat-points")}</div><div class="quota-stat-label">可用总积分</div><div class="quota-stat-value quota-stat-value-sm">${esc(e.message)}</div></div>`;
      return null;
    }
  },
  /** 总览的「刷新中」外观：整块加个类，某个正在查询的账号所在平台块转圈。 */
  setRefreshing(on) {
    this.refreshing = on;
    const el = document.getElementById("quota-summary");
    if (el) el.classList.toggle("is-refreshing", on);
  },
  renderSummary(s) {
    const el = document.getElementById("quota-summary");
    if (!el || !s) return;
    const traeSplit = s.general || s.work
      ? `<div class="quota-stat-sub">通用 ${fmtCredits(s.general)} · Work ${fmtCredits(s.work)}</div>` : "";
    const warn = [];
    if (s.expired_count) warn.push(`${s.expired_count} 个账号登录失效`);
    if (s.unlimited_count) warn.push(`${s.unlimited_count} 个企业账号不限量`);
    /* 水印字形（stat-*）优先：它带平台配色（.stat-<key> .stat-bg 上色），
       logo 图只给没有字形的项目（raccoon/autoclaw/qoder——CSS 对它们的
       .stat-logo 有尺寸约束）。两者都用会把 trae/zcode 的无约束 svg 撑爆卡片。
       插件平台（Magpie / WASM）的 glyph 只是通用占位（sparkle / cpu），
       有插件品牌图时优先用图，避免所有三方平台统计块长得一模一样。 */
    const pluginRuntime = (key) => platformMeta(key)?.extra?.pluginRuntime || "";
    const statIcon = (key, kind) => {
      const logo = kind === "bg"
        ? (STAT_LOGO[key] || PLATFORM_LOGO[key])
        : PLATFORM_LOGO[key];
      const glyph = PLATFORM_GLYPH[key];
      if (glyph && !(pluginRuntime(key) && logo)) return svgIcon(glyph);
      if (logo) {
        return `<img${kind === "label" ? ' class="stat-logo"' : ""} src="${logo}" alt="">`;
      }
      return svgIcon(kind === "bg" ? "stat-points" : "coins");
    };
    const iconBg = (key) => statIcon(key, "bg");
    const iconLabel = (key) => statIcon(key, "label");
    // 固定平台卡片按 manifest 顺序逐平台渲染（各平台独立一张，不合并）
    const fixedCards = [];
    for (const p of PLATFORM_META_LIST) {
      if (isCustomPlatform(p.key) || !p.hasCheckin) continue;
      const value = Number(s.by_platform?.[p.key] ?? 0) || 0;
      let sub = "";
      if (p.extra?.quotaSplit && (s.general || s.work)) {
        sub = `<div class="quota-stat-sub">通用 ${fmtCredits(s.general)} · Work ${fmtCredits(s.work)}</div>`;
      }
      if (p.extra?.quotaTokenSub && s.zcode_tokens !== undefined) {
        sub = `<div class="quota-stat-sub" title="${esc(ZCODE_UNIT_HINT)}">token：${fmtCredits(s.zcode_tokens)}</div>`;
      }
      fixedCards.push(`
      <div class="quota-stat stat-${p.key}">
        <div class="stat-bg">${iconBg(p.key)}</div>
        <div class="quota-stat-label">${iconLabel(p.key)} ${esc(p.label)}</div>
        <div class="quota-stat-value">${fmtCredits(value)}</div>
        ${sub}
      </div>`);
    }
    el.innerHTML = `
      <div class="quota-stat stat-total">
        <div class="stat-bg">${svgIcon("stat-points")}</div>
        <div class="quota-stat-label">${svgIcon("coins")} 可用总积分</div>
        <div class="quota-stat-value">${fmtCredits(s.total)}</div>
      </div>
      ${fixedCards.join("")}
      ${(Object.entries(s.custom || {})).map(([pid, c]) => `
      <div class="quota-stat stat-custom">
        <div class="stat-bg"><img src="/api/providers/${encodeURIComponent(pid)}/icon" alt="" onerror="this.style.display='none'"></div>
        <div class="quota-stat-label"><img class="stat-logo" src="/api/providers/${encodeURIComponent(pid)}/icon" alt="" onerror="this.style.display='none'"> ${esc(c.label || pid)}</div>
        <div class="quota-stat-value">${fmtCredits(c.credits)}</div>
      </div>`).join("")}
      <div class="quota-stat stat-expire">
        <div class="stat-bg">${svgIcon("stat-expire")}</div>
        <div class="quota-stat-label">${svgIcon("stat-expire")} 最近到期</div>
        <div class="quota-stat-value quota-stat-value-sm">${fmtDateTime(s.earliest_expire)}</div>
        ${warn.length ? `<div class="quota-stat-sub warn">${esc(warn.join(" · "))}</div>` : ""}
      </div>`;
  },
  /** 每次进入账号管理页自动拉取最新额度：
   *  快照距今超过 _FRESH_MS，或存在从未查询的账号时，后台刷新并轮询到结果后重绘，
   *  保证页面展示的是最新剩余而非旧缓存。 */
  _FRESH_MS: 120_000,
  async autoPull() {
    if (this._autoPulled) return;
    this._autoPulled = true;
    const tsList = this.accounts.filter((a) => a.quota_updated_at)
      .map((a) => a.quota_updated_at);
    const newest = tsList.length ? Math.max(...tsList) : 0;
    const now = Date.now() / 1000;
    const hasMissing = this.accounts.length > 0 && tsList.length !== this.accounts.length;
    if (!hasMissing && now - newest <= this._FRESH_MS / 1000) return; // 数据足够新
    // 进入「刷新中」：总览块立刻给出反馈，不必等第一个 3s 轮询回来
    this.setRefreshing(true);
    Tree.markAllRefreshing(true);
    try {
      await api("/api/quota/refresh", { method: "POST" });
    } catch (e) { /* 已有刷新在执行（409）或网络抖动：继续轮询等待 */ }
    this.pollUntilDone();
  },
  async pollUntilDone() {
    const deadline = Date.now() + 180000;
    try {
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 3000));
        try {
          const st = await api("/api/quota/status");
          const res = await this.load();
          if (!(st.refreshing || []).length) {
            if (res) Tree.load();
            return;
          }
        } catch (e) { /* 网络抖动忽略 */ }
      }
      await this.load();
      Tree.load();
    } finally {
      // 退出刷新态：无论正常结束、超时还是异常，都不该一直转圈
      this.setRefreshing(false);
      Tree.markAllRefreshing(false);
    }
  },
};

/* ---------- API Key 管理 ---------- */
const ApiKeys = {
  list: [],
  createdKey: "",
  async load() {
    const body = document.getElementById("apikey-body");
    try {
      const res = await api("/api/apikeys");
      this.list = res.keys;
      // 无表格容器（如聚合路由页）：只存数据供在线测试台的 Key 下拉框使用，不渲染
      if (!body) return;
      if (!res.keys.length) {
        body.innerHTML = `<tr><td colspan="6" class="empty">还没有 API Key，点击右上角新建。</td></tr>`;
        return;
      }
      body.innerHTML = res.keys.map((k) => {
        const short = k.key.length > 16 ? `${k.key.slice(0, 11)}…${k.key.slice(-4)}` : k.key;
        return `
        <tr>
          <td><span class="users-name">${esc(k.name)}</span></td>
          <td><code class="apikey-code" title="${esc(k.key)}">${esc(short)}</code>
              <button class="icon-btn" title="复制" data-copykey="${esc(k.key)}">${svgIcon("copy")}</button></td>
          <td class="muted">${k.request_count || 0}</td>
          <td class="muted">${k.last_used_at ? fmtTime(k.last_used_at) : "—"}</td>
          <td>${k.enabled ? '<span class="tag ok">启用</span>' : '<span class="tag">停用</span>'}</td>
          <td class="td-actions">
            <button class="icon-btn" title="${k.enabled ? "停用" : "启用"}" data-togglekey="${k.id}" data-enabled="${k.enabled}">${svgIcon(k.enabled ? "pause" : "power")}</button>
            <button class="icon-btn danger" title="删除" data-delkey="${k.id}">${svgIcon("trash")}</button>
          </td>
        </tr>`;
      }).join("");
      this.bind();
    } catch (e) {
      body.innerHTML = `<tr><td colspan="6" class="empty">${esc(e.message)}</td></tr>`;
    }
  },
  bind() {
    const body = document.getElementById("apikey-body");
    body.querySelectorAll("[data-copykey]").forEach((el) => {
      el.onclick = () => navigator.clipboard.writeText(el.dataset.copykey)
        .then(() => toast("已复制 Key", "ok")).catch(() => toast("复制失败", "err"));
    });
    body.querySelectorAll("[data-togglekey]").forEach((el) => {
      el.onclick = async () => {
        try {
          await api(`/api/apikeys/${el.dataset.togglekey}`, {
            method: "PATCH", body: { enabled: el.dataset.enabled !== "true" } });
          this.load();
        } catch (e) { toast(e.message, "err"); }
      };
    });
    body.querySelectorAll("[data-delkey]").forEach((el) => {
      el.onclick = async () => {
        if (!confirm("确定删除该 API Key？使用该 Key 的调用将立即失效。")) return;
        try { await api(`/api/apikeys/${el.dataset.delkey}`, { method: "DELETE" }); toast("已删除", "ok"); this.load(); }
        catch (e) { toast(e.message, "err"); }
      };
    });
  },
  openCreate() {
    this.createdKey = "";
    document.getElementById("apikey-name").value = "";
    document.getElementById("apikey-custom").value = "";
    document.getElementById("apikey-created").hidden = true;
    document.getElementById("apikey-modal-title").textContent = "新建 API Key";
    document.getElementById("modal-apikey").hidden = false;
  },
  closeModal() { document.getElementById("modal-apikey").hidden = true; },
  async save() {
    const name = document.getElementById("apikey-name").value.trim();
    if (!name) { toast("请填写名称", "err"); return; }
    const custom = document.getElementById("apikey-custom").value.trim();
    if (custom && !/^sk-[A-Za-z0-9_-]{8,64}$/.test(custom)) {
      toast("自定义 Key 需以 sk- 开头，后缀为 8~64 位字母、数字、_ 或 -", "err");
      return;
    }
    try {
      const res = await api("/api/apikeys", {
        method: "POST", body: custom ? { name, key: custom } : { name } });
      this.createdKey = res.key.key;
      document.getElementById("apikey-value-text").textContent = this.createdKey;
      document.getElementById("apikey-created").hidden = false;
      document.getElementById("apikey-modal-title").textContent = "创建成功";
      toast("API Key 已创建", "ok");
      this.load();
    } catch (e) { toast(e.message, "err"); }
  },
  copyCreated() {
    navigator.clipboard.writeText(this.createdKey)
      .then(() => toast("已复制", "ok")).catch(() => toast("复制失败", "err"));
  },
};

/* ---------- 调用日志 ---------- */
/** 模型显示模式的 localStorage 键（ProxyLogs 初始化时读取，故提到模块级）。 */
const MODEL_MODE_KEY = "proxy-model-mode";

const ProxyLogs = {
  /** 模型显示模式：'id' = 实际调用用的模型 ID（默认），'name' = 上游显示名。
      只影响展示，复制始终复制 ID（填客户端必须用 ID）。
      该偏好是纯本地展示项，存 localStorage（页面每次导航都是整页加载，
      不存的话切一次页面就被重置）；读写都兜异常，隐私模式下退回默认值。 */
  MODEL_MODE_KEY,
  modelMode: (() => {
    try {
      return localStorage.getItem(MODEL_MODE_KEY) === "name" ? "name" : "id";
    } catch (e) {
      return "id";
    }
  })(),
  async load() {
    this.loadLogs();
  },
  copyBase() {
    const url = document.getElementById("proxy-base-url").textContent;
    navigator.clipboard.writeText(url)
      .then(() => toast("已复制 Base URL", "ok")).catch(() => toast("复制失败", "err"));
  },
  /** 切换模型显示模式并重渲染（数据已在 lastStatus 里，无需重拉上游）。 */
  setModelMode(mode) {
    if (mode !== "id" && mode !== "name") return;
    this.modelMode = mode;
    try { localStorage.setItem(this.MODEL_MODE_KEY, mode); } catch (e) { /* 忽略 */ }
    this.syncModelMode();
    const cat = (this.lastStatus && this.lastStatus.catalog) || null;
    if (cat) this.renderCatalog(cat);
  },
  /** 同步分段按钮的选中态与 aria 状态。 */
  syncModelMode() {
    for (const m of ["id", "name"]) {
      const b = document.getElementById(`model-mode-${m}`);
      if (!b) continue;
      const on = this.modelMode === m;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    }
  },
  /** 该模型在「名称」模式下展示的文本：优先上游 name，缺失/占位（"-"）回退 ID。
      返回 {text, isName}，isName 用于决定是否加等宽样式与提示。 */
  modelLabel(m) {
    const fallback = { text: m.id, isName: false };
    if (this.modelMode !== "name") return fallback;
    const name = String(m.name || "").trim();
    // 占位名（Trae 的 sagitta/aquila 下发 "-"、空串）没有展示价值，回退 ID
    if (!name || name === "-") return fallback;
    return { text: name, isName: true };
  },
  filterKeyword: "",
  filterModels(kw) {
    this.filterKeyword = (kw || "").trim().toLowerCase();
    const cat = (this.lastStatus && this.lastStatus.catalog) || null;
    if (cat) this.renderCatalog(cat);
  },
  /** 可用模型块：按平台分区渲染，支持复制单个模型名。 */
  renderCatalog(catalog) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    if (!catalog || !catalog.length) {
      el.innerHTML = `<div class="muted">暂无模型信息。</div>`;
      return;
    }
    const kw = this.filterKeyword;
    const filtered = kw
      ? catalog.map((g) => ({
          ...g,
          models: (g.models || []).filter((m) =>
            m.id.toLowerCase().includes(kw) || (m.name && m.name.toLowerCase().includes(kw))
          ),
        })).filter((g) => g.models.length > 0)
      : catalog;

    if (!filtered.length) {
      el.innerHTML = `<div class="muted" style="padding:16px 0;">未找到匹配「${esc(kw)}」的模型。</div>`;
      return;
    }
    el.innerHTML = filtered.map((g) => {
      const src = g.source;
      let badge, meta = "";
      if (src === "dynamic") {
        badge = `<span class="tag ok">实时拉取</span>`;
        if (g.fetched_at) meta = `<span class="muted model-meta">更新于 ${fmtTime(g.fetched_at)}</span>`;
      } else if (src === "builtin") {
        badge = `<span class="tag">内置列表</span>`;
        meta = `<span class="muted model-meta">该平台未接入动态模型清单，恒用内置表；模型名透传，未列出的同样可直接调用</span>`;
      } else if (src === "static") {
        badge = `<span class="tag fail">拉取失败</span>`;
        meta = `<span class="muted model-meta" title="${esc(g.error || "")}">已回退默认列表${g.error ? " · " + esc(g.error) : ""}</span>`;
      } else {
        badge = `<span class="tag">默认列表</span>`;
        meta = `<span class="muted model-meta">点击「刷新模型」获取该账号真实可用模型</span>`;
      }
      // 默认显示实际调用的模型 ID（等宽字体），切到「名称」后显示上游显示名；
      // 倍率始终拼在右侧、用更淡的灰色与主体区分。复制始终复制 ID。
      const chips = g.models.map((m) => {
        const rate = fmtRate(m.rate);
        const rateHtml = rate
          ? ` <span class="model-rate">(${esc(rate)})</span>` : "";
        const { text, isName } = this.modelLabel(m);
        // 悬停时补齐「另一种写法」，便于对照 ID 与名称
        const alt = isName
          ? `ID：${m.id}`
          : (m.name && m.name !== m.id ? `名称：${m.name}` : "");
        const title = [alt, rate ? `消耗倍率 ${rate}` : "", "点击复制模型 ID"]
          .filter(Boolean).join(" · ");
        const cls = isName ? "model-chip is-name" : "model-chip";
        // catalog 快照里的 m.id 已是「平台/模型」完整调用名（catalog_snapshot
        // 统一加了前缀），这里不能再拼一次 g.platform——否则测试台会发出
        // workbuddy/workbuddy/x，编排层剥掉一层后上游仍收到 workbuddy/x（11102）。
        const modelFull = esc(m.id);
        return `<div class="${cls}" role="button" tabindex="0"
            data-model="${esc(m.id)}" data-model-full="${modelFull}" title="${esc(title)}">
          <span class="model-chip-label">${esc(text)}${rateHtml}</span>
          <span class="model-chip-actions">
            <button type="button" class="icon-btn chip-act" title="复制模型 ID" aria-label="复制模型 ID" data-act="copy">${svgIcon("copy")}</button>
            <button type="button" class="icon-btn chip-act" title="在测试台测试该模型" aria-label="在测试台测试该模型" data-act="test">${svgIcon("play")}</button>
          </span>
        </div>`;
      }).join("");
      return `<div class="model-group">
        <div class="model-group-head">
          ${platformIcon(g.platform)}
          <span class="model-group-name">${esc(g.label)}</span>
          ${badge}
          <span class="muted model-count">${g.models.length} 个</span>
          ${meta}
        </div>
        <div class="model-chips">${chips}</div>
      </div>`;
    }).join("");
    el.querySelectorAll(".model-chip").forEach((c) => {
      const doCopy = () => navigator.clipboard.writeText(c.dataset.model)
        .then(() => toast(`已复制 ${c.dataset.model}`, "ok")).catch(() => toast("复制失败", "err"));
      // 整块点击（含键盘 Enter/空格）复制模型 ID；点内部操作按钮时不触发
      c.onclick = (e) => {
        if (e.target.closest(".model-chip-actions")) return;
        doCopy();
      };
      c.onkeydown = (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        if (e.target.closest(".model-chip-actions")) return;
        e.preventDefault();
        doCopy();
      };
      c.querySelectorAll("[data-act]").forEach((b) => {
        b.onclick = (e) => {
          e.stopPropagation();
          if (b.dataset.act === "test") {
            ProxyPlayground.openWith(c.dataset.modelFull);
          } else {
            doCopy();
          }
        };
      });
    });
  },
  async loadModels(force) {
    const el = document.getElementById("model-catalog");
    if (!el) return;
    this.syncModelMode();   // 回显上次选择的显示模式（纯本地偏好）
    try {
      const res = await api(`/api/proxy/status${force ? "?refresh_models=1" : ""}`);
      this.renderCatalog(res.catalog);
      this.lastStatus = res;
    } catch (e) {
      el.innerHTML = `<div class="muted">${esc(e.message)}</div>`;
    }
  },
  async reloadModels(btn) {
    const el = document.getElementById("model-catalog");
    // 不在反代页（无模型块）时静默跳过，避免误报「模型已刷新」
    if (!el) return;
    el.innerHTML = `<div class="muted"><span class="spinner spinner-sm"></span> 正在拉取上游模型…</div>`;
    if (btn) btn.disabled = true;
    try {
      await this.loadModels(true);
      const groups = (this.lastStatus && this.lastStatus.catalog) || [];
      const bad = groups.filter((g) => g.source === "static");
      const ok = groups.filter((g) => g.source === "dynamic");
      if (bad.length) {
        const names = bad.map((g) => `${g.label}（${g.error || "未知原因"}）`).join("；");
        toast(`部分平台拉取失败：${names}`, "err");
      } else if (ok.length) {
        toast(`已刷新：${ok.map((g) => `${g.label} ${g.models.length} 个`).join("，")}`, "ok");
      }
    }
    catch (e) { toast(e.message, "err"); }
    finally { if (btn) btn.disabled = false; }
  },
_logPage: 1,
	  _logPageSize: 20,
	  async loadLogs() {
	    const body = document.getElementById("proxy-log-body");
	    const pag = document.getElementById("proxy-log-pagination");
	    if (!body) return;
	    try {
	      const res = await api(`/api/proxy/logs?page=${this._logPage}&page_size=${this._logPageSize}`);
	      if (!res.logs.length) {
	        body.innerHTML = `<tr><td colspan="6" class="empty">暂无调用记录</td></tr>`;
	        if (pag) pag.innerHTML = "";
	        return;
	      }
      body.innerHTML = res.logs.map((l) => {
        // 路由来源：入口模型调用才有 route_source；直连有 member_model 但无
        // route_source；老日志两者皆空。latency / speed 是 v1.0.9 历史日志的
        // 来源标注（这两种方式已下线），保留映射以便旧记录仍可读。
        let routeTag = "";
        if (l.route_source === "sticky") {
          routeTag = ` <span class="tag" title="粘性命中：本次会话固定使用该成员">粘性</span>`;
        } else if (l.route_source === "sticky_fallback") {
          routeTag = ` <span class="tag fail" title="粘性回退：命中成员失败后由组内其他成员承接">粘性回退</span>`;
        } else if (l.route_source === "latency") {
          routeTag = ` <span class="tag" title="最小首字节：优先使用首字最快的成员">最快首字</span>`;
        } else if (l.route_source === "latency_fallback") {
          routeTag = ` <span class="tag fail" title="最快成员失败后由其余成员承接">首字回退</span>`;
        } else if (l.route_source === "speed") {
          routeTag = ` <span class="tag" title="最大输出速度：优先使用输出最快的成员">最快输出</span>`;
        } else if (l.route_source === "speed_fallback") {
          routeTag = ` <span class="tag fail" title="最快输出成员失败后由其余成员承接">速度回退</span>`;
        } else if (l.route_source === "circuit_open") {
          routeTag = ` <span class="tag fail" title="入口模型下所有平台账号均不可用，未向上游发送请求">熔断跳过</span>`;
        }
        const memberHtml = l.member_model && l.member_model !== l.model
          ? ` <span class="muted proxy-account-name">→ ${esc(l.member_model)}</span>` : "";
        return `
        <tr>
          <td class="muted">${fmtTime(l.created_at)}</td>
          <td>${esc(l.key_name || "—")}</td>
          <td>${esc(l.model || "—")}${routeTag}${memberHtml}</td>
          <td>${l.platform
            ? `<span class="tag ${l.platform}">${PLATFORM_LABEL[l.platform] || l.platform}</span>${l.account_name ? ` <span class="proxy-account-name muted">${esc(l.account_name)}</span>` : ""}`
            : "—"}</td>
          <td>${l.stream ? "流式" : "非流式"}</td>
          <td>${l.status === "ok"
            ? `<span class="tag ok">成功${l.completion_tokens != null ? ` · ${l.completion_tokens} tok` : ""}</span>`
            : `<span class="tag fail tag-reason" title="${esc(l.error || "")}">失败${l.error ? ` · ${esc(shortText(l.error))}` : ""}</span>`}</td>
        </tr>`;
      }).join("");
	      const totalPages = Math.ceil(res.total / res.page_size) || 1;
	      if (pag) this._renderPagination(pag, res.page, totalPages);
	    } catch (e) { body.innerHTML = `<tr><td colspan="6" class="empty">${esc(e.message)}</td></tr>`; }
	  },
	  _renderPagination(el, cur, total) {
	    if (total <= 1) { el.innerHTML = ""; return; }
	    let html = `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${cur - 1})" ${cur <= 1 ? 'disabled' : ''}>‹ 上一页</button>`;
	    const range = 2;
	    const start = Math.max(1, cur - range);
	    const end = Math.min(total, cur + range);
	    if (start > 1) { html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(1)">1</button>`; if (start > 2) html += `<span class="pagi-ellipsis">…</span>`; }
	    for (let i = start; i <= end; i++) html += `<button class="btn btn-sm ${i === cur ? 'btn-primary' : ''}" onclick="ProxyLogs.goPage(${i})">${i}</button>`;
	    if (end < total) { if (end < total - 1) html += `<span class="pagi-ellipsis">…</span>`; html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${total})">${total}</button>`; }
	    html += `<button class="btn btn-sm" onclick="ProxyLogs.goPage(${cur + 1})" ${cur >= total ? 'disabled' : ''}>下一页 ›</button>`;
	    el.innerHTML = html;
	  },
	  goPage(p) {
	    this._logPage = p;
	    this.loadLogs();
	  },
  async clear() {
    if (!confirm("确定清空全部反代调用日志？")) return;
    try { await api("/api/proxy/logs", { method: "DELETE" }); toast("已清空", "ok"); this.loadLogs(); }
    catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- API 在线测试台 (Playground) ---------- */
const ProxyPlayground = {
  open() {
    this.openWith();
  },
  /** 打开测试台并预选模型。modelFull 为「平台/模型」，与「调用模型」下拉框
      的选项值一致；不传则维持下拉框原有默认项。预选后聚焦提示词输入框，
      方便直接修改后点「发送请求」。弹窗立即显示，鉴权 Key 列表缺失时
      （如聚合路由页没有 Key 表格）先补拉再填充下拉框。 */
  async openWith(modelFull) {
    const modal = document.getElementById("modal-playground");
    if (!modal) return;
    document.getElementById("playground-result").hidden = true;
    modal.hidden = false;
    if (!ApiKeys.list.length) {
      try { await ApiKeys.load(); } catch (e) { /* 拉取失败时 populateKeys 给出提示 */ }
    }
    this.populateKeys();
    this.populateModels();
    if (modelFull) {
      this.selectModel(modelFull);
      const prompt = document.getElementById("playground-prompt");
      if (prompt) prompt.focus();
    }
  },
  /** 在下拉框中选中目标模型；精确值缺失时按「/模型ID」后缀兜底匹配。 */
  selectModel(modelFull) {
    const sel = document.getElementById("playground-model");
    if (!sel) return;
    const opts = Array.from(sel.options);
    if (opts.some((o) => o.value === modelFull)) { sel.value = modelFull; return; }
    const suffix = "/" + String(modelFull).split("/").pop();
    const hit = opts.find((o) => o.value.endsWith(suffix));
    if (hit) sel.value = hit.value;
  },
  close() {
    const modal = document.getElementById("modal-playground");
    if (modal) modal.hidden = true;
  },
  populateKeys() {
    const sel = document.getElementById("playground-key");
    if (!sel) return;
    const keys = (ApiKeys.list || []).filter((k) => k.enabled);
    if (!keys.length) {
      sel.innerHTML = `<option value="">(暂无可用 Key，请先创建并启用 Key)</option>`;
      return;
    }
    sel.innerHTML = keys.map((k) =>
      `<option value="${esc(k.key)}">${esc(k.name)} (${esc(k.key.slice(0, 10))}…)</option>`
    ).join("");
  },
  populateModels() {
    const sel = document.getElementById("playground-model");
    if (!sel) return;
    const cat = (ProxyLogs.lastStatus && ProxyLogs.lastStatus.catalog) || [];
    const options = [];
    cat.forEach((g) => {
      (g.models || []).forEach((m) => {
        // 选项值直接用快照里的完整调用名（已带平台前缀）；展示去掉前缀避免
        // 出现「WorkBuddy / workbuddy/xxx」这种平台名重复。
        const full = String(m.id || "");
        const bare = full.includes("/") ? full.slice(full.indexOf("/") + 1) : full;
        options.push(`<option value="${esc(full)}">${esc(g.label)} / ${esc(bare)}${m.name && m.name !== bare ? ' (' + esc(m.name) + ')' : ''}</option>`);
      });
    });
    if (!options.length) {
      sel.innerHTML = `<option value="workbuddy/glm-5.2">workbuddy/glm-5.2</option><option value="trae/DeepSeek-V4-Pro">trae/DeepSeek-V4-Pro</option>`;
      return;
    }
    sel.innerHTML = options.join("");
  },
  async send() {
    const key = document.getElementById("playground-key").value;
    if (!key) { toast("请先选择或创建有效的 API Key", "err"); return; }
    const model = document.getElementById("playground-model").value;
    const prompt = document.getElementById("playground-prompt").value.trim();
    if (!prompt) { toast("请输入测试提示词", "err"); return; }
    const stream = document.getElementById("playground-stream").checked;

    const resBox = document.getElementById("playground-result");
    const badge = document.getElementById("playground-status-badge");
    const meta = document.getElementById("playground-meta-info");
    const out = document.getElementById("playground-output");
    const sendBtn = document.getElementById("playground-send-btn");

    resBox.hidden = false;
    badge.className = "tag";
    badge.textContent = "请求中…";
    meta.textContent = "";
    out.textContent = "";
    sendBtn.disabled = true;

    const t0 = performance.now();
    try {
      const resp = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${key}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          model,
          messages: [{ role: "user", content: prompt }],
          stream,
        }),
      });

      const elapsed = Math.round(performance.now() - t0);
      if (!resp.ok) {
        const errText = await resp.text();
        badge.className = "tag fail";
        badge.textContent = `${resp.status} ${resp.statusText}`;
        meta.textContent = `耗时 ${elapsed}ms`;
        out.textContent = errText || "请求失败";
        return;
      }

      badge.className = "tag ok";
      badge.textContent = `${resp.status} OK`;
      meta.textContent = `耗时 ${elapsed}ms`;

      if (stream) {
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let fullContent = "";
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() || "";
          for (const line of lines) {
            const tr = line.trim();
            if (!tr || tr.startsWith(":")) continue;
            if (tr === "data: [DONE]") break;
            if (tr.startsWith("data: ")) {
              try {
                const parsed = JSON.parse(tr.slice(6));
                const delta = parsed.choices?.[0]?.delta?.content || "";
                fullContent += delta;
                out.textContent = fullContent;
              } catch (e) {}
            }
          }
        }
        if (!fullContent) out.textContent = "(流式传输完成，未产生文本内容)";
      } else {
        const data = await resp.json();
        const content = data.choices?.[0]?.message?.content || JSON.stringify(data, null, 2);
        out.textContent = content;
        if (data.usage) {
          meta.textContent += ` · 输入: ${data.usage.prompt_tokens || 0} / 输出: ${data.usage.completion_tokens || 0} tokens`;
        }
      }
    } catch (e) {
      badge.className = "tag fail";
      badge.textContent = "网络错误";
      out.textContent = e.message;
    } finally {
      sendBtn.disabled = false;
    }
  },
};

/* ---------- WorkBuddy 国际版全局设置（仅管理员可见/可改） ----------
 * 值存在后端 meta 表，读取按请求实时生效——改完不用重启服务。
 * 候选模型用 datalist 提示（来自后端缓存，不打网络），并标出免费档：
 * 每日活跃模型应保持免费档，否则账号额度耗尽后连每日活跃都跑不动。 */
const WbIntl = {
  async load() {
    if (!document.getElementById("wbintl-daily-model")) return;  // 非管理员页面没有这块
    try {
      this.apply(await api("/api/settings/wbintl"));
    } catch (e) { /* 非管理员或网络抖动：静默，不影响设置页其它块 */ }
  },
  apply(res) {
    if (!res) return;
    document.getElementById("wbintl-daily-model").value = res.daily_model || "";
    document.getElementById("wbintl-daily-web").checked = !!res.daily_web;
    document.getElementById("wbintl-web-timeout").value = res.web_turn_timeout ?? "";
    this.renderModels(res.models || []);
    this.renderStatus(res);
  },
  renderModels(models) {
    const list = document.getElementById("wbintl-model-list");
    if (!list) return;
    list.innerHTML = models.map((m) => {
      const rate = typeof m.rate === "number" ? `x${m.rate.toFixed(2)}` : "";
      const tag = m.rate === 0 ? "免费档" : rate;
      const label = [m.name ? `${m.id}（${m.name}）` : m.id, tag]
        .filter(Boolean).join(" · ");
      return `<option value="${esc(m.id)}">${esc(label)}</option>`;
    }).join("");
  },
  // 哪些项还没被面板覆盖过（仍吃环境变量/内置默认），让管理员一眼看出当前来源
  renderStatus(res) {
    const el = document.getElementById("wbintl-status");
    if (!el) return;
    const ov = res.overridden || {};
    const fromDefault = [];
    if (!ov.daily_model) fromDefault.push("每日活跃模型");
    if (!ov.daily_web) fromDefault.push("网页通道开关");
    if (!ov.web_turn_timeout) fromDefault.push("等待上限");
    el.textContent = fromDefault.length
      ? `未覆盖项仍用环境变量/内置默认：${fromDefault.join("、")}`
      : "三项均由面板设置";
  },
  payload() {
    return {
      wbintl_daily_model: document.getElementById("wbintl-daily-model").value.trim(),
      wbintl_daily_web: document.getElementById("wbintl-daily-web").checked,
      wbintl_web_turn_timeout: document.getElementById("wbintl-web-timeout").value.trim(),
    };
  },
  async save() {
    const btn = document.getElementById("wbintl-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/wbintl", { method: "POST", body: this.payload() });
      this.apply(res);
      toast("国际版设置已保存并立即生效", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },
  async reset() {
    if (!confirm("把国际版三项设置全部恢复为默认值？")) return;
    try {
      this.apply(await api("/api/settings/wbintl/reset", { method: "POST", body: {} }));
      toast("已恢复默认值", "ok");
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 插件自动更新（仅管理员） ----------
 * 两套外部插件系统（Magpie / Agent2Providers WASM）默认全开；后台按间隔检查
 * 市场目录，只更新检测到新版本的已安装插件。开关存 meta，立即生效。
 * 支持「立即检查更新」与最近一轮报告展示（逐插件结果与目录告警）。 */
const PluginAutoUpdate = {
  async load() {
    if (!document.getElementById("plugin-autoupdate-magpie")) return;  // 非管理员页面没有这块
    try {
      this.apply(await api("/api/settings/plugins"));
      await this.loadReport();
    } catch (e) { /* 非管理员或网络抖动：静默 */ }
  },
  apply(res) {
    if (!res) return;
    const values = res.autoupdate || {};
    document.getElementById("plugin-autoupdate-magpie").checked = values.magpie !== false;
    document.getElementById("plugin-autoupdate-wasm").checked = values.wasm !== false;
    this.renderStatus(res);
  },
  renderStatus(res) {
    const el = document.getElementById("plugin-autoupdate-status");
    if (!el) return;
    const values = res.autoupdate || {};
    const overridden = res.overridden || {};
    const state = [
      values.magpie === false ? "Magpie 已关闭" : "Magpie 自动更新",
      values.wasm === false ? "WASM 已关闭" : "WASM 自动更新",
    ];
    const defaults = [];
    if (!overridden.magpie) defaults.push("Magpie");
    if (!overridden.wasm) defaults.push("WASM");
    const interval = Number(res.interval_hours ?? 6);
    const timer = interval <= 0 ? "后台检查已关闭（环境变量）" : `每 ${interval} 小时检查`;
    el.textContent = state.join(" · ") + ` · ${timer}`
      + (defaults.length ? `（${defaults.join("、")}仍用默认开启）` : "");
  },
  async loadReport() {
    const el = document.getElementById("plugin-autoupdate-report");
    if (!el) return;
    try {
      const res = await api("/api/settings/plugins/report");
      this.renderReport(res.report);
    } catch (e) { /* 静默 */ }
  },
  renderReport(report) {
    const el = document.getElementById("plugin-autoupdate-report");
    if (!el) return;
    if (!report || !report.checked_at) { el.textContent = ""; return; }
    const items = report.items || [];
    const parts = [`最近检查 ${fmtTime(report.checked_at)}`];
    if (!items.length) {
      parts.push("（无已安装插件）");
    } else {
      const counts = { updated: 0, failed: 0, skip: 0 };
      for (const item of items) {
        if (item.action === "updated") counts.updated++;
        else if (item.action === "failed") counts.failed++;
        else counts.skip++;
      }
      parts.push(`更新 ${counts.updated} · 失败 ${counts.failed} · 跳过 ${counts.skip}`);
    }
    const warnings = (report.warnings || []).length;
    if (warnings) parts.push(`目录告警 ${warnings} 条`);
    el.textContent = parts.join(" · ");
  },
  async checkNow() {
    const btn = document.getElementById("plugin-autoupdate-check");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/plugins/check", { method: "POST", body: {} });
      this.renderReport(res.report);
      const counts = (res.report.results || []).filter((r) => r.ok).length;
      toast(`检查完成：更新 ${counts} 个插件`, counts ? "ok" : "");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  payload() {
    return {
      magpie: document.getElementById("plugin-autoupdate-magpie").checked,
      wasm: document.getElementById("plugin-autoupdate-wasm").checked,
    };
  },
  async save() {
    const btn = document.getElementById("plugin-autoupdate-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/plugins", { method: "POST", body: this.payload() });
      this.apply(res);
      toast("插件自动更新设置已保存", "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  },
  async reset() {
    if (!confirm("把两套外部插件的自动更新都恢复为默认开启？")) return;
    try {
      const res = await api("/api/settings/plugins/reset", { method: "POST", body: {} });
      this.apply(res);
      toast("已恢复默认：两套插件均自动更新", "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  },
};

/* ---------- 反代冷却消除（仅管理员） ----------
 * 每平台三选一：关闭（默认）/ 无差别消除 / 有余额消除。
 * 平台参与反代的账号「全部冷却」时按所选模式解冷却，
 * 后端在冷却发生的那一刻判定并执行（见 pool.maybe_clear_platform_cooldowns）。 */
const CooldownClear = {
  choices: [],
  async load() {
    const box = document.getElementById("cooldown-platforms");
    if (!box) return;   // 非管理员页面没有这块
    try {
      const res = await api("/api/settings/cooldown");
      this.choices = res.choices || [];
      const modes = res.modes || {};
      const labels = res.mode_labels || { off: "关闭", any: "无差别消除", balance: "有余额消除" };
      box.innerHTML = this.choices.map((c) => {
        const mode = modes[c.id] || "off";
        const opts = Object.entries(labels).map(([v, t]) =>
          `<option value="${esc(v)}" ${v === mode ? "selected" : ""}>${esc(t)}</option>`).join("");
        return `
        <label class="cooldown-mode">
          <span class="cooldown-mode-name">${esc(c.label)}</span>
          <select class="input cooldown-mode-select" data-platform="${esc(c.id)}">${opts}</select>
        </label>`;
      }).join("");
      this.renderStatus(res);
    } catch (e) { /* 非管理员或网络抖动：静默 */ }
  },
  renderStatus(res) {
    const el = document.getElementById("cooldown-status");
    if (!el) return;
    const modes = res.modes || {};
    const on = Object.values(modes).filter((m) => m && m !== "off");
    el.textContent = on.length
      ? `已对 ${on.length} 个平台启用自动解冷却`
      : "当前全部平台关闭（保持既有行为）";
  },
  payload() {
    const box = document.getElementById("cooldown-platforms");
    const out = {};
    box.querySelectorAll("select[data-platform]").forEach((s) => { out[s.dataset.platform] = s.value; });
    return out;
  },
  async save() {
    const btn = document.getElementById("cooldown-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/cooldown", {
        method: "POST", body: { modes: this.payload() },
      });
      this.renderStatus(res);
      toast("冷却消除设置已保存并立即生效", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },
};

/* ---------- WebDAV 数据同步 ----------
 * 后台每 N 分钟自动双向同步账号/分组/自定义提供商；这里负责配置与手动触发。
 * 口令字段永远不回显（后端只回 has_password / has_passphrase），留空 = 保持不变。
 * 同步文件经同步口令做端到端 AES-256-GCM 加密，WebDAV 只见密文。 */
const WebdavSync = {
  state: null,

  async load() {
    if (!document.getElementById("sync-url")) return;   // 非设置页
    try {
      this.state = await api("/api/sync/settings");
      this.render(this.state);
    } catch (e) { /* 未登录/网络抖动：静默 */ }
  },

  render(res) {
    const set = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.value = val ?? "";
    };
    set("sync-url", res.url);
    set("sync-username", res.username);
    set("sync-directory", res.directory);
    set("sync-filename", res.filename || "wc-checkin-sync.json");
    set("sync-interval", res.interval_minutes || 5);
    set("sync-ca-bundle", res.ca_bundle);
    const check = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.checked = !!val;
    };
    check("sync-enabled", res.enabled);
    check("sync-allow-insecure-tls", res.allow_insecure_tls);
    check("sync-allow-plain-http", res.allow_plain_http);
    const auth = document.getElementById("sync-auth-type");
    if (auth) auth.value = res.auth_type || "basic";
    // 口令输入框永远清空（不回显）；用 placeholder 提示「已设置」
    const pwd = document.getElementById("sync-password");
    if (pwd) pwd.placeholder = res.has_password
      ? "密码已设置（留空 = 保持不变）" : "密码（留空 = 不使用认证）";
    const pass = document.getElementById("sync-passphrase");
    if (pass) pass.placeholder = res.has_passphrase
      ? "同步口令已设置（留空 = 保持不变）" : "同步口令（至少 8 位，两台机器必须相同）";
    this.renderStatus(res);
  },

  renderStatus(res, extra) {
    const el = document.getElementById("sync-status");
    if (!el) return;
    // 「撤销上次删除」按钮只在有可回滚快照时出现（含删除的轮次才会存快照）
    const undo = document.getElementById("sync-undo");
    if (undo) undo.hidden = !res.has_snapshot;
    const lines = [];
    if (extra) lines.push(extra);
    if (!res.configured) {
      lines.push("尚未配置：填写地址、账号与同步口令后点「保存同步设置」。");
    } else {
      const parts = [];
      parts.push(res.enabled ? "自动同步已启用" : "自动同步已关闭");
      parts.push(`间隔 ${res.interval_minutes} 分钟`);
      if (res.records) parts.push(`已跟踪 ${res.records} 条记录`);
      if (res.last_ok_at) parts.push(`上次成功 ${fmtDateTime(res.last_ok_at)}`);
      else if (res.last_run_at) parts.push(`上次运行 ${fmtDateTime(res.last_run_at)}`);
      lines.push(parts.join(" · "));
      if (res.last_error) lines.push(`⚠️ 上次错误：${res.last_error}`);
      if (res.configured && !res.has_passphrase) {
        lines.push("⚠️ 尚未设置同步口令——没有它无法加密同步文件。");
      }
    }
    el.hidden = false;
    el.className = "notice " + (res.last_error || (extra && extra.startsWith("⚠️"))
      ? "notice-error" : "notice-info");
    el.textContent = lines.join("\n");
    el.style.whiteSpace = "pre-line";
  },

  payload() {
    const val = (id) => {
      const el = document.getElementById(id);
      return el ? el.value.trim() : "";
    };
    const checked = (id) => {
      const el = document.getElementById(id);
      return !!(el && el.checked);
    };
    const body = {
      url: val("sync-url"),
      username: val("sync-username"),
      directory: val("sync-directory"),
      filename: val("sync-filename"),
      auth_type: val("sync-auth-type") || "basic",
      interval_minutes: parseInt(val("sync-interval"), 10) || 5,
      ca_bundle: val("sync-ca-bundle"),
      enabled: checked("sync-enabled"),
      allow_plain_http: checked("sync-allow-plain-http"),
      allow_insecure_tls: checked("sync-allow-insecure-tls"),
    };
    // 口令留空 = 保持原值，因此不放进请求体（后端只认非空值）
    const pwd = val("sync-password");
    if (pwd) body.password = pwd;
    const pass = val("sync-passphrase");
    if (pass) body.passphrase = pass;
    return body;
  },

  async save() {
    const btn = document.getElementById("sync-save");
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/sync/settings", { method: "POST", body: this.payload() });
      this.state = res;
      this.render(res);
      toast("同步设置已保存", "ok");
    } catch (e) { toast(e.message, "err"); }
    if (btn) btn.disabled = false;
  },

  async test() {
    const btn = document.getElementById("sync-test");
    // 必须先存原文案再覆盖，否则结束时会把「测试中…」当成原文案恢复回去
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 测试中…`; }
    try {
      const res = await api("/api/sync/test", { method: "POST", body: this.payload() });
      const bits = [`✓ 连接成功（${res.tls ? "TLS 加密链路" : "明文链路"}）`];
      bits.push(res.file_exists ? "远端已有同步文件" : "远端尚无同步文件（首次同步将创建）");
      if (res.passphrase_ok === false) bits.push("⚠️ " + (res.warning || "同步口令与远端文件不匹配"));
      this.renderStatus(this.state || {}, bits.join(" · "));
      toast("WebDAV 连接正常", "ok");
    } catch (e) {
      this.renderStatus(this.state || {}, "⚠️ " + e.message);
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async run() {
    const btn = document.getElementById("sync-run");
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 同步中…`; }
    try {
      const res = await api("/api/sync/run", { method: "POST", body: {} });
      const s = res.stats || {};
      const a = res.applied || {};
      const parts = [];
      if (a.accounts_created) parts.push(`新增 ${a.accounts_created} 个账号`);
      if (a.accounts_updated) parts.push(`更新 ${a.accounts_updated} 个账号`);
      if (a.accounts_deleted) parts.push(`删除 ${a.accounts_deleted} 个账号`);
      if (a.groups_created) parts.push(`新增 ${a.groups_created} 个分组`);
      if (a.providers_created) parts.push(`新增 ${a.providers_created} 个提供商`);
      // 智能同步的自愈动作（误清库拉回 / 远端文件回退修复）
      if (s.restored_local) parts.push(`从远端恢复 ${s.restored_local} 条`);
      if (s.healed_remote) parts.push(`修复远端 ${s.healed_remote} 条`);
      if (s.deleted_remote || s.deleted_local) parts.push(`传播删除 ${res.deleted ?? (s.deleted_remote + s.deleted_local)} 条`);
      const msg = parts.length ? parts.join("，") : "两边数据已一致，无需改动";
      this.renderStatus(this.state || {}, `✓ 同步完成：${msg}（共 ${res.records} 条记录）`);
      toast("同步完成", "ok");
      await this.load();
      if (location.pathname === "/dashboard") Tree.load();
    } catch (e) {
      this.renderStatus(this.state || {}, "⚠️ " + e.message);
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async restoreSnapshot() {
    if (!confirm("撤销上一轮含删除的同步？\n\n本地与远端将回滚到删除前的快照，之后新增的内容不受影响。")) return;
    const btn = document.getElementById("sync-undo");
    const old = btn ? btn.innerHTML : "";
    if (btn) { btn.disabled = true; btn.innerHTML = `${svgIcon("refresh")} 撤销中…`; }
    try {
      const res = await api("/api/sync/restore-snapshot", { method: "POST", body: { confirm: true } });
      const n = (res.keys || []).length || (res.applied ? res.applied.accounts_created : 0);
      toast("已撤销上一轮删除", "ok");
      this.renderStatus(this.state || {}, `✓ 已回滚到删除前快照（本轮涉及 ${n} 条删除）`);
      await this.load();
      if (location.pathname === "/dashboard") Tree.load();
    } catch (e) {
      toast(e.message, "err");
    }
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  },

  async reset() {
    if (!confirm("清除本机的 WebDAV 同步配置与同步水位？\n\n远端文件不会被删除（另一台机器可能还在使用）。")) return;
    try {
      await api("/api/sync/reset", { method: "POST", body: { confirm: true } });
      toast("已清除同步配置", "ok");
      await this.load();
    } catch (e) { toast(e.message, "err"); }
  },
};

/* ---------- 页面初始化 ---------- */
const Dashboard = {
  /** 账号管理页：并行加载账号树与顶部额度总览，随后自动查询缺失的额度。 */
  async init() {
    await Promise.all([Tree.load(), Quota.load()]);
    Quota.autoPull();
  },
};

document.addEventListener("DOMContentLoaded", async () => {
  await ensurePlatformMeta();
  // 「?」气泡与额度条共用同一套 tooltip：全站初始化一次，
  // 否则聚合路由页的说明图标点了没反应。
  CreditTooltip.init();
  const path = location.pathname;
  if (path === "/dashboard") Dashboard.init();
  else if (path === "/logs-view") Logs.load();
  else if (path === "/proxy-view") { ApiKeys.load(); ProxyLogs.load(); ProxyLogs.loadModels(); }
  else if (path === "/settings-view") { SettingsTabs.init(); Settings.load(); Users.load(); WbIntl.load(); PluginAutoUpdate.load(); CooldownClear.load(); WebdavSync.load(); }
  else if (path === "/plugins-view") { PluginTabs.init(); PlatformCenter.load(); PluginMarket.load(); WasmPlugins.load(); }

  // 全局快捷键 Ctrl+K / Cmd+K 快速定位搜索框
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      const s = document.getElementById("tree-search") || document.getElementById("model-search-input");
      if (s) {
        e.preventDefault();
        s.focus();
        s.select();
      }
    }
  });
});

// 浏览器从 bfcache 恢复页面时可能还原表单值：市场搜索只是纯前端过滤，
// 清掉它，避免把用户名等自动填充内容带回来。
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  const q = document.getElementById("market-search");
  if (q) q.value = "";
});
