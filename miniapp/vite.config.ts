/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// Same-origin deployment: the built files are served by the backend's
// domain, so the API is called with relative URLs ("/api/v1/...") and no CORS is needed.
// In local development the Vite server proxies /api to the backend on 127.0.0.1:8000.

// Node 25+ ships its own experimental Web Storage (globalThis.localStorage, unusable
// without --localstorage-file). With it, jsdom's window.localStorage is undefined in the
// Vitest workers, so the tests that prove the token is NOT stored could not run. The test
// workers turn Node's copy off; older Node versions do not know (or need) the flag.
const nodeMajor = Number(process.versions.node.split(".")[0]);
const testExecArgv = nodeMajor >= 25 ? ["--no-experimental-webstorage"] : [];

const TELEGRAM_SCRIPT = '<script src="https://telegram.org/js/telegram-web-app.js"></script>';
const APP_ENTRY = "/src/main.tsx";
// Dev server only: whatever the preview page tried, the browser would refuse other origins.
const PREVIEW_CSP =
  "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'";

/**
 * Local preview on made-up data: with VITE_LOCAL_PREVIEW=true the dev server
 * opens `preview/main.tsx` at "/" instead of the app's entry, without Telegram's script, and
 * answers no /api request (they are not proxied either). `apply: "serve"` keeps it out of
 * every build, whatever the variables say; without the flag the plugin does nothing. It is
 * written here because the Docker image builds without the `preview` folder.
 */
function localPreview(): Plugin {
  let on = false;
  return {
    name: "local-preview",
    apply: "serve",
    configResolved(config) {
      on = config.command === "serve" && config.env.DEV === true && config.env.VITE_LOCAL_PREVIEW === "true";
    },
    configureServer(server) {
      if (!on) return;
      server.middlewares.use("/api", (_request, response) => {
        response.statusCode = 503;
        response.end();
      });
    },
    transformIndexHtml: {
      order: "pre",
      handler(html, { path }) {
        if (!on || path !== "/index.html") return html;
        if (!html.includes(TELEGRAM_SCRIPT) || !html.includes(APP_ENTRY)) {
          throw new Error("local-preview: index.html has changed, update the plugin");
        }
        return html
          .replace(TELEGRAM_SCRIPT, `<meta http-equiv="Content-Security-Policy" content="${PREVIEW_CSP}" />`)
          .replace(APP_ENTRY, "/preview/main.tsx");
      },
    },
  };
}

export default defineConfig({
  // Relative asset URLs: the build works under any path the backend mounts it on.
  base: "./",
  plugins: [react(), localPreview()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", changeOrigin: false },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
    // Vitest 4: worker options are top-level (test.poolOptions was removed).
    execArgv: testExecArgv,
  },
});
