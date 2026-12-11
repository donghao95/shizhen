import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

// 生产部署形态：构建产物直接输出到 src/shizhen/static/，
// 由 FastAPI 从 /static 直出；index.html 位于站点根（/），
// 因此资源引用必须是 static/assets/...（postbuild.mjs 负责改写 base）。
// api.py 在网关前缀模式下会给 index.html 注入 <base href="/app/shizhen/">，
// 相对路径的 static/、api/ 都会正确解析到前缀根。
export default defineConfig({
  plugins: [vue()],
  base: "./",
  build: {
    outDir: "../src/shizhen/static",
    emptyOutDir: true,
    assetsDir: "assets",
    target: "es2020",
    modulePreload: { polyfill: false },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8858",
        changeOrigin: true,
      },
    },
  },
});
