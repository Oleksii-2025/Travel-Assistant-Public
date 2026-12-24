/**
 * The train search form: two stations of GET /api/v1/trains/stations, a
 * departure date and time in Swiss local time and the number of connections. In memory
 * only, like the flight form; kept while the user switches to flights or Settings.
 *
 * The backend stays the authority: it checks everything again, including times that do
 * not exist or exist twice on the days the clocks change.
 */

import type { Station } from "../../api/types";
import { checkDepartureDate, type IsoDate } from "../flights/dates";

/** Choices for the number of connections (the backend allows 1–20, default 5). */
export const RESULT_COUNTS = [3, 5, 10] as const;
export type ResultCount = (typeof RESULT_COUNTS)[number];
export const DEFAULT_RESULT_COUNT: ResultCount = 5;

export type TrainPanel = "from" | "to" | "date" | "time";

export interface TrainForm {
  from: Station | null;
  to: Station | null;
  date: IsoDate | null;
  /** "HH:MM", Swiss local time; "" while empty. */
  time: string;
  count: ResultCount;
}

export interface TrainSearchState {
  form: TrainForm;
  panel: TrainPanel | null;
}

export type TrainAction =
  | { type: "open_panel"; panel: TrainPanel }
  | { type: "close_panel" }
  | { type: "choose_station"; end: "from" | "to"; station: Station }
  | { type: "swap" }
  | { type: "set_date"; date: IsoDate }
  | { type: "set_time"; time: string }
  | { type: "set_count"; count: ResultCount };

export function initialTrainSearch(today: IsoDate, time: string): TrainSearchState {
  return {
    form: { from: null, to: null, date: today, time, count: DEFAULT_RESULT_COUNT },
    panel: null,
  };
}

export function trainSearchReducer(state: TrainSearchState, action: TrainAction): TrainSearchState {
  switch (action.type) {
    case "open_panel":
      return { ...state, panel: action.panel };
    case "close_panel":
      return { ...state, panel: null };
    case "choose_station":
      return { form: { ...state.form, [action.end]: action.station }, panel: null };
    case "swap":
      return { ...state, form: { ...state.form, from: state.form.to, to: state.form.from } };
    case "set_date":
      return { form: { ...state.form, date: action.date }, panel: null };
    case "set_time":
      return { ...state, form: { ...state.form, time: action.time } };
    case "set_count":
      return { ...state, form: { ...state.form, count: action.count } };
  }
}

const LOCAL_TIME = /^([01]\d|2[0-3]):[0-5]\d$/;

export function isLocalTime(value: string): boolean {
  return LOCAL_TIME.test(value);
}

export type TrainFieldError = "required" | "same_station" | "date_in_past" | "invalid";

export interface TrainFormErrors {
  from?: TrainFieldError;
  to?: TrainFieldError;
  date?: TrainFieldError;
  time?: TrainFieldError;
}

/** The form's problems (none: it can be searched). Stations are compared by `id`. */
export function validateTrainForm(form: TrainForm, today: IsoDate): TrainFormErrors {
  const errors: TrainFormErrors = {};
  if (form.from === null) errors.from = "required";
  if (form.to === null) errors.to = "required";
  else if (form.from !== null && form.from.id === form.to.id) errors.to = "same_station";
  if (form.date === null) errors.date = "required";
  else {
    const problem = checkDepartureDate(form.date, today);
    if (problem === "date_in_past") errors.date = "date_in_past";
    else if (problem !== null) errors.date = "invalid";
  }
  if (form.time === "") errors.time = "required";
  else if (!isLocalTime(form.time)) errors.time = "invalid";
  return errors;
}

export function hasErrors(errors: TrainFormErrors): boolean {
  return Object.keys(errors).length > 0;
}
