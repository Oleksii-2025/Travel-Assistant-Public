// @vitest-environment node
/**
 * The local preview stays on the dev server: without the flag the page is the real app with
 * the real sign-in, and no build contains it, whatever the environment says.
 */
import { readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, describe, expect, it, vi } from "vitest";
import { build, createServer } from "vite";

const ROOT = fileURLToPath(new URL("..", import.meta.url));
const HTML = readFileSync(join(ROOT, "index.html"), "utf-8");
const TELEGRAM = "https://telegram.org/js/telegram-web-app.js";

afterEach(() => vi.unstubAllEnvs());

/** Each of these tests starts a real Vite dev server: more than the default five seconds on a
 * busy machine. */
const DEV_SERVER_TIMEOUT = 30_000;

/** What the dev server makes of index.html, and its answer to an API request: 503, or null
 * if it passes the request on (to the proxy). No port of the dev server is opened. */
async function served(mode = "development"): Promise<{ html: string; api: number | null }> {
  const server = await createServer({
    root: ROOT, mode, logLevel: "silent", appType: "custom", cacheDir: join(tmpdir(), "travel-assistant-preview-test"),
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, ws: false, watch: null },
  });
  try {
    const first = server.middlewares.stack.find((layer) => layer.route === "/api");
    let api: number | null = null;
    if (first !== undefined) {
      const response = { statusCode: 200, end: () => undefined };
      (first.handle as (request: unknown, response: unknown) => void)({ url: "/v1/me" }, response);
      api = response.statusCode;
    }
    return { html: await server.transformIndexHtml("/index.html", HTML), api };
  } finally {
    await server.close();
  }
}

describe("the dev server", () => {
  it.each([undefined, "", "false", "1", "TRUE"])("opens the real app with the flag %j", async (flag) => {
    vi.stubEnv("VITE_LOCAL_PREVIEW", flag);
    const { html, api } = await served();
    expect(api).toBeNull();
    expect(html).toContain("/src/main.tsx");
    expect(html).toContain(TELEGRAM);
    expect(html).not.toContain("/preview/");
  }, DEV_SERVER_TIMEOUT);

  it("opens the preview with the flag, without Telegram's script or other hosts", async () => {
    vi.stubEnv("VITE_LOCAL_PREVIEW", "true");
    const { html, api } = await served();
    expect(api).toBe(503);
    expect(html).toContain("/preview/main.tsx");
    expect(html).not.toContain("/src/main.tsx");
    expect(html).not.toContain("https://");
    expect(html).toContain("connect-src 'self'\"");
  }, DEV_SERVER_TIMEOUT);

  it("opens the real app when it runs as production, even with the flag", async () => {
    vi.stubEnv("VITE_LOCAL_PREVIEW", "true");
    vi.stubEnv("NODE_ENV", "production");
    const { html, api } = await served("production");
    expect(api).toBeNull();
    expect(html).toContain("/src/main.tsx");
    expect(html).not.toContain("/preview/");
  }, DEV_SERVER_TIMEOUT);
});

describe("a build", () => {
  // The second one is the worst case: import.meta.env.DEV is true in it.
  it.each([
    ["production", "production"],
    ["development", "development"],
  ])("with NODE_ENV=%s and the flag on contains no preview", async (nodeEnv, mode) => {
    vi.stubEnv("VITE_LOCAL_PREVIEW", "true");
    vi.stubEnv("NODE_ENV", nodeEnv);
    const result = await build({ root: ROOT, mode, logLevel: "silent", build: { write: false } });
    const { output } = (Array.isArray(result) ? result[0] : result) as {
      output: { fileName: string; code?: string; source?: string | Uint8Array; moduleIds?: string[] }[];
    };
    const modules = output.flatMap((file) => file.moduleIds ?? []).map((id) => id.replaceAll("\\", "/"));
    expect(modules.some((id) => id.endsWith("/src/main.tsx"))).toBe(true);
    expect(modules.filter((id) => /\/miniapp\/preview\/|\/src\/test\//.test(id))).toEqual([]);
    const text = output.map((file) => file.code ?? (typeof file.source === "string" ? file.source : "")).join("\n");
    expect(text).toContain(TELEGRAM);
    expect(text).not.toMatch(/LOCAL PREVIEW|local-preview|preview\.invalid|preview-token|demo data/);
  }, 60_000);
});

it("the app's sources never refer to the preview", () => {
  const files = readdirSync(join(ROOT, "src"), { recursive: true, encoding: "utf-8" }).filter((name) => /\.tsx?$/.test(name));
  expect(files.length).toBeGreaterThan(20);
  for (const name of files) {
    expect(readFileSync(join(ROOT, "src", name), "utf-8"), name).not.toMatch(/VITE_LOCAL_PREVIEW|\/preview\//);
  }
});
