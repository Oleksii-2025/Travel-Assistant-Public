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

  it("makes the train results as tall as the visible screen, never a strip at its foot", () => {
    expect(declarations(".train-results")).toMatchObject({
      "min-height": "calc(var(--app-height, 100vh) - 24px - env(safe-area-inset-top, 0px))",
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

describe("the desktop search card and the photo panel", () => {
  const rules = [...CSS.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((m) => ({ selector: m[1] ?? "", body: m[2] ?? "" }));

  it("keeps the card in its own column: no rule widens it over the photo", () => {
    const card = rules.filter(({ selector }) => /\.route-card(?![\w-])/.test(selector));
    expect(card.length).toBeGreaterThan(0);
    for (const { selector, body } of card) expect(body, selector.trim()).not.toMatch(/margin[\w-]*:[^;]*-\d/);
  });

  it("lets the flight card fill its column, one way and round trip: no auto side margins on desktop", () => {
    // As a grid item (display: contents on .app-main) the card would else shrink to its content.
    const contents = CSS.indexOf("display: contents");
    const fill = CSS.indexOf('.app--photo[data-mode="flights"] .app-main > * {', contents);
    expect(contents).toBeGreaterThan(-1);
    expect(fill).toBeGreaterThan(contents);
    expect(CSS.slice(fill, CSS.indexOf("}", fill))).toMatch(/margin-left:\s*0;\s*margin-right:\s*0;/);
  });

  it("keeps the same gap beside the photo and above the results, at every desktop width", () => {
    const gaps = rules
      .filter(({ selector }) => selector.trim() === ".app.app--photo")
      .flatMap(({ body }) => [...body.matchAll(/column-gap:\s*([^;]+);/g)].map((m) => m[1]));
    expect(gaps).toEqual(["var(--grid-gap)"]);
    const results = rules.filter(({ selector, body }) => /results__area/.test(selector) && /grid-area:\s*results/.test(body));
    expect(results).toHaveLength(1);
    expect(results[0]?.body).toMatch(/margin:\s*var\(--grid-gap\) 0 0;/);
  });

  it("lets the photo end where the card ends, within limits", () => {
    const photo = rules.filter(({ selector }) => selector.trim() === ".photo-hero").map(({ body }) => body);
    expect(photo.filter((body) => /align-self:\s*stretch/.test(body))).toHaveLength(1);
    expect(photo.join()).not.toMatch(/aspect-ratio/);
    expect(photo.filter((body) => /min-height:/.test(body) && /max-height:/.test(body))).toHaveLength(3);
  });

  it("keeps 8 to 12px between the headline and the card at every width", () => {
    const bottoms = rules
      .filter(({ selector }) => selector.trim() === ".app--photo .app-intro")
      .flatMap(({ body }) => [...body.matchAll(/padding:[^;]*?(\d+)px;/g)].map((m) => Number(m[1])));
    expect(bottoms).toHaveLength(2);
    for (const bottom of bottoms) {
      expect(bottom).toBeGreaterThanOrEqual(8);
      expect(bottom).toBeLessThanOrEqual(12);
    }
  });
});

describe("the connection cards of one row", () => {
  it("are equally high, with the SBB button at the foot", () => {
    expect(declarations(".connection-list")["align-items"]).toBe("stretch");
    expect(declarations(".connection")).toMatchObject({ display: "flex", "flex-direction": "column" });
    expect(declarations(".connection__sbb")["margin-top"]).toBe("auto");
  });
});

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

  it("takes background, surfaces and text from the tokens Telegram's theme sets (project decision)", () => {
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
