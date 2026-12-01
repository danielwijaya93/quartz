import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { execSync } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath, URL } from "node:url";

/**
 * Build a map from every exported `lucide-react` icon symbol (including aliases
 * like `AlertCircle` -> `circle-alert.js`) to its icon module filename, then
 * collect every icon statically imported anywhere in `src/`.
 */
function collectStaticLucideIcons(srcDir: string, lucideBarrelPath: string): Set<string> {
  const symbolToFile = new Map<string, string>();
  const barrel = readFileSync(lucideBarrelPath, "utf8");
  for (const m of barrel.matchAll(/export\s*\{([^}]+)\}\s*from\s*['"]\.\/icons\/([^'"]+)['"]/g)) {
    const file = m[2];
    if (!file) continue;
    for (const spec of (m[1] ?? "").split(",")) {
      const alias = spec.trim().split(/\s+as\s+/)[1]?.trim();
      if (alias) symbolToFile.set(alias, file);
    }
  }

  const icons = new Set<string>(["index.js"]);
  const walk = (dir: string): void => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (/\.(ts|tsx)$/.test(entry.name) && !entry.name.includes(".test.")) {
        const src = readFileSync(full, "utf8");
        for (const match of src.matchAll(/import\s*\{([^}]+)\}\s*from\s*["']lucide-react["']/gs)) {
          for (const part of (match[1] ?? "").split(",")) {
            const raw = part.replace(/\btype\b/g, "").trim().split(/\s+as\s+/)[0]?.trim();
            if (!raw) continue;
            const resolved = symbolToFile.get(raw);
            if (resolved) icons.add(resolved);
          }
        }
      }
    }
  };
  walk(srcDir);
  return icons;
}

const staticLucideIcons = collectStaticLucideIcons(
  fileURLToPath(new URL("./src", import.meta.url)),
  fileURLToPath(new URL("./node_modules/lucide-react/dist/esm/lucide-react.js", import.meta.url)),
);

const pkg = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8")) as { version?: string };
const appVersion = pkg.version ?? "0.1.0";
let appBuild = "dev";
try {
  appBuild = execSync("git rev-list --count HEAD", { stdio: ["ignore", "pipe", "ignore"] }).toString().trim() || "dev";
} catch {
  /* Not a git checkout. */
}

/**
 * Static SPA build. `quartz web` serves `dist/` from the Python server, so there
 * is no SSR, no server runtime and no Node process in production.
 *
 * The dev server proxies `/ws` to the mock so `npm run dev` exercises the same
 * URL the shipped app uses (same-origin WebSocket, no CORS).
 */
export default defineConfig({
  define: {
    "import.meta.env.VITE_APP_VERSION": JSON.stringify(appVersion),
    "import.meta.env.VITE_APP_BUILD": JSON.stringify(appBuild),
  },
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  server: {
    port: 5173,
    proxy: {
      "/ws": { target: "ws://127.0.0.1:8765", ws: true, rewriteWsOrigin: true },
      "/api": { target: "http://127.0.0.1:8765" },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: process.env.VITE_SOURCEMAP === "true",
    rollupOptions: {
      output: {
        /**
         * Split `highlight.js` into its own cacheable chunk, collapse the ~1,550
         * dynamic-only Lucide icons from `@openuidev/react-ui` into one lazy
         * `openui-icons` chunk (keeping statically imported app icons out of it),
         * and let Rollup's graph-based splitting keep OpenUI's heavy transitive
         * dependencies inside the lazy `OpenUISurface` chunk.
         */
        manualChunks: (id: string) => {
          if (id.includes("commonjsHelpers")) {
            return "commonjs";
          }
          if (id.includes("node_modules/highlight.js")) {
            return "highlight";
          }
          if (id.includes("node_modules/lucide-react/dist/esm/icons/")) {
            const file = id.slice(id.lastIndexOf("/") + 1);
            if (!staticLucideIcons.has(file)) {
              return "openui-icons";
            }
          }
          if (
            id.includes("node_modules/lucide-react/dist/esm/createLucideIcon") ||
            id.includes("node_modules/lucide-react/dist/esm/Icon") ||
            id.includes("node_modules/lucide-react/dist/esm/defaultAttributes") ||
            id.includes("node_modules/lucide-react/dist/esm/shared/")
          ) {
            // Keep the ~2 KB createLucideIcon runtime out of lazy `openui-icons`.
            return "react-vendor";
          }
          if (
            id.includes("node_modules/react/") ||
            id.includes("node_modules/react-dom/") ||
            id.includes("node_modules/scheduler/")
          ) {
            return "react-vendor";
          }
          return undefined;
        },
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./vitest.setup.ts"],
    css: false,
    include: ["src/**/*.test.{ts,tsx}", "mock/**/*.test.{ts,tsx}"],
  },
});
