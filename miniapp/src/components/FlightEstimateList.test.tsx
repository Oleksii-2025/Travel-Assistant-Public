import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { FlightEstimates } from "../api/types";
import { hiddenDay, shownDay } from "../test/fakeBackend";
import { I18nProvider } from "../i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "../i18n/messages";
import { FlightEstimateList } from "./FlightEstimateList";

const RESULT: FlightEstimates = {
  price_kind: "cached_estimate",
  currency: "CHF",
  selected_date: "2027-02-14",
  unsupported_reason: null,
  amounts_shown: true,
  selected: shownDay("2027-02-14", "1234.5", 0),
  // Out of order on purpose: the list sorts them itself.
  other_dates: [
    shownDay("2027-02-20", "10000", 2),
    shownDay("2027-02-03", "59", null),
  ],
};

function show(result: FlightEstimates, language: Language = "en") {
  return render(
    <I18nProvider initialLanguage={language}>
      <FlightEstimateList result={result} />
    </I18nProvider>,
  );
}

/** How each language says that a characteristic comes from the cached observation, not from
 * a flight that was found: every connections text starts with it. */
const OBSERVATION_PREFIX: Record<Language, string> = {
  en: "In the cached observation: ",
  de: "Laut zwischengespeicherter Beobachtung: ",
  fr: "Selon l’observation en cache : ",
  it: "Secondo l’osservazione in cache: ",
  ru: "По сохранённому наблюдению: ",
};

/** Every text of a day's connections (`FlightEstimateList`'s plural forms, 0 and unknown). */
const CHANGES_KEYS = [
  "flights.changes",
  "flights.changes.one",
  "flights.changes.few",
  "flights.changes.many",
  "flights.changes.none",
  "flights.changes.unknown",
] as const;

/** What the connections of a day read like, by language: 0, 1, 2, 5 and 21 of them, and
 * an unknown number (the observation's context). */
const CONNECTIONS: Record<Language, Record<0 | 1 | 2 | 5 | 21 | "null", string>> = {
  en: { 0: "no connections", 1: "1 connection", 2: "2 connections", 5: "5 connections", 21: "21 connections", null: "connections not specified" },
  de: { 0: "ohne Umstieg", 1: "1 Umstieg", 2: "2 Umstiege", 5: "5 Umstiege", 21: "21 Umstiege", null: "Umstiege nicht angegeben" },
  fr: { 0: "sans correspondance", 1: "1 correspondance", 2: "2 correspondances", 5: "5 correspondances", 21: "21 correspondances", null: "correspondances non précisées" },
  it: { 0: "senza scali", 1: "1 scalo", 2: "2 scali", 5: "5 scali", 21: "21 scali", null: "scali non indicati" },
  ru: { 0: "без пересадок", 1: "1 пересадка", 2: "2 пересадки", 5: "5 пересадок", 21: "21 пересадка", null: "пересадки не указаны" },
};

const plain = (text: string | null) => (text ?? "").replace(/[\u00a0\u202f]/g, " ");

describe("FlightEstimateList", () => {
  it("sorts the other dates itself, ascending", () => {
    show(RESULT);
    const others = screen.getByRole("region", { name: "Cached observations for other dates this month" });
    expect(within(others).getAllByRole("listitem").map((item) => plain(item.textContent))).toEqual([
      "Wed, 3 Feb 2027≈ CHF 59.00observed 3 h ago · the price may have changedIn the cached observation: connections not specified",
      "Sat, 20 Feb 2027≈ CHF 10,000.00observed 3 h ago · the price may have changedIn the cached observation: 2 connections",
    ]);
  });

  it("keeps the chosen day apart from the other days", () => {
    show(RESULT);
    const selected = screen.getByRole("region", { name: "Cached observation for your date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027≈ CHF 1,234.50observed 3 h ago · the price may have changedIn the cached observation: no connections");
    expect(plain(selected.textContent)).not.toContain("59.00");
  });

  it("without other dates shows no other-dates block", () => {
    show({ ...RESULT, other_dates: [] });
    expect(screen.queryByRole("region", { name: "Cached observations for other dates this month" })).not.toBeInTheDocument();
    expect(screen.getByRole("note")).toBeInTheDocument();
  });

  it.each(LANGUAGES)("%s: the notices, local amounts, no promise of an offer", (language) => {
    show(RESULT, language);
    const t = MESSAGES[language];
    expect(screen.getByText(t["flights.notice"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.passengers_note"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.none"])).toBeInTheDocument();
    expect(screen.getByText(t["flights.changes.unknown"])).toBeInTheDocument();
    expect(screen.getByText(OBSERVATION_PREFIX[language] + CONNECTIONS[language][2])).toBeInTheDocument();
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
  amounts_shown: false,
  selected: hiddenDay(RESULT.selected!.depart_date, RESULT.selected!.number_of_changes),
  other_dates: RESULT.other_dates.map((day) => hiddenDay(day.depart_date, day.number_of_changes)),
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
    const selected = screen.getByRole("region", { name: "Cached observation for your date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027In the cached observation: no connections");
    const others = screen.getByRole("region", { name: "Cached observations for other dates this month" });
    expect(within(others).getAllByRole("listitem").map((item) => plain(item.textContent))).toEqual([
      "Wed, 3 Feb 2027In the cached observation: connections not specified",
      "Sat, 20 Feb 2027In the cached observation: 2 connections",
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
    const selected = screen.getByRole("region", { name: "Cached observation for your date" });
    expect(plain(selected.textContent)).toContain("Sun, 14 Feb 2027In the cached observation: no connections");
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

  /** What the note says about an amount: one adult, economy,
   * one way; taxes and mandatory fees only "usually"; baggage
   * and seller extras possibly not included; still a cached observation. Never "unknown",
   * never a guaranteed or final total. */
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

  it("every language has the texts", () => {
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
    const days = COUNTS.map((count, index) => shownDay(`2027-02-${String(index + 1).padStart(2, "0")}`, "64.5", count));
    show({ ...RESULT, selected: null, other_dates: days }, language);
    const others = screen.getAllByRole("listitem");
    expect(others).toHaveLength(COUNTS.length);
    COUNTS.forEach((count, index) => {
      const meta = others[index]?.querySelector(".flight-estimate__meta");
      expect(meta?.textContent, `${language} ${String(count)}`).toBe(
        OBSERVATION_PREFIX[language] + CONNECTIONS[language][count ?? "null"],
      );
    });
  });

  it.each(LANGUAGES)("%s: no 'stops', 'stopovers' or 'non-stop' for connections", (language) => {
    for (const key of CHANGES_KEYS) {
      const text = MESSAGES[language][key];
      expect(text, `${language} ${key}`).not.toMatch(/stop|escale|Zwischenlandung|посадк|посадок|Direktflug/i);
      // Italian says "scalo / scali" for a connection, and
      // only as a characteristic of the cached observation; no other language uses it.
      if (language === "it") {
        expect(text, `${language} ${key}`).toMatch(new RegExp(`^${OBSERVATION_PREFIX.it}.*\\bscal[oi]\\b`));
      } else {
        expect(text, `${language} ${key}`).not.toMatch(/scal[oi]/i);
      }
    }
  });

  it("shows the backend's number as it is", () => {
    show({ ...RESULT, selected: { ...RESULT.selected!, number_of_changes: 12 }, other_dates: [] }, "en");
    expect(screen.getByText("In the cached observation: 12 connections")).toBeInTheDocument();
  });
});

describe("freshness of the amounts", () => {
  const one = (day: FlightEstimates["selected"], changes: Partial<FlightEstimates> = {}): FlightEstimates => ({
    ...RESULT,
    selected: day,
    other_dates: [],
    ...changes,
  });
  const T1_DAY = shownDay("2027-02-14", "125", 0, "t1", 3);
  const T2_DAY = shownDay("2027-02-14", "125", 0, "t2", 50, "2027-01-13T06:00:00Z");

  /** The line under an amount in each language: T1 in hours, T2 in days. */
  const LINES: Record<Language, { t1: string; recent: string; t2: string; t2one: string }> = {
    en: {
      t1: "observed 3 h ago · the price may have changed",
      recent: "observed less than 1 h ago · the price may have changed",
      t2: "observed 2 days ago · older observation, the price may have changed",
      t2one: "observed 1 day ago · older observation, the price may have changed",
    },
    fr: {
      t1: "observé il y a 3 h · le prix a pu changer",
      recent: "observé il y a moins d’une heure · le prix a pu changer",
      t2: "observé il y a 2 jours · observation plus ancienne, le prix a pu changer",
      t2one: "observé il y a 1 jour · observation plus ancienne, le prix a pu changer",
    },
    de: {
      t1: "beobachtet vor 3 Std. · der Preis kann sich geändert haben",
      recent: "beobachtet vor weniger als 1 Std. · der Preis kann sich geändert haben",
      t2: "beobachtet vor 2 Tagen · ältere Beobachtung, der Preis kann sich geändert haben",
      t2one: "beobachtet vor 1 Tag · ältere Beobachtung, der Preis kann sich geändert haben",
    },
    it: {
      t1: "osservato 3 h fa · il prezzo potrebbe essere cambiato",
      recent: "osservato meno di 1 h fa · il prezzo potrebbe essere cambiato",
      t2: "osservato 2 giorni fa · osservazione meno recente, il prezzo potrebbe essere cambiato",
      t2one: "osservato 1 giorno fa · osservazione meno recente, il prezzo potrebbe essere cambiato",
    },
    ru: {
      t1: "наблюдение 3 ч назад · цена могла измениться",
      recent: "наблюдение менее 1 ч назад · цена могла измениться",
      t2: "наблюдение 2 дня назад · более давнее наблюдение, цена могла измениться",
      t2one: "наблюдение 1 день назад · более давнее наблюдение, цена могла измениться",
    },
  };

  const line = () => document.querySelector(".flight-estimate__freshness")?.textContent;
  const amount = () => plain(document.querySelector(".flight-estimate__amount")?.textContent ?? null);

  it.each(LANGUAGES)("%s: T1 — ≈ amount, hours since the observation, the warning", (language) => {
    const view = show(one(T1_DAY), language);
    expect(amount()).toMatch(/^≈ /);
    expect(amount()).toContain("125");
    expect(line()).toBe(LINES[language].t1);
    expect(document.querySelector(".flight-estimate--t1")).not.toBeNull();
    expect(document.querySelector(".flight-estimate--t2")).toBeNull();
    view.unmount();
    show(one({ ...T1_DAY, observed_hours_ago: 0 }), language);
    expect(line()).toBe(LINES[language].recent);
  });

  it.each(LANGUAGES)("%s: T2 — less prominent, days since the observation, the stronger warning", (language) => {
    const view = show(one(T2_DAY), language);
    expect(amount()).toMatch(/^≈ /);
    expect(line()).toBe(LINES[language].t2);
    expect(document.querySelector(".flight-estimate--t2 .flight-estimate__amount")).not.toBeNull();
    view.unmount();
    show(one({ ...T2_DAY, observed_hours_ago: 25 }), language);
    expect(line()).toBe(LINES[language].t2one);
  });

  it("the days of T2 come from the backend's hours, never from the device's clock", () => {
    // observed_at says 2027-01-13; the line follows observed_hours_ago only.
    show(one({ ...T2_DAY, observed_hours_ago: 71 }));
    expect(line()).toBe(LINES.en.t2);
  });

  it.each(LANGUAGES)("%s: the policy shows amounts, none recent enough — the neutral note, no amount", (language) => {
    show(one(hiddenDay("2027-02-14", 0), { other_dates: [hiddenDay("2027-02-20", 2)] }), language);
    const note = screen.getByRole("note");
    expect(note).toHaveTextContent(MESSAGES[language]["flights.amounts_stale"]);
    expect(note).not.toHaveTextContent(MESSAGES[language]["flights.amounts_hidden"]);
    expect(note).not.toHaveTextContent(MESSAGES[language]["flights.notice"]);
    expect(document.querySelector(".flight-estimate__amount")).toBeNull();
    expect(document.querySelector(".flight-estimate__freshness")).toBeNull();
    expect(document.body.textContent ?? "").not.toMatch(/CHF|≈|\b0[.,]00\b/);
    expect(screen.getAllByRole("listitem")).toHaveLength(2); // the dates stay
  });

  it("a mixed answer: the shown amounts with their notes, a note for the days without", () => {
    show(one(T1_DAY, { other_dates: [hiddenDay("2027-02-20", 2)] }));
    const note = screen.getByRole("note");
    expect(note).toHaveTextContent(MESSAGES.en["flights.notice"]);
    expect(note).toHaveTextContent(MESSAGES.en["flights.amounts_partly_stale"]);
    expect(note).not.toHaveTextContent(MESSAGES.en["flights.amounts_stale"]);
    expect(document.querySelectorAll(".flight-estimate__amount")).toHaveLength(1);
    // "Each amount applies only to its date" stays next to amounts only.
    expect(screen.queryByText(MESSAGES.en["flights.other_dates.note"])).not.toBeInTheDocument();
  });

  it("an amount without the backend's class is never shown (second guard after the client)", () => {
    show(one({ ...T1_DAY, freshness: null }));
    expect(document.querySelector(".flight-estimate__amount")).toBeNull();
    expect(document.body.textContent ?? "").not.toContain("125");
  });

  it("the policy hides amounts: the 'not shown yet' note, not the 'none recent enough' one", () => {
    show({ ...HIDDEN });
    expect(screen.getByRole("note")).toHaveTextContent(MESSAGES.en["flights.amounts_hidden"]);
    expect(screen.getByRole("note")).not.toHaveTextContent(MESSAGES.en["flights.amounts_stale"]);
  });
});

describe("acceptance criteria R1–R3", () => {
  /** The word "observation" in each language: what the results are, whatever the policy. */
  const OBSERVATION = /observation|Beobachtung|osservazion|наблюдени/i;
  /** Words that would make a cached observation read as a price or an estimate (R3). */
  const PRICE_WORDS = /price|estimat|Preis|Schätz|prix|prezz|\bstim[ae]\b|цен|оценк/i;
  /** A connection characteristic of a flight on its own, without the observation (R1). */
  const FLIGHT_LIKE = /^(direct|direkt|diretto|прямой|без пересадок|non-stop|nonstop)/i;
  /** Wordings that could mean "there are no flights / tickets" (R2). */
  const NO_FLIGHTS =
    /no flights?|no tickets?|keine Flüge|keine Tickets|pas de vols?|aucun vol|aucun billet|nessun volo|nessun biglietto|non ci sono voli|рейсов нет|нет рейсов|билетов нет|нет билетов/i;
  /** Where current availability is checked (R2). */
  const SELLER_OR_AIRLINE =
    /seller.*airline|Verkäufer.*Fluggesellschaft|vendeur.*compagnie aérienne|venditore.*compagnia aerea|продавц.*авиакомпани/i;
  const HIDDEN_RESULT: FlightEstimates = {
    ...RESULT,
    amounts_shown: false,
    selected: hiddenDay("2027-02-14", 0),
    other_dates: [hiddenDay("2027-02-20", 1), hiddenDay("2027-02-21", null)],
  };

  describe.each(LANGUAGES)("%s", (language) => {
    const t = MESSAGES[language];

    it("R1: every connections text is a characteristic of the cached observation", () => {
      for (const key of CHANGES_KEYS) {
        expect(t[key].startsWith(OBSERVATION_PREFIX[language]), `${key}: ${t[key]}`).toBe(true);
        expect(t[key], key).not.toMatch(FLIGHT_LIKE);
      }
      expect(t["flights.selected.title"]).toMatch(OBSERVATION);
      expect(t["flights.other_dates.title"]).toMatch(OBSERVATION);
    });

    it("R1: with the amounts hidden, no line reads like a flight that was found", () => {
      show(HIDDEN_RESULT, language);
      const lines = screen.getAllByRole("listitem").map((item) => item.querySelector(".flight-estimate__meta"));
      expect(lines).toHaveLength(3);
      for (const line of lines) {
        expect(line?.textContent?.startsWith(OBSERVATION_PREFIX[language]), line?.textContent ?? "").toBe(true);
      }
      expect(screen.getByRole("region", { name: t["flights.selected.title"] })).toBeInTheDocument();
      expect(screen.getByRole("region", { name: t["flights.other_dates.title"] })).toBeInTheDocument();
    });

    it("R2: no observation for the chosen date is never 'no flights', and says where to check", () => {
      const text = t["flights.selected.none"];
      expect(text).toMatch(OBSERVATION);
      expect(text).not.toMatch(NO_FLIGHTS);
      expect(text).toMatch(SELLER_OR_AIRLINE);
      show({ ...HIDDEN_RESULT, selected: null }, language);
      expect(screen.getByRole("region", { name: t["flights.selected.title"] })).toHaveTextContent(text);
    });

    it("R3: the title, the search note and the loading line hold with amounts hidden or shown", () => {
      for (const key of ["flights.results_title", "flights.search_note", "flights.searching"] as const) {
        expect(t[key], key).toMatch(OBSERVATION);
        expect(t[key], key).not.toMatch(PRICE_WORDS);
      }
      for (const result of [HIDDEN_RESULT, RESULT]) {
        const { unmount } = show(result, language);
        expect(screen.getByRole("region", { name: t["flights.results_title"] })).toBeInTheDocument();
        unmount();
      }
    });
  });
});
