/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In local development the Vite server proxies /api to the backend on 127.0.0.1:8000.

// Node 25+ ships its own experimental Web Storage (globalThis.localStorage, unusable
// without --localstorage-file). With it, jsdom's window.localStorage is undefined in the
// Vitest workers, so the tests that prove the token is NOT stored could not run. The test
// workers turn Node's copy off; older Node versions do not know (or need) the flag.
const nodeMajor = Number(process.versions.node.split(".")[0]);
const testExecArgv = nodeMajor >= 25 ? ["--no-experimental-webstorage"] : [];

export default defineConfig({
  // Relative asset URLs: the build works under any path the backend mounts it on.
  base: "./",
  plugins: [react()],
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
