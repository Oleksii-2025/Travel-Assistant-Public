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

/** The same answer with every amount hidden by the backend. */
const HIDDEN: FlightEstimates = {
  ...RESULT,
  selected: { ...RESULT.selected!, amount: null },
  other_dates: RESULT.other_dates.map((day) => ({ ...day, amount: null })),
};

describe("hidden amounts (amount: null)", () => {
  it.each(LANGUAGES)("%s: dates and connections stay, no amount, no CHF, one neutral note", (language) => {
    show(HIDDEN, language);
    const t = MESSAGES[language];
    const text = document.body.textContent ?? "";
    expect(text).not.toMatch(/CHF|\d[.,’\u00a0\u202f]?\d{3}[.,]\d{2}|1234|10000|59\b|\b0[.,]00\b/);
    expect(document.querySelector(".flight-estimate__amount")).toBeNull();
    expect(screen.getByRole("note")).toHaveTextContent(t["flights.amounts_hidden"]);
    expect(screen.queryByText(t["flights.notice"])).not.toBeInTheDocument();
    expect(screen.queryByText(t["flights.passengers_note"])).not.toBeInTheDocument();
    expect(screen.queryByText(t["flights.other_dates.note"])).not.toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.none"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.unknown"])).toBeInTheDocument();
  });

  it("keeps the chosen day and every other date in order", () => {
    show(HIDDEN);
    const selected = screen.getByRole("region", { name: "Your departure date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027Direct");
    const others = screen.getByRole("region", { name: "Other dates this month" });
    expect(within(others).getAllByRole("listitem").map((item) => plain(item.textContent))).toEqual([
      "Wed, 3 Feb 2027Connections: not specified",
      "Sat, 20 Feb 20272 connections",
    ]);
    expect(plain(document.querySelector(".flight-estimates__requested")?.textContent ?? null)).toContain("Sun, 14 Feb 2027");
  });

  it("with string amounts nothing changes: no hidden note", () => {
    show(RESULT);
    expect(screen.queryByText(MESSAGES.en["flights.amounts_hidden"])).not.toBeInTheDocument();
    expect(screen.getByText(MESSAGES.en["flights.other_dates.note"])).toBeInTheDocument();
  });

  it.each(LANGUAGES)("%s: a mixed answer shows its amounts with their notes and no contradicting note", (language) => {
    // The chosen day with an amount, the other days hidden.
    show({ ...RESULT, other_dates: HIDDEN.other_dates }, language);
    const t = MESSAGES[language];
    const note = screen.getByRole("note");
    expect(note).toHaveTextContent(t["flights.notice"]);
    expect(note).toHaveTextContent(t["flights.passengers_note"]);
    expect(note).not.toHaveTextContent(t["flights.amounts_hidden"]);
    expect(document.querySelectorAll(".flight-estimate__amount")).toHaveLength(1);
    const others = screen.getByRole("region", { name: t["flights.other_dates.title"] });
    expect(others).not.toHaveTextContent(/CHF/);
    expect(within(others).getAllByRole("listitem")).toHaveLength(2);
    // "Each amount applies only to its date": no amount among the other days, no such note.
    expect(screen.queryByText(t["flights.other_dates.note"])).not.toBeInTheDocument();
  });

  it("a mixed answer the other way round: only the other days' amounts, with their notes", () => {
    show({ ...RESULT, selected: HIDDEN.selected });
    const selected = screen.getByRole("region", { name: "Your departure date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027Direct");
    expect(selected).not.toHaveTextContent(/CHF/);
    expect(screen.getByText(MESSAGES.en["flights.other_dates.note"])).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent(MESSAGES.en["flights.notice"]);
    expect(screen.getByRole("note")).not.toHaveTextContent(MESSAGES.en["flights.amounts_hidden"]);
    expect(document.querySelectorAll(".flight-estimate__amount")).toHaveLength(2);
  });

  it("an empty answer is unchanged: no hidden note either", () => {
    show({ ...HIDDEN, selected: null, other_dates: [] });
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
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

  /** Never "unknown", never a guaranteed or final total. */
  const NOTE: Record<Language, { says: RegExp; never: RegExp }> = {
    en: { says: /one adult in economy class for a one-way trip\. It usually includes taxes and mandatory fees; baggage and extra charges added by the seller may not be included\. It is a cached observation, not a current offer\./, never: /unknown|guarantee|final price|total/i },
    fr: { says: /un adulte en classe Économique pour un aller simple\. Il inclut généralement les taxes et frais obligatoires ; les bagages et les frais supplémentaires ajoutés par le vendeur peuvent ne pas être compris\. Il s’agit d’une observation en cache, et non d’une offre actuelle\./, never: /pas connue|inconnu|garanti|prix final|total/i },
    de: { says: /eine erwachsene Person in der Economy-Klasse für einen einfachen Flug\. Er enthält in der Regel Steuern und Pflichtgebühren; Gepäck und Zusatzgebühren des Verkäufers sind möglicherweise nicht enthalten\. Es handelt sich um eine zwischengespeicherte Beobachtung, nicht um ein aktuelles Angebot\./, never: /nicht bekannt|unbekannt|garantiert|Endpreis|gesamt/i },
    it: { says: /un adulto in classe Economica per un volo di sola andata\. Di solito include tasse e oneri obbligatori; bagagli e costi aggiuntivi applicati dal venditore potrebbero non essere compresi\. Si tratta di un’osservazione in cache, non di un’offerta attuale\./, never: /non è nota|sconosciut|garantit|prezzo finale|totale/i },
    ru: { says: /одного взрослого в эконом-классе за перелёт в одну сторону\. Обычно она включает налоги и обязательные сборы; багаж и дополнительные сборы продавца могут не входить\. Это кэшированное наблюдение, а не актуальное предложение\./, never: /неизвестн|гарантир|итогов|окончательн/i },
  };

  /** The note for hidden amounts: amounts are not shown yet — never "no flights", "no
   * tickets", "price unknown" or zero. */
  const HIDDEN_NOTE: Record<Language, { says: RegExp; never: RegExp }> = {
    en: { says: /^Amounts are not shown in the app yet\./, never: /unknown|no flights|no tickets|sold out|free|\b0\b/i },
    fr: { says: /^Les montants ne sont pas encore affichés dans l’application\./, never: /inconnu|pas connu|aucun vol|aucun billet|complet|gratuit|\b0\b/i },
    de: { says: /^Beträge werden in der App noch nicht angezeigt\./, never: /unbekannt|nicht bekannt|keine Flüge|keine Tickets|ausgebucht|kostenlos|\b0\b/i },
    it: { says: /^Gli importi non sono ancora mostrati nell’app\./, never: /sconosciut|non è not|nessun volo|nessun biglietto|esaurit|gratuit|\b0\b/i },
    ru: { says: /^Суммы пока не показываются в приложении\./, never: /неизвестн|нет рейсов|рейсов нет|нет билетов|бесплатн|\b0\b/i },
  };

  it.each(LANGUAGES)("%s: the hidden-amounts note is neutral", (language) => {
    const text = MESSAGES[language]["flights.amounts_hidden"];
    expect(text).toMatch(HIDDEN_NOTE[language].says);
    expect(text).not.toMatch(HIDDEN_NOTE[language].never);
  });

  it("every language has the texts of hidden amounts", () => {
    for (const language of LANGUAGES) {
      for (const key of ["flights.amounts_hidden", "flights.passengers_note"] as const) {
        expect(MESSAGES[language][key], `${language} ${key}`).toMatch(/\S/);
      }
    }
  });

  it.each(LANGUAGES)("%s: the passengers note states the confirmed basis and nothing more", (language) => {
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
