// @vitest-environment node
/**
 * Static checks of miniapp/index.html: users can zoom, and the page stays
 * compatible with the CSP `script-src 'self' https://telegram.org; style-src 'self'`
 * (no inline scripts, styles or event handlers).
 */

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const HTML = readFileSync(fileURLToPath(new URL("../index.html", import.meta.url)), "utf-8");
const TELEGRAM_SCRIPT = "https://telegram.org/js/telegram-web-app.js";

function viewportContent(): string[] {
  const match = /<meta\s+name="viewport"\s+content="([^"]*)"/i.exec(HTML);
  expect(match).not.toBeNull();
  return (match?.[1] ?? "").split(",").map((part) => part.trim().toLowerCase());
}

describe("index.html", () => {
  it("lets users zoom (no maximum-scale, no user-scalable=no)", () => {
    const content = viewportContent();
    expect(content.some((part) => part.startsWith("maximum-scale"))).toBe(false);
    expect(content.some((part) => part.startsWith("user-scalable"))).toBe(false);
  });

  it("keeps the device width, initial scale and safe-area layout", () => {
    expect(viewportContent()).toEqual(
      expect.arrayContaining(["width=device-width", "initial-scale=1", "viewport-fit=cover"]),
    );
  });

  it("loads the official Telegram script in <head> before any other script", () => {
    const head = /<head>([\s\S]*?)<\/head>/i.exec(HTML)?.[1] ?? "";
    const scripts = [...HTML.matchAll(/<script\b[^>]*>/gi)].map((m) => m[0]);
    expect(head).toContain(`<script src="${TELEGRAM_SCRIPT}"></script>`);
    expect(scripts[0]).toContain(TELEGRAM_SCRIPT);
  });

  it("has no inline scripts, styles or event handler attributes", () => {
    for (const match of HTML.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
      expect(match[1]).toMatch(/\bsrc="/);
      expect(match[2]?.trim()).toBe("");
    }
    expect(HTML).not.toMatch(/<style\b/i);
    expect(HTML).not.toMatch(/\sstyle\s*=/i);
    expect(HTML).not.toMatch(/\son[a-z]+\s*=/i);
  });
});
