import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

// 开发时把接口与静态资源代理到本地 FastAPI；生产构建由后端直接托管 dist/。
export default defineConfig({
  // 生产构建由后端挂载在 /app-assets（与 app/spa.py 的 ASSETS_DIR 一致），
  // 避免与后端仍在提供的 /static（style.css、平台 logo、插件图标）冲突。
  base: "/app-assets/",
  plugins: [vue()],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    target: "es2022",
    sourcemap: false,
    chunkSizeWarningLimit: 800,
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/v1": "http://127.0.0.1:8000",
      "/static": "http://127.0.0.1:8000",
      "/login": "http://127.0.0.1:8000",
      "/setup": "http://127.0.0.1:8000",
      "/logout": "http://127.0.0.1:8000",
    },
  },
});