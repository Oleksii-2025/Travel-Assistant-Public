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
