import { describe, expect, it } from "vitest";

import { GVA, PAR, ZRH } from "../../test/fakeBackend";
import {
  initialSearchState,
  routeEndpoints,
  searchDates,
  searchReducer,
  type SearchAction,
  type SearchState,
} from "./searchForm";

const TODAY = "2026-12-07";

function run(...actions: SearchAction[]): SearchState {
  return actions.reduce(searchReducer, initialSearchState());
}

describe("search form state", () => {
  it("starts from Switzerland, one-way, one adult, economy, nothing chosen", () => {
    expect(initialSearchState()).toEqual({
      panel: null,
      form: {
        direction: "from_switzerland",
        swissAirport: null,
        otherPlace: null,
        tripType: "one_way",
        departureDate: null,
        returnDate: null,
        passengers: { adults: 1, children: 0, infants: 0 },
        cabin: "economy",
      },
    });
  });

  it("opening and closing panels keeps everything entered", () => {
    const filled = run(
      { type: "choose_swiss_airport", place: GVA },
      { type: "choose_other_place", place: PAR },
      { type: "set_trip_type", tripType: "round_trip", today: TODAY },
      { type: "set_departure_date", date: "2027-01-10" },
      { type: "set_return_date", date: "2027-01-17" },
      { type: "set_passengers", category: "children", count: 2 },
      { type: "set_cabin", cabin: "business" },
    );

    const afterPanels = [
      { type: "open_panel", panel: "other_place" },
      { type: "close_panel" },
      { type: "open_panel", panel: "departure_date" },
      { type: "open_panel", panel: "passengers" },
      { type: "close_panel" },
    ].reduce((state, action) => searchReducer(state, action as SearchAction), filled);

    expect(afterPanels.form).toEqual(filled.form);
    expect(afterPanels.panel).toBeNull();
  });

  it("a choice closes its panel", () => {
    const opened = run({ type: "open_panel", panel: "swiss_airport" });
    expect(opened.panel).toBe("swiss_airport");
    expect(searchReducer(opened, { type: "choose_swiss_airport", place: ZRH }).panel).toBeNull();
  });

  it("the home airport fills only an empty Swiss side and keeps the open panel", () => {
    const opened = run({ type: "open_panel", panel: "other_place" });
    const filled = searchReducer(opened, { type: "prefill_swiss_airport", place: GVA });
    expect(filled.form.swissAirport).toEqual(GVA);
    expect(filled.panel).toBe("other_place");

    const chosen = run({ type: "choose_swiss_airport", place: ZRH });
    expect(searchReducer(chosen, { type: "prefill_swiss_airport", place: GVA })).toBe(chosen);
  });

  it("orders the route by direction; reversing keeps both places", () => {
    const state = run({ type: "choose_swiss_airport", place: GVA }, { type: "choose_other_place", place: PAR });
    expect(routeEndpoints(state.form)).toEqual({ origin: GVA, destination: PAR });

    const reversed = searchReducer(state, { type: "reverse_direction" });
    expect(reversed.form.direction).toBe("to_switzerland");
    expect(routeEndpoints(reversed.form)).toEqual({ origin: PAR, destination: GVA });
    expect(searchReducer(reversed, { type: "reverse_direction" }).form.direction).toBe("from_switzerland");
  });

  it("GVA → ZRH can be entered", () => {
    const state = run({ type: "choose_swiss_airport", place: GVA }, { type: "choose_other_place", place: ZRH });
    expect(routeEndpoints(state.form)).toEqual({ origin: GVA, destination: ZRH });
  });

  it("keeps the return date when switching to one-way, but does not search with it", () => {
    const state = run(
      { type: "set_trip_type", tripType: "round_trip", today: TODAY },
      { type: "set_departure_date", date: "2027-01-10" },
      { type: "set_return_date", date: "2027-01-17" },
      { type: "set_trip_type", tripType: "one_way", today: TODAY },
    );
    expect(state.form.returnDate).toBe("2027-01-17");
    expect(searchDates(state.form)).toEqual({ departure: "2027-01-10", return: null });

    const back = searchReducer(state, { type: "set_trip_type", tripType: "round_trip", today: TODAY });
    expect(searchDates(back.form)).toEqual({ departure: "2027-01-10", return: "2027-01-17" });
  });

  describe("back to a round trip", () => {
    function keptOneWay(departure: string, returnDate: string) {
      return run(
        { type: "set_trip_type", tripType: "round_trip", today: TODAY },
        { type: "set_return_date", date: returnDate },
        { type: "set_departure_date", date: departure },
        { type: "set_trip_type", tripType: "one_way", today: TODAY },
      );
    }

    it("uses the kept return date when it is still valid (also the same day)", () => {
      const state = keptOneWay("2027-01-10", "2027-01-10");
      const back = searchReducer(state, { type: "set_trip_type", tripType: "round_trip", today: TODAY });
      expect(back.form.returnDate).toBe("2027-01-10");
    });

    it("clears it when the departure moved after it while one-way", () => {
      const state = searchReducer(keptOneWay("2027-01-10", "2027-01-17"), {
        type: "set_departure_date",
        date: "2027-01-20",
      });
      // Already cleared by the departure change, as in the bot.
      expect(state.form.returnDate).toBeNull();
    });

    it("clears it when it is now in the past (the day changed)", () => {
      const state = keptOneWay("2026-12-07", "2026-12-08");
      const back = searchReducer(state, { type: "set_trip_type", tripType: "round_trip", today: "2026-12-09" });
      expect(back.form.returnDate).toBeNull();
    });

    it("clears it when it is beyond today + 365 days", () => {
      const state = keptOneWay("2027-12-01", "2027-12-07");
      const back = searchReducer(state, { type: "set_trip_type", tripType: "round_trip", today: "2026-12-06" });
      expect(back.form.returnDate).toBeNull();
      const sameDay = searchReducer(state, { type: "set_trip_type", tripType: "round_trip", today: TODAY });
      expect(sameDay.form.returnDate).toBe("2027-12-07"); // exactly today + 365: allowed
    });
  });

  it("drops the return date only when a new departure is after it (as in the bot)", () => {
    const base = run(
      { type: "set_trip_type", tripType: "round_trip", today: TODAY },
      { type: "set_departure_date", date: "2027-01-10" },
      { type: "set_return_date", date: "2027-01-17" },
    );
    expect(searchReducer(base, { type: "set_departure_date", date: "2027-01-17" }).form.returnDate).toBe(
      "2027-01-17",
    );
    expect(searchReducer(base, { type: "set_departure_date", date: "2027-01-18" }).form.returnDate).toBeNull();
  });

  it("ignores malformed input instead of storing it", () => {
    const state = initialSearchState();
    expect(searchReducer(state, { type: "set_departure_date", date: "2027-02-30" })).toBe(state);
    expect(searchReducer(state, { type: "set_return_date", date: "tomorrow" })).toBe(state);
    expect(searchReducer(state, { type: "set_passengers", category: "adults", count: -1 })).toBe(state);
    expect(searchReducer(state, { type: "set_passengers", category: "adults", count: 1.5 })).toBe(state);
  });

  describe("passengers and class", () => {
    it("stores allowed counts", () => {
      const state = run(
        { type: "set_passengers", category: "adults", count: 3 },
        { type: "set_passengers", category: "children", count: 2 },
        { type: "set_passengers", category: "infants", count: 3 },
      );
      expect(state.form.passengers).toEqual({ adults: 3, children: 2, infants: 3 });
    });

    it.each([
      ["no adult", { type: "set_passengers", category: "adults", count: 0 }],
      ["more infants than adults", { type: "set_passengers", category: "infants", count: 2 }],
      ["a negative count", { type: "set_passengers", category: "children", count: -1 }],
      ["a fractional count", { type: "set_passengers", category: "children", count: 0.5 }],
    ] as const)("refuses %s", (_, action) => {
      const state = initialSearchState();
      expect(searchReducer(state, action)).toBe(state);
    });

    it("refuses a 10th passenger, infants included", () => {
      const nine = run(
        { type: "set_passengers", category: "adults", count: 4 },
        { type: "set_passengers", category: "children", count: 1 },
        { type: "set_passengers", category: "infants", count: 4 },
      );
      expect(nine.form.passengers).toEqual({ adults: 4, children: 1, infants: 4 });
      expect(searchReducer(nine, { type: "set_passengers", category: "children", count: 2 })).toBe(nine);
      expect(searchReducer(nine, { type: "set_passengers", category: "adults", count: 5 })).toBe(nine);
    });

    it("refuses fewer adults than infants and changes no other category", () => {
      const state = run(
        { type: "set_passengers", category: "adults", count: 2 },
        { type: "set_passengers", category: "infants", count: 2 },
      );
      expect(searchReducer(state, { type: "set_passengers", category: "adults", count: 1 })).toBe(state);
    });

    it("keeps the route, direction, trip type, dates and open panel", () => {
      const filled = run(
        { type: "choose_swiss_airport", place: GVA },
        { type: "choose_other_place", place: PAR },
        { type: "reverse_direction" },
        { type: "set_trip_type", tripType: "round_trip", today: TODAY },
        { type: "set_departure_date", date: "2027-01-10" },
        { type: "set_return_date", date: "2027-01-17" },
        { type: "open_panel", panel: "passengers" },
      );
      const changed = [
        { type: "set_passengers", category: "adults", count: 2 },
        { type: "set_passengers", category: "infants", count: 1 },
        { type: "set_cabin", cabin: "business" },
      ].reduce((state, action) => searchReducer(state, action as SearchAction), filled);

      // Everything but the passengers and the class is unchanged.
      expect({ ...changed.form, passengers: filled.form.passengers, cabin: filled.form.cabin }).toEqual(
        filled.form,
      );
      expect(changed.form.passengers).toEqual({ adults: 2, children: 0, infants: 1 });
      expect(changed.form.cabin).toBe("business");
      expect(changed.panel).toBe("passengers");
    });

    it("accepts only the approved classes", () => {
      const state = initialSearchState();
      const business = searchReducer(state, { type: "set_cabin", cabin: "business" });
      expect(business.form.cabin).toBe("business");
      expect(searchReducer(business, { type: "set_cabin", cabin: "first" as never })).toBe(business);
    });
  });

  it("does not create a new state for a change that changes nothing", () => {
    const state = initialSearchState();
    expect(searchReducer(state, { type: "set_direction", direction: "from_switzerland" })).toBe(state);
    expect(searchReducer(state, { type: "set_trip_type", tripType: "one_way", today: TODAY })).toBe(state);
    expect(searchReducer(state, { type: "set_cabin", cabin: "economy" })).toBe(state);
    expect(searchReducer(state, { type: "close_panel" })).toBe(state);
  });
});
