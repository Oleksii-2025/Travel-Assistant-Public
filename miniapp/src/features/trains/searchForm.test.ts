import { describe, expect, it } from "vitest";

import { BERN, ZURICH_HB } from "../../test/fakeBackend";
import {
  DEFAULT_RESULT_COUNT,
  hasErrors,
  initialTrainSearch,
  isLocalTime,
  trainSearchReducer,
  validateTrainForm,
  type TrainForm,
} from "./searchForm";

const TODAY = "2026-12-07";

function form(changes: Partial<TrainForm> = {}): TrainForm {
  return { from: ZURICH_HB, to: BERN, date: TODAY, time: "13:00", count: 5, ...changes };
}

describe("train search form", () => {
  it("starts with today, the given time, no stations and 5 connections", () => {
    expect(initialTrainSearch(TODAY, "09:41")).toEqual({
      form: { from: null, to: null, date: TODAY, time: "09:41", count: DEFAULT_RESULT_COUNT },
      panel: null,
    });
    expect(DEFAULT_RESULT_COUNT).toBe(5);
  });

  it("a complete form has no errors", () => {
    expect(validateTrainForm(form(), TODAY)).toEqual({});
  });

  it("asks for both stations, the date and the time", () => {
    const errors = validateTrainForm(form({ from: null, to: null, date: null, time: "" }), TODAY);
    expect(errors).toEqual({ from: "required", to: "required", date: "required", time: "required" });
    expect(hasErrors(errors)).toBe(true);
  });

  it("refuses the same station twice (compared by id)", () => {
    expect(validateTrainForm(form({ to: { ...ZURICH_HB, name: "Zurich" } }), TODAY)).toEqual({
      to: "same_station",
    });
  });

  it("refuses a date in the past and an invalid time", () => {
    expect(validateTrainForm(form({ date: "2026-12-06" }), TODAY)).toEqual({ date: "date_in_past" });
    expect(validateTrainForm(form({ time: "24:00" }), TODAY)).toEqual({ time: "invalid" });
  });

  it.each([
    ["00:00", true],
    ["23:59", true],
    ["9:30", false],
    ["24:00", false],
    ["12:60", false],
    ["12:00:00", false],
  ])("time %s valid: %s", (value, valid) => {
    expect(isLocalTime(value)).toBe(valid);
  });

  it("choosing a station closes its panel; swap exchanges the stations", () => {
    let state = trainSearchReducer(initialTrainSearch(TODAY, "13:00"), { type: "open_panel", panel: "from" });
    state = trainSearchReducer(state, { type: "choose_station", end: "from", station: ZURICH_HB });
    state = trainSearchReducer(state, { type: "choose_station", end: "to", station: BERN });
    expect(state.panel).toBeNull();
    state = trainSearchReducer(state, { type: "swap" });
    expect([state.form.from, state.form.to]).toEqual([BERN, ZURICH_HB]);
  });

  it("sets the date (closing the calendar), the time and the count", () => {
    let state = trainSearchReducer(initialTrainSearch(TODAY, "13:00"), { type: "open_panel", panel: "date" });
    state = trainSearchReducer(state, { type: "set_date", date: "2026-12-24" });
    state = trainSearchReducer(state, { type: "set_time", time: "07:15" });
    state = trainSearchReducer(state, { type: "set_count", count: 10 });
    expect(state).toEqual({
      form: { from: null, to: null, date: "2026-12-24", time: "07:15", count: 10 },
      panel: null,
    });
  });
});
