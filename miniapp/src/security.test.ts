// @vitest-environment node
/**
 * Static guard over the application sources (tests excluded): the session token and
 * initData stay in memory and never reach a log.
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const SRC = fileURLToPath(new URL(".", import.meta.url));

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "test" ? [] : sources(path);
    const isSource = /\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name);
    return isSource ? [path] : [];
  });
}

const FILES = sources(SRC);

/** The code of a file without comments (comments may name what the code must not use). */
function code(file: string): string {
  return readFileSync(file, "utf-8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:"'`])\/\/.*$/gm, "$1");
}

describe("application sources", () => {
  it("are found", () => {
    expect(FILES.map((f) => relative(SRC, f).replaceAll("\\", "/"))).toContain("api/client.ts");
  });

  it.each([
    ["localStorage", /\blocalStorage\b/],
    ["sessionStorage", /\bsessionStorage\b/],
    ["indexedDB", /\bindexedDB\b/],
    ["document.cookie", /document\.cookie/],
    ["CloudStorage", /CloudStorage/],
    ["console", /\bconsole\./],
  ])("never use %s", (_name, pattern) => {
    const offenders = FILES.filter((file) => pattern.test(code(file)));
    expect(offenders.map((f) => relative(SRC, f))).toEqual([]);
  });

  it("ignores comments but still sees code", () => {
    expect(code(join(SRC, "api", "session.ts"))).not.toMatch(/localStorage/);
    expect(readFileSync(join(SRC, "api", "session.ts"), "utf-8")).toMatch(/localStorage/);
    expect(code(join(SRC, "api", "client.ts"))).toContain("fetchImpl(");
  });

  it("send the token only in the Authorization header", () => {
    const client = code(join(SRC, "api", "client.ts"));
    expect(client).toContain("Authorization: `Bearer ${bearer}`");
    expect(client).not.toMatch(/params\.set\(["'](token|access_token|init_data)["']/);
  });
});
