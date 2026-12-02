import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { fileURLToPath, URL } from "node:url";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  server: {
    port: 5174,
    proxy: {
      "/ws": { target: "ws://127.0.0.1:8766", ws: true, rewriteWsOrigin: true },
      "/api": { target: "http://127.0.0.1:8766" },
    },
  },
  build: {
    outDir: "dist-bot",
    emptyOutDir: true,
    rollupOptions: {
      input: fileURLToPath(new URL("./bot.html", import.meta.url)),
    },
  },
});
