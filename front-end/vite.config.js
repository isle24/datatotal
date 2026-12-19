import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

export default defineConfig(({ mode }) => ({
  base: mode === "desktop" ? "./" : "/",
  plugins: [vue()],
  build: {
    outDir: mode === "desktop" ? "dist-desktop" : "dist",
    rolldownOptions: {
      input: mode === "desktop" ? "desktop.html" : "index.html",
      output: {
        codeSplitting: {
          groups: [{ name: "chart-renderer", test: /[\\/]node_modules[\\/]zrender[\\/]/ }],
        },
      },
    },
    emptyOutDir: true,
  },
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8088",
    },
  },
}));
