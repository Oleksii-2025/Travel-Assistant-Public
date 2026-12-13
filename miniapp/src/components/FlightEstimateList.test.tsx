import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { FlightEstimates } from "../api/types";
import { I18nProvider } from "../i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "../i18n/messages";
import { FlightEstimateList } from "./FlightEstimateList";

const RESULT: FlightEstimates = {
  price_kind: "cached_estimate",
  currency: "CHF",
  selected_date: "2027-02-14",
  unsupported_reason: null,
  selected: { depart_date: "2027-02-14", amount: "1234.5", number_of_changes: 0 },
  // Out of order on purpose: the list sorts them itself.
  other_dates: [
    { depart_date: "2027-02-20", amount: "10000", number_of_changes: 2 },
    { depart_date: "2027-02-03", amount: "59", number_of_changes: null },
  ],
};

function show(result: FlightEstimates, language: Language = "en") {
  return render(
    <I18nProvider initialLanguage={language}>
      <FlightEstimateList result={result} />
    </I18nProvider>,
  );
}

const CONNECTIONS: Record<Language, Record<0 | 1 | 2 | 5 | 21 | "null", string>> = {
  en: { 0: "Direct", 1: "1 connection", 2: "2 connections", 5: "5 connections", 21: "21 connections", null: "Connections: not specified" },
  de: { 0: "Direkt", 1: "1 Umstieg", 2: "2 Umstiege", 5: "5 Umstiege", 21: "21 Umstiege", null: "Umstiege: nicht angegeben" },
  fr: { 0: "Direct", 1: "1 correspondance", 2: "2 correspondances", 5: "5 correspondances", 21: "21 correspondances", null: "Correspondances : non précisé" },
  it: { 0: "Diretto", 1: "1 coincidenza", 2: "2 coincidenze", 5: "5 coincidenze", 21: "21 coincidenze", null: "Coincidenze: non indicato" },
  ru: { 0: "Без пересадок", 1: "1 пересадка", 2: "2 пересадки", 5: "5 пересадок", 21: "21 пересадка", null: "Пересадки: не указано" },
};

const plain = (text: string | null) => (text ?? "").replace(/[\u00a0\u202f]/g, " ");

describe("FlightEstimateList", () => {
  it("sorts the other dates itself, ascending", () => {
    show(RESULT);
    const others = screen.getByRole("region", { name: "Other dates this month" });
    expect(within(others).getAllByRole("listitem").map((item) => plain(item.textContent))).toEqual([
      "Wed, 3 Feb 2027CHF 59.00Connections: not specified",
      "Sat, 20 Feb 2027CHF 10,000.002 connections",
    ]);
  });

  it("keeps the chosen day apart from the other days", () => {
    show(RESULT);
    const selected = screen.getByRole("region", { name: "Your departure date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027CHF 1,234.50Direct");
    expect(plain(selected.textContent)).not.toContain("59.00");
  });

  it("without other dates shows no other-dates block", () => {
    show({ ...RESULT, other_dates: [] });
    expect(screen.queryByRole("region", { name: "Other dates this month" })).not.toBeInTheDocument();
    expect(screen.getByRole("note")).toBeInTheDocument();
  });

  it.each(LANGUAGES)("%s: the notices, local amounts, no promise of an offer", (language) => {
    show(RESULT, language);
    const t = MESSAGES[language];
    expect(screen.getByText(t["flights.notice"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.passengers_note"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.none"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.unknown"])).toBeInTheDocument();
    expect(screen.getByText(CONNECTIONS[language][2])).toBeInTheDocument();
    expect(document.body.textContent).toMatch(/CHF/);
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("an empty answer in every language: no amounts, no notice", () => {
    for (const language of LANGUAGES) {
      const view = show({ ...RESULT, selected: null, other_dates: [] }, language);
      expect(screen.getByText(MESSAGES[language]["flights.empty"])).toBeInTheDocument();
      expect(document.body.textContent).not.toMatch(/CHF/);
      expect(screen.queryByRole("note")).not.toBeInTheDocument();
      view.unmount();
    }
  });
});

describe("flight texts", () => {
  /** What the texts must never suggest: a live, current, lowest or guaranteed price, a
   * "from X" price, a ticket price, a per-person or total price, or that no flights exist. */
  const FORBIDDEN: Record<Language, RegExp> = {
    en: /live price|current price|lowest price|cheapest|best price|guaranteed price|from \d|ticket price|price per person|no flights/i,
    fr: /prix en direct|prix actuel|prix le plus bas|meilleur prix|prix garanti|à partir de \d|prix du billet|prix par personne|aucun vol/i,
    de: /Live-Preis|aktueller Preis|günstigste|bester Preis|garantierter Preis|ab \d|Ticketpreis|Preis pro Person|keine Flüge/i,
    it: /prezzo in tempo reale|prezzo attuale|prezzo più basso|miglior prezzo|prezzo garantito|da \d|prezzo del biglietto|prezzo a persona|nessun volo/i,
    ru: /актуальн[а-яё]* (?:цен|стоимост)|живая цена|самая низкая|лучшая цена|гарантированн[а-я]* цен|от \d|стоимость билета|цена на человека|итоговая цена|рейсов нет|нет рейсов|нет билетов|самол[её]ты не летают/i,
  };

  it.each(LANGUAGES)("%s: no promise of a current, lowest or guaranteed price", (language) => {
    for (const [key, text] of Object.entries(MESSAGES[language])) {
      if (!key.startsWith("flights.")) continue;
      expect(text, `${language} ${key}`).not.toMatch(FORBIDDEN[language]);
    }
  });

  const NOTE: Record<Language, { says: RegExp; never: RegExp }> = {
    en: { says: /basis of this amount is unknown.*cached observation, not a current offer/, never: /per passenger|per person|total|tax|baggage|luggage/i },
    fr: { says: /base de ce montant n’est pas connue.*observation en cache, et non d’une offre actuelle/, never: /par passager|par personne|total|taxe|bagage/i },
    de: { says: /Grundlage dieses Betrags ist nicht bekannt.*zwischengespeicherte Beobachtung, nicht um ein aktuelles Angebot/, never: /pro Person|pro Reisend|gesamt|Steuer|Gebühr|Gepäck/i },
    it: { says: /base di questo importo non è nota.*osservazione in cache, non di un’offerta attuale/, never: /per passeggero|a persona|totale|tass|bagagl/i },
    ru: { says: /Основа указанной суммы неизвестна.*кэшированное наблюдение, а не актуальное предложение/, never: /на пассажира|на человека|общ[а-яё]* сумм|итог|налог|сбор|багаж/i },
  };

  it.each(LANGUAGES)("%s: the passengers note says the basis is unknown and nothing more", (language) => {
    const text = MESSAGES[language]["flights.passengers_note"];
    expect(text).toMatch(NOTE[language].says);
    expect(text).not.toMatch(NOTE[language].never);
  });
});

describe("connections", () => {
  const COUNTS = [0, 1, 2, 5, 21, null] as const;

  it.each(LANGUAGES)("%s: direct, the plural forms and 'not specified'", (language) => {
    // One other day per count, in date order, so each line belongs to its count.
    const days = COUNTS.map((count, index) => ({
      depart_date: `2027-02-${String(index + 1).padStart(2, "0")}`,
      amount: "64.5",
      number_of_changes: count,
    }));
    show({ ...RESULT, selected: null, other_dates: days }, language);
    const others = screen.getAllByRole("listitem");
    expect(others).toHaveLength(COUNTS.length);
    COUNTS.forEach((count, index) => {
      const meta = others[index]?.querySelector(".flight-estimate__meta");
      expect(meta?.textContent, `${language} ${String(count)}`).toBe(CONNECTIONS[language][count ?? "null"]);
    });
  });

  it.each(LANGUAGES)("%s: no 'stops', 'stopovers' or 'non-stop' for connections", (language) => {
    const texts = ["flights.changes", "flights.changes.one", "flights.changes.few", "flights.changes.many", "flights.changes.none", "flights.changes.unknown"] as const;
    for (const key of texts) {
      expect(MESSAGES[language][key], `${language} ${key}`).not.toMatch(/stop|escale|scal[oi]|Zwischenlandung|посадк|посадок|Direktflug/i);
    }
  });

  it("shows the backend's number as it is", () => {
    show({ ...RESULT, selected: { ...RESULT.selected!, number_of_changes: 12 }, other_dates: [] }, "en");
    expect(screen.getByText("12 connections")).toBeInTheDocument();
  });
});
