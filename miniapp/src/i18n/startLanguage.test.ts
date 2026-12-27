import { describe, expect, it } from "vitest";

import type { TelegramWebApp } from "../telegram/webapp";
import { startLanguage } from "./startLanguage";

const telegram = (code?: string) =>
  ({ initData: "signed", initDataUnsafe: { user: { id: 1, language_code: code } } }) as TelegramWebApp;

describe("startLanguage", () => {
  it.each([
    ["ru", "ru"],
    ["ru-RU", "ru"],
    ["de-CH", "de"],
    ["fr-CH", "fr"],
    ["it-CH", "it"],
    ["en-US", "en"],
    ["pt-BR", "en"],
    ["", "en"],
    [undefined, "en"],
  ])("Telegram %s → %s, whatever the browser says", (code, expected) => {
    expect(startLanguage(telegram(code), ["ru-RU", "fr"])).toBe(expected);
  });

  it("Telegram without user data → English", () => {
    expect(startLanguage({ initData: "signed" } as TelegramWebApp, ["ru"])).toBe("en");
  });

  it.each([
    [["ru-RU", "ru"], "ru"],
    [["de-CH", "en"], "de"],
    [["fr-CH"], "fr"],
    [["it-CH"], "it"],
    [["en-US"], "en"],
    [["es-ES", "it"], "it"],
    [["es-ES"], "en"],
    [[], "en"],
  ])("website, browser %j → %s", (languages, expected) => {
    expect(startLanguage(null, languages)).toBe(expected);
    // telegram-web-app.js also loads in a browser, with an empty initData.
    expect(startLanguage({ initData: "" } as TelegramWebApp, languages)).toBe(expected);
  });
});
