/**
 * Validation of the flight search form: one error code per field, so the
 * interface can show each problem next to its field. Pure: "today" and the Swiss list
 * are passed in. The backend checks everything again when search exists.
 */

import { checkDepartureDate, checkReturnDate, type DateError, type IsoDate } from "./dates";
import { checkPassengers, type PassengerError } from "./passengers";
import { isSamePlace, isSwissAirport, type SwissCodes } from "./places";
import { CABINS, type SearchForm } from "./searchForm";

// One set of passenger rules for the reducer, this validation and the counters
// (passengers.ts); re-exported so the validation stays the form's single entry point.
export { MAX_PASSENGERS, MIN_ADULTS, checkPassengers } from "./passengers";
export type { PassengerError } from "./passengers";

export type FieldError =
  | "required"
  | "not_swiss_airport"
  | "same_place"
  | "invalid_cabin"
  | DateError
  | PassengerError;

export type FormField =
  | "swissAirport"
  | "otherPlace"
  | "departureDate"
  | "returnDate"
  | "passengers"
  | "cabin";

export type FormErrors = Partial<Record<FormField, FieldError>>;

export interface ValidationContext {
  /** Today in Zurich (`todayInZurich()`). */
  today: IsoDate;
  /** The backend's Swiss departure airports (`swissCodes(...)`). */
  swiss: SwissCodes;
}

export interface ValidationResult {
  valid: boolean;
  errors: FormErrors;
}

export function validateSearchForm(form: SearchForm, context: ValidationContext): ValidationResult {
  const errors: FormErrors = {};

  if (form.swissAirport === null) errors.swissAirport = "required";
  else if (!isSwissAirport(form.swissAirport, context.swiss)) errors.swissAirport = "not_swiss_airport";

  if (form.otherPlace === null) errors.otherPlace = "required";
  else if (form.swissAirport !== null && isSamePlace(form.swissAirport, form.otherPlace)) {
    errors.otherPlace = "same_place";
  }

  if (form.departureDate === null) errors.departureDate = "required";
  else {
    const problem = checkDepartureDate(form.departureDate, context.today);
    if (problem !== null) errors.departureDate = problem;
  }

  // The return date matters only for a round trip; a kept one-way value is ignored.
  if (form.tripType === "round_trip") {
    if (form.returnDate === null) errors.returnDate = "required";
    else {
      const problem = checkReturnDate(form.returnDate, form.departureDate, context.today);
      if (problem !== null) errors.returnDate = problem;
    }
  }

  const passengers = checkPassengers(form.passengers);
  if (passengers !== null) errors.passengers = passengers;

  if (!(CABINS as readonly string[]).includes(form.cabin)) errors.cabin = "invalid_cabin";

  return { valid: Object.keys(errors).length === 0, errors };
}
