import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
import { fileURLToPath, URL } from "node:url";

// 启动/错误页是 Vue3 + TS 的独立小应用；业务页面仍由 Python 后端渲染，
// 因此这里只构建 Tauri 本地前端资源，不参与 Docker 镜像。
export default defineConfig({
  root: fileURLToPath(new URL(".", import.meta.url)),
  plugins: [vue()],
  build: {
    outDir: fileURLToPath(new URL("../tauri-ui", import.meta.url)),
    emptyOutDir: true,
    target: "es2022",
  },
});