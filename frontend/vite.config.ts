import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// dev 模式将 /api 代理到 FastAPI 后端;生产构建产物由后端托管,无跨域问题
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: "http://127.0.0.1:8001", ws: true },
    },
  },
});
