import { describe, expect, it } from "vitest";

import { normalizeLanguage, translate } from "./i18n";
import { DEFAULT_LANGUAGE, LANGUAGE_NAMES, LANGUAGES, MESSAGES } from "./messages";

describe("messages", () => {
  it("covers exactly the five project languages", () => {
    expect([...LANGUAGES].sort()).toEqual(["de", "en", "fr", "it", "ru"]);
    expect(Object.keys(MESSAGES).sort()).toEqual([...LANGUAGES].sort());
    expect(Object.keys(LANGUAGE_NAMES).sort()).toEqual([...LANGUAGES].sort());
  });

  it.each(LANGUAGES)("%s has every key with a non-empty text", (language) => {
    const reference = Object.keys(MESSAGES.en).sort();
    expect(Object.keys(MESSAGES[language]).sort()).toEqual(reference);
    for (const [key, text] of Object.entries(MESSAGES[language])) {
      expect(text.trim(), key).not.toBe("");
    }
  });

  it.each(LANGUAGES)("%s keeps the same placeholders as English", (language) => {
    for (const [key, text] of Object.entries(MESSAGES.en)) {
      const placeholders = (s: string) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
      const translated = MESSAGES[language][key as keyof typeof MESSAGES.en];
      expect(placeholders(translated), `${language} ${key}`).toEqual(placeholders(text));
    }
  });

  it("never promises prices or offers", () => {
    for (const language of LANGUAGES) {
      for (const text of Object.values(MESSAGES[language])) {
        expect(text).not.toMatch(/CHF|€|\$|\d+[.,]\d{2}/);
      }
    }
  });
});

describe("normalizeLanguage", () => {
  it.each([
    ["en", "en"],
    ["de", "de"],
    ["de-CH", "de"],
    ["fr_CH", "fr"],
    ["IT", "it"],
    [" ru ", "ru"],
    ["pt-br", null],
    ["es", null],
    ["", null],
    [null, null],
    [undefined, null],
  ])("%s → %s", (code, expected) => {
    expect(normalizeLanguage(code)).toBe(expected);
  });

  it("defaults to English", () => {
    expect(DEFAULT_LANGUAGE).toBe("en");
  });
});

describe("translate", () => {
  it("fills placeholders", () => {
    expect(translate("en", "picker.city_airports", { codes: "CDG, ORY" })).toBe(
      "Airports: CDG, ORY",
    );
    expect(translate("ru", "picker.city_airports", { codes: "CDG" })).toBe("Аэропорты: CDG");
  });

  it("leaves an unknown placeholder visible rather than inventing text", () => {
    expect(translate("en", "picker.city_airports")).toBe("Airports: {codes}");
  });
});
