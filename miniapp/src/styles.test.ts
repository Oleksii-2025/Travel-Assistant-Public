// @vitest-environment node
/**
 * Static checks of the stylesheet for jsdom does not lay out or resolve CSS
 * variables, so the rules that tie sheets to Telegram's stable viewport height are checked
 * as text. The visual result on iOS / Android is a manual check.
 */

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const CSS = readFileSync(fileURLToPath(new URL("./styles.css", import.meta.url)), "utf-8").replace(
  /\/\*[\s\S]*?\*\//g,
  "",
);

/** The declarations of the single top-level rule with exactly this selector. */
function declarations(selector: string): Record<string, string> {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const matches = [...CSS.matchAll(new RegExp(`(?:^|\\})\\s*${escaped}\\s*\\{([^}]*)\\}`, "g"))];
  expect(matches, `exactly one "${selector}" rule`).toHaveLength(1);
  const result: Record<string, string> = {};
  for (const part of (matches[0]?.[1] ?? "").split(";")) {
    const colon = part.indexOf(":");
    if (colon === -1) continue;
    result[part.slice(0, colon).trim()] = part.slice(colon + 1).trim().replace(/\s+/g, " ");
  }
  return result;
}

describe("sheets and Telegram's stable viewport height", () => {
  it("pins the backdrop to the top with the stable height and a 100vh fallback", () => {
    const backdrop = declarations(".sheet-backdrop");
    expect(backdrop).toMatchObject({
      position: "fixed",
      inset: "0 0 auto",
      height: "var(--app-height, 100vh)",
      display: "flex",
      "align-items": "flex-end",
    });
    expect(backdrop).not.toHaveProperty("bottom");
  });

  it("keeps the sheet scrollable, within the stable height and above the safe area", () => {
    expect(declarations(".sheet")).toMatchObject({
      "max-height": "calc(var(--app-height, 100vh) * 0.9)",
      "overflow-y": "auto",
      padding: "16px 16px calc(16px + env(safe-area-inset-bottom, 0px))",
    });
  });

  it("uses the same variable and fallback for the page height", () => {
    expect(declarations("body")).toMatchObject({ "min-height": "var(--app-height, 100vh)" });
    expect(declarations(".app")).toMatchObject({ "min-height": "var(--app-height, 100vh)" });
  });
});

/** The custom properties declared by the single top-level rule with exactly this selector. */
function tokens(selector: string): Map<string, string> {
  const result = new Map<string, string>();
  for (const [name, value] of Object.entries(declarations(selector))) {
    if (name.startsWith("--")) result.set(name, value);
  }
  return result;
}

describe("the V3 design tokens", () => {
  const light = tokens(":root");
  const dark = tokens(':root[data-theme="dark"]');

  it("defines every token the stylesheet uses", () => {
    const used = new Set([...CSS.matchAll(/var\((--[\w-]+)/g)].map((m) => m[1] ?? ""));
    // --app-height is set by telegram/webapp.ts and always used with a fallback.
    used.delete("--app-height");
    for (const name of used) expect(light.has(name), name).toBe(true);
  });

  it("only overrides in the dark theme what the light theme defines", () => {
    for (const name of dark.keys()) expect(light.has(name), name).toBe(true);
  });

  it("gives the night palette its own accents, lines and shadows", () => {
    for (const name of ["--ta-primary", "--ta-hint", "--ta-line", "--ta-sky-100", "--ta-danger", "--ta-shadow-card"]) {
      expect(dark.get(name), name).toBeDefined();
      expect(dark.get(name), name).not.toBe(light.get(name));
    }
  });

  it("takes background, surfaces and text from the tokens Telegram's theme sets", () => {
    expect(Object.fromEntries([...light].filter(([name]) => /^--ta-(bg|surface|surface-2|text|text-2)$/.test(name)))).toEqual({
      "--ta-bg": "var(--bg)",
      "--ta-surface": "var(--surface)",
      "--ta-surface-2": "var(--surface-muted)",
      "--ta-text": "var(--text)",
      "--ta-text-2": "var(--text-muted)",
    });
    for (const name of ["--ta-bg", "--ta-surface", "--ta-surface-2", "--ta-text", "--ta-text-2"]) {
      expect(dark.has(name), name).toBe(false);
    }
  });

  it("keeps type sizes in rem, so the user's text size applies", () => {
    for (const [name, value] of light) {
      if (name.startsWith("--ta-type-")) expect(value, name).toMatch(/^\d+(\.\d+)?rem$/);
    }
  });
});

describe("the stylesheet in Telegram's WebView and under the CSP", () => {
  it("loads nothing: no url(), no @import, no addresses", () => {
    expect(CSS).not.toMatch(/url\(|@import|https?:/i);
  });

  it("avoids color-mix(), which older WebViews lack", () => {
    expect(CSS).not.toMatch(/color-mix\(/);
  });

  it("keeps the hover of the V3 classes to devices that can hover", () => {
    const outside = CSS.replace(/@media \(hover: hover\)\s*\{(?:[^{}]*\{[^}]*\})*\s*\}/g, "");
    expect(outside).not.toMatch(/\.ta-[\w-]+[^{,]*:hover/);
  });

  it("keeps the V3 classes apart from the current ones", () => {
    const names = new Set([...CSS.matchAll(/\.(ta-[\w-]+)/g)].map((m) => m[1] ?? ""));
    expect(names.size).toBeGreaterThan(0);
    for (const name of names) expect(name).toMatch(/^ta-[a-z]+(-[a-z0-9]+)*(__[a-z]+(-[a-z]+)*)?(--[a-z]+)?$/);
  });
});
