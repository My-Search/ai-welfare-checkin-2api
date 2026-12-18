// 一次性代码生成：从旧前端抽取图标字典与 _icons.html 中的描边图标，输出 TypeScript 模块。
// 用法：node scripts/extract-icons.mjs  （在 frontend/ 目录下执行）
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..", "..");

const core = fs.readFileSync(path.join(root, "static", "app-core.js"), "utf8");
const iconsStart = core.indexOf("const ICONS = {");
const iconsEnd = core.indexOf("/* 填充风格图标");
const fillStart = core.indexOf("const FILL_ICONS = {");
const fillEnd = core.indexOf("/** 生成内联 SVG 图标 HTML */");
if ([iconsStart, iconsEnd, fillStart, fillEnd].some((i) => i < 0)) throw new Error("无法定位图标字典");

const sandbox = {};
vm.runInNewContext(
  core.slice(iconsStart, iconsEnd) + "\n" + core.slice(fillStart, fillEnd) +
    "\nthis.__out = { ICONS, FILL_ICONS };",
  sandbox,
);
const { ICONS, FILL_ICONS } = sandbox.__out;

// 解析 _icons.html：{%- if name == 'xxx' -%} ... {%- elif name == ... -%} ... {%- endif -%}
const macro = fs.readFileSync(path.join(root, "templates", "_icons.html"), "utf8");
const stroke = { ...ICONS };
const re = /\{%-\s*(?:if|elif)\s+name\s*(?:==|in)\s*'([\w-]+)'\s*-%\}([\s\S]*?)(?=\{%-\s*(?:elif|endif))/g;
for (const m of macro.matchAll(re)) {
  const name = m[1];
  const body = m[2].trim();
  if (name === "brand-logo") continue;
  if (body && !stroke[name]) stroke[name] = body;
}
const brand = /\{%-\s*if name == 'brand-logo'[\s\S]*?<path d="([^"]+)"/.exec(macro)?.[1] || "";

const out = `/* 由 scripts/extract-icons.mjs 从旧静态资源自动生成；新增图标请改此文件或重新运行脚本。 */
export const STROKE_ICONS: Record<string, string> = ${JSON.stringify(stroke, null, 2)};

export const FILL_ICONS: Record<string, { viewBox: string; body: string }> = ${JSON.stringify(FILL_ICONS, null, 2)};

export const BRAND_LOGO_PATH = ${JSON.stringify(brand)};
`;
fs.writeFileSync(path.join(here, "..", "src", "components", "common", "icons.ts"), out);
console.log("stroke icons:", Object.keys(stroke).length, "fill icons:", Object.keys(FILL_ICONS).length);